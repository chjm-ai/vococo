import base64
import io
import json
import os

import pytest
from PIL import Image

from vococo import config
from vococo.core import engine_replay
from vococo.core.agent import AgentReply, Done, ImageAttachment, SessionStarted, _build_prompt, describe_llm_error
from vococo.core.session_execution import SharedTurn
from vococo.memory import session_store


@pytest.fixture
def media_dirs(isolated, monkeypatch):
    for name in ("IMAGES", "FILES", "AUDIO", "VIDEOS"):
        path = isolated / name.lower()
        path.mkdir()
        monkeypatch.setattr(config, name + "_DIR", path)
    return isolated


def _rows(blocks):
    return json.loads(blocks[0]["text"].split("\n", 1)[1])


def _image_data():
    stream = io.BytesIO()
    Image.new("RGB", (24, 20), "blue").save(stream, format="PNG")
    return base64.b64encode(stream.getvalue()).decode()


def test_full_history_keeps_order_all_text_and_boundary(isolated):
    key = "web:replay"
    session_store.append(key, "清空之前", "不再恢复")
    session_store.new_session(key)
    session_store.append(key, "主动不交接的旧段", "仍留在历史界面")
    session_store.set_chosen_model(key, "agy-native:gemini-4-neon", handoff="fresh")
    long = "早期详细资料" * 820
    session_store.append(key, long + "\nhttps://example.com/keep", long)
    for index in range(60):
        session_store.append(key, f"问题{index}", f"答复{index}")
    session_store.append("web:other", "跨会话禁止", "")
    session_store.append_external(key, "自动回执禁止", "dummy")
    session_store.append(key, "/model", "本机命令结果")
    session_store.append(key, "⚙️[系统] 重启验证", "不转发系统验证结果")
    session_store.append(key, "任意系统注入标记", "不转发", replay_excluded=True)
    session_store.append(key, "/example-skill", "保留真正的技能轮")
    restricted = session_store.start_turn(key, "来源受限禁止", source_access={"dispatch_resume": True})
    session_store.finish_turn(restricted, "来源受限的回复", session_key=key)
    failed = session_store.start_turn(key, "Authorization: Bearer synthetic_unknown_value\nAuthorization: Basic YQ==\n上下文仍保留")
    session_store.finish_turn(failed, "截断的回复也保留并标注", session_key=key, failed=True)
    session_store.start_turn(key, "其它进行中")
    session_store.set_chosen_model(key, "gpt-6.2-sol", handoff="full")
    current = session_store.start_turn(key, "本轮只会放在新请求")
    replay = engine_replay.Replay.for_context(key, session_store.engine_context(key), current)
    rows = _rows(replay.blocks(gemini=False, vision=True, can_read=True))
    assert len(rows) == 63
    assert rows[0] == {"用户": long + "\nhttps://example.com/keep", "助理": long}
    assert [row["助理"] for row in rows[1:-2]] == [f"答复{i}" for i in range(60)]
    assert rows[-2]["用户"] == "/example-skill"
    assert rows[-1]["状态"] == "此轮失败或中断"
    assert "上下文仍保留" in rows[-1]["用户"]
    assert not any(secret in rows[-1]["用户"] for secret in ("synthetic_unknown_value", "YQ=="))


