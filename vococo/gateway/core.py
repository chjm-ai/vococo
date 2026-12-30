"""Gateway 核心 —— 平台无关。

所有入口(Web / TUI)共享:
- 命令注册表(handle_command):/new /clear /model /history /status /help …
- converse():消费 agent 事件流,喂给平台各自的 Sink(渲染层)
- 会话持久化

各平台只需实现 Sink(怎么把事件渲染出去)+ 收发 I/O。
"""
from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from ..core.agent import (
    AgentReply,
    AudioAttachment,
    Compacted,
    Done,
    FileAttachment,
    ImageAttachment,
    TextDelta,
    ThinkingDelta,
    ToolFinished,
    ToolInput,
    ToolStarted,
    UpstreamRetry,
    VideoAttachment,
    effective_context_window,
    _window_ratio,
    sdk_route_fingerprint,
    stream_turn,
)

from ..core.repository_locks import checkout_lease, session_lease
from ..core.session_execution import SharedTurn, stream_run
from ..memory import session_store
from .. import providers


class Sink:
    """渲染层接口 + 状态聚合(平台无关)。

    基类把事件流聚合成可显示状态:思考缓冲、工具进度、正文增量,
    并生成单行状态串(💭 思考中 / 🔧 Read✓ · Bash⏳)。
    子类通常只需实现 render()(把当前状态显示出去),
    各端(TG editMessageText / TUI rich.Live / 将来飞书卡片)复用同一套聚合。
    """

    def __init__(self) -> None:
        self.thinking_buf = ""
        self.answer = ""
        # 每项 {name, id, done, ok, preview, sub_calls};done=False 即进行中
        self.tools: list[dict] = []

    # --- 事件入口(子类一般不覆盖,只覆盖 render)---
    async def turn_saved(self) -> None:
        """用户消息已入库，支持实时更新的平台可覆盖。"""

    async def context_usage(self) -> None:
        """窗口快照已保存，支持用量展示的平台可覆盖。"""

    async def thinking(self, text: str) -> None:
        self.thinking_buf += text
        await self.render()

    async def text(self, text: str) -> None:
        self.answer += text
        await self.render()

    async def tool_started(
        self, name: str, tool_id: str = "", parent_id: str | None = None
    ) -> None:
        if parent_id:
            # 子代理内部的工具:计入所属 Task 项的步数,不单独占一行
            for t in self.tools:
                if t.get("id") == parent_id:
                    t["sub_calls"] = t.get("sub_calls", 0) + 1
                    break
            await self.render()
            return
        self.tools.append(
            {
                "name": name,
                "id": tool_id,
                "done": False,
                "ok": True,
                "preview": "",
                "input": None,
                "sub_calls": 0,
            }
        )
        await self.render()

    async def tool_input(
        self,
        name: str,
        tool_id: str,
        tool_input: dict,
        parent_id: str | None = None,
    ) -> None:
        """收到某工具的完整入参 → 挂到对应工具项上(优先按 id 配对)。

        基类默认只做聚合(供 TUI/TG 复用状态);富渲染(diff/todo/计划卡)由
        Web Sink 覆盖本方法自行推事件。子代理内部工具的入参不聚合。
        """
        if parent_id:
            return
        for t in reversed(self.tools):
            if (tool_id and t.get("id") == tool_id) or (
                not tool_id and t["name"] == name and t.get("input") is None
            ):
                t["input"] = tool_input
                break
        await self.render()

    async def tool_finished(
        self,
        name: str,
        ok: bool,
        preview: str,
        tool_id: str = "",
        detail: str = "",
        parent_id: str | None = None,
        evidence: str | None = None,
    ) -> None:
        if parent_id:  # 子代理内部工具完成:基类不逐项跟踪,只触发刷新
            await self.render()
            return
        # 优先按 tool_id 配对(并行同名工具不会错标),找不到再回退按名字
        target = None
        if tool_id:
            target = next(
                (t for t in self.tools if t.get("id") == tool_id and not t["done"]),
                None,
            )
        if target is None:
            target = next(
                (t for t in self.tools if t["name"] == name and not t["done"]), None
            )
        result = {"done": True, "ok": ok, "preview": preview}
        if evidence is not None:
            result["evidence"] = evidence
        if target is not None:
            target.update(result)
        else:
            self.tools.append({"name": name, "id": tool_id, **result})
        await self.render()

    async def checklist(self, items: list[dict]) -> None:
        """聊天内执行清单；非 Web 通道不额外输出。"""

    async def compacted(self, trigger: str = "") -> None:
        """CLI 自动压缩了上下文。基类只刷新;Web 子类覆盖以推专门事件。"""
        await self.render()

    async def upstream_retry(
        self,
        status: int = 0,
        attempt: int = 0,
        max_retries: int = 0,
        delay_ms: int = 0,
        reason: str = "",
    ) -> None:
        """上游报错、CLI 正在退避重试。基类只刷新;Web 子类覆盖以推专门事件。

        重试期间没有任何正文/工具事件,不告诉用户就会被当成卡死(见 core.agent.UpstreamRetry)。
        """
        await self.render()

    async def done(self, reply: AgentReply, turn_id: int | None = None) -> None:
        if reply.text:
            self.answer = reply.text
        await self.render()

    async def cancelled(self) -> None:
        """用户手动取消当前轮。子类可覆盖以清理状态/通知前端。"""
        await self.render()

    # --- 渲染(子类实现:把当前聚合状态显示出去)---
    async def render(self) -> None: ...

    # --- 状态串 helper(供子类拼装显示)---
    def tools_summary(self) -> str:
        marks = {"pending": "⏳", "ok": "✓", "err": "✗"}
        bits = []
        for t in self.tools:
            key = "pending" if not t["done"] else ("ok" if t["ok"] else "err")
            n = t.get("sub_calls") or 0
            label = f"{t['name']}({n}步)" if n else t["name"]
            bits.append(f"{label}{marks[key]}")
        return " · ".join(bits)

    def status_line(self) -> str:
        """单行状态。有工具→显示工具进度;否则正文未开始时→💭 思考中。"""
        if self.tools:
            return "🔧 " + self.tools_summary()
        if self.thinking_buf and not self.answer:
            return "💭 思考中…"
        return ""


