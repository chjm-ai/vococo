"""强制退出与重启后，在原会话按原样重发持久队列消息。"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import subprocess
import sys
from contextlib import aclosing
from pathlib import Path

import pytest

from vococo import config
from vococo.core import task_runner, tasks
from vococo.gateway import core as gateway_core
from vococo.gateway.adapters.base import Incoming
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import session_store
from vococo.tools import selfops

_MODEL = "test-model"
_TEXT = "根据图片和随附文件读出校验字"
_FILE = b"answer=BLUE-42"
_IMAGE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aZ1kAAAAASUVORK5CYII="
_ROUTE = {"model": _MODEL, "segment": None, "marker": "", "codex_refs": []}
_CUT = 73


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def resume_env(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    monkeypatch.setattr(selfops, "RESUME_PATH", isolated / "resume_task.json")


class StubAdapter:
    platform = "web"

    async def send(self, chat_id, text):
        pytest.fail(text)

    def make_sink(self, chat_id):
        return object()


@pytest.mark.anyio
async def test_explicit_restart_verification_is_separate(resume_env, monkeypatch):
    calls = []

    async def fake_converse(key, text, model, sink, **kwargs):
        calls.append((key, text))

    async def fast_sleep(_):
        pass

    monkeypatch.setattr(gateway_core, "converse", fake_converse)
    monkeypatch.setattr("vococo.gateway.run.anyio.sleep", fast_sleep)
    initiator = config.resolve_session_key("web", "initiator")
    other = config.resolve_session_key("web", "other")
    turn = session_store.start_turn(other, "被打断的消息")
    runner = GatewayRunner([StubAdapter()])
    runner._recover_interrupted_turns()
    selfops.RESUME_PATH.write_text(json.dumps({
        "platform": "web", "chat_id": "initiator", "session_key": initiator,
        "reason": "test", "verify_plan": "确认没崩", "rollback_commit": "deadbeef",
    }), encoding="utf-8")
    await runner._resume_after_restart()
    assert len(calls) == 1 and calls[0][0] == initiator
    assert session_store.load_history(other)[0]["id"] == turn


@pytest.fixture
def dispatched_chat(resume_env, monkeypatch):
    monkeypatch.setattr(tasks, "_DB", None)
    access = {"denied": ["Bash"]}
    task = tasks.create("独立会话", "只核对文件，不要发布", origin="chat", source_access=access)
    assert tasks.set_status(task["id"], "running")
    assert tasks.finish(task["id"], "done", "已核对", "已核对")
    turn = session_store.start_turn(task["session_key"], task["prompt"], source_access=access)
    assert session_store.finish_turn(turn, "已核对", session_key=task["session_key"])
    return task


def _run_process(directory, phase, conv="main"):
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root)}
    result = subprocess.run([sys.executable, __file__, str(directory), phase, conv], cwd=root,
                            env=env, capture_output=True, text=True, timeout=20)
    expected = _CUT if phase in ("first", "interrupt", "terminal", "cancel") else 0
    assert result.returncode == expected, result.stdout + result.stderr


@pytest.mark.parametrize("second", ["complete", "interrupt"])
def test_real_process_loss_resends_original_text_and_attachments_once(resume_env, isolated, second):
    _run_process(isolated, "first")
    _run_process(isolated, second)
    _run_process(isolated, "verify")
    calls = [json.loads(line) for line in (isolated / "model.jsonl").read_text().splitlines()]
    assert len(calls) == 2 and calls[0]["text"] == calls[1]["text"] == _TEXT
    assert calls[0]["image"] == calls[1]["image"] == _IMAGE
    assert calls[0]["file"] == calls[1]["file"] == _FILE.decode()
    assert not calls[0]["recovery"] and "不要重复提交" in calls[1]["recovery"]
    history = session_store.load_history(config.resolve_session_key("web", "main"))
    assert len(history) == 2 and history[0]["events"][-1]["type"] == "interrupted"
    assert (history[-1]["assistant"] == "文件校验字：BLUE-42") == (second == "complete")


@pytest.mark.parametrize("second", ["complete", "interrupt"])
def test_web_followup_in_dispatched_chat_recovers_once(dispatched_chat, isolated, second):
    key = dispatched_chat["session_key"]
    for phase in ("first", second, "verify"):
        _run_process(isolated, phase, key)
    calls = [json.loads(line) for line in (isolated / "model.jsonl").read_text().splitlines()]
    assert len(calls) == 2
    for call in calls:
        assert (call["text"], call["image"], call["file"]) == (_TEXT, _IMAGE, _FILE.decode())
        assert dispatched_chat["prompt"] in call["recovery"]
    assert "不要重复提交" in calls[1]["recovery"]
    prior, original, retry = session_store.load_history(key)
    assert prior["assistant"] == "已核对" and original["events"][-1]["type"] == "interrupted"
    assert (retry["assistant"] == "文件校验字：BLUE-42") == (second == "complete")
    assert tasks.get(dispatched_chat["id"])["status"] == ("done" if second == "complete" else "failed")


@pytest.mark.parametrize("phase,status", [("terminal", "done"), ("cancel", "cancelled")])
def test_dispatched_web_terminal_before_sdk_cleanup(dispatched_chat, isolated, phase, status):
    key = dispatched_chat["session_key"]
    _run_process(isolated, phase, key)
    _run_process(isolated, "verify", key)
    result = tasks.get(dispatched_chat["id"])
    assert result["status"] == status
    assert result["result_full"] == session_store.load_history(key)[-1]["assistant"]


@pytest.mark.anyio
async def test_restart_cleanup_precedes_work_started_during_notifications(dispatched_chat, monkeypatch):
    from vococo.core import dispatch

    monkeypatch.setenv("VOCOCO_TASK_DISPATCH_V2", "1")
    monkeypatch.setattr(dispatch, "wake", lambda: None)
    key = dispatched_chat["session_key"]
    orphan = tasks.create("旧任务", "测试", origin="chat")

    async def notify(task_id):
        assert task_id == orphan["id"]
        dispatch.begin(key, session_store.latest_user_turn_id(key))
        await asyncio.sleep(0)

    monkeypatch.setattr(task_runner.task_events, "emit_terminal", notify)
    await task_runner.heal_after_restart()
    assert dispatch.current(key)["state"] == "active"


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["new_message", "new_task_run"])
async def test_stale_resend_does_not_reopen_completed_task(dispatched_chat, change):
    key = dispatched_chat["session_key"]
    session_store.set_chosen_model(key, _MODEL)
    adapter = WebAdapter()
    adapter._outbox.add(key, "request", "fingerprint", Incoming("web", key, _TEXT), _ROUTE)
    item = adapter._outbox.head(key)["id"]
    assert adapter._outbox.claim(item)
    task_id = dispatched_chat["id"]
    session_store.start_turn(key, _TEXT, restart_route=gateway_core.sdk_route_fingerprint(_MODEL), outbox_id=item,
                             outbox_task_run=session_store.web_task_run(tasks.get(task_id)))
    session_store.recover_interrupted_turns()
    assert adapter._outbox.recover() == 1
    await adapter._pump_outbox()
    inc = adapter._inbox.get_nowait()
    assert inc.restart_retry
    if change == "new_message":
        session_store.append(key, "新指令", "新的结果")
    else:
        assert tasks.set_status(task_id, "running")
        assert tasks.finish(task_id, "done", "新的结果", "已完成")
    previous = tasks.get(task_id)
    await GatewayRunner([adapter])._dispatch(adapter, inc)
    assert tasks.get(dispatched_chat["id"]) == previous


@pytest.mark.parametrize("change,allowed", [
    ({"origin": "voice"}, True), ({"origin": "cron"}, False), ({"relation": "child"}, False),
    ({"execution_profile": "review"}, False), ({"kind": "research"}, False),
])
def test_web_resend_only_extends_to_independent_chats(dispatched_chat, change, allowed):
    assert gateway_core.supports_web_resend({**dispatched_chat, **change}) is allowed


@pytest.mark.anyio
@pytest.mark.parametrize("manual,access", [(False, None), (True, {"cross_session_delivery": True})])
async def test_automatic_instruction_in_dispatched_chat_is_not_armed(dispatched_chat, monkeypatch, manual, access):
    key = dispatched_chat["session_key"]
    calls = []

    async def stream(*args, **kwargs):
        calls.append(kwargs.get("expected_route"))
        yield gateway_core.Done(gateway_core.AgentReply("已执行", [], None, False))

    monkeypatch.setattr(gateway_core, "stream_turn", stream)
    await gateway_core.converse(key, _TEXT, _MODEL, WebAdapter().make_sink(key), manual_web=manual,
                                source_access=access, outbox_id=1)
    assert calls == [None]


@pytest.mark.parametrize("phase,answer", [("terminal", "模型先给终态"), ("cancel", "(上一条回复已被取消)")])
def test_forced_exit_does_not_resend_terminal_result_or_confirmed_cancel(resume_env, isolated, phase, answer):
    _run_process(isolated, phase)
    _run_process(isolated, "verify")
    assert len((isolated / "model.jsonl").read_text().splitlines()) == 1
    original, = session_store.load_history(config.resolve_session_key("web", "main"))
    assert original["assistant"] == answer and not original["pending"]


def _worker_config(directory: Path) -> None:
    config.DATA_DIR = directory / "data"
    config.AGENT_WORKSPACES_DIR = directory / "workspaces"
    config.AI_BRAIN_DIR = directory / "brain"
    config.WEB_AUTH_TOKEN = ""
    for attr in ("IMAGES_DIR", "AUDIO_DIR", "FILES_DIR", "VIDEOS_DIR"):
        setattr(config, attr, config.DATA_DIR / getattr(config, attr).name)


async def _worker(directory: Path, phase: str, conv: str) -> None:
    _worker_config(directory)
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    key = config.resolve_session_key("web", conv)
    if phase in ("first", "terminal", "cancel"):
        session_store.set_chosen_model(key, _MODEL)
        message = Incoming("web", conv, _TEXT,
                           images=[gateway_core.ImageAttachment(_IMAGE, "image/png")],
                           files=[gateway_core.FileAttachment(_FILE, "text/plain", "input.txt")])
        adapter._outbox.add(key, "request", "fingerprint", message, _ROUTE)

    async def no_listener():
        # 模拟网页启动的任务回收；人工追问不能冒充原派单的失败回执。
        notifications = []

        async def record_terminal(task_id):
            notifications.append(task_id)

        task_runner.task_events.register_terminal_handler(record_terminal)
        await task_runner.heal_after_restart()
        assert not notifications

    async def fake_model(history, text, *, images, files, **kwargs):
        assert session_store.active_source_access(key) == {}
        assert kwargs.get("tool_guard") is None  # 重发走原模型执行，不是隔离核对请求。
        assert base64.b64decode(images[0].data)[:8] == b"\x89PNG\r\n\x1a\n"
        with (directory / "model.jsonl").open("a", encoding="utf-8") as log:
            print(json.dumps({"text": text, "image": images[0].data,
                              "file": files[0].data.decode(), "recovery": kwargs.get("task_context", "")}), file=log)
        if phase == "terminal":
            kwargs["on_terminal"]("模型先给终态", False)
        if phase == "cancel":
            if task := tasks.task_for_session(key):
                assert task_runner.cancel(task["id"])
            else:
                assert runner.cancel_turn(key)
        if phase in ("first", "interrupt", "terminal", "cancel"):
            # 模型已经收到原件，但 SDK 收尾并未执行；模拟正式重启的进程硬退出。
            os._exit(_CUT)
        yield gateway_core.Done(gateway_core.AgentReply("文件校验字：" + files[0].data.decode().split("=")[1], [], None, False))

    adapter._start_server = no_listener
    gateway_core.stream_turn = fake_model
    runner._recover_interrupted_turns()
    if phase == "verify":
        assert adapter._outbox.recover() == 0
        assert not adapter._outbox.ready_keys()
        await no_listener()
    else:
        async with aclosing(adapter.receive()) as inbox:
            inc = await asyncio.wait_for(anext(inbox), 3)
            assert inc.restart_retry == (phase in ("complete", "interrupt"))
            await runner._dispatch(adapter, inc)


@pytest.mark.parametrize("condition", ["completed", "canceled", "unbound", "superseded", "already_replayed"])
def test_recovery_does_not_resend_other_messages(resume_env, condition):
    key = config.resolve_session_key("web", "main")
    queue = WebAdapter()._outbox
    queue.add(key, "request", "fingerprint", Incoming("web", "main", _TEXT), _ROUTE)
    item_id = queue.head(key)["id"]
    assert queue.claim(item_id)
    queue.mark_started(item_id)
    route = gateway_core.sdk_route_fingerprint(_MODEL)
    if condition != "unbound":
        turn = session_store.start_turn(key, _TEXT, restart_route=route, outbox_id=item_id)
        if condition in ("completed", "canceled"):
            session_store.finish_turn(turn, "结束", failed=condition == "canceled")
        elif condition == "superseded":
            session_store.append(key, "更新的用户消息", "结果")
        else:
            session_store.recover_interrupted_turns()
            assert session_store.start_turn(key, _TEXT, restart_route=route, outbox_id=item_id, resend_of=turn)
    session_store.recover_interrupted_turns()
    assert queue.recover() == 0 and not queue.ready_keys()
    assert not queue.items(key) if condition in ("completed", "canceled") else queue.items(key)[0]["status"] == "failed"


@pytest.mark.anyio
async def test_recovery_refuses_changed_provider_before_model_call(resume_env, monkeypatch):
    key = config.resolve_session_key("web", "main")
    session_store.set_chosen_model(key, _MODEL)
    adapter = WebAdapter()
    adapter._outbox.add(key, "request", "fingerprint", Incoming("web", "main", _TEXT), _ROUTE)
    item_id = adapter._outbox.head(key)["id"]
    assert adapter._outbox.claim(item_id)
    session_store.start_turn(key, _TEXT, restart_route=gateway_core.sdk_route_fingerprint(_MODEL), outbox_id=item_id)
    session_store.recover_interrupted_turns()
    assert adapter._outbox.recover() == 1
    monkeypatch.setattr(gateway_core.providers, "resolve", lambda model, default: (model, {
        "ANTHROPIC_BASE_URL": "https://changed.invalid",
    }))

    async def unexpected_model(*args, **kwargs):
        pytest.fail("换供应商后不能自动投递")
        yield

    monkeypatch.setattr(gateway_core, "stream_turn", unexpected_model)
    await adapter._pump_outbox()
    await GatewayRunner([adapter])._dispatch(adapter, adapter._inbox.get_nowait())
    assert len(session_store.load_history(key)) == 1
    assert not adapter._outbox.ready_keys()


def test_new_claim_without_turn_returns_to_queue(resume_env):
    key = config.resolve_session_key("web", "main")
    queue = WebAdapter()._outbox
    queue.add(key, "request", "fingerprint", Incoming("web", "main", _TEXT), _ROUTE)
    assert queue.claim(queue.head(key)["id"], linked=True)
    assert queue.recover() == 0
    assert queue.head(key)["status"] == "waiting" and queue.head(key)["recovery_of"] is None


@pytest.mark.anyio
async def test_attachment_prepare_failure_keeps_bytes_and_allows_manual_retry(resume_env, monkeypatch):
    key = config.resolve_session_key("web", "main")
    session_store.set_chosen_model(key, _MODEL)
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    message = Incoming("web", "main", _TEXT, files=[gateway_core.FileAttachment(_FILE, "text/plain", "input.txt")])
    adapter._outbox.add(key, "request", "fingerprint", message, _ROUTE)
    prepare = gateway_core.prepare_turn_attachments

    def disk_failure(*args, **kwargs):
        raise OSError("测试磁盘故障")

    monkeypatch.setattr(gateway_core, "prepare_turn_attachments", disk_failure)
    await adapter._pump_outbox()
    incoming = adapter._inbox.get_nowait()
    adapter._queued_sessions.clear()
    await runner._dispatch(adapter, incoming)
    assert adapter._outbox.attachments(incoming.outbox.id)["files"][0].data == _FILE
    assert adapter._outbox.action(key, "request", "retry")

    async def fake_model(history, text, *, files, **kwargs):
        assert files[0].data == _FILE
        yield gateway_core.Done(gateway_core.AgentReply("成功", [], None, False))

    monkeypatch.setattr(gateway_core, "prepare_turn_attachments", prepare)
    monkeypatch.setattr(gateway_core, "stream_turn", fake_model)
    await adapter._pump_outbox()
    await runner._dispatch(adapter, adapter._inbox.get_nowait())
    assert session_store.load_history(key)[-1]["assistant"] == "成功"


@pytest.mark.anyio
async def test_resent_turn_does_not_take_old_approval_or_full_access(resume_env, monkeypatch):
    from vococo.core import permissions
    from vococo.gateway import clarify
    from vococo.tools import danger

    key = config.resolve_session_key("web", "main")
    session_store.set_permission(key, "full")
    route = gateway_core.sdk_route_fingerprint(_MODEL)
    original = session_store.start_turn(key, _TEXT, restart_route=route, outbox_id=1)
    session_store.recover_interrupted_turns()
    turn = session_store.start_turn(key, _TEXT, restart_route=route, outbox_id=1, resend_of=original)
    assert turn and not permissions.is_full(key)
    token = clarify.set_current(key, StubAdapter(), "main")
    bound = clarify.bind_turn(key, turn, model=_MODEL)

    async def approval(*args, heading):
        assert heading == "重启重发需要单次确认"
        return False

    def must_not_consume(*args):
        pytest.fail("重发轮不应消费旧批准")

    monkeypatch.setattr(danger, "_approve_continuation", approval)
    monkeypatch.setattr(danger, "_take_one_shot", must_not_consume)
    try:
        assert not await danger.require_approval(danger.PUBLISH_REASON, "测试发布")
    finally:
        clarify.unbind_turn(key, turn, bound)
        clarify.reset_current(token)


if __name__ == "__main__":
    asyncio.run(_worker(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
