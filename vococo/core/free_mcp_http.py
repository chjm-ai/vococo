"""自研 MCP 的有界 Streamable HTTP；会话和 SSE 响应须明确审核。"""
from __future__ import annotations

import json
import logging
import re
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from threading import Lock

import httpcore
import httpx

from ..gateway import agy_tools

logging.getLogger("httpx").addFilter(agy_tools._UpstreamLogFilter())

_MAX_WIRE = 128 * 1024
_VERSION = "2025-06-18"
STATELESS = "stateless_json"
SESSION = "session_json"
SESSION_SSE = "session_sse"
PROFILES = (STATELESS, SESSION, SESSION_SSE)
_SESSION_HEADER = "Mcp-Session-Id"
_SESSION_PATTERN = re.compile(r"[A-Za-z0-9._~-]{16,128}")
_SESSION_LIMIT = 8192
_SESSION_QUARANTINE_SECONDS = 3600
_SESSION_LOCK = Lock()
_ASSIGNED_SESSIONS: dict[str, float] = {}
_BEFORE_SEND = ContextVar("vococo_mcp_before_send", default=None)
_CONTROL_HEADERS = {"host", "connection", "content-length", "transfer-encoding", "mcp-session-id",
                    "mcp-protocol-version", "proxy-authorization", "proxy-connection", "cookie", "cookie2",
                    "content-encoding", "expect", "te", "trailer", "upgrade", "last-event-id"}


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


def _single_sse_data(text: str) -> str:
    """只接收一个完整 message；注释为心跳，不解释指令、游标或远程事件。"""
    text = text.removeprefix(chr(0xFEFF)).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines.pop() != "":
        raise RemoteError("unterminated SSE line")
    data: list[str] = []
    event_type = False
    result = None
    for line in lines:
        if line.startswith(":"):
            continue
        if not line:
            if data:
                result = "\n".join(data)
                data.clear()
            if result is None and event_type:
                raise RemoteError("missing SSE message data")
            event_type = False
            continue
        field, separator, value = line.partition(":")
        value = value.removeprefix(" ")
        if separator and field == "data" and result is None:
            data.append(value)
        elif separator and field == "event" and value == "message" and not event_type and result is None:
            event_type = True
        else:
            raise RemoteError("unsupported SSE field or message type")
    if data or event_type or result is None:
        raise RemoteError("incomplete SSE result")
    return result


