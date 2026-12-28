import json
import uuid
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.gateway import agy_acp, agy_handoff, agy_trial, core, settings_store, stats
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import session_store

HIGH = "agy-native:gemini-4-neon"
LOW = "agy-native:gemini-4-argon"
SPEC = {
    "generation": "new",
    "models": {
        HIGH: {"base": "gemini-4-neon", "label": "Gemini 4 Neon",
               "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "high"},
        LOW: {"base": "gemini-4-argon", "label": "Gemini 4 Argon",
              "efforts": ["low", "medium", "high"], "default_effort": "high"},
    },
}


def native_spec_for(ids):
    return {"generation": "new", "models": {key: SPEC["models"][key] for key in ids}}
NATIVE_ID = "3596d05e-5d0e-47a7-b5a8-77aee32011d2"


@pytest.mark.anyio
async def test_web_native_binding_only_after_success(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "test-web")
    monkeypatch.setattr(settings_store, "_PATH", isolated / "settings.json")
    monkeypatch.setattr(agy_trial, "cli_binary", lambda: Path("/bin/sh"))
    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    monkeypatch.setattr(stats, "_LOGS_DIR", isolated / "claude-logs")
    monkeypatch.setattr(stats, "_stats_db", None)
    settings_store.set_web_default_model("deepseek-flash")
    called = []
    first_attempt_starts = []
    brain = isolated / "brain"
    brain.mkdir(exist_ok=True)
    monkeypatch.setattr(config, "AI_BRAIN_DIR", brain)
    rules = brain / "AGENTS.md"
    rules.write_text("# 回复偏好\n\n测试规则：只说结论。\n\n## 其他规则\n不发送的规则", encoding="utf-8")

    async def spec():
        return native_spec_for((HIGH, LOW))

    workspace = isolated / "workspaces" / "agy-handoff" / "abc123-test"
    (workspace / ".agents").mkdir(parents=True)
    (workspace / ".agents/mcp_config.json").write_text(json.dumps({"mcpServers": {}}))
    meta = {"agent_id": "general", "global_agent_id": "general", "workspace": str(workspace)}

    def prepare(key, *, draft_owner=None):
        assert draft_owner is None
        return dict(meta)

    def prepare_into(path, key, *, draft_owner=None):
        assert Path(path) == workspace
        return dict(meta)

    async def stream_turn(cwd, timeout, model, prompt, *, effort=None, session_id=None, **kwargs):
        called.append((str(cwd), model, effort, session_id))
        assert (timeout, kwargs["max_timeout"], kwargs["progress_window"]) == (360, 720, 180)
        assert prompt.startswith("本会话由 vococo 网页代理")
        assert "不发送的规则" not in prompt
        if prompt.endswith("skip unsafe style"):
            assert "回复偏好" not in prompt
            assert secret not in prompt
        elif session_id:
            assert "测试规则：先说结果。" in prompt
            assert "测试规则：只说结论。" not in prompt
        else:
            assert "测试规则：只说结论。" in prompt
        if prompt.endswith("first failure"):
            first_attempt_starts.append(kwargs["started_at"])
            if len(first_attempt_starts) == 1:
                raise agy_acp.AcpError("agy_model_unavailable")
            yield "tool", {"phase": "start", "id": "tool-1", "name": "read_file", "input": {"Path": "/tmp/a"}}
            yield "tool", {"phase": "end", "id": "tool-1", "name": "read_file",
                           "status": "completed", "output": "已有工具结果"}
            yield "delta", "已有部分正文。"
            raise agy_acp.AcpError("agy_timeout")
        if prompt.endswith("test search"):
            raise agy_acp.AcpError("agy_unexpected_tool")
        yield "session", NATIVE_ID
        yield "delta", "测试通过"
        yield "context_usage", (9999, 200000)
        if model == "gemini-4-neon":
            yield "turn_usage", {"in_tok": 80, "out_tok": 10, "total_tokens": 100}
        yield "done", None

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_handoff, "prepare", prepare)
    monkeypatch.setattr(agy_handoff, "prepare_into", prepare_into)
    monkeypatch.setattr(agy_acp, "stream_turn", stream_turn)
    adapter = WebAdapter()
    async def no_server():
        pass

    monkeypatch.setattr(adapter, "_start_server", no_server)
    runner = GatewayRunner([adapter])
    app = web.Application()
    app.add_routes([web.get("/models", adapter._handle_models), web.post("/model", adapter._handle_model_switch),
                    web.get("/stats", adapter._handle_stats),
                    web.post("/effort", adapter._handle_effort_switch), web.post("/send", adapter._handle_send)])
    conv = "session:" + uuid.uuid4().hex

    async with TestClient(TestServer(app), headers={"X-Auth-Token": "test-web"}) as client:
        async def choose(model, **extra):
            return await client.post("/model", json={"conv": conv, "model": model, **extra})

        async def send(text, model):
            resp = await client.post("/send", json={"conv": conv, "agent_id": "general", "text": text,
                                                    "agy_trial_model": model})
            assert resp.status == 200, await resp.text()
            await runner._handle(adapter, await anext(adapter.receive()))

        before = await (await client.get("/models", params={"conv": conv})).json()
        assert any(item[2] == "agy-native" for item in before["choices"])
        assert before["efforts"][HIGH]["value"] == "high"
        assert [level[0] for level in before["efforts"][HIGH]["levels"]] == ["low", "medium", "high", "xhigh"]
        effort_resp = await client.post("/effort", json={"conv": conv, "model": HIGH, "effort": "xhigh"})
        assert effort_resp.status == 200
        after_effort = await (await client.get("/models", params={"conv": conv})).json()
        assert after_effort["efforts"][HIGH]["value"] == "xhigh"
        assert (await client.post("/effort", json={"conv": conv, "model": HIGH, "effort": "bogus"})).status == 400
        assert (await choose("agy-native:missing")).status == 400
        assert (await choose(HIGH)).status == 200
        secret = 'synthetic-test-secret-value'
        monkeypatch.setattr(config, 'DASHSCOPE_API_KEY', secret)
        body = {"conv": conv, "agent_id": "general", "agy_trial_model": HIGH}
        assert (await client.post('/send', json={**body, 'text': secret})).status == 400
        assert not session_store.load_recent(conv) and adapter._inbox.empty()
        assert (await client.post('/send', json={**body, 'text': '/help', 'library_refs': ['test']})).status == 400
        await send("first failure", HIGH)
        assert session_store.agy_native_session(conv) is None
        assert len(first_attempt_starts) == 2 and first_attempt_starts[0] == first_attempt_starts[1]
        timed_out = session_store.load_history(conv, full_events=True)[-1]
        assert "已有部分正文" in timed_out["assistant"] and "工具结果已保留" in timed_out["assistant"]
        assert timed_out["events"][0]["preview"] == "已有工具结果"
        assert "工具结果已保留" in timed_out["events"][-1]["text"]
        frames = [json.loads(data) for _, data in adapter._buffer]
        assert any(frame["type"] == "text" and "工具结果已保留" in str(frame) for frame in frames)
        await send("test search", HIGH)
        assert session_store.agy_native_session(conv) is None
        assert "Antigravity 的工具调用被拒绝" in str(session_store.load_recent(conv))
        assert "用户消息：" not in str(session_store.load_recent(conv))
        assert (await choose("deepseek-flash", handoff="fresh")).status == 200
        assert (await choose(HIGH, handoff="fresh")).status == 200
        await send("first success", HIGH)
        lock = session_store.agy_native_session(conv)
        assert lock["id"] == NATIVE_ID
        assert core.handle_command("/model deepseek-flash", conv, HIGH).new_model is None
        assert session_store.get_chosen_model(conv) == HIGH
        assert (await choose(LOW)).status == 200
        rules.write_text("# 回复偏好\n\n测试规则：先说结果。", encoding="utf-8")
        await send("same native session", LOW)
        assert called[-1] == (lock["cwd"], "gemini-4-argon", "high", NATIVE_ID)
        assert session_store.agy_native_session(conv) == lock
        for unsafe in (secret, "Authorization: Bearer synthetic_unknown_value"):
            rules.write_text(f"# 回复偏好\n\n测试规则：{unsafe}", encoding="utf-8")
            await send("skip unsafe style", LOW)
            assert "测试通过" in str(session_store.load_recent(conv)[-1])
        assert len(called) == 7
        locked = await (await client.get("/models", params={"conv": conv})).json()
        assert not locked["agy_handoff"]
        assert {HIGH, LOW} <= {x[0] for x in locked["choices"]}
        assert any(group != "agy-native" for _, _, group in locked["choices"])
        assert locked["default"] == "deepseek-flash"

        resp = await client.get("/stats?range=all")
        assert resp.status == 200, await resp.text()
        usage = await resp.json()
        assert usage["overview"]["total_tokens"] == 100
        rows = {row["model"]: row for row in usage["models"]}
        assert set(rows) == {HIGH, LOW}
        assert rows[HIGH]["turns"] == 1 and rows[HIGH]["calls"] is None
        assert (rows[HIGH]["in_tok"], rows[HIGH]["out_tok"], rows[HIGH]["total_tokens"]) == (80, 10, 100)
        assert rows[LOW]["turns"] == 3 and rows[LOW]["in_tok"] is None
        assert rows[HIGH]["cost"] is None and rows[LOW]["cost"] is None
        session = next(row for row in usage["sessions"] if row["key"] == conv)
        assert session["tokens"] == 100 and session["ctx"] == 9999
        assert {row["model"]: row["turns"] for row in session["models"]} == {HIGH: 1, LOW: 3}
        assert (await choose("deepseek-flash")).status == 200
        assert session_store.get_chosen_model(conv) == "deepseek-flash"