def prepare_turn_attachments(
    turn_id: int, user_text: str, *, images=None, audios=None, files=None, videos=None,
) -> tuple[str, list[FileAttachment]]:
    """附件统一落盘并构造模型输入；任务与聊天保留相同的读取方式。"""
    # 图片落盘 + 文件名入库:让刷新页面后历史里仍能显示这些图(仅落盘,不影响喂模型的 in-memory 版本)
    if images:
        session_store.save_turn_images(turn_id, images)
    # 音频落盘 + 转写文字入库(供回放/历史展示);喂给模型的文字另外拼,不进 stored_user——
    # 道理跟图片一样:附件不该塞进"给人看的那句话"里,只是这次没有原生 block 能装,
    # 只能退化成文字拼接(见 AudioAttachment 类注释)。
    prompt_files = list(files or [])
    if audios:
        session_store.save_turn_audio(turn_id, audios)
        for au in audios:
            user_text += f"\n\n[语音/音频附件:{au.filename}]"
            # 路径必须给:转写失败或要对原始音频再做处理(长音频重跑 ASR、剪辑、抽轨)
            # 时,模型只有原始文件名的话在磁盘上根本找不到,只会去猜"是不是没同步"
            if getattr(au, "local_path", ""):
                user_text += f"\n本机文件(可直接读取/处理):{au.local_path}"
            prompt_files.append(FileAttachment(
                data=au.transcript.encode("utf-8"), media_type="text/plain",
                filename=f"{au.filename} 转写文字稿.txt", local_path=au.transcript_path,
            ))
    if files:
        session_store.save_turn_files(turn_id, files)
    # 视频落盘 + 元信息入库。喂模型的只有【路径 + 元信息】,视频本体一个字节都不进
    # 请求体:协议没有 video block,几十 MB base64 塞进去不是被拒就是烧穿窗口
    # (见 core/agent.py VideoAttachment)。要看内容,模型自己 ffmpeg 抽帧再 Read。
    if videos:
        session_store.save_turn_videos(turn_id, videos)
        for vi in videos:
            user_text += f"\n\n[视频附件:{vi.filename}]"
            local = getattr(vi, "local_path", "")
            if local:
                from pathlib import Path

                meta = session_store.video_probe_meta(Path(local))
                if meta:
                    user_text += f"\n{meta}"
                user_text += (
                    f"\n本机文件:{local}"
                    "\n(模型无法直接观看视频。需要了解画面内容就用 ffmpeg 按需抽帧"
                    "到临时目录再 Read 那几张图;需要听内容就抽出音轨再转写。"
                    "用户没要求分析内容时不必自作主张跑这些。)"
                )
    return user_text, prompt_files


def supports_web_resend(task: dict | None) -> bool:
    """独立派单结束后的网页追问属于人工轮；定时、子任务和专用执行仍由各自流程处理。"""
    return task is None or (
        task.get("origin") in {"chat", "voice"} and task.get("kind") == "chat"
        and task.get("relation") == "independent" and not task.get("execution_profile")
    )


async def converse(
    session_key: str,
    user_text: str,
    model: str | None,
    sink: Sink,
    images: list[ImageAttachment] | None = None,
    audios: list[AudioAttachment] | None = None,
    files: list[FileAttachment] | None = None,
    videos: list[VideoAttachment] | None = None,
    store_user: str | None = None,
    cwd_override: str | None = None,
    is_explicit_project_override: bool | None = None,
    compact: bool = False,
    source_access: dict | None = None,
    allow_agy_trial: bool = False,
    codex_session_refs: frozenset[str] = frozenset(),
    allow_interrupt: bool = True,
    manual_web: bool = False,
    before_turn: Callable[[], bool] | None = None,
    on_turn_started: Callable[[int], None] | None = None,
    outbox_id: int | None = None,
    resend_of: int | None = None,
) -> AgentReply | None:
    from ..core import task_runner, tasks

    from ..tools import sessions

    task = tasks.task_for_session(session_key)
    if task and task.get('kind') == 'goal':
        raise task_runner.ForegroundBusy('持续任务会话只展示执行记录；请在来源会话使用 /goal 查看或取消。')
    task_id = tasks.task_id_from_session_key(session_key) if not compact else None
    interrupt = allow_interrupt and not sessions.is_queued_instruction(session_key, user_text)
    async with session_lease(session_key), checkout_lease(cwd_override):
        if tasks.active_inline_goal(session_key) or tasks.paused_inline_goal(session_key):
            raise task_runner.ForegroundBusy('持续目标仍保留；请在原会话用 /goal 查看、接续或取消。')
        if session_store.is_deleted_web_session(session_key):
            return None
        if resend_of is None:
            session_store.set_conv_archived(session_key, False)
        else:
            # 等待队列名额或会话锁期间可能已有新回复。先校验再重开任务，落库时仍要复核。
            task = tasks.get(task_id) if task_id else None
            if (not manual_web or source_access or not model or not supports_web_resend(task)
                    or (before_turn is not None and not before_turn())
                    or not session_store.can_resend_outbox(session_key, outbox_id, resend_of, user_text,
                                                           sdk_route_fingerprint(model), task=task)):
                return None
        manual_outbox = manual_web and outbox_id is not None and not source_access
        async with task_runner.foreground_execution(task_id, interrupt=interrupt, manual_outbox=manual_outbox):
            return await _converse(
                session_key, user_text, model, sink, images, audios, files, videos,
                store_user, cwd_override, is_explicit_project_override, compact, source_access, allow_agy_trial,
                codex_session_refs, manual_web, before_turn, on_turn_started, outbox_id, resend_of,
            )


