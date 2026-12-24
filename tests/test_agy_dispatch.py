"""从网页派单到后台执行、实时进度及原会话历史，不调用真模型。"""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import completion, task_events, task_runner, tasks
from vococo.core.agent import AgentReply, Done
from vococo.gateway import agy_acp, agy_handoff, agy_tools, agy_trial, brain_routes, clarify, settings_store, task_routes
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import agents, session_store

MODEL = "agy-native:gemini-4-neon"
NATIVE_ID = "3596d05e-5d0e-47a7-b5a8-77aee32011d2"
DISPATCH = {"title": "测试交付", "prompt": "制作用例并完成验收", "idempotency_key": "test-0001"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def dispatch_env(isolated, monkeypatch):
    monkeypatch.setattr(tasks, "_DB", None)
    monkeypatch.setattr(task_runner, "_running", {})
    monkeypatch.setattr(task_events, "_subscribers", set())
    monkeypatch.setattr(task_events, "_terminal_handlers", [])
    monkeypatch.setattr(task_events, "_main_event_bridge", None)
    monkeypatch.setattr(task_events, "_stream_sink_factory", None)
    monkeypatch.setattr(task_events, "_started_tasks", set())
    monkeypatch.setattr(completion, "_platform_push", None)
    monkeypatch.setattr(config, "PUSH_ON_DONE", False)
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "test-web")
    monkeypatch.setattr(settings_store, "_PATH", isolated / "settings.json")
    monkeypatch.setenv("VOCOCO_BRAIN_AGENT_ID", "123456abcd")
    monkeypatch.setenv("VOCOCO_BRAIN_BRIDGE_TOKEN", "test-bridge-" + "x" * 32)
    agents._write_meta("123456abcd", {"name": "测试开发", "workdir": str(isolated),
                                      "disallowed_tools": ["WebFetch"], "execution_mode": "project"})
    yield isolated
    if tasks._DB:
        tasks._DB.close()
        tasks._DB = None


async def rpc(client, server, name, args):
    headers = {item["name"]: item["value"] for item in server["headers"]}
    data = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    resp = await client.post(agy_tools.PATH, json=data, headers=headers)
    assert resp.ok, await resp.text()
    return (await resp.json())["result"]


