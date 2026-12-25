"""clarify 底座 —— 让 agent 中途反问用户并阻塞等回复(async 原生)。

原版 hermes 用线程 + threading.Event;vococo 是 anyio 单事件循环,
这里改用 **contextvar 路由 + anyio.Event 阻塞**,更贴合本架构。

流程:
1. 一轮对话开始前,网关(run.py._handle)用 `set_current(session_key, adapter, chat_id)`
   把"当前轮属于哪个会话/聊天"塞进 contextvar —— 会随 await 传进进程内 MCP 工具。
2. agent 调 `ask_user` 工具 → 读 contextvar 拿到 adapter/chat → 用 present_choice 弹按钮,
   然后 `await wait(...)` 阻塞本轮。
3. 用户点按钮(callback = `/clarify <id> <idx>`)或直接打字回复 → 网关在**拿会话锁之前**
   调 `try_resolve()` 解除阻塞(否则原轮占着锁会死锁),工具拿到答案,agent 继续同一轮。

超时:见 config.CLARIFY_TIMEOUT(应 < config.AGENT_TURN_TIMEOUT,这样 clarify 先返回、
本轮不会被外层硬超时直接砍掉)。
"""
from __future__ import annotations

import contextvars
import json
import uuid
from dataclasses import dataclass, field
from typing import Optional

import anyio


@dataclass
class _Ctx:
    session_key: str
    adapter: object  # 有 present_choice / send 的 adapter
    chat_id: object
    turn_id: int | None = None
    model: str = ""
    publish_key: str = ""
    human_web: bool = False  # 仅网关登记当前真人提交，不从后台、补批或重启验证继承。
    # generate_image 在 Web 渠道已自动展示的文件。本轮内 send_image 不得重复发送。
    auto_sent_image_paths: set[str] = field(default_factory=set)


# 当前轮的路由信息(随 contextvar 传进 MCP 工具)
_current: contextvars.ContextVar[Optional[_Ctx]] = contextvars.ContextVar(
    "vococo_clarify_current", default=None
)


@dataclass
class _Pending:
    clarify_id: str
    session_key: str
    choices: list[str]
    event: anyio.Event
    response: Optional[str] = None
    awaiting_text: bool = False  # 无选项(开放式)或用户点了"其他" → 下一条文字即答案
    notice_id: Optional[str] = None  # 对应的铃铛通知(memory/notices.py);超时后仍可事后处理
    dismissed: bool = False


_pending: dict[str, _Pending] = {}
_by_session: dict[str, list[str]] = {}


# ── 轮上下文(网关侧设置)──
def set_current(session_key: str, adapter: object, chat_id: object,
                turn_id: int | None = None, *, publish_key: str = "", human_web: bool = False) -> contextvars.Token:
    return _current.set(_Ctx(session_key, adapter, chat_id, turn_id, publish_key=publish_key, human_web=human_web))


def reset_current(token: contextvars.Token) -> None:
    try:
        _current.reset(token)
    except (ValueError, LookupError):
        pass


_source_current: contextvars.ContextVar[Optional[_Ctx]] = contextvars.ContextVar(
    "vococo_library_source", default=None
)


def get_context() -> Optional[_Ctx]:
    return _source_current.get() or _current.get()


def current() -> Optional[_Ctx]:
    ctx = _current.get()
    if ctx is None:
        return None
    source = get_context()
    return source if source and source.session_key == ctx.session_key else ctx


def bind_turn(session_key: str, turn_id: int, *, model: str = "") -> contextvars.Token:
    ctx = current()
    adapter = ctx.adapter if ctx and ctx.session_key == session_key else background_adapter()
    chat_id = ctx.chat_id if ctx and ctx.session_key == session_key else session_key
    publish_key, human_web = '', False
    if ctx and ctx.session_key == session_key:
        publish_key, ctx.publish_key = ctx.publish_key, ''
        human_web = ctx.human_web
    return _source_current.set(_Ctx(session_key, adapter, chat_id, turn_id, model,
                                    publish_key=publish_key, human_web=human_web))


def unbind_turn(session_key: str, turn_id: int, token: contextvars.Token) -> None:
    source = _source_current.get()
    if source is not None and source.session_key == session_key and source.turn_id == turn_id:
        source.turn_id = None
    _source_current.reset(token)


# ── 全局在跑会话登记 —— 供"重启会不会连坐其他会话"这类检查用 ──────────────────
# 与上面的 _current(contextvar,只有当前任务自己可见)不同,这里是【进程内全局可见】
# 的登记表:任何会话开轮/收工都在此登记/注销,别处(如 restart_self)才能查到
# "除我之外还有谁的轮次正在跑"。同时落一份到磁盘,供 deploy/restart.sh 这类
# 进程外的脚本读取(尽力而为,写失败不影响主流程)。
_active_sessions: set[str] = set()