async def _converse(
    session_key: str,
    user_text: str,
    model: str | None,
    sink: Sink,
    images: list[ImageAttachment] | None = None,
    audios: list[AudioAttachment] | None = None,
    files: list[FileAttachment] | None = None,
    videos: list[VideoAttachment] | None = None,
    store_user: str | None = None,
    cwd_override: str | None = None,
    is_explicit_project_override: bool | None = None,
    compact: bool = False,
    source_access: dict | None = None,
    allow_agy_trial: bool = False,
    codex_session_refs: frozenset[str] = frozenset(),
    manual_web: bool = False,
    before_turn: Callable[[], bool] | None = None,
    on_turn_started: Callable[[int], None] | None = None,
    outbox_id: int | None = None,
    resend_of: int | None = None,
) -> AgentReply | None:
    """跑一轮:载入历史 → 流式 → 喂 sink → 落库。

    compact:只压缩上下文不对话(/compact 命令)。同样走流式/落库/保温池全流程,
    只是 stream_turn 内部 query 换成 CLI 的 /compact,不给模型发消息。

    store_user:入库用的替代 user 文本(默认与 user_text 相同)。系统注入的消息
    (如自我重启后的还魂指令)用它把「给模型的长指令」与「存进历史给人看的简短
    标记」分开 —— 否则长指令会被当成用户发的话显示、并污染后续上下文。

    cwd_override:显式指定这一轮的工作目录,跳过按 session_key 推导 worktree/项目根
    那一套(`project_cwd_for` 认不出非项目 session_key,如统一后台任务引擎的
    `task:{id}`)。后台任务续聊要延续任务派发时的 cwd,由调用方(gateway/run.py)从
    `core.tasks` 查出来传进来。
    is_explicit_project_override:cwd_override 对应任务是否由用户显式指定目录；避免
    默认 cwd 被覆写后误判成项目会话。
    """
    from .. import config  # 懒加载,与本模块其余用法一致

    from ..tools import danger  # 懒加载,避免 config↔tools 循环
    from . import agy_trial, codex_native

    from ..core import free_attachments, free_engine, free_tools, tasks as bg_tasks, worktree  # 懒加载

    task_id = bg_tasks.task_id_from_session_key(session_key)
    task = bg_tasks.get(task_id) if task_id else None

    # 具体项目优先,未匹配到时落默认项目;后台任务续聊再以任务落库的原始 cwd 为准。
    root = config.execution_project_root_for(session_key)
    # 普通聊天也会回落到默认项目根；只有项目会话或调用方显式覆写 cwd 才算项目上下文。
    is_explicit_project = (
        is_explicit_project_override
        if is_explicit_project_override is not None
        else config.project_root_for(session_key) is not None or cwd_override is not None
    )
    if task and task.get("cwd"):
        root = task["cwd"]
    free_path = session_store.get_chat_engine(session_key) == free_engine.FREE
    agy_model = model if not free_path and agy_trial.is_trial_model(model) else None
    codex_path = not free_path and codex_native.is_native_model(model)
    if free_path:
        cwd = None
    elif agy_trial.is_native_model(agy_model):
        cwd = None  # AGY 的 ACP 独立启动目录由原生路由决定。
    elif cwd_override is not None:
        cwd = cwd_override
    else:
        # Git 项目必须先拿到独立 worktree。创建失败就中止本轮,不能把 Agent 放回主检出目录。
        cwd = await worktree.execution_cwd(session_key)
    agy_path = bool(agy_model)
    stored_user = store_user if store_user is not None else user_text
    if agy_path or codex_path:
        stored_user = danger.redact_secrets(stored_user)
    if codex_path and codex_native.contains_credentials(stored_user):
        stored_user = "[含疑似凭据的消息未发送]"
    free_refusal = ""
    free_inputs = None
    free_file_replay = None
    if free_path:
        free_model = model or session_store.get_chosen_model(session_key) or config.MODEL
        if files or audios or images or videos:
            free_file_replay = "{}"  # 即使附件保存失败，也不能把「上次」静默改成更早一批。
        if not manual_web or source_access or store_user is not None or compact or task:
            free_refusal = "自研引擎仅支持手动网页聊天。"
        elif not free_engine.accepts_session(session_key):
            free_refusal = "这个会话不能使用自研引擎，请切回 Claude SDK。"
        else:
            free_refusal = free_engine.message_error(user_text, attachments=bool(videos))
            vision = False
            if not free_refusal and (images or files):
                route = free_engine.model_credentials(free_model)
                vision = free_engine.supports_images(route)
                if images and not vision:
                    free_refusal = "当前模型的自研通道不支持图片，未发送。"
            if not free_refusal:
                try:
                    if files or audios or images:
                        free_inputs = await free_engine.prepare_attachments(session_key, files, audios, images, allow_pdf=vision)
                        if files and not (audios or images) and free_tools.attachment_read_allowed(session_key):
                            segment = session_store.engine_context(session_key).get("segment")
                            free_file_replay = free_attachments.recall_stamp(files, segment, free_model) or "{}"
                    else:
                        free_inputs = await free_engine.recall_attachments(session_key, free_model, user_text)
                except free_engine.ProviderError as exc:
                    free_refusal = str(exc)
        if free_engine.contains_credentials(stored_user):
            stored_user = "[含疑似凭据的消息未发送]"
    replay_excluded = store_user is not None or compact or bool(free_refusal or free_inputs)
    regular_web = manual_web and not (free_path or agy_path or codex_path or source_access or replay_excluded)
    retry_model = model if regular_web and not (on_turn_started or images or audios or files or videos) else None
    if before_turn is not None and not before_turn():
        return None
    # 原始入队请求在会话库登记时即绑定实际供应商；附件仍只保留在发送队列中等待交付。
    restart_route = None
    if regular_web and model and outbox_id is not None and supports_web_resend(task):
        restart_route = sdk_route_fingerprint(model)
    turn_id = session_store.start_turn(session_key, stored_user, source_access=source_access,
                                       replay_excluded=replay_excluded, retry_model=retry_model,
                                       restart_route=restart_route, free_file_replay=free_file_replay,
                                       outbox_id=outbox_id, resend_of=resend_of,
                                       outbox_task_run=session_store.web_task_run(task) if restart_route else None)
    if not turn_id:
        return None
    free_stamp = session_store.live_turn_stamp(session_key, turn_id) if free_path else None
    if free_path and free_stamp is None:
        return None
    if free_inputs and (files or audios or images):
        try:
            if audios or images:
                session_store.save_turn_media(turn_id, files, audios, images)
            else:
                session_store.save_turn_files(turn_id, files)
        except (OSError, sqlite3.Error, ValueError):
            free_refusal = "附件原件保存失败，未发送给模型。"
    manual_native = (agy_trial.is_native_model(agy_model) and allow_agy_trial
                     and not source_access and store_user is None and not compact)
    manual_codex = codex_path and allow_agy_trial and not source_access and store_user is None and not compact
    prompt_files = []
    if not free_path and ((not agy_path and not codex_path) or manual_native or manual_codex):
        try:
            user_text, prompt_files = prepare_turn_attachments(
                turn_id, user_text, images=images, audios=audios, files=files, videos=videos,
            )
        except (OSError, sqlite3.Error, ValueError):
            if outbox_id is None:
                raise
            session_store.release_unstarted_outbox(session_key, turn_id)
            reply = AgentReply("附件准备失败，未发送给模型；队列保留了原件。", [], None, True)
            session_store.finish_turn(turn_id, reply.text, session_key=session_key, failed=True)
            await sink.done(reply, turn_id)
            return reply
    # 只有附件准备完毕才确认开始；未开始的失败保留原件，也不占原投递唯一键。
    if free_path and (files or audios or images) and free_refusal:
        if outbox_id is not None:
            session_store.release_unstarted_outbox(session_key, turn_id)
    elif on_turn_started is not None:
        on_turn_started(turn_id)
    cwd_token = danger.set_cwd(cwd, project_root=root)  # 随 contextvar 传进审批闸,使「写 cwd 外文件」规则生效
    from ..core import dispatch

    execution_id = None
    if dispatch.enabled() and not compact and not free_path:
        execution_id = dispatch.begin(session_key, turn_id, source_access)
    await sink.turn_saved()
    shared = SharedTurn(session_key, turn_id, sink, fresh=free_path or agy_path or codex_path)
    reply: AgentReply | None = None
    timeline = shared.timeline
    _err_msg = ""           # 流式期间抛出的异常消息
    from . import clarify

    source_token = None
    automatic = not free_path and bool((source_access or {}).get("dispatch_resume"))
    automatic_usage = 0
    execution_options = {}

    def track_automatic_usage(tokens):
        nonlocal automatic_usage
        automatic_usage = max(automatic_usage, tokens)
        if dispatch.enabled():
            dispatch.record_usage(session_key, turn_id, automatic_usage, execution_id=execution_id)
            _, refused = dispatch.limit_budget(session_key, 0, (task or {}).get("origin", "chat"))
            if refused:
                raise ValueError(refused)

    if dispatch.enabled():
        execution_options["usage_callback"] = track_automatic_usage
    try:
        source_token = clarify.bind_turn(session_key, turn_id, model=model or shared.chosen_model or config.MODEL)
        if automatic:
            from ..core import task_runner

            budget, refused = task_runner._token_budget(task or {"origin": "chat", "session_key": session_key})
            if refused:
                raise ValueError(refused)
            execution_options = {"token_budget": budget, "usage_callback": track_automatic_usage,
                                 "max_turns": config.TASK_MAX_TURNS, "require_resume": True}
        if free_path:
            from contextlib import aclosing

            if free_refusal:
                shared.reply = AgentReply(text=free_refusal, tool_calls=[], cost_usd=None, is_error=True)
            else:
                async with aclosing(free_engine.stream_turn(
                    session_key, turn_id, free_model, user_text, attachments=free_inputs,
                )) as events:
                    async for ev in events:
                        if session_store.live_turn_stamp(session_key, turn_id) != free_stamp:
                            return None
                        await shared.observe(ev)
                        if isinstance(ev, (ToolStarted, ToolFinished)) and session_store.live_turn_stamp(session_key, turn_id) == free_stamp:
                            session_store.flush_events(session_key, turn_id, timeline.blocks)
        elif codex_path:
            from contextlib import aclosing

            refusal = codex_native.validate_message(stored_user, {}) if manual_codex else "Codex 原生仅支持网页手动发送。"
            if danger.redact_secrets(stored_user) != stored_user or codex_native.contains_credentials(user_text):
                refusal = "这段文字可能含凭据，未发送。"
            async with aclosing(codex_native.stream_native(
                session_key, turn_id, model, user_text, refusal, cwd=cwd, session_refs=codex_session_refs, images=images,
                turn_files=[*prompt_files, *(audios or ()), *(videos or ())],
            )) as events:
                async for ev in events:
                    await shared.observe(ev)
        elif agy_path:
            from contextlib import aclosing

            from ..tools import sessions

            scoped_native = (agy_trial.is_native_model(agy_model)
                             and sessions.is_queued_instruction(session_key, user_text)
                             and sessions.agy_delivery_matches(session_key, source_access)
                             and not any((images, audios, files, videos)) and store_user is None and not compact)
            refusal = ""
            if not scoped_native and (not allow_agy_trial or source_access or store_user is not None or compact
                                      or (not manual_native and any((images, audios, files, videos)))):
                refusal = ("Antigravity 原生仅支持网页手动发送或受控续接。" if agy_trial.is_native_model(agy_model)
                           else "Antigravity 只支持在网页手动发送；旧版通道仅支持文字。")
            elif danger.redact_secrets(user_text) != user_text:
                refusal = "这段文字可能含凭据，未发送给 Antigravity。"
            if agy_trial.is_native_model(agy_model):
                scope_args = {"source_scope": source_access} if scoped_native else {}
                stream = agy_trial.stream_native(session_key, turn_id, agy_model, user_text, refusal,
                                                 images=images if manual_native else None, files=prompt_files,
                                                 **scope_args)
            else:
                stream = agy_trial.stream_trial(agy_model or model, user_text, refusal)
            async with aclosing(stream) as events:
                async for ev in events:
                    await shared.observe(ev)
        else:
            context = []
            if task and not compact:
                from ..core.task_runner import continuation_context

                if original := continuation_context(task, session_key, user_text):
                    context.append(original)
            if resend_of is not None:
                context.append(
                    "这是服务重启后自动重发的原消息和附件，请按原任务继续工作。"
                    "上轮可能已执行写入、发布、外发或付费；先核对已有结果，"
                    "不能确认尚未执行时不要重复提交，请用户确认该步骤。"
                )
            if context:
                execution_options["task_context"] = "\n\n".join(context)
            if restart_route:
                execution_options["expected_route"] = restart_route

                def persist_terminal(text: str, failed: bool) -> None:
                    # 最终结果先于 SDK 查询用量、压缩等收尾落库，避免这段时间断电后误重发。
                    safe = danger.redact_secrets(text).strip() or "(模型已结束，未返回正文)"
                    session_store.finish_turn(turn_id, safe, events=timeline.blocks, session_key=session_key, failed=failed)

                execution_options["on_terminal"] = persist_terminal
            async for ev in stream_run(
                shared, user_text, stream_fn=stream_turn, model=model,
                images=images, files=prompt_files, cwd=cwd,
                is_explicit_project=is_explicit_project, compact=compact, **execution_options,
            ):
                await shared.observe(ev)
        reply = shared.reply
        if automatic and reply and reply.budget_exceeded:
            reply.is_error = True
            reply.text += "\n\n自动续跑预算已用尽，已停止。请核对已有结果后手动继续。"
    except asyncio.CancelledError:
        # 用户手动取消(/abort → scope.cancel())。CancelledError 继承 BaseException,
        # 上面的 except Exception 抓不到,若不在此拦下,后面的落库逻辑一行都不会跑 →
        # 这一轮的 turn 行永远停在 assistant_text='',被 load_recent 跳过,用户的提问
        # 凭空消失,下一轮完全没上下文(第一轮被取消时=彻底失忆)。
        # 这里把「提问 + 已产出的部分回复」补落库,再原样抛出让 CancelScope 正常收尾。
        partial = danger.redact_secrets(shared.draft).strip()
        persisted = session_store.finish_turn(
            turn_id, partial or "(上一条回复已被取消)", events=timeline.blocks,
            session_key=session_key, failed=True, expected_stamp=free_stamp,
        )
        # 会话已被删除时,旧请求的 turn id 可能已被新会话复用。归属校验失败即停止:
        # 不能重建 session_meta,也不能再向客户端推被删会话的终态事件。
        if persisted:
            if shared.reply is not None:
                shared.record_usage(shared.reply)
            # 通知渲染层本轮已被人为取消(Web 端可据此清理进行中快照,防止刷新后重放旧内容)
            if not compact:
                await _finish_execution(session_key, task_id, "cancelled", partial, turn_id, skip_dispatch=free_path)
            await sink.cancelled()
        raise  # 原样抛出;cwd 由 finally 统一 reset
    except Exception as exc:
        _err_msg = str(exc)
    finally:
        if source_token is not None:
            clarify.unbind_turn(session_key, turn_id, source_token)
        danger.reset_cwd(cwd_token)
        if shared.reply:
            automatic_usage = max(automatic_usage, shared.reply.stream_tokens, shared.reply.turn_tokens)
        if dispatch.enabled() and not free_path:
            dispatch.record_usage(session_key, turn_id, automatic_usage, execution_id=execution_id)
        if automatic and task and task.get("origin") != "chat" and automatic_usage:
            bg_tasks.add_daily_usage(automatic_usage)
    agy_error_footer = ""
    # 流式异常(SDK/进程层面,连 ResultMessage 都没拿到)→ 构造一条错误回复,
    # 确保 sink.done() 始终能发(前端不会空泡)
    if reply is None and _err_msg:
        from ..core import proxy_health
        from ..core.agent import AgentReply as _AR  # 懒加载,避免循环引用
        from ..core.agent import describe_llm_error

        failed_model = model or shared.chosen_model or config.MODEL
        proxy_health.maybe_heal_codex_error(failed_model, None, _err_msg)
        note = describe_llm_error(
            None, _err_msg, failed_model,
            preserving_history=bool(shared.replay),
        )
        if codex_path and shared.draft:
            agy_error_footer = danger.redact_secrets(f"\n\n{note} 已执行的工具不会自动撤销，请核对工具回执。")
            timeline.text(agy_error_footer)
            note = shared.draft.rstrip() + agy_error_footer
        reply = _AR(text=note, tool_calls=[], cost_usd=None, is_error=True, error=_err_msg)
    elif reply is not None and reply.is_error and not free_path:
        # ResultMessage 报了模型层报错(如 429/529/撞 max_turns)。之前只在 reply.text
        # 完全空的时候才补提示——但撞 max_turns 时往往已经流出一大段正文,text 非空,
        # 导致这段说明被跳过,用户看到的是"说到一半突然没了",既不知道发生了什么,
        # 也看不到已经做到哪一步。改成:有正文就接在后面附加说明,而不是覆盖掉。
        from ..core import proxy_health
        from ..core.agent import describe_llm_error

        failed_model = model or reply.model or shared.chosen_model or config.MODEL
        proxy_health.maybe_heal_codex_error(failed_model, reply.api_error_status, reply.error)
        note = describe_llm_error(
            reply.api_error_status, reply.error, model or reply.model,
            preserving_history=bool(shared.replay),
        )
        if agy_path and reply.text.strip():
            # 网页实时和历史有正文分段时不会用终态全文兜底。
            agy_error_footer = danger.redact_secrets(f"\n\n{note}")
            timeline.text(agy_error_footer)
        reply.text = f"{reply.text.rstrip()}\n\n{note}" if reply.text.strip() else note
    if reply is not None:
        # 输出侧敏感内容过滤(安全评估 P0-2)第二层:此时全文已经完整,能兜住
        # 上面逐 delta 扫描漏掉的、跨多个 delta 拼出来的多行私钥块。落库/sink.done
        # 用的都是这之后的 reply.text,保证「最终定格」的版本(历史记录 + TG 编辑
        # 后的最终消息)是干净的,即便直播过程中曾有一瞬间的原始分片。
        reply.text = danger.redact_secrets(reply.text)
        free_result = None
        if free_path and free_inputs and not reply.is_error:
            try:
                free_result = free_engine.attachment_result(
                    session_key, turn_id, free_model, stored_user, free_inputs, free_file_replay,
                    table_rules=reply.free_table_rules,
                )
            except free_engine.ProviderError as exc:
                reply.is_error = True
                reply.error = str(exc)
                note = f"\n\n{reply.error}"
                reply.text += note
                timeline.text(note)
        if free_path and session_store.live_turn_stamp(session_key, turn_id) != free_stamp:
            return reply
        shared.flush_draft()
        persisted = session_store.finish_turn(
            turn_id, reply.text, events=timeline.blocks, session_key=session_key, failed=reply.is_error,
            agy_usage=reply.agy_usage, free_attachment_result=free_result, expected_stamp=free_stamp,
        )
        # 删除会话会删掉这轮的行;后续旧流即使拿着被 SQLite 复用的 id 也必须止步，
        # 不得借 set_last_error / usage / sink.done 把已删除会话重新建回来。
        if not persisted:
            return reply
        if agy_error_footer:
            await sink.text(agy_error_footer)
        # 记下这一轮是不是以报错收尾(限流/超时等)——语音端靠这个字段找出"卡住
        # 等续聊"的网页会话,不用去猜最后一条回复文本是不是错误提示。
        session_store.set_last_error(session_key, bool(reply.is_error))
        shared.record_usage(reply)
        if not compact:
            await _finish_execution(session_key, task_id, "failed" if reply.is_error else "done", reply.text, turn_id,
                                    skip_dispatch=free_path)
        await sink.done(reply, turn_id)
    elif not free_path or session_store.live_turn_stamp(session_key, turn_id) == free_stamp:
        session_store.cancel_turn(turn_id, session_key=session_key)
        if not compact:
            await _finish_execution(session_key, task_id, "cancelled", "", turn_id, skip_dispatch=free_path)
    return reply