def _rpc_result(text: str, request_id: int) -> dict:
    parsed = json.loads(text, object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    if (not isinstance(parsed, dict) or parsed.get("jsonrpc") != "2.0" or type(parsed.get("id")) is not int
            or parsed["id"] != request_id or "method" in parsed or "error" in parsed
            or not isinstance(parsed.get("result"), dict)):
        raise RemoteError("invalid RPC result")
    return parsed["result"]


def _response_mime(response) -> str:
    types = response.headers.get_list("content-type")
    if len(types) > 1:
        raise RemoteError("ambiguous response type")
    return types[0].partition(";")[0].strip().lower() if types else ""


def _sse_length(response) -> int | None:
    # 裸 TCP EOF 既可能是正常收尾，也可能是送出第一帧后断流，不能凭它确认写入。
    lengths = response.headers.get_list("content-length")
    encodings = response.headers.get_list("transfer-encoding")
    if not lengths and [item.lower() for item in encodings] == ["chunked"]:
        return None
    if not encodings and len(lengths) == 1 and re.fullmatch(r"[0-9]{1,6}", lengths[0]):
        length = int(lengths[0])
        if length <= _MAX_WIRE:
            return length
    raise RemoteError("SSE response has no supported message length")


async def _read_wire(response, active, expected: int | None = None) -> str:
    raw = bytearray()
    async for chunk in response.aiter_raw(chunk_size=16384):
        if not active() or len(raw) + len(chunk) > _MAX_WIRE:
            raise RemoteError("response access or budget exceeded")
        raw.extend(chunk)
    if not active():
        raise RemoteError("response access changed")
    if expected is not None and expected != len(raw):
        raise RemoteError("incomplete response body")
    return raw.decode("utf-8")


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


def contains_known_session(text: str) -> bool:
    if not _SESSION_PATTERN.search(text):
        return False
    with _SESSION_LOCK:
        return any(value in text for value in _ASSIGNED_SESSIONS)


def _claim_session(value: str):
    # 本机隔离期须覆盖该服务的全部会话寿命；不挤掉仍可能有效的令牌，不写磁盘。
    now = time.monotonic()
    with _SESSION_LOCK:
        while _ASSIGNED_SESSIONS:
            oldest = next(iter(_ASSIGNED_SESSIONS))
            if _ASSIGNED_SESSIONS[oldest] > now:
                break
            del _ASSIGNED_SESSIONS[oldest]
        if value in _ASSIGNED_SESSIONS or len(_ASSIGNED_SESSIONS) >= _SESSION_LIMIT:
            raise RemoteError("remote MCP session is reused or local session limit reached")
        _ASSIGNED_SESSIONS[value] = now + _SESSION_QUARANTINE_SECONDS


class Client:
    def __init__(self, http, url, active, profile):
        self.http, self.url, self.active = http, url, active
        self.profile = profile
        self.request_id = 0
        self._session_id = None

    @property
    def private_values(self) -> tuple[str, ...]:
        return (self._session_id,) if self._session_id else ()

    def _session_from_response(self, response, initialize):
        values = response.headers.get_list(_SESSION_HEADER)
        if self.profile != STATELESS and initialize:
            if len(values) != 1 or not _SESSION_PATTERN.fullmatch(values[0]):
                raise RemoteError("invalid MCP session header")
            _claim_session(values[0])  # 响应体之后即使校验失败，也不能让这个 ID 再被使用。
        if any(name in response.headers for name in ("Set-Cookie", "Set-Cookie2")):
            raise RemoteError("MCP cookies unsupported")
        if self.profile == STATELESS:
            if values:
                raise RemoteError("stateful MCP not audited")
            return None
        if initialize:
            return values[0]
        if values and values != [self._session_id]:
            raise RemoteError("MCP session header changed")
        return None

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
        initialize = payload["method"] == "initialize"
        if self.profile != STATELESS and initialize == bool(self._session_id):
            raise RemoteError("MCP session not in the expected phase")
        headers = {_SESSION_HEADER: self._session_id} if self._session_id else None
        async with self.http.stream("POST", self.url, json=payload, headers=headers) as response:
            session = self._session_from_response(response, initialize)
            mime = _response_mime(response)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise RemoteError("compressed response unsupported")
            if notify:
                if response.status_code in (200, 202, 204) and mime in ("", "application/json"):
                    return None
                raise RemoteError("unsupported notification response")
            sse = mime == "text/event-stream" and self.profile == SESSION_SSE
            if response.status_code != 200 or (mime != "application/json" and not sse):
                raise RemoteError("unexpected response")
            expected = _sse_length(response) if sse else None
            text = await _read_wire(response, self.active, expected)
        result = _rpc_result(_single_sse_data(text) if sse else text, payload["id"])
        if session:
            self._session_id = session
        return result


@asynccontextmanager
async def connect(server, active, *, profile=STATELESS):
    if profile not in PROFILES:
        raise RemoteError("unsupported MCP transport profile")
    url = httpx.URL(server.spec["url"])

    async def recheck(request):
        if request.method != "POST" or request.url != url or not active():
            raise RemoteError("endpoint or access changed")

    token = agy_tools._private_upstream_io.set(True)
    try:
        async with httpx.AsyncClient(headers=_headers(server.spec), event_hooks={"request": [recheck]},
                                     transport=_GuardedTransport(active), trust_env=False, follow_redirects=False,
                                     timeout=httpx.Timeout(10)) as http:
            client = Client(http, url, active, profile)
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