@pytest.mark.anyio
@pytest.mark.parametrize("return_model", [LOW, "agy-native:claude-opus-5-5", "agy-native:claude-sonnet-5-5"])
async def test_cross_engine_switch_replays_allowed_history(isolated, monkeypatch, return_model):
    import base64
    import io

    from PIL import Image

    from vococo.core import worktree
    from vococo.core.agent import AgentReply, Done
    from vococo.gateway import web_bridge

    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "test-web")
    monkeypatch.setattr(settings_store, "_PATH", isolated / "settings.json")
    monkeypatch.setattr(agy_trial, "cli_binary", lambda: Path("/bin/sh"))
    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    settings_store.set_web_default_model("deepseek-flash")
    monkeypatch.setattr(settings_store, "web_providers_raw", lambda: {
        "codex-gpt": {"model": "gpt-6.2-sol", "base_url": "http://127.0.0.1:8317", "api_key": "synthetic"},
        "remote": {"model": "gpt-elsewhere", "base_url": "https://example.com", "api_key": "synthetic"},
    })
    monkeypatch.setattr(config, "IMAGES_DIR", isolated / "images")
    image_file = io.BytesIO()
    Image.new("RGB", (20, 20), "green").save(image_file, format="PNG")
    image_data = base64.b64encode(image_file.getvalue()).decode()
    acp, sdk = [], []
    conv = "session:" + uuid.uuid4().hex
    workspace = isolated / "workspaces" / "agy-handoff" / "session-test"
    workspace.mkdir(parents=True)
    meta = {"agent_id": "general", "workspace": str(workspace)}

    async def spec():
        data = native_spec_for((HIGH, LOW))
        if return_model not in data["models"]:
            data["models"][return_model] = {**data["models"][HIGH], "base": return_model.split(":", 1)[1]}
        return data

    async def acp_turn(cwd, timeout, model, prompt, *, session_id=None, **kwargs):
        acp.append((prompt, session_id, kwargs.get("image_blocks"), kwargs.get("replay_blocks")))
        yield "session", session_id or str(uuid.uuid4())
        if "第一次 AGY" in prompt:
            yield "context_usage", (0, 1_048_576)
            yield "context_usage", (10_718, 1_048_576)
        yield "delta", "AGY_RESULT"

    async def normal_turn(history, prompt, *, resume, model, **kwargs):
        replay = kwargs.get("replay")
        blocks = replay.blocks(gemini=False, vision=True, can_read=True) if replay and not resume else []
        sdk.append((model, history, resume, blocks))
        yield Done(AgentReply("NORMAL_RESULT", [], None, False, context_tokens=4200,
                              turn_tokens=80, context_window=200_000, model=model, sdk_session_id="sdk-ok"))

    async def cwd(key):
        return str(isolated)

    async def no_title(*args):
        pass

    def prepare(*_):
        workspace.mkdir(exist_ok=True)
        return meta

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_handoff, "prepare", prepare)
    monkeypatch.setattr(agy_handoff, "prepare_into", lambda *_: meta)
    image_cap = False

    async def image_available():
        return image_cap

    monkeypatch.setattr(agy_acp, "image_input_available", image_available)
    monkeypatch.setattr(agy_acp, "stream_turn", acp_turn)
    monkeypatch.setattr(worktree, "execution_cwd", cwd)
    monkeypatch.setattr(core, "stream_turn", normal_turn)
    adapter = WebAdapter()
    monkeypatch.setattr(adapter, "_summarize_title", no_title)
    async def no_server():
        pass

    monkeypatch.setattr(adapter, "_start_server", no_server)
    runner = GatewayRunner([adapter])
    adapter.set_model_switch_callback(runner.update_model_cache)
    monkeypatch.setattr(web_bridge, "session_busy", runner.session_busy)
    app = web.Application()
    app.add_routes([web.post("/model", adapter._handle_model_switch), web.post("/send", adapter._handle_send),
                    web.post("/turn/regenerate", adapter._handle_turn_regenerate),
                    web.get("/history", adapter._handle_history), web.get("/models", adapter._handle_models)])
    # 先走普通通道，然后模拟另外两轮含附件和合成凭据的历史。
    session_store.set_chosen_model(conv, "claude-sonnet-5")
    session_store.record_usage(conv, 4000, 100, window=200_000, model="claude-sonnet-5")
    session_store.append(conv, "SYNTHETIC SONNET\n\nhttps://example.com/library-only", "SONNET_CONTEXT")
    failed = session_store.start_turn(conv, "FAILED_QUERY")
    session_store.finish_turn(failed, "FAILED_RESULT", session_key=conv, failed=True)
    session_store.append_external(conv, "OLD_EXTERNAL_RESULT", "synthetic-old-result")
    assert session_store.external_context_state(conv, None)[1]
    media = session_store.start_turn(conv, "ATTACHMENT_MARKER")
    session_store.finish_turn(media, "附图内容", session_key=conv)
    session_store._conn().execute("UPDATE turns SET images=? WHERE id=?", ('["mock.png"]', media))
    session_store.append(conv, "Authorization: Bearer synthetic_unknown_value", "SECRET_ROW")

    async with TestClient(TestServer(app), headers={"X-Auth-Token": "test-web"}) as client:
        async def choose(model, **params):
            return await client.post("/model", json={"conv": conv, "model": model, **params})

        async def send(text, marker="", **params):
            return await client.post("/send", json={"conv": conv, "agent_id": "general", "text": text,
                                                    "agy_trial_model": marker, **params})

        async def last_history():
            response = await client.get("/history", params={"conv": conv})
            return (await response.json())["turns"][-1]

        def last_done():
            events = [json.loads(data) for _, data in adapter._buffer]
            return next(event for event in reversed(events) if event["type"] == "done")

        switched = await choose(HIGH, previous_model="claude-sonnet-5")
        assert switched.status == 200
        switched_meta = await switched.json()
        assert (switched_meta["ctx_tokens"], switched_meta["ctx_window"], switched_meta["total_tokens"]) == (0, 0, 100)
        assert "/compact" in switched_meta["blocked_commands"]
        models = await (await client.get("/models", params={"conv": conv})).json()
        assert models["blocked_commands"] == switched_meta["blocked_commands"]
        stale = await send("纯文字但无标记")
        assert stale.status == 409 and (await stale.json())["code"] == "model_mismatch"
        attachment = await send("附带引用", HIGH, library_refs=["dummy"])
        assert attachment.status == 404
        images = [{"data": image_data, "media_type": "image/png"}]
        assert (await send("不支持时保留草稿", HIGH, images=images)).status == 409
        assert adapter._inbox.empty()
        image_cap = True
        assert (await send("第一次 AGY", HIGH, images=images)).status == 200
        assert (await choose("gpt-6.2-sol")).status == 409  # 已入队但尚未开始
        await runner._handle(adapter, await anext(adapter.receive()))
        first_agy = session_store.agy_native_session(conv)
        replayed = acp[0][3][0]["text"]
        assert first_agy and "SONNET_CONTEXT" in replayed
        assert "FAILED_QUERY" in replayed and "此轮失败或中断" in replayed
        assert "synthetic_unknown_value" not in replayed
        assert "OLD_EXTERNAL_RESULT" not in replayed
        for usage in (last_done(), session_store.session_summary(conv)):
            assert (usage["ctx_tokens"], usage["ctx_window"], usage["total_tokens"]) == (10_718, 1_048_576, 100)
        assert last_done()["can_regenerate"] is False
        assert (await last_history())["can_regenerate"] is False
        assert acp[0][2] == [{"type": "image", "mimeType": "image/png", "data": image_data}]
        assert session_store.load_history(conv)[-1]["images"]
        assert (await choose("gpt-6.2-sol", previous_model=LOW)).status == 409
        elsewhere = "session:" + uuid.uuid4().hex
        session_store.set_chosen_model(elsewhere, HIGH)
        session_store.append(elsewhere, "旧正文不发给其他 GPT 中转", "旧回复")
        async def choose_elsewhere(model, **params):
            return await client.post("/model", json={"conv": elsewhere, "model": model, **params})

        assert (await choose_elsewhere("gpt-elsewhere", handoff="recent")).status == 409
        assert session_store.get_chosen_model(elsewhere) == HIGH
        assert (await choose_elsewhere("gpt-elsewhere")).status == 200
        gated = session_store.engine_context(elsewhere)
        assert 0 == gated["floor"] < gated["cutoff"] and not gated["carry"]
        assert (await choose_elsewhere("gpt-6.2-sol")).status == 200
        approved = session_store.engine_context(elsewhere)
        assert approved["full"] and approved["floor"] == 0
        assert (await choose_elsewhere("gpt-elsewhere")).status == 200
        assert not session_store.engine_context(elsewhere)["carry"]
        assert session_store.load_history(elsewhere)[0]["user"] == "旧正文不发给其他 GPT 中转"
        ack = await choose("gpt-6.2-sol")
        assert ack.status == 200
        ack_meta = await ack.json()
        first_gpt_segment = ack_meta["engine_segment"]
        assert ack_meta["ctx_tokens"] == ack_meta["ctx_window"] == 0
        assert ack_meta["blocked_commands"] == []
        assert (await last_history())["can_regenerate"] is False
        crossed = await client.post("/turn/regenerate", json={"conv": conv, "id": session_store.engine_context(conv)["cutoff"]})
        assert crossed.status == 409
        assert session_store.agy_native_session(conv) == first_agy
        assert (await send("现在 GPT", HIGH)).status == 409
        assert (await send("现在 GPT")).status == 200
        await runner._handle(adapter, await anext(adapter.receive()))
        assert sdk[-1][0] == "gpt-6.2-sol" and sdk[-1][2] is None
        assert last_done()["ctx_tokens"] == 4200 and last_done()["can_regenerate"] is True
        assert (await last_history())["can_regenerate"] is True
        assert "AGY_RESULT" in sdk[-1][3][0]["text"]
        assert any(block.get("source", {}).get("data") == image_data for block in sdk[-1][3])
        assert "synthetic_unknown_value" not in sdk[-1][3][0]["text"]
        assert (await send("继续 GPT")).status == 200
        await runner._handle(adapter, await anext(adapter.receive()))
        assert sdk[-1][2:] == ("sdk-ok", [])

        assert (await choose(return_model)).status == 200  # GPT → AGY 不再请求确认
        assert (await send("再回 AGY", return_model)).status == 200
        await runner._handle(adapter, await anext(adapter.receive()))
        assert acp[-1][1] is None and "NORMAL_RESULT" in acp[-1][3][0]["text"]
        assert any(block.get("data") == image_data for block in acp[-1][3])
        assert last_done()["ctx_tokens"] == last_done()["ctx_window"] == 0
        second_agy = session_store.agy_native_session(conv)["id"]
        assert second_agy != first_agy["id"]
        assert (await send("继续 AGY", return_model)).status == 200
        await runner._handle(adapter, await anext(adapter.receive()))
        assert acp[-1][1] == second_agy and acp[-1][3] is None
        workspace.rename(workspace.with_name("lost-test-workspace"))
        assert (await send("工作区丢失后恢复 AGY", return_model)).status == 200
        await runner._handle(adapter, await anext(adapter.receive()))
        assert acp[-1][1] is None and "继续 AGY" in acp[-1][3][0]["text"]
        assert session_store.agy_native_session(conv)["id"] != second_agy

        assert (await choose("gpt-6.2-sol")).status == 200
        old_tab = await send("旧标签页稿件", expected_model="gpt-6.2-sol", engine_segment=first_gpt_segment)
        assert old_tab.status == 409 and (await old_tab.json())["code"] == "model_mismatch"
        assert (await send("再回 GPT")).status == 200
        await runner._handle(adapter, await anext(adapter.receive()))
        for text in ("第一次 AGY", "现在 GPT", "继续 GPT", "再回 AGY", "继续 AGY"):
            assert text in sdk[-1][3][0]["text"]
        assert len(session_store.load_history(conv)) == 12
        assert session_store.external_context_state(conv, None)[1] == []
        assert (await choose("claude-sonnet-5")).status == 200
        assert settings_store.get_web_default_model() == "deepseek-flash"


