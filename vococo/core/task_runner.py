"""统一后台任务引擎:派发一个任务 = 一个 asyncio task,跑独立的 stream_turn。

并发上限 TASK_MAX_CONCURRENCY,超出的排队(queued);任务终态时通过
core.task_events 广播并顺手拉起下一个排队任务。

2026-07-29 通用化(原 voice/executor.py):语音派发、cron 定时、普通会话发起
"独立新会话"三种触发方式共用这一个引擎——都是"没人盯着、后台自己跑一轮"这同一
件事,只是 dispatch()/append() 调用方不同(见 core.tasks.ORIGINS)。真正随触发方
而变的只有很薄的一层:cron 复用 job_id 当 task_id 实现"到点就 append 一轮"(见
cron/scheduler.py),语音/chat 每次 dispatch 随机生成新 task_id。执行、并发、
worktree、resume、通知这些主体逻辑完全共用,不因触发方分叉。

后台任务会话【不注入】voice/task_tools.py 的工具(不传 extra_mcp_servers)——防止
任务里的模型再调 dispatch_session 之类的工具派生任务、无限套娃(见 00-overview §4.2)。
"""
from __future__ import annotations

import asyncio
import json
import os
import contextvars
from contextlib import asynccontextmanager
from dataclasses import dataclass

import anyio
import re
import time
from pathlib import Path
from urllib.parse import urlparse

from .. import config, providers
from ..memory import agents, notices, session_store
from ..tools import danger
from . import delegation, engine_replay, free_provider, goal_lark, goal_lark_writes, goal_review, goals, research, task_events, tasks, worktree
from .repository_locks import checkout_lease, session_lease
from .agent import (
    AgentReply,
    BudgetWarning,
    ContextUsage,
    Done,
    SessionStarted,
    TextDelta,
    ToolFinished,
    ToolInput,
    ToolStarted,
    sdk_route_fingerprint,
    stream_turn,
)
from .session_execution import SharedTurn, stream_run

_PROGRESS_THROTTLE_SEC = 5
_SUMMARY_MAX = 50
# 让任务在收尾时"顺手"吐出播报用的一句话摘要,不必为了压缩摘要另开一次完整
# agent 会话(那样要重付一整套 skills/MCP 工具表的打包成本,见 2026-07-28 token
# 审计:单次最高 8.8 万 fresh token,只为了输出一句 ≤50 字的话)。做法:在发给
# 模型的任务文本后面追加这条指令,让它在同一次已经要花的对话里带出摘要;
# 收尾时用 _SUMMARY_TAG_RE 从回复里抠出来,抠不到就退化成朴素截断(兜底路径
# 本来就有,不是新增风险)。
_SUMMARY_TAG_INSTRUCTION = (
    "\n\n(完成后,在回复最后另起一行,格式:[[SUMMARY: 一句不超过50字的中文口语总结,"
    "不要markdown/代码块/星号/反引号,这句话会被语音朗读和推送通知用户——你是被派来"
    "干这件事的后台任务,这句话是在向用户汇报你自己办完的结果,主语是'我',不是在等"
    "用户做什么;如果活确实没干完,就如实说卡在哪一步,不要说成'等你XX'这种把动手的"
    "人说成用户的话]])"
)
_SUMMARY_TAG_RE = re.compile(r"\[\[SUMMARY:\s*(.*?)\s*\]\]", re.DOTALL)
# 后台任务跑的是原始 stream_turn(没有 P0 语音人设那套"禁止 markdown"规则),模型
# 回复里常带 `代码` / **加粗** 这类符号——result_summary 可能被朗读,先摘掉。
_MD_STRIP_RE = re.compile(r"[`*_#]+")


def _canonical_run_model(actual: str, preferred: str) -> str:
    """实际执行模型名 → 可回传的规范模型 ID(用本轮选定的模型消歧供应商路由)。"""
    from ..gateway.core import MODEL_CHOICES

    return providers.canonical_model_choice(actual, providers.available_models(MODEL_CHOICES), preferred)


def _humanize_error(error_note: str) -> str:
    """SDK 报错原文常是英文(如 "Reached maximum number of turns (40)"),而失败任务的
    error_note 会被 notify 直接朗读/推送——先翻译成中文人话,翻不出来的保留原文截断。"""
    low = (error_note or "").lower()
    if "maximum number of turns" in low or "error_max_turns" in low:
        return "步骤太多,超过单次任务的工具调用轮数上限,没能跑完"
    if any(kw in low for kw in ("rate", "429", "quota", "overloaded", "529")):
        return "模型限流或过载了,过一会儿重新派一次就行"
    if any(kw in low for kw in ("timeout", "timed out")):
        return "执行超时了"
    return error_note[:120]

# task_id -> 对应的 asyncio task,供 cancel() 取消一个正在跑的任务
_running: dict[str, asyncio.Task] = {}
_foreground_scopes: dict[asyncio.Task, anyio.CancelScope] = {}


def cron_execution_busy(job_id: str, session_key: str) -> bool:
    """包含已写终态但还在收尾的旧会话执行句柄。"""
    if tasks.cron_execution_active(job_id, session_key):
        return True
    for task_id in tuple(_running):
        row = tasks.get(task_id) or {}
        if (row.get("job_id") == job_id or row.get("session_key") == session_key
                or (task_id == job_id and row.get("origin") == "cron" and not row.get("job_id"))):
            return True
    return False


def session_busy(session_key: str, *, include_scripts: bool = True) -> bool:
    """脚本不占人工聊天的回复槽；跨会话续接、清理等仍须等脚本结束。"""
    row = tasks.task_for_session(session_key) or tasks.active_inline_goal(session_key)
    if row and (row["status"] in {"queued", "running"} or row["id"] in _running):
        return True
    if any(tasks.session_key(task_id) == session_key for task_id in _running):
        return True
    from ..cron import scheduler

    return include_scripts and scheduler.script_session_busy(session_key)


class ForegroundBusy(RuntimeError):
    """执行槽已被占用；本次未执行。"""


@asynccontextmanager
async def foreground_execution(task_id: str | None, *, interrupt: bool = True, manual_outbox: bool = False):
    """前台只登记本轮取消句柄，等待的是本轮收尾，不是整个网关调用者。"""
    if not task_id or not tasks.get(task_id):
        yield
        return
    if not interrupt and session_busy(tasks.session_key(task_id), include_scripts=not manual_outbox):
        raise ForegroundBusy("未执行：目标忙碌，不会打断，请稍后重试。")
    if interrupt:
        await cancel_and_wait(task_id)
    row = tasks.get(task_id)
    if not _owner_available(row):
        raise RuntimeError("所属 Agent 已删除,不能继续执行此任务")
    if row["status"] == "queued":
        tasks.set_status(task_id, "cancelled")
    if not tasks.set_status(task_id, "running"):
        raise RuntimeError("上一轮尚未结束，不能开始新轮次")
    finished = asyncio.Event()
    owner = asyncio.create_task(finished.wait())
    scope = anyio.CancelScope()
    _running[task_id] = owner
    _foreground_scopes[owner] = scope
    try:
        with scope:
            yield
    finally:
        try:
            if _running.get(task_id) is owner:
                row = tasks.get(task_id)
                if row and row["status"] == "running":
                    tasks.finish(task_id, "cancelled" if scope.cancel_called else "failed", "", "前台轮次中断")
                    from .completion import Completion

                    event = Completion(tasks.conversation_id(row),
                                       "cancelled" if scope.cancel_called else "failed", "前台轮次中断")
                    with anyio.CancelScope(shield=True):
                        await task_events.emit_terminal(task_id, completion_event=event)
        finally:
            if _running.get(task_id) is owner:
                _running.pop(task_id, None)
            _foreground_scopes.pop(owner, None)
            finished.set()
            _maybe_start_next()


def task_owner_id(task: dict) -> str | None:
    """执行属于启动时的会话；规则转移不能追溯改变旧执行的归属。"""
    key = task.get("session_key") or tasks.session_key(task["id"])
    binding = session_store.session_binding(key)
    if binding:
        return binding.get("agent_id")
    if task.get("origin") == "cron":
        from ..cron import scheduler

        job = next((j for j in scheduler.load_jobs() if j["id"] == task.get("job_id")), None)
        if job is not None and job.get("conv") == key:
            return job.get("agent_id")
    return task.get("agent_id")


def _owner_available(task: dict) -> bool:
    from ..memory import agents

    agent_id = task_owner_id(task)
    return not agent_id or agents.get(agent_id) is not None


