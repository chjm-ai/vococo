"""Phase 0 keystone:工具入参从流式 partial_json 拼装。

assemble_tool_input 把累积的 input_json_delta 片段解析成 dict;
空 / 半包 / 坏 JSON 都必须安全退化成 {},绝不抛异常(否则会炸整轮流式)。
"""
from __future__ import annotations

import anyio
import pytest
from instance_fixture import instance_preferences

from vococo import config
from vococo.core.agent import (
    ToolInput,
    _compact_threshold,
    _load_system_prompt,
    _external_mcp_for_task,
    _read_prompt_cache,
    _write_prompt_cache,
    _cli_working_dir,
    _query_context_usage,
    _turn_env,
    assemble_tool_input,
    context_window,
)


def test_load_system_prompt_times_out_without_blocking_turn(monkeypatch):
    """iCloud 卡在同步读文件时，必须放弃等待并让模型调用继续。"""
    import vococo.core.agent as agent

    async def stuck_reader(*_args, **_kwargs):
        await anyio.sleep(1)

    monkeypatch.setattr(config, "PROMPT_LOAD_TIMEOUT", 0.01)
    monkeypatch.setattr(agent.anyio.to_thread, "run_sync", stuck_reader)

    prompt = anyio.run(_load_system_prompt, "/tmp/project", "resume-id")

    assert prompt == {"type": "preset", "preset": "claude_code", "append": ""}


def test_load_system_prompt_skips_retry_during_backoff(monkeypatch, tmp_path):
    import vococo.core.agent as agent

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)

    called = False

    async def reader(*_args, **_kwargs):
        nonlocal called
        called = True
        return {"append": "unexpected"}

    monkeypatch.setattr(agent.anyio.to_thread, "run_sync", reader)
    monkeypatch.setattr(agent, "_prompt_load_unavailable_until", agent.time.monotonic() + 60)

    prompt = anyio.run(_load_system_prompt, None, None)

    assert called is False
    assert prompt == {"type": "preset", "preset": "claude_code", "append": ""}


def test_trade_mcp_only_for_explicit_data_task():
    """项目目录不是加载条件；只有本轮明确的数据任务才请求外部 MCP。"""
    assert _external_mcp_for_task("记录病情", "web:notes") == set()
    assert _external_mcp_for_task("查 lemlist 的 campaign 回复", "web:notes") == {"lemlist"}


def test_cloud_project_uses_stable_cli_cwd(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "AGENT_WORKSPACES_DIR", tmp_path / "workspaces")
    cloud = "/Users/wesley/Library/Mobile Documents/iCloud~md~obsidian/Documents/Wesley notes"
    cli_cwd, note = _cli_working_dir(cloud)

    assert cli_cwd.startswith(str(config.AGENT_WORKSPACES_DIR))
    assert cli_cwd != str(config.ROOT_DIR)
    assert cloud in note
    assert _cli_working_dir(cloud)[0] == cli_cwd