def mark_active(session_key: str) -> None:
    _active_sessions.add(session_key)
    _dump_active_sessions()


def mark_inactive(session_key: str) -> None:
    _active_sessions.discard(session_key)
    _dump_active_sessions()


def clear_active_sessions_after_restart() -> None:
    """新进程启动时清掉上个进程遗留的“运行中”标记。"""
    _active_sessions.clear()
    _dump_active_sessions()


def other_active_sessions(exclude_key: str) -> list[str]:
    """除 exclude_key 外,当前仍有轮次在跑的会话 key(重启前的连坐风险提示用)。"""
    return sorted(k for k in _active_sessions if k != exclude_key)


def _dump_active_sessions() -> None:
    try:
        from .. import config

        path = config.DATA_DIR / "active_sessions.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(_active_sessions)), encoding="utf-8")
    except Exception:
        pass


# ── 主动推送桥(让进程内工具能发消息到任意 platform:chat)──
_push_fn = None  # 由 GatewayRunner 注册: async (platform, chat_id, text) -> None


def register_push(fn) -> None:
    global _push_fn
    _push_fn = fn


async def push(platform: str, chat_id, text: str) -> bool:
    if _push_fn is None:
        return False
    await _push_fn(platform, chat_id, text)
    return True


# ── 后台任务审批的弹窗通道 ──
# 后台任务(cron/语音派活/独立会话)没有 _current 轮上下文,审批要弹到 Web 端的任务会话
# (conv = task:<id>)里。GatewayRunner 启动时把 WebAdapter 登记在这;没登记(纯 CLI/TUI)
# 就没有后台审批通道,danger 会直接把操作记进待批队列。
_bg_adapter = None


def register_background_adapter(adapter) -> None:
    global _bg_adapter
    _bg_adapter = adapter


def background_adapter():
    return _bg_adapter


# ── 工具侧:登记 + 阻塞等 ──
def register(session_key: str, choices: list[str], notice: Optional[dict] = None) -> _Pending:
    """登记一个待答选项。notice 非空 → 同时记一条铃铛通知(kind/prompt/reason/detail/
    tool/rule),等待结束时自动标成已回答或已超时,超时的仍能在铃铛里事后处理。"""
    p = _Pending(
        clarify_id=uuid.uuid4().hex[:10],
        session_key=session_key,
        choices=list(choices or []),
        event=anyio.Event(),
        awaiting_text=not bool(choices),  # 开放式问题:下一条文字即答案
    )
    if notice:
        try:
            from ..memory import notices

            ctx = current()
            turn_id = notice.get("source_turn_id")
            if turn_id is None and ctx and ctx.session_key == session_key:
                turn_id = ctx.turn_id
            p.notice_id = notices.add(
                session_key=session_key, kind=notice.get("kind", "ask"),
                prompt=notice.get("prompt", ""), options=list(choices or []),
                clarify_id=p.clarify_id, reason=notice.get("reason", ""),
                detail=notice.get("detail", ""), tool=notice.get("tool", ""),
                rule=notice.get("rule"), source_turn_id=turn_id,
                operation_key=notice.get("operation_key"),
                resume_model=notice.get("resume_model"), resume_sdk=notice.get("resume_sdk"),
            )
        except Exception as exc:  # noqa: BLE001 —— 记通知失败不影响提问本身
            print(f"[clarify] 记录通知失败:{exc}", flush=True)
    _pending[p.clarify_id] = p
    _by_session.setdefault(session_key, []).append(p.clarify_id)
    return p


async def wait(clarify_id: str, timeout: float) -> Optional[str]:
    """阻塞到被解除或超时。返回答案字符串,或 None(超时/取消)。"""
    p = _pending.get(clarify_id)
    if p is None:
        return None
    try:
        with anyio.move_on_after(timeout) as scope:
            await p.event.wait()
    finally:
        # 外层取消(任务被停 / hook 被掐)也要收尾,否则铃铛里这条永远卡在「等你回答」
        _drop(clarify_id)
        _settle_notice(p, timed_out=scope.cancelled_caught)
    return p.response


def is_waiting(clarify_id: str) -> bool:
    """这个选项本进程里还有人在等吗(没人等的 pending 通知是孤儿,应当按已超时处理)。"""
    return clarify_id in _pending


def waiting_ids() -> list[str]:
    return list(_pending)


def _settle_notice(p: _Pending, *, timed_out: bool = False) -> None:
    """只有待答通知才需要收尾；不能把已经忽略的条目改回超时。"""
    if not p.notice_id or p.dismissed:
        return
    try:
        from ..memory import notices

        if p.response:
            notices.set_status(p.notice_id, "answered", p.response, expected="pending")
        else:
            from ..tools.danger import PUBLISH_REASON

            publish_timeout = timed_out and (notices.get(p.notice_id) or {}).get('reason') == PUBLISH_REASON
            notices.set_status(p.notice_id, "expired", '等待超时' if publish_timeout else None, expected="pending")
    except Exception as exc:  # noqa: BLE001
        print(f"[clarify] 更新通知失败:{exc}", flush=True)


