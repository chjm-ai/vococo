"""自研 MCP 的有界 Streamable HTTP JSON 子集；不接受重定向、SSE 或远程会话。"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager

import httpx

from ..gateway import agy_tools

logging.getLogger("httpx").addFilter(agy_tools._UpstreamLogFilter())

_MAX_WIRE = 128 * 1024
_VERSION = "2025-06-18"
_CONTROL_HEADERS = {"host", "connection", "content-length", "transfer-encoding", "mcp-session-id",
                    "mcp-protocol-version", "proxy-authorization", "proxy-connection", "cookie", "cookie2"}


class RemoteError(ValueError):
    pass


def _headers(spec):
    headers = spec.get("headers", {})
    if any(name.casefold() in _CONTROL_HEADERS for name in headers):
        raise RemoteError("unsupported transport headers")
    result = {k: v for k, v in headers.items()
              if k.casefold() not in {"accept", "content-type", "accept-encoding"}}
    result["Accept"] = "application/json, text/event-stream"
    result["Accept-Encoding"] = "identity"
    result["MCP-Protocol-Version"] = _VERSION
    return result


class Client:
    def __init__(self, http, url, active):
        self.http, self.url, self.active = http, url, active
        self.request_id = 0

    async def rpc(self, method: str, params=None, *, notify=False):
        if not self.active():
            raise RemoteError("stale access")
        payload = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            self.request_id += 1
            payload["id"] = self.request_id
        async with self.http.stream("POST", self.url, json=payload) as response:
            if any(name in response.headers for name in ("Mcp-Session-Id", "Set-Cookie", "Set-Cookie2")):
                raise RemoteError("stateful MCP unsupported")
            if notify and response.status_code in (200, 202, 204):
                return None
            if (response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity"
                    or response.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json"):
                raise RemoteError("unexpected response")
            raw = bytearray()
            async for chunk in response.aiter_raw(chunk_size=16384):
                if len(raw) + len(chunk) > _MAX_WIRE:
                    raise RemoteError("response budget exceeded")
                raw.extend(chunk)
        parsed = json.loads(raw)
        if (not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0" or parsed.get("id") != self.request_id
                or "error" in parsed or not isinstance(parsed.get("result"), dict)):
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
                                     trust_env=False, follow_redirects=False, timeout=httpx.Timeout(10)) as http:
            client = Client(http, url, active)
            result = await client.rpc("initialize", {"protocolVersion": _VERSION, "capabilities": {},
                                                      "clientInfo": {"name": "vococo", "version": "1"}})
            if result.get("protocolVersion") != _VERSION or "tools" not in result.get("capabilities", {}):
                raise RemoteError("unsupported MCP negotiation")
            await client.rpc("notifications/initialized", notify=True)
            yield client
    finally:
        agy_tools._private_upstream_io.reset(token)
