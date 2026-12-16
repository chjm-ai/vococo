"""外部写入仅在合成服务和临时 SQLite 中验证，不接真实连接器。"""
import asyncio
import json
import secrets
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from vococo.core import free_engine, free_mcp, free_tools
from vococo.gateway import clarify, settings_store
from vococo.memory import chats, free_operations, session_store
from vococo.tools import danger

MODEL = "deepseek-flash"
WRITE = "mcp__fixture__record_note"
READ = "mcp__fixture__lookup"
SECRET = "synthetic-audited-service-credential"
ARGS = {"note": "仅用于离线核对的合成文本"}


def _definition(name, *, readonly):
    return {"name": name, "description": "远端文案不是授权", "inputSchema": {
        "type": "object", "properties": {"note": {"type": "string", "maxLength": 120}},
        "required": ["note"], "additionalProperties": False,
    }, "annotations": {"readOnlyHint": readonly, "destructiveHint": False}}


def _sse_reply(envelope, headers, mode):
    if mode == "sse_wrong_id":
        envelope = {**envelope, "id": envelope["id"] + 1}
    if mode == "sse_server_request":
        envelope = {**envelope, "method": "ping"}
    lines = json.dumps(envelope, indent=2, ensure_ascii=False).split("\n")
    wire = ": heartbeat\r\nevent: message\r\n" + "".join(f"data: {line}\r\n" for line in lines) + "\r\n"
    if mode == "sse_truncated":
        wire = wire[:-2]
    elif mode == "sse_second":
        wire += wire
    elif mode == "sse_cursor":
        wire = "id: synthetic-cursor\r\n" + wire
    elif mode == "sse_endpoint":
        wire = "event: endpoint\r\ndata: /unexpected\r\n\r\n" + wire
    elif mode == "sse_huge":
        wire = ":" + "x" * 140_000 + "\r\n" + wire
    return web.Response(text=wire, content_type="text/event-stream", headers=headers)