@pytest.mark.anyio
async def test_chat_uses_same_gemini_session_for_text_and_voice(isolated, monkeypatch):
    from vococo.gateway import agy_tools
    from vococo.voice import routes as voice_routes

    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "test-web")
    monkeypatch.setattr(settings_store, "_PATH", isolated / "settings.json")
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    monkeypatch.setattr(agy_trial, "cli_binary", lambda: Path("/bin/sh"))
    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    other = "agy-native:claude-sonnet-4-6"

    async def spec():
        data = native_spec_for((HIGH,))
        data["models"][other] = {**data["models"][HIGH], "label": "Claude Sonnet", "base": "claude-sonnet-4-6"}
        return data

    called = []

    async def stream_turn(cwd, timeout, model, prompt, *, approve, settings, allowed_tools, session_id, **kwargs):
        called.append(session_id)
        assert model == "gemini-4-neon" and "可以读写文件" not in prompt
        options = json.loads(settings)
        assert options["toolPermission"] == "strict"
        assert {"command(*)", "write_file(*)", "edit_file(*)"} <= set(options["permissions"]["deny"])
        for name in ("run_command", "write_file", "edit_file", "unknown_tool"):
            assert await approve(name, {}) == "deny"
        assert await approve("read_file", {}) == "allow"
        if session_id is None:
            assert "当前为聊天模式" in prompt
            assert allowed_tools & agy_acp._tool_names(agy_tools.BRAIN_NAME, {"vococo_create_task"})
            assert allowed_tools & agy_acp._tool_names(agy_tools.NAME, {"search_library"})
            assert not allowed_tools & agy_acp._tool_names(
                agy_tools.NAME, {"prepare_repository", "delete_cron_job", "delete_workbench_task"})
        else:
            assert "回复将被朗读" in prompt and not allowed_tools
        yield "session", NATIVE_ID
        yield "delta", "Gemini 测试通过。"
        yield "done", None

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_acp, "stream_turn", stream_turn)
    adapter = WebAdapter()

    async def no_server():
        pass

    monkeypatch.setattr(adapter, "_start_server", no_server)
    runner = GatewayRunner([adapter])
    app = web.Application()
    app.add_routes([web.get("/models", adapter._handle_models), web.post("/model", adapter._handle_model_switch),
                    web.post("/send", adapter._handle_send), web.post("/chats/open", adapter._handle_chat_open)])
    voice_routes.register_routes(app, turn_lock=adapter.voice_turn_lock)

    async with TestClient(TestServer(app), headers={"X-Auth-Token": "test-web"}) as client:
        draft = "local-" + uuid.uuid4().hex
        data = await (await client.get("/models", params={"conv": draft})).json()
        assert {mid for mid, _, group in data["choices"] if group == "agy-native"} == {HIGH, other}
        main = await (await client.get("/models", params={"conv": "main"})).json()
        assert {mid for mid, _, group in main["choices"] if group == "agy-native"} == {HIGH}
        assert (await client.post("/model", json={"conv": "main", "model": other})).status == 400
        assert (await client.post("/model", json={"conv": "main", "model": HIGH})).status == 200

        chat = await (await client.post("/chats/open", json={"new": True})).json()
        conv = chat["conv"]
        assert (await client.post("/model", json={"conv": conv, "model": HIGH})).status == 200
        body = {"conv": conv, "text": "你好"}
        assert (await client.post("/send", json=body)).status == 409
        assert (await client.post("/send", json={**body, "agy_trial_model": HIGH})).status == 200
        await runner._handle(adapter, await anext(adapter.receive()))

        async def speak(text):
            response = await client.post("/voice/send", params={"conv": conv}, json={"text": text, "tts": False})
            assert response.status == 200
            return await response.text()

        answer = await speak("继续说")
        assert "event: sentence" in answer and "Gemini 测试通过" in answer
        assert called == [None, NATIVE_ID]
        assert "Gemini 测试通过" in str(session_store.load_recent(conv)[-1])
        assert "未发送给 Gemini" in await speak("password=synthetic_example_1234")
        monkeypatch.setattr(agy_trial, "enabled", lambda: False)
        assert "Gemini 暂不可用" in await speak("不要换模型")
        assert called == [None, NATIVE_ID]
        assert session_store.get_chosen_model(conv) == HIGH