async def _finish_execution(session_key: str, task_id: str | None, status: str,
                            text: str, turn_id: int, *, skip_dispatch: bool = False) -> None:
    """人工输入的一轮统一收尾；旧的派发/定时关联不改变本轮通知策略。"""
    import anyio
    from ..core import completion, task_events, task_runner, tasks

    with anyio.CancelScope(shield=True):
        finished_task = False
        if not skip_dispatch and task_id and tasks.get(task_id):
            clean, summary = task_runner._split_summary_tag(text)
            finished_task = tasks.finish(task_id, status, clean, summary or task_runner._summarize(clean))
        from ..core import dispatch

        # 订阅者（包括语音播报）必须先看见协调等待态，不能把单轮结束当成整树完成。
        coordinating = not skip_dispatch and dispatch.enabled()
        waiting = dispatch.finish(session_key, status) if coordinating else False
        if finished_task:
            await task_events.emit_terminal(task_id, emit_session=False)
        if finished_task or coordinating:
            task_runner._maybe_start_next()
        row = tasks.get(task_id) if task_id else None
        if not waiting and not (row and row.get("relation") == "child" and status == "done"):
            await completion.publish(completion.Completion(session_key, status, text, turn_id))


# === 命令注册表(单一来源:TG 菜单 setMyCommands 和 /help 都从这生成)===
COMMAND_LIST: list[tuple[str, str]] = [
    ("new", "开新会话(旧历史保留)"),
    ("clear", "清屏并开新会话"),
    ("model", "查看或切换模型,如 /model claude-opus-5-5"),
    ("history", "看最近历史"),
    ("compact", "手动压缩当前上下文"),
    ("status", "会话信息"),
    ("suggest", "看/接受助理提的自动化建议"),
    ("help", "显示帮助"),
]
HELP_TEXT = "可用命令:\n" + "\n".join(f"/{n} — {d}" for n, d in COMMAND_LIST)