def test_attachments_are_original_and_not_cross_session_files(media_dirs):
    key = "web:media-replay"
    tid = session_store.start_turn(key, "带媒体的历史")
    image = ImageAttachment(_image_data(), "image/png")
    session_store.save_turn_images(tid, [image])
    video = config.VIDEOS_DIR / f"{tid}_0.mp4"
    audio = config.AUDIO_DIR / f"{tid}_0.wav"
    for path in (audio, video):
        path.write_bytes(b"synthetic placeholder")
    private = config.FILES_DIR / f"{tid}_0.txt"
    private.write_text("password: synthetic_uploaded_secret")
    missing = config.FILES_DIR / f"{tid}_1.pdf"
    other = config.FILES_DIR / f"{tid+1}_0.txt"
    other.write_text("不能引用其他轮次的文件")
    link = config.FILES_DIR / f"{tid}_2.txt"
    link.symlink_to(other)
    hardlink = config.FILES_DIR / f"{tid}_3.txt"
    os.link(other, hardlink)
    transcript = "很长的音频转写" * 3800
    session_store._conn().execute(
        "UPDATE turns SET audios=?,videos=?,files=? WHERE id=?",
        (json.dumps([{"file": audio.name, "filename": "测试录音.wav", "text": transcript}]),
         json.dumps([{"file": video.name, "filename": "测试视频.mp4"}]),
         json.dumps([{"file": p.name, "name": p.name} for p in (private, missing, other, link, hardlink)]), tid),
    )
    session_store.finish_turn(tid, "回答", session_key=key)
    replay = engine_replay.Replay(key, 0, None)
    gemini = replay.blocks(gemini=True, vision=True, can_read=True)
    assert [b["data"] for b in gemini if b["type"] == "image"] == [image.data]
    assert {b["uri"] for b in gemini if b["type"] == "resource_link"} == {audio.as_uri(), video.as_uri()}
    opus = replay.blocks(gemini=True, vision=True, can_read=True, resource_links=False)
    assert [b["data"] for b in opus if b["type"] == "image"] == [image.data]
    assert all(b["type"] != "resource_link" for b in opus)
    assert next(a for a in _rows(opus)[0]["附件"] if a["类型"] == "音频")["完整已有转写"] == transcript
    gpt = replay.blocks(gemini=False, vision=True, can_read=True)
    assert [b["source"]["data"] for b in gpt if b["type"] == "image"] == [image.data]
    assert "resource_link" not in {b["type"] for b in gpt}
    refs = _rows(gpt)[0]["附件"]
    assert next(a for a in refs if a["类型"] == "音频")["完整已有转写"] == transcript
    assert next(a for a in refs if a["类型"] == "视频")["本机原件"] == str(video)
    assert "synthetic_uploaded_secret" not in gpt[0]["text"]
    assert [a["状态"] for a in refs if a["类型"] == "文件"] == [
        "疑似凭据附件，未交接", *["原件缺失或不可安全读取"] * 4,
    ]
    denied = replay.blocks(gemini=True, vision=True, can_read=False)
    assert all(b["type"] != "resource_link" for b in denied)
    assert all("本机原件" not in a for a in _rows(denied)[0]["附件"])


def test_oversized_originals_fail_before_sending_no_crop(media_dirs, monkeypatch):
    key = "web:too-large"
    tid = session_store.start_turn(key, "有大图")
    image = ImageAttachment(_image_data(), "image/png")
    session_store.save_turn_images(tid, [image])
    session_store.finish_turn(tid, "收到", session_key=key)
    monkeypatch.setattr(engine_replay, "_IMAGE_WIRE_BYTES", len(image.data) - 1)
    with pytest.raises(engine_replay.ReplayLimitError, match="历史未裁剪、未发送"):
        engine_replay.Replay(key, 0, None).blocks(gemini=True, vision=True, can_read=True)
    assert session_store.load_history(key)[0]["images"]
    assert "没有删减" in describe_llm_error(413, model="gpt-6.2-sol", preserving_history=True)


def test_non_image_bytes_are_not_replayed_as_original_images(media_dirs):
    key = "web:corrupt-image"
    tid = session_store.start_turn(key, "历史图")
    fake = ImageAttachment(base64.b64encode(b"password: synthetic_wrong_bytes").decode(), "image/png")
    session_store.save_turn_images(tid, [fake])
    session_store.finish_turn(tid, "回复", session_key=key)
    blocks = engine_replay.Replay(key, 0, None).blocks(gemini=True, vision=True, can_read=True)
    assert len(blocks) == 1
    assert "格式不可安全读取" in blocks[0]["text"]
    assert "本机原件" not in _rows(blocks)[0]["附件"][0]