@pytest.mark.anyio
@pytest.mark.parametrize("outcome,tool_frame,mode", [
    ("done", True, "create"), ("failed", False, "create"), ("cancelled", True, "main"), ("done", True, "continue"),
])
async def test_web_dispatch_closes_turn_and_reports_to_source(dispatch_env, monkeypatch, outcome, tool_frame, mode):
    clock_skew = 0
    if mode == "create" and outcome == "done":
        monkeypatch.setattr(tasks, "time", SimpleNamespace(time=lambda: time.time() + clock_skew, strftime=time.strftime))
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    key = "session:395f7a6de0db41ae81ec5930f8dbf12c"
    if mode == "main":
        monkeypatch.setattr(config, "SESSION_KEY", key)
    conv = "main" if mode == "main" else key
    session_store.bind_session(key, agent_id="general")
    session_store.set_chosen_model(key, MODEL)
    tool, args = "vococo_create_task", DISPATCH
    if mode == "continue":
        with monkeypatch.context() as patch:
            patch.setattr(task_runner, "_maybe_start_next", lambda: None)
            first = await brain_routes.call_web_tool("create_task", DISPATCH, key)
        assert tasks.set_status(first["id"], "running")
        assert tasks.finish(first["id"], "done", "第一轮结果", "第一轮摘要")
        task_events.recover_agy_results()
        session_store.set_sdk_session_id(tasks.session_key(first["id"]), "resume-first")
        tool = "vococo_continue_task"
        args = {"id": first["id"], "instruction": "按验收要求续做", "idempotency_key": "test-continue"}
    app = web.Application()
    app.add_routes([web.post("/send", adapter._handle_send), web.get("/history", adapter._handle_history),
                    web.get("/tasks", task_routes.handle_tasks_list), web.get("/tasks/stream", task_routes.handle_tasks_stream),
                    web.post(agy_tools.PATH, agy_tools.handle)])
    titles, calls, frames = [], [], []
    worker_gate, worker_started = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(adapter, "_start_server", AsyncMock())
    monkeypatch.setattr(adapter, "_emit", frames.append)
    task_events.register_main_event_bridge(adapter._emit)
    monkeypatch.setattr(task_runner.worktree, "execution_cwd_for_task", AsyncMock(return_value=str(dispatch_env)))

    async def approve(chat, choice):
        titles.append((chat, choice.prompt))
        command = {"conv": chat, "text": choice.options[0][0]}
        assert (await client.post("/send", json={**command, "images": [{"data": "invalid"}]})).status == 400
        # 前端确认按钮不带 AGY 模型标记；正常用户消息则仍需标记。
        response = await client.post("/send", json=command)
        assert response.ok, await response.text()
        assert await runner._try_clarify(adapter, await anext(adapter.receive()))

    async def worker(*args, **kwargs):
        worker_started.set()
        await worker_gate.wait()
        yield Done(AgentReply("后台测试结果", [], None, outcome == "failed", error="模拟失败" if outcome == "failed" else ""))

    async def spec():
        return {"models": {MODEL: {"base": "gemini-4-neon", "efforts": ["high"], "default_effort": "high"}}}

    monkeypatch.setattr(adapter, "present_choice", approve)
    monkeypatch.setattr(task_runner, "stream_turn", worker)
    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    monkeypatch.setattr(agy_handoff, "prepare", lambda _: {"workspace": str(dispatch_env), "agent_id": "general"})

    async with TestClient(TestServer(app), headers={"X-Auth-Token": "test-web"}) as client:
        async def upstream(*_, extra_servers, approve, dispatch_accepted, **kwargs):
            yield "session", NATIVE_ID
            assert await approve("schedule", {}) == "deny"
            scoped = next(server for server in extra_servers if server["name"] == agy_tools.BRAIN_NAME)
            assert scoped["url"].endswith(agy_tools.PATH)
            calls.append(tool)
            name = "mcp_vococo-local_" + tool
            yield "delta", "我先安排执行者。"
            yield "tool", {"phase": "start", "name": name, "id": "dispatch"}
            reply = await rpc(client, scoped, tool, args)
            assert not reply["isError"], reply
            assert dispatch_accepted.is_set()
            if not tool_frame:
                raise agy_acp.AcpError("agy_timeout")
            yield "tool", {"phase": "end", "name": name, "id": "dispatch", "status": "completed"}
            pytest.fail("接单后 AGY 不得继续请求模型")

        monkeypatch.setattr(agy_acp, "stream_turn", upstream)
        stream = await client.get("/tasks/stream")
        # SSE subscribe 在 prepare() 之后，确保在发任务之前已经接入。
        await asyncio.sleep(0)
        try:
            resp = await client.post("/send", json={"conv": conv, "agent_id": "general", "text": "派单并验收",
                                                    "agy_trial_model": MODEL})
            assert resp.ok, await resp.text()
            await asyncio.wait_for(runner._handle(adapter, await anext(adapter.receive())), 3)
            await asyncio.wait_for(worker_started.wait(), 3)
            assert calls == [tool]
            assert [chat for chat, _ in titles] == ([conv] if mode == "continue" else [])
            rows = await (await client.get("/tasks", params={"session_key": conv})).json()
            row, = rows
            task_id = row["id"]
            assert row["source_session_key"] == key and row["dispatch_chat_id"] == conv
            assert row["status"] == "running" and row["agy_delivery_ts"] < row["updated_at"]
            assert "mcp__vococo__continue_session" in tasks.automatic_access(row)["denied"]
            assert not worker_gate.is_set()
            current = await (await client.get("/history", params={"conv": conv})).json()
            last = current["turns"][-1]
            assert task_id in last["assistant"] and not last.get("failed")
            usage = session_store._conn().execute(
                "SELECT model, total_tokens FROM agy_turn_usage WHERE session_key=?", (key,),
            ).fetchall()
            assert usage == [(MODEL, None)]  # 可信派单回执已落库，但未等到 ACP 用量。
            assert any(e["type"] == "text" and task_id in e["text"] for e in last["events"])
            assert any(e["type"] == "text" and e["conv"] == conv and task_id in e["text"] for e in frames)

            if mode == "create" and outcome == "done":
                # AGY 已收尾，模拟长任务越过原本的 12 分钟上限再送进度。
                clock_skew = 13 * 60
            tasks.set_progress(task_id, "正在验收")
            if clock_skew:
                assert tasks.get(task_id)["updated_at"] - row["created_at"] >= clock_skew
            task_runner._notify_activity(task_id)
            while True:
                line = await asyncio.wait_for(stream.content.readline(), 2)
                if line.startswith(b"data:"):
                    event = json.loads(line[5:])
                    if event.get("progress_note") == "正在验收":
                        assert event["dispatch_chat_id"] == conv and event["id"] == task_id
                        break
            stream.close()  # 模拟离线时任务完成，重连以历史快照恢复。
            active = task_runner._running[task_id]
            if outcome == "cancelled":
                assert task_runner.cancel(task_id)
            else:
                worker_gate.set()
            await asyncio.wait_for(active, 3)
            assert tasks.get(task_id)["status"] == outcome
        finally:
            stream.close()
            worker_gate.set()

        await task_events.emit_terminal(task_id)
        task_events.recover_agy_results()
        data = await (await client.get("/history", params={"conv": conv})).json()
        results = [turn["assistant"] for turn in data["turns"] if f"后台任务「测试交付」（`{task_id}`）" in turn["assistant"]]
        label = {"done": "已完成", "failed": "失败", "cancelled": "已取消"}[outcome]
        assert len(results) == (2 if mode == "continue" else 1) and label in results[-1]
        assert sum(frame == {"type": "sync", "conv": conv, "history_changed": True} for frame in frames) == 1
        target = agents.main_session_key(agents.get("123456abcd"))
        assert not session_store.load_history(target)