@pytest.mark.anyio
async def test_legacy_variant_migrates_to_family_and_keeps_effort(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "test-web")
    monkeypatch.setattr(agy_trial, "cli_binary", lambda: Path("/bin/sh"))
    monkeypatch.setattr(agy_trial, "enabled", lambda: True)

    async def spec():
        return native_spec_for((HIGH,))

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    key = "session:" + uuid.uuid4().hex
    session_store.set_chosen_model(key, "agy-native:gemini-3.8-flash-medium")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([web.get("/models", adapter._handle_models)])
    async with TestClient(TestServer(app), headers={"X-Auth-Token": "test-web"}) as client:
        data = await (await client.get("/models", params={"conv": key})).json()
    assert data["chosen_model"] == HIGH
    assert data["efforts"][HIGH]["value"] == "medium"
    assert session_store.get_chosen_model(key) == HIGH


@pytest.mark.anyio
@pytest.mark.parametrize("denied", [False, True])
async def test_legacy_session_falls_back_to_new_acp_session(isolated, monkeypatch, denied):
    workspace = isolated / "workspaces" / "agy-handoff" / "session-legacy"
    workspace.mkdir(parents=True)
    key = "session:legacy"
    session_store.bind_session(key, agent_id="general")
    session_store.set_chosen_model(key, HIGH)
    conn = session_store._conn()
    conn.execute("UPDATE session_meta SET agy_native_session=? WHERE session_key=?",
                 (json.dumps({"id": NATIVE_ID, "cwd": str(workspace)}), key))
    conn.commit()
    new_id = "8a5bd0ee-0c3a-4bbf-8e0f-a99b5dbe7ec8"

    async def spec():
        return native_spec_for((HIGH,))

    def prepare_into(path, key, *, draft_owner=None):
        return {"agent_id": "general", "global_agent_id": "general"}

    async def stream_turn(cwd, timeout, model, prompt, *, session_id=None, approve=None, **kwargs):
        if session_id:
            raise agy_acp.AcpError("agy_session_mismatch")
        yield "session", new_id
        if denied:
            assert await approve("mcp_unknown_vococo_create_task", {}) == "deny"
        else:
            yield "delta", "继续了"
        yield "done", None

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_handoff, "prepare_into", prepare_into)
    monkeypatch.setattr(agy_acp, "stream_turn", stream_turn)
    turn = session_store.start_turn(key, "继续")
    events = [event async for event in agy_trial.stream_native(key, turn, HIGH, "继续")]
    done = events[-1]
    assert not done.reply.is_error
    lock = session_store.agy_native_session(key)
    if denied:
        assert "已拒绝" in done.reply.text and "已新建" not in done.reply.text
        assert lock["id"] == NATIVE_ID and not lock.get("acp")
    else:
        assert "继续了" in done.reply.text and "原 Antigravity 会话无法恢复" in done.reply.text
        assert lock["id"] == new_id and lock["acp"] is True