@pytest.mark.anyio
async def test_sdk_seed_is_single_message_and_failed_replay_does_not_pin_session(isolated):
    key = "web:replay-start"
    session_store.append(key, "旧对话", "仍应可用")
    session_store.set_chosen_model(key, "gpt-6.2-sol", handoff="full")
    tid = session_store.start_turn(key, "新的问题")
    turn = SharedTurn(key, tid)
    blocks = turn.replay.blocks(gemini=False, vision=True, can_read=True)
    stream = _build_prompt([], "新的问题", [], [], replay_blocks=blocks)
    messages = [part async for part in stream]
    assert len(messages) == 1
    content = messages[0]["message"]["content"]
    assert content[:-1] == blocks
    assert content[-1]["text"] == "[当前真实用户请求]\n新的问题"
    assert "新的问题" not in content[0]["text"]
    await turn.observe(SessionStarted(session_id="not-accepted"))
    await turn.observe(Done(AgentReply("", [], None, True, sdk_session_id="not-accepted")))
    assert session_store.get_sdk_session_id(key) in (None, "")
    await turn.observe(Done(AgentReply("成功", [], None, False, sdk_session_id="accepted")))
    assert session_store.get_sdk_session_id(key) == "accepted"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["missing", "eof", "wrong-route", "wrong-route-resume"])
async def test_gpt_stream_requires_terminal_and_recovers_missing_transcript(isolated, monkeypatch, mode):
    from claude_agent_sdk import ResultMessage, SystemMessage

    from vococo.core import agent

    key, model = "web:replay-sdk", "gpt-6.2-sol"
    session_store.append(key, "保留最早的正文", "对话细节")
    session_store.set_chosen_model(key, model, handoff="full")
    if mode in ("missing", "wrong-route-resume"):
        session_store.set_sdk_session_id(key, "lost")
    tid = session_store.start_turn(key, "新问题")
    turn = SharedTurn(key, tid)
    sent = []

    class Client:
        def __init__(self, options):
            self.resume = options.resume

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def query(self, prompt):
            sent.append((self.resume, prompt if isinstance(prompt, str) else [part async for part in prompt]))

        async def receive_messages(self):
            yield SystemMessage(subtype="init", data={"session_id": self.resume or "new"})
            if self.resume or mode != "eof":
                yield ResultMessage(
                    subtype="error_during_execution" if self.resume else "success", duration_ms=1,
                    duration_api_ms=1, session_id=self.resume or "new", num_turns=1,
                    is_error=bool(self.resume), result="No conversation found" if self.resume else "ok",
                )

    async def fake_prompt(*args, **kwargs):
        return {"append": "测试"}

    monkeypatch.setattr(agent, "ClaudeSDKClient", Client)
    monkeypatch.setattr(agent, "_load_system_prompt", fake_prompt)
    monkeypatch.setattr(agent.settings_store, "vococo_enabled", lambda: False)
    monkeypatch.setattr(agent.settings_store, "effective_external_mcp", lambda: {})
    monkeypatch.setattr(agent.settings_store, "effective_skills", lambda cwd=None: None)
    monkeypatch.setattr(agent.settings_store, "web_providers_raw", lambda: {"codex-gpt": {
        "model": model, "base_url": "https://example.com" if mode.startswith("wrong-route") else "http://127.0.0.1:8317",
        "api_key": "synthetic", "vision": "1",
    }})
    events = agent.stream_turn([], "新问题", model=model, session_key=key, resume=turn.resume,
                               replay=turn.replay, cwd=str(isolated))
    if mode.startswith("wrong-route"):
        with pytest.raises(RuntimeError, match="未发送历史"):
            async for event in events:
                await turn.observe(event)
        assert not sent
        return
    async for event in events:
        await turn.observe(event)
    assert sent[-1][0] is None and "保留最早的正文" in sent[-1][1][0]["message"]["content"][0]["text"]
    if mode == "missing":
        assert [sid for sid, _ in sent] == ["lost", None]
        assert not turn.reply.is_error and session_store.get_sdk_session_id(key) == "new"
    else:
        assert [sid for sid, _ in sent] == [None]
        assert turn.reply.is_error and session_store.get_sdk_session_id(key) is None
