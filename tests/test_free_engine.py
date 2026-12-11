import asyncio
import json
from contextlib import aclosing
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import free_engine
from vococo.core.agent import AgentReply, Done, TextDelta, ToolFinished
from vococo.gateway import core, settings_store
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import chats, session_store

MODEL = "deepseek-flash"
TOKEN = "isolated-engine-web"


def event(delta=None, finish=None):
    return {"choices": [{"delta": delta or {}, "finish_reason": finish}]}


def sse(*events, end=True):
    return ("".join("data: " + json.dumps(x) + "\n\n" for x in events)
            + ("data: [DONE]\n\n" if end else "")).encode()


@pytest.fixture
def rig(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(settings_store, "_PATH", isolated / "web_settings.json")
    settings_store.set_web_default_model(MODEL)
    monkeypatch.setattr(free_engine, "model_credentials", lambda model: (model, "fake") if model == MODEL else None)
    monkeypatch.setattr(free_engine, "_memory", lambda _: "合成记忆：选用灰蓝。")
    monkeypatch.setattr(WebAdapter, "_agy_native_available", lambda *_: False)
    key = chats.create("general")["key"]
    adapter = WebAdapter()
    monkeypatch.setattr(adapter, "_start_server", AsyncMock())
    runner = GatewayRunner([adapter])
    adapter.set_cancel_callback(runner.cancel_turn)
    app = web.Application()
    app.add_routes([web.post("/chat-engine", adapter._handle_engine_switch),
                    web.post("/send", adapter._handle_send), web.post("/abort", adapter._handle_abort),
                    web.get("/models", adapter._handle_models)])
    return key, adapter, runner, app


def mock_http(monkeypatch, responder):
    original = httpx.AsyncClient
    monkeypatch.setattr(free_engine.httpx, "AsyncClient",
                        lambda **kwargs: original(transport=httpx.MockTransport(responder), **kwargs))


async def switch(client, key, engine, segment):
    return await client.post("/chat-engine", json={"conv": key, "engine": engine,
                                                   "previous_model": MODEL, "engine_segment": segment})


@pytest.mark.anyio
@pytest.mark.parametrize("queued", [False, True])
async def test_switch_keeps_history_blocks_stale_and_routes_both_engines(rig, monkeypatch, queued):
    key, adapter, runner, app = rig
    session_store.append(key, "主题是窗位", "上次确认西窗。")
    session_store.append(key, "口令", "password=not-for-upstream-secret")
    session_store.set_sdk_session_id(key, "old-sdk")
    sdk_history = []

    async def sdk(history, text, **kwargs):
        sdk_history.extend(history)
        yield TextDelta("SDK 已收到")
        yield Done(AgentReply(text="SDK 已收到", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(core, "stream_turn", sdk)

    def provider(req):
        assert str(req.url) == "https://api.deepseek.com/chat/completions"
        body = json.loads(req.content)
        assert body["thinking"] == {"type": "disabled"}
        assert "合成记忆" in str(body["messages"])
        assert "上次确认西窗" in str(body["messages"])
        assert "not-for-upstream-secret" not in str(body)
        return httpx.Response(200, content=sse(event({"content": "沿用西窗"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app)) as client, aclosing(adapter.receive()) as inbox:
        assert (await switch(client, key, "free", None)).status == 401
        client.session.headers.update({"X-Auth-Token": TOKEN})
        assert (await (await client.get("/models", params={"conv": key})).json())["chat_engine"] == "sdk"
        change = await switch(client, key, "free", None)
        assert change.status == 200
        segment = (await change.json())["engine_segment"]
        assert session_store.get_sdk_session_id(key) is None
        assert (await switch(client, key, "sdk", None)).status == 409
        body = {"conv": key, "text": "继续", "expected_model": MODEL, "engine_segment": segment}
        assert (await client.post("/send", json={**body, "files": [{"id": "fake"}]})).status == 400
        assert (await client.post("/send", json={**body, "text": "password=must-not-be-forwarded"})).status == 400
        assert (await client.post("/send", json={**body, "text": "https://user:pw@example.invalid"})).status == 400
        assert (await client.post("/send", json={**body, "text": "发布", "publish_reply": "old"})).status == 400
        assert (await client.post("/send", json={**body, "engine_segment": None})).status == 409
        payload = {**body, "client_request_id": "free-send", "persist_queue": True} if queued else body
        sent = await client.post("/send", json=payload)
        assert sent.status == 200 and bool((await sent.json()).get("queued")) == queued
        assert (await switch(client, key, "sdk", segment)).status == 409
        incoming = await asyncio.wait_for(anext(inbox), 3)
        await runner._handle(adapter, incoming)
        if queued:
            adapter.finish_outbox(incoming)
        assert session_store.load_recent(key)[-1].assistant == "沿用西窗"
        assert not sdk_history
        assert (await (await client.get("/models", params={"conv": key})).json())["chat_engine"] == "free"
        change = await switch(client, key, "sdk", segment)
        assert change.status == 200
        body["engine_segment"] = (await change.json())["engine_segment"]
        assert (await client.post("/send", json=body)).status == 200
        await runner._handle(adapter, await anext(inbox))
    assert any(t.assistant == "沿用西窗" for t in sdk_history)
    assert session_store.load_recent(key)[-1].assistant == "SDK 已收到"


@pytest.mark.anyio
async def test_tool_loop_only_runs_allowlisted_empty_argument_tool(rig, monkeypatch):
    key, *_ = rig
    turn = session_store.start_turn(key, "现在几点")
    requests = []

    def provider(req):
        requests.append(json.loads(req.content))
        if len(requests) == 1:
            return httpx.Response(200, content=sse(event({"tool_calls": [{"index": 0, "id": "time_1", "function": {
                "name": "get_current_time", "arguments": "{}"}}]}), event(finish="tool_calls")))
        assert "tools" not in requests[-1]
        assert requests[-1]["messages"][-1]["tool_call_id"] == "time_1"
        assert requests[-1]["messages"][-1]["content"].endswith("+08:00")
        return httpx.Response(200, content=sse(event({"content": "这是北京时间"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    got = [x async for x in free_engine.stream_turn(key, turn, MODEL, "现在几点")]
    assert any(isinstance(x, ToolFinished) for x in got)
    assert got[-1].reply.text == "这是北京时间"
    assert len(requests) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", ["unknown_tool", "stream_disconnect"])
async def test_failures_do_not_silently_fallback(rig, monkeypatch, invalid):
    key, *_ = rig
    turn = session_store.start_turn(key, "跟进")
    calls = []

    def provider(req):
        calls.append(req)
        if invalid == "stream_disconnect":
            return httpx.Response(200, content=sse(event({"content": "保留的开头"}), end=False))
        return httpx.Response(200, content=sse(event({"tool_calls": [{"index": 0, "id": "no", "function": {
            "name": "run_command", "arguments": "{}"}}]}), event(finish="tool_calls")))

    mock_http(monkeypatch, provider)
    got = [x async for x in free_engine.stream_turn(key, turn, MODEL, "跟进")]
    assert not any(isinstance(x, ToolFinished) for x in got)
    assert len(calls) == 1 and got[-1].reply.is_error
    if invalid == "stream_disconnect":
        assert got[-1].reply.text.startswith("保留的开头")


@pytest.mark.anyio
async def test_web_stop_closes_upstream_and_preserves_readable_draft(rig, monkeypatch):
    key, adapter, runner, app = rig
    upstream_closed = asyncio.Event()
    emitted = asyncio.Event()

    class Paused(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield sse(event({"content": "已经生成的片段"}), end=False)
            emitted.set()
            await asyncio.sleep(60)

        async def aclose(self):
            upstream_closed.set()

    mock_http(monkeypatch, lambda _: httpx.Response(200, stream=Paused()))
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        sent = await client.post("/send", json={"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "测试停止"})
        assert sent.status == 200
        running = asyncio.create_task(runner._handle(adapter, await anext(inbox)))
        await asyncio.wait_for(emitted.wait(), 3)
        await client.post("/abort", json={"conv": key})
        await asyncio.wait_for(running, 3)
        assert upstream_closed.is_set()
    assert session_store.load_recent(key)[-1].assistant == "已经生成的片段"


def test_free_reset_rotates_segment_and_return_handoff_ignores_private_turns(rig):
    key, *_ = rig
    session_store.set_chat_engine(key, "free", MODEL)
    first = session_store.engine_context(key)["segment"]
    session_store.new_session(key)
    second = session_store.engine_context(key)["segment"]
    session_store.new_session(key)
    third = session_store.engine_context(key)["segment"]
    assert len({first, second, third}) == 3
    assert session_store.get_chat_engine(key) == "free"
    session_store.append(key, "私有控制消息", "不跨引擎", replay_excluded=True)
    session_store.append(key, "正常问题", "正常回复")
    session_store.set_chat_engine(key, "sdk", MODEL)
    assert session_store.engine_handoff(key, session_store.engine_context(key)) == [("正常问题", "正常回复")]
