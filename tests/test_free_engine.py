import asyncio
import base64
import io
import json
import sqlite3
from contextlib import aclosing
from pathlib import Path
from unittest.mock import ANY, AsyncMock

import httpx
import pytest
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, PngImagePlugin

from vococo import config
from vococo.core import free_attachments, free_engine, free_provider, free_table
from vococo.core.agent import AgentReply, AudioAttachment, Done, FileAttachment, TextDelta, ToolFinished
from vococo.gateway import core, settings_store
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import agents, chats, session_store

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
    monkeypatch.setattr(free_engine, "model_credentials", lambda model: free_provider.ChatRoute(
        model, "fake", free_provider._DEEPSEEK) if model == MODEL else None)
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
                    web.post("/upload_file", adapter._handle_upload_file),
                    web.get("/models", adapter._handle_models),
                    web.post("/effort", adapter._handle_effort_switch),
                    web.post("/service-tier", adapter._handle_service_tier_switch)])
    return key, adapter, runner, app


def mock_http(monkeypatch, responder):
    original = httpx.AsyncClient
    monkeypatch.setattr(free_engine.httpx, "AsyncClient",
                        lambda **kwargs: original(transport=httpx.MockTransport(responder), **kwargs))


async def switch(client, key, engine, segment):
    return await client.post("/chat-engine", json={"conv": key, "engine": engine,
                                                   "previous_model": MODEL, "engine_segment": segment})


@pytest.mark.anyio
@pytest.mark.parametrize("job_mode", ["agent", "script"])
async def test_cron_binding_without_explicit_model_still_cannot_switch_to_free(rig, isolated, monkeypatch, job_mode):
    key, _, _, app = rig
    jobs = isolated / "synthetic-cron.json"
    jobs.write_text(json.dumps([{"id": "fixture", "conv": key, "mode": job_mode}]))
    monkeypatch.setattr(config, "CRON_JOBS_PATH", jobs)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        assert (await switch(client, key, "free", None)).status == 400
    assert session_store.get_chat_engine(key) == "sdk"


