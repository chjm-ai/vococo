"""仅供本机独立 MCP 前端调用的受限后台任务桥。"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import hmac
import hashlib
import ipaddress
import json
import os
import re
import time

from aiohttp import web

from .. import config
from ..core import task_runner, tasks
from ..memory import agents, projects, session_store
from ..tools import danger

_request_agent_id: ContextVar[str | None] = ContextVar("brain_request_agent_id", default=None)
_web_dispatch_source: ContextVar[str | None] = ContextVar("brain_web_dispatch_source", default=None)
_web_dispatch_skills: ContextVar[tuple[str, ...]] = ContextVar("brain_web_dispatch_skills", default=())


def bridge_agent_id() -> str:
    from ..instance_config import text

    snapshot = _request_agent_id.get()
    if snapshot is not None:
        return snapshot
    agent_id = os.environ.get("VOCOCO_BRAIN_AGENT_ID")
    if agent_id is None:
        agent_id = text("brain", "agent_id")
    if not agents.valid_id(agent_id):
        raise ValueError("未配置有效的 brain.agent_id，任务桥已停用")
    return agent_id

_BLOCKED = (
    "delegate_to_agent", "dispatch_task", "dispatch_session", "run_subagent", "add_cron_job",
    "update_cron_job", "delete_cron_job", "set_cron_job_enabled", "list_cron_jobs", "suggest_automation",
    "add_mcp_server", "remove_mcp_server", "set_external_mcp", "switch_model",
    "restart_self", "update_agent", "create_agent", "delete_agent", "set_permission",
    "recall_past",
)
DENIED = ["Agent", "Task", "SendMessage", "CronCreate", "CronDelete", "CronList", "EnterWorktree", "ExitWorktree",
          *[f"mcp__vococo__{name}" for name in _BLOCKED]]
_FIELDS = {
    "create_task": ({"title", "prompt", "idempotency_key"}, {"model"}),
    "get_task": ({"id"}, {"offset", "length"}),
    "cancel_task": ({"id"}, set()),
    "continue_task": ({"id", "instruction", "idempotency_key"}, {"agent_id", "model"}),
    "list_agents": (set(), {"offset", "limit", "query"}),
    "list_sessions": (set(), {"agent_id", "all_agents", "offset", "limit", "query"}),
    "read_session": ({"key"}, {"agent_id", "before_id", "turn_id", "offset", "length"}),
    "search_history": ({"query"}, {"agent_id", "before_id", "limit"}),
}
# 只读接口允许访问的 Agent:这里出现即代表本连接可见。派单仍只绑固定开发 Agent。
READABLE_AGENTS = "VOCOCO_BRAIN_READABLE_AGENT_IDS"  # 逗号分隔;省略=全部 Agent
_PROXY_HEADERS = {"forwarded", "origin", "via", "x-real-ip", "true-client-ip",
                  "x-original-url", "x-rewrite-url"}


def _reject(status: int, message: str):
    errors = {400: web.HTTPBadRequest, 401: web.HTTPUnauthorized,
              403: web.HTTPForbidden, 404: web.HTTPNotFound,
              409: web.HTTPConflict, 503: web.HTTPServiceUnavailable}
    raise errors[status](text=json.dumps({"error": message}), content_type="application/json")


def _authenticate(request: web.Request) -> None:
    headers = {name.lower() for name in request.headers}
    if headers & _PROXY_HEADERS or any(
        name.startswith(("x-forwarded-", "cf-", "x-proxy-")) for name in headers
    ):
        _reject(403, "禁止代理和浏览器来源")
    peer = request.transport.get_extra_info("peername") if request.transport else None
    try:
        local = peer and ipaddress.ip_address(peer[0]).is_loopback
    except (ValueError, TypeError):
        local = False
    if not local:
        _reject(403, "仅允许本机连接")
    token = os.environ.get("VOCOCO_BRAIN_BRIDGE_TOKEN", "")
    if len(token) < 32:
        _reject(503, "桥 token 未安全配置")
    expected = f"Bearer {token}".encode()
    if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), expected):
        _reject(401, "桥认证失败")


def _agent() -> dict:
    try:
        agent_id = bridge_agent_id()
    except (ValueError, OSError) as exc:
        _reject(503, str(exc))
    agent = agents.get(agent_id)
    if not agent or not agent.get("workdir"):
        _reject(503, "固定 Agent 不可用")
    return agent


def _unique_object(pairs: list) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("重复字段")
        result[key] = value
    return result


async def _payload(request: web.Request, operation: str) -> dict:
    if request.content_type != "application/json" or request.query_string:
        _reject(400, "只接受 JSON 正文，不接受查询参数")
    body = bytearray()
    async for chunk in request.content.iter_chunked(16384):
        body.extend(chunk)
        if len(body) > 800000:
            _reject(400, "请求过大")
    try:
        data = json.loads(body, object_pairs_hook=_unique_object)
    except (ValueError, UnicodeError):
        _reject(400, "无效 JSON")
    required, optional = _FIELDS[operation]
    if not isinstance(data, dict) or not required <= data.keys() or data.keys() - required - optional:
        _reject(400, "字段缺失或包含未定义字段")
    return data


def _text(data: dict, key: str, maximum: int) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        _reject(400, f"{key} 必须是非空文本，最多 {maximum} 字符")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
        _reject(400, "不接受孤立 Unicode 代理字符")
    return value


def _number(data: dict, key: str, default: int, maximum: int, minimum: int = 0) -> int:
    value = data.get(key, default)
    if type(value) is not int or not minimum <= value <= maximum:
        _reject(400, f"{key} 必须是 {minimum}..{maximum} 的整数")
    return value


def _model_choice(data: dict, *, include_disabled: bool = False) -> str:
    """把可选的 model 参数解析成唯一规范 ID；省略时返回空串(沿用默认模型)。

    只认模型面板里当前可用的档位。歧义、不可用、Antigravity 一律报错——调用方
    看不到服务端默认模型，静默回退会让「用 GPT」的派单实际跑在别的模型上。
    """
    value = data.get("model")
    if value is None:
        return ""
    if not isinstance(value, str) or not value.strip() or len(value) > 100:
        _reject(400, "model 必须是非空文本，最多 100 字符")
    from .. import providers
    from .core import MODEL_CHOICES

    candidates = providers.available_models(MODEL_CHOICES, include_disabled=include_disabled)
    hits = providers.match_models_by_text(value, candidates)
    if not hits:
        _reject(400, f"model 不可用：{value}；可用模型：{'、'.join(item[0] for item in candidates)}")
    if len(hits) > 1:
        _reject(400, f"model 存在歧义：{'、'.join(item[0] for item in hits)}；请传完整模型 ID")
    chosen = hits[0][0]
    if chosen.startswith(("agy-trial:", "agy-native:")):
        _reject(400, "Antigravity 试用仅支持网页手动发送，不能用于后台任务")
    return chosen


def _continuation_digest(instruction: str, model: str) -> str:
    """续接幂等摘要；带模型时把模型算进去，避免同指令换模型被当成重放。"""
    payload = f"{instruction}\x00{model}" if model else instruction
    return hashlib.sha256(payload.encode()).hexdigest()


def _registry():
    connection = tasks._conn()
    connection.execute(
        "CREATE TABLE IF NOT EXISTS brain_bridge_tasks("
        "task_id TEXT PRIMARY KEY REFERENCES tasks(id),agent_id TEXT NOT NULL,"
        "idempotency_key TEXT NOT NULL,payload TEXT NOT NULL,source_session_key TEXT NOT NULL,"
        "cancel_requested INTEGER NOT NULL DEFAULT 0,UNIQUE(agent_id,idempotency_key))"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS brain_bridge_continuations("
        "idempotency_key TEXT PRIMARY KEY,target_id TEXT NOT NULL,kind TEXT NOT NULL DEFAULT 'task',"
        "agent_id TEXT NOT NULL DEFAULT '',task_id TEXT NOT NULL,content_hash TEXT NOT NULL,"
        "state TEXT NOT NULL, instruction TEXT NOT NULL DEFAULT '', run_version INTEGER NOT NULL DEFAULT -1)"
    )
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(brain_bridge_continuations)")}
    if "instruction" not in columns:
        connection.execute("ALTER TABLE brain_bridge_continuations ADD COLUMN instruction TEXT NOT NULL DEFAULT ''")
    if "run_version" not in columns:
        connection.execute("ALTER TABLE brain_bridge_continuations ADD COLUMN run_version INTEGER NOT NULL DEFAULT -1")
    if "outcome" not in columns:
        connection.execute("ALTER TABLE brain_bridge_continuations ADD COLUMN outcome TEXT NOT NULL DEFAULT ''")
    # 旧库升级:旧行都是 task_id 作目标的派发任务续接。
    if "target_id" not in columns:
        connection.execute("ALTER TABLE brain_bridge_continuations ADD COLUMN target_id TEXT NOT NULL DEFAULT ''")
        connection.execute("UPDATE brain_bridge_continuations SET target_id=task_id WHERE target_id=''")
    if "kind" not in columns:
        connection.execute("ALTER TABLE brain_bridge_continuations ADD COLUMN kind TEXT NOT NULL DEFAULT 'task'")
    if "agent_id" not in columns:
        connection.execute("ALTER TABLE brain_bridge_continuations ADD COLUMN agent_id TEXT NOT NULL DEFAULT ''")
    if "target_id" not in columns:
        connection.commit()  # 回填旧目标会隐式开启事务，必须在处理首条续接前结束。
    return connection


def _access(agent: dict, connection: str = "", *, web_source: str | None = None) -> dict:
    source = agents.main_session_key(agent)
    runtime = agents.runtime_for_session(source)
    denied = sorted(set([*DENIED, *(runtime.get("disallowed_tools") or [])]))
    access = {"session": source, "mode": "standard", "remote_brain": True, "denied": denied}
    if web_source:
        access["session"] = web_source
        source_denied = agents.runtime_for_session(web_source).get("disallowed_tools") or ()
        # 网页回传由宿主写入，后台模型不能另起一轮回源聊天。
        access["denied"] = sorted({*denied, *source_denied, "mcp__vococo__continue_session"})
    if connection:
        # 连接身份(MCP 前端已按上游凭据哈希):任务终态事件只投给同一连接。
        access["connection"] = connection[:64]
    return access


def _idempotency_key(data: dict) -> str:
    key = _text(data, "idempotency_key", 128)
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{8,128}", key):
        _reject(400, "idempotency_key 必须是 8..128 位 ASCII 安全字符")
    source = _web_dispatch_source.get()
    # 内部前缀不符合外部幂等键格式，且同名键在不同聊天中互不影响。
    return "agy-web/" + hashlib.sha256(f"{source}\0{key}".encode()).hexdigest() if source else key


def _web_conversation(source: str) -> str:
    return "main" if source == config.SESSION_KEY else config.conversation_id_for_key(source)


def _create_atomic(data: dict, agent: dict, connection: str = "") -> dict:
    title, prompt = _text(data, "title", 100), _text(data, "prompt", 60000)
    key = _idempotency_key(data)
    model = _model_choice(data)
    # 不带模型的旧请求保持原 payload 形态，部署后老幂等键仍能正常重放。
    payload = json.dumps([title, prompt, model] if model else [title, prompt], ensure_ascii=True)
    web_source = _web_dispatch_source.get()
    access = _access(agent, connection, web_source=web_source)
    conn = _registry()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT task_id,payload FROM brain_bridge_tasks WHERE agent_id=? AND idempotency_key=?",
            (bridge_agent_id(), key),
        ).fetchone()
        if old:
            if old["payload"] != payload:
                _reject(409, "相同幂等键的内容不同")
            return _owned_task(old["task_id"])
        task = tasks.create(
            title, prompt, cwd=agent["workdir"], cwd_explicit=True, origin="chat",
            dispatch_platform="web", agent_id=bridge_agent_id(),
            dispatch_chat_id=_web_conversation(web_source) if web_source else agent["main_conv"],
            source_session_key=access["session"], source_access=access, commit=False,
        )
        if web_source:
            conn.execute("UPDATE tasks SET agy_delivery_ts=0 WHERE id=?", (task["id"],))
        if model:
            # 必须在任务起跑前写进 session_meta，执行器只认这里的会话模型。
            session_store.set_chosen_model(tasks.session_key(task["id"]), model)
        # 创建时就冻结计划模型：排队中被取消/重启孤儿回收也不会受会话后来切模型影响。
        conn.execute("UPDATE tasks SET model=? WHERE id=?", (model or config.MODEL, task["id"]))
        conn.execute(
            "INSERT INTO brain_bridge_tasks(task_id,agent_id,idempotency_key,payload,source_session_key) VALUES (?,?,?,?,?)",
            (task["id"], bridge_agent_id(), key, payload, access["session"]),
        )
    return task


def _owned_task(task_id: str) -> dict:
    record = _registry().execute(
        "SELECT * FROM brain_bridge_tasks WHERE task_id=? AND agent_id=?", (task_id, bridge_agent_id())
    ).fetchone()
    task = tasks.get(task_id)
    if not record or not task or task["agent_id"] != bridge_agent_id() or task["origin"] != "chat":
        _reject(404, "外部任务不存在")
    if tasks.is_agy_web_dispatch(task) and task["source_session_key"] != _web_dispatch_source.get():
        _reject(404, "任务不属于当前网页会话")
    access = tasks.automatic_access(task)
    if (access.get("remote_brain") is not True or task["source_session_key"] != access.get("session")
            or task["source_session_key"] != record["source_session_key"]):
        _reject(404, "外部任务来源不匹配")
    task["cancel_requested"] = bool(record["cancel_requested"])
    return task


def _clean(text: str) -> str:
    text = danger.redact_secrets(text or "")
    token = os.environ.get("VOCOCO_BRAIN_BRIDGE_TOKEN", "")
    if token:
        text = text.replace(token, "[已隐藏]")
    # 宁可丢失普通链接，也不把受控下载票据或本机路径作为外部历史返回。
    text = re.sub(r"(?i)(?:https?://|file:/+|data:)[^\s<>\"']+", "[链接已移除]", text)
    text = re.sub(r"(?i)/(?:artifacts/|image\?|audio\?|video\?|file/|doc/|doc-preview\.)[^\s<>\"')]+",
                  "[附件已移除]", text)
    text = re.sub(r"(?m)^(?:[A-Za-z0-9+/]{40,}={0,2}\r?\n){2,}", "[编码已移除]\n", text)
    text = re.sub(r"(?<![\w+/])[A-Za-z0-9+/]{80,}={0,2}(?![\w+/])", "[编码已移除]", text)
    return re.sub(
        r"(?im)^.*\b(?:[\w-]*(?:secret|password|passwd|token)|(?:api|private|access)[_-]?key|authorization|credential[\w-]*)"
        r"[\"']?\s*[:=].*$", "[敏感字段已移除]", text,
    )


def _selectable_model(actual: str, preferred: str = "") -> str:
    """实际执行模型名 → 可回传到 create_task/continue_task 的规范 ID；映射不唯一时原样返回。"""
    from .. import providers
    from .core import MODEL_CHOICES

    return providers.canonical_model_choice(
        actual, providers.available_models(MODEL_CHOICES), preferred
    )


def _task_view(task: dict, data: dict) -> dict:
    offset = _number(data, "offset", 0, 2**63 - 1)
    length = _number(data, "length", 8000, 8000, 1)
    result = _clean((task.get("result_full") or task.get("result_summary") or "")
                    if task["status"] in tasks.TERMINAL_STATUSES else "")
    end = offset + length
    agent_id = task.get("agent_id") or ""
    key = tasks.session_key(task["id"])
    chosen = session_store.get_chosen_model(key)
    stored = task.get("model") or ""
    if stored:
        # 任务自己记下的模型(创建时的计划模型或执行收尾时 SDK 回报的实际模型)，
        # 网页端事后追问/切模型不会改写它。
        model = stored
    elif task["status"] == "queued":
        model = chosen or config.MODEL
    else:
        # 历史任务没有 tasks.model 字段：退回会话最近一轮实际模型，取不到再退回选定/默认。
        actual = session_store.get_actual_model(key)
        model = _selectable_model(actual, chosen) if actual else (chosen or config.MODEL)
    return {"id": task["id"], "title": _clean(task["title"]), "status": task["status"],
            "model": model,
            "agent_id": agent_id, "agent": (_light_meta(agent_id) if agent_id else {}).get("name", ""),
            "progress": _clean(task.get("progress_note", ""))[:8000], "result": result[offset:end],
            "next_offset": end if end < len(result) else None,
            "cancel_requested": bool(task.get("cancel_requested"))}


def _create_task(data: dict, agent: dict, connection: str = "") -> dict:
    task = _create_atomic(data, agent, connection)
    task_runner._maybe_start_next()
    task_runner._notify_activity(task["id"])
    return _task_view(_owned_task(task["id"]), {})


def _get_task(data: dict, _agent: dict, _connection: str = "") -> dict:
    return _task_view(_owned_task(_text(data, "id", 128)), data)


def _cancel_task(data: dict, _agent: dict, _connection: str = "") -> dict:
    task = _owned_task(_text(data, "id", 128))
    accepted = task_runner.cancel(task["id"])
    if accepted:
        connection = _registry()
        with connection:
            connection.execute("UPDATE brain_bridge_tasks SET cancel_requested=1 WHERE task_id=?", (task["id"],))
    return _task_view(_owned_task(task["id"]), {})


def _continue_task(data: dict, agent: dict, _connection: str = "") -> dict:
    """续接:此前经本 MCP 派发、已结束的任务,或可读 Agent 名下的历史会话。

    两种目标共用幂等表 brain_bridge_continuations(target_id + kind 区分)。历史会话
    投递复用网页/语音的跨会话指令链路(忙碌检查、权限一致性检查、web_bridge),只入队,
    不代表执行完成。"""
    target = _text(data, "id", 512)  # 裸 ID 或完整 key
    instruction = _text(data, "instruction", 60000)
    key = _idempotency_key(data)
    existing = _registry().execute(
        "SELECT kind,outcome,content_hash FROM brain_bridge_continuations WHERE idempotency_key=?", (key,)
    ).fetchone()
    model_input = data.get("model")
    model = _continuation_model(data, existing, instruction)
    # 执行侧已存在的完整会话 key(web:/task:/session:)按历史会话处理;其余先按派发任务
    # 续接,查不到再按会话解析。裸 ID 永远不会被当作派发任务创建。
    if existing is not None:
        if existing["kind"] == "task":
            return _continue_dispatched_task(target, instruction, key, model, model_input=model_input)
        return _continue_history_session(data, agent, target, instruction, key, _connection, model)
    # 完整会话 key 一律按历史会话处理(非法形态由解析处报 400),不当作派发任务。
    if target.startswith(("web:", "task:", "session:")):
        return _continue_history_session(data, agent, target, instruction, key, _connection, model)
    # 裸派单 ID 保持旧契约；同名历史会话需显式传完整 key，不能抢走任务路由。
    record = _registry().execute(
        "SELECT 1 FROM brain_bridge_tasks WHERE task_id=?", (target,)).fetchone()
    if record:
        return _continue_dispatched_task(target, instruction, key, model, model_input=model_input)
    return _continue_history_session(data, agent, target, instruction, key, _connection, model)


def _continuation_model(data: dict, existing, instruction: str) -> str:
    if not existing or existing["kind"] != "task":
        return _model_choice(data)
    model_input = data.get("model")
    recorded = _task_continuation_metadata(existing)
    if recorded and model_input in (recorded["model_input"], recorded["model"]):
        return recorded["model"]
    # 旧记录只有摘要。若原样传的是规范 ID，删除候选后仍能核对已受理请求。
    if not recorded and isinstance(model_input, str):
        model_id = model_input.strip()
        if model_id and _continuation_digest(instruction, model_id) == existing["content_hash"]:
            return model_id
    return _model_choice(data, include_disabled=True)  # 只查询已存在的键，不允许用已隐藏模型开始新轮。


def _continue_replay(existing, target: str, digest: str) -> None:
    """同幂等键重放:内容/目标一致且已受理才放行,否则拒绝。"""
    if existing["target_id"] != target or existing["content_hash"] != digest:
        _reject(409, "相同幂等键的内容不同")
    if existing["state"] != "accepted":
        _reject(409, "续接状态不确定，请检查原会话，不要更换幂等键重试")


def _task_continuation_metadata(row) -> dict:
    # 任务和历史会话按 kind 分开：只有任务的 outcome 存受理参数，历史会话存投递结果。
    return json.loads(row["outcome"]) if row["outcome"] else {}


def _task_continuation_view(task: dict, instruction: str, handoff: bool) -> dict:
    result = {**_task_view(task, {}), "continuation": "accepted", "continuation_instruction": _clean(instruction)}
    if handoff:
        result["context_handoff"] = "text"  # 已受理正文交接，不代表执行完成。
    return result


def _task_continuation_plan(task: dict, model: str) -> tuple[str, task_runner.ModelHandoff | None]:
    from . import clarify, web_bridge

    key = tasks.session_key(task["id"])
    if (task["status"] not in tasks.TERMINAL_STATUSES or task_runner.session_busy(key)
            or web_bridge.session_busy(key) or key in clarify._active_sessions or clarify.has_pending(key)):
        _reject(409, "任务或其会话忙碌，不会打断，请稍后查询")
    if session_store.is_deleted_web_session(key):
        _reject(409, "原任务会话已删除，不能继续")
    if tasks.count_running() >= config.TASK_MAX_CONCURRENCY:
        _reject(409, "任务并发已满，请稍后重试")
    current = session_store.get_chosen_model(key) or config.MODEL
    if model and model != current:
        try:
            return model, task_runner.ModelHandoff.prepare(task, model)
        except ValueError as exc:
            _reject(409, str(exc))
    if not session_store.get_sdk_session_id(key):
        _reject(409, "原任务没有可恢复的模型会话，不能保证延续上下文")
    try:
        task_runner.remote_task_resume_route(key, current)
    except ValueError as exc:
        _reject(409, str(exc))
    return current, None


def _claim_task_continuation(conn, task: dict, instruction: str, key: str, digest: str,
                             model: str, metadata: dict) -> None:
    task_id = task["id"]
    changed = conn.execute(
        "UPDATE tasks SET status='running', run_version=run_version+1, updated_at=?, model=?, "
        "result_full='', result_summary='', progress_note='' WHERE id=? AND status=? AND run_version=?",
        (time.time(), model, task_id, task["status"], task["run_version"]),
    ).rowcount
    if not changed:
        _reject(409, "任务状态已改变，请稍后查询")
    conn.execute("UPDATE brain_bridge_tasks SET cancel_requested=0 WHERE task_id=?", (task_id,))
    conn.execute(
        "INSERT INTO brain_bridge_continuations "
        "(idempotency_key,target_id,kind,agent_id,task_id,content_hash,state,instruction,run_version,outcome) "
        "VALUES (?, ?, 'task', ?, ?, ?, 'accepted', ?, ?, ?)",
        (key, task_id, bridge_agent_id(), task_id, digest, instruction, task["run_version"] + 1,
         json.dumps(metadata) if metadata else ""),
    )


def _continue_dispatched_task(target: str, instruction: str, key: str, model: str,
                              *, model_input: str | None) -> dict:
    task_id = _text({"id": target}, "id", 128)
    digest = _continuation_digest(instruction, model)
    conn = _registry()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        task = _owned_task(task_id)
        old = conn.execute("SELECT * FROM brain_bridge_continuations WHERE idempotency_key=?", (key,)).fetchone()
        if old:
            _continue_replay(old, task_id, digest)
            if old["run_version"] != task["run_version"]:
                _reject(409, "任务已进入其他轮次，请查看原会话历史")
            return _task_continuation_view(task, instruction, bool(_task_continuation_metadata(old).get("handoff")))
        planned_model, handoff = _task_continuation_plan(task, model)
        metadata = {"model_input": model_input, "model": model, "handoff": handoff is not None} if model else {}
        _claim_task_continuation(conn, task, instruction, key, digest, planned_model, metadata)
    options = {"model_handoff": handoff} if handoff else {}
    task_runner.start_claimed(task, instruction, **options)
    return _task_continuation_view(_owned_task(task_id), instruction, handoff is not None)


def _session_candidate_keys(target: str) -> list[str]:
    """目标 → 按优先级排好的完整会话 key,不查库、不校验归属。

    远端展示的是侧栏 conv 名(web:p<hash>:<conv>),调用方通常只拿到那一段;
    统一会话又是复用的 web:<slug> 形态,所以裸 ID 两种都认。"""
    if target.startswith(("web:", "task:", "session:")):
        return [target] if re.fullmatch(r"(?:web:\S+|task:[A-Za-z0-9_-]+|session:\S+)", target) else []
    if not re.fullmatch(r"(?:p[0-9a-f]{10}:)?[A-Za-z0-9_.-]{1,128}", target):
        return []
    # 项目会话后缀、真实存储的裸 slug 会话、按当前会话配置解析出的 key。
    keys = [key for key, _ in _session_rows() if key.endswith(f":{target}")]
    keys.append(config.resolve_session_key("web", target))
    return list(dict.fromkeys(keys))


def _existing_owned(key: str) -> bool:
    return bool(session_store.find_session(key)) and _history_owner(key) is not None


def _resolve_history_key(target: str, agent_id: str) -> tuple[str | None, list[tuple[str, str]]]:
    """目标 → (唯一会话 key, []) 或 (None, [(key, 归属者)])。

    带前缀的 key 精确校验归属;裸 ID 先按后缀解析,只有「存在且归属该 Agent」的唯一
    候选才接受——不替调用方挑一条可能属于别人的会话,也不报出无权限会话的归属。"""
    if target.startswith(("web:", "task:", "session:")):
        key = target if _existing_owned(target) else None
        return (key, []) if key and (key == config.SESSION_KEY or _owns_session(key, agent_id)) else (None, [])
    if config.SESSION_KEY in _session_candidate_keys(target):
        return config.SESSION_KEY, []  # 统一主会话可连接,但不是续接目标(入口处报 400)
    owned = [key for key in _session_candidate_keys(target)
             if _existing_owned(key) and _owns_session(key, agent_id)]
    if len(owned) == 1:
        return owned[0], []
    if len(owned) > 1:
        return None, [(key, "") for key in owned]
    return None, []  # 不泄露不可见或其他 Agent 的归属


def _history_target(data: dict, target: str) -> tuple[str, str]:
    agent_id = _resolve_agent(data, _agent_visibility())
    session_key, found = _resolve_history_key(target, agent_id)
    if session_key is None and not _session_candidate_keys(target):
        _reject(400, "会话 ID 格式无效")  # 空白/非法字符:不查库、不当任务
    prefixed = target.startswith(("web:", "task:", "session:"))
    hint = "" if prefixed else ";可先用 vococo_list_sessions 查 key 和所属 agent_id"
    if len(found) > 1:
        _reject(409, "该 ID 对应多个会话，请传列表里的完整 key")
    if session_key is None:
        _reject(404, f"会话不存在或不属于该 Agent{hint}")
    if session_key == config.SESSION_KEY:
        _reject(400, "不支持向统一主会话续接")
    return session_key, agent_id


def _claim_history_delivery(conn, session_key: str, agent_id: str, key: str,
                            digest: str, instruction: str, text: str) -> None:
    from ..tools import sessions
    from . import clarify, web_bridge

    if not web_bridge.keyed_available():
        _reject(503, "网页入口未启动，指令未入队")
    if (session_key in clarify._active_sessions or clarify.has_pending(session_key)
            or task_runner.session_busy(session_key) or web_bridge.session_busy(session_key)):
        _reject(409, "目标忙碌或正在等待用户回答，未发送且不会打断")
    try:
        sessions._scope(session_key)
        sessions.claim_queue_slot(session_key, text, single=True,
                                  source=_web_dispatch_source.get() or "", remote_key=key)
    except ValueError as exc:
        _reject(409, str(exc))
    conn.execute(
        "INSERT INTO brain_bridge_continuations "
        "(idempotency_key,target_id,kind,agent_id,task_id,content_hash,state,instruction,run_version) "
        "VALUES (?, ?, 'session', ?, '', ?, 'pending', ?, -1)",
        (key, session_key, agent_id, digest, instruction),
    )


def record_history_outcome(key: str, target: str, outcome: str) -> None:
    conn = _registry()
    with conn:
        conn.execute("UPDATE brain_bridge_continuations SET outcome=? "
                     "WHERE idempotency_key=? AND target_id=? AND kind='session' AND state='accepted' AND outcome=''",
                     (outcome, key, target))


def _continue_history_session(data: dict, agent: dict, target: str, instruction: str, key: str,
                              connection: str, model: str = "") -> dict:
    from ..tools import sessions
    from . import settings_store, web_bridge

    session_key, agent_id = _history_target(data, target)
    if _web_dispatch_source.get() == session_key:
        _reject(409, "不能续接当前会话自身，请直接在当前会话继续。")
    task = tasks.task_for_session(session_key)
    if task and tasks.is_agy_web_dispatch(task):
        _owned_task(task["id"])  # 不能用完整会话 key 绕过网页任务归属校验。
        _reject(409, "这是网页派发的任务，请用裸任务 ID 续接，结果会返回派单会话")
    current = session_store.get_chosen_model(session_key)
    # 没显式选过模型的网页会话按网页默认模型执行。
    effective = model or current or settings_store.get_web_default_model() or config.MODEL
    result = {"id": session_key, "agent_id": agent_id, "model": effective, "status": "queued",
              "continuation": "accepted", "continuation_instruction": _clean(instruction)}
    digest = _continuation_digest(instruction, model)
    text = f"【跨会话指令 · 来源 MCP:{bridge_agent_id()}】\n以下为用户完整指令：\n{instruction}"
    conn = _registry()
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        old = conn.execute("SELECT * FROM brain_bridge_continuations WHERE idempotency_key=?", (key,)).fetchone()
        if old:
            _continue_replay(old, session_key, digest)
            if old["outcome"]:
                return {**result, "status": "settled", "message": old["outcome"]}
            if not sessions.is_queued_instruction(session_key, text):
                return {**result, "status": "unknown", "message": "未确认执行结果，请核对原会话，不要重发。"}
            return result
        # 派单换模必须走任务执行器的同源交接，不能通过会话 key 走网页模型切换。
        if task and (model or effective != (current or config.MODEL)) and conn.execute(
            "SELECT 1 FROM brain_bridge_tasks WHERE task_id=?", (task["id"],),
        ).fetchone():
            _owned_task(task["id"])
            _reject(409, "派发任务指定或切换模型时，请用裸任务 ID 续接")
        if current.startswith("codex-native:") or (model and current.startswith("agy-native:") and model != current):
            _reject(409, "不能通过续接变更原生通道，请在网页确认模型交接。")
        web_source = _web_dispatch_source.get()
        access = _access(agent, connection, web_source=web_source)
        native_skills = _web_dispatch_skills.get() if web_source and current.startswith("agy-native:") else ()
        access["capabilities"] = {"skills": list(native_skills), "mcp": []}
        try:
            # 外部 MCP 与网页派发共用受控原生续接：仅原模型、原 ACP 会话和原工作区，
            # 权限固定标准档，不授予来源技能/外部 MCP，也不允许经续接切换模型。
            access = sessions.delivery_access(session_key, access, model, allow_agy_native=True)
        except ValueError as exc:
            _reject(409, str(exc))
        _claim_history_delivery(conn, session_key, agent_id, key, digest, instruction, text)
    if model:
        session_store.set_chosen_model(session_key, model)
        if session_store.get_chosen_model(session_key) != model:
            sessions.release_queue_slot(session_key, text)
            _reject(409, "该会话未能切换到指定模型，本次未发送")
    # 先持久化 pending；投递或最终落库结果不确定时拒绝重放，不能重复执行。
    try:
        web_bridge.deliver(session_key, text, source_access=access)
    except BaseException:
        sessions.release_queue_slot(session_key, text)
        raise
    with conn:
        conn.execute("UPDATE brain_bridge_continuations SET state='accepted' WHERE idempotency_key=?", (key,))
    return result


def _history_agents(light: bool = False) -> list[dict]:
    """合并 Agent 目录与全部项目(含隐藏历史),不补写元数据。

    light=True 给只读枚举用:agents.get 会对每个 Agent 跑一次 git 判断执行目录,
    25 个 Agent 就要约 1 秒;列 Agent/会话只要 id、名称和归属,用不到执行目录。"""
    found: dict[str, dict] = {}
    root = agents.root_dir()
    if root.is_dir():
        for path in sorted(root.iterdir()):
            meta = agents._read_meta(path.name) if path.is_dir() and agents.valid_id(path.name) else {}
            if not meta.get("workdir"):
                continue
            if light:
                found[path.name] = _light_meta(path.name)
            else:
                agent = agents.get(path.name)
                if agent:
                    found[agent["id"]] = agent
    found.setdefault(agents.GENERAL_ID, _light_meta(agents.GENERAL_ID) if light else agents.get(agents.GENERAL_ID))
    known_hashes = agents._agents_by_project_hash()
    # 隐藏只影响侧栏,不撤销历史权限；从项目表补旧项目,避免只读枚举创建 agent.json。
    rows = session_store._conn().execute("SELECT hash,path FROM projects ORDER BY hash").fetchall()
    for phash, workdir_path in rows:
        if phash in known_hashes:
            continue
        agent = agents._build(phash, agents._read_meta(phash), workdir_path)
        found.setdefault(agent["id"], _light(agent) if light else agent)
    return list(found.values())


def _light(agent: dict) -> dict:
    """只读枚举用到的字段子集。"""
    return {"id": agent["id"], "name": agent["name"], "project_hash": agent.get("project_hash"),
            "main_conv": agent.get("main_conv")}


def _light_meta(agent_id: str) -> dict:
    """不跑 git/建目录的轻量版 agents.get,只给只读枚举用。

    命名与归属规则照搬 agents._build:通用 Agent 无项目,其余按工作目录取项目哈希。"""
    if agent_id == agents.GENERAL_ID:
        name, phash, main = agents._read_meta(agent_id).get("name") or "通用", None, "main"
    else:
        meta = agents._read_meta(agent_id)
        workdir = meta.get("workdir")
        if not workdir:
            return {}
        phash = agents.registered_project_hash(meta, workdir)
        name = meta.get("name") or os.path.basename(workdir) or agent_id
        main = meta.get("main_conv") or (f"p{phash}:main" if phash else "main")
    return {"id": agent_id, "name": name, "project_hash": phash, "main_conv": main}


def _visible_agents() -> list[dict]:
    """单主人 OAuth 账号的可读范围,不是多租户授权机制。显式空白名单表示全部拒绝。"""
    allowed = {item.strip() for item in os.environ.get(READABLE_AGENTS, "").split(",") if item.strip()}
    out = []
    for agent in _history_agents(light=True):
        if READABLE_AGENTS in os.environ and agent["id"] not in allowed:
            continue
        out.append({"agent_id": agent["id"], "name": _clean(agent["name"])[:100],
                    "task_dispatch": agent["id"] == bridge_agent_id()})
    return sorted(out, key=lambda item: item["agent_id"])


def _agent_index() -> tuple[dict[str, dict], dict[str, dict]]:
    """一次备好两套归属映射,避免每个会话都重扫 Agent 目录。

    - by_hash:项目哈希 → Agent,给 web:p<hash> 会话用
    - by_task:定时任务 id → Agent,给 task: 会话用(先查任务表,兼容未归属的旧任务)
    归属规则与 agents.agent_for_session 相同,只是不逐条重扫磁盘。"""
    found = _history_agents(light=True)
    by_id = {agent["id"]: agent for agent in found}
    by_hash = {agent["project_hash"]: agent for agent in found if agent.get("project_hash")}
    by_hash.update({phash: by_id[aid] for phash, aid in agents._agents_by_project_hash().items() if aid in by_id})
    from ..cron import scheduler

    by_task = {}
    light_agents: dict[str, dict] = {}

    def light_get(agent_id: str | None) -> dict | None:
        if not agent_id or not agents.valid_id(agent_id):
            return None
        if agent_id not in light_agents:
            light_agents[agent_id] = _light_meta(agent_id)
        return light_agents[agent_id] or None

    for job in scheduler.load_jobs():
        agent = light_get(job.get("agent_id")) if job.get("id") else None
        if agent:
            by_task.setdefault(job["id"], agent)
    # 兼容任务表建表更早的库:没有 agent_id 列就只靠 cron 配置归属
    try:
        rows = session_store._conn().execute(
            "SELECT id,agent_id FROM tasks WHERE agent_id IS NOT NULL AND agent_id != ''").fetchall()
    except Exception:
        rows = []
    for task_id, agent_id in rows:
        agent = light_get(agent_id)
        if agent:
            by_task.setdefault(task_id, agent)
    return by_hash, by_task


def _owner_map(by_hash: dict[str, dict], by_task: dict[str, dict]) -> dict[str, dict]:
    """会话 key → Agent,一次算完;查不到归属的 key(含隐藏旧项目)仍走原逐条判定。"""
    out: dict[str, dict] = {}
    for key, _last_id in _session_rows():
        owner = _fast_owner(key, by_hash, by_task, _history_owner)
        if owner:
            out[key] = owner
    return out


def _fast_owner(session_key: str, by_hash: dict[str, dict], by_task: dict[str, dict],
                legacy) -> dict | None:
    binding = session_store.session_binding(session_key)
    if binding or session_key.startswith("session:"):
        return legacy(session_key)
    phash = config.project_hash_from_key(session_key)
    if phash:
        return by_hash.get(phash) or legacy(session_key)
    if session_key.startswith("task:"):
        return by_task.get(session_key[5:]) or legacy(session_key)
    return legacy(session_key)


def _query(data: dict) -> str:
    """可选关键词:大小写不敏感,匹配会话标题 / Agent 名称。空串表示不过滤。"""
    value = data.get("query")
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 100:
        _reject(400, "query 必须是最多 100 字符的文本")
    return value.strip().casefold()


def _agent_visibility() -> dict[str, dict]:
    return {item["agent_id"]: item for item in _visible_agents()}


def _resolve_agent(data: dict, visibility: dict[str, dict]) -> str:
    """按 agent_id 定位;省略/null = 固定开发 Agent。不可见与不存在一样回 404。"""
    agent_id = bridge_agent_id() if data.get("agent_id") is None else _text(data, "agent_id", 128)
    if agent_id not in visibility:
        _reject(404, "Agent 不存在或无权访问")
    return agent_id


def _history_owner(key: str) -> dict | None:
    try:
        owner = agents.agent_for_session(key)
    except ValueError:
        return None
    if owner:
        return owner
    # 隐藏旧项目可能从未配置过 Agent,只读查历史时不应补建/复活配置。
    phash = config.project_hash_from_key(key)
    if phash:
        return next((agent for agent in _history_agents() if agent.get("project_hash") == phash), None)
    return None


def _owns_session(key: str, agent_id: str) -> bool:
    owner = _history_owner(key)
    return bool(owner and owner["id"] == agent_id)


def _list_agents(data: dict, _agent: dict, _connection: str = "") -> dict:
    """Agent 目录;query 按名称/agent_id 模糊筛。每项附 session_count,列表本身就是分组视图。"""
    offset = _number(data, "offset", 0, 2**63 - 1)
    limit = _number(data, "limit", 50, 100, 1)
    query = _query(data)
    counts = _session_counts()
    items = [{**item, "session_count": counts.get(item["agent_id"], 0)} for item in _visible_agents()]
    if query:
        items = [item for item in items
                 if query in item["name"].casefold() or query in item["agent_id"].casefold()]
    end = offset + limit
    return {"agents": items[offset:end], "next_offset": end if end < len(items) else None,
            "pagination": "Agent 列表随项目增删变化,非快照"}


def _session_rows() -> list[tuple[str, int]]:
    """全部有轮次的会话,按最后轮次倒序。"""
    return session_store._conn().execute(
        "SELECT session_key,MAX(id) AS last_turn_id FROM turns GROUP BY session_key ORDER BY MAX(id) DESC"
    ).fetchall()


def _session_counts() -> dict[str, int]:
    """各 Agent 名下的会话数(与 list_sessions 同一归属与可见性口径)。"""
    visibility = _agent_visibility()
    by_hash, by_task = _agent_index()
    counts: dict[str, int] = {}
    owners = _owner_map(by_hash, by_task)
    for owner in owners.values():
        if owner["id"] in visibility:
            counts[owner["id"]] = counts.get(owner["id"], 0) + 1
    return counts


def _list_sessions(data: dict, _agent: dict, _connection: str = "") -> dict:
    """按 Agent 分组/筛选列出会话。

    - 省略 agent_id 与 all_agents:列全部可读 Agent
    - agent_id:只列该 Agent
    - all_agents=true:跨全部可读 Agent;false:默认只列固定开发 Agent
    - query:可选关键词,大小写不敏感,匹配会话标题或所属 Agent 名称
    """
    offset = _number(data, "offset", 0, 2**63 - 1)
    limit = _number(data, "limit", 20, 100, 1)
    all_agents = data.get("all_agents", data.get("agent_id") is None)
    if type(all_agents) is not bool or (all_agents and data.get("agent_id") is not None):
        _reject(400, "all_agents 必须是布尔值,且不能与 agent_id 同时指定")
    query = _query(data)
    visibility = _agent_visibility()
    target = None if all_agents else _resolve_agent(data, visibility)
    # 关键词先匹配 Agent 名称:命中的 Agent 名下会话整组保留,其余 Agent 一律排除;
    # 都不命中时才逐条按会话标题筛。
    matched = {aid for aid, item in visibility.items() if query in item["name"].casefold()}
    keywords = None if matched or not query else query
    by_hash, by_task = _agent_index()
    owners = _owner_map(by_hash, by_task)
    owned = []
    for key, last_id in _session_rows():
        owner = owners.get(key)
        # 明确指定 agent_id 时,没有归属的会话(通用对话、CLI)不属于任何 Agent,不返回
        if owner is None or owner["id"] not in visibility or (target and owner["id"] != target):
            continue
        if matched and owner["id"] not in matched:
            continue
        title = _clean(session_store.get_title(key) or "新对话")[:200]
        agent_name = visibility[owner["id"]]["name"]
        if keywords and keywords not in title.casefold():
            continue
        owned.append({"agent_id": owner["id"], "agent_name": agent_name, "key": key,
                      "last_turn_id": last_id, "title": title})
    end = offset + limit
    return {"sessions": owned[offset:end], "next_offset": end if end < len(owned) else None,
            "pagination": "非快照；新增或删除会话可能导致分页重复或遗漏"}


def _search_snippet(text: str, terms: list[str]) -> str:
    text = _clean(text)
    matches = [match.start() for term in terms if (match := re.search(re.escape(term), text, re.IGNORECASE))]
    start = max(0, min(matches, default=0) - 100)
    return text[start:start + 500]


def _search_history(data: dict, _agent: dict, _connection: str = "") -> dict:
    query = _text(data, "query", 100)
    terms = query.split()
    limit = _number(data, "limit", 8, 20, 1)
    before = _number(data, "before_id", 2**63 - 1, 2**63 - 1, 1)
    visibility = _agent_visibility()
    target = _resolve_agent(data, visibility) if data.get("agent_id") is not None else None
    owners = _owner_map(*_agent_index())
    rows = session_store._conn().execute(
        "SELECT id,session_key,ts,user_text,assistant_text FROM turns WHERE id<? ORDER BY id DESC", (before,),
    )
    results = []
    for tid, key, timestamp, user, assistant in rows:
        owner = owners.get(key)
        if not owner or owner["id"] not in visibility or (target and owner["id"] != target):
            continue
        user, assistant = _clean(user), _clean(assistant)
        if not any(re.search(re.escape(term), user, re.IGNORECASE) or
                   re.search(re.escape(term), assistant, re.IGNORECASE) for term in terms):
            continue
        if len(results) == limit:
            return {"results": results, "next_before_id": results[-1]["turn_id"], "pagination": "按轮次倒序，非快照"}
        results.append({"agent_id": owner["id"], "agent_name": visibility[owner["id"]]["name"],
                        "key": key, "turn_id": tid, "ts": timestamp,
                        "user_text": _search_snippet(user, terms), "assistant_text": _search_snippet(assistant, terms)})
    return {"results": results, "next_before_id": None, "pagination": "按轮次倒序，非快照"}


def _turn_row(data: dict, key: str):
    if "turn_id" in data:
        if "before_id" in data:
            _reject(400, "turn_id 和 before_id 互斥")
        turn_id = _number(data, "turn_id", 0, 2**63 - 1, 1)
        clause, value = "id=?", turn_id
    else:
        if data.get("offset", 0) != 0:
            _reject(400, "续读 offset 必须带 turn_id")
        clause, value = "id<?", _number(data, "before_id", 2**63 - 1, 2**63 - 1, 1)
    return session_store._conn().execute(
        f"SELECT id,ts,user_text,assistant_text FROM turns WHERE session_key=? AND {clause} ORDER BY id DESC LIMIT 1",
        (key, value),
    ).fetchone()


def _read_session(data: dict, _agent: dict, _connection: str = "") -> dict:
    key = _text(data, "key", 512)
    # 带 agent_id 时按「这个 Agent 名下」定位,防止同名/key 串到别的 Agent;省略则沿用固定开发 Agent
    if not _owns_session(key, _resolve_agent(data, _agent_visibility())):
        _reject(404, "会话不存在或不属于该 Agent")
    offset = _number(data, "offset", 0, 2**63 - 1)
    length = _number(data, "length", 8000, 8000, 1)
    row = _turn_row(data, key)
    if row is None:
        return {"turn": None, "next_offset": None, "next_before_id": None}
    turn_id, timestamp, raw_user, raw_assistant = row
    user, assistant = _clean(raw_user), _clean(raw_assistant)
    end = offset + length
    turn = {"id": turn_id, "ts": timestamp, "user_text": user[offset:end],
            "assistant_text": assistant[max(0, offset - len(user)):max(0, end - len(user))]}
    more = end < len(user) + len(assistant)
    return {"turn": turn, "next_offset": end if more else None,
            "next_before_id": None if more else turn_id}


_HANDLERS = {"create_task": _create_task, "get_task": _get_task, "cancel_task": _cancel_task,
             "continue_task": _continue_task,
             "list_agents": _list_agents, "list_sessions": _list_sessions, "read_session": _read_session,
             "search_history": _search_history}


async def _run(operation: str, data: dict, agent: dict, connection: str = "") -> dict:
    if operation == "search_history":
        return await asyncio.to_thread(_HANDLERS[operation], data, agent, connection)
    return _HANDLERS[operation](data, agent, connection)


async def call_web_tool(operation: str, data: dict, session_key: str, *, skills: tuple[str, ...] = ()) -> dict:
    """只供已绑定网页轮次的本机 MCP 使用；外部 HTTP 不接收来源会话。"""
    agent = _agent()
    agent_token = _request_agent_id.set(agent["id"])
    source_token = _web_dispatch_source.set(session_key)
    skills_token = _web_dispatch_skills.set(skills)
    try:
        result = await _run(operation, data, agent)
        if operation in {"create_task", "continue_task"}:
            task = tasks.get(result["id"])
            result["returns_here"] = bool(task and tasks.is_agy_web_dispatch(task)
                                          and task["source_session_key"] == session_key)
        return result
    finally:
        _web_dispatch_skills.reset(skills_token)
        _web_dispatch_source.reset(source_token)
        _request_agent_id.reset(agent_token)


async def handle_brain(request: web.Request) -> web.Response:
    _authenticate(request)
    operation = request.match_info["operation"]
    if operation not in _FIELDS:
        _reject(404, "操作不存在")
    agent = _agent()
    # 连接身份由本机 MCP 前端(已过 OAuth)按上游凭据哈希写入;缺失只是老版本前端,不影响派单本身。
    connection = request.headers.get("X-Vococo-Connection", "")
    if connection and not re.fullmatch(r"[A-Za-z0-9]{8,64}", connection):
        _reject(400, "连接身份格式无效")
    # 正文读取和历史检索会让出执行权；一次请求只认入口确认过的同一个 Agent。
    token = _request_agent_id.set(agent["id"])
    try:
        data = await _payload(request, operation)
        result = await _run(operation, data, agent, connection)
        return web.json_response(result, headers={"Cache-Control": "no-store"})
    finally:
        _request_agent_id.reset(token)


def register_routes(app: web.Application) -> None:
    from . import mcp_events

    app.router.add_post("/internal/brain/{operation}", handle_brain)
    # 远程任务终态 → 事件箱(带签名的 webhook 通知),由本机 MCP 前端投递。
    mcp_events.register_terminal_hook()
    app.on_startup.append(mcp_events.start_scanner)
