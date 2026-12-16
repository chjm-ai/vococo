"""各引擎共享的标称上下文与用户配置，区别于 CLI 实测窗口。"""
from .. import providers
from ..gateway import settings_store


# 优先匹配更具体的模型名；未知型号保守使用 200k。
# GPT-5.6 采用当前 Codex 本机 272k 窗口扣除 5% 自动压缩预留。
_CONTEXT_WINDOWS: dict[str, int] = {
    "claude-fable-5-1": 1_000_000,
    "claude-opus-5-5": 1_000_000,
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-5-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-haiku-4-5": 200_000,
    "deepseek-flash": 1_000_000,
    "deepseek-v4": 1_000_000,
    "kimi-k3": 1_000_000,
    "gpt-6.2-astra": 1_000_000,
    "gpt-6.2-sol": 1_000_000,
    "gpt-6": 500_000,
    "gpt-5.6": 258_400,
}


def context_window(model: str) -> int:
    m = (model or "").lower()
    for prefix, win in _CONTEXT_WINDOWS.items():
        suffix = m[len(prefix):] if m.startswith(prefix) else ""
        if m == prefix or suffix.startswith(("-", ".")):
            return win
    return 200_000


def configured_context_window(selection: str | None, resolved: str | None = None) -> int | None:
    """按选择 ID 查配置，避免同名 Claude 模型跨供应商串用。"""
    records = settings_store.list_web_extra_models()
    route_name = None
    for model_id in (selection, resolved):
        if not model_id:
            continue
        for record in records:
            value = record.get("context_window")
            if type(value) is not int or value <= 0:
                continue
            record_id, provider = record.get("id", ""), record.get("provider", "")
            if record_id.startswith("claude-") and provider:
                if selection != f"{provider}/{record_id}":
                    continue
            elif selection and "/" in selection and model_id != selection:
                continue
            if record_id != model_id and not (provider and selection == f"{provider}/{record_id}"):
                continue
            if provider:
                if route_name is None:
                    route_name = providers.model_provider_name(selection or resolved or "").casefold()
                if not isinstance(provider, str) or provider.casefold() != route_name:
                    continue
            return value
    return None


def effective_context_window(selection: str | None, resolved: str | None = None) -> int:
    return configured_context_window(selection, resolved) or context_window(resolved or selection or "")