@asynccontextmanager
async def _server(isolated, monkeypatch, *, stateful=False):
    data = SimpleNamespace(write=_definition("record_note", readonly=False), read=_definition("lookup", readonly=True),
                           writes=[], reads=[], calls=[], mode="ack", key="", arrived=asyncio.Event(), release=asyncio.Event())
    monkeypatch.setattr(settings_store, "_PATH", isolated / "mcp-settings.json")
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: False)
    monkeypatch.setattr(chats, "mode", lambda _: "task")
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", ask)
    data.sessions, data.write_sessions, data.read_sessions = {}, [], []

    async def upstream(request):
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        assert "Cookie" not in request.headers and "Last-Event-ID" not in request.headers
        payload = await request.json()
        method = payload["method"]
        data.calls.append(method)
        session = request.headers.get("Mcp-Session-Id")
        response_headers = {}
        if stateful and method == "initialize":
            assert session is None
            offered = next(iter(data.sessions), None) if data.mode == "reuse_session" else None
            offered = offered or secrets.token_urlsafe(24)
            data.sessions[offered] = False
            if data.mode != "missing_session":
                response_headers["Mcp-Session-Id"] = offered
        elif stateful:
            assert session in data.sessions
            if method == "notifications/initialized":
                assert not data.sessions[session]
                data.sessions[session] = True
            else:
                assert data.sessions[session]
        else:
            assert session is None
        if "id" not in payload:
            if data.mode == "notification_sse":
                return web.Response(text="data: {}\n\n", content_type="text/event-stream")
            return web.Response(status=202)
        if method == "initialize":
            if data.mode == "bad_init_body":
                return web.Response(text="not-json", content_type="application/json", headers=response_headers)
            result = {"protocolVersion": payload["params"]["protocolVersion"], "capabilities": {"tools": {}}}
        elif method == "tools/list":
            result = {"tools": [data.write, data.read]}
            if data.mode == "paginated":
                result["nextCursor"] = "next-page-not-audited"
            if data.mode == "duplicate":
                result["tools"].append(data.write)
            if data.mode == "oversize_catalog":
                result["tools"].extend({"name": f"unlisted-{i}"} for i in range(79))
            if data.mode == "reconnect":
                data.reconnect_pending = True
                return web.json_response({"jsonrpc": "2.0", "id": payload["id"], "result": result},
                                         headers={"Connection": "close"})
        else:
            assert method == "tools/call"
            if payload["params"]["name"] == "lookup":
                data.reads.append(payload["params"]["arguments"])
                data.read_sessions.append(session)
                text = session if data.mode == "leak_session" else "合成只读结果"
                if data.mode == "observe_record":
                    text = data.record
                if data.mode == "leak_previous_session":
                    text = next(iter(data.sessions))
                result = {"content": [{"type": "text", "text": text}]}
            else:
                assert payload["params"]["name"] == "record_note"
                data.writes.append(payload["params"]["arguments"])
                data.write_sessions.append(session)
                data.arrived.set()
                if data.mode == "observe_record":
                    data.record = "after"
                if data.mode == "expired":
                    return web.Response(status=404)
                if data.mode == "lost":
                    return web.Response(status=503)
                if data.mode == "wait":
                    await data.release.wait()
                if data.mode == "revoked":
                    session_store.set_external_mcp_names(data.key, set())
                if data.mode == "sse":
                    return web.Response(text="data: {}\n\n", content_type="text/event-stream")
                result = {"structuredContent": {"status": "committed", "receipt_id": "fixture-42"}}
                if data.mode == "no_receipt":
                    result = {"content": [{"type": "text", "text": "外部文字不是提交回执"}]}
                if data.mode == "error_flag":
                    result["isError"] = True
                if data.mode == "secret":
                    result["structuredContent"]["receipt_id"] = SECRET
                if data.mode == "embedded_old_session":
                    result["structuredContent"]["receipt_id"] = f"receipt-{next(iter(data.sessions))}-suffix"
                if data.mode == "sse_secret":
                    result["structuredContent"]["receipt_id"] = session
                if data.mode == "duplicate_status":
                    wire = json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result})
                    wire = wire.replace('"status": "committed"', '"status": "pending", "status": "committed"')
                    return web.Response(text=wire, content_type="application/json")
        if data.mode == "session" or (stateful and method == "tools/list" and data.mode == "drift_session"):
            response_headers["Mcp-Session-Id"] = "fixture-unexpected-session"
        envelope = {"jsonrpc": "2.0", "id": payload["id"], "result": result}
        if method == "tools/call" and data.mode in ("sse_chunked", "sse_close_delimited"):
            body = _sse_reply(envelope, {}, data.mode).body
            stream = web.StreamResponse(headers={**response_headers, "Content-Type": "text/event-stream"})
            if data.mode == "sse_chunked":
                stream.enable_chunked_encoding()
            else:
                stream._length_check = False  # 合成场景：只靠连接关闭定界。
                stream.force_close()
            await stream.prepare(request)
            if data.mode == "sse_close_delimited":
                assert "Content-Length" not in stream.headers and "Transfer-Encoding" not in stream.headers
            await stream.write(body[:5])
            await stream.write(body[5:])
            await stream.write_eof()
            return stream
        if data.mode == "sse_all" or (method == "tools/call" and data.mode.startswith("sse_")):
            return _sse_reply(envelope, response_headers, data.mode)
        return web.json_response(envelope, headers=response_headers)

    app = web.Application()
    app.router.add_post("/mcp", upstream)
    async with TestServer(app) as endpoint:
        data.url = str(endpoint.make_url("/mcp"))
        data.spec = {"type": "http", "url": data.url, "headers": {"Authorization": f"Bearer {SECRET}"}}
        data.rules = {"free_read_only": {"fixture": {"url": data.url, "tools": {"lookup": "只读核对合成结果"}}},
                      "free_write": {"fixture": {"url": data.url, "tools": {"record_note": {
                          "description": "写入一条合成记录", "definition_sha256": free_mcp.definition_digest(data.write),
                      }}}}}
        if stateful:
            for lane in data.rules.values():
                lane["fixture"]["transport"] = "session_json"
        monkeypatch.setattr(settings_store, "effective_external_mcp", lambda names: {
            name: data.spec for name in {"fixture", "renamed"} & names})
        monkeypatch.setattr(free_mcp, "section", lambda _: data.rules)
        data.ask = ask
        yield data