@pytest.mark.anyio
async def test_write_tool_approval_shows_prompt_and_allows(monkeypatch):
    from vococo.gateway import clarify

    shown = []

    class Adapter:
        async def present_choice(self, chat_id, choice):
            shown.append((chat_id, choice.prompt, [label for _, label in choice.options]))

    class Ctx:
        session_key = 'session:qa'
        chat_id = 'conv1'
        adapter = Adapter()

    class Pending:
        clarify_id = 'cid'

    monkeypatch.setattr(clarify, 'current', lambda: Ctx())
    registered = []
    monkeypatch.setattr(clarify, 'register',
                        lambda key, choices, notice=None: registered.append(notice) or Pending())

    async def wait(_cid, _timeout):
        return '允许一次'

    monkeypatch.setattr(clarify, 'wait', wait)
    decision, note = await agy_trial._approve_vococo_tool(
        'vococo_continue_task', {'rawInput': {'id': '测试会话', 'instruction': '具体任务'}})
    assert (decision, note) == ('allow', '')
    assert shown and '测试会话' in shown[0][1] and '具体任务' in shown[0][1]
    assert shown[0][2] == ['允许一次', '拒绝']
    assert '````text' in shown[0][1]
    assert registered and registered[0]['kind'] == 'approval'


@pytest.mark.anyio
async def test_write_tool_approval_rejects_secrets_and_long_text(monkeypatch):
    from vococo.gateway import clarify

    shown = []

    class Adapter:
        async def present_choice(self, chat_id, choice):
            shown.append(choice)

    class Ctx:
        session_key = 'session:qa'
        chat_id = 'conv1'
        adapter = Adapter()

    monkeypatch.setattr(clarify, 'current', lambda: Ctx())
    decision, note = await agy_trial._approve_vococo_tool(
        'vococo_create_task', {'rawInput': {'title': 'x', 'prompt': 'api_key=' + 'a' * 32}})
    assert decision == 'deny' and '凭据' in note and not shown
    decision, note = await agy_trial._approve_vococo_tool(
        'vococo_create_task', {'rawInput': {'title': 'x', 'prompt': '长' * 4001}})
    assert decision == 'deny' and '过长' in note and not shown


