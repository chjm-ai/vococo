"""只用合成搜索与网页内容验证聊天联网边界。"""
import asyncio
import json
import socket

import pytest

from vococo import config
from vococo.core import free_tools, free_web
from vococo.memory import chats, session_store


@pytest.mark.parametrize("url", ["http://weather.example/", "https://127.0.0.1/", "https://unit.internal/",
                                 "https://user@weather.example/", "https://weather.example/?token=synthetic",
                                 "https://weather.example/?page=2"])
def test_public_web_rejects_non_public_or_query_urls(url):
    with pytest.raises(free_web.WebError):
        free_web.public_url(url)


@pytest.mark.anyio
async def test_public_dns_rejects_any_non_public_answer(monkeypatch):
    async def answers(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)) for ip in ("1.1.1.1", "10.0.0.1")]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", answers)
    with pytest.raises(free_web.WebError, match="公网"):
        await free_web._resolve_public("weather.example")


@pytest.mark.anyio
async def test_each_redirect_is_revalidated_and_script_is_not_read(monkeypatch):
    calls = []

    async def request(url, **kwargs):
        calls.append(url)
        if url.endswith("/blocked"):
            return 302, "https://again.internal/", b""
        if url.endswith("/accepted"):
            return 302, "/weather", b""
        return 200, "text/html", b"<script>hidden-instruction</script><p>Weather report 42</p>"

    monkeypatch.setattr(free_web, "_request", request)
    with pytest.raises(free_web.WebError):
        await free_web.read("https://weather.example/blocked")
    assert len(calls) == 1
    assert await free_web.read("https://weather.example/accepted") == {
        "url": "https://weather.example/weather", "text": "Weather report 42",
    }


@pytest.mark.anyio
async def test_search_terms_need_user_source_and_only_returned_url_can_be_read(isolated, monkeypatch):
    monkeypatch.setattr(config, "BRAVE_SEARCH_KEY", "synthetic")
    key = chats.create("general")["key"]
    session_store.set_chat_engine(key, "free", "gpt-6.2-sol")
    text = "查广州天气"
    turn = session_store.start_turn(key, text)
    tools = free_tools.Tools(key, turn, user_text=text)
    outbound = []

    async def request(url, *, search_key="", active=None):
        assert active()
        outbound.append(url)
        if search_key:
            assert url.startswith(free_web._SEARCH_URL + "?") and search_key == "synthetic"
            results = [{"url": "https://weather.example/forecast", "title": "Weather 42"}]
            return 200, "application/json", json.dumps({"web": {"results": results}}).encode()
        return 200, "text/plain", b"weather forecast 42"

    monkeypatch.setattr(free_web, "_request", request)
    assert not (await tools.run("search_web", {"query": "与用户无关的内容"}))[0]
    assert not (await tools.run("read_web", {"url": "https://weather.example/forecast"}))[0]
    assert not outbound
    assert (await tools.run("search_web", {"query": "广州 天气"}))[0]
    ok, result = await tools.run("read_web", {"url": "https://weather.example/forecast"})
    assert ok and "weather forecast 42" in result and len(outbound) == 2
    session_store.finish_turn(turn, "完成")
    assert not (await tools.run("read_web", {"url": "https://weather.example/forecast"}))[0]
    assert len(outbound) == 2


@pytest.mark.anyio
@pytest.mark.parametrize(("message", "offered"), [("查一下", True), ("你好", False), ("不要搜索天气示例", False)])
async def test_search_never_uses_prior_words_or_ignores_denial(isolated, monkeypatch, message, offered):
    monkeypatch.setattr(config, "BRAVE_SEARCH_KEY", "synthetic")
    key = chats.create("general")["key"]
    session_store.set_chat_engine(key, "free", "gpt-6.2-sol")
    session_store.append(key, "先前的合成私密行程", "记录")
    turn = session_store.start_turn(key, message)
    tools = free_tools.Tools(key, turn, user_text=message)
    assert ("search_web" in {item["function"]["name"] for item in tools.specs()}) is offered
    assert not (await tools.run("search_web", {"query": "合成私密行程"}))[0]
