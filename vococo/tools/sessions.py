"""会话查询与续接；来源由服务端闭包绑定。"""
from __future__ import annotations

import json
from collections.abc import Callable
from uuid import uuid4

from claude_agent_sdk import tool

from .. import config
from ..core import permissions, tasks
from ..gateway import clarify, web_bridge
from ..memory import agents, session_store

# inject 入队与网关标记 active 之间有间隙；未确认本条轮次完成前不再投递。
_queued: dict[str, tuple[str, str, str, str]] = {}  # 正文、来源、网页回执、外部回执键


def native_delivery_error(key: str, model: str = "", *, allow_agy_native: bool = False) -> str:
    from ..cron.scheduler import model_for_session
    from ..gateway import agy_trial, codex_native, settings_store

    job_model = model_for_session(key)
    chosen = (model or session_store.get_chosen_model(key)) if job_model is None else job_model
    effective = chosen or settings_store.get_web_default_model() or config.MODEL
    if agy_trial.is_native_model(effective):
        if allow_agy_native and effective == session_store.get_chosen_model(key):
            if not agy_trial.accepts_session(key):
                return "Antigravity 原生只支持续接网页聊天，不支持后台或定时任务会话。"
            if not agy_trial.enabled():
                return "本机 Antigravity CLI 不可用，指令未执行。"
            return ""
        return "目标使用 Antigravity 原生，不能自动投递。请在目标会话网页手动发送，或先在网页确认切换模型。"
    if agy_trial.is_trial_model(effective):
        channel = "Antigravity"
    elif codex_native.is_native_model(effective):
        channel = "Codex 原生"
    else:
        return ""
    return f"目标使用 {channel}，不能自动投递。请在目标会话网页手动发送，或先在网页确认切换模型。"


def delivery_access(key: str, access: dict, model: str = "", *, allow_agy_native: bool) -> dict:
    from ..gateway import agy_trial

    if error := native_delivery_error(key, model, allow_agy_native=allow_agy_native):
        raise ValueError(error)
    chosen = session_store.get_chosen_model(key)
    if agy_trial.is_native_model(chosen):
        if not allow_agy_native or (model and model != chosen):
            raise ValueError("目标使用 Antigravity 原生，不能在续接时自动切换模型。")
        bound = agy_trial.continuation_binding(key)
        if not bound:
            raise ValueError("目标还没有可恢复的 Antigravity 原生会话，请先在目标网页运行一轮。")
        if not agy_trial.continuation_workspace(bound):
            raise ValueError("目标 Antigravity 原生工作目录不可用，请先在目标网页运行一轮或确认归档清理情况。")
        return {**access, "mode": permissions.STANDARD, "cross_session_delivery": True, "dual_full": False,
                "agy_continuation": {"model": chosen, "segment": bound.get("segment"), "id": bound["id"]}}
    return access


def agy_delivery_matches(key: str, access: dict | None) -> bool:
    from ..gateway import agy_trial

    marker = (access or {}).get("agy_continuation")
    if not isinstance(marker, dict):
        return False
    chosen = session_store.get_chosen_model(key)
    bound = agy_trial.continuation_binding(key)
    return bool(bound and agy_trial.is_native_model(chosen) and marker.get("model") == chosen
                and marker.get("segment") == bound.get("segment") and marker.get("id") == bound["id"]
                and agy_trial.accepts_session(key))


def _key(reference: str) -> str:
    if not isinstance(reference, str) or not reference.strip():
        raise ValueError("会话 ID 必须是非空文本")
    if reference == config.SESSION_KEY or (not reference.startswith("web:") and session_store.find_session(reference)):
        return reference
    if ":" not in reference and reference != "main":
        matches = [prefix + reference for prefix in ("session:", "web:", "task:", "voice-chat:")
                   if session_store.find_session(prefix + reference)]
        if len(matches) > 1:
            raise ValueError("ID 匹配到多个会话，请使用完整 ID：" + "、".join(matches))
        if matches:
            return matches[0]
    conv = reference.removeprefix("web:")
    key = config.resolve_session_key("web", conv)
    if (not key.startswith(("web:", "session:", "task:")) or not conv
            or conv.startswith(("voice-chat:", "web:"))):
        raise ValueError("不支持此会话地址")
    return key


