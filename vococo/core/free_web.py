"""自研聊天的无登录公开网页读取与搜索。"""
import asyncio
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .. import config

_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
_MAX_BYTES = 512 * 1024
_REDIRECTS = {301, 302, 303, 307, 308}


class WebError(ValueError):
    pass


def search_available() -> bool:
    return bool(config.BRAVE_SEARCH_KEY)


def public_url(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 1600 or re.search(r"[\s\\\x00-\x1f\x7f]", raw):
        raise WebError("网址格式无效。")
    try:
        url = urlsplit(raw)
        host = (url.hostname or "").encode("idna").decode().rstrip(".")
        port = url.port
    except (ValueError, UnicodeError):
        raise WebError("网址格式无效。") from None
    if (url.scheme != "https" or port not in (None, 443) or url.username is not None or url.password is not None
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host)
            or host.endswith((".local", ".localhost", ".internal", ".onion")) or url.query):
        raise WebError("只读取不带凭据和查询参数的公开 HTTPS 地址。")
    return urlunsplit(("https", host, url.path or "/", url.query, ""))


async def _resolve_public(host: str) -> str:
    records = await asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET, type=socket.SOCK_STREAM)
    addresses = [ipaddress.IPv4Address(record[4][0]) for record in records]
    if not addresses or any(not addr.is_global or addr.is_multicast or addr.is_reserved for addr in addresses):
        raise WebError("该域名没有安全可用的公网地址。")
    return str(addresses[0])


async def _bounded_body(response: httpx.Response) -> bytes:
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise WebError("网页返回了不可用的编码。")
    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(body) + len(chunk) > _MAX_BYTES:
            raise WebError("网页内容超出读取上限。")
        body.extend(chunk)
    return bytes(body)


async def _request(url: str, *, search_key: str = "", active=None) -> tuple[int, str, bytes]:
    host = urlsplit(url).hostname
    address = await _resolve_public(host)
    if active is not None and not active():
        raise WebError("原轮结束或权限已变，未请求网页。")
    target = urlsplit(url)._replace(netloc=address).geturl()
    headers = {"Host": host, "Accept-Encoding": "identity",
               "Accept": "application/json" if search_key else "text/html, text/plain"}
    if search_key:
        headers["X-Subscription-Token"] = search_key
    # DNS 地址和本次连接绑定；证书与 SNI 仍按原域名核验，每次连接独立。
    async with httpx.AsyncClient(timeout=6, follow_redirects=False, trust_env=False) as client:
        async with client.stream("GET", target, headers=headers, extensions={"sni_hostname": host}) as response:
            if response.status_code in _REDIRECTS:
                return response.status_code, response.headers.get("Location", ""), b""
            if response.status_code != 200:
                raise WebError(f"公开服务返回 HTTP {response.status_code}，未取得内容。")
            media = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if media not in ({"application/json"} if search_key else {"text/html", "text/plain"}):
                raise WebError("该地址没有返回可读的文本。")
            return 200, media, await _bounded_body(response)


class _Text(HTMLParser):
    _HIDDEN = {"script", "style", "template", "noscript", "svg", "head", "iframe", "nav", "footer", "form"}
    _BLOCK = {"p", "h1", "h2", "h3", "article", "section", "div", "li", "br", "td", "tr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = []

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self.skip.append(tag)
        elif not self.skip and tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.skip and tag == self.skip[-1]:
            self.skip.pop()
        elif not self.skip and tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _extract(body: bytes, media: str) -> str:
    text = body.decode("utf-8", errors="replace")
    if media == "text/html":
        parser = _Text()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    text = "\n".join(clean for line in text.splitlines() if (clean := " ".join(line.split())))
    if not text:
        raise WebError("没有找到可读正文；不登录、不执行页面脚本。")
    return text[:6500]


async def read(url: str, *, active=None) -> dict:
    try:
        async with asyncio.timeout(12):
            for _ in range(3):
                url = public_url(url)
                status, media, body = await _request(url, active=active)
                if status == 200:
                    return {"url": url, "text": _extract(body, media)}
                if not media:
                    break
                url = urljoin(url, media)
    except (OSError, httpx.HTTPError, TimeoutError):
        raise WebError("公开网页无法读取或已超时。") from None
    raise WebError("网页重定向未完成。")


async def search(query: str, *, active=None) -> list[dict]:
    import json

    key = config.BRAVE_SEARCH_KEY
    if not key:
        raise WebError("未配置公开搜索服务。")
    try:
        url = str(httpx.URL(_SEARCH_URL, params={"q": query, "count": 5}))
        async with asyncio.timeout(10):
            status, _, body = await _request(url, search_key=key, active=active)
        if status != 200:
            raise WebError("公开搜索服务发生重定向，未跟随。")
        rows = json.loads(body).get("web", {}).get("results", [])
        results = []
        for item in rows[:8]:
            try:
                target = public_url(item.get("url"))
            except WebError:
                continue
            results.append({"url": target, "title": str(item.get("title", ""))[:200],
                            "summary": str(item.get("description", ""))[:400]})
        return results[:5]
    except (AttributeError, TypeError, OSError, httpx.HTTPError, TimeoutError, json.JSONDecodeError):
        raise WebError("公开搜索服务未返回可用结果。") from None