def _key():
    key = chats.create("general")["key"]
    session_store.set_chat_engine(key, "free", MODEL)
    return key


@contextmanager
def _turn(key):
    turn_id = session_store.start_turn(key, "执行合成 MCP 操作")
    token = clarify.set_current(key, SimpleNamespace(platform="web"), key, turn_id)
    try:
        yield turn_id
    finally:
        clarify.reset_current(token)


async def _runtime(key, turn_id):
    tools = free_tools.Tools(key, None)
    await tools.enable_mcp(turn_id)
    return tools, free_engine.Turn(MODEL, execution=free_operations.Execution.begin(key, turn_id))


def _operations(key):
    return session_store._conn().execute(
        "SELECT state,approved_at,started_at,approval_digest,evidence FROM free_operations WHERE session_key=? ORDER BY rowid", (key,),
    ).fetchall()


@pytest.mark.anyio
async def test_audited_write_has_one_private_approval_and_one_bound_receipt(isolated, monkeypatch):
    async with _server(isolated, monkeypatch) as fake:
        key = _key()
        with _turn(key) as turn_id:
            assert await free_mcp.discover(key, turn_id) == {} and not fake.calls
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            assert tools.mcp_mutation(WRITE) and not tools.mcp_mutation(READ)
            assert tools.mcp[WRITE].description == "写入一条合成记录"
            assert not (await tools.run(WRITE, ARGS))[0]
            assert not (await turn.invoke(tools, WRITE, {"note": SECRET}))[0]
            fake.ask.assert_not_awaited()
            ok, text = await turn.invoke(tools, WRITE, ARGS)
            assert ok and "fixture-42" in text
            assert (await turn.invoke(tools, WRITE, ARGS))[0]
            assert fake.writes == [ARGS]
        fake.ask.assert_awaited_once()
        assert fake.ask.await_args.kwargs == {"force_prompt": True, "private_detail": True}
        assert "写入" in fake.ask.await_args.args[0] and ARGS["note"] in fake.ask.await_args.args[1]
        assert SECRET not in repr(fake.ask.await_args)
        invalid, confirmed, duplicate = _operations(key)
        assert [row[0] for row in (invalid, confirmed, duplicate)] == ["not_run", "confirmed", "not_run"]
        assert confirmed[1] and confirmed[2] and confirmed[3] and "fixture-42" in confirmed[4]
        assert ARGS["note"] not in repr(_operations(key))


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["write", "external", "denied", "revoked"])
async def test_new_observation_is_not_a_cached_read(isolated, monkeypatch, change):
    async with _server(isolated, monkeypatch) as fake:
        fake.mode, fake.record = "observe_record", "before"
        key = _key()
        session_store.set_external_mcp_names(key, {"fixture"})
        with _turn(key) as turn_id:
            tools, turn = await _runtime(key, turn_id)
            ok, first = await turn.invoke(tools, READ, ARGS)
            assert ok and first.endswith("before") and turn.tool_evidence == "live_observation"
            if change == "write":
                assert (await turn.invoke(tools, WRITE, ARGS))[0]
                assert turn.tool_evidence == "confirmed_operation"
            elif change == "revoked":
                session_store.set_external_mcp_names(key, set())
            else:
                fake.record = "after"
                if change == "denied":
                    fake.ask.return_value = False
            ok, second = await turn.invoke(tools, READ, ARGS)
            if change in {"denied", "revoked"}:
                assert not ok and "before" not in second
                approvals = fake.ask.await_count
                assert not (await turn.invoke(tools, READ, ARGS))[0]
                assert fake.ask.await_count == approvals
                assert fake.reads == [ARGS]
            else:
                assert ok and second.endswith("after") and "before" not in second
                assert fake.reads == [ARGS, ARGS]
            assert len(fake.writes) == (change == "write")


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["unreviewed", "ambiguous", "wrong_definition", "destructive", "stdio",
                                 "paginated", "duplicate", "oversize_catalog"])