def dismiss_ask(clarify_id: str | None, notice_id: str) -> bool:
    """忽略一条待答提问，不提交答案；已经收到答案时不覆盖。"""
    from ..memory import notices

    p = _pending.get(clarify_id) if clarify_id else None
    if p is not None and (p.notice_id != notice_id or p.event.is_set()):
        return False
    if not notices.set_status(notice_id, "dismissed", expected="pending"):
        return False
    if p is not None:
        p.dismissed = True
        _drop(p.clarify_id)
        p.event.set()
    return True


def abandon(clarify_id: str) -> None:
    """选项没能发出去(present_choice 失败)、也没人会 wait:清掉登记,通知记为 expired
    (你没看到,但事情还等着处理,留在铃铛里)。"""
    p = _pending.get(clarify_id)
    _drop(clarify_id)
    if p is not None:
        p.response = None
        _settle_notice(p)


def _drop(clarify_id: str) -> None:
    p = _pending.pop(clarify_id, None)
    if p is None:
        return
    ids = _by_session.get(p.session_key)
    if ids and clarify_id in ids:
        ids.remove(clarify_id)
        if not ids:
            _by_session.pop(p.session_key, None)


# ── 网关侧:解除阻塞 ──
def resolve(clarify_id: str, response: str) -> bool:
    p = _pending.get(clarify_id)
    if p is None:
        return False
    p.response = str(response) if response is not None else ""
    p.event.set()
    return True


def resolve_only_pending(session_key: str, clarify_id: str, answer: str) -> bool:
    p = _pending.get(clarify_id)
    if (_by_session.get(session_key) != [clarify_id] or not p or p.event.is_set()
            or answer not in p.choices):
        return False
    return resolve(clarify_id, answer)


def resolve_current_button(session_key: str, clarify_id: str, token: str) -> bool:
    """只解除本会话仍在等待的按钮，不触发迟到操作或接受任意文本。"""
    pending = _pending.get(clarify_id)
    if not pending or not token.isascii() or not token.isdigit() or len(token) > 2:
        return False
    index = int(token)
    return index < len(pending.choices) and resolve_only_pending(session_key, clarify_id, pending.choices[index])


def has_pending(session_key: str) -> bool:
    return bool(_by_session.get(session_key))


def mark_awaiting_text(clarify_id: str, *, session_key: str | None = None) -> bool:
    """用户点了「其他」→ 标记等待打字。"""
    p = _pending.get(clarify_id)
    if p is None or (session_key is not None and p.session_key != session_key):
        return False
    p.awaiting_text = True
    return True


def resolve_button(clarify_id: str, token: str, *, session_key: str | None = None) -> bool:
    """按钮点击:token 是选项序号(0-based)→ 映射成选项文本后解除。"""
    p = _pending.get(clarify_id)
    if p is None or (session_key is not None and p.session_key != session_key):
        return False
    if token.isdigit() and p.choices and 0 <= int(token) < len(p.choices):
        return resolve(clarify_id, p.choices[int(token)])
    return resolve(clarify_id, token)


def _oldest(session_key: str) -> Optional[_Pending]:
    for cid in _by_session.get(session_key, []):
        p = _pending.get(cid)
        if p is not None:
            return p
    return None


def _coerce(p: _Pending, text: str) -> str:
    """把'2'或选项原文映射成规范选项文本;否则原样返回(自定义答案)。"""
    t = text.strip()
    if p.choices:
        if t.isdigit():
            i = int(t) - 1
            if 0 <= i < len(p.choices):
                return p.choices[i]
        for c in p.choices:
            if t.casefold() == c.strip().casefold():
                return c.strip()
    return t


def resolve_text_for_choice(session_key: str, clarify_id: str, text: str) -> bool:
    """文本回答用明确的会话和编号，不把迟到的回答投给下一条提问。"""
    p = _pending.get(clarify_id)
    if p is None or p.session_key != session_key or not p.awaiting_text or not text.strip():
        return False
    return resolve(clarify_id, _coerce(p, text))


def resolve_text_for_session(session_key: str, text: str, *, awaiting_text_only: bool = False) -> bool:
    """用户直接打字回复 → 解除该会话最老的待答 clarify。"""
    p = _oldest(session_key)
    if p is None or (awaiting_text_only and not p.awaiting_text):
        return False
    return resolve(p.clarify_id, _coerce(p, text))


def clear_session(session_key: str) -> int:
    """取消该会话所有待答(轮结束/新会话时调,免得阻塞线永远挂着)。"""
    ids = list(_by_session.pop(session_key, []) or [])
    n = 0
    for cid in ids:
        p = _pending.pop(cid, None)
        if p is not None:
            p.response = p.response or ""
            p.event.set()
            n += 1
    return n