async def _start_one(task: dict, turn_text: str | None = None, *, fresh: bool = False) -> bool:
    """内部:立刻起跑一条任务(跳过排队队列),用于首次派发之外的重开场景
    (追问/cron 再次触发打断续接 / 原地续聊)。turn_text 非空时作为这一轮实际发给
    模型的文本(而不是 row['prompt']),配合 resume 续同一条 SDK 会话。

    不走 _maybe_start_next 的正常排队逻辑,直接设 running + create_task。
    若 set_status 失败(状态已被别处改了),什么都不做,返回 False。
    """
    task_id = task["id"]
    if not _owner_available(task):
        return False
    if task.get("kind") == "research":
        return False
    key = tasks.session_key(task_id)
    async with session_lease(key):
        if session_store.is_deleted_web_session(key) or not tasks.set_status(task_id, "running"):
            return False
        if not tasks.is_inline_research(task):
            session_store.set_conv_archived(key, False)
        _notify_activity(task_id)
        _running[task_id] = _spawn(task_id, turn_text, fresh=True) if fresh else _spawn(task_id, turn_text)
    return True


@dataclass
class ApprovalRetry:
    notice_id: str
    model: str
    source_access: dict
    operation_key: str = ""
    resume: str = ""
    source_turn_id: int | None = None
    settled: bool = False

    def finish(self, status: str) -> None:
        if not self.settled:
            notices.set_status(self.notice_id, status, expected="replaying")
            self.settled = True


def can_start_approval_retry(task: dict) -> bool:
    return task.get('kind') not in ('goal', 'research') and _owner_available(task)


def start_approval_retry(task: dict, retry: ApprovalRetry) -> None:
    note = "已提交审批续跑" if retry.resume else "已确认用当前模型重新执行未完成事项"
    try:
        start_claimed(task, f"{agents.SYS_MARKER} {note}", approval_retry=retry)
    except Exception:
        retry.finish("verify_required")
        raise


@dataclass(frozen=True)
class ModelHandoff:
    previous: str
    target: str
    route: str
    previous_sdk: str | None
    previous_segment: str | None

    @classmethod
    def prepare(cls, task: dict, model: str) -> ModelHandoff:
        key = tasks.session_key(task["id"])
        previous = session_store.get_chosen_model(key) or config.MODEL
        route = cls._eligible_route(key, previous, model)
        engine_replay.remote_task_handoff(key, task)
        return cls(previous, model, route, session_store.get_sdk_session_id(key),
                   session_store.engine_context(key).get("segment"))

    @staticmethod
    def _eligible_route(key: str, previous: str, target: str) -> str:
        native = ("agy-native:", "agy-trial:", "codex-native:")
        if previous.startswith(native) or target.startswith(native) or session_store.get_chat_engine(key) != "sdk":
            raise ValueError("该任务的执行通道不能通过 MCP 换模型，请在网页处理")
        resolved = providers.resolve(target, config.MODEL)
        api = free_provider.resolve(target)
        if ((api and not api.profile.sdk_compatible)
                or not providers.accepts_portable_history(target, endpoint=resolved[1].get("ANTHROPIC_BASE_URL", ""))):
            raise ValueError("指定模型没有可用的 SDK 历史交接通道，未切换模型")
        return sdk_route_fingerprint(target, resolved)

    def matches(self, key: str) -> bool:
        return ((session_store.get_chosen_model(key) or config.MODEL) == self.previous
                and session_store.get_sdk_session_id(key) == self.previous_sdk
                and session_store.engine_context(key).get("segment") == self.previous_segment
                and not session_store.is_deleted_web_session(key))

    def promote(self, key: str, sdk_session: str | None) -> None:
        if not sdk_session or sdk_session == self.previous_sdk:
            raise ValueError("目标模型没有确认新的 SDK 会话，保留原模型")
        if not self.matches(key) or self._eligible_route(key, self.previous, self.target) != self.route:
            raise ValueError("会话或目标通道已变化，未保存模型切换，请核对本轮结果")
        # 上游确认新会话后才提交切换；连接失败不丢旧续接点。
        session_store.set_chosen_model(key, self.target, handoff="isolated", new_sdk_session=sdk_session,
                                       task_handoff_route=self.route)


def remote_task_resume_route(key: str, model: str) -> str:
    route = session_store.engine_context(key).get("task_handoff_route", "")
    if route and sdk_route_fingerprint(model) != route:
        raise ValueError("该 SDK 会话绑定的模型通道已变化，不能续接；请恢复原配置或显式指定不同模型")
    return route


def start_claimed(task: dict, turn_text: str, *, approval_retry: ApprovalRetry | None = None,
                  model_handoff: ModelHandoff | None = None) -> None:
    """启动已由调用方原子抢占为 running 的任务，启动失败时释放并发槽。"""
    task_id = task["id"]
    try:
        session_store.set_conv_archived(tasks.session_key(task_id), False)
        _notify_activity(task_id)
        opts = {"approval_retry": approval_retry} if approval_retry else {}
        if model_handoff:
            opts["model_handoff"] = model_handoff
        _running[task_id] = _spawn(task_id, turn_text, **opts)
    except Exception:
        tasks.finish(task_id, "failed", "", "续接启动失败，未执行")
        _maybe_start_next()
        raise


def _spawn(task_id: str, turn_text: str | None = None, *, fresh: bool = False,
           approval_retry: ApprovalRetry | None = None, model_handoff: ModelHandoff | None = None) -> asyncio.Task:
    """起跑一轮任务,用【全新的】contextvars 上下文。

    asyncio.create_task 默认复制调用方的上下文:网页会话里调 dispatch_session 派出的任务,
    会把派发它那一轮的 clarify 路由(会话 key / 网页通道)也继承过去,于是任务里的审批弹窗、
    铃铛通知、审批记录全记到【派发方会话】名下,批准后续跑的也是派发方,任务本身收不到
    (2026-10-01 小红书审稿台任务实测)。任务要的上下文(任务会话 / cwd)由 _run 自己登记。"""
    row = tasks.get(task_id)
    if row and row.get("kind") == "research":
        raise RuntimeError("原生深度研究已移除，历史研究只支持查看")
    opts = {"fresh": True} if fresh else {}
    if approval_retry:
        opts["approval_retry"] = approval_retry
    if model_handoff:
        opts["model_handoff"] = model_handoff
    run = _run(task_id, turn_text, **opts)
    spawned = asyncio.create_task(run, context=contextvars.Context())
    spawned.add_done_callback(lambda finished: _ordinary_run_done(
        task_id, finished, followup=turn_text is not None and not fresh))
    if approval_retry:
        spawned.add_done_callback(lambda _: approval_retry.finish("verify_required"))
    return spawned


def _ordinary_run_done(task_id: str, finished: asyncio.Task, *, followup: bool = False) -> None:
    """覆盖尚未进入协程就取消、初始化失败等没有常规收尾的情况。"""
    error = None if finished.cancelled() else finished.exception()
    row = tasks.get(task_id)
    if _running.get(task_id) is not finished:
        return
    _running.pop(task_id, None)
    if not row or row["status"] != "running":
        _maybe_start_next()
        return
    if finished.cancelled():
        tasks.set_status(task_id, "cancelled", progress_note="已取消")
    else:
        tasks.finish(task_id, "failed", "", danger.redact_secrets(f"执行器中断：{error or '未写入终态'}"))
    from .completion import Completion

    current = tasks.get(task_id)
    event = Completion(tasks.conversation_id(current), current["status"], current["result_summary"] or "已取消") if followup else None
    asyncio.create_task(task_events.emit_terminal(task_id, completion_event=event))
    _maybe_start_next()


def _notify_activity(task_id: str) -> None:
    """任务非终态变化后,把最新行广播给在线页面。"""
    from . import task_events

    row = tasks.get(task_id)
    if row is not None:
        task_events.on_task_activity(row)


