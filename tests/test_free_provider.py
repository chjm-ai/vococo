"""只测路由声明、线协议与 SDK 导入边界；不调用任何真实上游。"""
import json
import subprocess
import sys

import httpx
import pytest

from vococo.core import free_provider


@pytest.mark.parametrize(("model", "base", "provider", "effort", "vision"), [
    ("deepseek-flash", "https://api.deepseek.com/anthropic", "deepseek", "off", False),
    ("deepseek-v4-pro", "https://api.deepseek.com/anthropic/", "deepseek", "off", False),
    ("kimi-k3.1-pro", "https://api.moonshot.cn/anthropic", "moonshot", "off", False),
    ("gpt-6.2-sol", "http://127.0.0.1:8317", "codex_proxy", "low", True),
    ("gpt-6.3-astra", "http://127.0.0.1:8317/", "codex_proxy", "low", True),
    ("gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta/openai/", "gemini_api", "low", True),
    ("gemini-3.1-pro-preview", "https://generativelanguage.googleapis.com/v1beta/openai", "gemini_api", "low", True),
])
def test_exact_model_route_exposes_only_its_registered_wire_settings(monkeypatch, model, base, provider, effort, vision):
    monkeypatch.setattr(free_provider.providers, "resolve", lambda *_: (
        model, {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "synthetic-private-key"},
    ))
    route = free_provider.resolve(model)
    assert route and "synthetic-private-key" not in repr(route)
    metadata = route.capabilities()
    assert (metadata["model"], metadata["provider"], metadata["protocol"]) == (model, provider, "chat_completions_sse")
    assert metadata["effort"] == effort and metadata["effort_fixed"]
    assert metadata["image_preview"] is vision and metadata["pdf_preview"] is vision
    assert not metadata["native_audio"] and not metadata["native_video"] and not metadata["priority_tier"]
    assert "key" not in json.dumps(metadata) and "endpoint" not in metadata
    payload = route.body([], [], 40)
    assert payload["model"] == model and payload["max_tokens"] == 40 and payload["stream_options"]["include_usage"]
    if effort == "low":
        assert payload["reasoning_effort"] == "low" and "thinking" not in payload
    else:
        assert payload["thinking"] == {"type": "disabled"} and "reasoning_effort" not in payload
    assert "service_tier" not in payload and "tools" not in payload


def test_direct_gemini_cannot_be_selected_with_sdk_slash_command(monkeypatch, isolated):
    from vococo.gateway.core import handle_command
    from vococo.memory import session_store

    model = "gemini-2.5-flash"
    monkeypatch.setattr(free_provider.providers, "resolve", lambda *_: (
        model, {"ANTHROPIC_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai",
                "ANTHROPIC_API_KEY": "fixture"},
    ))
    key = "web:ordinary-task"
    result = handle_command(f"/model {model}", key, "claude-sonnet-5-5")
    assert not result.new_model and "只用于自研聊天" in result.reply
    assert not session_store.get_chosen_model(key)


def test_unknown_gpt_prefix_does_not_even_resolve_credentials(monkeypatch):
    def unexpected(*_):
        pytest.fail("未知模型不能读取路由凭据")

    monkeypatch.setattr(free_provider.providers, "resolve", unexpected)
    assert free_provider.resolve("gpt-6.2-sol-unknown") is None


@pytest.mark.parametrize(("base", "resolved"), [
    ("http://localhost:8317", "gpt-6.2-sol"),
    ("http://127.0.0.1:8318", "gpt-6.2-sol"),
    ("http://127.0.0.1:8317?account=other", "gpt-6.2-sol"),
    ("http://127.0.0.1:8317", "gpt-6.2-astra"),
])
def test_known_selection_with_different_authority_or_resolved_identity_is_unavailable(monkeypatch, base, resolved):
    monkeypatch.setattr(free_provider.providers, "resolve", lambda *_: (
        resolved, {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "fixture"},
    ))
    assert free_provider.resolve("gpt-6.2-sol") is None


@pytest.mark.anyio
@pytest.mark.parametrize(("reported", "expected"), [
    ([None, None], None),
    (["deepseek-flash", "deepseek-flash"], None),
    (["deepseek-v4-pro"], "与自研已登记路由不符"),
    (["deepseek-v4-flash", "deepseek-flash"], "同一次自研请求中报告了不同模型"),
    ([42], "与自研已登记路由不符"),
])
async def test_sse_only_accepts_registered_model_claims(reported, expected):
    route = free_provider.ChatRoute("deepseek-v4-flash", "fixture", free_provider._DEEPSEEK)
    events = [{"choices": [], **({"model": value} if value is not None else {})} for value in reported]
    wire = "".join("data: " + json.dumps(event) + "\n\n" for event in events) + "data: [DONE]\n\n"

    def fake(req):
        assert str(req.url) == route.url
        return httpx.Response(200, content=wire.encode())

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as client:
        replies = free_provider.events(client, route, [], [], 64)
        if expected is not None:
            with pytest.raises(free_provider.ProviderError, match=expected):
                _ = [item async for item in replies]
        else:
            assert [item async for item in replies] == events


def test_shared_contracts_identity_is_preserved_at_sdk_import_path():
    from vococo.core import agent, turn_types

    for name in ("AgentReply", "AudioAttachment", "Done", "FileAttachment", "ImageAttachment", "TextDelta",
                 "ToolFinished", "ToolStarted"):
        assert getattr(agent, name) is getattr(turn_types, name)


def test_free_entrypoints_import_with_sdk_unavailable():
    result = subprocess.run([sys.executable, "-c", """
import sys
sys.modules['claude_agent_sdk'] = None
from vococo.core import dispatch, free_attachments, free_engine, model_context, pdf_visible, turn_types
assert 'vococo.core.agent' not in sys.modules
assert free_engine.AgentReply is turn_types.AgentReply
assert free_attachments.FileAttachment is turn_types.FileAttachment
assert pdf_visible.ImageAttachment is turn_types.ImageAttachment
assert model_context.context_window('gpt-6.2-sol') == 1000000
"""], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