# 可选模型(/model 无参时弹这些供选择)。标签只留"名字（订阅）"——官方模型统一走订阅,
# 不加营销文案(如"最强/更均衡"),免得干扰用户判断。
MODEL_CHOICES: list[tuple[str, str]] = [
    ("claude-fable-5-1", "Fable 5.1（订阅）"),
    ("claude-opus-5-5", "Opus 5.5（订阅）"),
    ("claude-opus-4-6", "Opus 4.6（订阅）"),
    ("claude-sonnet-5-5", "Sonnet 5.5（订阅）"),
    ("claude-haiku-4-5", "Haiku 4.5（订阅）"),
]


@dataclass
class Choice:
    """通用交互选项。每个 option 是 (选中后执行的命令, 显示文字)。

    各端各自渲染(TUI 选择框 / TG inline 按钮 / 飞书卡片),选中=执行那条命令。
    """

    prompt: str
    options: list[tuple[str, str]]
    clarify_id: str = ""


@dataclass
class CommandOutcome:
    handled: bool = True
    reply: str | None = None
    exit: bool = False
    clear_screen: bool = False
    reset_history: bool = False
    new_model: str | None = None
    choice: Choice | None = None
    compact: bool = False  # 仅压缩上下文,不走模型对话(见 converse compact 参数)


