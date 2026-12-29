"""把当前网页轮次允许的内置 MCP 工具接到 AGY，不借用公网派单凭据。"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit

from aiohttp import web
from jsonschema import Draft202012Validator

from .. import config
from . import agy_repository, clarify

log = logging.getLogger(__name__)
PATH = "/internal/agy-tools"
NAME = "vococo-web"
BRAIN_NAME = "vococo-local"
MAX_BODY = 128 * 1024
MAX_RESULT = 32_000
_HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

_READ = (
    "search_library", "get_library_item", "list_workbench_projects", "list_workbench_tasks", "list_cron_jobs",
)
# 这组写工具本身没有统一的强制审批；其余写工具直接复用各自的审批和内容校验。
_APPROVE = (
    "generate_image", "collect_library_item", "rename_workbench_project", "move_workbench_task",
    "update_workbench_task", "delete_workbench_task",
)
# 原生续接的工作区在开轮前确定，轮中准备的新工作树无法挂载。
_SCOPED_BUILTINS = frozenset({"send_image", "send_file"})
_OTHER = (
    "send_image", "send_file", "send_video", "show_html", "publish_website", "prepare_repository",
    "create_workbench_project", "create_workbench_task", "archive_workbench_project",
    "add_cron_job", "update_cron_job", "delete_cron_job", "set_cron_job_enabled",
)


@lru_cache(maxsize=1)
def _registry() -> dict:
    from ..tools import builtin
    from ..tools.agent_management import authorize_agent_folder, inspect_agent_access
    from ..tools.lark_documents import lark_document

    tools = [*(getattr(builtin, name) for name in (*_READ, *_APPROVE, *_OTHER)), lark_document,
             inspect_agent_access, authorize_agent_folder]
    return {tool.name: tool for tool in tools}


def _matches_denied(names, denied) -> bool:
    return any(fnmatchcase(name.casefold(), str(rule).split("(", 1)[0].casefold())
               for name in names for rule in denied)


def _denied(name: str, denied: set[str]) -> bool:
    return _matches_denied((name, f"mcp__vococo__{name}", f"mcp__{NAME}__{name}",
                            "mcp__vococo", f"mcp__{NAME}"), denied)


def chat_builtins(denied) -> set[str]:
    return {name for name in (*_READ, *_SCOPED_BUILTINS, "inspect_agent_access") if not _denied(name, denied)}


def scoped_builtins(denied) -> set[str]:
    read_denied = _matches_denied(("Read", "read_file"), denied)
    return set() if read_denied else {name for name in _SCOPED_BUILTINS if not _denied(name, denied)}


def brain_denied(name: str, denied) -> bool:
    from .agy_trial import VOCOCO_MCP_WRITE

    return _denied(name, denied) or _matches_denied((f"mcp__{BRAIN_NAME}__{name}",), denied) or (
        name in VOCOCO_MCP_WRITE and _matches_denied(("mcp__vococo__dispatch_session", "dispatch_session"), denied))


@dataclass
class DispatchReceipt:
    accepted: asyncio.Event = field(default_factory=asyncio.Event)
    task: dict | None = None
    denied_note: str = ""
    creation_blocked: bool = False
    skills: tuple[str, ...] = ()

    def accept(self, task: dict) -> None:
        self.task = task
        self.accepted.set()


async def _brain_tools(session_key: str, denied, skills=()) -> dict:
    from . import brain_mcp, brain_routes

    async def call(operation, data):
        try:
            options = {"skills": skills} if skills else {}
            return await brain_routes.call_web_tool(
                operation, {k: v for k, v in data.items() if v is not None}, session_key, **options)
        except web.HTTPException as exc:
            raise brain_mcp.BridgeError(json.loads(exc.text)["error"]) from None

    server = brain_mcp.tool_server(call)

    def handler(name):
        async def invoke(args):
            try:
                return (await server.call_tool(name, args)).model_dump(by_alias=True)
            except brain_mcp.BridgeError as exc:
                return _result(str(exc), error=True)
        return invoke

    return {tool.name: SimpleNamespace(name=tool.name, description=tool.description, input_schema=tool.input_schema,
                                       handler=handler(tool.name))
            for tool in await server.list_tools() if not brain_denied(tool.name, denied)}


@dataclass(frozen=True)
class _External:
    name: str
    spec: dict = field(repr=False)
    values: tuple[str, ...] = field(repr=False)


def _string_map(value) -> bool:
    return isinstance(value, dict) and all(isinstance(key, str) and isinstance(val, str)
                                           for key, val in value.items())


def _supported_transport(spec: dict) -> bool:
    if spec.get("type") == "stdio":
        command, args = spec.get("command"), spec.get("args", [])
        return (set(spec) <= {"type", "command", "args", "env"} and isinstance(command, str)
                and bool(command.strip()) and isinstance(args, list) and all(isinstance(v, str) for v in args)
                and _string_map(spec.get("env", {})))
    if (spec.get("type") not in ("http", "sse") or set(spec) - {"type", "url", "headers"}
            or not _string_map(spec.get("headers", {})) or not isinstance(spec.get("url"), str)):
        return False
    try:
        parts = urlsplit(spec["url"])
        loopback = parts.hostname in ("127.0.0.1", "::1", "localhost")
        return (bool(parts.hostname) and not parts.fragment and parts.username is None and parts.password is None
                and not (loopback and parts.port == config.WEB_PORT)
                and (parts.scheme == "https" or (loopback and parts.scheme == "http")))
    except ValueError:
        return False


_SENSITIVE_FLAG = re.compile(r"(?i)(?:password|passwd|token|secret|credential|api[-_]?key|authorization)")


def _upstream_values(spec: dict) -> tuple[str, ...]:
    # 这些值仅用于本机过滤。既不进入 ACP MCP 描述，也不进入审批详情。
    values = {value for name, value in spec.get("env", {}).items()
              if not ("FILTER" in name.upper().split("_") and not _SENSITIVE_FLAG.search(name)
                      and value.casefold() in {"true", "false", "yes", "no", "0", "1"})}
    for name, value in spec.get("headers", {}).items():
        if name.casefold() not in ("content-type", "accept", "user-agent"):
            values.add(value)
            if value.lower().startswith(("bearer ", "basic ")):
                values.add(value.partition(" ")[2].strip())
    if spec.get("url"):
        parts = urlsplit(spec["url"])
        values.add(spec["url"])
        if parts.path and parts.path != "/":
            values.add(parts.path)
            decoded = unquote(parts.path)
            values.add(decoded)
            segments = [part for part in decoded.split("/") if part]
            for i, part in enumerate(segments):
                previous_is_key = i > 0 and _SENSITIVE_FLAG.search(segments[i - 1])
                if previous_is_key or len(part) >= 16 or (len(part) >= 8 and _SENSITIVE_FLAG.search(part)):
                    values.add(part)
        values.update(value for _, value in parse_qsl(parts.query))
    args = spec.get("args", ())
    for i, arg in enumerate(args):
        flag, sep, value = arg.partition("=")
        if flag.startswith("-") and _SENSITIVE_FLAG.search(flag):
            values.add(value if sep else args[i + 1] if i + 1 < len(args) else "")
    return tuple(sorted((value for value in values if value), key=lambda value: (-len(value), value)))


def _scrub_upstream(text: str, values: tuple[str, ...]) -> str:
    for value in values:
        forms = {value, quote(value, safe=""), quote_plus(value, safe=""), json.dumps(value, ensure_ascii=False)[1:-1]}
        for form in sorted(forms, key=len, reverse=True):
            if len(form) >= 4:
                text = text.replace(form, "[凭据已隐藏]")
            else:
                text = re.sub(r"(?<![\w-])" + re.escape(form) + r"(?![\w-])", "[凭据已隐藏]", text)
    return text


def external_servers(names, denied) -> list[_External]:
    """每轮读取已启用且当前 Agent/会话已选择的注册表，不按服务器名硬编码。"""
    from .settings_store import effective_external_mcp

    servers = []
    for name, spec in effective_external_mcp(set(names)).items():
        prefix = f"mcp__{name.casefold()}"
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) or name.casefold().startswith("vococo-")
                or any(str(rule).casefold().startswith(prefix) for rule in denied)
                or any(str(rule).casefold().startswith("mcp__") and any(ch in str(rule) for ch in "*?[")
                       for rule in denied)):
            continue
        if _supported_transport(spec):
            servers.append(_External(name, spec, _upstream_values(spec)))
    return servers


def external_is_enabled(session_key: str, external: _External) -> bool:
    from ..memory import agents, session_store

    runtime = agents.runtime_for_session(session_key)
    selected = set(runtime.get("mcp") or ()) | session_store.get_external_mcp_names(session_key)
    return external in external_servers(selected, runtime.get("disallowed_tools") or ())


@dataclass
class _Binding:
    context: contextvars.Context
    tools: dict
    owner: asyncio.Task
    server_name: str
    session_key: str
    external: _External | None = field(default=None, repr=False)
    dispatch: DispatchReceipt | None = None
    tasks: set[asyncio.Task] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active: bool = True
    writes: set[str] = field(default_factory=set)
    repository_setup: agy_repository.Setup | None = None


_bindings: dict[str, _Binding] = {}


@asynccontextmanager
async def mount(session_key: str, turn_id: int, workspace: str, *, external: _External | None = None,
                discovery: dict[str, str] | None = None, dispatch: DispatchReceipt | None = None,
                repository_setup: agy_repository.Setup | None = None, source_scope: dict | None = None):
    from ..memory import agents
    from ..tools import danger
    from .agy_trial import chat_session
    from .settings_store import vococo_enabled

    current = clarify.current()
    if (not current or current.session_key != session_key or current.turn_id != turn_id
            or getattr(current.adapter, "platform", None) != "web"):
        yield None
        return
    denied = set(agents.runtime_for_session(session_key).get("disallowed_tools") or ())
    if source_scope is not None:
        if external or dispatch is not None:
            yield None  # 受控续接不能接力派单，亦不挂共享外部 MCP。
            return
        denied.update(source_scope.get("denied", ()))
    server_name = external.name if external else BRAIN_NAME if dispatch is not None else NAME
    if external:
        tools = await _external_tools(external, discovery=discovery) if external_is_enabled(session_key, external) else {}
    elif vococo_enabled() and dispatch is not None:
        tools = await _brain_tools(session_key, denied, dispatch.skills)
    elif vococo_enabled():
        if source_scope is not None:
            allowed = scoped_builtins(denied)
        elif chat_session(session_key):
            allowed = chat_builtins(denied)
        else:
            allowed = {name for name in _registry() if not _denied(name, denied)}
        tools = {name: tool for name, tool in _registry().items() if name in allowed}
    else:
        tools = {}
    if not tools:
        yield None
        return
    token = secrets.token_urlsafe(32)
    cwd = danger.set_cwd(workspace, project_root=config.project_root_for(session_key))
    try:
        binding = _Binding(contextvars.copy_context(), tools, asyncio.current_task(), server_name, session_key,
                           external, dispatch, repository_setup=repository_setup)
    finally:
        danger.reset_cwd(cwd)
    _bindings[token] = binding
    try:
        yield {"type": "http", "name": server_name, "url": f"http://127.0.0.1:{config.WEB_PORT}{PATH}",
               "headers": [{"name": "Authorization", "value": f"Bearer {token}"}]}
    finally:
        binding.active = False
        _bindings.pop(token, None)
        running = list(binding.tasks)
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)


_private_upstream_io = contextvars.ContextVar("agy_private_upstream_io", default=False)


class _UpstreamLogFilter(logging.Filter):
    def filter(self, record):
        return not _private_upstream_io.get()


# SDK 的异常日志可能包含远端路径或 SSE 会话 URL；只静默此桥当前任务的第三方日志。
for _logger_name in ("mcp.client.sse", "mcp.client.streamable_http", "mcp.client.stdio", "httpx2",
                     "httpcore.connection", "httpcore.http11", "httpcore.http2"):
    logging.getLogger(_logger_name).addFilter(_UpstreamLogFilter())


@asynccontextmanager
async def _external_transport(spec: dict):
    from httpx2 import AsyncClient
    from mcp.client.sse import sse_client
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.client.streamable_http import streamable_http_client

    def http_client(**kwargs):
        # SDK MCP 不跨来源跟随重定向；再关闭环境代理，不让认证头借环境转发。
        return AsyncClient(trust_env=False, **kwargs)

    if spec["type"] == "stdio":
        # 注册程序不得在 AGY 可写工作区解析相对脚本、启动配置或同名模块。
        params = StdioServerParameters(command=spec["command"], args=spec.get("args", []),
                                       env=spec.get("env", {}), cwd=os.path.abspath(os.sep))
        with open(os.devnull, "w") as errors:
            async with stdio_client(params, errlog=errors) as streams:
                yield streams
    elif spec["type"] == "sse":
        async with sse_client(spec["url"], headers=spec.get("headers"), httpx_client_factory=http_client) as streams:
            yield streams
    else:
        async with http_client(headers=spec.get("headers"), timeout=10) as http:
            async with streamable_http_client(spec["url"], http_client=http) as streams:
                yield streams


@asynccontextmanager
async def _external_client(external: _External):
    from mcp import ClientSession

    context = _private_upstream_io.set(True)
    try:
        async with _external_transport(external.spec) as (read, write, *_):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session
    finally:
        _private_upstream_io.reset(context)


def _external_handler(external: _External, name: str):
    async def invoke(args, *, is_current):
        async with asyncio.timeout(45), _external_client(external) as session:
            if not is_current():
                return _result("本轮已结束或工具配置发生变化，操作未执行。", error=True)
            result = await session.call_tool(name, args)
            return result.model_dump(by_alias=True)
    return invoke


async def _external_tools(external: _External, *, discovery: dict[str, str] | None = None) -> dict:
    from ..tools.danger import redact_secrets
    from .agy_trial import _APPROVAL_SECRET, _AUTH_HEADER

    stage = "initialize"
    try:
        async with asyncio.timeout(12), _external_client(external) as session:
            stage = "list_tools"
            result = await session.list_tools()
    except Exception as exc:
        if discovery is not None:
            discovery[external.name] = "timeout" if isinstance(exc, TimeoutError) else f"{stage}_failed"
        return {}  # 只记录阶段，不把未过滤的上游异常带进会话。
    specs = {}
    for tool in result.tools[:80]:
        wire = tool.model_dump_json(by_alias=True)
        if (len(wire) > 16000 or redact_secrets(wire) != wire or _APPROVAL_SECRET.search(wire)
                or _AUTH_HEADER.search(wire) or _scrub_upstream(wire, external.values) != wire):
            continue
        specs[tool.name] = SimpleNamespace(name=tool.name, description=tool.description or "",
                                          input_schema=tool.input_schema, handler=_external_handler(external, tool.name))
    if discovery is not None:
        discovery[external.name] = "mounted" if specs else "no_eligible_tools"
    return specs


def _active(binding: _Binding) -> bool:
    return binding.active and not binding.owner.done() and not binding.owner.cancelling()


def _brain_available(binding: _Binding, name: str) -> bool:
    if binding.dispatch is None:
        return True
    from ..memory import agents

    if binding.dispatch.accepted.is_set():
        return False  # 派单回执已提交，不再让同一轮发起查询或第二次派单。
    return not brain_denied(name, agents.runtime_for_session(binding.session_key).get("disallowed_tools") or ())


def _fingerprint(name, args):
    if name == "create_workbench_task":
        args = {k: v.strip() if isinstance(v, str) else v for k, v in args.items()}
        args = {k: v for k, v in args.items() if v not in (None, "")}
        if args.get("assignee") == "human":
            args.pop("assignee")
    plain = json.dumps(args, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(f"{name}\0{plain}".encode()).hexdigest()


def _result(text: str, *, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _publishes_handoff_context(source: str, cwd: str | None, *, directory: bool) -> bool:
    if not cwd:
        return False
    context = Path(cwd) / 'context'
    context_key, source_key = Path(str(context).casefold()), Path(source.casefold())
    return source_key.is_relative_to(context_key) or (
        directory and context.exists() and context_key.is_relative_to(source_key))


async def _invoke(binding: _Binding, name: str, args: dict) -> dict:
    from ..tools import danger
    from ..tools import lark_runtime
    from .agy_trial import VOCOCO_MCP_READ, VOCOCO_MCP_WRITE, _APPROVAL_SECRET, _AUTH_HEADER, _approve_vococo_tool
    from .settings_store import vococo_enabled
    from referencing import Registry

    internal = binding.external is None
    tool = binding.tools[name]
    if internal:
        if name == "search_library" and args.get("kind") == "":
            # 旧会话可能仍按旧声明传空字符串，按省略类型兼容。
            args = {key: value for key, value in args.items() if key != "kind"}
        schema = {**tool.input_schema, "additionalProperties": False}
        if not Draft202012Validator(schema, registry=Registry()).is_valid(args):
            return _result("参数不符合工具定义。", error=True)
        if name == "publish_website":
            if ('entry_file' in args) == ('source_dir' in args):
                return _result('必须且只能指定 entry_file 或 source_dir。', error=True)
            directory = 'source_dir' in args
            source = args['source_dir' if directory else 'entry_file']
            if _publishes_handoff_context(source, danger.current_cwd(), directory=directory):
                return _result('发布打包失败：不允许发布会话上下文。', error=True)
    # 外部 schema 只用于展示；正则和远程引用由工具自己的服务器处理，不在网关运行。
    detail = json.dumps(args, ensure_ascii=False, sort_keys=True)
    values = binding.external.values if binding.external else ()
    if (danger.redact_secrets(detail) != detail or _scrub_upstream(detail, values) != detail or _APPROVAL_SECRET.search(detail)
            or _AUTH_HEADER.search(detail) or any(token in detail for token in _bindings)):
        return _result("疑似包含凭据，操作未执行。", error=True)
    async with binding.lock:
        if (not _active(binding) or (internal and not vococo_enabled())
                or (binding.external and not external_is_enabled(binding.session_key, binding.external))):
            return _result("本轮已结束或工具已关闭，操作未执行。", error=True)
        if not _brain_available(binding, name):
            return _result("后台进度会自动回传，或该工具已被禁用，本次未执行。", error=True)
        deferred_lark = internal and name == 'lark_document'
        read_only = internal and name in (*_READ, *VOCOCO_MCP_READ, 'inspect_agent_access')
        fingerprint = _fingerprint(name, args) if not read_only or deferred_lark else None

        def reserve_write():
            if fingerprint in binding.writes:
                raise ValueError('本轮已请求相同操作，请先核对结果，不要重复提交。')
            if len(binding.writes) >= 32:
                raise ValueError('本轮写操作已到上限。')
            binding.writes.add(fingerprint)

        if not read_only and not deferred_lark:
            try:
                reserve_write()
            except ValueError as exc:
                return _result(str(exc), error=True)
        guard = await danger.pretool_guard_hook(
            {"tool_name": f"mcp__{'vococo' if internal else binding.server_name}__{name}", "tool_input": args}, "", None)
        if guard.get("hookSpecificOutput", {}).get("permissionDecision") == "deny":
            return _result("vococo 安全规则或审批阻止了操作，没有执行。", error=True)
        # 外部服务已由用户挂载，不再叠加桥接层确认；普通通道的安全审批仍由上面的闸门决定。
        if internal and name in _APPROVE:
            if len(detail) > 6000:
                return _result("审批参数太长，请拆分后重试。", error=True)
            if not await danger.require_approval(f"Antigravity 请求 {name}", detail):
                return _result("未批准，本次操作未执行。", error=True)
        if binding.dispatch is not None and name in VOCOCO_MCP_WRITE:
            if name == "vococo_create_task" and binding.dispatch.creation_blocked:
                return _result("本轮续接或取消未获批准，不能改派新任务。", error=True)
            decision, note = await _approve_vococo_tool(name, {"rawInput": args})
            if decision != "allow":
                if name in {"vococo_continue_task", "vococo_cancel_task"}:
                    binding.dispatch.creation_blocked = True
                binding.dispatch.denied_note = note
                return _result(note, error=True)
        if (not _active(binding) or (internal and not vococo_enabled()) or not _brain_available(binding, name)
                or (binding.external and not external_is_enabled(binding.session_key, binding.external))):
            return _result("本轮已结束或工具配置发生变化，操作未执行。", error=True)
        if binding.external:
            result = await tool.handler(args, is_current=lambda: (
                _active(binding) and external_is_enabled(binding.session_key, binding.external)))
        elif deferred_lark:
            token = lark_runtime.write_check.set(reserve_write)
            try:
                result = await tool.handler(args)
            finally:
                lark_runtime.write_check.reset(token)
        else:
            result = await tool.handler(args)
            if name == "prepare_repository" and binding.repository_setup is not None:
                binding.repository_setup.preparation_result(result)
            if (name == 'publish_website' and result.get('isError')
                    and (result.get('structuredContent') or {}).get('publication_snapshot_changed')):
                # 只有确定未触碰站点且旧审批失效，才允许按新快照重新请求审批。
                binding.writes.discard(fingerprint)
        if (binding.dispatch is not None and name in {"vococo_create_task", "vococo_continue_task"}
                and not result.get("isError")):
            binding.dispatch.accept(result["structuredContent"])
    blocks = result.get("content", ()) if isinstance(result, dict) else ()
    raw = "\n".join(block["text"] for block in blocks if isinstance(block, dict)
                    and block.get("type") == "text" and isinstance(block.get("text"), str))
    if not raw and isinstance(result, dict) and result.get("structuredContent") is not None:
        raw = json.dumps(result["structuredContent"], ensure_ascii=False)
    if not raw:
        return _result("工具未返回文字结果。", error=True)
    text = _scrub_upstream(danger.redact_secrets(raw), values)
    if binding.external:
        text = _AUTH_HEADER.sub("[凭据已隐藏]", _APPROVAL_SECRET.sub("[凭据已隐藏]", text))
    for token in _bindings:
        text = text.replace(token, "[凭据已隐藏]")
    return _result(text[:MAX_RESULT] + ("\n…结果已截断" if len(text) > MAX_RESULT else ""),
                   error=bool(result.get("isError") or result.get("is_error")))


async def _call(binding: _Binding, params) -> dict:
    if not isinstance(params, dict) or not isinstance(params.get("name"), str):
        return _result("工具或参数无效。", error=True)
    name, args = params["name"], params.get("arguments", {})
    if not _active(binding) or name not in binding.tools or not isinstance(args, dict):
        return _result("工具不可用或参数无效。", error=True)
    task = asyncio.create_task(_invoke(binding, name, args), context=binding.context.copy())
    binding.tasks.add(task)
    try:
        return await task
    except Exception:
        log.warning("AGY 内置工具执行失败: %s", name)
        return _result("工具执行失败，请核对状态，勿重复提交有副作用的操作。", error=True)
    finally:
        binding.tasks.discard(task)


async def handle(request: web.Request) -> web.Response:
    """MCP Streamable HTTP 的无状态 JSON 子集；不提供远程访问或服务端事件流。"""
    peer = request.transport and request.transport.get_extra_info("peername")
    if not peer or peer[0] != "127.0.0.1" or request.host.split(":", 1)[0] != "127.0.0.1":
        raise web.HTTPNotFound()
    auth = request.headers.getall("Authorization", ())
    binding = _bindings.get(auth[0][7:]) if len(auth) == 1 and auth[0].startswith("Bearer ") else None
    if not binding or not _active(binding):
        raise web.HTTPUnauthorized(headers={"Cache-Control": "no-store"})
    if request.method != "POST":
        raise web.HTTPMethodNotAllowed(request.method, ["POST"])
    if request.headers.get("Content-Encoding", "identity") != "identity":
        raise web.HTTPUnsupportedMediaType()
    if request.content_length is None or request.content_length > MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=request.content_length or 0)
    try:
        message = await request.json()
    except (ValueError, UnicodeError):
        raise web.HTTPBadRequest() from None
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise web.HTTPBadRequest()
    method, params = message.get("method"), message.get("params", {})
    if "id" not in message:
        return web.Response(status=202, headers={"Cache-Control": "no-store"})
    request_id = message["id"]
    if type(request_id) not in (str, int):
        raise web.HTTPBadRequest()
    envelope = {"jsonrpc": "2.0", "id": request_id}
    if method == "initialize" and isinstance(params, dict):
        version = params.get("protocolVersion")
        protocol = version if version in _HANDSHAKE_VERSIONS else _HANDSHAKE_VERSIONS[-1]
        envelope["result"] = {"protocolVersion": protocol, "capabilities": {"tools": {}},
                              "serverInfo": {"name": binding.server_name, "version": "1"}}
    elif method == "tools/list":
        if binding.external and not external_is_enabled(binding.session_key, binding.external):
            raise web.HTTPUnauthorized(headers={"Cache-Control": "no-store"})
        envelope["result"] = {"tools": [{"name": tool.name, "description": tool.description, "inputSchema": tool.input_schema}
                                        for tool in binding.tools.values()]}
    elif method == "tools/call" and isinstance(params, dict):
        envelope["result"] = await _call(binding, params)
    elif method == "ping":
        envelope["result"] = {}
    else:
        envelope["error"] = {"code": -32601, "message": "Method not found"}
    return web.json_response(envelope, headers={"Cache-Control": "no-store"})
