"""重试保留原轮并由服务端只投递一次。"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from test_unified_session_continuation import env

from vococo import config
from vococo.gateway.adapters.web import WebAdapter
from vococo.memory import session_store


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def regen_web_app(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([web.post("/turn/regenerate", adapter._handle_turn_regenerate)])
    return app


@pytest.mark.anyio
@pytest.mark.parametrize("change_model", [False, True])
async def test_regenerate_preserves_history_and_checks_at_execution(env, monkeypatch, change_model):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    key = env.source
    session_store.set_chosen_model(key, "fake-model")
    monkeypatch.setattr(env.adapter, "_start_server", AsyncMock())
    inbox = env.adapter.receive()
    app = web.Application()
    app.add_routes([web.post("/turn/regenerate", env.adapter._handle_turn_regenerate),
                    web.post("/send", env.adapter._handle_send)])

    async with TestClient(TestServer(app)) as client:
        text = "网页新问题"
        assert (await client.post("/send", json={"conv": key, "text": text})).status == 200
        await env.runner._dispatch(env.adapter, await anext(inbox))
        env.calls.clear()
        turn_id = session_store.latest_turn_id(key)
        request = {"conv": key, "id": turn_id}
        resp = await client.post("/turn/regenerate", json=request)
        assert resp.status == 200
        assert await resp.json() == {"ok": True, "status": "queued"}
        assert (await client.post("/turn/regenerate", json=request)).status == 409
        assert session_store.latest_turn_id(key) == turn_id

    incoming = await anext(inbox)
    await inbox.aclose()
    assert incoming.text == text and env.adapter._inbox.empty()
    if change_model:
        session_store.set_chosen_model(key, "changed-model")
    await env.runner._dispatch(env.adapter, incoming)
    assert len(env.calls) == (0 if change_model else 1)
    history = session_store.load_history(key)
    assert history[1]["id"] == turn_id and history[1]["assistant"] == "续接完成"
    assert len(history) == (2 if change_model else 3)


@pytest.mark.anyio
async def test_regenerate_does_not_replay_restricted_instruction(regen_web_app):
    key = config.resolve_session_key("web", "abc")
    turn = session_store.start_turn(key, "受限指令", source_access={"mode": "standard"})
    session_store.finish_turn(turn, "原回复")
    async with TestClient(TestServer(regen_web_app)) as client:
        assert (await client.post("/turn/regenerate", json={"conv": "abc", "id": turn})).status == 409
    assert session_store.latest_turn_id(key) == turn


@pytest.mark.anyio
async def test_regenerate_rejects_stale_turn_id(regen_web_app):
    key = config.resolve_session_key("web", "abc")
    older = session_store.start_turn(key, "第一句")
    session_store.finish_turn(older, "回一")
    newer = session_store.start_turn(key, "第二句")
    session_store.finish_turn(newer, "回二")

    async with TestClient(TestServer(regen_web_app)) as client:
        resp = await client.post("/turn/regenerate", json={"conv": "abc", "id": older})
        assert resp.status == 409
        data = await resp.json()
        assert "最新" in data["error"]

    # 过期请求不能误删任何历史
    assert len(session_store.load_history(key)) == 2


@pytest.mark.anyio
async def test_regenerate_rejects_pending_turn(regen_web_app):
    key = config.resolve_session_key("web", "abc")
    pending = session_store.start_turn(key, "还没答完")

    async with TestClient(TestServer(regen_web_app)) as client:
        resp = await client.post("/turn/regenerate", json={"conv": "abc", "id": pending})
        assert resp.status == 409

    assert len(session_store.load_history(key)) == 1


@pytest.mark.anyio
async def test_regenerate_missing_conv_or_bad_id(regen_web_app):
    async with TestClient(TestServer(regen_web_app)) as client:
        resp = await client.post("/turn/regenerate", json={"conv": "", "id": 1})
        assert resp.status == 400

        resp = await client.post("/turn/regenerate", json={"conv": "abc", "id": "not-a-number"})
        assert resp.status == 400
