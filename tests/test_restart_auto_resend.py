"""自重启只运行发起会话的验证计划，不重放被中断的其他会话。"""
from __future__ import annotations

import json

import pytest

from vococo import config
from vococo.gateway import core as gateway_core
from vococo.gateway.run import GatewayRunner
from vococo.memory import session_store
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