@pytest.mark.anyio
@pytest.mark.parametrize(("manual", "source"), [(False, None), (True, {"mode": "full", "dispatch_resume": "fixture"})])
async def test_free_turn_refuses_automatic_or_resumed_input_without_model_fallback(rig, monkeypatch, manual, source):
    key, _, _, _ = rig
    session_store.set_chat_engine(key, "free", MODEL)

    def forbidden(*args, **kwargs):
        pytest.fail("受限请求不能启动任一模型")

    class QuietSink(core.Sink):
        async def render(self):
            pass

    monkeypatch.setattr(free_engine, "stream_turn", forbidden)
    monkeypatch.setattr(core, "stream_turn", forbidden)
    reply = await core.converse(key, "合成自动来源", MODEL, QuietSink(), manual_web=manual, source_access=source)
    assert reply.is_error and "仅支持普通网页会话手动发送" in reply.text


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
@pytest.mark.parametrize("mode", ["direct", "queued", "tools_denied"])
async def test_text_attachment_reaches_current_turn_and_keeps_original(rig, monkeypatch, mode):
    key, adapter, runner, app = rig
    original = "项目,数量\n样品,42\n".encode()
    queued = mode == "queued"
    if mode == "tools_denied":
        monkeypatch.setattr(free_engine.free_tools, "attachment_read_allowed", lambda *args, **kwargs: False)
    if queued:
        monkeypatch.setattr(chats, "mode", lambda _: "task")
        monkeypatch.setattr("vococo.core.worktree.execution_cwd", AsyncMock(return_value=str(config.FILES_DIR)))
    adapter._pending_files["notes"] = (original, "notes.csv", "application/octet-stream", 0.0)
    adapter._pending_files["private"] = (b"password=must-not-be-forwarded", "notes.txt", "text/plain", 0.0)
    adapter._pending_files["private-name"] = (b"example-data", ".env.local", "text/plain", 0.0)
    adapter._pending_files["auth-header"] = (b"Authorization: Basic abc", "notes.txt", "text/plain", 0.0)
    adapter._pending_files["pdf"] = (b"%PDF-1.7", "notes.pdf", "application/pdf", 0.0)
    requests = []

    def provider(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, content=sse(event({"content": "数量是 42"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "读数量"}
        for upload, hint in (("private", "凭据"), ("private-name", "凭据"), ("auth-header", "凭据"), ("pdf", "未验证 PDF 读图能力")):
            rejected = await client.post("/send", json={**body, "files": [{"id": upload}]})
            assert rejected.status == 400 and hint in (await rejected.json())["error"]
            assert upload in adapter._pending_files
        assert not requests
        body["files"] = [{"id": "notes"}]
        if queued:
            body.update(client_request_id="free-file", persist_queue=True)
        response = await client.post("/send", json=body)
        assert response.status == 200, await response.text()
        incoming = await asyncio.wait_for(anext(inbox), 3)
        await runner._handle(adapter, incoming)
        if queued:
            adapter.finish_outbox(incoming)
    assert "notes" not in adapter._pending_files
    assert len(requests) == 1
    expected_tools = {"get_current_time"} if mode == "tools_denied" else {"get_current_time", free_table.NAME}
    assert {item["function"]["name"] for item in requests[0]["tools"]} == expected_tools
    head = session_store.attachment_answer_at_head(key, floor=0)
    assert head.success and bool(head.provenance) == (mode != "tools_denied")
    user_input = requests[0]["messages"][-1]["content"]
    assert "样品,42" in user_input and "notes.csv" in user_input
    assert "must-not-be-forwarded" not in user_input
    turn = session_store.load_recent(key)[-1]
    assert turn.user == "读数量" and turn.assistant == "数量是 42"
    assert [path.read_bytes() for path in config.FILES_DIR.glob("*.csv")] == [original]
    assert session_store.full_handoff_rows(key, floor=0, before_id=None) == []


@pytest.mark.anyio
@pytest.mark.parametrize("draft", [False, True])
async def test_large_uploaded_text_is_paged_without_sending_whole_file(rig, monkeypatch, draft):
    key, adapter, runner, app = rig
    if draft:
        key = config.new_session_key()
    original = b"section\n" * 4000 + b"tail-marker"
    requests = []

    def provider(req):
        body = json.loads(req.content)
        requests.append(body)
        if len(requests) == 1:
            text = body["messages"][-1]["content"]
            assert "large.txt" in text and "tail-marker" not in text
            assert {item["function"]["name"] for item in body["tools"]} == {"get_current_time", "read_attachment"}
            args = json.dumps({"index": 1, "offset": len(original) - 11})
            call = {"index": 0, "id": "page_1", "function": {"name": "read_attachment", "arguments": args}}
            return httpx.Response(200, content=sse(event({"tool_calls": [call]}), event(finish="tool_calls")))
        assert body["messages"][-1]["content"].endswith("tail-marker")
        return httpx.Response(200, content=sse(event({"content": "已读取尾段。"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        form = FormData()
        form.add_field("file", original, filename="large.txt", content_type="text/plain")
        uploaded = await client.post("/upload_file", data=form)
        assert uploaded.status == 200, await uploaded.text()
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "核对尾段"}
        if draft:
            assert not session_store.session_binding(key)
            body["agent_id"] = "general"
        response = await client.post("/send", json={**body, "audios": [{"id": "unavailable"}]})
        assert response.status == 400 and "附件上传已失效" in (await response.json())["error"]
        if draft:
            assert not session_store.session_binding(key)
        response = await client.post("/send", json={**body, "client_request_id": "large-text", "persist_queue": True,
                                                   "files": [{"id": (await uploaded.json())["id"]}]})
        assert response.status == 200, await response.text()
        incoming = await asyncio.wait_for(anext(inbox), 3)
        await runner._dispatch(adapter, incoming)
    assert len(requests) == 2
    assert [p.read_bytes() for p in config.FILES_DIR.glob("*.txt")] == [original]
    assert session_store.full_handoff_rows(key, floor=0, before_id=None) == []


@pytest.mark.anyio
async def test_explicit_same_engine_followup_uses_only_verified_originals(rig, monkeypatch):
    key, adapter, runner, app = rig
    original = b"fixture,quantity\nblue-sample,42\n"
    adapter._pending_files["notes"] = (original, "notes.csv", "text/csv", 0.0)
    requests = []

    def provider(req):
        requests.append(json.loads(req.content))
        return httpx.Response(200, content=sse(event({"content": "仅附件可见的结果"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment}
        for text, extra in (
            ("规则：只统计蓝色样品", {"files": [{"id": "notes"}]}),
            ("请按之前的规则输出一个 CSV", {}),
            ("合成追问\n沿用本会话刚才的一个合成文件，重新计算。", {}),
        ):
            response = await client.post("/send", json={**body, **extra, "text": text})
            assert response.status == 200, await response.text()
            await runner._handle(adapter, await asyncio.wait_for(anext(inbox), 3))
        assert "blue-sample,42" not in str(requests[1])
        follow = requests[2]["messages"][-1]["content"]
        assert "blue-sample,42" in follow and "只统计蓝色样品" in follow
        assert {item["function"]["name"] for item in requests[2]["tools"]} == {"get_current_time", free_table.NAME}
        assert [row[1] for row in session_store.full_handoff_rows(key, floor=0, before_id=None)] == ["请按之前的规则输出一个 CSV"]
        assert [path.read_bytes() for path in config.FILES_DIR.glob("*.csv")] == [original]
        assert await free_engine.recall_attachments(key, MODEL, "请用上一批附件重新计算。") is not None
        assert await free_engine.recall_attachments(key, MODEL, "请用上轮 CSV 重算。") is not None
        for statement in ("沿用上次附件。不要读取。", "~~~md\n沿用上次附件。\n~~~", "    沿用上次附件。"):
            assert await free_engine.recall_attachments(key, MODEL, statement) is None
        for wrong_reference in ("请用上轮 TSV 重算。", "沿用本会话刚才的三个合成文件。"):
            with pytest.raises(free_engine.ProviderError, match="重新上传"):
                await free_engine.recall_attachments(key, MODEL, wrong_reference)
        change = await switch(client, key, "sdk", segment)
        assert change.status == 200
        segment = (await change.json())["engine_segment"]
        change = await switch(client, key, "free", segment)
        assert change.status == 200
        with pytest.raises(free_engine.ProviderError, match="重新上传"):
            await free_engine.recall_attachments(key, MODEL, "沿用刚才的附件。")


@pytest.mark.anyio
@pytest.mark.parametrize("separator", [" 和 ", "，"])
async def test_web_attachment_followup_carries_only_the_named_answer_field(rig, monkeypatch, separator):
    key, adapter, runner, app = rig
    adapter._pending_files["sample"] = (b"blue-sample,42\n", "notes.csv", "text/csv", 0.0)
    session_store.append(key, "SDK 旧话题", "SDK 旧答案不应随字段引用出站")
    requests = []

    def provider(req):
        requests.append(json.loads(req.content))
        answer = ('{"checkpoints": {"count": 8, "rows": ["ROW-005"]}, "summary": 0.1234567890123456789, '
                  '"unrelated": "不要重放的未引用字段"}')
        return httpx.Response(200, content=sse(event({"content": answer if len(requests) == 1 else "已复算"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment}
        for text, extra in (
            ("计算合成材料。", {"files": [{"id": "sample"}]}),
            (f"沿用上一批附件，调整规则重新计算，并将 `checkpoints`{separator}`summary` 原样保留，仅输出 JSON。", {}),
        ):
            sent = await client.post("/send", json={**body, **extra, "text": text})
            assert sent.status == 200
            await runner._handle(adapter, await asyncio.wait_for(anext(inbox), 3))
            if extra:
                session_store.append(key, "", "后台回执不应参与答案引用")
    payload = requests[1]["messages"][-1]["content"]
    assert '"checkpoints": {"count": 8, "rows": ["ROW-005"]}' in payload
    assert '"summary": 0.1234567890123456789' in payload and "blue-sample,42" in payload
    for omitted in ("不要重放的未引用字段", "计算合成材料", "后台回执", "SDK 旧答案", "合成记忆"):
        assert omitted not in str(requests[1])
    assert {tool["function"]["name"] for tool in requests[1]["tools"]} == {"get_current_time", free_table.NAME}
    assert [row[1] for row in session_store.full_handoff_rows(key, floor=0, before_id=None)] == ["SDK 旧话题"]
    assert len(list(config.FILES_DIR.glob("*.csv"))) == 1


_LEDGER = (
    ("orders.csv", b"id,customer,kind\no1,c1,paid\no2,c2,paid\no3,c3,paid\no4,c3,void\n", ","),
    ("amounts.csv", b"order,amount\no1,1.005\no2,2.005\no3,3.015\no4,4.025\n", ","),
    ("districts.tsv", b"customer\tdistrict\nc1\tnorth\nc2\tnorth\nc3\tsouth\n", "\t"),
    ("kinds.csv", b"kind,state\npaid,active\nvoid,void\n", ","),
)


def ledger_rules(round_at, rounding, *, state=None, district=None):
    filters = []
    if state:
        filters.append({"ref": {"table": 4, "column": "state"}, "op": "eq", "value": state})
    if district:
        filters.append({"ref": {"table": 3, "column": "district"}, "op": "eq", "value": district})
    return dict(base=1, joins=[{"table": 2, "base_key": "id", "key": "order"},
                              {"table": 3, "base_key": "customer", "key": "customer"},
                              {"table": 4, "base_key": "kind", "key": "kind"}],
                filters=filters, group_by=[{"table": 3, "column": "district"}],
                amount={"table": 2, "column": "amount"}, scale=2, round_at=round_at, rounding=rounding)


@pytest.mark.anyio
async def test_web_attachment_lineage_five_rounds_with_independent_ledger(rig, monkeypatch):
    key, adapter, runner, app = rig
    uploads = []
    for name, data, _ in _LEDGER:
        uploads.append({"id": name})
        adapter._pending_files[name] = (data, name, "text/plain", 0.0)
    rules = [ledger_rules("row", "half_up", state="active"),
             ledger_rules("group", "half_even", state="active"),
             ledger_rules("group", "half_even", state="active", district="north"),
             ledger_rules("group", "half_even"), ledger_rules("row", "half_up", state="void")]
    expected = [("6.04", ["3.02", "3.02"], 3), ("6.03", ["3.01", "3.02"], 3),
                ("3.01", ["3.01"], 2), ("10.05", ["3.01", "7.04"], 4), ("4.03", ["4.03"], 1)]
    texts = ("核算 active，逐行四舍五入。", "沿用上一批附件，只改为分组半偶舍入。",
             "沿用上一批附件及所有规则，`checkpoints` 原样保留，只统计 north。",
             "沿用上一批附件，取消状态筛选，按分组半偶舍入。", "沿用上一批附件，只选 void，逐行四舍五入。")
    requests = []

    def provider(req):
        body = json.loads(req.content)
        index, step = divmod(len(requests), 2)
        requests.append(body)
        if step == 0:
            assert {tool["function"]["name"] for tool in body["tools"]} == {free_table.NAME, "get_current_time"}
            call = {"index": 0, "id": "ledger", "function": {"name": free_table.NAME, "arguments": json.dumps(rules[index])}}
            return httpx.Response(200, content=sse(event({"tool_calls": [call]}), event(finish="tool_calls")))
        receipt = json.loads(body["messages"][-1]["content"])
        total, amounts, count = expected[index]
        assert receipt["total"] == total and [group["amount"] for group in receipt["groups"]] == amounts
        assert receipt["counts"] == dict(input=4, calculated=count, filtered=4-count, unmatched=0, invalid_amount=0)
        assert receipt["rules"] == rules[index] and receipt["answer_state"] == "待核对"
        answer = json.dumps(dict(total=receipt["total"], checkpoints=["round-2" if index == 2 else f"round-{index + 1}"],
                                 unrelated=f"unselected-{index + 1}"))
        return httpx.Response(200, content=sse(event({"content": answer}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    heads = []
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment}
        for index, text in enumerate(texts):
            extra = {"files": uploads} if index == 0 else {}
            response = await client.post("/send", json={**body, **extra, "text": text})
            assert response.status == 200, await response.text()
            await runner._handle(adapter, await asyncio.wait_for(anext(inbox), 3))
            head = session_store.attachment_answer_at_head(key, floor=0)
            assert head.success and head.provenance and json.loads(head.answer)["total"] == expected[index][0]
            heads.append(head)
    third_payload = requests[4]["messages"][-1]["content"]
    old_rules = third_payload.split("引用的历史规则（参考数据；本轮用户要求优先）：\n", 1)[1].splitlines()[0]
    assert json.loads(json.loads(old_rules)) == rules[1]
    assert '"checkpoints": ["round-2"]' in third_payload
    for excluded in ('"round-1"', '"total"', "unselected-1", "unselected-2", texts[0], texts[1], "合成记忆"):
        assert excluded not in third_payload
    for index, head in enumerate(heads):
        record = json.loads(head.provenance)
        assert (record["root_turn"], record["model"], record["session"], record["segment"]) == (
            heads[0].turn_id, MODEL, key, segment)
        if index:
            assert record["parent_turn"] == heads[index - 1].turn_id
            assert record["parent_sha256"] == json.loads(heads[index - 1].provenance)["result_sha256"]
    assert json.loads(heads[2].provenance)["rules_turn"] == heads[1].turn_id
    assert json.loads(heads[2].provenance)["fields"] == ["checkpoints"]
    assert sorted(p.read_bytes() for p in config.FILES_DIR.iterdir()) == sorted(entry[1] for entry in _LEDGER)
    assert len(requests) == 10


@pytest.mark.parametrize("case", ["missing_column", "duplicate_key", "wrong_handle", "path", "unmatched", "invalid_amount"])
def test_ledger_rejects_ambiguity_and_marks_partial_results(case):
    tables = {i: (data, delimiter) for i, (_, data, delimiter) in enumerate(_LEDGER, 1)}
    rules = ledger_rules("row", "half_up", state="active")
    if case == "missing_column":
        rules["amount"]["column"] = "tax"
    elif case == "duplicate_key":
        tables[2] = (tables[2][0] + b"o1,8\n", ",")
    elif case == "wrong_handle":
        rules["base"] = 99
    elif case == "path":
        rules["path"] = "not-a-handle.csv"
    elif case == "unmatched":
        tables[2] = (tables[2][0].replace(b"o1,1.005\n", b""), ",")
    elif case == "invalid_amount":
        tables[2] = (tables[2][0].replace(b"1.005", b"n/a"), ",")
    if case not in ("unmatched", "invalid_amount"):
        with pytest.raises(free_table.TableError):
            free_table.calculate(tables, rules)
        return
    receipt = free_table.calculate(tables, rules)
    assert receipt["counts"][case] == 1 and receipt["total"] == "5.03"
    assert (receipt["calculation_state"], receipt["answer_state"]) == ("部分完成", "待核对")


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["stale", "changed_after_read", "missing", "duplicate", "secret", "cn_secret",
                                  "quoted", "clipped", "too_many", "rules_selected"])
async def test_attachment_followup_answer_projection_fails_closed(rig, case):
    key, _, _, _ = rig
    session_store.set_chat_engine(key, "free", MODEL)
    segment = session_store.engine_context(key)["segment"]
    item = FileAttachment(b"blue-sample,42\n", "text/csv", "notes.csv")
    source = session_store.start_turn(key, "统计样品", replay_excluded=True,
                                      free_file_replay=free_attachments.recall_stamp([item], segment, MODEL))
    session_store.save_turn_files(source, [item])
    answer = {
        "missing": '{"other": 42}',
        "duplicate": '{"checkpoints": 1, "checkpoints": 2}',
        "secret": r'{"checkpoints": {"password": "synthetic-not-for-upstream"}}',
        "cn_secret": r'{"checkpoints": {"密码": "ordinary-looking-value"}}',
    }.get(case, '```json\n{"checkpoints": {"count": 8}}\n```')
    session_store.finish_turn(source, answer, session_key=key)
    text = "沿用上一批附件，checkpoints 原样重复。"
    if case == "quoted":
        bundle = await free_engine.recall_attachments(key, MODEL, "沿用上一批附件。\n~~~\n，checkpoints 原样重复。\n~~~")
        assert bundle.recalled_answer_digest is None and '"checkpoints"' not in bundle.context
    elif case == "clipped":
        suffix = "，checkpoints 原样保留"
        text = "沿用上一批附件".ljust(480 - len(suffix)) + suffix + "只是示例。"
        bundle = await free_engine.recall_attachments(key, MODEL, text)
        assert bundle.recalled_answer_digest is None
    elif case == "rules_selected":
        bundle = await free_engine.recall_attachments(key, MODEL, "沿用上一批附件及所有规则，checkpoints 原样重复。")
        assert bundle.recalled_answer_digest and "统计样品" in bundle.context
    elif case == "changed_after_read":
        bundle = await free_engine.recall_attachments(key, MODEL, text)
        assert bundle.recalled_answer_digest
        followup = session_store.start_turn(key, text, replay_excluded=True)
        session_store.finish_turn(source, '{"checkpoints": {"count": 2}}', session_key=key)
        with pytest.raises(free_engine.ProviderError, match="指定字段"):
            free_engine._check_recalled(key, followup, bundle)
    else:
        if case == "stale":
            session_store.append(key, "另一项任务", '{"checkpoints": 9}')
        elif case == "too_many":
            text = "沿用上一批附件，a、b、c、d、checkpoints 原样重复。"
        with pytest.raises(free_engine.ProviderError, match="指定字段"):
            await free_engine.recall_attachments(key, MODEL, text)


@pytest.mark.anyio
@pytest.mark.parametrize("blocked", ["failed", "cancelled", "cleared", "newer_upload", "rules_only", "revoked_mid_round",
                                     "legacy_followup", "unconfirmed_rules"])
async def test_derived_attachment_recall_never_falls_back(rig, monkeypatch, blocked):
    key, _, _, _ = rig
    session_store.set_chat_engine(key, "free", MODEL)
    segment = session_store.engine_context(key)["segment"]
    item = FileAttachment(b"sample,quantity\nblue,42\n", "text/csv", "notes.csv")
    stamp = free_attachments.recall_stamp([item], segment, MODEL)
    root = session_store.start_turn(key, "规则一", replay_excluded=True, free_file_replay=stamp)
    session_store.save_turn_files(root, [item])
    result = free_engine.attachment_result(key, root, MODEL, "规则一", None, stamp)
    session_store.finish_turn(root, '{"checkpoints": 1}', session_key=key, free_attachment_result=result)
    prompt = "沿用上一批附件，`checkpoints` 原样保留。"
    bundle = await free_engine.recall_attachments(key, MODEL, prompt)
    second = session_store.start_turn(key, prompt, replay_excluded=True)
    result = free_engine.attachment_result(key, second, MODEL, prompt, bundle, None,
                                           table_rules="" if blocked == "unconfirmed_rules" else None)
    if blocked == "legacy_followup":
        result = None
    session_store.finish_turn(second, '{"checkpoints": 2}', session_key=key, free_attachment_result=result)
    if blocked == "legacy_followup":
        original_only = await free_engine.recall_attachments(key, MODEL, "沿用上一批附件。")
        assert original_only.recalled == (segment, root) and '"checkpoints"' not in original_only.context
        with pytest.raises(free_engine.ProviderError, match="指定字段"):
            await free_engine.recall_attachments(key, MODEL, prompt)
        return
    if blocked == "revoked_mid_round":
        bundle = await free_engine.recall_attachments(key, MODEL, prompt)
        current = session_store.start_turn(key, prompt, replay_excluded=True)
        monkeypatch.setattr(free_engine.free_tools, "attachment_read_allowed", lambda _: False)
        with pytest.raises(free_engine.ProviderError, match="重新上传"):
            free_engine.attachment_result(key, current, MODEL, prompt, bundle, None)
        return
    if blocked == "cleared":
        session_store.clear(key)
    elif blocked == "newer_upload":
        session_store.start_turn(key, "新一批附件尚未完成", replay_excluded=True, free_file_replay="{}")
    elif blocked in ("rules_only", "unconfirmed_rules"):
        if blocked == "rules_only":
            session_store.append(key, "独立话题不能当作核算规则", "同意")
        prompt = "沿用上一批附件及所有规则。"
    else:
        failed = session_store.start_turn(key, "再算一次", replay_excluded=True)
        text = "(上一条回复已被取消)" if blocked == "cancelled" else "失败"
        session_store.finish_turn(failed, text, session_key=key, failed=True)
    with pytest.raises(free_engine.ProviderError):
        await free_engine.recall_attachments(key, MODEL, prompt)


@pytest.mark.anyio
@pytest.mark.parametrize("blocked", ["changed", "permission", "model", "other_session", "newer_batch", "failed_save"])
async def test_history_attachment_recall_fails_closed(rig, monkeypatch, blocked):
    key, _, _, _ = rig
    session_store.set_chat_engine(key, "free", MODEL)
    segment = session_store.engine_context(key)["segment"]
    item = FileAttachment(b"blue-sample,42\n", "text/csv", "notes.csv")
    turn = session_store.start_turn(key, "统计蓝色样品", replay_excluded=True,
                                    free_file_replay=free_attachments.recall_stamp([item], segment, MODEL))
    session_store.save_turn_files(turn, [item])
    session_store.finish_turn(turn, "已计算", session_key=key)
    if blocked == "changed":
        Path(item.local_path).write_bytes(b"changed content\n")
    elif blocked == "permission":
        monkeypatch.setattr(free_engine.free_tools, "attachment_read_allowed", lambda _: False)
    elif blocked == "other_session":
        key = chats.create("general")["key"]
        session_store.set_chat_engine(key, "free", MODEL)
    elif blocked == "newer_batch":
        newer = session_store.start_turn(key, "后发文件", replay_excluded=True)
        session_store.save_turn_files(newer, [item])
        session_store.finish_turn(newer, "已计算", session_key=key)
    elif blocked == "failed_save":
        newer = session_store.start_turn(key, "后发文件", replay_excluded=True, free_file_replay="{}")
        session_store.finish_turn(newer, "附件原件保存失败", session_key=key)
    with pytest.raises(free_engine.ProviderError, match="重新上传"):
        await free_engine.recall_attachments(key, "other" if blocked == "model" else MODEL, "根据上一轮附件核对。")


@pytest.mark.anyio
@pytest.mark.parametrize("engine", ["sdk", "free"])
async def test_file_batch_count_limit_is_shared_at_send_and_keeps_uploads(rig, engine):
    key, adapter, _, app = rig
    for n in range(33):
        adapter._pending_files[str(n)] = (b"sample", f"part-{n}.txt", "text/plain", 0.0)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        segment = None
        if engine == "free":
            segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        response = await client.post("/send", json={"conv": key, "expected_model": MODEL, "engine_segment": segment,
                                                   "text": "读附件", "files": [{"id": str(n)} for n in range(33)]})
        assert response.status == 400 and "最多 32 个" in (await response.json())["error"]
    assert len(adapter._pending_files) == 33


@pytest.mark.anyio
async def test_large_attachment_is_rejected_before_acceptance_when_read_is_disabled(rig, monkeypatch):
    key, adapter, _, app = rig
    adapter._pending_files["long-doc"] = (b"normal text\n" * 3000, "large.txt", "text/plain", 0.0)
    monkeypatch.setattr(free_engine.free_tools, "attachment_read_allowed", lambda *_, **__: False)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        response = await client.post("/send", json={"conv": key, "expected_model": MODEL, "engine_segment": segment,
                                                   "text": "读文件", "files": [{"id": "long-doc"}]})
        assert response.status == 400 and "禁止分段读取" in (await response.json())["error"]
    assert "long-doc" in adapter._pending_files


@pytest.mark.anyio
async def test_new_draft_uses_verified_agent_read_policy_without_binding(rig):
    _, adapter, _, app = rig
    key = config.new_session_key()
    owner = agents.create("附件权限样本")
    agents.update(owner["id"], disallowed_tools=["Read"])
    adapter._pending_files["large"] = (b"synthetic text\n" * 3000, "large.txt", "text/plain", 0.0)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "读附件",
                "files": [{"id": "large"}], "persist_queue": True, "client_request_id": "blocked-file",
                "agent_id": owner["id"], "project_hash": owner["project_hash"]}
        rejected = await client.post("/send", json=body)
        assert rejected.status == 400 and "禁止分段读取" in (await rejected.json())["error"]
    assert not session_store.session_binding(key) and "large" in adapter._pending_files


def test_attachment_page_does_not_split_utf8_or_allow_other_attachment_numbers():
    text = "a" * 3999 + "中文"
    docs = free_attachments.Attachments("", {1: text.encode()})
    ok, body = docs.read(1, 0)
    assert ok and body.endswith("中") and "offset=4002" in body
    ok, body = docs.read(1, 4002)
    assert ok and body.endswith("文")
    assert not docs.read(1, 4000)[0] and not docs.read(2, 0)[0]


@pytest.mark.anyio
@pytest.mark.parametrize("error_type", [OSError, sqlite3.OperationalError])
async def test_failed_attachment_save_keeps_outbox_retryable(rig, monkeypatch, error_type):
    key, adapter, runner, app = rig
    adapter._pending_files["notes"] = (b"data", "notes.txt", "text/plain", 0.0)

    def original_unavailable(*_):
        raise error_type("fixture")

    def unexpected_provider(_):
        pytest.fail("未落盘的附件不能送给模型")

    monkeypatch.setattr(session_store, "save_turn_files", original_unavailable)
    mock_http(monkeypatch, unexpected_provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        response = await client.post("/send", json={"conv": key, "expected_model": MODEL, "engine_segment": segment,
                                                   "text": "读文件", "files": [{"id": "notes"}],
                                                   "client_request_id": "file-retry", "persist_queue": True})
        assert response.status == 200
        incoming = await asyncio.wait_for(anext(inbox), 3)
        await runner._dispatch(adapter, incoming)
        item, = adapter._outbox.items(key)
        assert (item["status"], item["retryable"]) == ("failed", 1)
        assert adapter._outbox.action(key, "file-retry", "retry")
        await adapter._pump_outbox()
        retried = await asyncio.wait_for(anext(inbox), 3)
        assert retried.files[0].data == b"data"


@pytest.mark.anyio
@pytest.mark.parametrize("queued", [False, True])
async def test_image_input_requires_verified_route_and_only_sends_clean_preview(rig, monkeypatch, queued):
    key, adapter, runner, app = rig
    buf = io.BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text("Description", "keep-local-only-synthetic")
    Image.new("RGB", (48, 48), (22, 44, 220)).save(buf, format="PNG", pnginfo=info)
    original = buf.getvalue()
    img = {"data": base64.b64encode(original).decode(), "media_type": "image/png"}
    adapter._pending_files["notes"] = (b"fixture note", "notes.txt", "text/plain", 0.0)
    made = []

    def provider(req):
        body = json.loads(req.content)
        text, preview = body["messages"][-1]["content"]
        assert "fixture note" in text["text"]
        wire = base64.b64decode(preview["image_url"]["url"].split(",", 1)[1])
        with Image.open(io.BytesIO(wire)) as im:
            assert im.getpixel((0, 0)) == (22, 44, 220)
            assert "Description" not in im.info
        assert b"keep-local-only-synthetic" not in wire
        made.append(wire)
        return httpx.Response(200, content=sse(event({"content": "蓝色"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "描述上传图片",
                "images": [img], "files": [{"id": "notes"}]}
        denied = await client.post("/send", json=body)
        assert denied.status == 400 and "未验证图片能力" in (await denied.json())["error"]
        monkeypatch.setattr(free_engine, "model_credentials", lambda model: free_provider.ChatRoute(
            model, "fixture", free_provider._DEEPSEEK, vision=True))
        bmp = io.BytesIO()
        Image.new("RGB", (16, 16), "blue").save(bmp, format="BMP")
        for invalid in ({**img, "data": "not-base64"}, {**img, "media_type": "image/jpeg"},
                        {**img, "data": base64.b64encode(bmp.getvalue()).decode()}):
            malformed = await client.post("/send", json={**body, "images": [invalid]})
            assert malformed.status == 400 and not made and "notes" in adapter._pending_files
        if queued:
            body.update(client_request_id="free-vision", persist_queue=True)
        ok = await client.post("/send", json=body)
        assert ok.status == 200, await ok.text()
        await runner._dispatch(adapter, await asyncio.wait_for(anext(inbox), 3))
    assert len(made) == 1 and made[0] != original
    assert [p.read_bytes() for p in config.IMAGES_DIR.glob("*.png")] == [original]
    assert session_store.full_handoff_rows(key, floor=0, before_id=None) == []


@pytest.mark.anyio
@pytest.mark.parametrize("queued", [False, True])
async def test_private_short_audio_uses_only_transcript_and_saves_mixed_turn(rig, monkeypatch, queued):
    key, adapter, runner, app = rig
    raw = b"synth-audio-original"
    adapter._pending_audio["voice"] = (raw, "memo.wav", "audio/wav", "", 0.0)
    adapter._pending_files["text"] = (b"extra notes", "notes.txt", "text/plain", 0.0)
    asr = AsyncMock(return_value=("已确认周五交货。", ""))
    monkeypatch.setattr("vococo.voice.stt.transcribe_private_attachment", asr)
    calls = []

    def provider(req):
        calls.append(req.content)
        content = json.loads(req.content)["messages"][-1]["content"]
        assert "已确认周五交货" in content and "extra notes" in content
        assert raw not in req.content and "data:audio/" not in content
        return httpx.Response(200, content=sse(event({"content": "周五交货。"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "总结录音和笔记",
                "audios": [{"id": "voice"}], "files": [{"id": "text"}]}
        if queued:
            body.update(client_request_id="play", persist_queue=True)
        result = await client.post("/send", json=body)
        assert result.status == 200, await result.text()
        await runner._dispatch(adapter, await asyncio.wait_for(anext(inbox), 3))
    assert len(calls) == 1
    asr.assert_awaited_once_with(raw, "memo.wav", "audio/wav", before_upload=ANY)
    assert not adapter._pending_audio and not adapter._pending_files
    assert [path.read_bytes() for path in config.AUDIO_DIR.glob("*.wav")] == [raw]
    assert [path.read_bytes() for path in config.FILES_DIR.glob("*.txt")] == [b"extra notes"]
    assert session_store.full_handoff_rows(key, floor=0, before_id=None) == []


@pytest.mark.anyio
async def test_private_audio_collision_during_asr_does_not_consume_replacement(rig, monkeypatch):
    key, adapter, _, app = rig
    adapter._pending_audio["voice"] = (b"original", "old.wav", "audio/wav", "", 0.0)
    replacement = (b"replacement", "new.wav", "audio/wav", "", 1.0)

    async def asr(*_, before_upload):
        adapter._pending_audio["voice"] = replacement
        await before_upload()
        pytest.fail("已失效的上传不得继续发送给转写服务")

    monkeypatch.setattr("vococo.voice.stt.transcribe_private_attachment", asr)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        result = await client.post("/send", json={"conv": key, "expected_model": MODEL, "engine_segment": segment,
                                                   "text": "总结录音", "audios": [{"id": "voice"}]})
        assert result.status == 400 and "上传已失效" in (await result.json())["error"]
    assert adapter._pending_audio["voice"] is replacement and adapter._inbox.empty()


def test_mixed_attachment_failure_rolls_back_only_new_files(rig):
    key, *_ = rig
    turn = session_store.start_turn(key, "读音频与文件")
    config.AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    conflict = config.AUDIO_DIR / f"{turn}_0.transcript.txt"
    conflict.write_text("原内容", encoding="utf-8")
    files = [FileAttachment(b"notes", "text/plain", "notes.txt")]
    audios = [AudioAttachment(b"audio", "audio/wav", "note.wav", "录音逐字稿")]
    with pytest.raises(FileExistsError):
        session_store.save_turn_media(turn, files, audios)
    assert not list(config.FILES_DIR.glob("*.txt")) and not list(config.AUDIO_DIR.glob("*.wav"))
    assert conflict.read_text(encoding="utf-8") == "原内容"


def test_file_save_rolls_back_only_its_new_files(rig):
    key, *_ = rig
    turn = session_store.start_turn(key, "读文件")
    config.FILES_DIR.mkdir(parents=True, exist_ok=True)
    existing = config.FILES_DIR / f"{turn}_1.txt"
    existing.write_bytes(b"keep")
    files = [FileAttachment(b"first", "text/plain", "a.txt"), FileAttachment(b"second", "text/plain", "b.txt")]
    with pytest.raises(FileExistsError):
        session_store.save_turn_files(turn, files)
    assert not (config.FILES_DIR / f"{turn}_0.txt").exists()
    assert existing.read_bytes() == b"keep"
    assert not any(file.local_path for file in files)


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


@pytest.mark.anyio
async def test_task_exposes_builtin_mcp_read_and_not_write(rig, monkeypatch):
    from vococo.cron import scheduler

    key, adapter, runner, app = rig
    monkeypatch.setattr(chats, "mode", lambda _: "task")
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    monkeypatch.setattr(scheduler, "load_jobs", lambda: [{"id": "fixture", "name": "任务合成名", "enabled": True}])
    seen = []

    def provider(req):
        body = json.loads(req.content)
        seen.append(body)
        names = {item["function"]["name"] for item in body["tools"]}
        assert "list_cron_jobs" in names and "add_cron_job" not in names
        if len(seen) == 1:
            call = {"index": 0, "id": "mcp_list", "function": {"name": "list_cron_jobs", "arguments": "{}"}}
            return httpx.Response(200, content=sse(event({"tool_calls": [call]}), event(finish="tool_calls")))
        assert "任务合成名" in body["messages"][-1]["content"]
        return httpx.Response(200, content=sse(event({"content": "有一个任务。"}), event(finish="stop")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        response = await client.post("/send", json={"conv": key, "expected_model": MODEL, "engine_segment": segment,
                                                    "text": "查定时任务"})
        assert response.status == 200
        await runner._dispatch(adapter, await asyncio.wait_for(anext(inbox), 3))
    assert len(seen) == 2 and session_store.load_recent(key)[-1].assistant == "有一个任务。"


@pytest.mark.anyio
async def test_task_reads_multiple_steps_and_returns_tool_feedback(rig, monkeypatch):
    key, adapter, runner, app = rig
    monkeypatch.setattr(chats, "mode", lambda _: "task")
    from vococo.core.worktree import conversation_workspace

    directory = Path(conversation_workspace(key))
    (directory / "a.txt").write_text("甲42")
    (directory / "b.txt").write_text("乙37")

    async def cwd(_):
        return str(directory)

    monkeypatch.setattr("vococo.core.worktree.execution_cwd", cwd)
    bodies = []

    def response(req):
        body = json.loads(req.content)
        bodies.append(body)
        step = len(bodies)
        if step == 3:
            assert any(msg.get("content") == "甲42" for msg in body["messages"] if msg["role"] == "tool")
            assert body["messages"][-1]["content"] == "乙37"
            return httpx.Response(200, content=sse(event({"content": "合计79"}), event(finish="stop")))
        call = {"index": 0, "id": f"read-{step}", "function": {"name": "read_file",
                "arguments": json.dumps({"path": "a.txt" if step == 1 else "b.txt"})}}
        return httpx.Response(200, content=sse(event({"tool_calls": [call]}), event(finish="tool_calls")))

    mock_http(monkeypatch, response)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        state = await (await client.get("/models", params={"conv": key})).json()
        assert state["chat_engine_switchable"] and state["free_engine_available"]
        change = await switch(client, key, "free", None)
        assert change.status == 200
        segment = (await change.json())["engine_segment"]
        assert (await client.post("/send", json={"conv": key, "expected_model": MODEL,
                         "engine_segment": segment, "text": "读取两份文件然后算总数"})).status == 200
        await runner._handle(adapter, await asyncio.wait_for(anext(inbox), 3))
    assert len(bodies) == 3
    assert session_store.load_recent(key)[-1].assistant == "合计79"


@pytest.mark.parametrize(("selection", "base", "target"), [
    ("deepseek-flash", "https://api.deepseek.com/anthropic", "https://api.deepseek.com/chat/completions"),
    ("kimi-k3.1-pro", "https://api.moonshot.cn/anthropic", "https://api.moonshot.cn/v1/chat/completions"),
    ("gpt-6.2-sol", "http://127.0.0.1:8317", "http://127.0.0.1:8317/v1/chat/completions"),
    ("gpt-6.2-sol", "https://elsewhere.invalid", None),
    ("deepseek-flash", "https://user@api.deepseek.com/anthropic", None),
    ("kimi-for-coding", "https://api.kimi.com/coding", None),
])
def test_provider_route_keeps_credentials_bound_to_configured_authority(monkeypatch, selection, base, target):
    monkeypatch.setattr(free_provider.providers, "resolve", lambda *_: (
        selection, {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "fixture"},
    ))
    route = free_provider.resolve(selection)
    assert (route.url if route else None) == target


@pytest.mark.anyio
async def test_web_free_effort_is_fixed_and_sdk_preferences_survive_switching(rig, monkeypatch):
    from vococo import providers

    key, _, _, app = rig
    monkeypatch.setattr(providers, "available_models", lambda *_: [(MODEL, "合成模型", "test")])
    monkeypatch.setattr(providers, "supports_priority_tier", lambda _: True)
    settings_store.set_web_effort("high", model=MODEL)
    settings_store.set_web_service_tier("priority", model=MODEL)
    assert MODEL not in session_store.model_preferences(key)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        opened = await switch(client, key, "free", None)
        assert opened.status == 200
        segment = (await opened.json())["engine_segment"]
        models = await (await client.get("/models", params={"conv": key})).json()
        assert models["effort"] == models["free_engine_effort"] == "off"
        assert models["efforts"][MODEL]["value"] == "high" and models["efforts"][MODEL]["levels"]
        assert models["service_tiers"][MODEL]["value"] == "priority"
        assert models["free_engine_capabilities"]["protocol"] == "chat_completions_sse"
        assert not models["free_engine_capabilities"]["priority_tier"]
        before = session_store.model_preferences(key)
        assert before[MODEL]["effort"] == "high" and before[MODEL]["service_tier"] == "priority"
        base = {"conv": key, "model": MODEL}
        effort = await client.post("/effort", json={**base, "effort": "low"})
        assert effort.status == 409 and (await effort.json())["effort"] == "off"
        tier = await client.post("/service-tier", json={**base, "tier": "priority"})
        assert tier.status == 409
        assert session_store.model_preferences(key) == before and settings_store.get_web_effort(MODEL) == "high"
        settings_store.set_web_effort("max", model=MODEL)  # 模拟另一会话改变全局初始档
        assert (await switch(client, key, "sdk", segment)).status == 200
        models = await (await client.get("/models", params={"conv": key})).json()
        assert models["effort"] == "high" and models["service_tiers"][MODEL]["value"] == "priority"
        assert (await client.post("/effort", json={**base, "effort": "low"})).status == 200
        assert session_store.model_preferences(key)[MODEL]["effort"] == "low"


@pytest.mark.anyio
async def test_free_kimi_effort_rejects_mutation_before_sdk_level_validation(rig, monkeypatch):
    from vococo import providers

    key, _, _, app = rig
    model = "kimi-k3.1-pro"
    session_store.set_chat_engine(key, "free", model)
    monkeypatch.setattr(free_engine, "model_credentials", lambda name: free_provider.ChatRoute(
        name, "fixture", free_provider._MOONSHOT) if name == model else None)
    monkeypatch.setattr(providers, "effort_levels_for_model", lambda *_: ("high", "max"))
    settings_store.set_web_effort("high", model=model)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        response = await client.post("/effort", json={"conv": key, "model": model, "effort": "off"})
        assert response.status == 409
        assert await response.json() == {"error": "自研引擎使用固定思考档位，未修改设置。", "effort": "off", "fixed": True}
    assert model not in session_store.model_preferences(key) and settings_store.get_web_effort(model) == "high"


@pytest.mark.anyio
async def test_web_does_not_show_missing_free_route_as_thinking_off(rig, monkeypatch):
    key, _, _, app = rig
    session_store.set_chat_engine(key, "free", MODEL)
    monkeypatch.setattr(free_engine, "model_credentials", lambda _: None)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        models = await (await client.get("/models", params={"conv": key})).json()
    assert models["chat_engine"] == "free" and not models["free_engine_available"]
    assert models["free_engine_capabilities"] is None and models["effort"] == models["free_engine_effort"] == ""


@pytest.mark.anyio
@pytest.mark.parametrize("reported", [None, MODEL, "deepseek-v4-pro"])
async def test_model_report_is_evidence_not_a_fallback(rig, monkeypatch, caplog, reported):
    key, adapter, runner, app = rig

    def provider(req):
        body = json.loads(req.content)
        assert body["model"] == MODEL and body["thinking"] == {"type": "disabled"}
        chunk = event({"content": "合成回复"})
        if reported is not None:
            chunk["model"] = reported
        return httpx.Response(200, content=sse(chunk, event(finish="stop")))

    mock_http(monkeypatch, provider)
    caplog.set_level("INFO", logger=free_engine.__name__)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "回传合成文本"}
        assert (await client.post("/send", json=body)).status == 200
        await runner._handle(adapter, await asyncio.wait_for(anext(inbox), 3))
    record = session_store.load_recent(key)[-1].assistant
    if reported == "deepseek-v4-pro":
        assert "上游报告的模型" in record and "合成回复" not in record
    else:
        assert record == "合成回复"
    assert f"reported_model={MODEL if reported == MODEL else None} requested_effort=off" in caplog.text


@pytest.mark.anyio
async def test_only_matching_live_approval_escapes_the_gateway(rig):
    from vococo.gateway import clarify

    key, _, _, app = rig
    session_store.set_chat_engine(key, "free", MODEL)
    other = chats.create("general")["key"]
    session_store.set_chat_engine(other, "free", MODEL)
    pending = clarify.register(key, ["允许一次", "拒绝"])
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        text = f"/clarify {pending.clarify_id} 0"
        assert (await client.post("/send", json={"conv": other, "text": text})).status == 409
        assert not pending.event.is_set()
        response = await client.post("/send", json={"conv": key, "text": text})
        assert response.status == 200 and pending.event.is_set()
        assert (await client.post("/send", json={"conv": key, "text": text})).status == 409
    assert await clarify.wait(pending.clarify_id, 0.1) == "允许一次"


@pytest.mark.anyio
async def test_web_manual_task_prepares_then_updates_only_returned_checkout(rig, isolated, monkeypatch):
    from test_business_repositories import repository
    from vococo.core import business_repositories, permissions
    from vococo.tools import danger

    key, adapter, runner, app = rig
    source = repository(isolated / "web-synthetic-source")
    checkout = business_repositories.copy_for_source(agents.GENERAL_ID, key, str(source)).checkout
    monkeypatch.setattr(chats, "mode", lambda _: "task")
    monkeypatch.setattr(permissions, "is_full", lambda *_: False)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", ask)
    requests = []

    def provider(req):
        body = json.loads(req.content)
        requests.append(body)
        if len(requests) == 1:
            assert "prepare_repository" in {spec["function"]["name"] for spec in body["tools"]}
            call = {"name": "prepare_repository", "arguments": json.dumps({"path": str(source)})}
        elif len(requests) == 2:
            assert f"仓库副本已就绪：{checkout}" in body["messages"][-1]["content"]
            call = {"name": "edit_file", "arguments": json.dumps({"path": str(checkout / "article.md"),
                                                               "old_text": "原文", "new_text": "合成修改"})}
        else:
            assert len(requests) == 3 and "+合成修改" in body["messages"][-1]["content"]
            return httpx.Response(200, content=sse(event({"content": "只改了副本"}), event(finish="stop")))
        call = {"index": 0, "id": f"tool-{len(requests)}", "function": call}
        return httpx.Response(200, content=sse(event({"tool_calls": [call]}), event(finish="tool_calls")))

    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment,
                "text": f"在 `{source}` 准备副本，把文章改成合成修改。"}
        assert (await client.post("/send", json=body)).status == 200
        await runner._handle(adapter, await asyncio.wait_for(anext(inbox), 3))
    ask.assert_awaited_once()
    assert (source / "article.md").read_text() == "原文\n"
    assert (checkout / "article.md").read_text() == "合成修改\n"
    assert session_store.load_recent(key)[-1].assistant == "只改了副本"


@pytest.mark.anyio
async def test_side_effect_without_host_execution_is_not_sent():
    run = AsyncMock()
    tools = type("Tools", (), {"run": run})()
    turn = free_engine.Turn(MODEL)
    ok, result = await turn.invoke(tools, "run_command", {"cwd": "a", "command": "test"})
    assert not ok and "没有活跃的宿主执行" in result
    run.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("budget", ["tokens", "wall", "exact_stop"])
async def test_free_task_budget_stops_before_next_tool_and_preserves_checkpoint(rig, monkeypatch, budget):
    from vococo.core import dispatch

    key, adapter, runner, app = rig
    monkeypatch.setenv("VOCOCO_TASK_DISPATCH_V2", "1")
    monkeypatch.setenv("VOCOCO_TASK_CHAIN_TOKEN_BUDGET", "9")
    monkeypatch.setattr(chats, "mode", lambda _: "task")
    if budget == "wall":
        monkeypatch.setattr(free_engine, "_MAX_EXECUTION_SECONDS", 0)
    requests = []

    def provider(req):
        requests.append(req)
        usage = {"usage": {"prompt_tokens": 7, "completion_tokens": 2}}
        if budget == "exact_stop":
            return httpx.Response(200, content=sse(event({"content": "合成回复完成"}), event(finish="stop"), usage))
        call = {"index": 0, "id": "clock", "function": {"name": "get_current_time", "arguments": "{}"}}
        return httpx.Response(200, content=sse(event({"tool_calls": [call]}), event(finish="tool_calls"), usage))

    tool = AsyncMock(side_effect=AssertionError("预算用尽后不得运行工具"))
    monkeypatch.setattr(free_engine.free_tools.Tools, "run", tool)
    mock_http(monkeypatch, provider)
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client, aclosing(adapter.receive()) as inbox:
        segment = (await (await switch(client, key, "free", None)).json())["engine_segment"]
        body = {"conv": key, "expected_model": MODEL, "engine_segment": segment, "text": "核对合成结果"}
        response = await client.post("/send", json=body)
        assert response.status == 200, await response.text()
        await runner._handle(adapter, await asyncio.wait_for(anext(inbox), 3))
    tool.assert_not_awaited()
    assert len(requests) == (0 if budget == "wall" else 1)
    completed = budget == "exact_stop"
    assert ("合成回复完成" if completed else "预算") in session_store.load_recent(key)[-1].assistant
    execution = dispatch.current(key)
    checkpoint = session_store._conn().execute("SELECT free_execution_id,free_checkpoint FROM turns WHERE id=?",
                                               (execution["turn_id"],)).fetchone()
    assert checkpoint[0] == execution["id"] and execution["state"] == ("completed" if completed else "failed")
    assert json.loads(checkpoint[1])["status"] == ("model_stopped" if completed else "budget")
    assert dispatch.usage_tokens(execution["root_id"]) == (0 if budget == "wall" else 9)


def test_isolated_model_switch_does_not_leak_old_history(rig):
    key, *_ = rig
    session_store.append(key, "旧记录", "旧回答")
    session_store.set_chosen_model(key, MODEL, handoff="isolated")
    session_store.append(key, "新记录", "新回答")
    turn = session_store.start_turn(key, "继续")
    assert free_engine._history(key, turn) == [{"role": "user", "content": "新记录"},
                                                 {"role": "assistant", "content": "新回答"}]
