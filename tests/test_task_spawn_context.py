"""后台任务起跑时不继承派发方会话的上下文(审批 / 铃铛要记在任务自己名下)。

2026-10-01 实测:网页会话里 dispatch_session 派出的任务继承了派发方的 clarify 路由,
任务的审批弹到派发方会话、铃铛批准后「请重新执行」也发回派发方,任务本身收不到。
"""
from __future__ import annotations

import pytest

from vococo.core import task_runner
from vococo.core import tasks as bg_tasks
from vococo.core.agent import AgentReply, Done, SessionStarted
from vococo.memory import session_store
from vococo.gateway import clarify
from vococo.tools import danger
from vococo.voice import notify


@pytest.fixture
def env(isolated, monkeypatch):
    monkeypatch.setattr(bg_tasks, "_DB", None)
    task_runner._running.clear()
    yield
    if bg_tasks._DB is not None:
        bg_tasks._DB.close()
        bg_tasks._DB = None


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _noop(*_a, **_k) -> None:
    return None


@pytest.mark.anyio
async def test_dispatched_task_runs_under_its_own_session(env, monkeypatch):
    seen: dict = {}

    async def fake_stream_turn(history, prompt, cwd=None, session_key=None, **kw):
        # 审批闸(danger 的 hook)就在这一层取会话归属
        seen["clarify"] = clarify.current()
        seen["key"] = danger.current_session_key()
        yield Done(AgentReply(text="好了", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(task_runner, "stream_turn", fake_stream_turn)
    monkeypatch.setattr(notify, "on_task_terminal", _noop)

    # 模拟:网页会话这一轮里调 dispatch_session(走真实入口 dispatch → _maybe_start_next)
    ctok = clarify.set_current("web:dispatcher", object(), "chat")
    try:
        task = task_runner.dispatch(title="x", prompt="y", origin="chat",
                                    context_session_key="web:dispatcher")
    finally:
        clarify.reset_current(ctok)
    await task_runner._running[task["id"]]

    assert seen["clarify"] is None
    assert seen["key"] == bg_tasks.session_key(task["id"]) == task["session_key"]
    assert seen["key"].startswith("session:")
    assert seen["key"] != "web:dispatcher"


@pytest.mark.anyio
async def test_task_append_carries_original_limits_without_storing_duplicate_message(env, isolated, monkeypatch):
    prompts = []

    async def fake_stream_turn(history, prompt, **kw):
        prompts.append((prompt, kw.get("task_context")))
        yield Done(AgentReply(text="完成", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(task_runner, "stream_turn", fake_stream_turn)
    monkeypatch.setattr(notify, "on_task_terminal", _noop)
    original_prompt = "迁移背景\n" + "说明" * 1800 + "只离线，不装包。" + "资料" * 1800
    task = task_runner.dispatch(title="迁移", prompt=original_prompt, origin="chat", cwd=str(isolated))
    await task_runner._running[task["id"]]
    await task_runner.append(task["id"], "继续下一批", fresh=True)
    await task_runner._running[task["id"]]
    prompt, original = prompts[-1]
    assert "继续下一批" in prompt and "只离线，不装包" not in prompt
    assert original == original_prompt
    key = task["session_key"]
    assert session_store.load_recent(key)[-1].user == "继续下一批"
    assert task_runner.continuation_context({**task, "origin": "cron"}, key, "最新指令") == ""
    session_store.clear(key)
    assert task_runner.continuation_context(task, key, "全新请求") == ""


@pytest.mark.anyio
@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("switch_early", [False, True])
@pytest.mark.parametrize("target", ["claude-sonnet-5-5", "gpt-6.1-sol"])
async def test_task_model_switch_keeps_old_sdk_session_cleared(
    env, isolated, monkeypatch, is_error, switch_early, target,
):
    async def fake_stream_turn(*args, session_key=None, **kwargs):
        assert kwargs["model"] == "gpt-6.1-sol"
        if switch_early:
            session_store.set_chosen_model(session_key, target)
        yield SessionStarted(session_id="gpt-started")
        if not switch_early:
            session_store.set_chosen_model(session_key, target)
        yield Done(AgentReply(text="完成", tool_calls=[], cost_usd=None,
                              is_error=is_error, sdk_session_id="gpt-finished"))

    monkeypatch.setattr(task_runner, "stream_turn", fake_stream_turn)
    monkeypatch.setattr(notify, "on_task_terminal", _noop)
    task = task_runner.dispatch(title="模型隔离", prompt="任务", origin="chat",
                                model="gpt-6.1-sol", cwd=str(isolated))
    await task_runner._running[task["id"]]
    key = bg_tasks.session_key(task["id"])
    assert bg_tasks.get(task["id"])["status"] == ("failed" if is_error else "done")
    assert session_store.get_chosen_model(key) == target
    assert session_store.get_sdk_session_id(key) == (
        "gpt-finished" if target == "gpt-6.1-sol" else None
    )