@pytest.mark.anyio
async def test_approval_present_failure_abandons_pending(monkeypatch):
    from vococo.gateway import clarify

    class Adapter:
        async def present_choice(self, chat_id, choice):
            raise RuntimeError('sse down')

    class Ctx:
        session_key = 'session:qa'
        chat_id = 'conv1'
        adapter = Adapter()

    class Pending:
        clarify_id = 'cid'

    abandoned = []
    monkeypatch.setattr(clarify, 'current', lambda: Ctx())
    monkeypatch.setattr(clarify, 'register', lambda key, choices, notice=None: Pending())
    monkeypatch.setattr(clarify, 'abandon', abandoned.append)
    decision, note = await agy_trial._approve_vococo_tool(
        'vococo_cancel_task', {'rawInput': {'id': '待取消任务'}})
    assert decision == 'deny' and '没有送达' in note
    assert abandoned == ['cid']


@pytest.mark.anyio
async def test_unmounted_write_tool_without_model_text_fails_closed_and_does_not_lock(isolated, monkeypatch):
    workspace = isolated / "workspaces" / "agy-handoff" / "session-denied"
    workspace.mkdir(parents=True)
    key = "session:denied"
    session_store.bind_session(key, agent_id="general")
    session_store.set_chosen_model(key, HIGH)

    async def spec():
        return native_spec_for((HIGH,))

    def prepare(key, *, draft_owner=None):
        return {"workspace": str(workspace), "agent_id": "general", "global_agent_id": "general"}

    async def stream_turn(cwd, timeout, model, prompt, *, session_id=None, approve=None, **kwargs):
        yield "session", NATIVE_ID
        assert await approve("mcp_vococo-local_vococo_create_task", {"rawInput": {"title": "x"}}) == "deny"
        yield "done", None

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_handoff, "prepare", prepare)
    monkeypatch.setattr(agy_acp, "stream_turn", stream_turn)
    events = [event async for event in agy_trial.stream_native(key, 1, HIGH, "派个任务")]
    done = events[-1]
    assert not done.reply.is_error
    assert "已拒绝" in done.reply.text
    assert session_store.agy_native_session(key) is None


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["failed", "recovered", "missing-end", "no-text-io-error"])
async def test_native_end_turn_reports_unresolved_write_with_host_reason(isolated, monkeypatch, outcome):
    from vococo.core.agent import TextDelta, ToolFinished

    workspace = isolated / "workspaces" / "agy-handoff" / "session-write"
    workspace.mkdir(parents=True)
    key = "session:write"
    session_store.bind_session(key, agent_id="general")
    session_store.set_chosen_model(key, HIGH, handoff="fresh")

    async def spec():
        return native_spec_for((HIGH,))

    def prepare(*_, **__):
        return {"workspace": str(workspace), "agent_id": "general", "global_agent_id": "general"}

    async def stream_turn(*_, approve=None, **kwargs):
        yield "session", NATIVE_ID
        if outcome != "no-text-io-error":
            yield "delta", "先写页面。"
        args = {"Path": "app.html", "Content": "<script>1</script>"}
        if outcome == "no-text-io-error":
            args["Path"] = str(workspace.resolve() / "deliverables" / "app.html")
        yield "tool", {"phase": "start", "id": "t", "name": "write_file", "input": args}
        decision = await approve("write_file", {"toolCallId": "t", "rawInput": args})
        assert decision == ("allow" if outcome == "no-text-io-error" else "deny")
        if outcome != "missing-end":
            output = "disk error" if outcome == "no-text-io-error" else "user denied permission"
            yield "tool", {"phase": "end", "id": "t", "status": "failed", "output": output}
        if outcome == "recovered":
            retry = {**args, "Path": str(workspace / "app.html")}
            yield "tool", {"phase": "start", "id": "retry", "name": "write_file", "input": retry}
            yield "tool", {"phase": "end", "id": "retry", "status": "completed"}
        yield "done", None

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_handoff, "prepare", prepare)
    monkeypatch.setattr(agy_acp, "stream_turn", stream_turn)
    turn = session_store.start_turn(key, "写页面")
    events = [event async for event in agy_trial.stream_native(key, turn, HIGH, "写页面")]
    failed = next(event for event in events if isinstance(event, ToolFinished) and not event.ok)
    reply = events[-1].reply
    if outcome == "no-text-io-error":
        assert failed.detail == "disk error" and reply.is_error
        assert session_store.agy_native_session(key) is None
    else:
        assert "仓库写入门槛" in failed.detail and "user denied" not in failed.detail
        assert not reply.is_error
    needs_note = outcome != "recovered"
    assert ("文件写入未成功" in reply.text) is needs_note
    assert any(isinstance(event, TextDelta) and "文件写入未成功" in event.text for event in events) is needs_note


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["blocked-write", "invalid-preparation"])
async def test_native_repo_guard_creates_action_card_and_bell_without_auto_init(isolated, monkeypatch, source):
    from vococo.gateway import agy_tools, clarify, notice_actions, web_bridge
    from vococo.memory import notices

    workspace = isolated / "workspaces" / "agy-handoff" / "session-no-repo"
    workspace.mkdir(parents=True)
    key = "session:no-repo"
    session_store.bind_session(key, agent_id="general")
    session_store.set_chosen_model(key, HIGH, handoff="fresh")
    turn = session_store.start_turn(key, "新建正式应用")
    adapter = WebAdapter()
    web_events, queued, setups = [], [], []
    monkeypatch.setattr(adapter, "_emit", web_events.append)
    monkeypatch.setattr(adapter, "_push_notify", lambda *args, **kwargs: None)
    monkeypatch.setattr(adapter, "_queue_incoming", queued.append)
    monkeypatch.setattr(web_bridge, "_dispatch_fn", adapter.inject)
    mount = agy_tools.mount

    def record_setup(*args, **kwargs):
        if setup := kwargs.get("repository_setup"):
            setups.append(setup)
        return mount(*args, **kwargs)

    monkeypatch.setattr(agy_tools, "mount", record_setup)

    async def spec():
        return native_spec_for((HIGH,))

    async def stream_turn(*_, approve=None, **kwargs):
        yield "session", NATIVE_ID
        if source == "invalid-preparation":
            setups[0].preparation_result({"isError": True, "structuredContent": {"repository_setup_required": True}})
        else:
            yield "delta", "先写页面。"
            for tid in ("write-1", "write-2"):
                args = {"Path": "app.py", "Content": "print('test')"}
                yield "tool", {"phase": "start", "id": tid, "name": "write_file", "input": args}
                assert await approve("write_file", {"toolCallId": tid, "rawInput": args}) == "deny"
        yield "done", None

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_handoff, "prepare", lambda *_: {"workspace": str(workspace), "agent_id": "general"})
    monkeypatch.setattr(agy_acp, "stream_turn", stream_turn)
    ctx = clarify.set_current(key, adapter, "no-repo", turn)
    try:
        events = [event async for event in agy_trial.stream_native(key, turn, HIGH, "新建正式应用")]
    finally:
        clarify.reset_current(ctx)
    assert "仓库操作卡" in events[-1].reply.text and not events[-1].reply.is_error
    notice, = notices.list_open()
    card, = [event for event in web_events if event["type"] == "choice"]
    assert notice["status"] == "expired" and notice["kind"] == "ask"
    assert notice["session_key"] == key and notice["clarify_id"] == card["clarify_id"]
    if source == "blocked-write":
        _, cid, option = card["options"][1][0].split()
        assert "确认建仓目录" in await GatewayRunner([adapter])._late_click(cid, option)
    else:
        assert (await notice_actions.act(notice["id"], notice["options"][1]))["ok"]
    incoming, = queued
    assert incoming.session_key == key and incoming.agy_trial_model == HIGH
    assert "确认建仓目录" in incoming.text and not incoming.source_access
    assert notices.get(notice["id"])["status"] == "answered"
    assert not (workspace / ".git").exists() and not (workspace / "app.py").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("progress", ["tool", "text", "failed", "started", "no-id", "denied", "policy-denied", "frame"])
