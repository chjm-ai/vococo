"""设置页管理的供应商集成:从 gateway.settings_store 读取 DeepSeek/Kimi/任意第三方中转
的配置,注入 SDK options.env,实现与官方订阅之间的热切换。

说明:此模块过去依赖 cc-switch 桌面 App 写入的 ~/.claude-hermes/config.yaml。
现在已经有了自己的设置页"模型"管理界面和独立存储(data/web_settings.json),所以
把核心语义改成从 settings_store 读取。cc-switch 配置文件不再被读取,一次性迁移
脚本(gateway/migrate_cc_switch.py)已于 2026-08 随死代码清理删除(git 历史可查)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# 兜底默认模型;与 config.MODEL 的默认保持一致。
_FALLBACK_MODEL = "claude-sonnet-5-5"

# 官方 Anthropic 端点特征:命中即视为"走订阅",不注入第三方鉴权。
_OFFICIAL_HOSTS = ("api.anthropic.com",)
# 代表官方订阅的供应商名(旧配置里或用户手填都可能出现,兼容保留)。
_OFFICIAL_NAMES = ("claude", "official", "anthropic", "claude-official")

# Kimi(Moonshot)的订阅套餐固定走这个域名,其余第三方供应商(DeepSeek/Kimi 的常规
# API key 入口等)一律按量计费的 API 处理。
_SUBSCRIPTION_HOSTS = ("api.kimi.com",)  # Kimi Coding 订阅套餐

# 本地 Codex OAuth 代理已配置时自动提供的模型；旧型号仍可由运行时配置保留回退。
_CODEX_BUILTIN_MODELS: tuple[tuple[str, str], ...] = (
    ("gpt-6-astra", "GPT-6 Astra（订阅）"),
    ("gpt-6.1-sol", "GPT-6.1 Sol（订阅）"),
    ("gpt-6.1-terra", "GPT-6.1 Terra（订阅）"),
    ("gpt-6-luna", "GPT-6 Luna（订阅）"),
)

# 订阅令牌探活用的模型:挑最便宜的 haiku,配 max_tokens=1,一次开销可忽略。
PROBE_MODEL = "claude-haiku-4-5"


@dataclass(frozen=True)
class ActiveProvider:
    """一个供应商的可用配置:名字 + 端点 + 鉴权 + 模型。

    vision=True 表示该供应商的端点支持直传图片(如 Codex OAuth 代理背后的
    GPT 系模型),注入 env 时带上 ANTHROPIC_VISION_CAPABLE 标记,vision 判定
    (core/vision.py)据此跳过 qwen-vl 转文字旁路。
    """

    name: str
    base_url: str
    api_key: str
    model: str
    vision: bool = False

    @property
    def is_official(self) -> bool:
        if self.name.lower() in _OFFICIAL_NAMES:
            return True
        if not self.base_url:
            return True
        # 解析出 host 后【精确匹配】,而非子串包含——否则
        # https://api.anthropic.com.attacker.example/ 会因含子串被误判为官方(审计 M-1 / 2-6)。
        from urllib.parse import urlsplit

        host = urlsplit(self.base_url).hostname or ""
        return host.lower() in _OFFICIAL_HOSTS


def _entry_field(entry: dict, *keys: str) -> str:
    """从供应商条目取字段,兼容 snake_case 与遗留 camelCase(baseUrl/apiKey)。"""
    for k in keys:
        v = entry.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _entry_vision(entry: dict) -> bool:
    """条目是否声明支持视觉直传(设置页勾选,存 "1"/"";兼容 true/yes/on)。"""
    return _entry_field(entry, "vision").lower() in ("1", "true", "yes", "on")


def _all_web_providers() -> dict[str, dict]:
    """从 settings_store 取所有第三方服务商条目,键=name。"""
    from .gateway import settings_store

    return settings_store.web_providers_raw()


def _env_for(provider: ActiveProvider) -> dict[str, str]:
    """把第三方供应商注入 SDK options.env;官方订阅返回 {}(用进程默认认证)。"""
    if provider.is_official or not provider.api_key:
        return {}
    # base_url 会带着 key 打过去,注入前校验 scheme:非 http(s)(如 file:// / 缺 scheme)
    # 一律不注入,免得把 key 发到诡异端点(审计 M-1 / 2-6)。
    from urllib.parse import urlsplit

    scheme = urlsplit(provider.base_url).scheme.lower()
    if scheme not in ("http", "https"):
        print(f"⚠️ 供应商 {provider.name} 的 base_url 非 http(s),已拒绝注入:{provider.base_url}")
        return {}
    env = {
        "ANTHROPIC_BASE_URL": provider.base_url,
        # Claude Code CLI / claude-agent-sdk 只认 ANTHROPIC_API_KEY 作为第三方
        # Anthropic-compatible 端点的鉴权,ANTHROPIC_AUTH_TOKEN 不被识别,会
        # 导致 CLI 报 "Not logged in · Please run /login"。
        "ANTHROPIC_API_KEY": provider.api_key,
        # 清掉订阅 token,免得 CLI 拿它去打第三方端点导致 401
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        # 供应商声明支持视觉(设置页勾选,如 Codex OAuth 代理背后的 GPT 系) →
        # 带标记让 core/vision.py 跳过 qwen-vl 转文字、直传原图。CLI 不认这个
        # 自定义变量,原样透传无副作用(见 core/vision.py is_vision_capable)。
        "ANTHROPIC_VISION_CAPABLE": "1" if provider.vision else "",
    }
    if (urlsplit(provider.base_url).hostname or "").lower() == "cheapcoding.cc":
        env["DISABLE_PROMPT_CACHING"] = "1"
    return env


def _claude_alias_parts(model: str) -> tuple[str, str] | None:
    name, separator, upstream = model.rpartition("/")
    if separator and name and upstream.startswith("claude-"):
        return name, upstream
    return None


def _selection_id(provider: ActiveProvider) -> str:
    if provider.model.startswith("claude-") and "/" not in provider.model and not provider.is_official:
        return f"{provider.name}/{provider.model}"
    return provider.model


def _provider_entry_by_name(entries: dict[str, dict], name: str) -> tuple[str, dict] | None:
    """按名称取供应商条目;名称不区分大小写,兼容手填配置。"""
    for entry_name, entry in entries.items():
        if entry_name.lower() == name.lower():
            return entry_name, entry
    return None


def _codex_proxy_entry(entries: dict[str, dict]) -> tuple[str, dict] | None:
    """找 Codex OAuth 代理；mgmt_key 只管额度查询，不是模型路由必填项。"""
    ordered = sorted(entries.items(), key=lambda item: item[0].lower() != "codex-gpt")
    for name, entry in ordered:
        if not _entry_field(entry, "base_url", "baseUrl"):
            continue
        if not _entry_field(entry, "api_key", "apiKey"):
            continue
        if "codex" in name.lower() or _entry_field(entry, "mgmt_key"):
            return name, entry
    return None


def _provider_entry_for_extra(entries: dict[str, dict], model: str) -> tuple[str, dict] | None:
    from .gateway import settings_store

    for extra in settings_store.list_web_extra_models():
        if extra.get("id") != model:
            continue
        provider_name = extra.get("provider")
        if isinstance(provider_name, str) and provider_name.strip():
            found = _provider_entry_by_name(entries, provider_name.strip())
            if found:
                name, entry = found
                alias = _claude_alias_parts(model)
                upstream = alias[1] if alias and alias[0] == name else model
                return name, {**entry, "model": upstream}
    return None


def _provider_entry_for_alias(entries: dict[str, dict], model: str) -> tuple[str, dict]:
    name, upstream = _claude_alias_parts(model)
    entry = entries.get(name)
    extra = _provider_entry_for_extra(entries, model)
    is_extra = extra is not None and extra[0] == name
    if entry is None or (_entry_field(entry, "model") != upstream and not is_extra):
        raise ValueError(f"模型 {model} 对应的供应商不存在或模型已变更")
    provider = ActiveProvider(
        name, _entry_field(entry, "base_url", "baseUrl"),
        _entry_field(entry, "api_key", "apiKey"), upstream,
    )
    if provider.is_official or not _env_for(provider):
        raise ValueError(f"模型 {model} 对应的供应商配置不可用")
    return name, {**entry, "model": upstream}


def _provider_entry_for_model(model: str) -> tuple[str, dict] | None:
    """按模型反查供应商;额外模型可通过 provider 复用一个代理配置。"""
    entries = _all_web_providers()
    # 裸 Claude ID 始终保留给官方，第三方只能通过独立选择 ID 路由。
    if model.startswith("claude-") and "/" not in model:
        return None
    if model in dict(_CODEX_BUILTIN_MODELS):
        codex_proxy = _codex_proxy_entry(entries)
        if codex_proxy is not None:
            name, entry = codex_proxy
            return name, {**entry, "model": model}
    # 已配置的真实 ID（如 anthropic/claude-*）优先，不能被当成自动别名拆开。
    for name, entry in entries.items():
        if _entry_field(entry, "model") == model:
            return name, entry
    extra = _provider_entry_for_extra(entries, model)
    if extra is not None:
        return extra
    if _claude_alias_parts(model):
        return _provider_entry_for_alias(entries, model)
    return None


def _provider_for_model(model: str) -> ActiveProvider | None:
    """按模型名反查供应商,供 /model 会话覆盖和额外模型路由使用。"""
    found = _provider_entry_for_model(model)
    if found is None:
        return None
    name, entry = found
    return ActiveProvider(
        name=name,
        base_url=_entry_field(entry, "base_url", "baseUrl"),
        api_key=_entry_field(entry, "api_key", "apiKey"),
        model=_entry_field(entry, "model"),
        vision=_entry_vision(entry),
    )


def resolve(chosen_model: str | None, default_model: str) -> tuple[str, dict[str, str]]:
    """算出这一轮实际用的 (模型, 要注入的 env)。

    优先级:
      1. 会话用 /model 显式选了某模型 → 用它;若该模型属于设置页里的第三方供应商,
         连带注入其 base_url + key,否则按官方(走订阅)。
      2. 没显式选 → default_model(= config.MODEL) + 订阅。

    第三方 Claude 选择 ID 为供应商名/真实模型；返回模型只用于发给上游，
    保存选择、查思考深度和用量时仍须保留原选择 ID。默认模型同样支持第三方选择 ID。
    """
    selection = chosen_model or default_model
    if selection.startswith("codex-native:"):
        raise ValueError("Codex 原生仅支持在网页手动发送")
    if selection.startswith(("agy-trial:", "agy-native:")):
        raise ValueError("Antigravity 试用仅支持网页手动发送文字")
    found = _provider_for_model(selection)
    if found and not found.is_official:
        return found.model, _env_for(found)
    return selection, {}


def model_provider_name(selection: str) -> str:
    """取当前实际路由的名称；历史会话的供应商可能已经删除。"""
    try:
        route = _provider_for_model(selection)
    except ValueError:
        return ""
    return route.name if route and not route.is_official else ""


def accepts_codex_history(selection: str, *, endpoint: str | None = None) -> bool:
    """免确认的完整交接只发给现有本机 Codex 中转，不凭 GPT 显示名判断。"""
    from urllib.parse import urlsplit

    if not selection.rsplit("/", 1)[-1].lower().startswith("gpt-"):
        return False
    try:
        found = _provider_entry_for_model(selection)
        if not found:
            return False
        name, entry = found
        model = _entry_field(entry, "model").rsplit("/", 1)[-1].lower()
        url = _entry_field(entry, "base_url", "baseUrl")
        address = urlsplit(url)
        return (model.startswith("gpt-") and address.scheme in ("http", "https")
                and address.hostname in ("127.0.0.1", "localhost", "::1")
                and not (address.username or address.password)
                and ("codex" in name.lower() or bool(_entry_field(entry, "mgmt_key")))
                and bool(_entry_field(entry, "api_key", "apiKey"))
                and (endpoint is None or endpoint == url))
    except ValueError:
        return False


def accepts_portable_history(selection: str, *, endpoint: str | None = None) -> bool:
    """只向用户可选的安全通道交接；GPT 只允许已识别的本机 Codex 中转。"""
    if selection.rsplit("/", 1)[-1].lower().startswith("gpt-"):
        return accepts_codex_history(selection, endpoint=endpoint)

    from urllib.parse import urlsplit
    from .gateway.core import MODEL_CHOICES

    if not any(mid == selection for mid, _, _ in available_models(MODEL_CHOICES, include_disabled=True)):
        return False
    try:
        _, env = resolve(selection, selection)
        url = env.get("ANTHROPIC_BASE_URL", "")
        if endpoint is not None and endpoint != url:
            return False
        if not url:
            return selection.startswith("claude-") and "/" not in selection
        parsed = urlsplit(url)
        return bool(parsed.hostname and not (parsed.username or parsed.password)
                    and (parsed.scheme == "https" or parsed.scheme == "http"
                         and parsed.hostname in {"localhost", "127.0.0.1", "::1"}))
    except ValueError:
        return False


def supports_cli_context_override(model: str) -> bool:
    # CLI 对注册表里的 Claude 优先用原生模型上限，不采用这个环境变量。
    return not model.rsplit("/", 1)[-1].lower().startswith("claude-")


def sidecar_env(name: str, *, selection_id: bool = False) -> tuple[str, dict[str, str]] | None:
    """按供应商名取 (model, 注入env),给标题总结这类轻量辅助调用做兜底。

    名字不区分大小写、允许子串匹配(配置里叫 deepseek / DeepSeek 都能命中);
    传空串 = 匹配任意第一个可用第三方(后台任务没配 DeepSeek、想兜到
    Codex/GPT 代理这类供应商时用);
    未配置 / 缺 key / 是官方端点(官方走订阅不用它兜底)→ None。
    selection_id=True 供稍后重新调用 resolve 的后台任务保留供应商身份。
    """
    want = name.lower()
    entries = _all_web_providers()
    # 先精确后子串:防「deepseek」误命中「deepseek-pro」这种带后缀的贵档;
    # 空串时所有条目等权,取第一条可用
    ordered = sorted(entries.items(), key=lambda kv: kv[0].lower() != want)
    for pname, entry in ordered:
        if want and want not in pname.lower():
            continue
        provider = ActiveProvider(
            name=pname,
            base_url=_entry_field(entry, "base_url", "baseUrl"),
            api_key=_entry_field(entry, "api_key", "apiKey"),
            model=_entry_field(entry, "model"),
            vision=_entry_vision(entry),
        )
        if provider.is_official or not provider.api_key or not provider.model:
            continue
        model = _selection_id(provider) if selection_id else provider.model
        return model, _env_for(provider)
    return None


def has_active_third_party() -> bool:
    """当前是否配置了可用的第三方供应商(带 key)。

    决定 config.py 启动时是否允许不填 CLAUDE_CODE_OAUTH_TOKEN(只有第三方可用时
    才免,否则缺订阅 token 直接起不来)。
    """
    for entry in _all_web_providers().values():
        if _entry_field(entry, "api_key"):
            provider = ActiveProvider(
                name="x",
                base_url=_entry_field(entry, "base_url", "baseUrl"),
                api_key=_entry_field(entry, "api_key", "apiKey"),
                model=_entry_field(entry, "model"),
                vision=_entry_vision(entry),
            )
            if not provider.is_official:
                return True
    return False


def probe_subscription_token(token: str, *, timeout: float = 10) -> tuple[str, str]:
    """探活订阅令牌:发一个 max_tokens=1 的最小请求,看官方认不认。

    返回 (state, detail),state 三态:
      - "ok"      认证通过,官方模型可用
      - "bad"     明确被拒(401/403),令牌失效/被吊销,detail 带服务端原话
      - "unknown" 没结论(网络不通、限流、服务端 5xx),不足以判定令牌坏了

    三态是刻意的:网络抖动跟令牌被吊销必须分开,否则 doctor 一断网就报假 ❌。429 也
    归 unknown——限流说明认证其实已经过了。

    刻意用 stdlib urllib 而不是本模块其余地方的 aiohttp:唯一调用方 doctor 是同步的,
    为一次性探活起个事件循环不划算。

    2026-08-16 加。在此之前 doctor 只判断 token 非空就报 ✅「已配置(走订阅)」,
    从不验活。.env 里的令牌被吊销("OAuth access token has been revoked")后整整五天
    没人发现:官方模型是唯一踩这个令牌的路径,日常对话默认走第三方端点,后台任务在
    core/task_runner.py 里还会自动回落 DeepSeek,失效全程静默。
    """
    import json
    import urllib.error
    import urllib.request

    if not token.strip():
        return "bad", "未配置"
    body = json.dumps(
        {
            "model": PROBE_MODEL,
            "max_tokens": 1,
            "messages": [{"role": "user", "content": "hi"}],
        }
    ).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=body,
        headers={
            "content-type": "application/json",
            "authorization": f"Bearer {token.strip()}",
            "anthropic-version": "2023-06-01",
            "anthropic-beta": "oauth-2025-04-20",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return ("ok", f"HTTP {resp.status}") if resp.status == 200 else (
                "unknown", f"HTTP {resp.status}"
            )
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read()).get("error", {}).get("message", "")
        except Exception:  # noqa: BLE001 —— 拿不到详情就只报状态码
            pass
        suffix = f" · {detail}" if detail else ""
        if e.code in (401, 403):
            return "bad", f"HTTP {e.code}{suffix}"
        return "unknown", f"HTTP {e.code}{suffix}"
    except Exception as e:  # noqa: BLE001 —— 网络层失败一律 unknown,不冤枉令牌
        return "unknown", f"{type(e).__name__}: {e}"


def load_active() -> ActiveProvider | None:
    """返回第一个可用的第三方供应商(历史兼容函数,保留给少数老调用点用)。

    旧语义是"cc-switch 当前激活的供应商";现在没有激活位的概念,改成返回任意一个
    可用的第三方供应商(展示/打码用,不影响实际模型选择)。
    """
    for name, entry in _all_web_providers().items():
        api_key = _entry_field(entry, "api_key", "apiKey")
        base_url = _entry_field(entry, "base_url", "baseUrl")
        model = _entry_field(entry, "model")
        provider = ActiveProvider(
            name=name, base_url=base_url, api_key=api_key, model=model,
            vision=_entry_vision(entry),
        )
        if not provider.is_official and api_key:
            return provider
    return None


def _billing_kind(base_url: str) -> str:
    """按 base_url 的 host 判断是订阅还是按量 API;非已知订阅域名默认按 API。"""
    from urllib.parse import urlsplit

    host = (urlsplit(base_url).hostname or "").lower()
    return "订阅" if host in _SUBSCRIPTION_HOSTS else "API"


def _claude_choice_label(model: str, name: str, label: str = "") -> str:
    match = re.fullmatch(r"claude-(opus|sonnet|fable|haiku)-(\d+)-(\d+)(?:-\d{8})?", model)
    if not label or label == model:
        label = f"{match[1].title()} {match[2]}.{match[3]}" if match else model
    label = re.sub(r"\s*[（(](?:API|订阅)[）)]\s*$", "", label).strip()
    # 仅折叠已知渠道的重复档位后缀，未知供应商保留原名以免混淆。
    brands = {"yesvg": "YesVG", "cheapcoding": "Cheapcoding"}
    for brand, title in brands.items():
        if name.lower() == brand or (match and name.lower() == f"{brand}-{match[1]}"):
            name = title
            break
    return f"{label} · {name}"


def _extra_model_choice(extra: dict, entries: dict[str, dict]) -> tuple[str, str, str] | None:
    upstream = extra.get("id")
    if not upstream:
        return None
    label, group = extra.get("label") or upstream, extra.get("group") or "anthropic"
    provider_name = extra.get("provider")
    if not provider_name:
        return upstream, label, group
    if not isinstance(provider_name, str):
        return None
    found = _provider_entry_by_name(entries, provider_name)
    if found is None or not _entry_field(found[1], "api_key", "apiKey"):
        return None
    name, entry = found
    alias = _claude_alias_parts(upstream)
    if alias and alias[0] == name:
        upstream = alias[1]
    provider = ActiveProvider(
        name, _entry_field(entry, "base_url", "baseUrl"),
        _entry_field(entry, "api_key", "apiKey"), upstream,
    )
    selection = _selection_id(provider)
    if selection != upstream:
        return selection, _claude_choice_label(upstream, name, label), "api"
    if not extra.get("group"):
        kind = _billing_kind(provider.base_url)
        is_codex = "codex" in name.lower() or _entry_field(entry, "mgmt_key")
        group = "codex" if is_codex else ("kimi" if kind == "订阅" else "api")
    return selection, label, group


def model_choice_for_provider(model: str, provider: str) -> tuple[str, str, str] | None:
    return _extra_model_choice({"id": model, "provider": provider}, _all_web_providers())


def _model_display_overrides(entries: dict[str, dict]) -> dict[str, dict]:
    from .gateway import settings_store

    overrides = {}
    for extra in settings_store.list_web_extra_models():
        choice = _extra_model_choice(extra, entries)
        selection = choice[0] if choice else extra["id"]
        overrides[selection] = {**extra, "label": choice[1]} if choice else extra
    return overrides


def _model_order(extra: dict) -> int:
    order = extra.get("order", 1000)
    return order if type(order) is int and abs(order) <= 1_000_000 else 1000


def model_configuration(model: str, default_choices: list[tuple[str, str]]) -> dict:
    """设置页编辑元信息；路由仍由实际供应商决定，不相信手填的分组。"""
    extra = _model_display_overrides(_all_web_providers()).get(model, {})
    found = _provider_entry_for_model(model)
    builtin = model in dict(default_choices) or (
        model in dict(_CODEX_BUILTIN_MODELS) and _codex_proxy_entry(_all_web_providers()) is not None
    )
    route_name = found[0] if found else ""
    bound_name = extra.get("provider")
    window = extra.get("context_window")
    if bound_name and (not isinstance(bound_name, str) or bound_name.casefold() != route_name.casefold()):
        window = None
    return {"provider": route_name, "order": _model_order(extra),
            "builtin": builtin, "config_id": extra.get("id", model),
            "context_window": window, "effort_levels": extra.get("effort_levels")}


def validate_model_provider(model: str, provider: str | None, default_choices: list[tuple[str, str]]) -> str | None:
    """拒绝无效路由，避免新增 GPT 不小心沿用官方 Claude 订阅。"""
    if provider is not None and not isinstance(provider, str):
        return "供应商必须是字符串"
    try:
        current = _provider_entry_for_model(model)
    except ValueError:
        alias = _claude_alias_parts(model)
        if not alias or not provider or alias[0] != provider.strip():
            raise
        current = None
    builtin = model in dict(default_choices) or (
        model in dict(_CODEX_BUILTIN_MODELS) and _codex_proxy_entry(_all_web_providers()) is not None
    )
    fixed_ids = {
        _selection_id(ActiveProvider(name, _entry_field(entry, "base_url", "baseUrl"),
                                    _entry_field(entry, "api_key", "apiKey"), _entry_field(entry, "model")))
        for name, entry in _all_web_providers().items()
    }
    if builtin or model in fixed_ids:
        if provider is not None and provider.strip() != (current[0] if current else ""):
            return "此模型的供应商路由已固定；只能修改名称和排序"
        return None
    if provider is None:
        provider = current[0] if current else ""
    if not provider.strip():
        return None if model.startswith("claude-") else "非 Claude 模型请选择供应商"
    found = _provider_entry_by_name(_all_web_providers(), provider.strip())
    if not found:
        return "供应商不存在"
    name, entry = found
    configured = ActiveProvider(name, _entry_field(entry, "base_url", "baseUrl"),
                                _entry_field(entry, "api_key", "apiKey"), model)
    if configured.is_official or not _env_for(configured):
        return "供应商连接配置不可用"
    if "/" in model and _claude_alias_parts(model) and _claude_alias_parts(model)[0] != name:
        return "模型别名与供应商不匹配"
    return None


def available_models(
    default_choices: list[tuple[str, str]], include_disabled: bool = False,
) -> list[tuple[str, str, str]]:
    """/model 无参时的候选:官方默认档 + 设置页手动加的档位 + 设置页里的各供应商模型。

    default_choices 是代码里写死的官方档(claude-opus/sonnet/haiku),恒列在前。设置页
    可以隐藏任意候选(内置档位、第三方服务商模型或手动补录模型)；include_disabled=True
    时供设置页列出完整名单并恢复已隐藏的模型。
    web_extra_models(设置页手动补录,见 gateway.settings_store)紧随其后——未指定
    provider 时按官方订阅处理;指定 provider 时复用对应第三方的连接配置。
    第三方 Claude 自动生成供应商名/模型的独立选择 ID，标签带供应商名以区分官方。
    第三个元素是分组:anthropic(官方订阅) / kimi(Kimi 订阅) / api(按量计费),
    供 WebUI 模型面板分组展示 + 决定要不要查订阅额度。
    """
    from .gateway import settings_store

    disabled = set(settings_store.list_disabled_models())
    entries = _all_web_providers()
    codex_proxy = _codex_proxy_entry(entries)
    codex_builtin_ids = dict(_CODEX_BUILTIN_MODELS)
    out: list[tuple[str, str, str]] = [
        (mid, label, "anthropic")
        for mid, label in default_choices
        if include_disabled or mid not in disabled
    ]
    seen = {mid for mid, _, _ in out}
    for extra in settings_store.list_web_extra_models():
        # 手动补录过的同名型号不能压过内置定义，否则会丢掉 Codex 分组和代理路由。
        if codex_proxy is not None and extra.get("id") in codex_builtin_ids:
            continue
        choice = _extra_model_choice(extra, entries)
        if choice is None:
            continue
        mid = choice[0]
        if mid in seen or (not include_disabled and mid in disabled):
            continue
        seen.add(mid)
        out.append(choice)
    if codex_proxy is not None:
        for mid, label in _CODEX_BUILTIN_MODELS:
            if mid in seen or (not include_disabled and mid in disabled):
                continue
            seen.add(mid)
            out.append((mid, label, "codex"))
    for name, entry in entries.items():
        if name.lower() in _OFFICIAL_NAMES:
            continue
        upstream = _entry_field(entry, "model")
        base_url = _entry_field(entry, "base_url", "baseUrl")
        provider = ActiveProvider(name, base_url, _entry_field(entry, "api_key", "apiKey"), upstream)
        if provider.is_official:
            continue
        model = _selection_id(provider)
        if (
            not model
            or model in seen
            or (not include_disabled and model in disabled)
            or not _entry_field(entry, "api_key", "apiKey")
        ):
            continue
        seen.add(model)
        base_url = _entry_field(entry, "base_url", "baseUrl")
        kind = _billing_kind(base_url)
        # 配了 mgmt_key 的本地 Codex 代理 → 单独 codex 组(订阅额度可查,前端有圆环),
        # 标签按订阅展示——host 是 127.0.0.1 猜不出计费模式,但 mgmt_key 声明了是订阅上游
        if _entry_field(entry, "mgmt_key"):
            group = "codex"
            kind = "订阅"
        else:
            group = "kimi" if kind == "订阅" else "api"
        label = _claude_choice_label(upstream, name) if model != upstream else f"{model}（{kind}）"
        out.append((model, label, group))
    # 组序 + 组内档位统一排序:当前 GPT-6 系列在前，旧 GPT-5.6 三档留作回退。
    # 6 Sol 已被 6.1 Sol 取代，若运行时仍手动配置则排在当前型号之后。
    _GROUP_ORDER = {"anthropic": 0, "kimi": 1, "codex": 2, "api": 3}
    _GPT_TIERS = {
        "gpt-6-astra": 0,
        "gpt-6.1-sol": 1,
        "gpt-6.1-terra": 2,
        "gpt-6-luna": 3,
        "gpt-6-sol": 4,
        "gpt-5.6-sol": 10,
        "gpt-5.6-terra": 11,
        "gpt-5.6-luna": 12,
    }

    extras = _model_display_overrides(entries)
    # 内置条目只锁路由和分组；用户配置的显示名与顺序仍需热生效。
    out = [(mid, extras.get(mid, {}).get("label") or label, group) for mid, label, group in out]
    out.sort(
        key=lambda item: (
            _GROUP_ORDER.get(item[2], 9),
            _model_order(extras.get(item[0], {})),
            _GPT_TIERS.get(item[0].lower(), 99) if item[2] == "codex" else 0,
        )
    )
    return out


def normalize_model_text(text: str) -> str:
    """自然语言里的模型名归一化:小写、去掉空白与 .-_/· 等常见分隔符。

    "claude opus 4.6" / "Opus-4.6" / "opus4.6" 归一后都是 "claudeopus46",
    供 switch_model 这类自然语言入口与候选模型 id 做全等/包含匹配。
    纯文本工具,不做语义判断;空输入返回空串。
    """
    import re

    return re.sub(r"[\s\-_./·（）()]+", "", (text or "").strip().lower())


def match_models_by_text(
    text: str, candidates: list[tuple[str, str, str]]
) -> list[tuple[str, str, str]]:
    """按用户口语在候选模型里找命中的 (id, label, group),保持候选原顺序。

    text 是用户原话/别名(如 "opus 4.6"、"kimi k3"、"deepseek"),candidates 形如
    available_models() 的返回值。规则:输入归一化后与某候选 id 归一化形式【全等】
    的排最前(用户直接说了规范 id 的场景);其余按"候选归一化串包含输入归一化串"
    过滤(唯一子串也算命中),零命中返回 []。歧义(多个候选都包含)不在这里消解,
    由调用方把列表交回给用户澄清——绝不擅自替用户猜。
    """
    want = normalize_model_text(text)
    if not want:
        return []
    normed = [
        (mid, label, group, normalize_model_text(mid))
        for mid, label, group in candidates
    ]
    exact = [c[:3] for c in normed if c[3] == want]
    if exact:
        return exact
    return [c[:3] for c in normed if want in c[3]]


def canonical_model_choice(
    actual: str, candidates: list[tuple[str, str, str]], preferred: str = ""
) -> str:
    """把实际执行模型名映射回可选择的规范 ID；不能唯一对应时原样返回。

    SDK 回报的模型名可能和模型面板的选择 ID 写法不同：官方模型带日期后缀
    (claude-haiku-4-5-20251001)，第三方供应商的选择 ID 是「供应商/上游模型」。
    回执里的 model 要能再填回 create_task/continue_task 的 model 参数。
    preferred 是执行时选定的模型 ID：多个候选对应同一上游模型时优先它，避免把
    第三方路由错报成官方订阅。
    """
    actual = (actual or "").strip()
    if not actual:
        return ""
    want = normalize_model_text(actual)
    low = actual.lower()
    low_upstream = low.rsplit("/", 1)[-1]

    def matches(mid: str) -> bool:
        mid_low = mid.lower()
        upstream = mid_low.rsplit("/", 1)[-1]
        if normalize_model_text(mid) == want or normalize_model_text(upstream) == want:
            return True
        if low.startswith(mid_low + "-") or mid_low.startswith(low + "-"):
            return True
        return (
            low_upstream.startswith(upstream + "-")
            or (len(low_upstream) >= 5 and upstream.startswith(low_upstream + "-"))
        )

    hits = [mid for mid, _, _ in candidates if matches(mid)]
    if len(hits) == 1:
        return hits[0]
    if preferred:
        pref = normalize_model_text(preferred)
        narrowed = [mid for mid in hits if normalize_model_text(mid) == pref]
        if len(narrowed) == 1:
            return narrowed[0]
    return actual


def lookup_provider_by_model(model: str) -> dict | None:
    """按模型名查供应商配置;额外模型会返回其复用服务商的连接信息。"""
    found = _provider_entry_for_model(model)
    if found is None:
        return None
    _, entry = found
    return dict(entry)


def is_subscription_host(base_url: str) -> bool:
    """base_url 的 host 是否属于已知订阅套餐供应商(如 Kimi Coding)。"""
    from urllib.parse import urlsplit

    host = (urlsplit(base_url).hostname or "").lower()
    return host in _SUBSCRIPTION_HOSTS


def subscription_api_key_for_model(model: str) -> str | None:
    """model 对应的供应商若是已知订阅套餐(如 Kimi Coding)主机,返回其 api_key
    (可能是空串,表示配置了但没填 key);不是订阅供应商(未配置/按量计费 API)返回 None。
    """
    entry = lookup_provider_by_model(model)
    if entry is None:
        return None
    base_url = _entry_field(entry, "base_url", "baseUrl")
    if not base_url or not is_subscription_host(base_url):
        return None
    return _entry_field(entry, "api_key", "apiKey")


def codex_mgmt_for_model(model: str) -> tuple[str, str] | None:
    """model 对应的供应商若是本地 Codex OAuth 代理(条目配了 mgmt_key),返回
    (mgmt_key, base_url);否则 None。

    只认 127.0.0.1/localhost 的 base_url——mgmt_key 是本地代理的管理钥匙,
    绝不发给任意远程端点。
    """
    entry = lookup_provider_by_model(model)
    if entry is None:
        return None
    base_url = _entry_field(entry, "base_url", "baseUrl")
    mgmt_key = _entry_field(entry, "mgmt_key")
    if not base_url or not mgmt_key:
        return None
    from urllib.parse import urlsplit

    host = (urlsplit(base_url).hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        return None
    return mgmt_key, base_url.rstrip("/")


# Claude Code SDK 支持的完整档位。DeepSeek / Kimi 等 Anthropic-compatible 端点
# 当前只确认兼容 high/max；不能因为本地 GPT 代理支持五档就盲目把未知参数传过去。
# 显示名与档位 id 一致(英文),与 GPT 侧档位命名对齐。
_FULL_EFFORT_CHOICES: tuple[tuple[str, str], ...] = (
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
    ("xhigh", "xhigh"),
    ("max", "max"),
)
_COMPAT_EFFORT_CHOICES: tuple[tuple[str, str], ...] = (
    ("high", "high"),
    ("max", "max"),
)
# DeepSeek 官方端点支持完整六档(low/medium/high/xhigh/ultra/max,2026-09-11 实测
# 其 output_config.effort 的报错白名单),外加一个"关闭思考"开关。
# ⚠️ 其中两个档位 CLI 的 --effort 发不出去:ultra 不在 CLI 的白名单里(会警告后回退),
# "off" 更不是 effort 而是开关——这两个改由 core/agent.py 走请求体注入,见那里的注释。
# 关掉思考的附带价值:思考模式下 temperature 会被服务端静默忽略,关了才真正生效。
# 显示名用中文「关闭」,和英文的深度档位并排时一眼能看出它是开关而不是一档深度。
_DEEPSEEK_EFFORT_CHOICES: tuple[tuple[str, str], ...] = (
    ("off", "关闭"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
    ("xhigh", "xhigh"),
    ("ultra", "ultra"),
    ("max", "max"),
)
# 走不了 --effort、只能靠请求体注入的档位 → 要并入请求体的 JSON。
# off:CLI 对第三方模型压根不发 thinking(SDK 的 thinking 选项被丢弃),
#     而同端点上只有 thinking:{"type":"disabled"} 真能关掉思考;
# ultra:CLI 不认这个值(会警告后回退默认档),只能自己往请求体里塞。
_EXTRA_BODY_EFFORTS: dict[str, str] = {
    "off": '{"thinking": {"type": "disabled"}}',
    "ultra": '{"output_config": {"effort": "ultra"}}',
}


def _is_deepseek_endpoint(provider: ActiveProvider) -> bool:
    """是否 DeepSeek 官方端点。按 base_url 主机名判定——供应商名是用户可改的,不算数。"""
    from urllib.parse import urlsplit

    host = (urlsplit(provider.base_url).hostname or "").lower()
    return host == "deepseek.com" or host.endswith(".deepseek.com")


def effort_choices_for_model(model: str) -> tuple[tuple[str, str], ...]:
    """返回模型实际可在 Web 端选择的思考深度(id, 显示名)。

    官方 Claude 与本地 Codex/GPT 代理走 Claude Code 的完整五档。普通第三方
    Anthropic-compatible 端点则保守沿用已经验证的 high/max，避免 Kimi 等服务商
    收到其未声明支持的 low/medium/xhigh 参数；只有实测过的 DeepSeek 官方端点
    才多给一档「关闭」。
    """
    from .gateway import settings_store

    extra = _model_display_overrides(_all_web_providers()).get(model, {})
    levels = extra.get("effort_levels")
    if isinstance(levels, list) and all(isinstance(level, str) and level in settings_store._WEB_EFFORTS for level in levels):
        return tuple((level, "关闭" if level == "off" else level) for level in levels)
    provider = _provider_for_model(model)
    if (
        provider is None
        or provider.is_official
        or model.lower().startswith("gpt-")
        or codex_mgmt_for_model(model) is not None
    ):
        return _FULL_EFFORT_CHOICES
    if _is_deepseek_endpoint(provider):
        return _DEEPSEEK_EFFORT_CHOICES
    return _COMPAT_EFFORT_CHOICES


def extra_body_for_effort(effort: str) -> str:
    """返回要塞进 CLAUDE_CODE_EXTRA_BODY 的 JSON 串;空串=该档位走 effort 参数就行。"""
    return _EXTRA_BODY_EFFORTS.get(effort, "")


def supports_verbosity(resolved_model: str) -> bool:
    # 老 GPT 和开源 GPT-OSS 没有这个参数，不能仅按 gpt- 前缀开启。
    return re.match(r"^gpt-[56](?:[.-]|$)", resolved_model.lower()) is not None


def verbosity_choices_for_model(model: str) -> tuple[tuple[str, str], ...]:
    resolved_model, _ = resolve(model, model)
    if not supports_verbosity(resolved_model):
        return ()
    return (("", "模型默认"), ("low", "低"), ("medium", "中"), ("high", "高"))


def verbosity_state(model: str) -> dict:
    from .gateway import settings_store

    return {"levels": verbosity_choices_for_model(model),
            "value": settings_store.get_web_verbosity(model)}


def summary_choices_for_model(model: str) -> tuple[tuple[str, str], ...]:
    if not verbosity_choices_for_model(model):
        return ()
    return (("", "模型默认"), ("auto", "自动"), ("concise", "简短"),
            ("detailed", "详细"), ("none", "关闭"))


def summary_state(model: str) -> dict:
    from .gateway import settings_store

    return {"levels": summary_choices_for_model(model),
            "value": settings_store.get_web_summary(model)}


def supports_priority_tier(model: str) -> bool:
    # 只开放已验证的本地 Codex 代理；同名 GPT 经远程中转不代表支持此参数。
    if codex_mgmt_for_model(model) is None:
        return False
    resolved_model, _ = resolve(model, model)
    return supports_verbosity(resolved_model)


def priority_state(model: str) -> dict:
    from .gateway import settings_store

    supported = supports_priority_tier(model)
    return {"supported": supported,
            "value": settings_store.get_web_service_tier(model) if supported else ""}


def extra_body_for_model(
    resolved_model: str, effort: str, verbosity: str, summary: str = "",
    service_tier: str = "", *, selection_model: str = "",
) -> str:
    import json

    body = json.loads(extra_body_for_effort(effort) or "{}")
    if supports_verbosity(resolved_model) and verbosity in ("low", "medium", "high"):
        body["text"] = {"verbosity": verbosity}
    if supports_verbosity(resolved_model) and summary in ("auto", "concise", "detailed", "none"):
        # null 是给兼容代理的显式关闭标记；代理转发到 OpenAI 时须移除 summary 字段。
        body["reasoning"] = {"summary": None if summary == "none" else summary}
    if service_tier == "priority" and supports_priority_tier(selection_model or resolved_model):
        body["service_tier"] = "priority"
    return json.dumps(body) if body else ""


def effort_levels_for_model(model: str) -> tuple[str, ...]:
    """只返回可用档位 id，供运行时校验已持久化的选择。"""
    return tuple(level for level, _ in effort_choices_for_model(model))


def select_codex_oauth_credentials(files: list) -> list[dict]:
    """从代理 auth-files 列表中筛选已启用的 Codex OAuth 凭据。"""
    if not isinstance(files, list):
        return []
    return [
        f for f in files
        if isinstance(f, dict)
        and f.get("account_type") == "oauth"
        and isinstance(f.get("auth_index"), str) and f["auth_index"]
        and not f.get("disabled")
        and str(f.get("provider") or f.get("type") or "").lower() == "codex"
    ]


def codex_quota_available(body: dict | None) -> bool:
    """自愈只接受上游明确确认可用，不把未知或额外限流当成额度恢复。"""
    if not isinstance(body, dict):
        return False
    additional = body.get("additional_rate_limits")
    if additional is None:
        additional = []
    if not isinstance(additional, list) or any(not isinstance(item, dict) for item in additional):
        return False
    for limit in [body.get("rate_limit"), *(item.get("rate_limit") for item in additional)]:
        if not isinstance(limit, dict) or limit.get("allowed") is not True or limit.get("limit_reached") is not False:
            return False
    return True


def codex_wham_request(cred: dict) -> dict:
    """构造经代理 /v0/management/api-call 查询 ChatGPT wham/usage 的请求体。"""
    header = {
        "Authorization": "Bearer $TOKEN$",
        "Content-Type": "application/json",
        # 带完整浏览器 UA 才能过 Cloudflare 挑战
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/110.0.0.0 Safari/537.36",
    }
    id_token = cred.get("id_token")
    account_id = id_token.get("chatgpt_account_id") if isinstance(id_token, dict) else None
    if isinstance(account_id, str) and account_id:
        header["Chatgpt-Account-Id"] = account_id
    return {
        "authIndex": cred["auth_index"],
        "method": "GET",
        "url": "https://chatgpt.com/backend-api/wham/usage",
        "header": header,
    }


async def codex_usage(mgmt_key: str, base_url: str) -> dict:
    """查本地 Codex OAuth 代理背后的 GPT 订阅额度。

    链路:代理 Management API 的 auth-files 拿账号(auth_index + chatgpt_account_id),
    再经 api-call 把请求转发到 chatgpt.com/backend-api/wham/usage(代理持有的
    登录会话自带 Cloudflare 通行能力,直接 curl 会被挑战页拦)。Authorization 头
    用 $TOKEN$ 占位符,代理自动替换成账号的真实 token。

    返回统一成现有 five_hour 结构(utilization 0-1 / resets_at 秒级 unix),
    resetLabel/圆环前端零改动;plan_type/credits 放顶层给 tooltip 用。
    """
    import aiohttp

    async with aiohttp.ClientSession() as session:
        # 1) auth-files:拿第一个已启用的 oauth 账号(auth_index + account_id)
        async with session.get(
            f"{base_url}/v0/management/auth-files",
            headers={"X-Management-Key": mgmt_key},
            timeout=aiohttp.ClientTimeout(total=10),
            allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                return {"provider": "codex", "error": f"auth-files HTTP {resp.status}"}
            files = (await resp.json()).get("files", [])
        creds = select_codex_oauth_credentials(files)
        if not creds:
            return {"provider": "codex", "error": "代理里没有可用的 Codex oauth 账号"}
        # 2) api-call 转发 wham/usage
        async with session.post(
            f"{base_url}/v0/management/api-call",
            headers={"X-Management-Key": mgmt_key},
            json=codex_wham_request(creds[0]),
            timeout=aiohttp.ClientTimeout(total=15),
            allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                return {"provider": "codex", "error": f"api-call HTTP {resp.status}"}
            data = await resp.json()
        status = data.get("status_code")
        if status != 200:
            return {"provider": "codex", "error": f"wham/usage HTTP {status}"}
        body = data.get("body") or {}
        # api-call 的 body 有时是 JSON 字符串而非对象(aiohttp 与 curl 表现不同),统一转对象
        if isinstance(body, str):
            import json as _json

            try:
                body = _json.loads(body)
            except Exception:
                return {"provider": "codex", "error": f"wham/usage body 解析失败: {body[:200]}"}

    rl = body.get("rate_limit") or {}
    primary = rl.get("primary_window") or {}
    used_pct = float(primary.get("used_percent") or 0)
    reached = bool(rl.get("limit_reached"))
    if codex_quota_available(body):
        from .core import proxy_health

        proxy_health.maybe_heal_codex_usage(base_url, creds)
    five_hour = {
        "utilization": min(1.0, used_pct / 100),
        "resets_at": primary.get("reset_at"),
        "status": "rejected" if reached else "allowed",
    }
    return {
        "provider": "codex",
        "plan_type": body.get("plan_type"),
        "credits": body.get("credits") or {},
        "limits": {"five_hour": five_hour},
    }


async def kimi_usage(api_key: str) -> dict:
    """调 Kimi Code 订阅的用量查询 API,返回 {"provider":"kimi","limits":{"five_hour":{...}}}。"""
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with session.get(
            "https://api.kimi.com/coding/v1/usages",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                txt = await resp.text()
                return {"provider": "kimi", "error": f"HTTP {resp.status}: {txt[:200]}"}
            data = await resp.json()

    # Kimi 返回:usage 是本月累计(前端用量面板暂不展示),limits 是各窗口明细(含 5h)
    five_hour = {}
    limits_raw = data.get("limits", [])
    for lim in limits_raw:
        if lim.get("window", {}).get("duration") == 300:
            detail = lim.get("detail", {})
            limit = int(detail.get("limit", 0) or 0)
            used = int(detail.get("used", 0) or 0)
            remaining = max(0, limit - used)
            pct = 0.0
            if limit > 0:
                pct = min(1.0, used / limit)
            five_hour = {
                "status": "rejected" if remaining <= 0 else "allowed_warning" if pct >= 0.8 else "allowed",
                "utilization": pct,
                "resets_at": detail.get("resetTime", ""),
                "limit": limit,
                "remaining": remaining,
            }
            break

    return {
        "provider": "kimi",
        "limits": {"five_hour": five_hour},
    }


# ─── 用量查询(/api/usage 的数据源)─────────────────────────────────────
async def usage_for_model(model: str | None) -> tuple[dict, int]:
    """按模型查订阅配额,返回 (payload, http_status);Web 层只做 json_response。

    Claude 订阅:SDK 流式回复的 RateLimitEvent 缓存(官方精确值),utilization 缺失
    时合并本地日志估算兜底,确保始终有具体百分比。Kimi 订阅:主动调
    api.kimi.com/coding/v1/usages。Codex OAuth 代理(本地,GPT 订阅):经代理
    management api-call 转发 chatgpt.com/backend-api/wham/usage。
    API 按量计费(DeepSeek 等):{"provider":"api","type":"api"}。
    """
    from . import config

    model = (model or "").strip()
    if not model:
        model = config.MODEL

    # Kimi 订阅(api.kimi.com);web_providers 条目的 snake_case/camelCase 归一化
    # 已在 subscription_api_key_for_model 内做完,这里拿到的就是规整好的 api_key。
    api_key = subscription_api_key_for_model(model)
    if api_key is not None:
        if api_key:
            try:
                return await kimi_usage(api_key), 200
            except Exception as ex:
                return {"provider": "kimi", "error": str(ex)}, 502
        return {"provider": "kimi", "type": "api"}, 200

    # Codex OAuth 代理(本地,GPT 订阅):经代理 management api 转发查额度
    mgmt = codex_mgmt_for_model(model)
    if mgmt is not None:
        try:
            return await codex_usage(*mgmt), 200
        except Exception as ex:
            return {"provider": "codex", "error": str(ex)}, 502

    # Claude 官方订阅:优先用 SDK 缓存的 RateLimitEvent(官方精确值),
    # 若 utilization 缺失则合并本地日志估算值作兜底。
    p_entry = lookup_provider_by_model(model)
    if not p_entry or p_entry.get("name", "").lower() in _OFFICIAL_NAMES:
        # 懒加载:core.agent 依赖本模块,顶层 import 会成环
        from .core.agent import get_rate_limits
        from .gateway.adapters.usage_local import get_local_claude_usage

        official = get_rate_limits()
        local = await get_local_claude_usage()

        five_off = (official.get("five_hour") or {}) if isinstance(official, dict) else {}
        five_loc = (local.get("limits", {}).get("five_hour") or {}) if local else {}

        # 官方有利用率就用官方的;否则退回本地估算,但要明确标注来源
        source = "official"
        if five_off.get("utilization") is not None:
            merged = dict(five_off)
        elif local:
            merged = dict(five_loc)
            source = "local_estimate"
        else:
            merged = dict(five_off)

        # resets_at 两边可能都有,取官方优先
        if not merged.get("resets_at") and five_off.get("resets_at"):
            merged["resets_at"] = five_off["resets_at"]
        if not merged.get("resets_at") and five_loc.get("resets_at"):
            merged["resets_at"] = five_loc["resets_at"]

        # 7d 窗口同样合并
        seven_off = (official.get("seven_day") or {}) if isinstance(official, dict) else {}
        seven_loc = (local.get("limits", {}).get("seven_day") or {}) if local else {}
        if seven_off.get("utilization") is not None:
            merged_seven = dict(seven_off)
            seven_source = "official"
        elif local:
            merged_seven = dict(seven_loc)
            seven_source = "local_estimate"
        else:
            merged_seven = dict(seven_off)
            seven_source = None

        payload: dict = {
            "provider": "claude",
            "source": source,
            "limits": {"five_hour": merged, "seven_day": merged_seven},
        }
        if local:
            # 本地估算详情给前端 hover 卡片用
            payload["local"] = local.get("local")
            payload["forecast"] = local.get("forecast")
            payload["pace"] = local.get("pace")
            payload["local_history"] = local.get("local_history")
            payload["confidence"] = local.get("confidence")

        # 标注 7d 数据来源(如果存在)
        if merged_seven:
            merged_seven["source"] = seven_source
        merged["source"] = source

        return payload, 200

    # 其他(DeepSeek/Moonshot API 等):按量计费,无配额
    return {"provider": "api", "type": "api"}, 200


async def sidecar_chat(prompt: str, *, timeout: float = 30) -> str | None:
    """轻量一次性纯文本补全:没有工具、没有系统提示包,不是完整 Agent 会话,只是
    "把一段文字丢给已配置的 DeepSeek 拿一句总结/润色"这类场景用(如 cron 脚本
    任务模式的结果总结,见 cron/scheduler.py)——一次完整 Agent 会话哪怕文本很短
    也要重付系统提示+工具定义的打包成本,这种场景不值得。

    走 DeepSeek 原生 OpenAI 兼容端点(跟 memory/people_profiles.py._chat_json
    同一账号同一 key,只是这里不要求 JSON 输出)。没配置 DeepSeek 或调用失败都
    返回 None,调用方自己决定怎么兜底(通常是回退到原始文本,不阻塞主流程)。
    """
    fallback = sidecar_env("deepseek")
    if fallback is None:
        return None
    _, env = fallback
    api_key = env.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return None

    import aiohttp

    from . import config

    payload = {
        "model": config.PEOPLE_PROFILES_MODEL,
        "temperature": 0.3,
        # 显式关思考:开着的话 temperature 会被服务端静默忽略(见 config.py 注释)
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": prompt}],
    }
    url = f"{config.PEOPLE_PROFILES_BASE_URL}/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as sess:
            async with sess.post(url, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    return None
                body = await resp.json()
        text = (body["choices"][0]["message"]["content"] or "").strip()
        return text or None
    except (aiohttp.ClientError, TimeoutError, KeyError, IndexError, ValueError):
        return None