def is_command(text: str) -> bool:
    if not text.startswith("/"):
        return False
    # /Users/you/... 这类文件路径不是命令——首词含多个 / 即判定为路径
    first_word = text.split(None, 1)[0]
    return first_word.count("/") == 1


def blocked_model_commands(model: str | None) -> tuple[str, ...]:
    if (model or "").startswith("agy-native:"):
        return ("/model", "/new", "/clear", "/reset", "/compact")
    if (model or "").startswith("codex-native:"):
        return ("/model", "/compact")
    return ()


def handle_command(text: str, session_key: str, current_model: str) -> CommandOutcome:
    """处理斜杠命令。平台无关的部分在这;UI 副作用(清屏等)由前端按 outcome 标志执行。"""
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.lower(), arg.strip()

    if cmd in ("/model", "/compact") and session_store.get_chat_engine(session_key) == "free":
        return CommandOutcome(reply="自研引擎请通过网页控件切换模型；上下文压缩需切回 Claude SDK。")
    if cmd in blocked_model_commands(current_model):
        name = "Codex 原生" if current_model.startswith("codex-native:") else "Antigravity"
        return CommandOutcome(reply=f"当前使用 {name}。请用网页模型面板切换模型；跨通道时可选择是否带上最近文字。")
    if cmd in ("/exit", "/quit"):
        return CommandOutcome(reply="再见。", exit=True)
    if cmd in ("/new", "/reset"):
        session_store.new_session(session_key)
        return CommandOutcome(reply="🆕 已开新会话(旧历史已保留)。", reset_history=True)
    if cmd == "/clear":
        session_store.new_session(session_key)
        return CommandOutcome(
            reply="🧹 已清空当前上下文(旧历史保留)。", reset_history=True, clear_screen=True
        )
    if cmd in ("/start", "/help"):
        return CommandOutcome(reply=HELP_TEXT)
    if cmd == "/model":
        if arg:
            from ..core import free_provider
            from . import agy_trial

            if (route := free_provider.resolve(arg)) and not route.profile.sdk_compatible:
                return CommandOutcome(reply="所选模型的 API 通道只用于自研聊天，请通过网页模型面板选择。")
            if arg.startswith("codex-native:"):
                return CommandOutcome(reply="请通过网页模型面板选择 Codex 原生。", handled=True)
            if agy_trial.is_trial_model(arg):
                return CommandOutcome(reply="请通过网页模型选择器启用 Antigravity 试用。", handled=True)
            session_store.set_chosen_model(session_key, arg)  # 持久化,刷新/重启不丢
            return CommandOutcome(new_model=arg)
        # 候选 = 官方默认档 + 设置页里配好的 DeepSeek/Kimi 等供应商模型
        choices = providers.available_models(MODEL_CHOICES)
        opts = [
            (f"/model {v}", f"{label}{' ✓ 当前' if v == current_model else ''}")
            for v, label, _group in choices
        ]
        return CommandOutcome(choice=Choice(prompt="选择模型:", options=opts))
    if cmd == "/compact":
        # 主动压缩:交给调用方走一次「只压缩不对话」的 converse(压缩发生在保温
        # client 上,下一轮正常对话自然落在压缩后的上下文里)。reply 为空→走压缩轮
        return CommandOutcome(compact=True)
    if cmd == "/history":
        h = session_store.load_recent(session_key, limit=10)
        if not h:
            return CommandOutcome(reply="(当前会话还没有历史)")
        lines = [f"最近 {len(h)} 轮:"]
        for t in h:
            lines.append(f"· 我:{t.user[:50]}")
        return CommandOutcome(reply="\n".join(lines))
    if cmd == "/status":
        n = len(session_store.load_recent(session_key))
        active = providers.load_active()
        prov_line = (
            f"\n供应商:{active.name}(设置页)" if active and not active.is_official else ""
        )
        return CommandOutcome(
            reply=f"会话:{session_key}\n模型:{current_model}{prov_line}\n本会话轮数:{n}"
        )
    if cmd in ("/suggest", "/建议"):
        return _handle_suggest(arg, session_key)
    if cmd[1:] in _enabled_skill_names():
        # 不是系统命令,是「/skill 名」调用:不拦截、不回复,原样交给 agent。
        # SDK 的 claude_code 原生 system prompt 自带"看到 /xxx 就当 skill 调用"的指令,
        # 交给 agent 后它会自己识别并调 Skill 工具。
        return CommandOutcome(handled=False)
    return CommandOutcome(handled=False, reply=f"未知命令 {cmd} · /help 看命令")


