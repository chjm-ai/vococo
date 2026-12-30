"""网页待发送队列：HTTP、SQLite 和网关调度一起验收，不调用真实模型。"""
from __future__ import annotations

import asyncio
from contextlib import suppress

import anyio
import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import worktree
from vococo.gateway import clarify, core
from vococo.memory import session_store
from vococo.gateway.adapters.base import Incoming
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner


def app_for(adapter):
    app = web.Application()
    app.add_routes([
        web.post("/outbox/send", adapter._handle_send),
        web.get("/outbox", adapter._handle_outbox),
        web.post("/outbox/action", adapter._handle_outbox_action),
        web.post("/upload_file", adapter._handle_upload_file),
    ])
    return app


def message(req_id, **extra):
    return {"conv": "main", "text": req_id, "client_request_id": req_id, "persist_queue": True, **extra}


async def send(client, req_id, **extra):
    response = await client.post("/outbox/send", json=message(req_id, **extra))
    assert response.status == 200, await response.text()
    assert (await response.json())["queued"] is True


async def ids(client, conv="main"):
    response = await client.get("/outbox", params={"conv": conv})
    assert response.status == 200
    return [item["id"] for item in (await response.json())["items"]]


def interrupt(adapter, conv, *, files=None):
    key = config.resolve_session_key("web", conv)
    session_store.set_chosen_model(key, "test-model")
    route = {"model": "test-model", "segment": None, "marker": "", "codex_refs": []}
    adapter._outbox.add(key, "original", "fp", Incoming("web", conv, "原指令", files=files or []), route)
    item_id = adapter._outbox.head(key)["id"]
    assert adapter._outbox.claim(item_id, linked=True)
    session_store.start_turn(key, "原指令", restart_route=core.sdk_route_fingerprint("test-model"), outbox_id=item_id)
    adapter._outbox.mark_started(item_id)
    return key


async def saturate_recovery(adapter):
    conversations = ("one", "two", "three")
    for conv in conversations:
        interrupt(adapter, conv)
    session_store.recover_interrupted_turns()
    assert adapter._outbox.recover() == 3
    await adapter._pump_outbox()
    first, second = adapter._inbox.get_nowait(), adapter._inbox.get_nowait()
    assert first.restart_retry and second.restart_retry and adapter._inbox.empty()
    conv, = set(conversations) - {first.chat_id, second.chat_id}
    key = config.resolve_session_key("web", conv)
    assert not adapter.has_queued(key, include_outbox=False)
    adapter.start_outbox(first, 100)
    await adapter._pump_outbox()
    assert adapter._inbox.empty()
    return first, conv


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["cancel", "send", "release"])
async def test_waiting_restart_does_not_claim_or_block_manual_send(isolated, monkeypatch, action):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    first, conv = await saturate_recovery(adapter)
    async with TestClient(TestServer(app_for(adapter))) as client:
        response = await client.get("/outbox", params={"conv": conv})
        item, = (await response.json())["items"]
        assert item["status"] == "waiting" and item["recovery"]
        if action == "cancel":
            result = await client.post("/outbox/action", json={"conv": conv, "id": "original", "action": "cancel"})
            assert result.status == 200 and await ids(client, conv) == []
        if action == "send":
            await send(client, "manual", conv=conv)
            await adapter._pump_outbox()
            manual = adapter._inbox.get_nowait()
            assert not manual.restart_retry and manual.text == "manual"
            adapter._queued_sessions.clear()
            adapter.start_outbox(manual, 101)
            adapter.finish_outbox(manual)
    adapter.finish_outbox(first)
    await adapter._pump_outbox()
    if action == "release":
        resumed = adapter._inbox.get_nowait()
        assert resumed.restart_retry and resumed.chat_id == conv
    assert adapter._inbox.empty()


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["before", "waiting", "claimed", "running"])
async def test_matching_recovery_has_one_delivery_and_two_receipts(isolated, monkeypatch, phase):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    key = interrupt(adapter, "main")
    async with TestClient(TestServer(app_for(adapter))) as client:
        if phase == "before":
            await send(client, "duplicate", text="原指令")
        session_store.recover_interrupted_turns()
        assert adapter._outbox.recover() == 1
        if phase in ("claimed", "running"):
            await adapter._pump_outbox()
            incoming = adapter._inbox.get_nowait()
            if phase == "running":
                adapter.start_outbox(incoming, 100)
        await send(client, "duplicate", text="原指令")
        assert await ids(client) == ([] if phase == "running" else ["original"])
        assert adapter._outbox.receipt(key, "duplicate")
        conflict = await client.post("/outbox/send", json=message("duplicate", text="不同"))
        assert conflict.status == 409
        if phase in ("before", "waiting"):
            await adapter._pump_outbox()
            incoming = adapter._inbox.get_nowait()
        assert incoming.restart_retry
        adapter.start_outbox(incoming, 100)
        adapter.finish_outbox(incoming)
        assert not adapter._outbox.ready_keys()


