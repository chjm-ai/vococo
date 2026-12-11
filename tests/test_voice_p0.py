"""P0 语音入口/对话 MVP 的测试(见 docs/design/voice-companion/01-phase0-voice-entry.md §5)。

覆盖:句子切分器(标点/【屏幕】截断/超长兜底)、指令块拼接与落库剥离、
/voice/config 开关行为、/voice/send 的 SSE 事件序列(mock stream_turn 与 edge-tts)。
"""
from __future__ import annotations

import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config, providers
from vococo.core import task_runner as executor
from vococo.core import tasks
from vococo.core.agent import AgentReply, Done, TextDelta
from vococo.memory import session_store
from vococo.voice import prompts, routes, session, stt, tts


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def voice_db(isolated, monkeypatch):
    """独立 voice.db,每个用例互不污染(仿 conftest 的 isolated 对 session_store 的处理)。

    显式清空 WEB_AUTH_TOKEN:测试不该依赖"本机是否恰好有 .env 配了口令"这种环境状态,
    否则本地开发机一旦配了真口令,_guard() 就会把测试请求当成未授权拦掉。

    tasks._DB 连接单例也要重置,否则会复用上一个用例已被 tmp_path 清理的旧连接。
    (F11 孤儿回收曾挂在 register_routes() 里,2026-07-12 起已移到 web.py 的 serve
    启动路径——测试组建 app 不再有副作用,但隔离照旧保留。)
    session 模块自 2026-07-08 起委托 session_store 存储,不再有自己的 _DB——`isolated`
    fixture 已经重置了 memory/_db.py 的连接单例,这里不用再管。
    """
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    monkeypatch.setattr(tasks, "_DB", None)
    executor._running.clear()
    yield
    if tasks._DB is not None:
        tasks._DB.close()
        tasks._DB = None


# ── 句子切分器 ────────────────────────────────────────────────────────────
def test_sentence_splitter_splits_on_punctuation():
    sp = tts.SentenceSplitter()
    assert sp.feed("你好。") == ["你好。"]
    assert sp.feed("在吗") == []  # 没有标点收尾,先攒着
    assert sp.feed("?") == ["在吗?"]


def test_sentence_splitter_force_splits_overlong_buffer():
    sp = tts.SentenceSplitter()
    long_text = "字" * 70  # 超过 _MAX_BUFFER(60),且没有任何标点
    out = sp.feed(long_text)
    assert out == [long_text]


def test_sentence_splitter_flush_emits_residual_tail():
    sp = tts.SentenceSplitter()
    sp.feed("说到一半")
    assert sp.flush() == ["说到一半"]
    assert sp.flush() == []  # flush 后清空,再调不重复吐


def test_sentence_splitter_drops_punctuation_only_fragments():
    """2026-07-09 真机实测捕获:打断/衔接产生的残留 buffer 有时只剩一个"。",
    DashScope 对这种纯标点输入明确 400(InvalidParameter),源头过滤掉。"""
    sp = tts.SentenceSplitter()
    assert sp.feed("。") == []
    sp2 = tts.SentenceSplitter()
    sp2.feed("   ")
    assert sp2.flush() == []


def test_sentence_splitter_has_no_screen_only_suppression():
    """2026-07-07 去掉了"【屏幕】后的内容不朗读"这条机制——真机实测发现模型一遇到
    "内容有点多"就靠它把实质内容全丢进屏幕,用户根本不看屏幕,等于没回答。
    现在模型输出的一切文字都当普通文本正常朗读,哪怕字面上出现"【屏幕】"这几个字。"""
    sp = tts.SentenceSplitter()
    out = sp.feed("找到了一条笔记。【屏幕】完整内容在这里。")
    assert out == ["找到了一条笔记。", "【屏幕】完整内容在这里。"]


# ── 指令块拼接 ────────────────────────────────────────────────────────────
def test_build_prompt_wraps_instruction_block():
    out = prompts.build_prompt("明天天气怎么样")
    assert "【回复长度】" in out
    assert out.strip().endswith("用户说:明天天气怎么样")


