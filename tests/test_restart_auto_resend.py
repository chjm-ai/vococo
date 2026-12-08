"""重启后受控重发网页原消息，保留中断历史。"""
from __future__ import annotations

import json
from contextlib import aclosing

import pytest

from vococo import config
from vococo.core import tasks
from vococo.gateway import core as gateway_core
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
async def test_startup_resends_text_once_without_browser_or_restart_plan(resume_env, monkeypatch):
    model = "test-model"
    key = config.new_session_key()
    session_store.bind_session(key, agent_id=agents.GENERAL_ID)
    session_store.set_chosen_model(key, model)
    original = session_store.start_turn(key, "帮我查一下天气", retry_model=model)

    async def interrupted_again(key, text, model, sink, **kw):
        assert kw["manual_web"] and kw["restart_retry_of"] == original and not kw["allow_interrupt"]
        assert session_store.start_turn(key, text, retry_model=model, restart_retry_of=original)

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
    assert session_store.retry_text(key, history[-1]["id"], model) == "帮我查一下天气"


@pytest.mark.parametrize("key,text,reason", [
    ("web:ordinary", "继续", "no_provenance"),
    ("web:ordinary", "继续", "source_access"),
    ("web:ordinary", "继续", "newer"),
    ("web:ordinary", "继续", "model_changed"),
    ("web:ordinary", "/compact", "command"),
    ("task:background", "继续", "task"),
    ("session:background", "继续", "bound_task"),
    ("voice-chat:example", "继续", "voice"),
])
def test_startup_leaves_ineligible_turn_for_manual_followup(resume_env, key, text, reason):
    session_store.set_chosen_model(key, "other-model" if reason == "model_changed" else "test-model")
    original = session_store.start_turn(
        key, text, retry_model=None if reason == "no_provenance" else "test-model",
        source_access={"source": "server"} if reason == "source_access" else None,
    )
    if reason == "newer":
        session_store.append(key, "更新的消息", "已回复")
    if reason == "bound_task":
        tasks.create("后台任务", text, session_key=key)
    adapter = WebAdapter()
    GatewayRunner(adapters=[adapter])._recover_interrupted_turns()
    assert not adapter.has_queued(key)
    assert not session_store.pending_restart_retries()
    assert session_store.load_history(key)[0]["id"] == original
    assert session_store.load_history(key)[0]["events"][-1]["type"] == "interrupted"