async def test_discovery_cannot_infer_or_widen_write_authorization(isolated, monkeypatch, case):
    async with _server(isolated, monkeypatch) as fake:
        key = _key()
        if case == "unreviewed":
            fake.rules.pop("free_write")
        elif case == "ambiguous":
            fake.rules["free_read_only"]["fixture"]["tools"]["record_note"] = "不能将写入冒充查询"
        elif case == "wrong_definition":
            fake.write["inputSchema"]["properties"]["note"]["maxLength"] = 90
        elif case == "destructive":
            fake.write["annotations"]["destructiveHint"] = True
            fake.rules["free_write"]["fixture"]["tools"]["record_note"]["definition_sha256"] = free_mcp.definition_digest(fake.write)
        elif case == "stdio":
            fake.spec = {"type": "stdio", "command": "unused-fixture-command"}
        else:
            fake.mode = case
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools = await free_mcp.discover(key, turn_id)
        assert WRITE not in tools and not fake.writes
        assert (READ in tools) == (case != "stdio")
        if case == "stdio":
            assert not fake.calls
        fake.ask.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["denied", "changed", "session", "stale", "notification_sse", "remount", "registry_toggle"])
async def test_denial_and_protocol_or_definition_change_stay_before_write_boundary(isolated, monkeypatch, case):
    async with _server(isolated, monkeypatch) as fake:
        key = _key()
        if case == "registry_toggle":
            assert settings_store.upsert_external("fixture", {**fake.spec, "enabled": True}) is None
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)

            async def approve(*_, **__):
                if case == "changed":
                    fake.write["description"] = "审批以后服务定义变化"
                if case in ("session", "notification_sse"):
                    fake.mode = case
                if case == "stale":
                    session_store.finish_turn(turn_id, "已结束", session_key=key, failed=True)
                if case == "remount":
                    session_store.set_external_mcp_names(key, set())
                    session_store.set_external_mcp_names(key, {"fixture"})
                if case == "registry_toggle":
                    settings_store.set_external_enabled("fixture", False)
                    settings_store.set_external_enabled("fixture", True)
                return case != "denied"

            fake.ask.side_effect = approve
            ok, _ = await turn.invoke(tools, WRITE, ARGS)
        assert not ok and not fake.writes
        assert _operations(key)[0][2] is None
        assert not turn.execution.needs_check


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["lost", "no_receipt", "error_flag", "revoked", "secret", "sse", "duplicate_status"])
async def test_missing_explicit_commit_receipt_stops_without_retry_even_after_recovery(isolated, monkeypatch, mode):
    async with _server(isolated, monkeypatch) as fake:
        key = fake.key = _key()
        fake.mode = mode
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            ok, text = await turn.invoke(tools, WRITE, ARGS)
        assert not ok and "结果不明" in text and SECRET not in text
        assert len(fake.writes) == 1 and turn.execution.needs_check and _operations(key)[0][0] == "unknown"
        session_store.recover_interrupted_turns()
        assert session_store.pending_restart_retries() == []
        fake.mode = "ack"
        fake.rules["free_write"]["renamed"] = fake.rules["free_write"]["fixture"]
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture", "renamed"})
            tools, turn = await _runtime(key, turn_id)
            ok, text = await turn.invoke(tools, "mcp__renamed__record_note", {"note": "相同目标的另一个合成参数"})
            assert not ok and "结果不明" in text
            # 人工另开一轮仍能用已审核的只读工具核对服务，不会重发写入。
        fake.ask.assert_awaited_once()
        with _turn(key) as turn_id:
            tools, turn = await _runtime(key, turn_id)
            assert (await turn.invoke(tools, READ, {"note": "核对合成结果"}))[0]
            session_store.set_external_mcp_names(key, set())
            ok, text = await turn.invoke(tools, READ, {"note": "核对合成结果"})
            assert not ok and "合成只读结果" not in text
        assert len(fake.writes) == len(fake.reads) == 1