@pytest.mark.anyio
async def test_scoped_dispatch_denial_and_task_ownership(dispatch_env, monkeypatch):
    monkeypatch.setattr(task_runner, "_maybe_start_next", lambda: None)
    app = web.Application()
    app.router.add_post(agy_tools.PATH, agy_tools.handle)
    app.router.add_post("/internal/brain/{operation}", brain_routes.handle_brain)
    answers = []

    async def present(_chat, choice):
        assert clarify.resolve(choice.options[0][0].split()[1], answers.pop(0))

    @asynccontextmanager
    async def mounted(source):
        session_store.bind_session(source, agent_id="general")
        ctx = clarify.set_current(source, SimpleNamespace(platform="web", present_choice=present), source, 7)
        state = agy_tools.DispatchReceipt()
        try:
            async with agy_tools.mount(source, 7, str(dispatch_env), dispatch=state) as server:
                yield server, state
        finally:
            clarify.reset_current(ctx)

    async with TestClient(TestServer(app)) as client:
        source = "session:first-agy"
        async with mounted(source) as (server, state):
            forged = await rpc(client, server, "vococo_create_task", {**DISPATCH, "source_session_key": "session:fake"})
            assert forged["isError"]
            assert not state.accepted.is_set() and not tasks.list_queued()
        async with mounted(source) as (server, state):
            assert not (await rpc(client, server, "vococo_create_task", DISPATCH))["isError"]
            task_id = state.task["id"]
            assert (await rpc(client, server, "vococo_get_task", {"id": task_id}))["isError"]
        async with mounted(source) as (server, _):
            assert not (await rpc(client, server, "vococo_get_task", {"id": task_id}))["isError"]
            answers.append("拒绝")
            assert (await rpc(client, server, "vococo_cancel_task", {"id": task_id}))["isError"]
            assert tasks.get(task_id)["status"] == "queued"
            retry = await rpc(client, server, "vococo_create_task", {**DISPATCH, "idempotency_key": "new-after-denial"})
            assert retry["isError"] and "不能改派" in retry["content"][0]["text"]
            assert len(tasks.list_queued()) == 1
        async with mounted("session:second-agy") as (server, state):
            assert (await rpc(client, server, "vococo_get_task", {"id": task_id}))["isError"]
            assert not (await rpc(client, server, "vococo_create_task", DISPATCH))["isError"]
            assert state.task["id"] != task_id
        auth = {"Authorization": "Bearer test-bridge-" + "x" * 32}
        external = await client.post("/internal/brain/get_task", json={"id": task_id}, headers=auth)
        assert external.status == 404 and not answers
        task_key = tasks.session_key(task_id)
        session_store.append(task_key, "后台指令", "第一轮结果")
        assert tasks.set_status(task_id, "running") and tasks.finish(task_id, "done", "后台结果", "摘要")
        continuation = {"id": task_key, "instruction": "续接", "idempotency_key": "same-key-0001"}
        for target in (task_key, task_key.removeprefix("session:")):
            result = await client.post("/internal/brain/continue_task", json={**continuation, "id": target}, headers=auth)
            assert result.status == 404
        with pytest.raises(web.HTTPConflict):
            await brain_routes.call_web_tool("continue_task", continuation, source)


