"""GatewayRunner —— 一个常驻进程跑所有 adapter 收发 + 调度器。

- 每个 adapter 的 receive() 入站消息 → _dispatch(命令 or converse)
- 主动推送(cron)经 push(platform, chat_id) 走对应 adapter.send
- 这是 launchd 常驻的入口(vococo serve)
"""
from __future__ import annotations

import os
import asyncio

import anyio

from .. import config
from ..core import tasks as bg_tasks, worktree
from ..core.repository_locks import session_lease
from ..cron.scheduler import run_scheduler
from ..memory import notices, session_store
from ..tools import selfops
from . import clarify, core, notice_actions, settings_store
from .adapters.base import Adapter, Incoming


class GatewayRunner:
    def __init__(self, adapters: list[Adapter]):
        self.adapters: dict[str, Adapter] = {a.platform: a for a in adapters}
        self.models: dict[str, str] = {}  # 每会话模型覆盖(/model 切换)
        self._locks: dict[str, anyio.Lock] = {}  # 每会话一把锁:同会话串行
        self._pending_dispatch: dict[str, int] = {}
        self._tg: anyio.abc.TaskGroup | None = None  # nursery,用于并发派发
        self._cancel_scopes: dict[str, anyio.CancelScope] = {}  # 每会话当前轮 CancelScope
        self._turn_finished: dict[str, anyio.Event] = {}  # 当前轮收尾信号,删除会话时等待它退出
        self._restart_resends = anyio.CapacityLimiter(2)

    async def push(self, platform: str, chat_id, text: str) -> None:
        adapter = self.adapters.get(platform)
        if adapter is not None:
            await adapter.send(chat_id, text)

    async def deliver_completion_copy(self, platform: str, chat_id, text: str) -> None:
        adapter = self.adapters.get(platform)
        if adapter is None:
            raise RuntimeError(f"结果副本通道不可用:{platform}")
        if platform == "web":
            await adapter.send(chat_id, text, notify=False)
        else:
            await adapter.send(chat_id, text)

    def _lock_for(self, key: str) -> anyio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = anyio.Lock()
            self._locks[key] = lock
        return lock

    def session_busy(self, session_key: str, *, include_web_queue: bool = True) -> bool:
        lock = self._locks.get(session_key)
        web_adapter = self.adapters.get("web")
        return bool((lock and lock.locked()) or self._pending_dispatch.get(session_key)
                    or (include_web_queue and web_adapter and getattr(web_adapter, "has_queued", lambda _: False)(session_key)))

    def cancel_turn(self, session_key: str) -> bool:
        """取消某会话当前正在进行的 AI 回复轮次;返回是否找到并取消了。"""
        from ..core import dispatch, task_runner

        if goal := (bg_tasks.active_inline_goal(session_key) or bg_tasks.paused_inline_goal(session_key)):
            return task_runner.cancel(goal['id'])
        stopped_children = False
        if dispatch.enabled() and session_store.get_chat_engine(session_key) != "free":
            stopped_children = dispatch.cancel_session(session_key)
        scope = self._cancel_scopes.get(session_key)
        if scope is not None:
            session_store.mark_outbox_cancelled(session_key)
            scope.cancel()
            return True
        return stopped_children

    async def cancel_and_wait_turn(
        self, session_key: str, timeout: float = 10.0
    ) -> tuple[bool, bool]:
        """取消普通对话并等待其收尾，返回(原本是否运行, 是否已收尾)。

        删除会话不能只发 cancel 后立刻删库：旧流仍可能继续刷 draft/finish。超时
        时调用方必须拒绝删除，避免 Agent 还在执行工具却被用户误以为已经停止。
        """
        from ..core import task_runner

        goal = bg_tasks.active_inline_goal(session_key) or bg_tasks.paused_inline_goal(session_key)
        if goal:
            task_runner.cancel(goal['id'])
        scope = self._cancel_scopes.get(session_key)
        lock = self._lock_for(session_key)
        was_running = bool(goal or scope is not None or lock.locked())
        if scope is not None:
            session_store.mark_outbox_cancelled(session_key)
            scope.cancel()
        with anyio.move_on_after(timeout) as timeout_scope:
            async with lock:
                if goal:
                    async with session_lease(session_key):
                        pass
        return was_running, not timeout_scope.cancel_called

    def update_model_cache(self, session_key: str, model: str) -> None:
        """同步更新内存中的模型缓存;UI 切模型时由 WebAdapter 回调触发。"""
        self.models[session_key] = model

    async def _dispatch(self, adapter: Adapter, inc: Incoming) -> None:
        if inc.restart_retry:
            # 等名额时不占会话锁，但保留待派发计数，避免后续消息超车。
            async with self._restart_resends:
                await self._dispatch_ready(adapter, inc)
        else:
            await self._dispatch_ready(adapter, inc)

    async def _dispatch_ready(self, adapter: Adapter, inc: Incoming) -> None:
        from ..core import dispatch, task_runner
        from ..tools import sessions

        pending = self._pending_dispatch.get(inc.session_key, 0) - 1
        if pending > 0:
            self._pending_dispatch[inc.session_key] = pending
        else:
            self._pending_dispatch.pop(inc.session_key, None)
        key = inc.session_key
        source, receipt, remote_key = (None, None, None) if inc.restart_retry else sessions.delivery_receipt(key, inc.text)
        outcome = "未确认执行结果，请在目标会话核对后再重试。"
        restart = False
        try:
            # 入队后也可能出现待答问题，跨会话指令不能变成审批/提问的答案。
            automatic = bool((inc.source_access or {}).get("dispatch_resume"))
            if automatic and not dispatch.valid_resume(inc.session_key, inc.source_access):
                return
            queued = not inc.restart_retry and sessions.is_queued_instruction(inc.session_key, inc.text)
            if queued and (clarify.has_pending(inc.session_key)
                           or inc.session_key in clarify._active_sessions
                           or task_runner.session_busy(inc.session_key)
                           or self._lock_for(inc.session_key).locked()):
                if automatic:
                    dispatch.defer_resume(inc.session_key, inc.source_access)
                else:
                    outcome = "未执行：目标忙碌或正在等待用户回答，请处理后重试。"
                    await adapter.send(inc.chat_id, f"跨会话指令{outcome}")
                return
            result = await self._dispatch_one(adapter, inc)
            if inc.outbox:
                try:
                    adapter.finish_outbox(inc)
                except Exception as exc:
                    print(f"[gateway] 待发送回执未能结清: {exc}", flush=True)
            if result is not None:
                text, restart = result
                outcome = text or outcome
        finally:
            if not inc.restart_retry:
                sessions.dispatch_finished(key, inc.text)
            dispatch.fail_resume(key, inc.source_access)
            if remote_key:
                from .brain_routes import record_history_outcome

                try:
                    record_history_outcome(remote_key, key, outcome)
                except Exception:
                    print("[续接] 外部回执未能持久化", flush=True)
            if source:
                self._continuation_receipt(adapter, source, key, receipt, outcome)
        # 来源回执和轮次均持久化之后，才能消费退出请求。
        if restart:
            await selfops.exit_for_restart(adapter, inc.chat_id, key)

    def _continuation_receipt(self, adapter: Adapter, source: str, target: str,
                              receipt: str, outcome: str) -> None:
        if adapter.platform != "web" or session_store.is_deleted_web_session(source):
            return
        if not session_store.find_session(source):
            return
        text = f"续接回执（`{target}`）：{outcome}"
        try:
            session_store.append_external(source, text, f"continuation:{receipt}")
            sync = getattr(adapter, "sync_external_result", None)
            if sync is not None:
                sync(source)
        except Exception:
            # 回执投递失败不能覆盖目标轮的执行结果。
            print("[续接] 来源回执未完整送达", flush=True)

    async def _dispatch_one(self, adapter: Adapter, inc: Incoming) -> tuple[str | None, bool] | None:
        wait_open = getattr(adapter, "wait_session_open", None)
        if wait_open is not None and not await wait_open(inc.session_key):
            return "未执行：目标会话已关闭。", False
        # clarify 回复必须在【拿锁前】拦截:发起 ask_user 的那一轮还占着会话锁、
        # 阻塞等回答,若这里再去抢同一把锁就死锁。
        from ..tools import sessions

        automatic = bool((inc.source_access or {}).get("dispatch_resume"))
        queued = not inc.restart_retry and sessions.is_queued_instruction(inc.session_key, inc.text)
        if (not (automatic or queued or inc.retry_turn or inc.outbox)
                and session_store.get_chat_engine(inc.session_key) != "free"
                and await self._try_clarify(adapter, inc)):
            return None
        # 同一会话排队串行(防并发写库/串消息),不同会话并发互不阻塞。
        # 整体 try 兜底:start_soon 的子任务若抛异常会炸掉 nursery。
        while True:
            async with self._lock_for(inc.session_key):
                if not getattr(adapter, "session_closing", lambda _: False)(inc.session_key):
                    if automatic:
                        from ..core import dispatch

                        if not dispatch.valid_resume(inc.session_key, inc.source_access):
                            return
                        if clarify.has_pending(inc.session_key) or inc.session_key in clarify._active_sessions:
                            dispatch.defer_resume(inc.session_key, inc.source_access)
                            return
                    try:
                        outcome = await self._handle(adapter, inc)
                    except Exception as e:
                        from ..core.task_runner import ForegroundBusy

                        try:
                            await adapter.send(inc.chat_id, f"⚠️ 出错了:{e}")
                        except Exception:
                            pass
                        outcome = str(e) if isinstance(e, ForegroundBusy) else "执行异常，请到目标会话核对结果后再重试。"
                    break
            if wait_open is None or not await wait_open(inc.session_key):
                return
        return outcome, selfops.pop_restart_pending(inc.session_key) is not None

    async def _try_clarify(self, adapter: Adapter, inc: Incoming) -> bool:
        """把入站消息当作对某个待答 clarify 的回答来消费;消费了返回 True。"""
        text = (inc.text or "").strip()
        key = inc.session_key
        if bg_tasks.active_inline_goal(key) and not (inc.platform == 'web' and inc.manual_web and not inc.source_access):
            return False  # 自动注入与旧通知补答不能回答目标当前的提问。
        if text.startswith("/clarify "):
            parts = text.split(maxsplit=3)
            if len(parts) >= 3:
                cid, tok = parts[1], parts[2]
                if tok == "text":
                    if len(parts) == 4:
                        clarify.resolve_text_for_choice(key, cid, parts[3])
                elif tok == "other":
                    from ..memory import chats

                    if not clarify.mark_awaiting_text(cid, session_key=key):
                        await self._clarify_feedback(adapter, inc, await self._late_click(cid, tok, session_key=key))
                    elif adapter.platform != "web" or chats.mode(key) != "chat":
                        await adapter.send(inc.chat_id, "好,直接打字回答就行。")
                elif not clarify.resolve_button(cid, tok, session_key=key):
                    await self._clarify_feedback(adapter, inc, await self._late_click(cid, tok, session_key=key))
            return True
        if not text.startswith("/") and clarify.has_pending(key):
            if inc.images or inc.audios or inc.files or inc.videos:
                return False  # 带附件是下一条消息，不能当作待批问题的文本回答。
            clarify.resolve_text_for_session(key, text)
            return True
        return False

    async def _clarify_feedback(self, adapter: Adapter, inc: Incoming, text: str) -> None:
        parallel = getattr(adapter, 'send_parallel_reply', None)
        if parallel and bg_tasks.active_inline_goal(inc.session_key):
            session_store.append(inc.session_key, '', text, replay_excluded=True)
            parallel(inc.chat_id, text)
        else:
            await adapter.send(inc.chat_id, text)

    async def _late_click(self, clarify_id: str, token: str, *, session_key: str | None = None) -> str:
        """点了已经超时的旧按钮:按铃铛的事后处理逻辑,把选择补回原会话(见 notice_actions)。"""
        n = notices.by_clarify(clarify_id)
        if n is not None and session_key is not None and n["session_key"] != session_key:
            return "(此选择不属于当前会话)"
        if n is None or n["status"] not in ("pending", "expired"):
            return "(这个选择已经处理过了)"
        if token == "other":
            if bg_tasks.active_inline_goal(n['session_key']):
                return '旧提问已结束；请只回答持续目标当前正在等待的问题。'
            return "直接在这里打字回答,我会带着上下文接着做。"
        label = notice_actions.label_for_token(n, token)
        if label is None:
            return "(这个选择已过期)"
        res = await notice_actions.act(n["id"], label)
        if not res.get("ok"):
            return f"(没处理成:{res.get('error')})"
        return res["message"] if n["kind"] == "approval" else f"已按你选的「{label}」接着处理。"

    async def _handle(self, adapter: Adapter, inc: Incoming) -> str | None:
        active = bg_tasks.active_inline_goal(inc.session_key) or bg_tasks.paused_inline_goal(inc.session_key)
        if active and not session_store.is_deleted_web_session(inc.session_key):
            return await self._handle_while_goal(adapter, inc, active)
        async with session_lease(inc.session_key):
            if session_store.is_deleted_web_session(inc.session_key):
                return "未执行：目标会话已删除。"
            return await self._handle_with_workspace(adapter, inc)

    async def _handle_while_goal(self, adapter: Adapter, inc: Incoming, active: dict) -> str:
        from ..core import goals

        key = inc.session_key
        words = inc.text.split(None, 1)
        paused = active['status'] == 'paused'
        reply = ('持续目标已暂停，回复「继续」即可接着做；要停止可用 `/goal cancel`。' if paused else
                 '持续目标仍在执行。用 `/goal` 查看，或用 `/goal cancel` 停止后继续聊天。')
        offers = []
        if inc.outbox and paused and goals.wants_resume(inc.text):
            inc.outbox.error = '队列里的旧消息不会恢复任务；请在当前会话回复「继续」。'
        if (inc.platform == 'web' and inc.manual_web and not inc.source_access and not inc.retry_turn
                and not inc.outbox and not (inc.images or inc.audios or inc.files or inc.videos)):
            arg = None
            if words and words[0].lower() == '/goal':
                arg = words[1].strip() if len(words) == 2 else ''
            elif paused and goals.wants_resume(inc.text):
                arg = 'resume'
            if arg in ('', 'cancel', 'resume') or (paused and arg is not None
                    and (goals.wants_resume(arg) or goals.scope_confirmation(arg))):
                model = session_store.get_chosen_model(key) or config.MODEL
                reply = goals.command(arg, key, model, inc.chat_id, offer_scope=offers.append)
        if parallel := getattr(adapter, 'send_parallel_reply', None):
            session_store.append(key, inc.text, reply, replay_excluded=True)
            parallel(inc.chat_id, reply)
        else:
            await adapter.send(inc.chat_id, reply)
        if offers:
            offer = offers[0]
            await adapter.present_choice(inc.chat_id, core.Choice(
                prompt=offer.prompt, options=[(offer.command, '继续此目标'), ('/goal', '暂不继续')],
            ))
        return reply

    async def _handle_with_workspace(self, adapter: Adapter, inc: Incoming) -> str | None:
        from ..tools import sessions

        key = inc.session_key
        if inc.chat_engine_route is not None:
            current_route = (session_store.get_chat_engine(key), session_store.engine_context(key).get("segment"))
            if inc.chat_engine_route != current_route:
                await adapter.send(inc.chat_id, "引擎或上下文已变化，排队消息未发送，请确认后重试。")
                return "引擎或上下文已变化，消息未发送。"
        if not inc.restart_retry and sessions.is_queued_instruction(key, inc.text):
            agy_scope = (inc.source_access or {}).get("agy_continuation")
            if clarify.has_pending(key):
                error = "目标正在等用户回答。"
            elif agy_scope and not sessions.agy_delivery_matches(key, inc.source_access):
                error = "目标 Antigravity 模型或上下文已变化，请重新发起续接。"
            else:
                error = sessions.native_delivery_error(key, allow_agy_native=bool(agy_scope))
            if error:
                await adapter.send(inc.chat_id, f"跨会话续接未执行：{error}")
                return f"未执行：{error}"
        task = bg_tasks.task_for_session(key)
        if task and task.get('kind') == 'goal':
            reply = '持续任务会话只展示执行记录；请在来源会话使用 /goal 查看或取消。'
            await adapter.send(inc.chat_id, reply)
            return reply
        # 人工续聊链路:用户手动给这个会话发消息 = 重新激活它(归档只该滤掉静默
        # 会话)——自动取消归档,任何会话(web: 普通对话 / task: 后台任务)一视同仁,
        # 否则归档中的会话在侧边栏「工作中」过滤下不可见,续聊完也找不到
        # (见 web_static/sidebar.js buildVoiceTaskRow/buildConvRow 的 convFilter)。
        if not inc.restart_retry:
            session_store.set_conv_archived(key, False)
        if not inc.restart_retry and not core.is_command(inc.text):
            try:
                notices.close_asks_for_session(key)
            except Exception as exc:  # noqa: BLE001
                print(f"[通知] 关闭旧提问失败:{exc}", flush=True)
        # 普通会话以 DB(chosen_model)为准；定时任务优先读编辑页配置再同步 DB。
        # 内存 self.models 只是本进程镜像，每轮刷新 ——
        # 否则 switch_model 这类只写 DB 的切换,下一轮仍读到内存旧值,切了不生效。
        stored = session_store.get_chosen_model(key)
        from ..cron.scheduler import model_for_session

        job_model = model_for_session(key)
        if job_model is not None:
            # 先解析默认模型再比较，避免空值来回切换清掉相同模型的 SDK 上下文。
            job_model = job_model or settings_store.get_web_default_model() or config.MODEL
            if stored != job_model:
                session_store.set_chosen_model(key, job_model)
            stored = job_model
        if stored:
            self.models[key] = stored
            model = stored
        else:
            # DB 空 = 本会话从没锁过模型,或用户"恢复默认"显式清掉了覆盖 ——
            # 两种情况都走回落链,不能沿用内存里的过期镜像(/model 切过又被清空的
            # 场景镜像已失效)。回落"这个端上次用的默认模型"/全局默认,并【立即
            # 锁定】为本会话的 chosen_model —— 否则默认模型一变,把已经用过模型
            # 的老会话也带跑(缓存/上下文都对不上了)。锁定后,默认模型的变化只
            # 影响真正还没用过模型的全新会话。
            model = settings_store.get_web_default_model() if inc.platform == "web" else ""
            model = model or config.MODEL
            session_store.set_chosen_model(key, model)
            self.models[key] = model
        if inc.retry_turn is not None:
            from ..core import task_runner

            turn_id, expected_model, segment = inc.retry_turn
            context = session_store.engine_context(key)
            if (model != expected_model or context.get("segment") != segment
                    or turn_id <= context.get("cutoff", 0)
                    or session_store.retry_text(key, turn_id, model) != inc.text
                    or clarify.has_pending(key) or task_runner.session_busy(key)):
                await adapter.send(inc.chat_id, "重新生成未执行：原轮、模型或会话状态已变化。原记录保留。")
                return
        if inc.restart_retry and (
            job_model is not None or not core.supports_web_resend(bg_tasks.task_for_session(key))
            or session_store.get_chat_engine(key) != "sdk" or core.is_command(inc.text)
        ):
            return "当前会话不是普通网页任务，未重发。"
        compact_flag = False  # /compact 命令:不短路,走下方 converse 的压缩轮
        if core.is_command(inc.text):
            if inc.text.split(None, 1)[0].lower() == '/goal':
                from ..core import goals

                words = inc.text.split(None, 1)
                if inc.platform != 'web' or not inc.manual_web:
                    reply = '持续任务只支持在 Vococo 网页聊天中直接发起。'
                elif inc.images or inc.audios or inc.files or inc.videos:
                    reply = '`/goal` 和附件请分开发送。'
                else:
                    reply = goals.command(words[1] if len(words) == 2 else '', key, model, inc.chat_id)
                if reply == goals.STARTED:
                    session_store.append(key, inc.text, '', replay_excluded=True)
                    return reply  # 开启说明随持续回复流出，不另发一条结束气泡。
                outcome = core.CommandOutcome(reply=reply)
            else:
                outcome = core.handle_command(inc.text, key, model)
            compact_flag = outcome.compact
            # handled=False 且没回复 = 不是系统命令(比如 "/skill名"),原样当成
            # 普通消息往下走交给 agent;真正的未知命令仍带 reply,走下面短路分支。
            if outcome.handled or outcome.reply:
                if outcome.new_model:
                    self.models[key] = outcome.new_model
                    if inc.platform == "web":
                        # 先冻结所有老会话已经在用的模型,再改全局默认——顺序不能反,
                        # 否则中间有窗口期:老会话下一轮读到的已经是改完的新默认。
                        session_store.backfill_chosen_models()
                        if not session_store.engine_context(key) and not session_store.agy_native_session(key):
                            settings_store.set_web_default_model(outcome.new_model)
                if outcome.choice is not None:
                    await adapter.present_choice(inc.chat_id, outcome.choice)
                    # 持久化选择文本,刷新页面不丢(仅 SSE 推的一次性事件,不进 DB 就会空白)
                    session_store.append(key, inc.text, outcome.choice.prompt, replay_excluded=True)
                elif outcome.reply:
                    await adapter.send(inc.chat_id, outcome.reply)
                    # 持久化命令回复,刷新页面不丢
                    session_store.append(key, inc.text, outcome.reply, replay_excluded=True)
                if outcome.reset_history and session_store.get_chat_engine(key) == "free":
                    if route_changed := getattr(adapter, "chat_route_changed", None):
                        route_changed(str(inc.chat_id))
                if not compact_flag:
                    return
        # 后台任务续聊要回到任务自己的 worktree。绑定丢失时重新确保隔离;若 Git 项目
        # 无法建 worktree 会直接中止，不能把续聊回退到任务原始项目根。
        cwd_override = None
        is_explicit_project_override = None
        row = bg_tasks.task_for_session(key)
        from . import agy_trial, codex_native

        if codex_native.is_native_model(inc.agy_trial_model or model) and (
            row is not None or job_model is not None or not codex_native.accepts_session(key)
        ):
            await adapter.send(inc.chat_id, "Codex 原生仅支持在普通网页会话手动发送。", notify=False)
            return
        if (row is not None or job_model is not None) and agy_trial.is_trial_model(inc.agy_trial_model or model):
            await adapter.send(inc.chat_id, "Antigravity 试用不支持任务会话，请先切换模型。", notify=False)
            return
        if row is not None:
            cwd_override = row.get("review_cwd") if row.get("execution_profile") == "review" else await worktree.execution_cwd_for_task(row["cwd"], row["id"])
            is_explicit_project_override = bool(row.get("cwd_explicit"))
        allow_agy_trial = bool(inc.agy_trial_model and inc.agy_trial_model == model
                               and row is None and job_model is None)
        # 请求入队后切模型：拒绝旧请求，不把它悄悄交给新供应商。
        model = inc.agy_trial_model or model
        outbox_hooks = {}
        if delivery := inc.outbox:
            def before_turn():
                current = session_store.get_chosen_model(key) or settings_store.get_web_default_model() or config.MODEL
                segment = session_store.engine_context(key).get("segment")
                if model == current == delivery.model and segment == delivery.segment:
                    return True
                delivery.error = "模型或上下文已变化，请取消后重新发送。"
                return False

            outbox_hooks = {"before_turn": before_turn,
                            "on_turn_started": lambda turn_id: adapter.start_outbox(inc, turn_id),
                            "outbox_id": delivery.id, "resend_of": delivery.recovery_of}
        # 设置本轮路由上下文(供 ask_user 工具反问时找到该发给谁),随 contextvar 传入工具
        human_web = (inc.platform == "web" and inc.manual_web and not inc.source_access and not inc.retry_turn
                     and not (inc.outbox and inc.outbox.recovery_of))
        token = clarify.set_current(key, adapter, inc.chat_id, publish_key=inc.publish_key, human_web=human_web)
        clarify.mark_active(key)  # 全局登记"我在跑了",供 restart_self 等查"还有谁没结束"
        scope = anyio.CancelScope()
        finished = anyio.Event()
        self._cancel_scopes[key] = scope
        self._turn_finished[key] = finished
        reply = None
        try:
            with scope:
                try:
                    with anyio.fail_after(config.AGENT_TURN_TIMEOUT):  # 单轮硬超时(含等 clarify)
                        reply = await core.converse(
                            key, inc.text, model, adapter.make_sink(inc.chat_id),
                            images=inc.images, audios=inc.audios, files=inc.files,
                            videos=inc.videos,
                            store_user=inc.store_text, cwd_override=cwd_override,
                            is_explicit_project_override=is_explicit_project_override,
                            compact=compact_flag, source_access=inc.source_access,
                            allow_agy_trial=allow_agy_trial,
                            codex_session_refs=inc.codex_session_refs, allow_interrupt=not (inc.retry_turn or inc.outbox),
                            manual_web=inc.manual_web, **outbox_hooks,
                        )
                except TimeoutError:
                    return "目标执行超时，请先核对已有结果，不要直接重发。"
        finally:
            self._cancel_scopes.pop(key, None)
            if self._turn_finished.get(key) is finished:
                self._turn_finished.pop(key, None)
            finished.set()
            clarify.mark_inactive(key)
            clarify.reset_current(token)
            clarify.clear_session(key)  # 轮结束,取消任何还挂着的 clarify
        if reply is None:
            return "未生成完整回复，请到目标会话核对。"
        if reply.is_error:
            return "目标执行报错，请到目标会话核对详情。"
        return "目标已生成回复，请到目标会话查看。"

    async def _serve(self, adapter: Adapter) -> None:
        # 监督:adapter 整体挂了也只重启它自己,不连累调度器/其它 adapter
        while True:
            try:
                async for inc in adapter.receive():
                    # 并发派发:慢会话不再卡住同平台其它会话(同会话串行仍由 per-session 锁保证)
                    if self._tg is not None:
                        self._pending_dispatch[inc.session_key] = self._pending_dispatch.get(inc.session_key, 0) + 1
                        self._tg.start_soon(self._dispatch, adapter, inc)
                    else:
                        await self._dispatch(adapter, inc)
            except Exception as e:
                print(f"[gateway] adapter {adapter.platform} 异常,5s 后重启: {e}")
                await anyio.sleep(5)

    def _recover_interrupted_turns(self) -> None:
        from ..core import task_runner

        task_runner.pause_interrupted_goal_writes()
        queued_goals = {tid: (row['session_key'], row['id']) for row in bg_tasks.recoverable_goal_replies()
                        if (tid := bg_tasks.goal_state(row).get('turn_id'))}
        interrupted = session_store.recover_interrupted_turns(queued_goals=queued_goals)
        if interrupted:
            print(f"⚠️ 已收尾 {len(interrupted)} 条被重启中断的回复", flush=True)

    async def _resume_after_restart(self) -> None:
        """向发起自我重启的会话发送明确保存的验证计划。"""
        task = selfops.consume_resume()
        rolled_back = selfops.consume_rollback_flag()  # 无遗书也消费,清掉陈旧标记
        if task is None:
            return
        await anyio.sleep(3)  # 等 adapter 起好(web 端口绑定 / TG 轮询就绪)

        # 语音模式:GatewayRunner 没有 voice adapter, 暂存给 _handle_send 消费
        if task.get("platform") == "voice":
            print("[selfops] 语音还魂:跳过 gateway 派发,等待下次语音消息")
            selfops.save_voice_resume(task, rolled_back)
            return

        adapter = self.adapters.get(str(task.get("platform") or ""))
        if adapter is None:
            print(f"[selfops] 还魂失败:入口 {task.get('platform')} 未启用,验证计划已丢弃")
            return
        inc = Incoming(
            platform=task["platform"],
            chat_id=task["chat_id"],
            text=selfops.build_resume_prompt(task, rolled_back),      # 给模型的完整指令
            store_text=selfops.build_resume_store_text(task, rolled_back),  # 入库/显示的简短系统条
        )
        await self._dispatch(adapter, inc)

    def _install_loop_exception_handler(self) -> None:
        """全局兜底:抓"我们进程自己到底抛了什么异常"的真实证据。

        2026-07-09:hook_0/"Stream closed" 崩溃循环(退出码 51)反复出现,但
        vococo.out.log 里只有 CLI 子进程自己吐的 JS 噪音,从没见过我们 Python
        侧的真实 traceback —— 说明异常大概率是在某个没被 await 的任务里丢出来的
        (比如 SDK 内部的后台读循环 task,或 anyio TaskGroup 之外新建的裸 task),
        走的是 loop 默认异常处理路径,而不是常规 try/except 能兜到的路径。
        标准 asyncio 长驻服务的做法就是自己接管 loop.set_exception_handler,
        这样下次真崩的时候能在日志里留一份完整证据,再据此对症下药 —— 纯增量、
        不改变任何现有行为,不会影响现有对话。
        """
        import asyncio
        import traceback

        def _handler(loop: asyncio.AbstractEventLoop, context: dict) -> None:
            message = context.get("message", "")
            exc = context.get("exception")
            print(f"[asyncio-loop] 未捕获异常: {message}", flush=True)
            if exc is not None:
                print(
                    "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)),
                    flush=True,
                )
            extra = {k: v for k, v in context.items() if k not in ("message", "exception")}
            if extra:
                print(f"[asyncio-loop] 附加上下文: {extra}", flush=True)

        asyncio.get_running_loop().set_exception_handler(_handler)

    async def run(self) -> None:
        from ..core import client_pool, worktree  # 懒加载

        self._install_loop_exception_handler()
        # 先记录本进程实际运行版本；只有存活满窗口才会晋升 stable 并结束重启事务。
        selfops.write_running_revision()
        # active_sessions 是上个进程留给外部重启脚本的尽力标记，新进程不存在那些任务。
        clarify.clear_active_sessions_after_restart()
        notice_actions.startup()
        self._recover_interrupted_turns()
        try:
            n = await asyncio.wait_for(worktree.prune_orphans(), timeout=15)
        except TimeoutError:
            # 清理是兜底，不能因 iCloud/网络盘上的 git 卡住而让整个 Web 服务不上线。
            n = 0
            print("⚠️ 启动清理超时，已跳过；服务继续启动", flush=True)
        if n:
            print(f"🧹 启动清理:回收 {n} 个孤儿 worktree/悬空分支")
        clarify.register_push(self.push)  # 让 send_message 等工具能主动发消息
        # 完成通知统一投递；派发者/额外目标的结果副本不能再触发第二次系统推送。
        from ..core import completion
        from ..voice import notify as voice_notify  # 注册语音状态订阅者

        completion.register_platform_push(self.deliver_completion_copy)
        # 注册取消回调到所有支持的 adapter(如 WebAdapter)。删除会话用等待版，
        # 普通「停止回复」保留原来的立即返回版，避免用户点击后白等。
        for adapter in self.adapters.values():
            if hasattr(adapter, "set_cancel_callback"):
                adapter.set_cancel_callback(self.cancel_turn)
            if hasattr(adapter, "set_cancel_and_wait_callback"):
                adapter.set_cancel_and_wait_callback(self.cancel_and_wait_turn)
        # 注册模型切换回调 + 语音→网页跨端续聊桥接(WebAdapter 专属):语音喊一声
        # 就能让某个 web: 会话继续跑(见 gateway/web_bridge.py、
        # voice/task_tools.py 的 voice_continue_session)
        web_adapter = self.adapters.get("web")
        if web_adapter is not None:
            if hasattr(web_adapter, "voice_turn_lock"):
                web_adapter.voice_turn_lock = self._lock_for
            if hasattr(web_adapter, "set_model_switch_callback"):
                web_adapter.set_model_switch_callback(self.update_model_cache)
            from . import web_bridge

            if hasattr(web_adapter, "outbox_dispatch_busy"):
                web_adapter.outbox_dispatch_busy = lambda key: self.session_busy(key, include_web_queue=False)
            web_bridge.register(web_adapter.inject, self.cancel_turn, web_adapter.inject_by_key, self.session_busy)
            # 后台任务的审批弹窗走 Web 端任务会话(见 tools/danger.py _approve_background)
            clarify.register_background_adapter(web_adapter)
            # 铃铛:通知一有变化就推一帧 SSE,前端据此刷新数字
            notices.set_listener(lambda change: web_adapter._emit({"type": "notices", **change}))
            # Agent:定时结果复制进主会话后推一帧,前端刷新该主会话 / 动态
            from ..memory import agents

            agents.set_listener(lambda conv: web_adapter._emit({"type": "agent_run", "conv": conv}))
        from . import watchdog
        from ..core import proxy_health, token_health, repository_cleanup

        watchdog.start_thread()  # 假死看门狗:循环卡死 → dump 堆栈 → 自杀交 run.sh 拉起
        try:
            async with anyio.create_task_group() as tg:
                self._tg = tg
                for adapter in self.adapters.values():
                    tg.start_soon(self._serve, adapter)
                tg.start_soon(run_scheduler, self.push)
                tg.start_soon(notice_actions.digest_loop)
                tg.start_soon(self._resume_after_restart)
                tg.start_soon(selfops.mark_runtime_stable)
                tg.start_soon(client_pool.sweep_loop)  # 定期回收空闲超时的保温 client
                tg.start_soon(repository_cleanup.sweep_loop)  # 每日回收已收尾会话的仓库空壳
                tg.start_soon(watchdog.beat_loop)  # 在循环里刷心跳,供看门狗线程判卡死
                # 本地 GPT 代理体检:清单缺档/掉线就重启它,救不回来发系统推送(见模块头)
                tg.start_soon(proxy_health.patrol_loop)
                # 订阅令牌探活:被吊销了官方模型全线不可用,以前要等人自己发现
                tg.start_soon(token_health.patrol_loop)
        finally:
            # serve 停止(Ctrl-C/异常):收掉全部保温的 CLI 子进程,不留孤儿
            with anyio.CancelScope(shield=True):
                await client_pool.close_all()


def _raise_fd_limit(target: int = 8192) -> None:
    """把文件句柄软上限抬到 target(硬限更小就以硬限为准)。

    背景(2026-10-21):launchd 拉起的进程默认软上限只有 256,网络抖动引发重连时
    直接 EMFILE——连 cron_jobs.json 都打不开,侧栏整块 500。硬限是 unlimited,
    启动时抬软限即可,子进程(claude CLI)也会继承。
    """
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = target if hard == resource.RLIM_INFINITY else min(target, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
            print(f"[serve] 文件句柄软上限 {soft} → {want}(硬限 {hard})", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[serve] 提升文件句柄上限失败: {exc}", flush=True)


async def run_serve() -> None:
    """组装并启动 gateway(Web + 调度器,按配置挂载)。"""
    _raise_fd_limit()
    adapters: list[Adapter] = []
    if config.WEB_ENABLED:
        from .adapters.web import WebAdapter

        adapters.append(WebAdapter())
    if not adapters:
        print("⚠️  没启用任何入口(Web),本次只跑调度器。")

    await GatewayRunner(adapters).run()
