"""自研引擎的直连路由；不把供应商凭据发送到猜测的目标。"""
from dataclasses import dataclass, field
from urllib.parse import urlsplit
import json

from .. import config, providers


class ProviderError(ValueError):
    pass


@dataclass(frozen=True)
class ChatRoute:
    model: str
    url: str
    api_key: str = field(repr=False)
    effort: str = "off"
    vision: bool = False

    def body(self, messages: list[dict], tools: list[dict], max_tokens: int) -> dict:
        payload = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "stream": True,
                   "stream_options": {"include_usage": True}}
        if self.effort == "off":
            payload["thinking"] = {"type": "disabled"}
        else:
            payload["reasoning_effort"] = self.effort
        if tools:
            payload["tools"] = tools
        return payload


def resolve(selection: str) -> ChatRoute | None:
    if not selection.startswith("gpt-") and selection not in {
        "deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro", "kimi-k3.1-pro",
    }:
        return None
    try:
        model, env = providers.resolve(selection, config.MODEL)
    except ValueError:
        return None
    key = env.get("ANTHROPIC_API_KEY")
    if not key or model != selection:
        return None
    try:
        base = urlsplit(env.get("ANTHROPIC_BASE_URL", ""))
    except ValueError:
        return None
    if base.query or base.fragment or base.username is not None or base.password is not None:
        return None
    source = (base.scheme, base.netloc, base.path.rstrip("/"))
    if model in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"} and source == (
            "https", "api.deepseek.com", "/anthropic"):
        return ChatRoute(model, "https://api.deepseek.com/chat/completions", key)
    if model == "kimi-k3.1-pro" and source == ("https", "api.moonshot.cn", "/anthropic"):
        return ChatRoute(model, "https://api.moonshot.cn/v1/chat/completions", key)
    if model.startswith("gpt-") and source == ("http", "127.0.0.1:8317", ""):
        return ChatRoute(model, "http://127.0.0.1:8317/v1/chat/completions", key, effort="low",
                         vision=model == "gpt-6.2-sol")
    return None


async def events(client, route: ChatRoute, messages: list[dict], tools: list[dict], max_tokens: int):
    payload = route.body(messages, tools, max_tokens)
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
            yield event
        raise ProviderError("模型回复流提前断开。")