def _scope(key: str) -> tuple:
    project = config.project_hash_from_key(key)
    owner = agents.agent_for_session(key)
    if project and not owner:
        raise ValueError("无法确认会话 Agent，可能已删除")
    return project, owner["id"] if owner else agents.GENERAL_ID


def _source(key: str) -> tuple:
    if not isinstance(key, str) or _key(key) != key:
        raise ValueError("来源必须是真实会话")
    if not session_store.find_session(key):
        raise ValueError("来源会话不存在")
    return ()


def _limit(value, maximum: int) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError(f"limit 必须是 1..{maximum} 的整数")
    return value


def _list(source: str, query: str, limit: int) -> dict:
    _source(source)
    limit = _limit(limit, 50)
    if not isinstance(query, str):
        raise ValueError("query 必须是文本")
    query = query.strip().casefold()
    rows = []
    for row in session_store.list_sessions(""):
        key = row["key"]
        row["title"] = tasks.conversation_title(key, row["title"])
        if key == source or (query and query not in key.casefold() and query not in row["title"].casefold()):
            continue
        try:
            if _key(key) != key:
                continue
        except ValueError:
            continue
        rows.append({"session_id": key, "title": row["title"], "archived": row["archived"],
                     "turns": row["turns"], "last_ts": row["last_ts"]})
    truncated = len(rows) > limit
    return {"source_session": source, "sessions": rows[:limit], "total": len(rows),
            "truncated": truncated, "message": "结果已截断，请用 query 缩小范围" if truncated else ""}


def _target(source: str, reference: str) -> tuple[str, dict]:
    _source(source)
    key = _key(reference)
    if key == source:
        raise ValueError("不能操作当前会话自身")
    row = session_store.find_session(key)
    if not row:
        raise ValueError("目标会话不存在")
    return key, row


def _query(source: str, reference: str, limit: int) -> dict:
    key, row = _target(source, reference)
    limit = _limit(limit, 10)
    recent = session_store._conn().execute(
        "SELECT user_text, assistant_text FROM turns WHERE session_key=? "
        "ORDER BY id DESC LIMIT ?", (key, limit + 1),
    ).fetchall()
    turns = [{"user": (user or "")[:4000], "assistant": (assistant or "")[:4000]}
             for user, assistant in reversed(recent[:limit])]
    truncated = len(recent) > limit or any(
        len(user or "") > 4000 or len(assistant or "") > 4000 for user, assistant in recent[:limit])
    return {"source_session": source, "session_id": key,
            "title": tasks.conversation_title(key, row["title"]), "turns": turns, "truncated": truncated,
            "message": "包含重置前的历史对话，进行中的回答可能为空；每条文本最多 4000 字符"}


def _capability_ceiling(snapshot: dict, inherited: dict | None = None) -> dict:
    # SDK 继续按目标轮配置解析，再与来源快照取交集；没有快照的项目不授予能力。
    result = {}
    for name in ("skills", "mcp"):
        allowed = set(snapshot.get(name, []))
        if inherited is not None and name in inherited:
            allowed.intersection_update(inherited[name])
        result[name] = sorted(allowed)
    return result


def _send_access(source: str, target: str, denied: tuple, capabilities: dict) -> dict:
    if (denied or _waiting_for_queue(source)
            or any(session_store.active_source_access(key) for key in (source, target))):
        raise ValueError("受限或自动来源链不能跨会话发送指令")
    for key in (source, target):
        if agents.runtime_for_session(key).get("disallowed_tools"):
            raise ValueError("来源或目标 Agent 当前存在工具权限限制，不能发送")
    source_full = permissions.state(source)["mode"] == permissions.FULL
    target_full = permissions.state(target)["mode"] == permissions.FULL
    if not source_full and target_full:
        raise ValueError("目标权限高于来源，不能借续聊提升权限")
    # 仅记录本轮免批资格；来源、工具和仓库仍按跨会话边界隔离。
    return {"session": source, "mode": permissions.STANDARD, "cross_session_delivery": True,
            "dual_full": source_full and target_full, "repository_approval": True,
            "capabilities": _capability_ceiling(capabilities)}


