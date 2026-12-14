"""自研 MCP 的手动授权、工具定义和本机 Streamable HTTP 闭环。"""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from vococo.core import free_mcp
from vococo.gateway import clarify, settings_store
from vococo.memory import chats, session_store
from vococo.tools import danger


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
    emit, push = Mock(), Mock()
    monkeypatch.setattr(adapter, "_emit", emit)
    monkeypatch.setattr(adapter, "_push_notify", push)
    key = chats.create("general")["key"]
    await adapter.present_choice(key, Choice("外发前只在网页显示此样本", [], private=True))
    assert emit.call_args.args[0]["prompt"] == "外发前只在网页显示此样本"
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
                result = {"content": [{"type": "text", "text": value}]}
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