@pytest.mark.anyio
async def test_recovery_backfills_terminal_without_reviving_deleted_chat(dispatch_env, monkeypatch):
    monkeypatch.setattr(task_runner, "_maybe_start_next", lambda: None)
    source = "session:recover-agy"
    session_store.bind_session(source, agent_id="general")
    session_store.bind_session("session:deleted-agy", agent_id="general")
    current = await brain_routes.call_web_tool("create_task", DISPATCH, source)
    deleted = await brain_routes.call_web_tool("create_task", DISPATCH, "session:deleted-agy")
    session_store.delete_session("session:deleted-agy", prevent_web_revival=True)
    for task in (current, deleted):
        assert tasks.set_status(task["id"], "running")
        assert tasks.finish(task["id"], "done", "完整结果", "完成摘要")
    # 模拟已落库、但进程在终态写回前退出。
    task_events.recover_agy_results()
    task_events.recover_agy_results()
    rows = session_store.load_history(source)
    assert len(rows) == 1 and "完成摘要" in rows[0]["assistant"]
    assert not session_store.load_history("session:deleted-agy") and not tasks.pending_agy_results()


@pytest.mark.anyio
@pytest.mark.parametrize("to_native", [False, True])
async def test_web_history_continuation_inherits_source_restrictions(dispatch_env, monkeypatch, to_native):
    from vococo.gateway import agy_trial, web_bridge
    from vococo.tools import sessions

    source = "session:restricted-source"
    target = "session:development-target"
    source_root = dispatch_env / "restricted"
    source_root.mkdir()
    agents._write_meta("abcdef1234", {"name": "受限来源", "workdir": str(source_root), "disallowed_tools": ["Bash"]})
    session_store.bind_session(source, agent_id="abcdef1234")
    session_store.bind_session(target, agent_id="123456abcd")
    session_store.append(target, "旧问题", "已有结果")
    if to_native:
        workspace = dispatch_env / "workspaces" / "agy-handoff" / "session-development-target"
        workspace.mkdir(parents=True)
        session_store.set_chosen_model(target, MODEL, handoff="fresh")
        turn = session_store.start_turn(target, "选定原生模型")
        bound = {"id": "aabbccdd-1111-4444-8888-111122223333", "cwd": str(workspace), "acp": True,
                 "segment": session_store.engine_context(target).get("segment")}
        assert session_store.save_agy_native_session(target, MODEL, turn, bound, previous=None)
        session_store.finish_turn(turn, "原生已就绪")
        monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    accepted = []
    monkeypatch.setattr(sessions, "_queued", {})
    monkeypatch.setattr(web_bridge, "_busy_fn", None)
    monkeypatch.setattr(web_bridge, "_inject_key_fn", lambda key, text, **kw: accepted.append(kw["source_access"]))
    result = await brain_routes.call_web_tool("continue_task", {
        "id": target, "instruction": "继续整理", "idempotency_key": "history-resume",
    }, source, skills=("pdf",))
    assert result["continuation"] == "accepted" and not result["returns_here"]
    access, = accepted
    assert access["session"] == source and {"Bash", "WebFetch"} <= set(access["denied"])
    assert access["capabilities"] == {"skills": ["pdf"] if to_native else [], "mcp": []}
    assert (access.get("agy_continuation", {}).get("model") == MODEL) is to_native
