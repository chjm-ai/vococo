"""后台任务事件总线。

任务执行器只负责产生任务事件,不依赖具体的语音、网页或推送展示层。
不同适配器可以订阅同一组事件,决定如何展示或通知用户。
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..gateway.core import Sink
    from .agent import AgentReply
    from .completion import Completion

from . import tasks

_subscribers: set[asyncio.Queue] = set()
_main_event_bridge: Callable[[dict], None] | None = None
_stream_sink_factory: Callable[[str], Sink] | None = None
_started_tasks: set[str] = set()
_goal_sinks: dict[str, Sink] = {}
_terminal_handlers: list[Callable[[str], Awaitable[None]]] = []


def register_main_event_bridge(fn: Callable[[dict], None] | None) -> None:
    """注册主会话事件桥接,供 Web SSE 显示任务状态。"""
    global _main_event_bridge
    _main_event_bridge = fn


def register_stream_sink_factory(factory: Callable[[str], Sink] | None) -> None:
    """任务与普通聊天共用展示层，不在执行器里另造一套 SSE 协议。"""
    global _stream_sink_factory
    _stream_sink_factory = factory


def create_stream_sink(session_key: str) -> Sink | None:
    return _stream_sink_factory(session_key) if _stream_sink_factory else None


async def inline_goal_sink(task_id: str, session_key: str, turn_id: int, draft: str, blocks: list) -> Sink | None:
    if task_id in _goal_sinks:
        return _goal_sinks[task_id]
    sink = create_stream_sink(session_key)
    if sink is not None:
        _goal_sinks[task_id] = sink
        if restore := getattr(sink, 'restore_goal', None):
            await restore(turn_id, draft, blocks)
    return sink


def _bridge_event(payload: dict) -> None:
    if _main_event_bridge is None:
        return
    try:
        _main_event_bridge(payload)
    except Exception:
        pass


def subscribe() -> asyncio.Queue:
    """订阅任务状态事件,返回当前连接专属的队列。"""
    queue: asyncio.Queue = asyncio.Queue()
    _subscribers.add(queue)
    return queue


def unsubscribe(queue: asyncio.Queue) -> None:
    _subscribers.discard(queue)


def is_online() -> bool:
    return bool(_subscribers)


def _broadcast(event: str, payload: dict) -> None:
    for queue in list(_subscribers):
        queue.put_nowait((event, payload))


def on_task_activity(task: dict) -> None:
    """广播任务非终态变化,并桥接任务会话的起跑/进度状态。"""
    if tasks.is_inline_goal(task):
        return  # 原会话使用标准聊天流，不再显示额外任务卡。
    _broadcast(
        "task_update",
        {
            "id": task["id"],
            "task_id": task["id"],
            "job_id": task.get("job_id"),
            "title": task["title"],
            "status": task["status"],
            "progress_note": task["progress_note"],
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            "dispatch_chat_id": task.get("dispatch_chat_id"),
            "origin": task.get("origin"),
            "kind": task.get("kind", "chat"),
            "source_session_key": task.get("source_session_key"),
            "conversation_id": tasks.conversation_id(task),
        },
    )
    if tasks.is_inline_research(task):
        from . import research

        _bridge_event({"conv": tasks.conversation_id(task), "type": "research_update",
                       "task_id": task["id"], "title": task["title"], "status": task["status"],
                       "progress_note": task["progress_note"],
                       "progress": research.progress(task["id"], task)})
        return
    if task["status"] != "running" or task["id"] in _started_tasks:
        return
    _started_tasks.add(task["id"])
    _bridge_event({"conv": tasks.conversation_id(task), "type": "start",
                   "task_id": task["id"], "job_id": task.get("job_id"),
                   "conversation_id": tasks.conversation_id(task)})


def register_terminal_handler(
    handler: Callable[[str], Awaitable[None]],
) -> None:
    """注册一个任务终态处理器,重复注册同一函数时忽略。"""
    if handler not in _terminal_handlers:
        _terminal_handlers.append(handler)


def _deliver_research(task: dict) -> None:
    """另加一条完整消息，不结束来源会话正在运行的 turn。"""
    from ..memory import session_store

    source = task["source_session_key"]
    if task.get("research_delivered_at"):
        return
    if not source:
        tasks.mark_research_delivered(task["id"])
        return
    if task["status"] == "done":
        text = task["result_full"]
    elif task["status"] == "cancelled":
        text = f"研究「{task['title']}」已取消；已保存的证据和检查点保留。"
    else:
        text = f"研究「{task['title']}」失败：{task['result_summary'] or task['progress_note']}"
    turn_id = session_store.append_external(source, text, f"research:{task['id']}:{task['updated_at']}")
    session_store.set_pending_review(source, True)
    tasks.mark_research_delivered(task["id"])
    _bridge_event({"conv": tasks.conversation_id(task), "type": "research_result", "task_id": task["id"],
                   "title": task["title"], "status": task["status"], "text": text,
                   "turn_id": turn_id})


def _deliver_agy_result(task: dict) -> None:
    from ..memory import session_store
    from ..tools.danger import redact_secrets

    source = task["source_session_key"]
    if not source or task["agy_delivery_ts"] >= task["updated_at"]:
        return
    try:
        if session_store.is_deleted_web_session(source):
            tasks.mark_agy_delivered(task)
            return
        labels = {"done": "已完成", "failed": "失败", "cancelled": "已取消"}
        detail = task["result_summary"] or (task["progress_note"] if task["status"] == "failed" else "")
        text = redact_secrets(f"后台任务「{task['title']}」（`{task['id']}`）{labels[task['status']]}。")
        if detail:
            text += "\n\n" + redact_secrets(detail)
        session_store.append_external(source, text, f"agy-task:{task['id']}:{task['updated_at']}")
        session_store.set_pending_review(source, True)
        tasks.mark_agy_delivered(task)
        # sync 只刷新历史，不会结束来源聊天中另一条正在生成的回复。
        _bridge_event({"conv": task["dispatch_chat_id"], "type": "sync", "history_changed": True})
    except Exception as error:
        print(f"[task_events] AGY 任务 {task['id']} 回传失败，重启后重试:{error}", flush=True)


def recover_agy_results() -> None:
    for task in tasks.pending_agy_results():
        _deliver_agy_result(task)


async def _finish_stream(task: dict, sink, reply, turn_id: int | None) -> None:
    if sink is not None and reply is not None:
        try:
            await sink.done(reply, turn_id)
            return
        except Exception as error:
            print(f"[task_events] 任务 {task['id']} 实时收尾失败:{error}", flush=True)
    _bridge_event({"conv": tasks.conversation_id(task), "type": "done",
                   "task_id": task["id"], "job_id": task.get("job_id"),
                   "conversation_id": tasks.conversation_id(task),
                   "text": reply.text if reply else task.get("result_full", ""),
                   "turn_id": turn_id, "is_error": task["status"] == "failed"})


async def emit_checkpoint(task_id: str, sink: Sink | None, reply: AgentReply, turn_id: int | None) -> None:
    """结束这一段的聊天流，不发送任务完成通知。"""
    _started_tasks.discard(task_id)
    if task := tasks.get(task_id):
        await _finish_stream(task, sink, reply, turn_id)


async def _finish_unattended_goal(task: dict, sink: Sink | None) -> None:
    from ..memory import session_store
    from .turn_types import AgentReply

    key = task['session_key']
    if session_store.is_deleted_web_session(key) or session_store.recovered_goal_turn(task):
        return
    failed = task['status'] == 'failed'
    note = (task['result_summary'] or task['progress_note'] or '持续目标已中断。') if failed else '已停止持续执行。'
    if tid := tasks.goal_state(task).get('turn_id'):
        if text := session_store.finish_pending_goal_reply(task, tid, note):
            if sink is not None:
                await sink.text('\n\n' + note)
                await _finish_stream(task, sink, AgentReply(text, [], None, failed), tid)
            else:
                _bridge_event({'conv': tasks.conversation_id(task), 'type': 'sync', 'history_changed': True})
        return
    if failed:
        session_store.append_external(key, note, f"goal-terminal:{task['id']}:{task['run_version']}")
        _bridge_event({'conv': tasks.conversation_id(task), 'type': 'message', 'text': note})


async def emit_terminal(
    task_id: str, *, sink: Sink | None = None,
    reply: AgentReply | None = None, turn_id: int | None = None,
    emit_session: bool = True, completion_event: Completion | None = None,
) -> None:
    """通知所有终态处理器,处理器失败不阻塞其他处理器。"""
    # 任务进入终态即解除 start 去重:同一任务被续接/追问重新激活(running)时,
    # on_task_activity 的 start 桥接要能再次触发,前端侧边栏才会补拉最新状态
    # (2026-08-17 修复:续接老任务后侧边栏/状态条停在"已完成"不刷新)。
    _started_tasks.discard(task_id)
    task = tasks.get(task_id)
    if task and tasks.is_inline_goal(task):
        cached = _goal_sinks.pop(task_id, None)
        if emit_session:
            if sink is not None and reply is not None:
                await _finish_stream(task, sink, reply, turn_id)
            else:
                await _finish_unattended_goal(task, cached)
        return
    if emit_session and task and not tasks.is_inline_research(task):
        await _finish_stream(task, sink, reply, turn_id)
    if task and tasks.is_inline_research(task) and task["status"] in tasks.TERMINAL_STATUSES:
        on_task_activity(task)
        try:
            _deliver_research(task)
        except Exception as error:
            print(f"[task_events] 研究 {task_id} 回传失败，重启后重试:{error}", flush=True)
    if task and tasks.is_agy_web_dispatch(task) and task["status"] in tasks.TERMINAL_STATUSES:
        on_task_activity(task)
        _deliver_agy_result(task)
    for handler in tuple(_terminal_handlers):
        try:
            await handler(task_id)
        except Exception:
            continue
    if emit_session and task and task["status"] in tasks.TERMINAL_STATUSES:
        from . import completion

        from . import dispatch

        own = dispatch.current(task["session_key"]) if dispatch.enabled() else None
        waiting = own and own["state"] == "waiting"
        child_done = task.get("relation") == "child" and task["status"] == "done"
        if not waiting and not child_done:
            await completion.publish(completion_event or completion.from_task(task, turn_id))
