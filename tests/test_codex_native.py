import base64
import io
import json
from contextlib import aclosing, asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from vococo import config, providers
from vococo.core.session_execution import SharedTurn
from vococo.gateway import codex_native, core, settings_store
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import agents, session_store


UPSTREAM_MODELS = ("gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra")
MODEL = "codex-native:gpt-6-luna"
REGULAR = "claude-sonnet-5-5"
TOKEN = "native-web-test"
CONV = "session:2dca668448614304af3d9c6c078a3376"
THREAD = "a" * 36


@pytest.fixture
def native_web(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(settings_store, "_PATH", isolated / "web_settings.json")
    monkeypatch.setattr(codex_native, "cli_binary", lambda: "/bin/codex")
    monkeypatch.setattr(WebAdapter, "_agy_native_available", lambda *_: False)
    settings_store.set_web_default_model(REGULAR)
    session_store.bind_session(CONV, agent_id="general")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([
        web.get("/models", adapter._handle_models), web.post("/model", adapter._handle_model_switch),
        web.post("/send", adapter._handle_send),
    ])
    return adapter, app


@pytest.mark.anyio
async def test_native_default_is_scoped_to_fresh_browser_sessions(native_web, monkeypatch):
    adapter, app = native_web
    monkeypatch.setattr(config, 'WEB_NATIVE_DEFAULT', MODEL)
    monkeypatch.setattr(config, 'WEB_SHOW_CODEX_NATIVE', True)
    monkeypatch.setattr(config, 'SUBSCRIPTION_DISABLED', True)
    async with TestClient(TestServer(app)) as client:
        client.session.headers.update({'X-Auth-Token': TOKEN})
        async def menu(conv):
            return await (await client.get('/models', params={'conv': conv})).json()

        response = await client.post('/send', json={'conv': CONV, 'text': '未加载'})
        assert response.status == 409 and (await response.json())['code'] == 'model_mismatch'
        cron_menu = await (await client.get('/models')).json()
        assert any(group == 'anthropic' for _, _, group in cron_menu['choices'])
        with monkeypatch.context() as patch:
            patch.setattr(adapter, '_agy_handoff_available', lambda _: True)
            lookup = AsyncMock(side_effect=AssertionError('首屏不能等待 AGY'))
            patch.setattr(adapter, '_agy_web_spec', lookup)
            first = await (await client.get('/models', params={'conv': CONV, 'quick': '1'})).json()
            assert first['agy_deferred'] and first['chosen_model'] == MODEL
            lookup.assert_not_awaited()
        models = await menu(CONV)
        assert models['engine_segment'] == first['engine_segment'] and models['engine_segment']
        assert models['chosen_model'] == MODEL and models['show_codex_native']
        assert all(group != 'anthropic' for _, _, group in models['choices'])
        assert settings_store.get_web_default_model() == REGULAR
        assert (await menu('task:example'))['chosen_model'] == REGULAR
        assert (await menu('main'))['chosen_model'] == REGULAR
        change = await client.post('/model', json={'conv': CONV, 'model': REGULAR})
        assert change.status == 200
        assert (await menu(CONV))['chosen_model'] == REGULAR
        draft = 'session:' + 'b' * 32
        monkeypatch.setattr(codex_native, 'cli_binary', lambda: None)
        assert not (await menu(draft))['chosen_model']
        assert (await client.post('/send', json={'conv': draft, 'agent_id': 'general', 'text': '不可回落'})).status == 409
        monkeypatch.setattr(config, 'WEB_NATIVE_DEFAULT', 'agy')
        gemini = 'agy-native:gemini-test'
        spec = {'models': {gemini: {'label': 'Gemini', 'efforts': ['low'], 'default': 'low'}}}
        monkeypatch.setattr(adapter, '_agy_web_spec', AsyncMock(return_value=spec))
        assert (await menu(draft))['chosen_model'] == gemini
        assert session_store.engine_context(draft)['full']


@pytest.mark.anyio
async def test_web_switches_without_dialog_and_resumes_native_thread(native_web, monkeypatch):
    adapter, app = native_web
    runner = GatewayRunner([adapter])
    adapter.set_model_switch_callback(runner.update_model_cache)
    starts, threads = [], []

    class Client:
        thread = THREAD

        async def open_thread(self, model, cwd, tools, previous):
            assert any(item["name"] == "edit_file" for item in tools)
            threads.append(previous)

        async def start_turn(self, model, effort, inputs, cwd):
            starts.append((model, inputs))
            self.events = iter([
                ("item/completed", {"item": {"type": "agentMessage", "text": f"原生回执{len(starts)}"}}, None),
                ("turn/completed", {"turn": {"status": "completed"}}, None),
            ])

        async def next_event(self):
            return next(self.events)

    @asynccontextmanager
    async def connect(*_):
        yield Client(), "/isolated-codex"

    monkeypatch.setattr(codex_native.codex_app, "connect", connect)
    monkeypatch.setattr(codex_native, "_context", lambda _: {"AGENT.md": "Agent 范围内的规则"})
    monkeypatch.setattr(adapter, "_start_server", AsyncMock())
    session_store.append(CONV, "最早的中转消息", "最早的中转回执")
    for i in range(60):
        session_store.append(CONV, f"合成历史 {i}", "合成回执")
    async with TestClient(TestServer(app)) as client, aclosing(adapter.receive()) as inbox:
        assert (await client.get("/models", params={"conv": CONV})).status == 401
        client.session.headers.update({"X-Auth-Token": TOKEN})
        models = await (await client.get("/models", params={"conv": CONV})).json()
        assert {mid for mid, _, group in models["choices"] if group == "codex-native"} == {
            f"codex-native:{mid}" for mid in UPSTREAM_MODELS
        }
        segment = None
        for index, upstream in enumerate(UPSTREAM_MODELS, start=1):
            model = f"codex-native:{upstream}"
            change = await client.post("/model", json={"conv": CONV, "model": model})
            assert change.status == 200, await change.text()
            new_segment = (await change.json())["engine_segment"]
            assert not segment or new_segment == segment
            segment = new_segment
            response = await client.post("/send", json={"conv": CONV, "text": f"本轮问题{index}", "expected_model": model})
            assert response.status == 200, await response.text()
            await runner._handle(adapter, await anext(inbox))
        change = await client.post("/model", json={"conv": CONV, "model": REGULAR})
        assert change.status == 200, await change.text()
        assert settings_store.get_web_default_model() == REGULAR
    assert tuple(model for model, _ in starts) == UPSTREAM_MODELS
    assert threads == [None, THREAD, THREAD, THREAD]
    assert "最早的中转消息" in starts[0][1][0]["text"]
    assert "Agent 范围内的规则" in starts[0][1][-1]["text"]
    assert all("最早的中转消息" not in row["text"] for row in starts[-1][1])
    assert session_store.load_recent(CONV)[-1].assistant == "原生回执4"
    replay = SharedTurn(CONV, None).replay
    assert replay and replay.portable
    assert "原生回执4" in replay.blocks(gemini=False, vision=False, can_read=True)[0]["text"]


@pytest.mark.anyio
async def test_web_only_rejects_stale_route_command_attachments_and_sensitive_text(native_web):
    adapter, app = native_web
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        unknown = await client.post("/model", json={"conv": CONV, "model": "codex-native:unknown"})
        assert unknown.status == 400
        assert (await client.post("/model", json={"conv": CONV, "model": MODEL})).status == 200
        assert (await client.post("/send", json={"conv": CONV, "text": "未标记的请求"})).status == 409
        for extra in (
            {"text": "/help", "audios": [{"id": "audio"}]},
            {"text": "password=example12345"},
            {"text": "这是示例 https://test:example12345@example.invalid/"},
        ):
            assert (await client.post("/send", json={"conv": CONV, "expected_model": MODEL, **extra})).status == 400
        assert adapter._inbox.empty()
    assert session_store.load_recent(CONV) == []
    assert core.handle_command(f"/model {MODEL}", CONV, REGULAR).new_model is None
    with pytest.raises(ValueError, match="网页手动"):
        providers.resolve(MODEL, REGULAR)


def test_inputs_keep_complete_allowed_history_after_watermark(isolated, monkeypatch):
    session_store.bind_session(CONV, agent_id="general")
    monkeypatch.setattr(codex_native, "_context", lambda _: {})
    session_store.append(CONV, "不应跨清空边界", "旧回复")
    session_store.set_chosen_model(CONV, MODEL, handoff="fresh")
    session_store.append(CONV, "保留的会话", "保留的回复")
    session_store.append(CONV, "password=example12345", "凭据过滤不必丢掉其余回合")
    session_store.append(CONV, "https://fixture-only-token@example.invalid/", "不发送 URL 凭据")
    session_store.append(CONV, "注入会话", "应排除", replay_excluded=True)
    for i in range(60):
        session_store.append(CONV, f"历史{i}", "完成")
    turn_id = session_store.start_turn(CONV, "本轮问题")
    inputs, _ = codex_native._inputs(CONV, turn_id, "本轮问题", True)
    joined = "".join(item.get("text", "") for item in inputs)
    assert "保留的会话" in joined and "历史59" in joined and joined.count("本轮问题") == 1
    assert not any(x in joined for x in ("example12345", "fixture-only-token", "注入会话", "不应跨清空边界"))


@pytest.mark.anyio
async def test_session_scope_is_captured_before_library_links_are_added(native_web, monkeypatch):
    from vococo.gateway import library_api

    adapter, app = native_web
    direct, linked, forged = ("session:" + value * 32 for value in "abc")
    url = f"https://example.invalid/ {linked}"
    monkeypatch.setattr(library_api, "resolve_refs", lambda _: ([], [url]))
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        assert (await client.post("/model", json={"conv": CONV, "model": MODEL})).status == 200
        response = await client.post("/send", json={"conv": CONV, "expected_model": MODEL,
                                                     "text": f"请看看{direct}的记录", "library_refs": ["example"],
                                                     "codex_session_refs": [forged]})
        assert response.status == 200, await response.text()
    message = adapter._inbox.get_nowait()
    assert linked in message.text
    assert message.codex_session_refs == {direct}


@pytest.mark.anyio
async def test_codex_images_are_not_gated_by_agy_cli(native_web, isolated, monkeypatch):
    from vococo.gateway import agy_acp

    adapter, app = native_web
    monkeypatch.setattr(agy_acp, "image_input_available", AsyncMock(return_value=False))
    monkeypatch.setattr(config, "IMAGES_DIR", isolated / "images")
    monkeypatch.setattr(codex_native, "_context", lambda _: {})
    image = io.BytesIO()
    Image.new("RGB", (2048, 32), "red").save(image, format="PNG")
    payload = base64.b64encode(image.getvalue()).decode()
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        assert (await client.post("/model", json={"conv": CONV, "model": MODEL})).status == 200
        response = await client.post("/send", json={"conv": CONV, "expected_model": MODEL, "text": "看图", "images": [
            {"data": payload, "media_type": "image/png"},
        ]})
        assert response.status == 200, await response.text()
    incoming = adapter._inbox.get_nowait()
    earlier = session_store.start_turn(CONV, "图片历史")
    session_store.save_turn_images(earlier, incoming.images)
    session_store.finish_turn(earlier, "收到图片", session_key=CONV)
    current = session_store.start_turn(CONV, "本轮")
    inputs, paths = codex_native._inputs(CONV, current, "本轮", True, images=incoming.images)
    urls = [item["url"] for item in inputs if item["type"] == "image"]
    assert len(urls) == 2
    assert urls[-1] == f"data:image/png;base64,{payload}"
    assert paths and all(path.parent == config.IMAGES_DIR for path in paths)


def test_agent_context_carries_goal_plan_notes_without_secrets(native_web):
    agents.write_doc(agents.GENERAL_ID, "GOAL.md", "# 目标\n验证目标内容")
    agents.write_doc(agents.GENERAL_ID, "PLAN.md", "# 计划\n验证计划内容")
    agents.write_doc(agents.GENERAL_ID, "NOTES.md", "验证笔记内容")
    prompt = json.dumps(codex_native._context(CONV), ensure_ascii=False)
    assert all(fragment in prompt for fragment in ("验证目标内容", "验证计划内容", "验证笔记内容"))
    agents.write_doc(agents.GENERAL_ID, "NOTES.md", "https://test:example12345@example.invalid/")
    assert "example12345" not in json.dumps(codex_native._context(CONV))


@pytest.mark.anyio
async def test_app_server_rejects_overridden_endpoint_before_starting_thread():
    from vococo.gateway import codex_app

    client = codex_app.Client(None)
    client.send = AsyncMock()
    client.call = AsyncMock(side_effect=[{}, {"config": {**codex_app._OFFICIAL,
                                                        "chatgpt_base_url": "https://example.invalid"}}])
    with pytest.raises(codex_app.ProtocolError, match="官方上游"):
        await client.initialize("/isolated")
    assert [call.args[0] for call in client.call.await_args_list] == ["initialize", "config/read"]


def test_app_server_does_not_inherit_secrets_or_enable_desktop_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-do-not-forward")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-do-not-forward")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    (tmp_path / "config.toml").write_text('[mcp_servers.fake-server]\ncommand="/usr/bin/false"\n')
    monkeypatch.setattr(codex_native, "getproxies", lambda: {"https": "127.0.0.1:7890"})
    env = codex_native._env()
    assert "OPENAI_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    command = codex_native.codex_app._command("codex", env)
    assert {"shell_tool", "unified_exec", "hooks", 'web_search="disabled"',
            "mcp_servers.fake-server.enabled=false"} <= set(command)