@pytest.mark.anyio
async def test_same_text_after_provider_change_is_a_new_manual_send(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    key = interrupt(adapter, "main")
    session_store.recover_interrupted_turns()
    assert adapter._outbox.recover() == 1
    monkeypatch.setattr(core.providers, "resolve", lambda model, default: (model, {
        "ANTHROPIC_BASE_URL": "https://changed.invalid",
    }))
    async with TestClient(TestServer(app_for(adapter))) as client:
        await send(client, "manual", text="原指令")
    assert adapter._outbox.head(key)["request_id"] == "manual"
    await adapter._pump_outbox()
    assert not adapter._inbox.get_nowait().restart_retry


@pytest.mark.anyio
async def test_same_text_after_intervening_message_survives_restart(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    interrupt(adapter, "main")
    async with TestClient(TestServer(app_for(adapter))) as client:
        await send(client, "next", text="切换到第二个文件")
        await send(client, "later", text="原指令")
        session_store.recover_interrupted_turns()
        assert adapter._outbox.recover() == 1
        assert set(await ids(client)) == {"original", "next", "later"}


@pytest.mark.anyio
@pytest.mark.parametrize("same", [True, False])
async def test_explicit_retry_checks_pending_recovery(isolated, monkeypatch, same):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    key = config.resolve_session_key("web", "main")
    queue = adapter._outbox
    session_store.set_chosen_model(key, "test-model")
    async with TestClient(TestServer(app_for(adapter))) as client:
        await send(client, "failed", text="原指令" if same else "新指令")
        failed = queue.head(key)["id"]
        assert queue.claim(failed)
        queue.fail(failed, "准备失败", retryable=True)
        await send(client, "original", text="原指令")
        assert queue.action(key, "original", "now")
        original = queue.head(key)["id"]
        assert queue.claim(original)
        session_store.start_turn(key, "原指令", restart_route=core.sdk_route_fingerprint("test-model"), outbox_id=original)
        session_store.recover_interrupted_turns()
        assert queue.recover() == 1
        assert (await client.post("/outbox/action", json={"id": "failed", "action": "retry"})).status == 200
    assert queue.head(key)["id"] == (original if same else failed)
    queue.finish(queue.head(key)["id"])
    assert not queue.ready_keys()


@pytest.mark.parametrize("same", [True, False])
def test_recovery_compares_attachment_contents(isolated, same):
    adapter = WebAdapter()
    queue = adapter._outbox
    original = core.FileAttachment(b"aaaa", "text/plain", "notes.txt")
    key = interrupt(adapter, "main", files=[original])
    session_store.recover_interrupted_turns()
    assert queue.recover() == 1
    route = {"model": "test-model", "segment": None, "marker": "", "codex_refs": []}
    file = core.FileAttachment(b"aaaa" if same else b"bbbb", "text/plain", "notes.txt")
    queue.add(key, "manual", "fp2", Incoming("web", "main", "原指令", files=[file]), route)
    assert queue.head(key)["request_id"] == ("original" if same else "manual")
    assert queue.attachments(queue.head(key)["id"])["files"][0].data == file.data
    assert len(queue.items(key)) == (1 if same else 2)


@pytest.mark.anyio
async def test_manual_priority_supersedes_recovery_but_keeps_ordinary_repeats(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    key = interrupt(adapter, "main")
    async with TestClient(TestServer(app_for(adapter))) as client:
        await send(client, "a", text="相同的追问")
        await send(client, "b", text="相同的追问")
        session_store.recover_interrupted_turns()
        assert adapter._outbox.recover() == 1
        assert adapter._outbox.head(key)["request_id"] == "original"
        assert (await client.post("/outbox/action", json={"id": "original", "action": "now"})).status == 409
        assert (await client.post("/outbox/action", json={"id": "b", "action": "now"})).status == 200
        for name in ("b", "a"):
            row = adapter._outbox.head(key)
            assert row["request_id"] == name
            assert adapter._outbox.claim(row["id"])
            adapter._outbox.finish(row["id"])
        assert not adapter._outbox.ready_keys()
        assert await ids(client) == ["original"]


async def start_gateway(adapter, runner, monkeypatch):
    async def no_listener():
        pass

    monkeypatch.setattr(adapter, "_start_server", no_listener)
    adapter.outbox_dispatch_busy = lambda key: runner.session_busy(key, include_web_queue=False)
    return asyncio.create_task(runner._serve(adapter))


@pytest.mark.anyio
async def test_outbox_survives_restart_and_sends_in_order_without_clients(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "outbox-test")
    monkeypatch.setattr(WebAdapter, "_summarize_title", lambda *_: asyncio.sleep(0))
    headers = {"X-Auth-Token": config.WEB_AUTH_TOKEN}
    initial = WebAdapter()
    async with TestServer(app_for(initial)) as server:
        async with TestClient(server, headers=headers) as sender, TestClient(server, headers=headers) as other:
            form = FormData()
            form.add_field("file", b"original file", filename="notes.txt", content_type="text/plain")
            upload = await sender.post("/upload_file", data=form)
            file_id = (await upload.json())["id"]
            await send(sender, "first", files=[{"id": file_id}])
            await send(sender, "second")
            assert await ids(other) == ["first", "second"]
            assert await ids(other, "other-conv") == []
            assert file_id not in initial._pending_files
            denied = await other.get("/outbox", headers={"X-Auth-Token": "wrong"})
            assert denied.status == 401

    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    started = asyncio.Queue()
    release_first = asyncio.Event()
    events = []
    monkeypatch.setattr(adapter, "_emit", events.append)

    async def fake_handle(_adapter, incoming):
        adapter.start_outbox(incoming, 1 if incoming.text == "first" else 2)
        await started.put(incoming)
        if incoming.text == "first":
            await release_first.wait()

    monkeypatch.setattr(runner, "_handle", fake_handle)
    async with anyio.create_task_group() as group:
        runner._tg = group
        gateway = await start_gateway(adapter, runner, monkeypatch)
        try:
            first = await asyncio.wait_for(started.get(), 3)
            assert first.text == "first"
            assert first.files[0].data == b"original file"
            assert first.files[0].filename == "notes.txt"
            await asyncio.sleep(0.45)
            assert started.empty()
            release_first.set()
            second = await asyncio.wait_for(started.get(), 3)
            assert second.text == "second"
        finally:
            release_first.set()
            gateway.cancel()
            with suppress(asyncio.CancelledError):
                await gateway
    assert [e["text"] for e in events if e["type"] == "user"] == ["first", "second"]

    async with TestClient(TestServer(app_for(adapter)), headers=headers) as client:
        await send(client, "first", files=[{"id": file_id}])  # 旧上传 ID 已无效，但相同请求回执仍有效
        conflict = await client.post("/outbox/send", json=message("first", text="different"))
        assert conflict.status == 409
        assert await ids(client) == []


@pytest.mark.anyio
async def test_outbox_full_cancel_priority_and_reload(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    key = config.resolve_session_key("web", "main")
    async with TestClient(TestServer(app_for(adapter))) as client:
        for item in ("a", "b", "c"):
            await send(client, item)
        response = await client.post("/outbox/send", json=message("d"))
        assert response.status == 409 and (await response.json())["code"] == "queue_full"
        await adapter._pump_outbox()
        claimed = adapter._inbox.get_nowait()
        assert claimed.text == "a"
        assert await ids(client) == ["a", "b", "c"]
        adapter.start_outbox(claimed, 1)
        adapter.finish_outbox(claimed)
        adapter._queued_sessions.clear()  # 等同 receive 已交给网关；下方只验证显式优先规则。
        assert await ids(client) == ["b", "c"]
        assert (await client.post("/outbox/action", json={"id": "b", "action": "cancel"})).status == 200
        await send(client, "d")
        aborts = []
        adapter.set_cancel_callback(lambda session: aborts.append(session) or True)
        assert (await client.post("/outbox/action", json={"id": "d", "action": "now"})).status == 200
        assert aborts == [key]
        assert await ids(client) == ["d", "c"]
        assert (await client.post("/outbox/action", json={"conv": "other", "id": "d", "action": "cancel"})).status == 409
        assert await ids(client) == ["d", "c"]


@pytest.mark.anyio
async def test_outbox_workspace_failure_keeps_attachment_for_explicit_retry(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    key = config.resolve_session_key("web", "main")

    async def unavailable(_key):
        raise RuntimeError("测试：副本暂不可用")

    monkeypatch.setattr(worktree, "execution_cwd", unavailable)
    adapter._pending_files["file"] = (b"original", "notes.txt", "text/plain", 0.0)
    async with TestClient(TestServer(app_for(adapter))) as client:
        await send(client, "pending", files=[{"id": "file"}])
        await adapter._pump_outbox()
        incoming = adapter._inbox.get_nowait()
        adapter._queued_sessions.clear()
        await runner._dispatch(adapter, incoming)
        item, = adapter._outbox.items(key)
        assert (item["status"], item["retryable"]) == ("failed", 1)
        assert not any('"type": "user"' in data for _, data in adapter._buffer)
        await send(client, "later")
        await adapter._pump_outbox()
        assert adapter._inbox.empty()
        response = await client.post("/outbox/action", json={"id": "pending", "action": "retry"})
        assert response.status == 200
        await adapter._pump_outbox()
        assert adapter._inbox.get_nowait().files[0].data == b"original"


@pytest.mark.anyio
async def test_outbox_plain_answer_unblocks_only_an_open_text_question(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    key = config.resolve_session_key("web", "main")
    prompt = clarify._Pending("q", key, [], anyio.Event(), awaiting_text=True)
    monkeypatch.setattr(clarify, "_pending", {"q": prompt})
    monkeypatch.setattr(clarify, "_by_session", {key: ["q"]})
    adapter = WebAdapter()
    async with TestClient(TestServer(app_for(adapter))) as client:
        response = await client.post("/outbox/send", json=message("retry", text="旧消息"),
                                     headers={"X-Vococo-Chat-Retry": "1"})
        assert response.status == 200 and (await response.json())["queued"]
        assert prompt.response is None and await ids(client) == ["retry"]
        await client.post("/outbox/action", json={"conv": "main", "id": "retry", "action": "cancel"})
        response = await client.post("/outbox/send", json=message("answer", text="这是回答"))
        assert (await response.json())["answered"] and prompt.response == "这是回答"
        assert await ids(client) == []
        await send(client, "answer", text="这是回答")  # 同请求编号只确认，不把答复发成新轮。
        prompt = clarify._Pending("buttons", key, ["继续", "取消"], anyio.Event())
        clarify._pending["buttons"] = prompt
        clarify._by_session[key] = ["buttons"]
        await send(client, "followup", text="继续")
        assert prompt.response is None and await ids(client) == ["followup"]


@pytest.mark.anyio
async def test_outbox_distinguishes_in_flight_and_expired_attachment(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    prepare = adapter._prepare_message
    reached, unblock = asyncio.Event(), asyncio.Event()

    async def paused_prepare(*args, **kwargs):
        reached.set()
        await unblock.wait()
        return await prepare(*args, **kwargs)

    monkeypatch.setattr(adapter, "_prepare_message", paused_prepare)
    async with TestClient(TestServer(app_for(adapter))) as client:
        result = asyncio.create_task(client.post("/outbox/send", json=message("checking", files=[{"id": "expired"}])))
        try:
            await asyncio.wait_for(reached.wait(), 3)
            check = await client.get("/outbox", params={"request_id": "checking"})
            assert await check.json() == {"items": [], "accepted": False, "in_flight": True}
        finally:
            unblock.set()
        response = await result
        assert response.status == 400 and (await response.json())["code"] == "upload_expired"
        check = await client.get("/outbox", params={"request_id": "checking"})
        assert await check.json() == {"items": [], "accepted": False, "in_flight": False}


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["claimed", "running", "legacy"])
async def test_outbox_restart_keeps_uncertain_message_without_blocking_new_send(isolated, monkeypatch, state):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    key = config.resolve_session_key("web", "main")
    queue = WebAdapter()._outbox
    queue.add(key, "interrupted", "interrupted", Incoming("web", "main", "上轮已提交收费任务"), {})
    item_id = queue.head(key)["id"]
    assert queue.claim(item_id)
    if state == "running":
        queue.mark_started(item_id)
    elif state == "legacy":
        queue.fail(item_id, "重启前的发送结果未确认，请核对聊天记录后再决定是否重新发送。")

    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    started = asyncio.Queue()

    async def handle(_adapter, incoming):
        adapter.start_outbox(incoming, 1)
        started.put_nowait(incoming.text)

    monkeypatch.setattr(runner, "_handle", handle)
    gateway = await start_gateway(adapter, runner, monkeypatch)
    try:
        async with TestClient(TestServer(app_for(adapter))) as client:
            response = await client.post("/outbox/action", json={"id": "interrupted", "action": "retry"})
            assert response.status == 409
            await send(client, "检查已有任务，不要重复提交")
            assert await asyncio.wait_for(started.get(), 2) == "检查已有任务，不要重复提交"
            item, = adapter._outbox.items(key)
            assert (item["id"], item["status"], item["retryable"]) == ("interrupted", "failed", 0)
            response = await client.post("/outbox/action", json={"id": "interrupted", "action": "cancel"})
            assert response.status == 200
            assert await ids(client) == []
    finally:
        gateway.cancel()
        with suppress(asyncio.CancelledError):
            await gateway
