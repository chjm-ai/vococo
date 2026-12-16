"""自研 MCP 的有界 Streamable HTTP JSON 子集；不接受重定向、SSE 或远程会话。"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar

import httpcore
import httpx

from ..gateway import agy_tools

logging.getLogger("httpx").addFilter(agy_tools._UpstreamLogFilter())

_MAX_WIRE = 128 * 1024
_VERSION = "2025-06-18"
_BEFORE_SEND = ContextVar("vococo_mcp_before_send", default=None)
_CONTROL_HEADERS = {"host", "connection", "content-length", "transfer-encoding", "mcp-session-id",
                    "mcp-protocol-version", "proxy-authorization", "proxy-connection", "cookie", "cookie2",
                    "content-encoding", "expect", "te", "trailer", "upgrade"}


class RemoteError(ValueError):
    pass


def endpoint_identity(raw_url: str) -> tuple:
    url = httpx.URL(raw_url)
    return url.scheme, url.host, url.port, url.raw_path.decode("ascii")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise RemoteError("ambiguous JSON result")
        result[key] = value
    return result


def _invalid_constant(_):
    raise RemoteError("invalid JSON number")


def _headers(spec):
    headers = spec.get("headers", {})
    names = {name.casefold() for name in headers}
    if len(names) != len(headers) or names & _CONTROL_HEADERS:
        raise RemoteError("unsupported transport headers")
    result = {k: v for k, v in headers.items()
              if k.casefold() not in {"accept", "content-type", "accept-encoding"}}
    result["Accept"] = "application/json, text/event-stream"
    result["Accept-Encoding"] = "identity"
    result["MCP-Protocol-Version"] = _VERSION
    return result


class _GuardedStream(httpcore.AsyncNetworkStream):
    def __init__(self, stream, active):
        self.stream, self.active = stream, active

    async def read(self, max_bytes, timeout=None):
        return await self.stream.read(max_bytes, timeout=timeout)

    async def write(self, buffer, timeout=None):
        # DNS、连接或 TLS 等待期间仍可撤权；必须在建立连接后的写入边界复验。
        if not self.active():
            raise RemoteError("access changed before send")
        if buffer and (before_send := _BEFORE_SEND.get()) is not None:
            _BEFORE_SEND.set(None)
            before_send()
        await self.stream.write(buffer, timeout=timeout)

    async def aclose(self):
        await self.stream.aclose()

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        stream = await self.stream.start_tls(ssl_context, server_hostname, timeout)
        return _GuardedStream(stream, self.active)

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


class _GuardedBackend(httpcore.AnyIOBackend):
    def __init__(self, active):
        self.active = active

    async def connect_tcp(self, *args, **kwargs):
        return _GuardedStream(await super().connect_tcp(*args, **kwargs), self.active)


class _GuardedTransport(httpx.AsyncHTTPTransport):
    def __init__(self, active):
        # HTTPX 未公开 backend 参数；沿用其适配层，仅替换连接池（现有 httpcore 依赖）。
        self._pool = httpcore.AsyncConnectionPool(ssl_context=httpx.create_ssl_context(trust_env=False),
                                                  max_connections=1, max_keepalive_connections=1,
                                                  retries=0, network_backend=_GuardedBackend(active))


class Client:
    def __init__(self, http, url, active):
        self.http, self.url, self.active = http, url, active
        self.request_id = 0

    async def rpc(self, method: str, params=None, *, notify=False, before_send=None):
        if not self.active() or (before_send is not None and (method != "tools/call" or notify)):
            raise RemoteError("invalid or stale request")
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            self.request_id += 1
            payload["id"] = self.request_id
        token = _BEFORE_SEND.set(before_send)
        try:
            return await self._exchange(payload, notify)
        finally:
            _BEFORE_SEND.reset(token)

    async def _exchange(self, payload, notify):
        async with self.http.stream("POST", self.url, json=payload) as response:
            if any(name in response.headers for name in ("Mcp-Session-Id", "Set-Cookie", "Set-Cookie2")):
                raise RemoteError("stateful MCP unsupported")
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise RemoteError("compressed response unsupported")
            if notify:
                if response.status_code in (200, 202, 204) and mime in ("", "application/json"):
                    return None
                raise RemoteError("unsupported notification response")
            if response.status_code != 200 or mime != "application/json":
                raise RemoteError("unexpected response")
            raw = bytearray()
            async for chunk in response.aiter_raw(chunk_size=16384):
                if len(raw) + len(chunk) > _MAX_WIRE:
                    raise RemoteError("response budget exceeded")
                raw.extend(chunk)
        parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
        if (not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0" or type(parsed.get("id")) is not int
                or parsed["id"] != payload["id"] or "error" in parsed or not isinstance(parsed.get("result"), dict)):
            raise RemoteError("invalid RPC result")
        return parsed["result"]


@asynccontextmanager
async def connect(server, active):
    url = httpx.URL(server.spec["url"])

    async def recheck(request):
        if request.method != "POST" or request.url != url or not active():
            raise RemoteError("endpoint or access changed")

    token = agy_tools._private_upstream_io.set(True)
    try:
        async with httpx.AsyncClient(headers=_headers(server.spec), event_hooks={"request": [recheck]},
                                     transport=_GuardedTransport(active), trust_env=False, follow_redirects=False,
                                     timeout=httpx.Timeout(10)) as http:
            client = Client(http, url, active)
            result = await client.rpc("initialize", {"protocolVersion": _VERSION, "capabilities": {},
                                                      "clientInfo": {"name": "vococo", "version": "1"}})
            capabilities = result.get("capabilities")
            if (result.get("protocolVersion") != _VERSION or not isinstance(capabilities, dict)
                    or not isinstance(capabilities.get("tools"), dict)):
                raise RemoteError("unsupported MCP negotiation")
            await client.rpc("notifications/initialized", notify=True)
            yield client
    finally:
        agy_tools._private_upstream_io.reset(token)