async def test_native_interruption_only_resumes_partial_progress(isolated, monkeypatch, progress):
    workspace = isolated / "workspaces" / "agy-handoff" / "session-partial"
    workspace.mkdir(parents=True)
    key = "session:partial"
    session_store.bind_session(key, agent_id="general")
    session_store.set_chosen_model(key, HIGH, handoff="fresh")
    calls = []

    async def spec():
        return native_spec_for((HIGH,))

    def prepare(*_, **__):
        return {"workspace": str(workspace), "agent_id": "general", "global_agent_id": "general"}

    async def stream_turn(cwd, timeout, model, prompt, *, session_id=None, approve=None, **kwargs):
        calls.append((session_id, prompt))
        if progress != "no-id":
            yield "session", NATIVE_ID
        if session_id:
            yield "delta", "接着处理"
            yield "done", None
            return
        if progress in ("text", "no-id", "denied", "policy-denied"):
            if progress == "denied":
                assert await approve("mcp_vococo-local_vococo_create_task", {"rawInput": {}}) == "deny"
            if progress == "policy-denied":
                assert await approve("mcp_unknown_vococo_create_task", {}) == "deny"
            yield "delta", "部分正文"
        else:
            yield "tool", {"phase": "start", "id": "t", "name": "read_file"}
            if progress != "started":
                yield "tool", {"phase": "end", "id": "t", "name": "read_file",
                               "status": "failed" if progress == "failed" else "completed"}
        raise agy_acp.AcpError("agy_frame_limit" if progress == "frame" else "agy_idle_timeout")

    monkeypatch.setattr(agy_trial, "native_spec", spec)
    monkeypatch.setattr(agy_handoff, "prepare", prepare)
    monkeypatch.setattr(agy_handoff, "prepare_into", prepare)
    monkeypatch.setattr(agy_acp, "stream_turn", stream_turn)
    if progress == "frame":
        monkeypatch.setattr(agy_trial, "_TOOL_CARD_MAX", 0)
    turn = session_store.start_turn(key, "原请求")
    events = [event async for event in agy_trial.stream_native(key, turn, HIGH, "原请求")]
    if progress == "frame":
        assert len(events) == 1  # 工具卡已用完，成功结果仍参与原生续接判断。
    first = events[-1].reply
    expected = "单条协议消息过大" if progress == "frame" else "长时间没有"
    assert first.is_error and expected in first.error
    assert len(calls) == 1
    bound = session_store.agy_native_session(key)
    if progress not in ("tool", "text", "frame"):
        assert bound is None and "已保存原生续接点" not in first.error
        if progress == "started":
            assert "不要直接重发" in first.error
        return
    assert bound["id"] == NATIVE_ID and bound["segment"] == session_store.engine_context(key)["segment"]
    assert "已保存原生续接点" in first.error
    session_store.finish_turn(turn, first.text, session_key=key, failed=True)
    next_turn = session_store.start_turn(key, "继续")
    events = [event async for event in agy_trial.stream_native(key, next_turn, HIGH, "继续")]
    assert not events[-1].reply.is_error
    assert len(calls) == 2 and calls[-1][0] == NATIVE_ID and calls[-1][1].endswith("继续")
    assert "原请求" not in calls[-1][1]


def test_native_binding_does_not_replace_changed_segment_binding_or_deleted_turn(isolated):
    key = "session:stale"
    session_store.set_chosen_model(key, HIGH, handoff="fresh")
    old_segment = session_store.engine_context(key)["segment"]
    turn = session_store.start_turn(key, "原请求")
    old = {"id": NATIVE_ID, "segment": old_segment}
    assert session_store.save_agy_native_session(key, HIGH, turn, old, previous=None)
    session_store.set_chosen_model(key, HIGH, handoff="fresh")
    new = {"id": NATIVE_ID, "segment": session_store.engine_context(key)["segment"]}
    assert not session_store.save_agy_native_session(key, HIGH, turn, old, previous=old)
    next_turn = session_store.start_turn(key, "新请求")
    assert not session_store.save_agy_native_session(key, HIGH, next_turn, new, previous=None)
    assert session_store.agy_native_session(key) == old
    assert session_store.cancel_turn(next_turn, session_key=key)
    assert not session_store.save_agy_native_session(key, HIGH, next_turn, new, previous=old)
    next_turn = session_store.start_turn(key, "再试")
    assert session_store.save_agy_native_session(key, HIGH, next_turn, new, previous=old)


