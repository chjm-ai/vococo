"""重启后受控重发网页原消息，保留中断历史。"""
from __future__ import annotations

import json
from contextlib import aclosing

import pytest

from vococo import config
from vococo.core import tasks
from vococo.gateway import core as gateway_core
from vococo.gateway.adapters.base import Incoming
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import agents, notices, session_store
from vococo.tools import selfops


@pytest.fixture
def anyio_backend():
    return "asyncio"


class StubAdapter:
    platform = "web"

    def __init__(self):
        self.sent: list[tuple] = []

    async def send(self, chat_id, text):
        self.sent.append((chat_id, text))

    def make_sink(self, chat_id):
        return object()


@pytest.fixture
def resume_env(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    monkeypatch.setattr(selfops, "RESUME_PATH", isolated / "resume_task.json")
    yield


@pytest.mark.anyio
async def test_interrupted_session_history_survives_self_restart(resume_env, monkeypatch):
    calls = []

    async def fake_converse(key, text, model, sink, **kw):
        calls.append((key, text))

    monkeypatch.setattr(gateway_core, "converse", fake_converse)

    initiator_key = config.resolve_session_key("web", "initiator")
    other_key = config.resolve_session_key("web", "other")

    # 发起重启的会话:本轮已经完整落库(finish_turn),不算中断
    it = session_store.start_turn(initiator_key, "改代码并重启")
    session_store.finish_turn(it, "已改完,准备重启")

    # 被连坐打断的另一个会话:进程退出时正卡在这轮
    session_store.start_turn(other_key, "帮我查一下天气")

    recovered = session_store.recover_interrupted_turns()
    assert len(recovered) == 1
    assert recovered[0]["session_key"] == other_key

    task_data = {
        "platform": "web",
        "chat_id": "initiator",
        "session_key": initiator_key,
        "reason": "test",
        "verify_plan": "确认没崩",
        "rollback_commit": "deadbeef",
    }
    selfops.RESUME_PATH.write_text(json.dumps(task_data), encoding="utf-8")

    adapter = StubAdapter()
    runner = GatewayRunner(adapters=[adapter])

    async def fast_sleep(_):
        return None

    monkeypatch.setattr("vococo.gateway.run.anyio.sleep", fast_sleep)
    await runner._resume_after_restart()

    assert len(calls) == 1 and calls[0][0] == initiator_key
    assert calls[0][1] != "改代码并重启"
    other = session_store.load_history(other_key)
    assert len(other) == 1 and other[0]["id"] == recovered[0]["turn_id"]
    assert "重启" in other[0]["assistant"]


@pytest.mark.anyio
async def test_startup_reviews_text_once_without_browser_or_restart_plan(resume_env, monkeypatch):
    model = "test-model"
    key = config.new_session_key()
    session_store.bind_session(key, agent_id=agents.GENERAL_ID)
    session_store.set_chosen_model(key, model)
    route = gateway_core.sdk_route_fingerprint(model)
    original = session_store.start_turn(key, "帮我查一下天气", retry_model=model, restart_route=route)
    # 旧版只重发状态 0/1；新版登记时即不可按旧规则重发。
    assert session_store._conn().execute("SELECT restart_recovery FROM turns WHERE id=?", (original,)).fetchone()[0] not in (0, 1)

    async def interrupted_again(key, text, model, sink, **kw):
        assert not kw["manual_web"] and kw["restart_retry_of"] == original and not kw["allow_interrupt"]
        assert session_store.start_restart_review(key, original, text, model, route)

    def close_asks(_key):
        pytest.fail("自动重发不应关闭原来的待答提问")

    monkeypatch.setattr(notices, "close_asks_for_session", close_asks)
    monkeypatch.setattr(gateway_core, "converse", interrupted_again)
    first_adapter = WebAdapter()
    GatewayRunner(adapters=[first_adapter])._recover_interrupted_turns()
    assert first_adapter.has_queued(key)

    # 再次启动时旧进程内存队列已消失，但尚未执行的重发请求仍在。
    adapter = WebAdapter()
    runner = GatewayRunner(adapters=[adapter])
    runner._recover_interrupted_turns()
    assert adapter.has_queued(key)
    assert not selfops.RESUME_PATH.exists()

    async def start_server():
        return None

    async def unexpected_message(_chat_id, text, **kwargs):
        pytest.fail(text)

    monkeypatch.setattr(adapter, "_start_server", start_server)
    monkeypatch.setattr(adapter, "send", unexpected_message)
    async with aclosing(adapter.receive()) as inbox:
        await runner._dispatch(adapter, await anext(inbox))

    history = session_store.load_history(key)
    assert len(history) == 2 and history[0]["id"] == original
    assert history[0]["events"][-1]["type"] == "interrupted"
    GatewayRunner(adapters=[adapter])._recover_interrupted_turns()
    assert not adapter.has_queued(key)
    assert not history[-1]["user"] and session_store.retry_text(key, history[-1]["id"], model) is None


@pytest.mark.anyio
async def test_started_outbox_recovers_in_place_without_reissuing_original_message(resume_env, monkeypatch):
    model = "test-model"
    key = config.new_session_key()
    session_store.bind_session(key, agent_id=agents.GENERAL_ID)
    session_store.set_chosen_model(key, model)
    session_store.set_sdk_session_id(key, "original-sdk", expected_model=model)
    text = "查完后发布线上"
    secret = 'fake"credential-for-test'
    monkeypatch.setattr("vococo.tools.danger._known_secret_values", lambda: [secret])

    class SimulatedProcessExit(BaseException):
        pass

    async def interrupted(*args, **kwargs):
        yield gateway_core.ToolFinished("Bash", True, "验收通过：25 项", tool_id="check")
        yield gateway_core.ToolFinished("Read", True, "x" * 490 + secret, tool_id="secret")
        yield gateway_core.TextDelta("待核对：是否已经发布。")
        raise SimulatedProcessExit

    monkeypatch.setattr(gateway_core, "stream_run", interrupted)
    before = WebAdapter()
    conv = config.conversation_id_for_key(key)
    before._outbox.add(key, "request", "fingerprint", Incoming("web", conv, text),
                       {"model": model, "segment": None, "marker": "", "codex_refs": []})
    await before._deliver_outbox_head(key)
    with pytest.raises(SimulatedProcessExit):
        await GatewayRunner(adapters=[before])._dispatch(before, before._inbox.get_nowait())
    original = session_store.latest_user_turn_id(key)
    adapter = WebAdapter()
    runner = GatewayRunner(adapters=[adapter])
    runner._recover_interrupted_turns()
    assert adapter.has_queued(key), "已开始的持久队列纯文本轮应进入只读恢复，而非被跳过"

    from vococo.gateway import restart_review

    async def isolated_turn(history, prompt, **options):
        assert history == [] and "验收通过：25 项" in prompt and text in prompt
        assert "待核对：是否已经发布" in prompt
        assert secret[:10] not in prompt and "可能含凭据" in prompt
        assert options["expected_route"] == gateway_core.sdk_route_fingerprint(model)
        assert options["max_turns"] == 1 and set(options["disallowed_tools"]) == {"WebSearch", "WebFetch"}
        assert not options.get("resume") and not options.get("extra_mcp_servers")
        for name in ("Bash", "Write", "WebFetch", "mcp__vococo__publish_website"):
            result = await options["tool_guard"]({"tool_name": name}, None, None)
            assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        yield gateway_core.Done(gateway_core.AgentReply("25 项验收通过，发布状态未确认。", [], None, False,
                                                        sdk_session_id="isolated-sdk"))

    async def start_server():
        pass

    monkeypatch.setattr(restart_review, "stream_turn", isolated_turn)
    monkeypatch.setattr(adapter, "_start_server", start_server)
    async with aclosing(adapter.receive()) as inbox:
        await runner._dispatch(adapter, await anext(inbox))

    first, review = session_store.load_history(key)
    assert first["id"] == original and first["user"] == text and not review["user"]
    assert "发布状态未确认" in review["assistant"] and "只读" in review["assistant"]
    assert session_store.get_sdk_session_id(key) == "original-sdk"
    assert session_store.external_context_state(key, "original-sdk")[1][0]["id"] == review["id"]
    assert session_store.pending_reviews("session:")[key]
    assert not session_store.pending_restart_retries()
    assert not session_store.retry_text(key, original, model)
    item, = adapter._outbox.items(key)
    assert (item["status"], item["retryable"]) == ("failed", 0)
    assert adapter._outbox.head(key) is None


@pytest.mark.anyio
async def test_superseded_restart_review_closes_its_own_pending_row(resume_env, monkeypatch):
    from vococo.gateway import restart_review

    key = config.resolve_session_key("web", "main")
    model, text = "test-model", "核对上轮结果"
    session_store.set_chosen_model(key, model)
    original = session_store.start_turn(key, text, restart_route=gateway_core.sdk_route_fingerprint(model))
    session_store.recover_interrupted_turns()

    async def result_after_new_turn(*_args):
        session_store.append(key, "新的请求", "新的答复")
        return "过期的核对结果"

    monkeypatch.setattr(restart_review, "_analyze", result_after_new_turn)
    assert await restart_review.converse(key, original, text, model, gateway_core.Sink()) is None
    _, review, newer = session_store.load_history(key)
    assert not review["pending"] and "未完成" in review["assistant"]
    assert newer["assistant"] == "新的答复"
    assert not session_store.external_context_state(key, None)[1]


@pytest.mark.parametrize("key,text,reason", [
    ("web:ordinary", "继续", "no_provenance"),
    ("web:ordinary", "继续", "legacy_provenance"),
    ("web:ordinary", "继续", "route_changed"),
    ("web:ordinary", "继续", "source_access"),
    ("web:ordinary", "继续", "newer"),
    ("web:ordinary", "继续", "model_changed"),
    ("web:ordinary", "继续", "attachment"),
    ("web:ordinary", "继续", "archived"),
    ("web:ordinary", "继续", "free_engine"),
    ("web:ordinary", "/compact", "command"),
    ("task:background", "继续", "task"),
    ("session:background", "继续", "bound_task"),
    ("voice-chat:example", "继续", "voice"),
])
def test_startup_leaves_ineligible_turn_for_manual_followup(resume_env, monkeypatch, key, text, reason):
    session_store.set_chosen_model(key, "other-model" if reason == "model_changed" else "test-model")
    route = None if reason in {"no_provenance", "legacy_provenance"} else gateway_core.sdk_route_fingerprint("test-model")
    original = session_store.start_turn(
        key, text, retry_model=None if reason == "no_provenance" else "test-model", restart_route=route,
        source_access={"source": "server"} if reason == "source_access" else None,
    )
    if reason == "route_changed":
        monkeypatch.setattr(gateway_core.providers, "resolve", lambda model, _: (model, {"ANTHROPIC_BASE_URL": "https://new.invalid"}))
    if reason == "newer":
        session_store.append(key, "更新的消息", "已回复")
    if reason == "bound_task":
        tasks.create("后台任务", text, session_key=key)
    if reason == "attachment":
        assert session_store.save_turn_images(original, [gateway_core.ImageAttachment("aW1hZ2U=", "image/png")])
    if reason == "archived":
        session_store.set_conv_archived(key, True)
    if reason == "free_engine":
        session_store.set_chat_engine(key, "free", "test-model")
    adapter = WebAdapter()
    GatewayRunner(adapters=[adapter])._recover_interrupted_turns()
    assert not adapter.has_queued(key)
    assert not session_store.pending_restart_retries()
    assert session_store.load_history(key)[0]["id"] == original
    assert session_store.load_history(key)[0]["events"][-1]["type"] == "interrupted"
