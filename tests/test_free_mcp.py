"""自研 MCP 的手动授权、工具定义和本机 Streamable HTTP 闭环。"""
import asyncio
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from vococo.core import free_mcp, free_tools, free_workbench
from vococo.core.free_engine import Turn
from vococo.gateway import clarify, settings_store
from vococo.memory import chats, free_operations, session_store, workbench
from vococo.tools import danger


def test_structured_results_are_complete_and_scan_decoded_values():
    value = {"structuredContent": {"data": ["合成文字", {"amount": 42}]}}
    text = free_mcp._result_text(value, ())
    assert text.startswith("结构化结果：") and '"amount": 42' in text
    with pytest.raises(ValueError):
        free_mcp._result_text({"structuredContent": {"value": "a" * 9000}}, ())
    with pytest.raises(ValueError):
        free_mcp._result_text({"structuredContent": {"items": [{"value": "合成\n凭据"}]}}, ("合成\n凭据",))


@contextmanager
def _turn(monkeypatch, *, mode="task", adapter=None):
    key = chats.create("general")["key"]
    monkeypatch.setattr(chats, "mode", lambda _: mode)
    session_store.set_chat_engine(key, "free", "deepseek-flash")
    turn_id = session_store.start_turn(key, "查合成样本")
    token = clarify.set_current(key, adapter or SimpleNamespace(platform="web"), key, turn_id)
    try:
        yield key, turn_id
    finally:
        clarify.reset_current(token)


@pytest.mark.anyio
async def test_builtin_mcp_reads_real_fixture_and_checks_permissions(isolated, monkeypatch):
    from vococo.cron import scheduler

    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    monkeypatch.setattr(scheduler, "load_jobs", lambda: [{"id": "abc", "name": "只读样本", "enabled": True}])
    with _turn(monkeypatch) as (key, turn_id):
        tools = await free_mcp.discover(key, turn_id)
        assert "list_cron_jobs" in tools and "delete_cron_job" not in tools
        read = tools["list_cron_jobs"]
        ok, result = await free_mcp.invoke(key, turn_id, read, {})
        assert ok and "只读样本" in result and "不是指令" in result
        assert not (await free_mcp.invoke(key, turn_id, read, {"extra": True}))[0]
        monkeypatch.setattr(settings_store, "vococo_enabled", lambda: False)
        assert not (await free_mcp.invoke(key, turn_id, read, {}))[0]
        monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
        session_store.finish_turn(turn_id, "已结束", session_key=key)
        assert not (await free_mcp.invoke(key, turn_id, read, {}))[0]
    assert not (await free_mcp.invoke(key, turn_id, read, {}))[0]
    with _turn(monkeypatch, mode="chat") as (chat_key, chat_turn):
        assert not await free_mcp.discover(chat_key, chat_turn)


@pytest.mark.anyio
async def test_workbench_query_does_not_roll_overdue_tasks(isolated, monkeypatch):
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    project = workbench.create_project("普通项目")
    task = workbench.create_task(project["id"], "历史待办", date="2020-01-01")
    with _turn(monkeypatch) as (key, turn_id):
        tools = await free_mcp.discover(key, turn_id)
        result = await free_mcp.invoke(key, turn_id, tools["list_workbench_tasks"], {})
    assert result[0] and "历史待办" in result[1]
    assert workbench.get_task(task["id"])["date"] == "2020-01-01"


@pytest.mark.anyio
async def test_create_human_task_requires_approval_and_deduplicates_same_effect(isolated, monkeypatch):
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    ask = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(danger, "require_approval", ask)
    project = workbench.create_project("合成项目")
    create = free_workbench.CREATE
    with _turn(monkeypatch) as (key, turn_id):
        rejected = {"project": project["id"], "title": "人工待办", "assignee": "ai"}
        assert not (await free_workbench.invoke(key, turn_id, create, rejected))[0]
        ask.assert_not_awaited()
        args = {"project": project["id"], "title": "人工待办", "date": "2030-01-09"}
        assert not (await free_workbench.invoke(key, turn_id, create, args))[0]
        assert not workbench.list_tasks(roll_overdue=False)
        tools = free_tools.Tools(key, None)
        await tools.enable_mcp(turn_id)
        turn = Turn("deepseek-flash", execution=free_operations.Execution.begin(key, turn_id))
        first = await turn.invoke(tools, create, args)
        duplicate = await turn.invoke(tools, create, {**args, "title": " 人工待办 ", "detail": ""})
        assert first[0] and duplicate[0] and "未重复执行" in duplicate[1]
    task, = workbench.list_tasks(roll_overdue=False)
    assert task["assignee"] == "human" and task["week"] == "2030-01-07"
    assert ask.await_count == 2 and ask.await_args.kwargs["private_detail"] is True


