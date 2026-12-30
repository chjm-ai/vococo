"""统一会话续接：真实入队和执行链路，只用临时库与假模型。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from vococo import config
from vococo.core import task_events, task_runner, tasks, worktree
from vococo.core.agent import AgentReply, Done
from vococo.cron import scheduler
from vococo.gateway import clarify, core, web_bridge
from vococo.gateway.adapters.base import Incoming
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import agents, session_store
from vococo.tools import sessions


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def env(isolated, monkeypatch):
    monkeypatch.setattr(config, "CRON_JOBS_PATH", isolated / "cron.json")
    monkeypatch.setattr(config, "MODEL", "fake-model")
    for module, name, value in (
        (tasks, "_DB", None), (sessions, "_queued", {}),
        (task_runner, "_running", {}), (task_runner, "_foreground_scopes", {}),
        (scheduler, "_script_running", set()), (scheduler, "_script_tasks", {}),
        (clarify, "_active_sessions", set()), (clarify, "_by_session", {}),
        (clarify, "_pending", {}), (task_events, "_terminal_handlers", []),
        (task_events, "_subscribers", set()), (task_events, "_started_tasks", set()),
        (task_events, "_main_event_bridge", None),
        (web_bridge, "_dispatch_fn", None), (web_bridge, "_cancel_fn", None),
    ):
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(task_runner, "_maybe_start_next", lambda: None)
    monkeypatch.setattr(task_runner, "cancel_and_wait", AsyncMock(
        side_effect=AssertionError("跨会话指令不能取消原执行")))
    owner = agents.create("续接测试")
    source = config.new_session_key()
    session_store.bind_session(source, agent_id=owner["id"])
    session_store.append(source, "请继续检查", "等待结果")
    adapter = WebAdapter()
    monkeypatch.setattr(adapter, "_emit", lambda event: None)
    web_bridge.register(adapter.inject, lambda _: pytest.fail("不能打断目标"), adapter.inject_by_key)
    state = SimpleNamespace(owner=owner, source=source, adapter=adapter,
                            runner=GatewayRunner([]), calls=[], root=str(isolated))
    install_fake_model(state, monkeypatch)
    yield state
    if tasks._DB is not None:
        tasks._DB.close()
        tasks._DB = None


def install_fake_model(env, monkeypatch):
    async def cwd(*args):
        return env.root

    async def stream(history, text, **kwargs):
        key = kwargs["session_key"]
        env.calls.append((key, text, history))
        row = tasks.task_for_session(key)
        if row:
            assert row["status"] == "running"
            assert row["id"] in task_runner._running
        yield Done(AgentReply(text="续接完成", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(worktree, "execution_cwd", cwd)
    monkeypatch.setattr(worktree, "execution_cwd_for_task", cwd)
    monkeypatch.setattr(core, "stream_turn", stream)


def target_task(env, legacy=False, status="done"):
    row = tasks.create("可续接任务", "原始任务", agent_id=env.owner["id"],
                       cwd=env.root, session_key="task:legacy-continuation" if legacy else None)
    key = row["session_key"]
    session_store.append(key, "原始任务", "原始结果")
    if status != "queued":
        assert tasks.set_status(row["id"], "running")
    if status == "done":
        assert tasks.finish(row["id"], "done", "原始结果", "原始结果")
    return tasks.get(row["id"])


async def send(env, key, instruction="继续核对原始结果"):
    tool = next(tool for tool in sessions.build_tools(env.source, [])
                if tool.name == "continue_session")
    result = await tool.handler({"session_id": key, "instruction": instruction})
    return json.loads(result["content"][0]["text"])


@pytest.mark.anyio
@pytest.mark.parametrize("model", ["agy-trial:test", "codex-native:gpt-6-luna"])
async def test_native_target_rejected_before_queue(env, model):
    key = config.new_session_key()
    session_store.bind_session(key, agent_id=env.owner["id"])
    session_store.append(key, "原问题", "原回复")
    session_store.set_chosen_model(key, model, handoff="fresh")
    result = await send(env, key)
    assert "网页手动发送" in result["error"] and env.adapter._inbox.empty()


@pytest.mark.anyio
async def test_native_continuation_requires_an_existing_acp_binding(env, monkeypatch):
    from vococo.gateway import agy_trial

    key = config.new_session_key()
    session_store.bind_session(key, agent_id=env.owner["id"])
    session_store.set_chosen_model(key, "agy-native:gemini-4-neon", handoff="fresh")
    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    result = await send(env, key)
    assert "没有可恢复" in result["error"] and env.adapter._inbox.empty()


@pytest.mark.anyio
@pytest.mark.parametrize("switch_after_queue", [False, True])
async def test_queued_native_continuation_uses_only_bound_acp_session(env, monkeypatch, switch_after_queue):
    from vococo.gateway import agy_acp, agy_handoff, agy_trial, settings_store

    key = config.new_session_key()
    session_store.bind_session(key, agent_id=env.owner["id"])
    chosen = "agy-native:gemini-4-neon"
    session_store.set_chosen_model(key, chosen, handoff="fresh")
    original_turn = session_store.start_turn(key, "原问题")
    workspace = agy_handoff.prepare(key)["workspace"]
    bound = {"id": "aabbccdd-1111-4444-8888-111122223333", "cwd": workspace, "agent_id": env.owner["id"], "acp": True,
             "segment": session_store.engine_context(key).get("segment")}
    assert session_store.save_agy_native_session(key, chosen, original_turn, bound, previous=None)
    session_store.finish_turn(original_turn, "原回复")
    spec = {"models": {chosen: {"base": "gemini-4-neon", "efforts": ["high"], "default_effort": "high"}}}
    monkeypatch.setattr(agy_trial, "native_spec", AsyncMock(return_value=spec))
    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    seen = []

    async def acp(cwd, timeout, model, prompt, **options):
        assert cwd == workspace and options["session_id"] == bound["id"]
        assert "受控跨会话续接" in prompt and "继续核对原始结果" in prompt
        assert [server["name"] for server in options["extra_servers"]] == ["vococo-web"]
        settings = json.loads(options["settings"])
        assert options["scoped"] and settings["toolPermission"] == "strict"
        assert not settings["allowNonWorkspaceAccess"]
        assert await options["approve"]("unmounted", {}) == "deny"
        seen.append(model)
        yield "session", bound["id"]
        yield "delta", "原生续接完成"
        yield "done", None

    monkeypatch.setattr(agy_acp, "stream_turn", acp)
    assert (await send(env, key))["status"] == "queued"
    if switch_after_queue:
        session_store.set_chosen_model(key, "fake-model", handoff="fresh")
    await env.runner._dispatch(env.adapter, env.adapter._inbox.get_nowait())
    if switch_after_queue:
        assert not seen and not env.calls
        assert "上下文已变化" in session_store.load_recent(env.source)[-1].assistant
        return
    assert seen == ["gemini-4-neon"] and not env.calls
    assert session_store.load_recent(key)[-1].assistant == "原生续接完成"
    assert session_store.agy_native_session(key)["id"] == bound["id"]
    assert "目标已生成回复" in session_store.load_recent(env.source)[-1].assistant


@pytest.mark.anyio
async def test_model_switch_after_queue_notifies_source_without_running(env, monkeypatch):
    events = []
    monkeypatch.setattr(env.adapter, "_emit", events.append)
    original_source = session_store.latest_user_turn_id(env.source)
    key = config.new_session_key()
    session_store.bind_session(key, agent_id=env.owner["id"])
    session_store.append(key, "原问题", "原回复")
    assert (await send(env, key))["status"] == "queued"
    session_store.set_chosen_model(key, "agy-native:test", handoff="fresh")
    await env.runner._dispatch(env.adapter, env.adapter._inbox.get_nowait())
    assert not env.calls and len(session_store.load_history(key)) == 1
    receipts = session_store.external_context_state(env.source, None)[1]
    assert len(receipts) == 1 and "网页手动发送" in receipts[0]["text"]
    assert session_store.latest_user_turn_id(env.source) == original_source
    assert [event["type"] for event in events if event["conv"] == env.source] == ["sync"]


@pytest.mark.anyio
async def test_scoped_delivery_does_not_inherit_full_access(env, monkeypatch):
    from vococo.core import permissions

    key = config.new_session_key()
    session_store.bind_session(key, agent_id=env.owner["id"])
    session_store.append(key, "原问题", "原回复")
    session_store.set_permission(env.source, "full")
    session_store.set_permission(key, "full")
    tool = next(t for t in sessions.build_tools(env.source, [], {"skills": ["pdf"], "mcp": ["demo"]})
                if t.name == "continue_session")
    result = await tool.handler({"session_id": key, "instruction": "继续"})
    assert json.loads(result["content"][0]["text"])["status"] == "queued"
    incoming = env.adapter._inbox.get_nowait()
    assert incoming.source_access["mode"] == "standard"
    observed = []

    async def stream(*args, **kwargs):
        observed.append((permissions.state(key)["mode"], permissions.continuation_auto_allows(key),
                         session_store.active_source_access(key)["capabilities"]))
        yield Done(AgentReply(text="受限续接完成", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(core, "stream_turn", stream)
    await env.runner._dispatch(env.adapter, incoming)
    assert observed == [("standard", True, {"skills": ["pdf"], "mcp": ["demo"]})]
    assert not permissions.continuation_auto_allows(key)
    assert permissions.state(key)["mode"] == "full"  # 只约束本轮，不修改会话的权限设置。


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True], ids=["session", "legacy-task"])
async def test_completed_task_continues_in_same_session_through_gateway(env, legacy, monkeypatch):
    from vococo.tools import selfops

    row = target_task(env, legacy)
    key = row["session_key"]
    restart = AsyncMock()

    async def verify_receipt_before_restart(*args):
        assert "目标已生成回复" in session_store.external_context_state(env.source, None)[1][0]["text"]

    if not legacy:
        restart.side_effect = verify_receipt_before_restart
        monkeypatch.setattr(selfops, "pop_restart_pending", lambda session: session == key or None)
        monkeypatch.setattr(selfops, "exit_for_restart", restart)
    assert key.startswith("task:" if legacy else "session:")
    result = await send(env, key)
    assert result["status"] == "queued" and result["session_id"] == key
    incoming = env.adapter._inbox.get_nowait()
    assert incoming.session_key == key and incoming.source_access["session"] == env.source
    assert incoming.source_access["mode"] == "standard"
    assert tasks.get(row["id"])["status"] == "done"
    await env.runner._dispatch(env.adapter, incoming)
    assert len(env.calls) == 1 and env.calls[0][:2] == (key, incoming.text)
    assert env.calls[0][2][0].assistant == "原始结果"
    assert session_store.load_recent(key)[-1].assistant == "续接完成"
    assert tasks.task_for_session(key)["id"] == row["id"]
    assert tasks.get(row["id"])["result_full"] == "续接完成"
    assert tasks.get(row["id"])["status"] == "done"
    assert row["id"] not in task_runner._running and key not in sessions._queued
    receipts = session_store.external_context_state(env.source, None)[1]
    assert len(receipts) == 1 and "目标已生成回复" in receipts[0]["text"]
    assert restart.await_count == int(not legacy)
    task_runner.cancel_and_wait.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True], ids=["session", "legacy-task"])
@pytest.mark.parametrize("status", ["queued", "running"])
async def test_task_busy_before_send_is_rejected_without_mutation(env, legacy, status):
    row = target_task(env, legacy, status)
    key = row["session_key"]
    before = session_store.load_recent(key)
    result = await send(env, key)
    assert "忙碌" in result["error"] and "status" not in result
    assert tasks.get(row["id"]) == row
    assert session_store.load_recent(key) == before
    assert env.adapter._inbox.empty() and key not in sessions._queued
    assert not env.calls
    task_runner.cancel_and_wait.assert_not_awaited()


def script_target(env):
    job = scheduler.create_job(name="不启动进程", prompt="", schedule={"kind": "webhook"},
                               mode="script", command="true", agent_id=env.owner["id"])
    assert job["conv"].startswith("session:")
    assert tasks.task_for_session(job["conv"]) is None
    return job


@pytest.mark.anyio
@pytest.mark.parametrize("prior_task", [False, True], ids=["script", "agent-to-script"])
async def test_script_does_not_block_manual_outbox_or_replace_reply(env, monkeypatch, prior_task):
    from aiohttp.test_utils import TestClient, TestServer
    from test_web_outbox import app_for, send as web_send

    job = script_target(env)
    key, adapter = job['conv'], env.adapter
    if prior_task:
        row = tasks.create("原定时任务", "核对", origin="cron", job_id=job["id"], session_key=key,
                           cwd=env.root, agent_id=env.owner["id"])
        assert tasks.set_status(row["id"], "running")
        assert adapter._outbox_busy(key)
        assert tasks.finish(row["id"], "done", "原始结果", "原始结果")
    monkeypatch.setattr(config, 'WEB_AUTH_TOKEN', '')
    monkeypatch.setattr(adapter, '_emit', WebAdapter._emit.__get__(adapter))
    monkeypatch.setattr(adapter, '_summarize_title', AsyncMock())
    task_events.register_main_event_bridge(adapter._emit)
    started, release = asyncio.Event(), asyncio.Event()

    async def communicate():
        started.set()
        await release.wait()
        return b'result', None

    process = SimpleNamespace(returncode=0, communicate=communicate)
    monkeypatch.setattr(scheduler, '_start_script_process', AsyncMock(return_value=process))
    script = asyncio.create_task(scheduler._run_script_job(job, None))
    model = core.stream_turn

    async def reply_during_script(*args, **kwargs):
        reply = adapter._live[key]
        release.set()
        await script
        assert adapter._live[key] is reply
        async for event in model(*args, **kwargs):
            yield event

    monkeypatch.setattr(core, "stream_turn", reply_during_script)
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert task_runner.session_busy(key)  # 跨会话指令仍不可打断
        assert key in scheduler.running_script_sessions()
        async with TestClient(TestServer(app_for(adapter))) as client:
            await web_send(client, "confirm", conv=key)
            await adapter._pump_outbox()
            assert not adapter._inbox.empty()
            assert key not in adapter._live
            await env.runner._dispatch(adapter, adapter._inbox.get_nowait())
    finally:
        release.set()
        await script
    assert [call[:2] for call in env.calls] == [(key, "confirm")]
    assert not adapter._outbox.has_waiting(key)
    assert key not in adapter._live and key not in scheduler.running_script_sessions()
    assert [turn.assistant for turn in session_store.load_recent(key)] == ["续接完成", "result"]
    manual, receipt = session_store.load_history(key)
    assert session_store.latest_user_turn_id(key) == manual["id"]
    assert session_store.external_context_state(key, "resume")[1] == [{"id": receipt["id"], "text": "result"}]


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6-luna", None])
async def test_script_continuation_uses_job_model_not_stale_selection(env, monkeypatch, legacy, model):
    from vococo.gateway import settings_store

    script_target(env)
    jobs = scheduler.load_jobs()
    if legacy:
        jobs[0]["conv"] = "task:legacy-model"
        session_store.bind_session(jobs[0]["conv"], agent_id=env.owner["id"])
    jobs[0]["model"] = model
    scheduler.save_jobs(jobs)
    key = jobs[0]["conv"]
    session_store.set_chosen_model(key, "gemini-4-argon")
    env.runner.models[key] = "gemini-4-argon"
    monkeypatch.setattr(settings_store, "get_web_default_model", lambda: "default-model")
    used = []

    async def stream(history, text, **kwargs):
        used.append(kwargs["model"])
        yield Done(AgentReply(text="核对完成", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(core, "stream_turn", stream)
    await env.runner._handle(env.adapter, Incoming(platform="web", chat_id=key, text="确认说话人"))
    assert used == [model or "default-model"]
    assert session_store.get_chosen_model(key) == (model or "default-model")
    assert session_store.load_recent(key)[-1].assistant == "核对完成"


@pytest.mark.anyio
async def test_job_following_unchanged_default_keeps_sdk_context(env, monkeypatch):
    from vococo.gateway import settings_store

    job = script_target(env)
    key = job["conv"]
    monkeypatch.setattr(settings_store, "get_web_default_model", lambda: "default-model")
    session_store.set_chosen_model(key, "default-model")
    session_store.set_sdk_session_id(key, "existing-sdk-session")
    resumes = []

    async def stream(history, text, **kwargs):
        resumes.append(kwargs["resume"])
        yield Done(AgentReply(text="接着核对", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(core, "stream_turn", stream)
    await env.runner._handle(env.adapter, Incoming(platform="web", chat_id=key, text="继续"))
    assert resumes == ["existing-sdk-session"]
    assert session_store.get_sdk_session_id(key) == "existing-sdk-session"


@pytest.mark.anyio
async def test_invalid_unrelated_cron_policy_does_not_block_chat(env):
    job = script_target(env)
    jobs = scheduler.load_jobs()
    jobs[0]["failure_policy"] = "invalid-policy"
    scheduler.save_jobs(jobs)
    session_store.set_chosen_model(env.source, "fake-model")
    await env.runner._handle(env.adapter, Incoming(platform="web", chat_id=env.source, text="继续聊天"))
    assert env.calls[0][:2] == (env.source, "继续聊天")
    assert session_store.get_chosen_model(env.source) == "fake-model"
    assert scheduler.model_for_session(job["conv"]) == ""


@pytest.mark.anyio
@pytest.mark.parametrize("registry", ["_script_running", "_script_tasks"])
async def test_script_without_tasks_row_is_rejected_while_busy(env, registry):
    job = script_target(env)
    key = job["conv"]
    release = asyncio.Event()
    handle = asyncio.create_task(release.wait())
    active = getattr(scheduler, registry)
    if registry == "_script_running":
        active.add(job["id"])
    else:
        active[job["id"]] = handle
    try:
        result = await send(env, key)
        assert "忙碌" in result["error"] and "status" not in result
        assert not handle.done() and not handle.cancelling()
        assert tasks.task_for_session(key) is None
        assert env.adapter._inbox.empty() and key not in sessions._queued
        assert not env.calls
    finally:
        release.set()
        await handle


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True], ids=["session", "legacy-task"])
async def test_target_starts_running_after_enqueue_original_turn_survives(env, monkeypatch, legacy):
    row = target_task(env, legacy)
    key = row["session_key"]
    assert (await send(env, key))["status"] == "queued"
    incoming = env.adapter._inbox.get_nowait()
    entered, release = asyncio.Event(), asyncio.Event()

    async def stream(*args, **kwargs):
        env.calls.append(kwargs["session_key"])
        entered.set()
        await release.wait()
        yield Done(AgentReply(text="原执行正常完成", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(core, "stream_turn", stream)
    # 真人起跑的取消入口也替换为空操作，绝不触及真实执行器或进程。
    task_runner.cancel_and_wait.side_effect = None
    original = asyncio.create_task(env.runner._dispatch(
        env.adapter, Incoming(platform="web", chat_id=key, text="真人先开始一轮")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        task_runner.cancel_and_wait.reset_mock()
        task_runner.cancel_and_wait.side_effect = AssertionError("不能取消原执行")
        await assert_busy_dispatch_preserves_original(env, incoming, row, original)
    finally:
        release.set()
        await asyncio.wait_for(original, 2)
    assert env.calls == [key]
    assert session_store.load_recent(key)[-1].assistant == "原执行正常完成"
    assert tasks.get(row["id"])["status"] == "done"


async def assert_busy_dispatch_preserves_original(env, incoming, row, original):
    key = row["session_key"]
    owner = task_runner._running[row["id"]]
    before = session_store.load_recent(key)
    env.adapter.send = AsyncMock()
    await asyncio.wait_for(env.runner._dispatch(env.adapter, incoming), 2)
    assert "目标忙碌" in env.adapter.send.await_args.args[1]
    assert not original.done() and not original.cancelling()
    assert not owner.done() and not owner.cancelling()
    assert task_runner._running[row["id"]] is owner
    assert tasks.get(row["id"])["status"] == "running"
    assert session_store.load_recent(key) == before and key not in sessions._queued
    task_runner.cancel_and_wait.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("registry", ["_script_running", "_script_tasks"])
async def test_script_becomes_busy_after_enqueue_does_not_start_model(env, registry):
    job = script_target(env)
    key = job["conv"]
    assert (await send(env, key))["status"] == "queued"
    incoming = env.adapter._inbox.get_nowait()
    release = asyncio.Event()
    handle = asyncio.create_task(release.wait())
    if registry == "_script_running":
        scheduler._script_running.add(job["id"])
    else:
        scheduler._script_tasks[job["id"]] = handle
    env.adapter.send = AsyncMock()
    try:
        await env.runner._dispatch(env.adapter, incoming)
        assert "目标忙碌" in env.adapter.send.await_args.args[1]
        assert not handle.done() and not handle.cancelling()
        assert tasks.task_for_session(key) is None and not env.calls
        assert key not in sessions._queued
        assert session_store.load_recent(key) == []
    finally:
        release.set()
        await handle


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True], ids=["session", "legacy-task"])
async def test_busy_after_gateway_check_is_rejected_by_execution_guard(env, monkeypatch, legacy):
    row = target_task(env, legacy)
    key = row["session_key"]
    assert (await send(env, key))["status"] == "queued"
    incoming = env.adapter._inbox.get_nowait()
    release = asyncio.Event()
    handle = asyncio.create_task(release.wait())
    before = session_store.load_recent(key)

    async def cwd(*args):
        # 网关检查已通过，模拟等待工作目录期间另一个执行先抢到目标。
        assert tasks.set_status(row["id"], "running")
        task_runner._running[row["id"]] = handle
        return env.root

    monkeypatch.setattr(worktree, "execution_cwd_for_task", cwd)
    env.adapter.send = AsyncMock()
    try:
        await env.runner._dispatch(env.adapter, incoming)
        assert "目标忙碌" in env.adapter.send.await_args.args[1]
        assert not handle.done() and not handle.cancelling()
        assert task_runner._running[row["id"]] is handle
        assert tasks.get(row["id"])["status"] == "running"
        assert session_store.load_recent(key) == before and not env.calls
        assert key not in sessions._queued
        task_runner.cancel_and_wait.assert_not_awaited()
    finally:
        release.set()
        await handle
