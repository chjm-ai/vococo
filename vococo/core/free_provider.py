"""自研引擎的显式路由；模型、凭据来源、协议与实际发送的思考参数一起约束。"""
import json
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .. import config, providers


class ProviderError(ValueError):
    pass


@dataclass(frozen=True)
class RouteProfile:
    provider: str
    source: tuple[str, str, str]
    endpoint: str
    effort: str
    effort_field: str

    def thinking_options(self) -> dict:
        if (self.effort_field, self.effort) == ("thinking", "off"):
            return {"thinking": {"type": "disabled"}}
        if (self.effort_field, self.effort) == ("reasoning_effort", "low"):
            return {"reasoning_effort": "low"}
        raise ProviderError("自研路由的思考参数未接入，未发送请求。")


_DEEPSEEK = RouteProfile("deepseek", ("https", "api.deepseek.com", "/anthropic"),
                         "https://api.deepseek.com/chat/completions", "off", "thinking")
_MOONSHOT = RouteProfile("moonshot", ("https", "api.moonshot.cn", "/anthropic"),
                         "https://api.moonshot.cn/v1/chat/completions", "off", "thinking")
_CODEX_PROXY = RouteProfile("codex_proxy", ("http", "127.0.0.1:8317", ""),
                            "http://127.0.0.1:8317/v1/chat/completions", "low", "reasoning_effort")
_MODEL_PROFILES = {
    "deepseek-flash": _DEEPSEEK,
    "deepseek-v4-flash": _DEEPSEEK,
    "deepseek-v4-pro": _DEEPSEEK,
    "kimi-k3.1-pro": _MOONSHOT,
    **dict.fromkeys(("gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra",
                     "gpt-6-astra", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"), _CODEX_PROXY),
}
_VISION_MODELS = {"gpt-6.2-sol"}
_REPORTED_ALIASES = {"deepseek-v4-flash": frozenset({"deepseek-flash"})}


@dataclass(frozen=True)
class ChatRoute:
    model: str
    api_key: str = field(repr=False)
    profile: RouteProfile
    vision: bool = False

    @property
    def effort(self) -> str:
        return self.profile.effort

    @property
    def url(self) -> str:
        return self.profile.endpoint

    def capabilities(self) -> dict:
        """描述本机请求约束，不用一次路由解析冒充上游实测。"""
        return {"model": self.model, "provider": self.profile.provider, "protocol": "chat_completions_sse",
                "effort": self.effort, "effort_fixed": True, "image_preview": self.vision,
                "pdf_preview": self.vision, "native_audio": False, "native_video": False, "priority_tier": False}

    def body(self, messages: list[dict], tools: list[dict], max_tokens: int) -> dict:
        payload = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "stream": True,
                   "stream_options": {"include_usage": True}, **self.profile.thinking_options()}
        if tools:
            payload["tools"] = tools
        return payload

    def check_reported_model(self, model) -> None:
        if not isinstance(model, str) or (model != self.model and model not in _REPORTED_ALIASES.get(self.model, ())):
            raise ProviderError("上游报告的模型与自研已登记路由不符，已停止本轮。")


def resolve(selection: str) -> ChatRoute | None:
    if not (profile := _MODEL_PROFILES.get(selection)):
        return None
    try:
        model, env = providers.resolve(selection, config.MODEL)
        base = urlsplit(env.get("ANTHROPIC_BASE_URL", ""))
    except ValueError:
        return None
    key = env.get("ANTHROPIC_API_KEY")
    if not key or model != selection or base.query or base.fragment or base.username is not None or base.password is not None:
        return None
    if (base.scheme, base.netloc, base.path.rstrip("/")) != profile.source:
        return None
    return ChatRoute(model, key, profile, vision=model in _VISION_MODELS)


async def events(client, route: ChatRoute, messages: list[dict], tools: list[dict], max_tokens: int):
    payload = route.body(messages, tools, max_tokens)
    reported = None
    async with client.stream("POST", route.url, json=payload,
                             headers={"Authorization": f"Bearer {route.api_key}"}) as response:
        if response.status_code != 200:
            raise ProviderError(f"模型接口返回 HTTP {response.status_code}。")
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            value = line[5:].strip()
            if value == "[DONE]":
                return
            if len(value) > 262_144:
                raise ProviderError("模型返回的单个事件过长。")
            event = json.loads(value)
            if not isinstance(event, dict) or event.get("error"):
                raise ProviderError("模型接口返回异常事件。")
            if (model := event.get("model")) is not None:
                route.check_reported_model(model)
                if reported is not None and reported != model:
                    raise ProviderError("上游在同一次自研请求中报告了不同模型，已停止本轮。")
                reported = model
            yield event
        raise ProviderError("模型回复流提前断开。")