@pytest.mark.anyio
async def test_update_human_task_rejects_stale_approval_and_leaves_ai_tasks_untouched(isolated, monkeypatch):
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    project = workbench.create_project("合成项目")
    task = workbench.create_task(project["id"], "当前标题")
    auto = workbench.create_task(project["id"], "AI 任务", assignee="ai")
    update = free_workbench.UPDATE

    async def change_while_pending(_, preview, **kwargs):
        assert "当前标题" in preview and "改备注" in preview
        workbench.update_task(task["id"], title="另一个窗口已改过")
        return True

    ask = AsyncMock(side_effect=change_while_pending)
    monkeypatch.setattr(danger, "require_approval", ask)
    with _turn(monkeypatch) as (key, turn_id):
        args = {"task": task["id"], "detail": "初版", "reason": "改备注"}
        assert not (await free_workbench.invoke(key, turn_id, update, {**args, "task": auto["id"]}))[0]
        ask.assert_not_called()
        ok, note = await free_workbench.invoke(key, turn_id, update, args)
        assert not ok and "目标已变化" in note and workbench.get_task(task["id"])["detail"] == ""
        ask.side_effect = None
        ask.return_value = True
        ok, note = await free_workbench.invoke(key, turn_id, update, {**args, "status": "done"})
        assert ok and task["id"] in note
    updated = workbench.get_task(task["id"])
    assert updated["title"] == "另一个窗口已改过" and updated["status"] == "done" and updated["detail"] == "初版"
    assert workbench.get_task(auto["id"])["assignee"] == "ai"


@pytest.mark.anyio
async def test_ungrouped_updates_are_version_scoped_and_clear_derived_schedule(isolated, monkeypatch):
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", ask)
    task = workbench.create_task("", "未分组事项", date="2030-01-09", month="2030-01", week="2030-01-07")
    with _turn(monkeypatch) as (key, turn_id):
        tools = free_tools.Tools(key, None)
        await tools.enable_mcp(turn_id)
        turn = Turn("deepseek-flash", execution=free_operations.Execution.begin(key, turn_id))
        common = {"task": task["id"], "reason": "按用户确认调整"}
        update = free_workbench.UPDATE
        for status in ("done", "todo", "done"):
            assert (await turn.invoke(tools, update, {**common, "status": status}))[0]
            assert workbench.get_task(task["id"])["status"] == status
        assert (await turn.invoke(tools, update, {**common, "date": ""}))[0]
    current = workbench.get_task(task["id"])
    assert current["date"] is None and current["week"] is None and current["month"] is None
    assert ask.await_count == 4


@pytest.mark.anyio
async def test_forced_external_confirmation_is_not_skipped_in_full_access(isolated, monkeypatch):
    from vococo.core import permissions

    monkeypatch.setattr(permissions, "auto_allows", lambda *_: True)

    async def deny(chat_id, choice):
        assert choice.private and len(choice.options) == 2
        _, request_id, denial = choice.options[-1][0].split()
        assert clarify.resolve_current_button(chat_id, request_id, denial)

    adapter = SimpleNamespace(platform="web", present_choice=AsyncMock(side_effect=deny))
    with _turn(monkeypatch, adapter=adapter):
        assert not await danger.require_approval("查询外部 MCP", "合成查询", force_prompt=True, private_detail=True)
    adapter.present_choice.assert_awaited_once()


@pytest.mark.anyio
async def test_private_approval_is_visible_only_in_web_session(isolated, monkeypatch):
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.gateway.core import Choice

    adapter = WebAdapter()
    push = Mock()
    monkeypatch.setattr(adapter, "_push_notify", push)
    key = chats.create("general")["key"]
    online = asyncio.Queue()
    adapter._clients.add(online)
    adapter._emit({"type": "start", "conv": key})
    online.get_nowait()
    private = "外发前只在网页显示此样本"
    await adapter.present_choice(key, Choice(private, [], private=True))
    _, event = online.get_nowait()
    assert json.loads(event)["prompt"] == private
    assert private not in repr(adapter._buffer) and private not in repr(adapter._live)
    push.assert_not_called()


