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


def _run_process(directory, phase):
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root)}
    result = subprocess.run([sys.executable, __file__, str(directory), phase], cwd=root,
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


async def _worker(directory: Path, phase: str) -> None:
    _worker_config(directory)
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    key = config.resolve_session_key("web", "main")
    if phase in ("first", "terminal", "cancel"):
        session_store.set_chosen_model(key, _MODEL)
        message = Incoming("web", "main", _TEXT,
                           images=[gateway_core.ImageAttachment(_IMAGE, "image/png")],
                           files=[gateway_core.FileAttachment(_FILE, "text/plain", "input.txt")])
        adapter._outbox.add(key, "request", "fingerprint", message, _ROUTE)

    async def no_listener():
        pass

    async def fake_model(history, text, *, images, files, **kwargs):
        assert kwargs.get("tool_guard") is None  # 重发走原模型执行，不是隔离核对请求。
        assert base64.b64decode(images[0].data)[:8] == b"\x89PNG\r\n\x1a\n"
        with (directory / "model.jsonl").open("a", encoding="utf-8") as log:
            print(json.dumps({"text": text, "image": images[0].data,
                              "file": files[0].data.decode(), "recovery": kwargs.get("task_context", "")}), file=log)
        if phase == "terminal":
            kwargs["on_terminal"]("模型先给终态", False)
        if phase == "cancel":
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
    asyncio.run(_worker(Path(sys.argv[1]), sys.argv[2]))