def test_new_catalog_collapses_effort_and_hides_gpt_and_old_models():
    options = [("gemini-4-neon", "Gemini 4 Neon"), ("gemini-4-argon", "Gemini 4 Argon"),
               ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
               ("gemini-3.8-flash", "Gemini 3.8 Flash"), ("claude-opus-5-5", "Claude Opus 5.5"),
               ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
               ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)")]
    available = {
        "gemini-4-neon-low": "Gemini 4 Neon (Low)", "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
        "gemini-4-neon-high": "Gemini 4 Neon (High)", "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
        "gemini-4-argon-low": "Gemini 4 Argon (Low)", "gemini-4-argon-high": "Gemini 4 Argon (High)",
        "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
        "gemini-3.8-flash-high": "Gemini 3.8 Flash (High)",
        "claude-opus-5-5-low": "Claude Opus 5.5 (Low)",
        "claude-sonnet-5-5-medium": "Claude Sonnet 5.5 (Medium)",
        "gpt-oss-120b-medium": "GPT-OSS 120B (Medium)",
    }
    spec = agy_trial._spec_from_options(options, available, ["low", "medium", "high", "xhigh"], "high")
    assert spec["generation"] == "new"
    assert set(spec["models"]) == {
        "agy-native:gemini-4-neon", "agy-native:gemini-4-argon",
        "agy-native:gemini-pro-orchestrator-neon", "agy-native:claude-opus-5-5",
        "agy-native:claude-sonnet-5-5"}
    neon = spec["models"]["agy-native:gemini-4-neon"]
    assert neon["efforts"] == ["low", "medium", "high", "xhigh"] and neon["base"] == "gemini-4-neon"
    assert spec["models"]["agy-native:claude-opus-5-5"]["efforts"] == ["low"]
    assert not any("gpt" in mid.lower() for mid in spec["models"])


@pytest.mark.anyio
async def test_spec_uses_thought_level_current_value(monkeypatch):
    class Client:
        def __init__(self, *_args, **_kwargs):
            pass

        async def request(self, method, params):
            if method == "initialize":
                yield "result", {}
            elif method == "session/new":
                yield "result", {
                    "sessionId": "3596d05e-5d0e-47a7-b5a8-77aee32011d2",
                    "models": {"availableModels": [
                        {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
                        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"}]},
                    "configOptions": [
                        {"id": "model", "currentValue": "gemini-4-neon",
                         "options": [{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}]},
                        {"id": "thought_level", "currentValue": "low",
                         "options": [{"value": "low", "name": "Low"},
                                     {"value": "high", "name": "High"}]},
                    ]}

    class Proc:
        returncode = 0

    async def spawn(*args, **kwargs):
        return Proc()

    monkeypatch.setattr(agy_acp, "_Client", Client)
    monkeypatch.setattr(agy_trial, "spawn_cli", spawn)
    monkeypatch.setattr(agy_trial, "cli_binary", lambda: Path("/bin/true"))
    spec = await agy_trial._fetch_spec_acp()
    assert spec["models"]["agy-native:gemini-4-neon"]["default_effort"] == "low"


@pytest.mark.anyio
async def test_native_spec_keeps_last_success_when_probes_fail(monkeypatch):
    async def none():
        return None

    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    monkeypatch.setattr(agy_trial, "_fetch_spec_acp", none)
    monkeypatch.setattr(agy_trial, "_fetch_spec_cli", none)
    monkeypatch.setattr(agy_trial, "_spec_cache", (0.0, None))
    monkeypatch.setattr(agy_trial, "_spec_best", (0.0, None))
    monkeypatch.setattr(agy_trial, "_spec_last",
                        (agy_trial.monotonic(), native_spec_for((HIGH,))))
    spec = await agy_trial.native_spec()
    assert set(spec["models"]) == {HIGH}


def test_legacy_choice_migrates_to_first_family_with_effort():
    spec = agy_trial._spec_from_options(
        [("gemini-4-neon", "Gemini 4 Neon")],
        {"gemini-4-neon-high": "Gemini 4 Neon (High)"},
        ["low", "medium", "high", "xhigh"], "high")
    hit = agy_trial.resolve_native_choice(spec, "agy-native:gemini-3.8-flash-medium")
    assert hit[0] == "agy-native:gemini-4-neon" and hit[2] == "medium"
    assert agy_trial.resolve_native_choice(spec, "agy-native:gpt-oss-120b-medium")[0] == \
        "agy-native:gemini-4-neon"
    assert agy_trial.resolve_native_choice(spec, "agy-native:unknown-model") is None


@pytest.mark.anyio
async def test_native_parser_rejects_session_mismatch_and_unexpected_tools(tmp_path):
    class Proc:
        async def wait(self):
            return 0

    import asyncio

    def proc_for(events):
        proc = Proc()
        proc.stdout = asyncio.StreamReader()
        proc.stdout.feed_data("".join(json.dumps(e) + "\n" for e in events).encode())
        proc.stdout.feed_eof()
        return proc

    model = "gemini-3.8-flash-high"
    init = {"event": "init", "conversation_id": NATIVE_ID, "init": {"model": model, "cwd": str(tmp_path)}}
    result = {"event": "result", "result": {"status": "SUCCESS", "response": "测试通过"}}
    with pytest.raises(agy_trial.UpstreamError, match="agy_session_mismatch"):
        async for _ in agy_trial.read_answer(proc_for([init, result]), model, tmp_path,
                                              native=True, resume=str(uuid.uuid4())):
            pass
    tool = {"event": "step_update", "step_update": {"step_type": "tool"}}
    with pytest.raises(agy_trial.UpstreamError, match="agy_unexpected_tool"):
        async for _ in agy_trial.read_answer(proc_for([init, tool, result]), model, tmp_path, native=True):
            pass
    denied = {"event": "result", "result": {"status": "ERROR", "denied_actions": ["search_web"]}}
    with pytest.raises(agy_trial.UpstreamError, match="agy_unexpected_tool"):
        async for _ in agy_trial.read_answer(proc_for([init, denied]), model, tmp_path, native=True):
            pass


def test_native_attachment_text_keeps_context_and_never_sends_detected_secret(tmp_path):
    from vococo.core.agent import FileAttachment

    docs = [
        FileAttachment(data=b"synthetic transcript", media_type="text/plain", filename="asr.txt"),
        FileAttachment(data=b"%PDF-1.4 synthetic only", media_type="application/pdf", filename="layout.pdf",
                       local_path=str(tmp_path / "layout.pdf")),
        FileAttachment(data=b"Authorization: Bearer synthetic_unknown_value", media_type="text/plain", filename="omit.txt",
                       local_path=str(tmp_path / "omit.txt")),
    ]
    text, blocks = agy_trial._native_attachment_prompt([], docs)
    assert blocks == []
    assert "synthetic transcript" in text and "layout.pdf" in text and "%PDF" not in text
    assert "synthetic_unknown_value" not in text and "omit.txt" not in text