def progress_text(name: str, tool_input: dict) -> str:
    """把一次顶层工具调用模板化成人话短句,不必额外调 LLM(见 F6)。

    routes.py/ws.py 也用它生成前台轮次的 activity 事件(通话视图的动作行),
    所以是公开函数;task_tools 的 MCP 工具名(mcp__xxx__yyy)单独映射,
    别把内部命名念给用户听。"""
    ti = tool_input or {}
    if "dispatch_session" in name or "voice_dispatch_task" in name:
        return "正在安排后台任务"
    if "continue_session" in name:
        return "正在接续会话"
    if "query_session" in name or "list_sessions" in name:
        return "正在查会话状态"
    if name.startswith("mcp__"):
        return "正在使用工具"
    if name == "Bash":
        cmd = (ti.get("command") or "").strip()
        return f"正在执行:{cmd[:40]}" if cmd else "正在执行命令"
    if name == "Read":
        p = ti.get("file_path") or ""
        return f"正在读取 {Path(p).name}" if p else "正在读取文件"
    if name in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        p = ti.get("file_path") or ti.get("notebook_path") or ""
        return f"正在写入 {Path(p).name}" if p else "正在写入文件"
    if name in ("Grep", "Glob"):
        pat = ti.get("pattern") or ""
        return f"正在搜索「{pat[:20]}」" if pat else "正在搜索"
    if name == "WebSearch":
        q = (ti.get("query") or "").strip()
        return f"正在搜索:{q[:24]}" if q else "正在搜网页"
    if name == "WebFetch":
        host = urlparse(ti.get("url") or "").netloc
        return f"正在读网页:{host}" if host else "正在读网页"
    if name in ("Agent", "Task"):
        desc = (ti.get("description") or "").strip()
        return f"正在派子任务:{desc[:20]}" if desc else "正在派子任务"
    return f"正在使用 {name}"


def _split_summary_tag(result_text: str) -> tuple[str, str | None]:
    """从任务回复里拆出 [[SUMMARY: ...]] 标记(见 _SUMMARY_TAG_INSTRUCTION)。
    返回 (去掉标记后的正文, 摘要或 None)——标记缺失时摘要为 None,由调用方
    自己决定怎么兜底,不在这里悄悄降级。"""
    text = result_text or ""
    m = _SUMMARY_TAG_RE.search(text)
    if not m:
        return text, None
    summary = _MD_STRIP_RE.sub("", m.group(1)).strip()
    clean = (text[: m.start()] + text[m.end() :]).rstrip()
    return clean, (summary[:_SUMMARY_MAX] if summary else None)


def _summarize(result_text: str) -> str:
    """结果压成 ≤50 字一句话(F7)的兜底:朴素截断,不再为了压摘要单独开一次
    LLM 会话——那样每次都要重付一整套 skills/MCP 工具表的打包成本(2026-07-28
    token 审计:单次最高 8.8 万 fresh token,只为了一句 ≤50 字的话)。正常路径
    走 _split_summary_tag 拿模型顺手带出的标记,只有标记缺失才落到这里。"""
    text = _MD_STRIP_RE.sub("", (result_text or "").strip())
    if not text:
        return "(没有产出内容)"
    if len(text) <= _SUMMARY_MAX:
        return text
    return text[: _SUMMARY_MAX - 1] + "…"