def test_voice_system_prompt_extra_contains_mode_rules():
    """2026-08-22 拆分:内容逐轮不变的语音模式规则挪进了 system_prompt_extra
    (见 voice/prompts.py 模块说明),不再每轮塞进 user_text 吃不到 prompt cache。"""
    out = prompts.voice_system_prompt_extra()
    assert "【语音模式】" in out


def test_voice_system_prompt_extra_covers_delayed_reminders_within_timeout(monkeypatch):
    """2026-07-07 真机踩坑:AI 对"2分钟后提醒我"这类请求嘴上答应却没真调工具。
    修法是教它延时提醒也走 voice_dispatch_task(sleep 后回复即可,任务终态会
    自动触发通知),并写清楚仅限任务超时时长以内。现读 config 现格式化,
    monkeypatch 后无需重启即生效(见 voice_system_prompt_extra 实现)。"""
    from vococo import config

    monkeypatch.setattr(config, "TASK_TIMEOUT_MIN", 30)
    out = prompts.voice_system_prompt_extra()
    assert "延时提醒" in out
    assert "30 分钟以内" in out


@pytest.mark.parametrize(
    "detail_text",
    [
        "详细讲讲那篇笔记的内容",
        "把报告全部念出来",
        "完整内容是什么",
        "展开讲一下梅西的职业生涯",
        "细说昨天查到的结果",
        "从头到尾读一遍那篇文章",
    ],
)
def test_build_prompt_expands_reply_limit_for_detail_request(detail_text):
    """2026-08-03:用户明确要求详细时放宽 100 字限制,不再只给短回复逼用户说"继续"。"""
    out = prompts.build_prompt(detail_text)
    assert "不受 100 字上限限制" in out
    assert "把用户要的内容完整讲清楚" in out


def test_build_prompt_keeps_short_reply_by_default():
    out = prompts.build_prompt("明天天气怎么样")
    assert "每次回复控制在 100 字以内" in out


def test_build_prompt_negation_does_not_expand_reply():
    """"不用详细/简单说"这类否定表达不能误触发放宽。"""
    out = prompts.build_prompt("不用详细,简单说一下结果就行")
    assert "每次回复控制在 100 字以内" in out
    assert "不受 100 字上限限制" not in out


def test_voice_system_prompt_extra_includes_transcription_tolerance_rule():
    """Omni-Realtime 不支持热词(2026-07-10 查证:仅 Fun-ASR/Paraformer 系列有),
    误听纠错只能靠大脑——system_prompt_extra 必须带【转写容错】规则。"""
    out = prompts.voice_system_prompt_extra()
    assert "【转写容错】" in out


def test_voice_system_prompt_extra_forbids_claiming_success_without_tool_call():
    out = prompts.voice_system_prompt_extra()
    assert "没有真的调用 voice_dispatch_task" in out


def test_voice_system_prompt_extra_requires_clarifying_ambiguous_task_before_dispatch():
    """2026-07-07 用户反馈:派活前该先把笼统的需求问清楚,不能自己脑补一个大任务就派出去。
    这条规则内容不随用户这句话变化,已挪进 system_prompt_extra(2026-08-22 拆分)。"""
    out = prompts.voice_system_prompt_extra()
    assert "都跟用户对齐" in out
    assert "脑补一个" in out


def test_voice_system_prompt_extra_requires_confirming_self_designed_breakdown_before_dispatch():
    """2026-07-07 用户反馈第二层:方向明确但模型自己设计了拆解方案(比如把"分析梅西"
    拆成俱乐部/国家队/荣誉等好几块)时,也要先说方案、等确认,不能连怎么拆都替用户定了。"""
    out = prompts.voice_system_prompt_extra()
    assert "这个拆解方案" in out
    assert "不是用户说的" in out


def test_build_prompt_adds_hint_for_long_transcripts(monkeypatch):
    """2026-07-09 事故复盘:派活规则第2条完全靠模型临场判断,没有代码兜底——一次
    7步骤的复杂任务险些没被当成后台任务处理。加一道低成本信号:识别文本超过字数
    阈值就多塞一句强提示,短句(日常聊天/问答)不受影响。"""
    from vococo import config

    monkeypatch.setattr(config, "VOICE_LONG_TASK_CHARS", 10)
    short = prompts.build_prompt("今天天气怎么样")
    long = prompts.build_prompt("帮我查一下这个项目的代码然后总结一下最近的开发进度")
    assert "【输入较长提示】" not in short
    assert "【输入较长提示】" in long
    assert "voice_dispatch_task 就不要因为想" in long