@pytest.mark.anyio
async def test_revocation_during_reconnect_is_checked_before_sending_bytes(isolated, monkeypatch):
    import httpcore

    async with _server(isolated, monkeypatch) as fake:
        key = _key()
        reached, continue_connect = asyncio.Event(), asyncio.Event()
        connect_tcp = httpcore.AnyIOBackend.connect_tcp

        async def pause_after_connect(self, *args, **kwargs):
            stream = await connect_tcp(self, *args, **kwargs)
            if getattr(fake, "reconnect_pending", False):
                reached.set()
                await continue_connect.wait()
            return stream

        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", pause_after_connect)
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            fake.mode = "reconnect"
            task = asyncio.create_task(turn.invoke(tools, WRITE, ARGS))
            try:
                await asyncio.wait_for(reached.wait(), 3)
                assert _operations(key)[0][0] == "approved" and _operations(key)[0][2] is None
                session_store.set_external_mcp_names(key, set())
            finally:
                continue_connect.set()
            ok, _ = await asyncio.wait_for(task, 3)
        assert not ok and not fake.writes
        state, _, started, *_ = _operations(key)[0]
        assert state == "not_run" and started is None


@pytest.mark.anyio
@pytest.mark.parametrize("decision", ["approved", "denied", "revoked"])
async def test_model_loop_does_not_resend_superseded_observation(isolated, monkeypatch, decision):
    from vococo.core import free_provider
    from vococo.core.turn_types import Done, ToolFinished

    async with _server(isolated, monkeypatch) as fake:
        fake.mode, fake.record = "observe_record", "before"
        key = _key()
        calls = 0

        async def model_events(client, route, messages, offered, cap):
            nonlocal calls
            calls += 1
            results = [entry["content"] for entry in messages if entry["role"] == "tool"]
            if calls == 3:
                assert len(results) == 2 and "before" not in "".join(results)
                assert results[1].endswith("after") if decision == "approved" else "工具未成功" in results[1]
                yield {"choices": [{"delta": {"content": "核对结束"}, "finish_reason": "stop"}]}
                return
            if calls == 2:
                assert results[0].endswith("before")
                fake.record = "after"
                if decision == "denied":
                    fake.ask.return_value = False
                elif decision == "revoked":
                    session_store.set_external_mcp_names(key, set())
            request = {"index": 0, "id": f"read-{calls}", "function": {
                "name": READ, "arguments": json.dumps(ARGS),
            }}
            yield {"choices": [{"delta": {"tool_calls": [request]}, "finish_reason": "tool_calls"}]}

        monkeypatch.setattr(free_engine, "model_credentials", lambda model: free_provider.ChatRoute(
            model, "synthetic-upstream", free_provider._DEEPSEEK))
        monkeypatch.setattr(free_engine, "_memory", lambda _: "")
        monkeypatch.setattr(free_provider, "events", model_events)
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            events = [event async for event in free_engine.stream_turn(key, turn_id, MODEL, "读取并复核合成记录")]
        assert isinstance(events[-1], Done) and not events[-1].reply.is_error
        assert [event.evidence for event in events if isinstance(event, ToolFinished)] == [
            "live_observation", "live_observation" if decision == "approved" else "no_observation",
        ]
        assert len(fake.reads) == (2 if decision == "approved" else 1)