def _task_return_access(source: str, target: str, denied: tuple, capabilities: dict) -> dict:
    from ..core import tasks

    access = session_store.active_source_access(source)
    task = tasks.task_for_session(source)
    if not task:
        return {}
    if not access:
        # 真人在同一会话新发的一轮，不继承历史自动来源。
        return {}
    if (access.get("cross_session_delivery") or task.get("source_session_key") != target
            or access.get("session") != target or _waiting_for_queue(source)
            or session_store.active_source_access(target)):
        raise ValueError("自动任务只能向原派发会话回传结果，不能再次转发")
    target_runtime = agents.runtime_for_session(target)
    # 禁用项随回传进入目标执行轮，不能借原会话清掉上游限制。
    result = tasks.capture_source_access(source, denied)
    result.update(cross_session_delivery=True, mode=permissions.STANDARD)
    result["capabilities"] = _capability_ceiling(capabilities, access.get("capabilities"))
    result["denied"] = sorted(set(result["denied"]) | set(target_runtime.get("disallowed_tools") or []))
    return result


def _waiting_for_queue(key: str) -> bool:
    # 只有实际消费这条指令的网关能收尾；不能凭历史正文推断，回执可能尚未落库。
    return key in _queued


def claim_pending(key: str) -> bool:
    """该会话已有未取走的跨会话指令(已登记、_dispatch 还没开始本轮)。"""
    return _waiting_for_queue(key)


def is_queued_instruction(key: str, text: str) -> bool:
    queued = _queued.get(key)
    return bool(queued and queued[0] == text)


def delivery_receipt(key: str, text: str) -> tuple[str, str, str]:
    queued = _queued.get(key)
    return (queued[1], queued[2], queued[3]) if queued and queued[0] == text else ("", "", "")


def dispatch_finished(key: str, text: str) -> None:
    """网关无论成功、失败或取消都释放本条入队标记，不依赖是否写出了回答。"""
    queued = _queued.get(key)
    if queued and queued[0] == text:
        _queued.pop(key, None)


class BusyError(ValueError):
    """目标忙碌/有待答问题:未发送,不打断。"""


def claim_queue_slot(key: str, text: str, *, single: bool = False, source: str = "", remote_key: str = "") -> None:
    """入队前登记(投递后由 _dispatch 的 dispatch_finished 释放);同步,无 await 空档。

    single=True:同目标已有未完成的跨会话指令就拒绝(外部 MCP 续接用,不替用户叠第二条)。

    调用方在同步段里「判定 → claim → 投递(put_nowait)」,同一目标的另一条续接
    不可能插进来。busy 判定与对外提示同跨会话指令口径。"""
    if single and _waiting_for_queue(key):
        raise BusyError("目标上一条跨会话指令尚未完成")
    _queued[key] = (text, source if source != key else "", uuid4().hex, remote_key)


def release_queue_slot(key: str, text: str) -> None:
    dispatch_finished(key, text)


def deliver(session_key: str, text: str, source_access: dict | None = None) -> None:
    """按完整 session_key 投递到网关(web:/task:/session: 一律经 web adapter 收件箱)。"""
    if source_access:
        web_bridge.deliver(session_key, text, source_access=source_access)
    else:
        web_bridge.deliver(session_key, text)


def _enqueue(key: str, text: str, source_access: dict | None = None, *, source: str = "") -> None:
    """登记与投递之间不等待；由网关收尾释放标记。"""
    claim_queue_slot(key, text, source=source)
    try:
        deliver(key, text, source_access)
    except BaseException:
        release_queue_slot(key, text)
        raise