# ── 存储迁移:主语音会话落进共享 session_store,不再有独立 voice.db ────────────
def test_voice_session_key_is_shared_store_prefix():
    assert session.SESSION_KEY == "voice-chat:main"


def test_voice_session_append_and_history_use_shared_session_store(voice_db):
    session.append("你好", "你好呀")
    assert session.load_history() == session_store.load_recent("voice-chat:main")
    assert session.load_history()[-1].user == "你好"
    assert session.load_history()[-1].assistant == "你好呀"


def test_voice_session_resume_id_round_trips_through_session_store(voice_db):
    assert session.get_resume() is None
    session.set_resume("sdk-sess-123")
    assert session.get_resume() == "sdk-sess-123"
    assert session_store.get_sdk_session_id("voice-chat:main") == "sdk-sess-123"


# ── /voice/config 开关 ───────────────────────────────────────────────────
@pytest.mark.anyio
async def test_voice_config_reports_enabled(voice_db, monkeypatch):
    # 路由测试一律带 voice_db 隔离,不许摸真实的 config.DATA_DIR(F11 孤儿回收
    # 已从 register_routes 移去 web.py,但隔离作为第二道防线保留)。
    # VOICE_OMNI_ENABLED 显式钉死:这个测试只关心 /voice/config 的响应形状,不该
    # 被跑测试这台机器上真实设了什么环境变量(比如线上开着这个开关)带偏。
    monkeypatch.setattr(config, "VOICE_OMNI_ENABLED", False)
    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/voice/config")
        assert resp.status == 200
        # P3 阶段二加了 omni_enabled(见 test_voice_omni_realtime.py 的专门测试),
        # 这里只确认默认关着,不测那个开关本身的行为。
        # vad_threshold/vad_silence_ms:Omni WebRTC 链路的 turn_detection 用,跟
        # config.py 默认值对齐(见 index.html 的 session-init)。silence_ms 用
        # Omni 专属的 VOICE_OMNI_VAD_SILENCE_MS,跟旧 ws.py 链路的值分开调。
        assert (await resp.json()) == {
            "enabled": True,
            "omni_enabled": False,
            "vad_threshold": config.VOICE_VAD_THRESHOLD,
            "vad_silence_ms": config.VOICE_OMNI_VAD_SILENCE_MS,
            # safety_ms:前端缓冲强制发送安全网,默认 180s(2026-08-10 从 30s 调长)
            "safety_ms": config.VOICE_OMNI_SAFETY_MS,
            "omni_voice": config.VOICE_OMNI_VOICE,
        }


# ── /voice/send SSE 事件序列 ─────────────────────────────────────────────
@pytest.mark.anyio
async def test_voice_send_streams_text_sentence_done_and_strips_instruction_on_store(
    voice_db, monkeypatch
):
    """mock stream_turn 吐两句话再收工;验证 SSE 事件、落库存的是原始 user_text
    (而不是拼了指令块的那一坨),且 assistant_text 是模型原始回复。"""

    captured_prompt = {}

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        captured_prompt["text"] = prompt_text
        yield TextDelta("好的,")
        yield TextDelta("明天多云二十八度。")
        yield Done(
            AgentReply(
                text="好的,明天多云二十八度。",
                tool_calls=[],
                cost_usd=None,
                is_error=False,
                sdk_session_id="sdk-123",
            )
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)

    async def fake_synthesize(text, voice):
        return b"FAKE-MP3-BYTES"

    monkeypatch.setattr(tts, "synthesize", fake_synthesize)

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/voice/send", json={"text": "明天天气怎么样"})
        assert resp.status == 200
        body = (await resp.read()).decode("utf-8")

    events = _parse_sse(body)
    kinds = [e for e, _ in events]
    assert kinds.count("text") == 2
    assert kinds[-1] == "done"
    sentence_events = [d for e, d in events if e == "sentence"]
    assert len(sentence_events) == 1
    assert sentence_events[0]["text"] == "好的,明天多云二十八度。"
    assert sentence_events[0]["audio_b64"]  # 有音频(base64 非空)

    # 拼进 stream_turn 的是指令块 + 原文;落库的是剥离指令块后的原文
    assert "明天天气怎么样" in captured_prompt["text"]
    assert "【回复长度】" in captured_prompt["text"]
    history = session.load_history()
    assert len(history) == 1
    assert history[0].user == "明天天气怎么样"
    assert history[0].assistant == "好的,明天多云二十八度。"
    assert session.get_resume() == "sdk-123"