@pytest.mark.anyio
async def test_uncertain_write_stops_rest_of_model_tool_batch(isolated, monkeypatch):
    from vococo.core import free_provider
    from vococo.core.turn_types import Done

    async with _server(isolated, monkeypatch) as fake:
        key = _key()
        fake.mode = "lost"
        calls = 0

        async def model_events(client, route, messages, offered, cap):
            nonlocal calls
            calls += 1
            assert calls == 1 and WRITE in {item["function"]["name"] for item in offered}
            assert "结果不明时先只读核对，不换参数重试" in messages[0]["content"]
            requests = [{"index": index, "id": f"mock-{index}", "function": {
                "name": WRITE, "arguments": json.dumps({"note": note}),
            }} for index, note in enumerate((ARGS["note"], "不应发送的第二条合成记录"))]
            yield {"choices": [{"delta": {"tool_calls": requests}, "finish_reason": "tool_calls"}]}

        monkeypatch.setattr(free_engine, "model_credentials", lambda model: free_provider.ChatRoute(
            model, "synthetic-upstream", free_provider._DEEPSEEK))
        monkeypatch.setattr(free_engine, "_memory", lambda _: "")
        monkeypatch.setattr(free_provider, "events", model_events)
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            events = [event async for event in free_engine.stream_turn(key, turn_id, MODEL, "写一条合成记录")]
        assert isinstance(events[-1], Done) and events[-1].reply.is_error
        assert "结果不明" in events[-1].reply.text
        assert fake.writes == [ARGS] and calls == 1 and len(_operations(key)) == 1


@pytest.mark.anyio
async def test_cancel_after_send_leaves_uncertain_operation_without_replay(isolated, monkeypatch):
    async with _server(isolated, monkeypatch) as fake:
        key = _key()
        fake.mode = "wait"
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            task = asyncio.create_task(turn.invoke(tools, WRITE, ARGS))
            try:
                await asyncio.wait_for(fake.arrived.wait(), 3)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                fake.release.set()
        assert len(fake.writes) == 1 and _operations(key)[0][0] == "unknown"


@pytest.mark.anyio
async def test_session_http_creates_fresh_private_sessions_for_each_read_and_write(isolated, monkeypatch):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        for _ in range(2):
            key = _key()
            with _turn(key) as turn_id:
                session_store.set_external_mcp_names(key, {"fixture"})
                tools, turn = await _runtime(key, turn_id)
                assert tools.mcp[WRITE].profile == "session_json"
                write = await turn.invoke(tools, WRITE, ARGS)
                read = await turn.invoke(tools, READ, ARGS)
                assert write[0] and read[0]
                for secret in fake.sessions:
                    assert secret not in repr((write, read, _operations(key), fake.ask.await_args_list))
        carried = fake.write_sessions + fake.read_sessions
        assert len(fake.sessions) == 6 and len(set(carried)) == 4 and None not in carried


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["reuse_session", "drift_session", "missing_session", "profile_conflict", "empty_lane_conflict"])
async def test_session_http_refuses_ambiguous_negotiation_before_write(isolated, monkeypatch, mode):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        key = _key()
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            if mode in {"profile_conflict", "empty_lane_conflict"}:
                fake.rules["free_write"]["fixture"].pop("transport")
                if mode == "empty_lane_conflict":
                    fake.rules["free_write"]["fixture"]["tools"].clear()
                assert not await free_mcp.discover(key, turn_id) and not fake.calls
                return
            tools, turn = await _runtime(key, turn_id)
            fake.mode = mode
            ok, _ = await turn.invoke(tools, WRITE, ARGS)
        assert not ok and not fake.writes
        assert _operations(key)[0][0] == "not_run" and _operations(key)[0][2] is None


@pytest.mark.anyio
async def test_session_http_expiry_after_send_is_not_reinitialized_or_retried(isolated, monkeypatch):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        key = _key()
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            fake.mode = "expired"
            ok, text = await turn.invoke(tools, WRITE, ARGS)
            assert not ok and "结果不明" in text
            assert _operations(key)[0][0] == "unknown"
            assert not (await turn.invoke(tools, WRITE, {"note": "仍不能重发"}))[0]
            assert len(fake.sessions) == 2 and fake.writes == [ARGS]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["leak_session", "leak_previous_session"])
async def test_session_http_filters_session_ids_in_tool_output(isolated, monkeypatch, mode):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        key = _key()
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            fake.mode = mode
            ok, text = await turn.invoke(tools, READ, ARGS)
        assert not ok and fake.read_sessions and all(secret not in text for secret in fake.sessions)


@pytest.mark.anyio
async def test_session_header_from_bad_initialize_body_is_quarantined(isolated, monkeypatch):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        key = _key()
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            fake.mode = "bad_init_body"
            assert not await free_mcp.discover(key, turn_id)
            fake.mode = "reuse_session"
            assert not await free_mcp.discover(key, turn_id)
        assert fake.calls == ["initialize", "initialize"]