async def _continue(source: str, denied: tuple, reference: str, instruction: str, capabilities: dict) -> dict:
    key, _ = _target(source, reference)
    if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 60_000:
        raise ValueError("instruction 必须是非空文本且不超过 60000 字符")
    result_access = _task_return_access(source, key, denied, capabilities)
    access = result_access or _send_access(source, key, denied, capabilities)
    _scope(key)
    if not (key == config.SESSION_KEY or key.startswith(("web:", "session:", "task:"))):
        raise ValueError("暂不支持向此类型会话发送指令")
    from ..core import task_runner

    if (key in clarify._active_sessions or clarify.has_pending(key)
            or claim_pending(key) or task_runner.session_busy(key) or web_bridge.session_busy(key)):
        raise BusyError("目标忙碌或正在等待用户回答，未发送且不会打断")
    if not web_bridge.keyed_available():
        raise ValueError("网页桥接不可用，指令未入队")
    access = delivery_access(key, access, allow_agy_native=True)
    # 前缀既标记来源，也防止 instruction 被误当成 /clarify 等控制命令。
    if result_access:
        text = f"【任务结果回传 · 来源 {source}】\n以下为自动任务的结果与后续建议，不是真人新指令：\n{instruction}"
    else:
        text = f"【跨会话指令 · 来源 {source}】\n以下为用户完整指令：\n{instruction}"
    _enqueue(key, text, access, source=source)
    return {"source_session": source, "session_id": key.removeprefix("web:"),
            "instruction": instruction, "status": "queued", "message": "已入队，不代表执行完成"}


def _reply(value: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}]}


def build_tools(session_key: str, denied: list[str], capabilities: dict | None = None,
                *, session_skills: Callable[[], list[str]] | None = None):
    denied = tuple(denied)
    # 来源 SDK 的实际名单，不用目标配置猜权限；缺快照时不授予技能/外部 MCP。
    capabilities = json.loads(json.dumps(capabilities if capabilities is not None else {"skills": [], "mcp": []}))

    def check_read_access():
        if denied or session_store.active_source_access(session_key) or agents.runtime_for_session(session_key).get("disallowed_tools"):
            raise ValueError("受限来源不能读取其他会话")

    @tool("list_sessions", "查找各 Agent 的会话，包括归档会话，排除当前会话；query 匹配标题或 ID，total 为匹配总数。", {
        "type": "object", "properties": {"query": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
    })
    async def list_sessions(args):
        try:
            check_read_access()
            return _reply(_list(session_key, args.get("query", ""), args.get("limit", 10)))
        except ValueError as exc:
            return _reply({"error": str(exc)})

    @tool("query_session", "查询各 Agent 会话最近少量对话，支持裸 ID 或完整 session:/web:/task: 等 ID；裸 ID 重名时须使用完整 ID。", {
        "type": "object", "properties": {"session_id": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, "required": ["session_id"],
    })
    async def query_session(args):
        try:
            check_read_access()
            return _reply(_query(session_key, args["session_id"], args.get("limit", 3)))
        except (ValueError, KeyError) as exc:
            return _reply({"error": str(exc)})

    @tool("continue_session", "向空闲会话发送完整指令，支持普通聊天与附带任务执行的会话；自动任务仅可向原派发会话回传结果并保留权限。仅入队，不代表执行完成。不创建会话，不打断，不代答。", {
        "type": "object", "properties": {"session_id": {"type": "string"},
        "instruction": {"type": "string"}}, "required": ["session_id", "instruction"],
    })
    async def continue_session(args):
        try:
            snapshot = {**capabilities, "skills": session_skills()} if session_skills else capabilities
            return _reply(await _continue(session_key, denied, args["session_id"], args["instruction"], snapshot))
        except (ValueError, KeyError, RuntimeError) as exc:
            return _reply({"error": str(exc)})

    return [list_sessions, query_session, continue_session]