def test_prompt_cache_is_local_and_persistent(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    prompt = {"type": "preset", "preset": "claude_code", "append": "项目规则"}

    _write_prompt_cache("/iCloud/project", prompt)

    assert _read_prompt_cache("/iCloud/project") == prompt


def test_assemble_full_json():
    got = assemble_tool_input('{"file_path": "a.py", "old_string": "x"}')
    assert got == {"file_path": "a.py", "old_string": "x"}


def test_assemble_chunked_like_stream():
    # 模拟分片到达后拼接的最终串
    parts = ['{"todos": [', '{"content": "改 bug", ', '"status": "pending"}]}']
    got = assemble_tool_input("".join(parts))
    assert got["todos"][0]["status"] == "pending"


def test_assemble_empty_is_dict():
    assert assemble_tool_input("") == {}
    assert assemble_tool_input("   ") == {}


def test_assemble_broken_json_is_dict():
    assert assemble_tool_input('{"a": ') == {}  # 半包
    assert assemble_tool_input("not json") == {}


def test_assemble_non_object_is_dict():
    assert assemble_tool_input("[1, 2, 3]") == {}  # 顶层不是对象 → {}
    assert assemble_tool_input('"str"') == {}


def test_tool_input_event_shape():
    ev = ToolInput(name="Edit", tool_id="tu_1", tool_input={"file_path": "a.py"})
    assert ev.name == "Edit" and ev.tool_input["file_path"] == "a.py"


def test_turn_env_forces_foreground_for_official():
    # 官方订阅场景 provider_env 为空 → 仍必须带强制前台开关,否则 Agent 被 CLI 异步化成后台
    env = _turn_env({})
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"


def test_turn_env_keeps_provider_keys():
    # 第三方(cc-switch)场景:供应商 base_url+key 要保留,同时叠加前台开关
    provider = {"ANTHROPIC_BASE_URL": "https://api.deepseek.com", "ANTHROPIC_API_KEY": "sk-x"}
    env = _turn_env(provider)
    assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com"
    assert env["ANTHROPIC_API_KEY"] == "sk-x"
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"


def test_turn_env_does_not_mutate_input():
    # 纯函数:不能就地改传入的 provider_env(哈希/复用会依赖它的原值)
    provider = {"ANTHROPIC_BASE_URL": "https://x"}
    _turn_env(provider)
    assert "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS" not in provider


def test_turn_env_injects_oauth_token_for_official(monkeypatch):
    # 官方模型必须显式带上 CLAUDE_CODE_OAUTH_TOKEN——config._scrub_env_secrets 启动时已把它从
    # 父进程 os.environ 里 pop 掉,指望"父进程 env 原样透传"是错的(2026-07-28 回归:本地登录态
    # 一旦掉线,父进程 env 和本地凭据都拿不到 token,官方模型每轮报 "Not logged in"),必须从
    # config.OAUTH_TOKEN(.env 里配置的长效订阅令牌)显式塞回去。
    monkeypatch.setattr(config, "OAUTH_TOKEN", "sk-ant-oat01-test")
    env = _turn_env({})
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test"


def test_turn_env_third_party_does_not_get_oauth_injection():
    # 第三方分支不该被官方分支的 OAuth 注入逻辑碰到——provider_env 已经是 providers.py
    # 算好的完整第三方 env(它自己会把 CLAUDE_CODE_OAUTH_TOKEN 设空,防 CLI 拿订阅 token
    # 打第三方端点),_turn_env 只应原样透传,不该额外注入官方 token。
    provider = {"ANTHROPIC_BASE_URL": "https://api.deepseek.com", "ANTHROPIC_API_KEY": "sk-x"}
    env = _turn_env(provider)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


# === context_window:DeepSeek V4.1 Flash / V4 全系 1M ===


def test_context_window_deepseek_v4_is_1m():
    assert context_window("deepseek-flash") == 1_000_000
    assert context_window("deepseek-v4-flash") == 1_000_000
    assert context_window("deepseek-v4-pro") == 1_000_000


def test_context_window_deepseek_old_names_fall_back():
    # deepseek-chat/reasoner 是官方保留的模式别名(chat=非思考),不在 1M 登记表内,
    # 按默认 200k 兜底——偏保守,只会早压缩,不会超窗报错。
    assert context_window("deepseek-chat") == 200_000
    assert context_window("deepseek-reasoner") == 200_000


def test_context_window_unknown_falls_back():
    assert context_window("some-unknown-model") == 200_000


def test_context_window_codex_proxy_gpt_is_258k_for_all_tiers():
    # Codex 本机模型目录:272k × 95% = 258,400；三档窗口相同，不是 API 直连的 1.05M。
    for model in ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"):
        assert context_window(model) == 258_400


def test_context_window_gpt6_uses_staged_500k_limit():
    # 官方 API 是 1.05M；当前代理不报窗口元数据，先放到 500k 观察真实长会话表现。
    for model in ("gpt-6-astra", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-6-sol"):
        assert context_window(model) == 500_000
    # 只匹配 GPT-6 家族，不能把恰好同前缀的未来/自定义型号误判成 500k。
    assert context_window("gpt-60-small") == 200_000


@pytest.mark.parametrize("model", ["gpt-6.2-astra", "gpt-6.2-sol"])
def test_context_window_gpt62_matches_model_table(model):
    assert context_window(model) == 1_000_000
    assert context_window(f"{model}-2026-11-18") == 1_000_000
    assert context_window(f"{model}x") == 500_000


@pytest.mark.parametrize("window,arg", [(50_000, "100000"), (200_000, "130000"), (2_000_000, "1000000")])
def test_cli_autocompact_arg_stays_in_cli_range(window, arg):
    from vococo.core.agent import _cli_autocompact_arg

    assert _cli_autocompact_arg(window) == arg


def test_configured_window_does_not_cross_claude_providers(monkeypatch):
    from vococo.core import agent

    records = [{"id": "claude-sonnet-5-5", "provider": "relay", "context_window": 300_000}]
    monkeypatch.setattr(agent.settings_store, "list_web_extra_models", lambda: records)
    monkeypatch.setattr(agent.providers, "model_provider_name", lambda _: "relay")
    assert agent.configured_context_window("claude-sonnet-5-5", "claude-sonnet-5-5") is None
    assert agent.configured_context_window("relay/claude-sonnet-5-5", "claude-sonnet-5-5") == 300_000
    assert agent.configured_context_window("other/claude-sonnet-5-5", "claude-sonnet-5-5") is None


def test_configured_window_ignores_old_provider_after_reroute(monkeypatch, tmp_path):
    from vococo.core import agent

    settings = agent.settings_store
    monkeypatch.setattr(settings, "_PATH", tmp_path / "settings.json")
    model = "example-model"
    route = {"base_url": "http://127.0.0.1:8317", "api_key": "test", "model": model}
    settings.upsert_web_provider("old", route)
    settings.upsert_web_extra_model(model, "模型", provider="Old", context_window=900_000)
    assert agent.effective_context_window(model) == 900_000
    settings.remove_web_provider("old")
    settings.upsert_web_provider("new", route)
    assert agent.effective_context_window(model) == 200_000
    assert agent.providers.model_configuration(model, [])["context_window"] is None


def test_tiny_context_window_does_not_override_cli_limit():
    from vococo.core.agent import _turn_env

    env = _turn_env({"ANTHROPIC_BASE_URL": "http://127.0.0.1:8317"},
                    model="example-model", model_window=1000)
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == ""


def test_configured_window_prefers_selection_then_resolved(monkeypatch):
    from vococo.core import agent

    records = [
        {"id": "alias", "context_window": 300_000},
        {"id": "actual", "context_window": 700_000},
    ]
    monkeypatch.setattr(agent.settings_store, "list_web_extra_models", lambda: records)
    assert agent.effective_context_window("alias", "actual") == 300_000
    assert agent.effective_context_window("missing", "actual") == 700_000
    assert agent.effective_context_window(None, "actual") == 700_000


@pytest.mark.parametrize("invalid", [None, 0, -1, True, False, 1.5, "300000"])
def test_invalid_configured_window_falls_back(monkeypatch, invalid):
    from vococo.core import agent

    records = [
        {"id": "alias", "context_window": invalid},
        {"id": "deepseek-flash", "context_window": invalid},
    ]
    monkeypatch.setattr(agent.settings_store, "list_web_extra_models", lambda: records)
    assert agent.configured_context_window("alias", "deepseek-flash") is None
    assert agent.effective_context_window("alias", "deepseek-flash") == 1_000_000
    records[1]["context_window"] = 450_000
    assert agent.effective_context_window("alias", "deepseek-flash") == 450_000


def test_large_window_threshold_does_not_overflow():
    assert _compact_threshold(10**310, 0.65, 0, False) == 65 * 10**308


def test_pool_compatibility_changes_with_context_window():
    from vococo.core.agent import _compat_base_key

    args = ("actual", {}, {}, [], "/tmp", True, {})
    first = _compat_base_key(*args, selection_model="alias", window=300_000)
    assert first == _compat_base_key(*args, selection_model="alias", window=300_000)
    assert first != _compat_base_key(*args, selection_model="alias", window=700_000)


def test_context_window_error_explains_recovery():
    from vococo.core.agent import describe_llm_error

    text = describe_llm_error(
        400, "Your input exceeds the context window of this model."
    )

    assert "上下文" in text
    assert "自动压缩" in text


def test_llm_error_names_actual_upstream_provider():
    from vococo.core.agent import describe_llm_error

    # 第三方模型(含供应商前缀的选择 ID)要报自己的服务名,不能再写成 Claude
    assert "OpenAI/Codex" in describe_llm_error(503, "", "gpt-6.2-sol")
    assert "OpenAI/Codex" in describe_llm_error(529, "", "codex-gpt/gpt-6.2-sol")
    assert "DeepSeek" in describe_llm_error(429, "", "deepseek-flash")
    assert "Kimi" in describe_llm_error(500, "", "kimi-k3")
    # 第三方中转的 Claude 选择 ID 要走「中转」,不能冒充官方
    assert "cheapcoding-sonnet 中转服务" in describe_llm_error(
        529, "", "cheapcoding-sonnet/claude-sonnet-5-5"
    )
    assert "官方" not in describe_llm_error(529, "", "claude-relay/claude-sonnet-5-5")
    # 没传模型(或官方模型)时沿用 Claude 官方文案
    assert "Claude 官方服务" in describe_llm_error(503)
    assert "Claude 官方服务" in describe_llm_error(503, "", "claude-sonnet-5-5")
    # 未知供应商至少把模型名带出来,不能冒充 Claude
    assert "some-model" in describe_llm_error(500, "", "some-model")


# === _compact_threshold:大窗口模型不能被 CLI 的旧窗口认知提前压缩 ===


def test_compact_threshold_ignores_stale_official_threshold():
    # sonnet-5 真实窗口 100万,但 CLI 注册表还认成 20万 → 官方阈值(16.7万)是按小窗口
    # 算出来的假象,不能再当"更保守的备份"采信,否则真实窗口两成不到就被砍。
    threshold = _compact_threshold(
        ctx_window_val=1_000_000,
        fallback_ratio=0.65,
        official_threshold=167_000,
        cli_window_stale=True,
    )
    assert threshold == 650_000


def test_compact_threshold_trusts_fresh_official_threshold():
    # CLI 认的窗口没有比我们权威表小(未过期)→ 官方阈值仍然是合法的更紧备份,照旧取更小值
    threshold = _compact_threshold(
        ctx_window_val=1_000_000,
        fallback_ratio=0.83,
        official_threshold=600_000,
        cli_window_stale=False,
    )
    assert threshold == 600_000


def test_compact_threshold_falls_back_to_ratio_when_no_official_value():
    threshold = _compact_threshold(
        ctx_window_val=200_000,
        fallback_ratio=0.83,
        official_threshold=0,
        cli_window_stale=False,
    )
    assert threshold == 166_000


# === _query_context_usage:2026-07-23 从 stream_turn 内联代码拆出的独立 seam ===
# 拆出来之前,这段逻辑只能靠手搓完整 receive_messages 消息序列的 FakeClient 间接测到;
# 现在只需一个只实现 get_context_usage 的最小假对象就能直接验证。


class _StubClient:
    def __init__(self, usage: dict | None = None, *, raises: bool = False):
        self._usage = usage or {}
        self._raises = raises

    async def get_context_usage(self):
        if self._raises:
            raise RuntimeError("旧 CLI 不支持 /context")
        return self._usage


def test_query_context_usage_prefers_raw_max_when_larger():
    # CLI 认的窗口(rawMaxTokens)比我们权威表(sonnet-5=100万)大 → 采信 CLI 的更大值
    client = _StubClient({"totalTokens": 500, "rawMaxTokens": 2_000_000})
    cu, total, ctx_window_val, stale = anyio.run(
        _query_context_usage, client, "claude-sonnet-5"
    )
    assert total == 500
    assert ctx_window_val == 2_000_000
    assert stale is False


def test_query_context_usage_detects_stale_cli_window():
    # CLI 认的窗口(20万)明显小于权威表(sonnet-5=100万)→ 采信权威表,并标记 stale
    client = _StubClient({"totalTokens": 900_000, "rawMaxTokens": 200_000})
    cu, total, ctx_window_val, stale = anyio.run(
        _query_context_usage, client, "claude-sonnet-5"
    )
    assert ctx_window_val == 1_000_000
    assert stale is True


@pytest.mark.parametrize("raw,stale", [(200_000, True), (300_000, False), (2_000_000, True), (0, False)])
def test_query_context_usage_configured_window_overrides_sdk(raw, stale):
    client = _StubClient({"totalTokens": 500, "rawMaxTokens": raw})
    cu, total, window, actual_stale = anyio.run(
        _query_context_usage, client, "claude-sonnet-5", 300_000
    )
    assert cu["rawMaxTokens"] == raw
    assert (total, window, actual_stale) == (500, 300_000, stale)


def test_query_context_usage_error_preserves_configured_window():
    result = anyio.run(_query_context_usage, _StubClient(raises=True), "unknown", 300_000)
    assert result == (None, 0, 300_000, False)


def test_query_context_usage_falls_back_on_error():
    # 旧 CLI 不支持 get_context_usage → 静默降级,按模型名估窗口,不抛异常
    client = _StubClient(raises=True)
    cu, total, ctx_window_val, stale = anyio.run(
        _query_context_usage, client, "claude-haiku-4-5"
    )
    assert cu is None
    assert total == 0
    assert ctx_window_val == 200_000
    assert stale is False


@pytest.mark.parametrize("provider", [{}, {"ANTHROPIC_BASE_URL": "https://provider.example"}, {
    "CLAUDE_CODE_ENABLE_TASKS": "0", "CLAUDE_CODE_ENABLE_TODO_TOOLS": "0",
}])
def test_turn_env_enables_checklist_without_replacing_default_tools(provider):
    original = dict(provider)
    env = _turn_env(provider)
    assert env["CLAUDE_CODE_ENABLE_TASKS"] == "1"
    assert env["CLAUDE_CODE_ENABLE_TODO_TOOLS"] == "1"
    assert env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] == "1"
    assert provider == original
