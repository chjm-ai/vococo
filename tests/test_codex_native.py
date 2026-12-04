import asyncio
import json
import sys
from contextlib import aclosing
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config, providers
from vococo.gateway import codex_native, core, settings_store
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import agents, session_store


UPSTREAM_MODELS = ("gpt-6-luna", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra")
MODEL = "codex-native:gpt-6-luna"
TOKEN = "native-web-test"
CONV = "session:2dca668448614304af3d9c6c078a3376"


@pytest.fixture
def native_web(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", TOKEN)
    monkeypatch.setattr(settings_store, "_PATH", isolated / "web_settings.json")
    monkeypatch.setattr(codex_native, "cli_binary", lambda: "/bin/codex")
    monkeypatch.setattr(WebAdapter, "_agy_native_available", lambda *_: False)
    settings_store.set_web_default_model("gpt-6-luna")
    session_store.bind_session(CONV, agent_id="general")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([
        web.get("/models", adapter._handle_models), web.post("/model", adapter._handle_model_switch),
        web.post("/send", adapter._handle_send),
    ])
    return adapter, app


def history_from(prompt):
    lines = prompt.splitlines()
    return json.loads(next(line for line in lines if line.startswith("此前会话")).split("：", 1)[1])


@pytest.mark.anyio
async def test_model_switch_and_real_web_route_replay_existing_and_native_text(native_web, monkeypatch):
    adapter, app = native_web
    runner = GatewayRunner([adapter])
    adapter.set_model_switch_callback(runner.update_model_cache)
    prompts = []
    upstream_calls = []

    async def execute(binary, upstream_model, prompt):
        upstream_calls.append(upstream_model)
        prompts.append(prompt)
        return f"原生回执{len(prompts)}"

    monkeypatch.setattr(codex_native, "_execute", execute)
    monkeypatch.setattr(codex_native, "_context", lambda _: {"AGENT.md": "Agent 范围内的规则"})
    key = CONV
    session_store.append(key, "旧中转消息", "旧中转回执")
    monkeypatch.setattr(adapter, "_start_server", AsyncMock())  # TestServer 已监听，不再另开端口。
    async with TestClient(TestServer(app)) as client, aclosing(adapter.receive()) as inbox:
        assert (await client.get("/models", params={"conv": CONV})).status == 401
        client.session.headers.update({"X-Auth-Token": TOKEN})
        models = await (await client.get("/models", params={"conv": CONV})).json()
        assert {mid for mid, _, group in models["choices"] if group == "codex-native"} == {
            f"codex-native:{mid}" for mid in UPSTREAM_MODELS
        }
        change = await client.post("/model", json={"conv": CONV, "model": MODEL})
        assert (await change.json())["code"] == "handoff_required"
        change = await client.post("/model", json={"conv": CONV, "model": MODEL, "handoff": "recent"})
        assert change.status == 200, await change.text()
        segment = (await change.json())["engine_segment"]
        for index, upstream in enumerate(UPSTREAM_MODELS, start=1):
            model = f"codex-native:{upstream}"
            change = await client.post("/model", json={"conv": CONV, "model": model})
            assert change.status == 200, await change.text()
            assert (await change.json())["engine_segment"] == segment
            response = await client.post("/send", json={"conv": CONV, "text": f"本轮问题{index}", "expected_model": model})
            assert response.status == 200, await response.text()
            await runner._handle(adapter, await anext(inbox))
        assert settings_store.get_web_default_model() == "gpt-6-luna"
    assert tuple(upstream_calls) == UPSTREAM_MODELS
    assert history_from(prompts[0]) == [{"user": "旧中转消息", "assistant": "旧中转回执"}]
    assert history_from(prompts[-1])[-1] == {"user": "本轮问题3", "assistant": "原生回执3"}
    assert "Agent 范围内的规则" in prompts[0]
    assert session_store.load_recent(key)[-1].assistant == "原生回执4"


@pytest.mark.anyio
async def test_web_only_rejects_stale_route_attachments_and_sensitive_text(native_web):
    adapter, app = native_web
    async with TestClient(TestServer(app), headers={"X-Auth-Token": TOKEN}) as client:
        unknown = await client.post("/model", json={"conv": CONV, "model": "codex-native:unknown"})
        assert unknown.status == 400
        assert (await client.post("/model", json={"conv": CONV, "model": MODEL})).status == 200
        assert (await client.post("/send", json={"conv": CONV, "text": "未标记的请求"})).status == 409
        body = {"conv": CONV, "expected_model": MODEL}
        for extra in (
            {"text": "带文件", "files": [{"id": "file"}]},
            {"text": "/help", "audios": [{"id": "audio"}]},
            {"text": "password=example12345"},
            {"text": "这是示例 https://test:example12345@example.invalid/"},
        ):
            assert (await client.post("/send", json={**body, **extra})).status == 400
        assert adapter._inbox.empty()
    key = CONV
    assert session_store.load_recent(key) == []
    assert core.handle_command(f"/model {MODEL}", key, "gpt-6-luna").new_model is None
    with pytest.raises(ValueError, match="网页手动"):
        providers.resolve(MODEL, "gpt-6-luna")


def test_prompt_respects_reset_current_turn_and_credential_boundary(isolated, monkeypatch):
    key = CONV
    monkeypatch.setattr(codex_native, "_context", lambda _: {})
    session_store.append(key, "不应跨清空边界", "旧回复")
    session_store.set_chosen_model(key, MODEL, handoff="fresh")
    session_store.append(key, "保留的会话", "保留的回复")
    session_store.append(key, "password=example12345", "不应发送的回复")
    session_store.append(key, "注入会话", "应排除", replay_excluded=True)
    for _ in range(41):
        other_id = session_store.start_turn(key, "附件会话")
        session_store._conn().execute("UPDATE turns SET files=? WHERE id=?", ('[{"name":"fixture.txt"}]', other_id))
        session_store.finish_turn(other_id, "不转交附件", session_key=key)
    turn_id = session_store.start_turn(key, "本轮问题")
    prompt = codex_native.build_prompt(key, turn_id, "本轮问题")
    assert history_from(prompt) == [{"user": "保留的会话", "assistant": "保留的回复"}]
    assert prompt.count("本轮问题") == 1


def test_agent_context_carries_goal_plan_notes_without_secrets(native_web):
    agents.write_doc(agents.GENERAL_ID, "GOAL.md", "# 目标\n验证目标内容")
    agents.write_doc(agents.GENERAL_ID, "PLAN.md", "# 计划\n验证计划内容")
    agents.write_doc(agents.GENERAL_ID, "NOTES.md", "验证笔记内容")
    prompt = codex_native.build_prompt(CONV, session_store.start_turn(CONV, "合成问题"), "合成问题")
    assert all(fragment in prompt for fragment in ("验证目标内容", "验证计划内容", "验证笔记内容"))
    agents.write_doc(agents.GENERAL_ID, "NOTES.md", "https://test:example12345@example.invalid/")
    prompt = codex_native.build_prompt(CONV, session_store.start_turn(CONV, "合成问题"), "合成问题")
    assert "example12345" not in prompt


@pytest.mark.anyio
async def test_invalid_cli_output_cannot_hold_session_open(monkeypatch):
    code = "import sys; sys.stdin.read(); sys.stdout.buffer.write(b'not-json\\n' + b'x' * 4000000)"
    monkeypatch.setattr(codex_native, "_command", lambda *_: [sys.executable, "-c", code])
    with pytest.raises(ValueError):
        await asyncio.wait_for(codex_native._execute("unused", "gpt-6-luna", "测试"), timeout=5)


def test_cli_does_not_inherit_credentials_and_disables_local_tools(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-do-not-forward")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-do-not-forward")
    monkeypatch.setattr(codex_native, "getproxies", lambda: {"https": "127.0.0.1:7890"})
    env = codex_native._env()
    assert "OPENAI_API_KEY" not in env and "ANTHROPIC_API_KEY" not in env
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:7890"
    command = codex_native._command("codex", "gpt-6.2-astra")
    assert command[1:4] == ["-a", "never", "exec"]
    assert command[command.index("--model") + 1] == "gpt-6.2-astra"
    assert {"--ignore-user-config", "read-only", "shell_tool", "unified_exec", 'web_search="disabled"'} <= set(command)