def _enabled_skill_names() -> set[str]:
    """当前对 agent 可见(已启用)的 skill 名集合,小写。用于放行 "/skill名" 穿透到 agent。"""
    from . import settings_store

    return {s["name"].lower() for s in settings_store.list_skills() if s["enabled"]}


def _origin_from_session_key(session_key: str) -> dict | None:
    """从会话键推导接受任务的推送目标(结果推回用户接受时所在的聊天)。"""
    if ":" in session_key:  # 非统一模式 platform:chat_id
        platform, _, cid = session_key.partition(":")
        try:
            return {"platform": platform, "chat_id": int(cid)}
        except ValueError:
            return {"platform": platform, "chat_id": cid}
    # 统一主会话拿不到 chat_id → 回退到 REFLECT_TARGET
    from .. import config

    if ":" in config.REFLECT_TARGET:
        platform, _, cid = config.REFLECT_TARGET.partition(":")
        try:
            return {"platform": platform.strip(), "chat_id": int(cid.strip())}
        except ValueError:
            return {"platform": platform.strip(), "chat_id": cid.strip()}
    return None


def _handle_suggest(arg: str, session_key: str) -> CommandOutcome:
    """/suggest:无参列出待定建议(带接受/忽略按钮);accept/dismiss <ref> 处理单条。"""
    from ..cron import suggestions

    action, _, ref = arg.partition(" ")
    action, ref = action.strip().lower(), ref.strip()

    if action in ("accept", "接受") and ref:
        from .. import config

        job = suggestions.accept_suggestion(
            ref,
            origin=_origin_from_session_key(session_key),
            cwd=config.resolve_execution_root(session_key=session_key),
        )
        if job is None:
            return CommandOutcome(reply="没找到这条待定建议(可能已处理)。/suggest 看列表。")
        return CommandOutcome(reply=f"✅ 已接受,建好定时任务「{job.get('name')}」。")
    if action in ("dismiss", "忽略") and ref:
        ok = suggestions.dismiss_suggestion(ref)
        return CommandOutcome(reply="🗑 已忽略,同类不再提。" if ok else "没找到这条建议。")

    pending = suggestions.list_pending()
    if not pending:
        return CommandOutcome(reply="✨ 暂无待定的自动化建议。")
    lines = ["💡 待定的自动化建议(点按钮接受/忽略):"]
    opts: list[tuple[str, str]] = []
    for i, s in enumerate(pending, 1):
        lines.append(f"{i}. {s['title']} — {s.get('description', '')}")
        # 展示【到点会真正跑的完整 prompt】,让「接受」是知情同意,而不是只看一个好听的标题——
        # 否则被劫持的 agent 能用人畜无害的 title 藏一条外传后门 prompt(审计口子 A / 2-2)。
        job_prompt = ((s.get("job_spec") or {}).get("prompt") or "").strip()
        if job_prompt:
            lines.append(f"   ↳ 到点会执行:{job_prompt}")
        opts.append((f"/suggest accept {s['id']}", f"✅ 接受: {s['title']}"))
        opts.append((f"/suggest dismiss {s['id']}", f"🗑 忽略: {s['title']}"))
    return CommandOutcome(choice=Choice(prompt="\n".join(lines), options=opts))