async def _push_budget_warning(row: dict, session_key: str, note: str) -> None:
    """80% 提醒推到手机(Web Push)。推送不可用/失败都不影响任务继续跑。"""
    try:
        from ..gateway.adapters.web_push import PUSH  # 懒加载:core 不在导入期依赖网关

        await PUSH.notify(
            title=f"后台任务快到 token 上限:{row.get('title') or '任务'}",
            body=note, conv=session_key, kind="proactive",
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[task_runner] 预算提醒推送失败:{exc}", flush=True)


def _cron_job_budget(job_id: str | None) -> int | None:
    """按调度配置身份读取预算，不把执行 id 当作 job_id。"""
    try:
        from ..cron import scheduler  # 懒加载:cron 包依赖本模块,顶部 import 会循环

        for job in scheduler.load_jobs():
            if job.get("id") == job_id and job.get("budget_tokens"):
                return int(job["budget_tokens"])
    except Exception:  # noqa: BLE001 —— 读不到 job 就用全局默认
        pass
    return None


def _counts_daily(row: dict) -> bool:
    """哪些任务计入每日总量:无人值守的 cron / 语音派活;网页派出的独立会话不算。"""
    return row.get("origin") != "chat"


def _token_budget(row: dict) -> tuple[int, str]:
    from . import dispatch as dispatching

    budget, refused = _source_token_budget(row)
    if refused or not dispatching.enabled():
        return budget, refused
    return dispatching.limit_budget(row.get("session_key", ""), budget, row.get("origin", "chat"))


def _source_token_budget(row: dict) -> tuple[int, str]:
    """本轮 token 上限 + 超每日总量时的拒跑原因(空串=可以跑)。0=不限。"""
    if row.get("origin") == "chat":
        return config.CHAT_TASK_TOKEN_BUDGET, ""
    per_run = _cron_job_budget(row.get("job_id")) or config.TASK_TOKEN_BUDGET
    cap = config.BG_DAILY_TOKEN_BUDGET
    if not cap:
        return per_run, ""
    remaining = cap - tasks.daily_usage()
    if remaining <= 0:
        return 0, (
            f"今天后台任务的 token 总量已达上限({cap // 10000} 万),这一轮没有启动;"
            "明日额度恢复，但本轮不会因此自动续跑。请先核对已有结果，再安排未完成项；"
            "定时任务仍按原计划触发。急用需确认后调整 BG_DAILY_TOKEN_BUDGET，不能靠压缩恢复额度"
        )
    return (min(per_run, remaining) if per_run else remaining), ""


def _budget_recovery_note(used: int, budget: int) -> str:
    """不用额外模型调用收尾；压缩不能恢复额度，也不能保证外部操作可安全重放。"""
    return (
        f"⚠️ 本轮 token 预算已用尽（已用 {used:,} / 上限 {budget:,}），已停止，未自动续跑。\n\n"
        "已保留已有输出和工具记录；中断不代表已执行的外部操作被撤销。\n\n"
        "**处理方案**\n"
        "1. 先核对工具记录与发信、导入等外部回执，区分已完成、未完成和结果待核实项；"
        "结果未核实前不要重复提交。\n"
        "2. 需要续接时，可在本会话要求“先只读核对已完成项，列出未完成项及续接计划”；"
        "确认计划后仅处理未完成项，对外写操作仍须遵循原有授权。\n"
        "3. 上下文接近窗口上限时可先压缩，但压缩不恢复 token 预算；"
        "单次工作过大应拆成小批，确有需要再确认调高该任务预算。"
        "当天后台总额度耗尽则等额度恢复，不自动重试、不清零用量。"
    )


def _timeout_min(row: dict) -> int:
    """网页独立会话默认不限时，其他无人值守任务保留兜底超时。"""
    if row["origin"] == "chat":
        return config.CHAT_TASK_TIMEOUT_MIN
    return config.TASK_TIMEOUT_MIN


async def _run(task_id: str, turn_text: str | None = None, *, fresh: bool = False,
               approval_retry: ApprovalRetry | None = None, model_handoff: ModelHandoff | None = None) -> None:
    key = tasks.session_key(task_id)
    row = tasks.get(task_id) or {}
    review_cwd = row.get("review_cwd") if row.get("execution_profile") == "review" else None
    async with session_lease(key), checkout_lease(review_cwd):
        if review_cwd and not os.path.isdir(review_cwd):
            raise ValueError("待评审的工作树已不可用")
        if not session_store.is_deleted_web_session(key):
            opts = {"approval_retry": approval_retry} if approval_retry else {}
            if model_handoff:
                opts["model_handoff"] = model_handoff
            await _run_with_workspace(task_id, turn_text, fresh=fresh, **opts)


def continuation_context(task: dict | None, session_key: str, instruction: str) -> str:
    # cron 每次提供最新任务正文；/clear 后不恢复已丢弃的原任务。
    if not task or task.get("origin") == "cron":
        return ""
    original = task.get("prompt") or ""
    if not original or not session_store.starts_with_user_prompt(session_key, original):
        return ""
    original = danger.redact_secrets(original.strip())
    if not original or original == instruction.strip():
        return ""
    return original


def _approval_instruction(retry: ApprovalRetry, task: dict) -> str:
    if retry.resume:
        return ("主人补批了原轮等待的操作。只重试当时被拦截的那一步，先核对是否已经执行；"
                "其余操作照常审批，不重复执行已完成事项。请实际核验结果并报告。")
    return ("主人明确请求用当前模型重新执行原任务的未完成事项。此前的审批不再有效。"
            "先核对草稿、已完成工作和外部回执；不要重复创建、发送或写入已经完成的内容。"
            "如果不能确认某项外部操作是否已完成，先停下说明。"
            f"\n\n原任务：\n{task['prompt']}")


def _retry_matches(retry: ApprovalRetry, shared: SharedTurn, previous_turn: int | None) -> bool:
    return (retry.model == (shared.chosen_model or config.MODEL)
            and (not retry.resume or (retry.resume == shared.resume and retry.source_turn_id == previous_turn)))


async def _run_with_workspace(task_id: str, turn_text: str | None, *, fresh: bool,
                              approval_retry: ApprovalRetry | None = None,
                              model_handoff: ModelHandoff | None = None) -> None:
    """跑一个任务的一轮对话。turn_text 为 None(首次派发)用 row['prompt'];
    非 None(追问/cron 再次触发)则是这一轮实际发给模型的文本——历史靠 resume 接,
    不用每次都把全部历史重新拼进 prompt(见 append())。"""
    from . import task_events

    row = tasks.get(task_id)
    if row is None:
        return
    if row.get("kind") == "research":
        raise RuntimeError("原生深度研究已移除，历史研究只支持查看")
    session_key = tasks.session_key(task_id)
    inline_goal = tasks.is_inline_goal(row)
    goal = tasks.goal_state(row)
    if not tasks.is_inline_research(row):
        session_store.set_conv_archived(session_key, False)
    prompt_text = turn_text if turn_text is not None else row["prompt"]
    previous_turn = session_store.latest_turn_id(session_key) if approval_retry else None
    # 派发的这一轮对话也落进跟普通文字对话共用的 session_store(不只是 voice.db 里的
    # result_full 摘要)——这样任务完成后用户能在侧边栏"后台任务"分组里看到完整对话,
    # 并且能继续用文字追问(续聊直接走 web 发消息路径的 converse(),见 web.py)。
    source_access = approval_retry.source_access if approval_retry else tasks.automatic_access(row)
    handoff_text = engine_replay.remote_task_handoff(session_key, row) if model_handoff else ""
    previous_draft, saved_blocks = '', []
    if inline_goal:
        source_access = {**source_access, 'inline_goal_id': task_id, 'inline_goal_run': row['run_version']}
    if inline_goal and (turn_id := goal.get('turn_id')):
        previous_draft, saved_blocks = session_store.resume_goal_turn(session_key, turn_id, source_access)
    else:
        turn_id = session_store.start_turn(session_key, '' if inline_goal else prompt_text, source_access=source_access)
        if inline_goal:
            goal['turn_id'] = turn_id
            if not tasks.bind_goal_reply(row, goal):
                session_store.cancel_turn(turn_id, session_key=session_key)
                raise RuntimeError('持续目标状态已变化，未启动执行。')
    from . import dispatch as dispatching

    coordinate = dispatching.enabled() and not inline_goal
    execution_id = None
    if coordinate and turn_id is not None:
        execution_id = dispatching.begin(session_key, turn_id, source_access)
    sdk_session_id: str | None = None
    chosen_at_start = ""
    # Git 项目任务必须在专属 worktree + 分支(vococo/<task_id>)执行;创建失败就让任务失败,
    # 绝不能回退 row["cwd"] 的主检出目录。非 Git 目录仍可原样执行资料类任务。
    effective_cwd = row["cwd"]
    cwd_token = None
    last_progress_ts = 0.0
    result_text = ""
    status = "failed"
    error_note = ""
    used_tokens = 0  # 本轮新鲜 token,收尾计入每日总量
    budget_exceeded = False
    tool_calls = 0  # 本轮顶层工具调用次数(子代理内部的不算),记进运行指标
    started_at = time.monotonic()
    token_budget, over_daily = _source_token_budget(row) if inline_goal else _token_budget(row)
    evidence = goals.Evidence(goal['criterion']) if goal else None
    reviewed = False
    if goal:
        if dispatching.enabled() and (cap := dispatching.chain_budget(row['origin'])):
            goal['budget'] = min(goal['budget'], cap)
        remaining = max(0, goal['budget'] - goal['used'])
        token_budget = min(token_budget or remaining, remaining)
    # 录过程时间线(工具调用 + 正文交错),跟普通文字对话(gateway/core.py converse())
    # 对齐——否则任务跑完侧边栏只看得到最后一句摘要,回溯不了 AI 到底做了什么。
    shared = SharedTurn(session_key, turn_id,
                        fresh=fresh or model_handoff is not None or (row.get("origin") == "cron" and turn_text is None))
    if model_handoff:
        shared.chosen_model = model_handoff.target
    if inline_goal and (paused_sdk := goal.pop('paused_sdk', None)):
        shared.resume = paused_sdk
        goal.pop('paused_base_sdk', None)
        goal['segment_sdk'] = paused_sdk
    retry_matches = not approval_retry or _retry_matches(approval_retry, shared, previous_turn)
    if approval_retry and not approval_retry.resume:
        # 新 SDK 会话仍用原任务历史交接，但绝不复用旧 transcript 或许可。
        shared.resume = None
    replay = None
    if approval_retry and approval_retry.resume and retry_matches and turn_id is not None:
        replay = danger.ApprovalReplay(session_key, turn_id, approval_retry.operation_key)
    timeline = shared.timeline
    if inline_goal:
        shared.draft = previous_draft
        timeline.blocks = saved_blocks
    sink = None
    draft_text = ""
    draft_start = len(previous_draft)
    final_reply = None
    single_verified = False

    def waiting_on_goal():
        if inline_goal:
            parked = goal_lark_writes.blocked_notices(task_id) if goal.get('lark_base') else set()
            since = goal.get('resumed_at', 0)
            if parked or since:
                return notices.goal_turn_waiting(session_key, turn_id, parked, since)
        return notices.turn_waiting(session_key, turn_id)

    async def _observe(ev) -> None:
        nonlocal result_text, last_progress_ts, error_note, sdk_session_id, used_tokens, tool_calls
        nonlocal draft_text, final_reply, budget_exceeded
        if evidence:
            evidence.observe(ev)
            if evidence.lark_target and not evidence.lark_readback_ok:
                # 表格任务先以真实工具卡说明状态，不能把未调用时的模型猜测写入用户回复。
                if isinstance(ev, TextDelta):
                    return
                if isinstance(ev, Done):
                    ev.reply.text = ''
        if inline_goal and isinstance(ev, SessionStarted) and goal.get('segment_sdk') != ev.session_id:
            goal['segment_sdk'] = ev.session_id
            if not tasks.bind_goal_reply(row, goal):
                raise RuntimeError('持续目标状态已变化，未保存执行会话。')
        if not model_handoff or not isinstance(ev, (SessionStarted, ContextUsage, Done)):
            await shared.observe(ev)
        draft_text = shared.draft[draft_start:]
        sdk_session_id = shared.resume
        if isinstance(ev, ToolStarted) and ev.parent_id is None:
            tool_calls += 1
        elif isinstance(ev, ToolInput) and ev.parent_id is None:
            now = time.monotonic()
            if now - last_progress_ts >= _PROGRESS_THROTTLE_SEC:
                last_progress_ts = now
                tasks.set_progress(task_id, progress_text(ev.name, ev.tool_input))
                _notify_activity(task_id)
        elif isinstance(ev, BudgetWarning):
            note = (
                f"⚠️ token 已用 {ev.used * 100 // ev.budget}%"
                f"(约 {ev.used // 10000} 万 / 上限 {ev.budget // 10000} 万),超过上限会自动停止"
            )
            tasks.set_progress(task_id, note)
            _notify_activity(task_id)
            await _push_budget_warning(row, session_key, note)
        elif isinstance(ev, Done):
            final_reply = ev.reply
            result_text = ev.reply.text
            sdk_session_id = ev.reply.sdk_session_id
            used_tokens = max(used_tokens, ev.reply.stream_tokens, ev.reply.turn_tokens)
            budget_exceeded = ev.reply.budget_exceeded
            if ev.reply.is_error:
                error_note = ev.reply.error or "模型返回了错误"

    async def _drive() -> None:
        nonlocal result_text, last_progress_ts, error_note, sdk_session_id, used_tokens, tool_calls
        nonlocal chosen_at_start, reviewed, single_verified
        if not retry_matches:
            error_note = "任务的模型或历史已变化，未执行，请重新确认"
            return
        if over_daily:
            error_note = over_daily
            return
        # 会话选定的模型——派发/追问时(dispatch 的 model 参数)已经提前写进
        # session_meta(见 dispatch()),这里读出来传给 stream_turn;没设过就是
        # 空串,stream_turn 内部 providers.resolve(None,...) 自动落到全局默认。
        chosen_at_start = shared.chosen_model
        model = chosen_at_start or config.MODEL
        if goal and goal.get('model') != model:
            error_note = '持续目标的模型已变化，未执行。请重新发起目标。'
            return
        expected_route = None
        if row.get("model_plan") and turn_text is None and row["run_version"] == 1:
            expected_route = dispatching.check_model_plan(json.loads(row["model_plan"]), chosen_at_start)
        # 起跑先记下本轮计划模型：running 期间回执不报上一轮的旧模型，收尾再用 SDK 回报覆盖。
        tasks.set_run_model(task_id, model)
        # 追加的标记指令只喂给模型,不进 turns 表(session_key.start_turn 存的是
        # 上面干净的 prompt_text)——收尾时从回复里抠出来,见 _split_summary_tag。
        def track_usage(tokens):
            nonlocal used_tokens
            used_tokens = max(used_tokens, tokens)
            if inline_goal and used_tokens > goal.get('segment_used', 0):
                goal['segment_used'] = used_tokens
                if not tasks.bind_goal_reply(row, goal):
                    raise RuntimeError('持续目标状态已变化，未继续消耗额度。')
            if coordinate:
                dispatching.record_usage(session_key, turn_id, used_tokens, execution_id=execution_id)
                _, refused = dispatching.limit_budget(session_key, token_budget, row.get("origin", "chat"))
                if refused:
                    raise ValueError(refused)

        execution = {"token_budget": token_budget, "usage_callback": track_usage}
        if expected_route:
            execution["expected_route"] = expected_route
        instruction = _approval_instruction(approval_retry, row) if approval_retry else prompt_text
        if goal:
            if inline_goal:
                if (base_url := goal.get('lark_base')) and not goal.get('lark_resolved'):
                    probe_id = f'goal-base-{task_id}'
                    await _observe(ToolStarted(goal_lark.TOOL, probe_id))
                    profile = goal.get('lark_profile')
                    await _observe(ToolInput(name=goal_lark.TOOL, tool_id=probe_id,
                                             tool_input=goal_lark.args_for(base_url, profile)))
                    try:
                        resolved_base = await goal_lark.probe(session_key, base_url, profile)
                        if goal.get('lark_resume_base') and resolved_base['base-token'] != goal['lark_resume_base']:
                            raise ValueError('飞书返回的工作簿与已确认的续办范围不同，未继续。')
                        goal['lark_resolved'] = resolved_base
                    except ValueError as exc:
                        await _observe(ToolFinished(goal_lark.TOOL, False, str(exc), probe_id))
                        error_note = str(exc)
                        return
                    await _observe(ToolFinished(goal_lark.TOOL, True, '已定位目标表（未读写记录）', probe_id,
                                                detail=json.dumps(goal['lark_resolved'], ensure_ascii=False)))
                if resolved := goal.get('lark_resolved'):
                    if not tasks.bind_goal_reply(row, goal):
                        raise RuntimeError('目标状态已变化，未使用表格写入权限。')
                    evidence.lark_target = (resolved['base-token'], resolved['table-id'])
                    evidence.lark_profile = goal.get('lark_profile')
                    evidence.lark_field_only = bool(goal.get('lark_field_only'))
                instruction = goals.instruction(goal, row['prompt'])
                if goal['steps'] or goal.get('resume_generation'):
                    execution['require_resume'] = True  # SDK 会话丢失时不盲目重放外部操作。
                execution['goal_stop_hook'] = goals.stop_hook(
                    goal, evidence, effective_cwd,
                    lambda: (time.time() < goal['deadline'] and used_tokens < token_budget
                             and not waiting_on_goal()
                             and not (goal.get('lark_base') and goal_lark_writes.verified_single(task_id, row['prompt']))),
                )
            else:
                instruction += '\n\n' + goals.instruction(goal, row['prompt'])
            if goal.get('route'):
                execution['expected_route'] = goal['route']
            execution['disallowed_tools'] = ['Agent', 'Task', 'mcp__vococo__dispatch_session',
                                             'mcp__vococo__delegate_to_agent', 'mcp__vococo__continue_session',
                                             'mcp__vococo__dispatch_task', 'mcp__vococo__run_subagent',
                                             'mcp__vococo__add_cron_job', 'mcp__vococo__update_cron_job',
                                             'mcp__vococo__restart_self']
            if inline_goal:
                execution['disallowed_tools'].append('mcp__vococo__send_message')
        if model_handoff:
            if not (shared.alive() and model_handoff.matches(session_key)
                    and session_store.active_source_access(session_key) == source_access):
                raise ValueError("任务模型或会话已在另一处变化，未发送交接正文")
            execution.update(expected_route=model_handoff.route, task_context=handoff_text, include_external_context=False)
        elif approval_retry:
            execution["require_resume"] = bool(approval_retry.resume)
        elif turn_text is not None:
            remote = source_access.get("remote_brain") is True
            if remote:
                execution["require_resume"] = True
            if route := (remote_task_resume_route(session_key, model) if remote else ""):
                # 新 SDK 已持有经筛选的正文，不再补发旧首轮或迟到的网页回执。
                execution.update(expected_route=route, include_external_context=False)
            elif original := continuation_context(row, session_key, instruction):
                execution["task_context"] = engine_replay.remote_task_text(original) if remote else original
        async for ev in stream_run(
            shared, instruction if inline_goal else instruction + _SUMMARY_TAG_INSTRUCTION,
            stream_fn=stream_turn, model=model, cwd=effective_cwd,
            allow_precompact=not approval_retry,
            is_explicit_project=bool(row.get("cwd_explicit")), session_key=session_key,
            max_turns=config.TASK_MAX_TURNS, **execution,
        ):
            await _observe(ev)
        if inline_goal and evidence.pending and not error_note:
            error_note = '仍有工具回执未确认。已停止，请先核对结果，不自动重做。'
        single_verified = bool(inline_goal and goal.get('lark_base')
                               and goal_lark_writes.verified_single(task_id, row['prompt']))
        if single_verified:
            evidence.lark_readback_ok = True
            reviewed = True
        if (not single_verified and goal and goal.get('route') and evidence.receipts and not evidence.pending and final_reply
                and not (error_note or budget_exceeded)
                and (inline_goal or goal_review.review_candidate(result_text))
                and not waiting_on_goal()):
            base = used_tokens
            reviewed = await goal_review.review(
                row['prompt'], goal.get('scope', ''), evidence.receipts, stream=stream_turn, model=model,
                route=goal['route'], budget=token_budget - base, track=lambda n: track_usage(base + n),
            )

    # 登记本轮属于哪个任务会话:审批闸据此把要批的操作推到 Web 任务会话、记审批记录/待批队列
    task_session_token = danger.set_task_session(session_key, inherit_pending=not (approval_retry or model_handoff),
                                                isolate_grants=inline_goal)
    replay_token = danger.approval_replay.set(replay) if replay else None
    retry_token = danger.approval_retry_active.set(bool(approval_retry))
    from ..gateway import clarify

    source_token = None
    chat_token = None
    try:
        if inline_goal and (adapter := clarify.background_adapter()):
            chat_token = clarify.set_current(session_key, adapter, tasks.conversation_id(row))
        sink = (await task_events.inline_goal_sink(task_id, session_key, turn_id, previous_draft, saved_blocks)
                if inline_goal else task_events.create_stream_sink(session_key))
        shared.sink = sink
        if inline_goal:
            # 内部段间只分段落，开始说明与后续产出都落在同一回复。
            lead = '\n\n' if previous_draft else goals.STARTED + '\n\n' if not goal['steps'] else ''
            if lead:
                shared.draft += lead
                timeline.text(lead)
                await shared.send('text', lead)
            draft_start = len(shared.draft)
        if turn_id is not None:
            source_token = clarify.bind_turn(session_key, turn_id, model=shared.chosen_model or config.MODEL)
        if inline_goal:
            effective_cwd = await worktree.execution_cwd(session_key)
        else:
            effective_cwd = row.get("review_cwd") if row.get("execution_profile") == "review" else await worktree.execution_cwd_for_task(row["cwd"], task_id)
        cwd_token = danger.set_cwd(
            effective_cwd,
            project_root=row["cwd"] if effective_cwd != row["cwd"] else None,
        )
        timeout_min = _timeout_min(row)
        if goal:
            if timeout_min > 0:
                goal['deadline'] = min(goal['deadline'], row['created_at'] + timeout_min * 60)
            remaining = goal['deadline'] - time.time()
            if remaining <= 0 or token_budget <= 0:
                error_note = '持续目标时限或 token 预算已用尽，未执行。'
            else:
                await asyncio.wait_for(_drive(), timeout=remaining)
        elif timeout_min > 0:
            await asyncio.wait_for(_drive(), timeout=timeout_min * 60)
        else:
            await _drive()
        if model_handoff and not (error_note or budget_exceeded):
            if not shared.alive() or session_store.active_source_access(session_key) != source_access:
                raise ValueError("原会话已变化，未保存模型切换，请核对本轮结果")
            model_handoff.promote(session_key, final_reply.sdk_session_id if final_reply else None)
        status = "failed" if error_note else "done"
    except asyncio.CancelledError:
        status = "cancelled"
    except asyncio.TimeoutError:
        error_note = ('持续目标达到时限，未自动续跑。' if goal else f"超时(超过 {timeout_min} 分钟)")
    except Exception as exc:  # noqa: BLE001 —— 兜底:任何异常都要走到终态收尾,不留 running 僵尸
        error_note = f"执行出错:{exc}"
    finally:
        if source_token is not None:
            clarify.unbind_turn(session_key, turn_id, source_token)
        if chat_token is not None:
            clarify.reset_current(chat_token)
        if cwd_token is not None:
            danger.reset_cwd(cwd_token)
        if replay_token is not None:
            danger.approval_replay.reset(replay_token)
        danger.approval_retry_active.reset(retry_token)
        danger.reset_task_session(task_session_token)
        if used_tokens and _counts_daily(row):
            try:
                tasks.add_daily_usage(used_tokens)
            except Exception as exc:  # noqa: BLE001 —— 记账失败不影响任务收尾
                print(f"[task_runner] 每日用量记账失败:{exc}", flush=True)

    # 实际执行模型：SDK 回报优先；没跑到 Done(取消/出错)时退回本轮选定或默认模型。
    # 记在任务自己这一行，网页端之后改会话模型不影响回执。
    preferred_model = shared.chosen_model or config.MODEL
    actual_model = (
        (getattr(final_reply, "model", "") if final_reply is not None else "")
        or preferred_model
    )
    try:
        if final_reply is not None or not row.get("model_plan"):
            tasks.set_run_model(task_id, _canonical_run_model(actual_model, preferred_model))
    except Exception as exc:  # noqa: BLE001 —— 模型快照写失败不影响任务收尾
        print(f"[task_runner] 执行模型记录失败:{exc}", flush=True)

    try:
        tasks.set_run_metrics(task_id, used_tokens, time.monotonic() - started_at, tool_calls)
        if coordinate:
            dispatching.record_usage(session_key, turn_id, used_tokens, execution_id=execution_id)
    except Exception as exc:  # noqa: BLE001 —— 指标只是统计,写失败不影响任务收尾
        print(f"[task_runner] 运行指标记账失败:{exc}", flush=True)

    shared.flush_draft()
    result_text = result_text or draft_text
    if budget_exceeded and status != "cancelled":
        status = "failed"
        if goal:
            total = goal['used'] + used_tokens
            error_note = (f"持续目标触及 token 预算（累计已用 {total:,} / {goal['budget']:,}；"
                          f"本段上限 {token_budget:,}）。已保留进度，先核对未确认的写入，再接着做未完成的部分。")
        else:
            note = _budget_recovery_note(used_tokens, token_budget)
            clean_text, _ = _split_summary_tag(result_text)
            result_text = f"{clean_text}\n\n{note}".strip()
            timeline.text(f"\n\n{note}")
            error_note = "本轮 token 预算已用尽，未自动续跑；先核对外部回执，再拆分未完成项续接；压缩不恢复额度"

    if over_daily and not result_text:
        result_text = over_daily
        timeline.text(over_daily)

    result_text = danger.redact_secrets(result_text)
    stored_text = result_text
    if goal:
        segment_sdk = goal.pop('segment_sdk', None)
        goal.pop('segment_used', None)  # 本段实际消耗由下方收尾一次性计入总量。
        waiting = status != 'cancelled' and waiting_on_goal()
        parked = (inline_goal and goal.get('lark_base') and not single_verified
                  and goal_lark_writes.waiting_for_write(task_id))
        if approval_retry and replay and not replay.succeeded and status == 'done':
            status = 'failed'
            error_note = '原审批操作未确认执行，持续目标未自动续跑。'
        interrupted_write = parked and (status != 'done' or final_reply is None)
        scope_pending = inline_goal and evidence.lark_scope_pending
        if status != 'cancelled' and (scope_pending or waiting or interrupted_write
                                       or (status == 'done' and final_reply is not None)):
            status, note = goals.checkpoint(goal, evidence, effective_cwd, used_tokens,
                                            blocked=waiting or interrupted_write, reviewed=reviewed, parked=parked)
            goal['waiting'] = status == 'paused' or (not inline_goal and waiting)
            if status == 'paused':
                base_sdk = session_store.get_sdk_session_id(session_key)
                goal.update(paused_sdk=segment_sdk or base_sdk, paused_base_sdk=base_sdk)
            if status == 'done' and single_verified:
                note = '单格回填已通过写前空值、写后回读验收。'
        else:
            status = 'cancelled' if status == 'cancelled' else 'failed'
            goal['steps'] += 1
            goal['used'] += used_tokens
            goal['waiting'] = False
            note = '已取消' if status == 'cancelled' else danger.redact_secrets(error_note or '本段执行中断')
        clean_text, _ = _split_summary_tag(result_text)
        clean_text = goal_review.strip_marker(clean_text)
        stored_text = f'{clean_text}\n\n{note}' if clean_text else note
        error_note = note if status == 'failed' else ''
        if inline_goal:
            tail = clean_text if not draft_text.strip() else ''
            if status != 'queued':
                tail += ('\n\n' if shared.draft or tail else '') + note
            if tail:
                timeline.text(tail)
                shared.draft += tail
                await shared.send('text', tail)
            stored_text = shared.draft.strip()
        if inline_goal and status in ('queued', 'paused'):
            if final_reply is not None:
                shared.record_usage(final_reply)
            shared.flush_draft()
            session_store.flush_events(session_key, turn_id, timeline.blocks)
        elif turn_id is not None:
            session_store.finish_turn(turn_id, stored_text, events=timeline.blocks, session_key=session_key,
                                      failed=inline_goal and status in ('failed', 'cancelled'))
        ok = tasks.finish_goal_segment(row, goal, status, stored_text, note)
        if ok and status in ('queued', 'paused'):
            if not inline_goal:
                shared.record_usage(final_reply)
                final_reply.text = stored_text
                await task_events.emit_checkpoint(task_id, sink, final_reply, turn_id)
            if approval_retry:
                approval_retry.finish('answered' if replay and replay.succeeded else 'verify_required')
            if coordinate:
                dispatching.finish(session_key, 'done')
            if _running.get(task_id) is asyncio.current_task():
                _running.pop(task_id, None)
            _notify_activity(task_id)
            _maybe_start_next()
            return
    elif status == "cancelled":
        stored_text = (result_text + "\n\n" if result_text else "") + "(任务已取消)"
        if turn_id is not None:
            session_store.finish_turn(turn_id, stored_text, events=timeline.blocks, session_key=session_key, failed=True)
        ok = tasks.set_status(task_id, "cancelled", progress_note="已取消")
    elif status == "done":
        clean_text, tag_summary = _split_summary_tag(result_text)
        stored_text = clean_text
        if turn_id is not None:
            session_store.finish_turn(turn_id, clean_text, events=timeline.blocks, session_key=session_key)
        ok = tasks.finish(task_id, "done", clean_text, tag_summary or _summarize(clean_text))
    else:
        stored_text = result_text or f"(执行失败:{error_note})"
        if turn_id is not None:
            session_store.finish_turn(
                turn_id, stored_text, events=timeline.blocks,
                session_key=session_key, failed=True,
            )
        ok = tasks.finish(task_id, "failed", result_text, _humanize_error(error_note) if error_note else "执行失败")
    if approval_retry:
        if approval_retry.resume and not (replay and replay.used):
            approval_retry.finish("approved_unrun")
        elif status == "done" and ok and (not replay or replay.succeeded):
            approval_retry.finish("answered")
        else:
            approval_retry.finish("verify_required")
    if not ok:
        # 收尾写库被状态机拒绝 = 任务状态被别处改过(误标/竞态)。响亮记录,
        # 绝不静默吞掉——2026-07-12 事故里 finish('done') 被拒后无声无息,
        # 任务板停在假"失败",排障多绕了一大圈。
        row_now = tasks.get(task_id)
        print(
            f"[task_runner] ⚠️ 任务 {task_id} 收尾写 {status} 被拒,"
            f"库里当前状态是 {row_now['status'] if row_now else '(已不存在)'}"
            f"——它的状态被别的进程/路径改过,任务板显示的可能不是真实结局",
            flush=True,
        )

    if final_reply is not None and (not model_handoff or status == "done"):
        shared.record_usage(final_reply)
    if not inline_goal:
        _record_agent_run(task_id, status, turn_id)
    # 终态真正落库后才交出所有权；收尾异常仍由本轮 done callback 兜底。
    if _running.get(task_id) is asyncio.current_task():
        _running.pop(task_id, None)
    reply = final_reply or AgentReply(text="", tool_calls=[], cost_usd=None, is_error=False)
    reply.text = stored_text
    reply.is_error = status == "failed"
    reply.error = danger.redact_secrets(error_note or reply.error)
    from .completion import Completion

    # 自动调度显式 fresh；人工续接不能继承历史调度与派发者的通知策略。
    event = Completion(session_key, status, stored_text, turn_id) if turn_text is not None and not fresh else None
    if coordinate:
        dispatching.finish(session_key, status)
    await task_events.emit_terminal(task_id, sink=sink, reply=reply, turn_id=turn_id, completion_event=event)

    _maybe_start_next()


def _record_agent_run(task_id: str, status: str, turn_id: int) -> None:
    """从 Agent 会话派出的后台任务(非定时)跑完 → 记进该 Agent 的运行记录。

    定时任务不在这里记:它们由 cron/scheduler 的终态钩子记,还会复制一份到主会话。
    用户取消的不记——那不是一次真正的运行结果。"""
    row = tasks.get(task_id)
    if not row or not row.get("agent_id") or row.get("origin") == "cron" or status == "cancelled":
        return
    from ..memory import agents

    try:
        agents.record_run(
            row["agent_id"], {"id": task_id, "name": row["title"]},
            "success" if status == "done" else "error",
            row.get("result_summary") or row.get("result_full") or "(无输出)",
            metrics=agents.metrics_from_task(row), to_main=False, source_turn_id=turn_id,
        )
    except Exception as exc:  # noqa: BLE001 —— 记录失败不影响任务本身
        print(f"[task_runner] 写 Agent 运行记录失败:{exc}", flush=True)


def _maybe_start_next() -> None:
    """并发有空位就从队首拉一个 queued 任务起跑;没有空位/没有排队任务则什么都不做。"""
    from . import dispatch as dispatching

    while tasks.count_running() + (dispatching.running_resumes() if dispatching.enabled() else 0) < config.TASK_MAX_CONCURRENCY:
        queued = tasks.list_queued()
        if not queued:
            return
        nxt = queued[0]
        if not _owner_available(nxt):
            cancelled = tasks.set_status(nxt['id'], 'cancelled', progress_note='所属 Agent 已删除')
            _notify_activity(nxt['id'])
            if cancelled and tasks.is_inline_goal(nxt):
                asyncio.create_task(task_events.emit_terminal(nxt['id']))
            continue
        if nxt.get("kind") == "research":
            tasks.fail_research(nxt["id"], "原生深度研究已移除，不再执行")
            _notify_activity(nxt["id"])
            continue
        if not tasks.set_status(nxt["id"], "running"):
            continue  # 状态已被别处改了(如取消排队中的任务),跳过看下一个
        _notify_activity(nxt["id"])
        _running[nxt["id"]] = _spawn(nxt["id"])


def _source_agent_id(context_session_key: str | None) -> str | None:
    """派发来源会话属于哪个项目 Agent → 任务也归它(拿它的设定、结果记进它的运行记录)。

    通用 Agent 不算:语音/全局主会话派的活一向是「无主」的,不给它们套通用设定。"""
    if not context_session_key:
        return None
    from ..memory import agents

    try:
        a = agents.agent_for_session(context_session_key)
    except Exception:  # noqa: BLE001 —— 认不出归属就当无主,不影响派发
        return None
    return a["id"] if a and a["id"] != agents.GENERAL_ID else None


def _task_agent_id(reference: str | None, context_session_key: str | None) -> str:
    """执行目录不决定身份；只有显式指定目标才切换 Agent。"""
    from ..memory import agents

    if reference:
        return delegation.resolve(reference)["id"]
    return _source_agent_id(context_session_key) or agents.GENERAL_ID


def _reconcile_research_usage(row: dict, state: dict | None = None) -> None:
    if not _counts_daily(row):
        return
    state = state if state is not None else research.get(row["id"])
    if state:
        tasks.reconcile_research_usage(row["id"], state["usage"]["tokens"])


def dispatch(
    title: str,
    prompt: str,
    cwd: str | None = None,
    dispatch_platform: str | None = None,
    dispatch_chat_id: str | None = None,
    model: str | None = None,
    origin: str = "voice",
    task_id: str | None = None,
    context_session_key: str | None = None,
    session_key: str | None = None,
    job_id: str | None = None,
    agent: str | None = None,
    goal: dict | None = None,
    model_plan: dict | None = None,
) -> dict:
    """落库 + 尝试立即起跑(并发满则排队)。立即返回任务行,不等待执行。

    dispatch_platform/dispatch_chat_id: 任务是从哪个平台哪个会话派来的,
    终态通知时靠它们回推该发给谁(见 voice/notify.py)。
    model:指定要用哪个模型跑这个任务(如 claude-opus-5-5),不传就用当前全局默认——
    必须在 _maybe_start_next() 真正起跑前写进 session_meta.chosen_model,
    _run()/_drive() 才能读到(见 _drive 里的 get_chosen_model)。
    origin/task_id/session_key/job_id 透传给 tasks.create()；规则、任务和会话身份独立。
    agent:显式指定名称或 ID 才切换，否则继承来源 Agent；cwd 不改变身份。
    context_session_key:当前对话 key;cwd 未指定时，显式目标使用其工作目录，
    否则按来源会话匹配项目。执行时再由 _run() 创建任务专属 worktree。
    """
    from ..gateway import clarify

    source = clarify.get_context()
    context_session_key = source.session_key if source else context_session_key
    from ..memory import agents

    target_id = _task_agent_id(agent, context_session_key)
    access = tasks.capture_source_access(context_session_key) if context_session_key else {}
    if access.get("remote_brain") and target_id != _task_agent_id(None, context_session_key):
        raise ValueError("远程 MCP 来源不能切换派发 Agent")
    target = agents.get(target_id)
    cwd_explicit = bool((cwd or "").strip())
    cwd = config.resolve_execution_root(
        session_key=context_session_key, cwd=cwd or (target.get("workdir") if agent else None))
    options = {"cwd": cwd, "cwd_explicit": cwd_explicit or bool(agent),
               "dispatch_platform": dispatch_platform, "dispatch_chat_id": dispatch_chat_id,
               "origin": origin, "task_id": task_id,
               "session_key": session_key, "job_id": job_id,
               "agent_id": target_id, "model_plan": model_plan}
    if goal and (access.get('chain_session') or access.get('remote_brain')):
        raise ValueError('持续任务只支持由网页用户直接创建。')
    if access.get("chain_session"):
        task = delegation.create_related_task(context_session_key, title, prompt, **options)
    else:
        extra = {'kind': 'goal', 'goal': goal} if goal else {}
        task = tasks.create(title, prompt, source_session_key=context_session_key,
                            source_access=access, **options, **extra)
    if model and not model_plan:
        session_store.set_chosen_model(tasks.session_key(task["id"]), model)
    _maybe_start_next()
    _notify_activity(task["id"])
    return tasks.get(task["id"])


def resume_goal(row: dict, model: str, *, scope_confirmation: str | None = None) -> bool:
    goal = tasks.goal_state(row)
    key = row['session_key']
    sdk_session = session_store.get_sdk_session_id(key)
    if (goal.get('model') != model or goal['used'] >= goal['budget'] or not goal.get('turn_id')
            or session_store.get_chat_engine(key) != 'sdk' or not (goal.get('paused_sdk') or sdk_session)
            or ('paused_base_sdk' in goal and goal['paused_base_sdk'] != sdk_session)
            or not _owner_available(row) or session_store.is_deleted_web_session(key)):
        return False
    if goal.get('route') and goal['route'] != sdk_route_fingerprint(model):
        return False
    from . import goal_lark_resume

    recovered = goal_lark_resume.recover(row, goal)
    if recovered:
        goal_lark_resume.confirm(row, recovered, scope_confirmation)
    elif scope_confirmation:
        return False  # 旧按钮不能启动后来暂停的另一个目标。
    if not tasks.resume_paused_goal(row, recovered_scope=recovered):
        return False
    _maybe_start_next()
    return True


async def append(task_id: str, instruction: str, *, fresh: bool = False) -> dict:
    """给一个已有后台任务追加一轮指令——原地续在同一个 task_id 上,自始至终只有
    一条任务/一条 SDK 会话/一个 worktree,不再派生新任务:

    - queued(还没轮到):新指令直接并进待执行的 prompt。
    - running(正在跑):打断当前这轮,resume 回打断前已经存好的 SDK 会话 id
      (见 _run 里 SessionStarted 的早捕获),带着已经做的工作接上新指令重跑。
    - 终态(done/failed/cancelled):直接把 instruction 当这一轮的话,resume 回
      同一条 SDK 会话继续聊,不用重新交代前情。cron 任务每次到点触发都走这条
      分支(job_id 复用为 task_id,上次运行必是终态)。

    返回 {"ok": bool, "message": str, "task": dict|None}。
    """
    row = tasks.get(task_id)
    if row is None:
        return {"ok": False, "message": f"任务不存在(id={task_id})", "task": None}

    if row.get("kind") == "research":
        return {"ok": False, "message": "原生深度研究已移除，历史研究不支持续聊或恢复", "task": row}
    if row.get('kind') == 'goal':
        return {'ok': False, 'message': '持续目标不能从派发通道改写；请回来源会话使用 /goal。', 'task': row}

    if row["status"] == "queued":
        merged = f"{row['prompt']}\n\n--- 追加指令 ---\n{instruction}"
        tasks.update_prompt(task_id, merged)
        return {"ok": True,
                "message": "还没开始跑,新指令已并入待执行内容(仍是原任务)",
                "task": tasks.get(task_id)}

    if row["status"] == "running":
        await cancel_and_wait(task_id)  # 等 _run 真正收尾(sdk_session_id 已提前存好)
        started = await _start_one(tasks.get(task_id), turn_text=instruction, fresh=fresh)
        if not started:
            return {"ok": False, "message": "任务状态被别处改过,追加失败",
                    "task": tasks.get(task_id)}
        return {"ok": True,
                "message": "已打断原任务,带着已完成的进度接上新指令继续跑",
                "task": tasks.get(task_id)}

    # 终态:done / failed / cancelled —— 原地续聊
    started = await _start_one(row, turn_text=instruction, fresh=fresh)
    if not started:
        return {"ok": False, "message": "任务状态被别处改过,追加失败",
                "task": tasks.get(task_id)}
    return {"ok": True, "message": "原任务已结束,已在原任务上继续跑新指令",
            "task": tasks.get(task_id)}


def cancel(task_id: str) -> bool:
    """取消一个任务:排队中直接置 cancelled;运行中 cancel 对应 asyncio task
    (由 _run 的 except CancelledError 分支落终态)。"""
    row = tasks.get(task_id)
    if row is None:
        return False
    from . import dispatch as dispatching

    stopped_children = (dispatching.enabled() and not tasks.is_inline_goal(row)
                        and dispatching.cancel_session(row['session_key']))
    if tasks.cancel_waiting_goal(row):
        _notify_activity(task_id)
        if row['status'] == 'paused':
            asyncio.create_task(task_events.emit_terminal(task_id))
        return True
    if row["status"] == "queued":
        # 排队中取消不会走 _run 的终态收尾(没有 on_task_terminal),
        # 但已是一个终态——需要通知离线用户(Web Push / 平台推送),
        # 不只是推 SSE 给在线页面。SSE 通知走 _notify_activity,
        # Web Push/平台推送走 on_task_terminal(异步,create_task 不阻塞)。
        ok = tasks.set_status(task_id, "cancelled", progress_note="已取消(未开始)")
        if ok:
            _notify_activity(task_id)
            try:
                asyncio.get_running_loop()  # 只在有 event loop 时才发异步通知
            except RuntimeError:
                pass
            else:
                asyncio.create_task(task_events.emit_terminal(task_id))
        return ok
    if row["status"] == "running":
        t = _running.get(task_id)
        if t is not None:
            scope = _foreground_scopes.get(t)
            if scope is not None:
                session_store.mark_outbox_cancelled(row["session_key"])
                scope.cancel()
            else:
                t.cancel()
            return True
    return stopped_children


async def cancel_and_wait(task_id: str, timeout: float = 10.0) -> None:
    """取消并等运行中的任务收尾完成。

    删除任务会话前必须走这个而不是 cancel():cancel 只是发出取消请求,
    _run 的收尾还会 finish_turn 写回会话——先删会话再等它写,会话就"复活"了。
    asyncio.wait 超时不抛也不重复 cancel,超时就放弃等待(收尾极端卡住时删除照常进行)。
    """
    cancel(task_id)
    t = _running.get(task_id)
    if t is not None:
        await asyncio.wait({t}, timeout=timeout)


def pause_interrupted_goal_writes() -> None:
    """只保留已记账的写入现场；服务启动不重放，必须由原会话明确续接。"""
    for row in tasks.list_running():
        if not tasks.is_inline_goal(row) or row['id'] in _running:
            continue
        state = tasks.goal_state(row)
        if (not state.get('lark_resolved') or not state.get('turn_id')
                or not goal_lark_writes.journal(row['id'])):
            continue
        state['used'] += state.pop('segment_used', 0)
        base_sdk = session_store.get_sdk_session_id(row['session_key'])
        sdk_session = state.pop('segment_sdk', None) or state.get('paused_sdk') or base_sdk
        if not sdk_session or time.time() >= state['deadline'] or state['used'] >= state['budget']:
            tasks.bind_goal_reply(row, state)
            continue
        state.update(waiting=True, paused_sdk=sdk_session, paused_base_sdk=base_sdk)
        tasks.finish_goal_segment(row, state, 'paused', row.get('result_full') or '',
                                  '服务重启，待核对飞书回执。回复「继续」即可接续。')


async def heal_after_restart() -> None:
    """保留历史研究与补账，但不再恢复执行；普通任务沿用原有清理逻辑。"""
    records = tasks.list_research()
    protected = set(_running)
    terminal_ids = []
    for row in records:
        task_id = row["id"]
        if task_id in _running:
            continue
        try:
            # 终态也可能因上次账本故障漏记，但只能补账，绝不自动重开。
            _reconcile_research_usage(row)
            if row["status"] in {"queued", "running"}:
                tasks.fail_research(task_id, "原生深度研究已移除，不再自动恢复")
                terminal_ids.append(task_id)
            elif tasks.is_inline_research(row) and not row.get("research_delivered_at"):
                terminal_ids.append(task_id)
        except Exception as error:
            if tasks.fail_research(task_id, f"研究恢复失败:{error}"):
                terminal_ids.append(task_id)
            else:
                print(f"[task_runner] 研究 {task_id} 对账失败:{error}", flush=True)
        protected.add(task_id)
    # 网页追问借用任务执行槽，但不属于原后台派单。按聊天库终态释放，重发由网页队列负责。
    for row in tasks.list_running():
        if row["id"] in protected:
            continue
        if result := session_store.web_task_result(row):
            status, text = result
            clean, summary = _split_summary_tag(text)
            tasks.finish(row["id"], status, clean, summary or _summarize(clean))
    terminal_ids.extend(row["id"] for row in tasks.mark_orphans_failed(exclude_ids=protected))
    # 通知会让出事件循环；先清理旧执行，不能把通知期间新开始的网页重发判为中断。
    from . import dispatch as dispatching

    if dispatching.enabled():
        dispatching.recover()
    for task_id in terminal_ids:
        await task_events.emit_terminal(task_id)
    task_events.recover_agy_results()
    delegation.wake()  # 包括上次已终态但回执尚未确认的任务。
    _maybe_start_next()


task_events.register_terminal_handler(delegation.on_terminal)