@pytest.mark.anyio
async def test_old_session_embedded_in_receipt_is_not_forwarded_or_persisted(isolated, monkeypatch):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        key = _key()
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            fake.mode = "embedded_old_session"
            ok, text = await turn.invoke(tools, WRITE, ARGS)
        assert not ok and "结果不明" in text and _operations(key)[0][0] == "unknown"
        assert all(secret not in (text + repr(_operations(key))) for secret in fake.sessions)


def test_session_quarantine_reclaims_capacity_only_after_window(monkeypatch):
    from vococo.core import free_mcp_http as transport

    clock = SimpleNamespace(value=100.0)
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: clock.value))
    monkeypatch.setattr(transport, "_ASSIGNED_SESSIONS", {})
    monkeypatch.setattr(transport, "_SESSION_LIMIT", 1)
    first, second = "fixture-token-first", "fixture-token-second"
    transport._claim_session(first)
    with pytest.raises(transport.RemoteError):
        transport._claim_session(second)
    clock.value += transport._SESSION_QUARANTINE_SECONDS
    transport._claim_session(second)
    assert not transport.contains_known_session(first)
    assert transport.contains_known_session("prefix-" + second)


def _audit_sse(fake):
    for lane in fake.rules.values():
        lane["fixture"]["transport"] = "session_sse"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["sse_all", "sse_chunked"])
async def test_audited_sse_receives_one_final_post_response_per_rpc(isolated, monkeypatch, mode):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        key = _key()
        fake.mode = mode
        _audit_sse(fake)
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            assert tools.mcp[WRITE].profile == "session_sse"
            assert (await turn.invoke(tools, READ, ARGS))[0]
            ok, text = await turn.invoke(tools, WRITE, ARGS)
            assert ok and "fixture-42" in text
        assert fake.writes == fake.reads == [ARGS]
        assert len(fake.sessions) == 3 and fake.read_sessions != fake.write_sessions
        assert _operations(key)[0][0] == "confirmed" and fake.ask.await_count == 2
        assert all(session not in text for session in fake.sessions)


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["default_json", "session_json", "notification_sse", "cursor_header"])
async def test_sse_is_not_inferred_and_cannot_resume_or_stream_notifications(isolated, monkeypatch, mode):
    async with _server(isolated, monkeypatch, stateful=mode != "default_json") as fake:
        key = _key()
        fake.mode = "sse_all"
        if mode in ("notification_sse", "cursor_header"):
            _audit_sse(fake)
        if mode == "notification_sse":
            fake.mode = "notification_sse"
        if mode == "cursor_header":
            fake.spec["headers"]["Last-Event-ID"] = "synthetic-cursor"
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            assert not await free_mcp.discover(key, turn_id)
        assert not fake.writes and "tools/call" not in fake.calls
        fake.ask.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["sse_truncated", "sse_second", "sse_cursor", "sse_endpoint",
                                 "sse_wrong_id", "sse_huge", "sse_secret", "sse_close_delimited", "sse_server_request"])
async def test_unsafe_sse_after_write_does_not_confirm_follow_or_replay(isolated, monkeypatch, mode):
    async with _server(isolated, monkeypatch, stateful=True) as fake:
        key = _key()
        _audit_sse(fake)
        with _turn(key) as turn_id:
            session_store.set_external_mcp_names(key, {"fixture"})
            tools, turn = await _runtime(key, turn_id)
            fake.mode = mode
            ok, text = await turn.invoke(tools, WRITE, ARGS)
            assert not ok and "结果不明" in text
            assert all(session not in text for session in fake.sessions)
            assert not (await turn.invoke(tools, WRITE, {"note": "不能重发"}))[0]
        assert len(fake.sessions) == 2 and fake.writes == [ARGS]
        assert fake.calls.count("tools/call") == 1 and fake.ask.await_count == 1
        assert [row[0] for row in _operations(key)] == ["unknown", "not_run"]