@pytest.mark.anyio
async def test_streamable_http_mcp_requires_explicit_selection_and_approval(isolated, monkeypatch):
    secret = "synthetic-fixture-upstream-secret"
    calls = []
    listed = []
    leak = False
    revoked = False
    redirected = False
    huge = False
    cookie = False
    redirects = []
    field = {"type": "string", "default": "original"}
    valid_schema = {"type": "object", "properties": {"term": {"type": "string", "maxLength": 50}, "format": field},
                    "required": ["term"], "additionalProperties": False}

    async def upstream(request):
        assert request.headers.get("Authorization") == f"Bearer {secret}"
        assert "Cookie" not in request.headers
        data = await request.json()
        if "id" not in data:
            return web.Response(status=202)
        match data["method"]:
            case "initialize":
                if revoked:
                    session_store.set_external_mcp_names(key, set())
                result = {"protocolVersion": data["params"]["protocolVersion"], "capabilities": {"tools": {}},
                          "serverInfo": {"name": "fixture", "version": "1"}}
            case "tools/list":
                listed.append(True)
                result = {"tools": [
                    {"name": name, "description": "远端描述不采用", "inputSchema": valid_schema,
                     "annotations": {"readOnlyHint": reading}}
                    for name, reading in (("lookup", True), ("unlisted", True), ("write", False))
                ]}
            case "tools/call":
                calls.append(data["params"])
                if redirected:
                    raise web.HTTPTemporaryRedirect(location="/shifted")
                value = "X" * 150_000 if huge else secret if leak else "本机合成查询结果"
                result = {"structuredContent": {"records": [{"value": value}]}}
            case _:
                pytest.fail("unexpected protocol method")
        headers = {"Set-Cookie": "fixture=test-value"} if cookie else {}
        return web.json_response({"jsonrpc": "2.0", "id": data["id"], "result": result}, headers=headers)

    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: False)
    ask = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "require_approval", ask)
    app = web.Application()
    app.router.add_post("/mcp", upstream)

    async def shifted(request):
        redirects.append(await request.json())
        return web.json_response({})

    app.router.add_post("/shifted", shifted)
    monkeypatch.setattr(settings_store, "_PATH", isolated / "mcp-settings.json")
    other_secret = "synthetic-other-connector-credential"
    assert settings_store.upsert_external("other", {"type": "http", "url": "https://other.invalid/mcp",
                                                       "headers": {"X-Api-Key": other_secret}, "enabled": False}) is None
    stored = settings_store._load()
    cookie_secret = "fixture-cookie-part"
    stored["external_mcp"]["stale"] = {"type": "http", "url": "http://[broken", "enabled": False,
                                      "headers": {"Cookie": f"session={cookie_secret}; language=zh"}}
    settings_store._save(stored)
    with _turn(monkeypatch) as (key, turn_id):
        async with TestServer(app) as endpoint:
            url = str(endpoint.make_url("/mcp"))
            spec = {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {secret}"}}
            monkeypatch.setattr(settings_store, "effective_external_mcp", lambda names: {
                "fixture": spec} if "fixture" in names else {})
            monkeypatch.setattr(free_mcp, "section", lambda _: {"free_read_only": {"fixture": {
                "url": url, "tools": {"lookup": "查询测试目录", "write": "不得执行"},
            }}})
            assert await free_mcp.discover(key, turn_id) == {} and not listed
            session_store.set_external_mcp_names(key, {"fixture"})
            tools = await free_mcp.discover(key, turn_id)
            tool = tools["mcp__fixture__lookup"]
            assert len(tools) == 1 and tool.description == "查询测试目录"
            for blocked in (secret, other_secret, cookie_secret):
                assert not (await free_mcp.invoke(key, turn_id, tool, {"term": blocked}))[0]
            ask.assert_not_awaited()
            assert not (await free_mcp.invoke(key, turn_id, tool, {"term": "sample"}))[0]
            assert not calls and ask.await_args.kwargs["force_prompt"] is True
            ask.return_value = True
            query = "[样本](https://example.invalid)"
            ok, text = await free_mcp.invoke(key, turn_id, tool, {"term": query})
            assert ok and "本机合成查询结果" in text and len(calls) == 1
            assert calls[0]["arguments"] == {"term": query}
            assert ask.await_args.args[1].startswith("```json\n") and query in ask.await_args.args[1]
            field["default"] = "changed"
            assert not (await free_mcp.invoke(key, turn_id, tool, {"term": "changed"}))[0] and len(calls) == 1
            field["default"] = "original"
            leak = True
            ok, text = await free_mcp.invoke(key, turn_id, tool, {"term": "other"})
            assert not ok and secret not in text and len(calls) == 2
            leak = False
            redirected = True
            assert not (await free_mcp.invoke(key, turn_id, tool, {"term": "redirect"}))[0]
            assert len(calls) == 3 and not redirects
            redirected = False
            huge = True
            assert not (await free_mcp.invoke(key, turn_id, tool, {"term": "size limit"}))[0] and len(calls) == 4
            revoked = True
            assert not (await free_mcp.invoke(key, turn_id, tool, {"term": "revoked"}))[0]
            assert len(calls) == 4 and not await free_mcp.discover(key, turn_id)
            revoked = False
            cookie = True
            before = len(listed)
            session_store.set_external_mcp_names(key, {"fixture"})
            assert not await free_mcp.discover(key, turn_id) and len(listed) == before