@pytest.mark.anyio
async def test_voice_send_tts_false_skips_synthesis_but_emits_sentences(voice_db, monkeypatch):
    """Omni 出声模式:body 带 tts:false,服务端不调 TTS(合成被 mock 成必炸),
    sentence 事件照发(前端拿文本做逐句朗读切分),只是 audio_b64 为空。"""

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        yield TextDelta("好的,收到。")
        yield Done(
            AgentReply(text="好的,收到。", tool_calls=[], cost_usd=None, is_error=False, sdk_session_id=None)
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)

    def exploding_synthesize(text, voice):
        raise AssertionError("tts:false 时不该走到合成")

    monkeypatch.setattr(tts, "synthesize", exploding_synthesize)

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/voice/send", json={"text": "在吗", "tts": False})
        assert resp.status == 200
        body = (await resp.read()).decode("utf-8")

    events = _parse_sse(body)
    sentence_events = [d for e, d in events if e == "sentence"]
    assert len(sentence_events) == 1
    assert sentence_events[0]["text"] == "好的,收到。"
    assert sentence_events[0]["audio_b64"] is None
    assert [e for e, _ in events][-1] == "done"


@pytest.mark.anyio
async def test_voice_send_emits_filler_when_model_starts_tools_silently(voice_db, monkeypatch):
    """模型一个字没说就直接调工具 → 后端垫一句等待话术(sentence 事件,语音念但
    不进气泡/不落库)——prompts 指令块承诺过\"后端会自动垫\",这里验证兑现;
    模型先说了话(TextDelta 在前)则不垫。"""
    from vococo.core.agent import ToolStarted

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        yield ToolStarted("Grep", tool_id="t1")
        yield TextDelta("查到了,答案是三。")
        yield Done(
            AgentReply(text="查到了,答案是三。", tool_calls=[], cost_usd=None, is_error=False, sdk_session_id=None)
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/voice/send", json={"text": "帮我查个东西", "tts": False})
        assert resp.status == 200
        body = (await resp.read()).decode("utf-8")

    events = _parse_sse(body)
    sentence_events = [d for e, d in events if e == "sentence"]
    sentences = [d["text"] for d in sentence_events]
    assert len(sentences) == 2  # 垫场句 + 正文句
    assert sentences[0] in routes._FILLER_PHRASES
    assert sentence_events[0].get("filler") is True  # 前端靠它渲染半透明小气泡
    assert sentences[1] == "查到了,答案是三。"
    assert sentence_events[1].get("filler") is None  # 正文句不带 filler 标记
    # 垫场句不属于 Claude 回答:text 事件与落库里都不该有它
    text_stream = "".join(d["text"] for e, d in events if e == "text")
    assert sentences[0] not in text_stream
    history = session.load_history()
    assert all(sentences[0] not in t.assistant for t in history)


@pytest.mark.anyio
async def test_voice_send_no_filler_when_model_speaks_before_tools(voice_db, monkeypatch):
    from vococo.core.agent import ToolStarted

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        yield TextDelta("好,我去查,稍等。")
        yield ToolStarted("Grep", tool_id="t1")
        yield TextDelta("查完了。")
        yield Done(
            AgentReply(text="好,我去查,稍等。查完了。", tool_calls=[], cost_usd=None, is_error=False, sdk_session_id=None)
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/voice/send", json={"text": "帮我查个东西", "tts": False})
        body = (await resp.read()).decode("utf-8")

    sentences = [d["text"] for e, d in _parse_sse(body) if e == "sentence"]
    assert all(s not in routes._FILLER_PHRASES for s in sentences)


@pytest.mark.anyio
async def test_voice_send_emits_activity_for_toplevel_tool_calls(voice_db, monkeypatch):
    """前台轮次的工具动作(查记录/跑脚本)要以 activity 事件实时推给通话视图的动作行:
    只推顶层调用(子代理内部的动作不刷屏),文案走 executor.progress_text 的人话模板。"""
    from vococo.core.agent import ToolInput

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        yield ToolInput("Bash", tool_id="t1", tool_input={"command": "git log"})
        yield ToolInput("Read", tool_id="t2", tool_input={"file_path": "/tmp/a.py"}, parent_id="t1")
        yield TextDelta("看完了。")
        yield Done(
            AgentReply(text="看完了。", tool_calls=[], cost_usd=None, is_error=False, sdk_session_id=None)
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/voice/send", json={"text": "帮我看下提交记录", "tts": False})
        body = (await resp.read()).decode("utf-8")

    activities = [d["text"] for e, d in _parse_sse(body) if e == "activity"]
    assert activities == ["正在执行:git log"]  # 子代理内部那次 Read 不该出现


@pytest.mark.anyio
async def test_voice_debug_logs_and_returns_ok(voice_db, capsys):
    """前端调试信号上报:落服务器日志(stdout),响应 ok——见 routes._handle_debug。"""
    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/voice/debug", json={"tag": "dc:session.created", "state": "idle"})
        assert resp.status == 200
        assert (await resp.json()) == {"ok": True}
    assert "dc:session.created" in capsys.readouterr().out


@pytest.mark.anyio
async def test_voice_send_accepts_audio_and_emits_transcript_first(voice_db, monkeypatch):
    """合并了 /voice/stt 的路径:直接传 multipart 音频,服务端转写完接着续跑同一条
    SSE 流,event:transcript 必须先于 text/sentence/done——省掉客户端那一整趟
    「先拿文字再单独发一次」的网络往返。"""

    async def fake_transcribe(audio, filename, ctype):
        assert audio == b"FAKE-AUDIO-BYTES"
        return "识别出来的话", ""

    monkeypatch.setattr(stt, "transcribe", fake_transcribe)

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        assert "识别出来的话" in prompt_text
        yield TextDelta("收到。")
        yield Done(AgentReply(text="收到。", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(session, "run_turn", fake_run_turn)
    monkeypatch.setattr(tts, "synthesize", lambda text, voice: _none_coro())

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        form = aiohttp.FormData()
        form.add_field("audio", b"FAKE-AUDIO-BYTES", filename="voice.webm", content_type="audio/webm")
        resp = await client.post("/voice/send", data=form)
        assert resp.status == 200
        body = (await resp.read()).decode("utf-8")

    events = _parse_sse(body)
    assert events[0] == ("transcript", {"text": "识别出来的话"})
    assert [e for e, _ in events[1:]].count("text") == 1
    assert events[-1][0] == "done"
    history = session.load_history()
    assert history[0].user == "识别出来的话"


@pytest.mark.anyio
async def test_voice_send_rejects_concurrent_turn(voice_db, monkeypatch):
    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        yield Done(
            AgentReply(text="ok", tool_calls=[], cost_usd=None, is_error=False)
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)
    monkeypatch.setattr(tts, "synthesize", lambda text, voice: _none_coro())

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        routes._lock._locked = True  # 模拟上一轮还在跑(直接摆弄锁状态,免去真并发时序)
        try:
            resp = await client.post("/voice/send", json={"text": "在吗"})
            assert resp.status == 409
        finally:
            routes._lock._locked = False


@pytest.mark.anyio
async def test_voice_stop_cancels_matching_running_turn(voice_db, monkeypatch):
    import asyncio

    routes._prev_text, routes._prev_ts = "", 0.0
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        yield Done(AgentReply(text="不该到这里", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(session, "run_turn", fake_run_turn)
    app = web.Application()
    routes.register_routes(app)
    turn_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    async with TestClient(TestServer(app)) as client:
        task = asyncio.ensure_future(client.post(
            "/voice/send", json={"text": "第一句"}, headers={"X-Voice-Turn-Id": turn_id}
        ))
        await asyncio.wait_for(started.wait(), timeout=5)

        stop = await client.post("/voice/stop", json={"turn_id": turn_id})
        assert await stop.json() == {
            "ok": True, "turn_id": turn_id, "cancelled": True, "reason": None,
        }
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        assert (await task).status == 200


@pytest.mark.anyio
async def test_voice_stop_for_old_turn_does_not_cancel_new_turn(voice_db, monkeypatch):
    import asyncio

    routes._prev_text, routes._prev_ts = "", 0.0
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        yield Done(AgentReply(text="不该到这里", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(session, "run_turn", fake_run_turn)
    app = web.Application()
    routes.register_routes(app)
    active_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    stale_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    async with TestClient(TestServer(app)) as client:
        task = asyncio.ensure_future(client.post(
            "/voice/send", json={"text": "第一句"}, headers={"X-Voice-Turn-Id": active_id}
        ))
        await asyncio.wait_for(started.wait(), timeout=5)

        stale_stop = await client.post("/voice/stop", json={"turn_id": stale_id})
        assert await stale_stop.json() == {
            "ok": True, "turn_id": stale_id, "cancelled": False, "reason": "stale_or_finished",
        }
        await asyncio.sleep(0)
        assert not cancelled.is_set()

        await client.post("/voice/stop", json={"turn_id": active_id})
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        assert (await task).status == 200


@pytest.mark.anyio
async def test_voice_send_preempts_running_http_turn(voice_db, monkeypatch):
    """新一句到达时,持锁的上一轮 HTTP turn 该被抢占取消,而不是 409 拒答
    (2026-07-10 真机:一轮长任务持锁,用户连问几句全被"上一轮还没处理完"弹回)。
    被抢占的半轮要落库,用户说过的话不能凭空消失。
    2026-07-22 起抢占叠加文本累积:上一轮启动 <3s 内到达的文字直发会把前一段文本
    合并进新一轮(VAD 腰斩救回前段),所以新一轮的用户文本是「第一句第二句」。"""
    import asyncio

    routes._prev_text, routes._prev_ts = "", 0.0  # 隔离模块级累积态,防跨测试串味
    started = asyncio.Event()
    calls: list[str] = []

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        calls.append(prompt_text)
        if len(calls) == 1:
            started.set()
            await asyncio.sleep(3600)  # 第一轮:装作一直在跑,等着被抢占取消
        yield Done(
            AgentReply(text="第二句的回答", tool_calls=[], cost_usd=None, is_error=False)
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)
    monkeypatch.setattr(tts, "synthesize", lambda text, voice: _none_coro())

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        task1 = asyncio.ensure_future(client.post("/voice/send", json={"text": "第一句"}))
        await asyncio.wait_for(started.wait(), timeout=5)

        resp2 = await client.post("/voice/send", json={"text": "第二句"})
        assert resp2.status == 200
        body = await resp2.text()
        assert "第二句的回答" in body

        r1 = await task1  # 旧请求 SSE 已 prepare(200),被服务端取消后正常收尾
        assert r1.status == 200

    history = session.load_history()
    firsts = [t for t in history if t.user == "第一句"]
    assert firsts and "打断" in firsts[0].assistant
    # 文本累积:第二轮带着被打断那段的前文一起送,落库也是合并后的全文
    assert any(t.user == "第一句第二句" for t in history)
    assert "第一句第二句" in calls[1]


async def _none_coro():
    return None


def _parse_sse(body: str) -> list[tuple[str, dict]]:
    out = []
    for block in body.split("\n\n"):
        block = block.strip()
        if not block:
            continue
        event, data = "message", None
        for line in block.split("\n"):
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                data = line[len("data:"):].strip()
        if data is not None:
            out.append((event, json.loads(data)))
    return out


def test_voice_claude_fallback_keeps_provider_alias(monkeypatch, tmp_path):
    from vococo.gateway import settings_store
    from vococo.voice import session
    monkeypatch.setattr(settings_store, "_PATH", tmp_path / "web_settings.json")
    model = "claude-sonnet-5-5"
    settings_store.upsert_web_provider("cheapcoding-sonnet", {
        "base_url": "https://cheapcoding.cc", "api_key": "test", "model": model,
    })
    alias = f"cheapcoding-sonnet/{model}"
    assert session._model_candidates(model) == [model, alias]
    assert session._model_candidates(alias) == [alias]


@pytest.mark.anyio
async def test_voice_session_fallback_when_official_blocked(voice_db, monkeypatch):
    """Claude 官方模型在起点就失败时,语音通话应自动切到已配置的第三方供应商。"""
    monkeypatch.setattr(config, "MODEL", "claude-sonnet-5")

    def fake_resolve(chosen, default):
        if chosen == "deepseek-chat":
            return "deepseek-chat", {"ANTHROPIC_API_KEY": "fake-key"}
        return (chosen or default), {}

    monkeypatch.setattr(providers, "resolve", fake_resolve)
    monkeypatch.setattr(
        providers,
        "load_active",
        lambda: type(
            "Provider",
            (),
            {
                "name": "deepseek",
                "is_official": False,
                "model": "deepseek-chat",
                "api_key": "fake-key",
                "base_url": "https://fake.example/v1",
            },
        )(),
    )

    calls = []

    async def fake_stream_turn(history, user_text, model=None, **kwargs):
        calls.append(model)
        if model == "claude-sonnet-5":
            yield Done(
                AgentReply(
                    text="",
                    tool_calls=[],
                    cost_usd=None,
                    is_error=True,
                    error="account blocked",
                )
            )
            return
        yield TextDelta("兜底回复")
        yield Done(
            AgentReply(
                text="兜底回复",
                tool_calls=[],
                cost_usd=None,
                is_error=False,
            )
        )

    monkeypatch.setattr(session, "stream_turn", fake_stream_turn)

    events = [ev async for ev in session.run_turn("你好")]
    assert calls == ["claude-sonnet-5", "deepseek-chat"]
    assert any(isinstance(ev, TextDelta) and ev.text == "兜底回复" for ev in events)
    final = events[-1]
    assert isinstance(final, Done)
    assert final.reply.text == "兜底回复"
    assert not final.reply.is_error


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["isolated", "full"])
async def test_voice_session_respects_cross_model_history_boundary(voice_db, monkeypatch, mode):
    key, model = session.current_key(), "claude-sonnet-5"
    session.append("模型切换之前", "旧回复")
    session_store.set_chosen_model(key, model, handoff=mode, portable=mode == "full")
    session.append("模型切换之后", "新回复")
    calls = []

    async def fail(history, user_text, *, model, **kwargs):
        calls.append((model, [turn.user for turn in history], kwargs.get("replay")))
        yield Done(AgentReply(text="调用失败", tool_calls=[], cost_usd=None, is_error=True))

    monkeypatch.setattr(session, "stream_turn", fail)
    monkeypatch.setattr(session, "_model_candidates", lambda _: [model, "other-provider"])
    events = [ev async for ev in session.run_turn("语音首轮", model=model)]
    assert events[-1].reply.is_error and len(calls) == 1
    used_model, history, replay = calls[0]
    assert used_model == model
    if mode == "isolated":
        assert history == ["模型切换之后"] and replay is None
    else:
        assert not history and replay.portable
        blocks = replay.blocks(gemini=False, vision=False, can_read=False)
        assert "模型切换之前" in blocks[0]["text"]


@pytest.mark.anyio
async def test_voice_session_passes_stable_rules_as_system_prompt_extra(voice_db, monkeypatch):
    """2026-08-22 拆分:session.run_turn 必须把 voice_system_prompt_extra() 透传给
    stream_turn 的 system_prompt_extra 参数,这条稳定规则块才走得进 system_prompt
    的 prompt cache,而不是又被漏掉、退回每轮塞进 user_text 的老路。"""
    monkeypatch.setattr(config, "MODEL", "claude-sonnet-5")
    monkeypatch.setattr(providers, "load_active", lambda: None)

    captured = {}

    async def fake_stream_turn(history, user_text, model=None, **kwargs):
        captured["system_prompt_extra"] = kwargs.get("system_prompt_extra")
        yield Done(AgentReply(text="好", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(session, "stream_turn", fake_stream_turn)

    [ev async for ev in session.run_turn("你好")]
    assert "【语音模式】" in (captured["system_prompt_extra"] or "")
    # user_text(build_prompt 的输出)不该再重复带上这条稳定规则
    assert "【语音模式】" not in prompts.build_prompt("你好")


@pytest.mark.anyio
async def test_voice_session_no_fallback_when_primary_succeeds(voice_db, monkeypatch):
    """主模型正常时,不应再触发备用模型。"""
    monkeypatch.setattr(config, "MODEL", "claude-sonnet-5")
    monkeypatch.setattr(providers, "load_active", lambda: None)

    calls = []

    async def fake_stream_turn(history, user_text, model=None, **kwargs):
        calls.append(model)
        yield TextDelta("正常回复")
        yield Done(
            AgentReply(
                text="正常回复",
                tool_calls=[],
                cost_usd=None,
                is_error=False,
            )
        )

    monkeypatch.setattr(session, "stream_turn", fake_stream_turn)

    events = [ev async for ev in session.run_turn("你好")]
    assert calls == ["claude-sonnet-5"]
    assert events[-1].reply.text == "正常回复"


@pytest.mark.anyio
async def test_voice_session_error_when_all_candidates_fail(voice_db, monkeypatch):
    """所有候选模型都失败时,应返回一个 is_error=True 的 Done。"""
    monkeypatch.setattr(config, "MODEL", "claude-sonnet-5")
    monkeypatch.setattr(providers, "load_active", lambda: None)

    async def fake_stream_turn(history, user_text, model=None, **kwargs):
        raise RuntimeError("network down")
        yield  # noqa: PIE790 —— 让这是个异步生成器,异常在第一次迭代时抛出

    monkeypatch.setattr(session, "stream_turn", fake_stream_turn)

    events = [ev async for ev in session.run_turn("你好")]
    final = events[-1]
    assert isinstance(final, Done)
    assert final.reply.is_error
    assert "network down" in final.reply.error


@pytest.mark.anyio
async def test_voice_send_keeps_user_switched_model_over_done_writeback(
    voice_db, monkeypatch
):
    """轮中用户(经 switch_model 工具)切了模型 → Done 收尾的回写/resume 都不许覆盖。

    语音每轮 Done 后会把实际跑的模型写回 chosen_model 并续存 sdk_session_id(为
    候选兜底设计);若轮中 chosen_model 已被工具改成别的值,这两步会把用户刚切的
    覆盖掉 → 必须只在"没人动过"时回写。
    """

    # 会话原本锁在 claude-sonnet-5 上,且上一轮留过 resume id
    session_store.set_chosen_model(session.SESSION_KEY, "claude-sonnet-5")
    session_store.set_sdk_session_id(session.SESSION_KEY, "sdk-old")

    async def fake_run_turn(prompt_text, model=None, extra_mcp_servers=None):
        assert model == "claude-sonnet-5"  # 本轮仍由旧模型开跑
        # 模拟轮中 switch_model 工具把会话切到 claude-opus-4-6(会顺带清 resume id)
        session_store.set_chosen_model(session.SESSION_KEY, "claude-opus-4-6")
        yield TextDelta("好的,")
        yield Done(
            AgentReply(
                text="好的,已经切了。",
                tool_calls=[], cost_usd=None, is_error=False,
                sdk_session_id="sdk-old",  # 旧模型的 transcript id
            )
        )

    monkeypatch.setattr(session, "run_turn", fake_run_turn)

    async def fake_synthesize(text, voice):
        return b"FAKE-MP3-BYTES"

    monkeypatch.setattr(tts, "synthesize", fake_synthesize)

    app = web.Application()
    routes.register_routes(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/voice/send", json={"text": "切到 opus 4.6"})
        assert resp.status == 200
        body = (await resp.read()).decode("utf-8")

    assert [e for e, _ in _parse_sse(body)][-1] == "done"
    # 用户切的模型保住了,没被 reply.model 回写覆盖
    assert session_store.get_chosen_model(session.SESSION_KEY) == "claude-opus-4-6"
    # 旧 transcript 的 resume id 也没被塞回去 —— 否则下轮 resume 旧模型上下文
    assert not session.get_resume()
