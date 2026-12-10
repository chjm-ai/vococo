"""定时调度 + 心跳(参考 Hermes 的 cron ticker)。

- 每 SCHEDULER_TICK_SEC 秒一跳:写心跳时间戳 + 触发到期任务
- 任务存 data/cron_jobs.json,支持 cron / interval / once 三种调度

job 结构:
{
  "id": "morning", "name": "晨间简报", "prompt": "...",
  "schedule": {"kind": "cron", "expr": "0 8 * * *"}        # 或 {"kind":"interval","minutes":60} / {"kind":"once","run_at": <epoch>}
  # 事件触发(见 cron/events.py):{"kind":"webhook","secret":"..."} / {"kind":"watch","path":"/目录","glob":"*.m4a"}
  "conv": "session:<uuid>",   # 该任务专属会话,历次运行结果落在这里(侧栏可点开看)
  "target": {"platform": "web", "chat_id": "conv1"},  # 显式额外投递目标（可选）
  "cwd": "/path/to/project",  # 项目根目录;执行时若为 git 仓库会开专属 worktree
  "model": null, "enabled": true,
  "reminders_enabled": null,  # 默认仅提醒异常、一次性任务和有送达回执的巡检；true 也提醒常规完成；false 关闭主动提醒
  "next_run_at": null, "last_run_at": null, "last_status": null,
  "mode": "script",              # 可选,不填/其它值 = 默认 Agent 任务(下面走 task_runner)
  "command": "python xxx.py",    # mode=="script" 时必填:直接跑的 shell 命令
  "summarize_prompt": "...",     # mode=="script" 可选:命令输出有信号时才用它总结
  "failure_policy": "default",   # default / always_notify / always_notify_script
  "track_script_runs": false,    # 脚本运行编号、未确认通知与补播协议；脚本需配合
  "agent_id": "b4f34820e8",      # 可选:所属 Agent(memory/agents.py),用于运行记录归属
}

2026-07-29 通用化:cron 触发的每一轮执行,不再自己起一个孤立的 run_turn(无历史、
无 worktree、无并发上限),改走 core/task_runner.py 那套语音/cron/chat 三方共用的
统一后台任务引擎——job_id、task_id、会话 key 独立,通过任务映射关联:
第一次触发 dispatch,以后每次到点都是对同一个 task 再 append 一轮,天然
获得 resume(job 记得上次跑过什么)/worktree(能安全改文件)/并发上限(慢任务不再
卡住整个调度循环)。运行结束后进入 core/completion.py 的统一完成入口，
调度器通过 _prepare_completion 准备统计、静默策略和结果副本，
不再像以前那样在 _run_job 里同步等它跑完再处理——_tick 触发完就该去处理下一个
到期任务/写心跳,不能被一个慢任务拖住整个调度器。

2026-08-15 加「脚本任务」模式(mode=="script",见 _run_script_job):有些任务
本质是"跑一个脚本、把输出当结果"(如人脉画像扫描),走 Agent 任务为此也要
重付一整套系统提示+工具定义+多轮往返的成本,即使脚本大多数时候什么新东西
都没跑出来。脚本任务直接 subprocess 跑 command,不进 Agent;命令输出末尾若带
##CRON_SIGNAL:0/1## 标记(约定,见 memory/people_scan_cli.py 的实现示例),0
表示没有实质产出——原始输出直接当结果,零 LLM 调用;1(或没带标记,保守当
"有事"防止吞掉未知格式的输出)才用 providers.sidecar_chat 顺手总结一次
(同样不是完整 Agent 会话,没有工具/系统提示开销)。
特例:成功退出、信号 0 且除标记外没有任何输出 → 完全静默(不落会话、不推送),
给"没事别打扰"的高频巡检用。脚本成功运行但发现需要处理的问题时，可独占一行输出
##CRON_ATTENTION##，触发异常通知但不把巡检本身算作执行失败。
"""
from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import shlex
import signal
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from functools import wraps
from hashlib import sha256
from pathlib import Path
from typing import Awaitable, Callable

import anyio
from croniter import croniter

from .. import config, providers
from ..instance_config import section as instance_section
from ..core import task_events, task_runner, tasks as bg_tasks
from ..memory import session_store
from . import events

PushFn = Callable[[str, object, str], Awaitable[None]]  # (platform, chat_id, text)
_UNSET = object()

# 只保护同一进程内的线程;外部读改写入口也必须从 load 到 save 全程持锁。
# RLock 允许事务内嵌套调用 load_jobs 的迁移和 save_jobs,禁止跨 await 持有。
JOBS_LOCK = threading.RLock()


def _with_jobs_lock(fn):
    """仅用于同步函数,锁住完整事务而非单次写盘。"""
    @wraps(fn)
    def locked(*args, **kwargs):
        with JOBS_LOCK:
            return fn(*args, **kwargs)
    return locked


def require_job_agent(job: dict) -> None:
    """失效归属必须显式转移或解除,不能静默回退到全局能力。"""
    from ..memory import agents

    agent_id = job.get("agent_id")
    if agent_id and agents.get(agent_id) is None:
        raise ValueError("所属 Agent 已删除,请先重新指定任务归属")


@_with_jobs_lock
def set_job_enabled(job_id: str, enabled: bool) -> dict | None:
    jobs = load_jobs()
    job = next((j for j in jobs if j.get("id") == job_id), None)
    if job is None:
        return None
    if enabled:
        require_job_agent(job)
    job["enabled"] = enabled
    if not enabled:
        job["next_run_at"] = None
    reset_failures(job)
    save_jobs(jobs)
    return job


@_with_jobs_lock
def set_job_reminders(job_id: str, enabled: bool | None) -> bool:
    jobs = load_jobs(migrate=False)
    job = next((j for j in jobs if j["id"] == job_id), None)
    if job is None:
        return False
    if enabled is None:
        job.pop("reminders_enabled", None)
    else:
        job["reminders_enabled"] = enabled
    save_jobs(jobs)
    return True


def muted_reminder_sessions() -> set[str]:
    return {job["conv"] for job in load_jobs() if job.get("reminders_enabled") is False}


def phone_reminders_allowed(conv: str) -> bool:
    """系统推送可能来自完成、预算、审批或附件，不只走完成入口。"""
    if not conv or conv == "main":
        return True
    key = config.resolve_session_key("web", config.conversation_id_for_key(conv))
    return key not in muted_reminder_sessions()


def disable_agent_jobs(agent_id: str) -> list[dict]:
    """停用 Agent 名下任务,返回本次停用的任务,供删除入口展示回执。"""
    with JOBS_LOCK:
        jobs = load_jobs()
        disabled = [j for j in jobs if j.get("agent_id") == agent_id and j.get("enabled", True)]
        for job in jobs:
            if job.get("agent_id") == agent_id:
                job["enabled"] = False
                job["next_run_at"] = None
        if any(j.get("agent_id") == agent_id for j in jobs):
            save_jobs(jobs)
        return disabled


def _validate_job_policy(job: dict) -> None:
    policy = job.get("failure_policy", "default")
    if not isinstance(policy, str) or policy not in ("default", "always_notify", "always_notify_script"):
        raise ValueError("failure_policy 必须为 default、always_notify 或 always_notify_script")
    if type(job.get("track_script_runs", False)) is not bool:
        raise ValueError("track_script_runs 必须为布尔值")


def _apply_job_defaults(jobs: list[dict]) -> bool:
    # 由调度器持锁补入任务数据，避免外部迁移脚本覆盖正在更新的运行状态。
    defaults = instance_section("cron_job_defaults")
    for job_id, fields in defaults.items():
        if not isinstance(job_id, str) or not job_id.strip() or not isinstance(fields, dict):
            raise ValueError("cron_job_defaults 必须按任务编号配置对象")
        if fields.keys() - {"failure_policy", "track_script_runs"}:
            raise ValueError("cron_job_defaults 只能补入通知与脚本运行策略")
        _validate_job_policy(fields)
    for job in jobs:
        _validate_job_policy(job)
    changed = False
    for job in jobs:
        for key, value in defaults.get(job.get("id"), {}).items():
            if key not in job:
                job[key] = value
                changed = True
    return changed


def _unique_job_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("任务配置含有重复字段；未修改。")
    return fields


@_with_jobs_lock
def load_jobs(*, migrate: bool = True) -> list[dict]:
    try:
        fields_hook = None if migrate else _unique_job_fields
        jobs = json.loads(config.CRON_JOBS_PATH.read_text(encoding="utf-8"), object_pairs_hook=fields_hook)
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    if not migrate:
        return jobs  # 条件更新比较原记录；拒绝时也不能写入其他任务的迁移。
    changed = _apply_job_defaults(jobs)
    for job in jobs:
        if not job.get("conv"):  # 老数据补一个专属会话 id(灰度迁移,见模块头 job 结构注释)
            job["conv"] = f"task:{job['id']}"
            changed = True
        elif job["conv"].startswith("cron-task:"):
            # 历史会话在数据库层同步迁移，配置必须指向同一个旧会话。
            job["conv"] = f"task:{job['id']}"
            changed = True
    if changed:
        save_jobs(jobs)
    return jobs


@_with_jobs_lock
def save_jobs(jobs: list[dict]) -> None:
    config.CRON_JOBS_PATH.parent.mkdir(parents=True, exist_ok=True)
    config.CRON_JOBS_PATH.write_text(
        json.dumps(jobs, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def normalize_cwd(cwd: str | None) -> tuple[str | None, str | None]:
    """校验并规范化任务工作目录;空值表示沿用运行时默认目录。"""
    if cwd is None:
        return None, None
    if not isinstance(cwd, str):
        return None, "cwd 必须是字符串。"
    if not cwd.strip():
        return None, None
    if not Path(cwd).is_absolute():
        return None, "cwd 必须是绝对路径。"
    path = Path(cwd).resolve()
    if not path.exists():
        return None, f"cwd 不存在: {path}"
    if not path.is_dir():
        return None, f"cwd 必须是目录: {path}"
    return str(path), None


def normalize_execution(
    mode: object, command: object, summarize_prompt: object,
) -> tuple[str | None, str | None, str | None, str | None]:
    """校验并标准化任务执行方式。

    ``None``/``agent`` 是默认 Agent 会话模式,不保存多余字段以兼容旧任务;
    ``script`` 必须带可执行命令,可选轻量总结提示。返回
    ``(mode, command, summarize_prompt, error)``。
    """
    if mode is None or mode == "" or mode == "agent":
        if command not in (None, "") or summarize_prompt not in (None, ""):
            return None, None, None, "AI 会话任务不能填写脚本命令或总结提示。"
        return None, None, None, None
    if mode != "script":
        return None, None, None, "mode 只支持 agent 或 script。"
    if not isinstance(command, str) or not command.strip():
        return None, None, None, "脚本任务需要非空 command。"
    if summarize_prompt is not None and not isinstance(summarize_prompt, str):
        return None, None, None, "summarize_prompt 必须是字符串。"
    return "script", command.strip(), (summarize_prompt or "").strip() or None, None


@_with_jobs_lock
def create_job(
    *, name: str, prompt: str, schedule: dict, target: dict | None = None,
    model: str | None = None, cwd: str | None = None, mode: str | None = None,
    command: str | None = None, summarize_prompt: str | None = None,
    agent_id: str | None = None, reminders_enabled: bool | None = None,
) -> dict:
    """新建一个 cron 任务并落盘,返回该任务。接受建议(accept_suggestion)或管理界面
    直接新建都走这一个入口,不搞第二套引擎。每个任务自带一条专属会话(conv),
    历次运行结果落在这条会话里;target 是可选的额外推送目标(如 web)。"""
    cwd, err = normalize_cwd(cwd)
    if err:
        raise ValueError(err)
    mode, command, summarize_prompt, err = normalize_execution(mode, command, summarize_prompt)
    if err:
        raise ValueError(err)
    if events.is_event_kind(schedule):
        schedule = events.normalize(schedule)
    jobs = load_jobs()
    job_id = uuid.uuid4().hex[:8]
    job = {
        "id": job_id,
        "name": name,
        "prompt": prompt,
        "schedule": schedule,
        "conv": config.new_session_key(),
        "target": target,
        "model": model,
        "cwd": cwd,
        "enabled": True,
        "next_run_at": None,
        "last_run_at": None,
        "last_status": None,
    }
    if mode == "script":
        job.update(mode=mode, command=command, summarize_prompt=summarize_prompt)
    if agent_id:
        job["agent_id"] = agent_id
    if reminders_enabled is not None:
        job["reminders_enabled"] = reminders_enabled
    _bind_job_session(job)
    jobs.append(job)
    save_jobs(jobs)
    session_store.set_chosen_model(job["conv"], model or "")
    return job


def _bind_job_session(job: dict, *, require_owner: bool = True) -> None:
    """新规则先持久绑定,脚本即使不创建执行记录也有明确归属。"""
    if not job.get("conv", "").startswith(("session:", "task:")):
        return
    from ..memory import agents

    binding = session_store.session_binding(job["conv"])
    if binding:
        if require_owner and agents.get(binding.get("agent_id")) is None:
            raise ValueError("会话所属 Agent 不存在")
        return
    owner = agents.get(job.get("agent_id") or agents.GENERAL_ID)
    if owner is None:
        if require_owner:
            raise ValueError("任务所属 Agent 不存在")
        # 仅转移时保留已删除归属的历史身份，绝不用于恢复旧 Agent 执行。
        owner = {"id": job["agent_id"], "project_hash": None}
    phash = session_store.upsert_project(job["cwd"])["hash"] if job.get("cwd") else owner.get("project_hash")
    session_store.bind_session(job["conv"], agent_id=owner["id"], project_hash=phash)


@_with_jobs_lock
def update_job(
    job_id: str, *, name: str, prompt: str, schedule: dict, target: dict | None = None,
    cwd: str | None | object = _UNSET, model: str | None | object = _UNSET,
    mode: str | None | object = _UNSET,
    command: str | None | object = _UNSET, summarize_prompt: str | None | object = _UNSET,
    agent_id: str | None | object = _UNSET,
) -> dict | None:
    """编辑已有任务的名称/指令/调度/推送目标/执行方式(管理界面的「编辑」用);不改
    id/conv/enabled/统计字段。调度变了就把 next_run_at 清掉,让下一跳按新调度重算。
    找不到该任务返回 None。"""
    jobs = load_jobs()
    job = next((j for j in jobs if j.get("id") == job_id), None)
    if job is None:
        return None
    previous_job = dict(job)
    next_mode = job.get("mode") if mode is _UNSET else mode
    next_command = job.get("command") if command is _UNSET else command
    next_summarize = job.get("summarize_prompt") if summarize_prompt is _UNSET else summarize_prompt
    next_mode, next_command, next_summarize, err = normalize_execution(
        next_mode, next_command, next_summarize,
    )
    if err:
        raise ValueError(err)
    if events.is_event_kind(schedule):
        schedule = events.normalize(schedule, job.get("schedule"))
    job["name"] = name
    job["prompt"] = prompt
    job["schedule"] = schedule
    job["target"] = target
    if cwd is not _UNSET:
        cwd, err = normalize_cwd(cwd)
        if err:
            raise ValueError(err)
        job["cwd"] = cwd
    if model is not _UNSET:
        job["model"] = model or None
    previous_owner = job.get("agent_id")
    ownership_changed = ((agent_id is not _UNSET and agent_id != previous_owner)
                         or job.get("cwd") != previous_job.get("cwd"))
    if ownership_changed:
        _bind_job_session(previous_job, require_owner=False)
    if agent_id is not _UNSET:
        if agent_id:
            job["agent_id"] = agent_id
        else:
            job.pop("agent_id", None)
    if ownership_changed:
        # 会话归属不可修改；转移 Agent 或目录时新建会话，保留旧历史与运行。
        job["conv"] = config.new_session_key()
        _bind_job_session(job)
    if next_mode == "script":
        job.update(mode=next_mode, command=next_command, summarize_prompt=next_summarize)
    else:
        job.pop("mode", None)
        job.pop("command", None)
        job.pop("summarize_prompt", None)
    if schedule != previous_job.get("schedule"):
        job["next_run_at"] = None
    reset_failures(job)
    save_jobs(jobs)
    if model is not _UNSET or ownership_changed:
        # 脚本任务不会经过 Agent 调度入口；编辑时就要同步续聊模型。
        session_store.set_chosen_model(job["conv"], job.get("model") or "")
    return job


def job_snapshot_sha256(job: dict) -> str:
    """绑定完整旧记录，包括运行状态；只读比较，不折叠缺失字段或布尔值。"""
    raw = json.dumps(job, ensure_ascii=False, sort_keys=True, allow_nan=False)
    return sha256(raw.encode("utf-8")).hexdigest()


def _prompt_update_busy(job: dict) -> bool:
    job_id = job["id"]
    if (job_id in _deleting_jobs or job_id in _script_tasks or job_id in _script_running
            or job_id in _script_processes or job_id in _pending_agent_appends.values()):
        return True
    if "running_run_id" in job:
        run_id = job["running_run_id"]
        completed = (isinstance(run_id, str) and re.fullmatch(r"[a-f0-9]{32}", run_id)
                     and run_id == job.get("last_run_id") and job.get("last_status") in ("success", "error")
                     and type(job.get("last_run_at")) in (int, float))
        if not completed:
            raise ValueError("原脚本运行标记未核清；未修改，也不清理挂账。")
    try:
        with bg_tasks.read_connection():
            return task_runner.cron_execution_busy(job_id, job["conv"])
    except sqlite3.Error:
        raise ValueError("无法确认任务是否在途；未修改。") from None


def _require_persisted_job_binding(job: dict) -> None:
    from ..memory import _db, agents

    owner = job.get("agent_id") or agents.GENERAL_ID
    try:
        with _db.read_connection():
            binding = session_store.session_binding(job["conv"])
    except sqlite3.Error:
        raise ValueError("无法读取任务会话归属；未修改。") from None
    if binding.get("agent_id") != owner or not agents.has_persisted_agent(owner):
        raise ValueError("任务没有有效的持久会话归属；未修改。")


def _replace_job_prompt_records(jobs: list[dict]) -> None:
    # 保留原文件权限；即使写盘失败也不把全部定时配置截断成半份。
    path = config.CRON_JOBS_PATH
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("任务配置不是普通文件；未修改。")
    payload = json.dumps(jobs, ensure_ascii=False, indent=2, allow_nan=False)
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False)
    try:
        with temp:
            temp.write(payload)
            temp.flush()
            os.fchmod(temp.fileno(), stat.S_IMODE(info.st_mode))
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


@_with_jobs_lock
def update_job_prompt(job_id: str, prompt: str, expected_job_sha256: str) -> None:
    """审批后在调度器同一把锁内比较再写，仅用于已绑定的 Agent cron 任务。"""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("新指令不能为空。")
    jobs = load_jobs(migrate=False)
    if not isinstance(jobs, list) or any(not isinstance(row, dict) for row in jobs):
        raise ValueError("任务配置不可识别；未修改。")
    matches = [row for row in jobs if row.get("id") == job_id]
    if len(matches) != 1:
        raise ValueError("目标任务不存在或不唯一；未修改。")
    job, = matches
    if job_snapshot_sha256(job) != expected_job_sha256:
        raise ValueError("任务记录已变化；未修改。请按当前记录重新核对切换计划。")
    conv, schedule = job.get("conv"), job.get("schedule")
    if (not isinstance(conv, str) or not conv.startswith(("session:", "task:"))
            or not isinstance(schedule, dict) or schedule.get("kind") != "cron"
            or job.get("mode") not in (None, "", "agent")):
        raise ValueError("条件更新只支持已绑定会话的 Agent cron 任务；未修改。")
    _require_persisted_job_binding(job)
    if _prompt_update_busy(job):
        raise ValueError("任务在途或正在移除；未修改。")
    job["prompt"] = prompt
    _replace_job_prompt_records(jobs)


@_with_jobs_lock
def model_for_session(session_key: str) -> str | None:
    """只读模型，不让无关任务的策略校验或迁移阻断普通聊天。"""
    try:
        jobs = json.loads(config.CRON_JOBS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[cron] 读取续聊模型失败:{exc}", flush=True)
        return None
    for job in jobs:
        conv = job.get("conv") or f"task:{job['id']}"
        if conv.startswith("cron-task:"):
            conv = "task:" + conv.removeprefix("cron-task:")
        if conv == session_key:
            return job.get("model") or ""
    return None


@_with_jobs_lock
def rotate_webhook_secret(job_id: str) -> dict | None:
    """给 webhook 任务换一把新密钥,旧链接立刻失效。不是 webhook 任务 / 不存在 → None。"""
    jobs = load_jobs()
    job = next((j for j in jobs if j.get("id") == job_id), None)
    if job is None or (job.get("schedule") or {}).get("kind") != "webhook":
        return None
    job["schedule"] = {**job["schedule"], "secret": events.new_secret()}
    save_jobs(jobs)
    return job


def describe_schedule(schedule: dict) -> str:
    """人类可读的调度摘要,给 list_cron_jobs 工具和管理界面共用。"""
    kind = schedule.get("kind")
    if kind == "cron":
        return schedule.get("expr", "?")
    if kind == "interval":
        return f"每{schedule.get('minutes', 60)}分钟"
    if kind == "once":
        return "一次性"
    if kind in events.EVENT_KINDS:
        return events.describe(schedule)
    return kind or "?"


def validate_schedule(schedule: dict) -> str | None:
    """校验 schedule 字典,合法返回 None,不合法返回错误信息。"""
    if not isinstance(schedule, dict):
        return "schedule 必须是对象"
    kind = schedule.get("kind")
    if kind == "cron":
        try:
            croniter(schedule.get("expr", ""))
        except Exception:
            return f"cron 表达式「{schedule.get('expr')}」不合法(要 5 段,如 '0 8 * * *')"
        return None
    if kind == "interval":
        minutes = schedule.get("minutes")
        if not isinstance(minutes, (int, float)) or minutes <= 0:
            return "interval 的 minutes 必须是正数"
        return None
    if kind == "once":
        run_at = schedule.get("run_at")
        if not isinstance(run_at, (int, float)):
            return "once 的 run_at 必须是 unix 时间戳"
        return None
    if kind in events.EVENT_KINDS:
        return events.validate(schedule)
    return f"未知调度类型「{kind}」(只支持 cron/interval/once/webhook/watch)"


def _next_run(schedule: dict, after: float) -> float | None:
    kind = schedule.get("kind")
    if kind == "cron":
        # croniter.get_next(float) 把匹配到的日期当 UTC 折成 epoch,和这里传入的
        # 本地 naive datetime 对不上,会导致 cron 表达式实际按 UTC 解析(和本机时区
        # 差 8 小时)。改用 get_next(datetime) 拿回本地 naive 时间,再用 time.mktime
        # 按本机时区折成 epoch——这样 cron 表达式写的就是本机时区(北京时间)的
        # 时分,不用再手动换算 UTC。
        base = datetime.datetime.fromtimestamp(after)
        nxt = croniter(schedule["expr"], base).get_next(datetime.datetime)
        return time.mktime(nxt.timetuple())
    if kind == "interval":
        return after + float(schedule.get("minutes", 60)) * 60
    if kind == "once":
        ra = float(schedule.get("run_at", 0))
        return ra if ra > after else None
    return None


def _write_heartbeat() -> None:
    config.HEARTBEAT_PATH.parent.mkdir(parents=True, exist_ok=True)
    config.HEARTBEAT_PATH.write_text(str(int(time.time())), encoding="utf-8")


@_with_jobs_lock
def _run_job(
    job: dict, push: PushFn, *, prompt: str | None = None, extra_env: dict | None = None,
    scheduled_for: int | float | None = None,
) -> None:
    """触发一次 job 执行,不等它跑完。mode=="script" 直接丢给 _run_script_job
    (脚本任务,见模块头说明);默认走统一后台任务引擎——按 job_id 找执行记录:
    首次触发 dispatch,以后每次到点都是对同一个 task
    再 append 一轮。执行结束后由统一完成入口调用 _prepare_completion 回填统计，
    调度器不自行发送完成通知。

    prompt / extra_env:事件触发(cron/events.py)时传入——Agent 任务这一轮用 prompt
    (原指令 + 事件数据)代替 job["prompt"],脚本任务把 extra_env 并进子进程环境变量。"""
    job_id = job["id"]
    if not _job_can_run(job_id):
        return
    require_job_agent(job)
    _bind_job_session(job)
    if job.get("mode") == "script":
        if job_id not in _script_tasks and job_id not in _script_processes:
            _script_sessions[job_id] = job["conv"]
            kwargs = {} if scheduled_for is None else {"scheduled_for": scheduled_for}
            script = asyncio.create_task(_run_script_job(job, push, extra_env=extra_env, **kwargs))
            _script_tasks[job_id] = script
            script.add_done_callback(lambda done: _script_finished(job_id))
        return
    turn_prompt = prompt or job["prompt"]
    # 目标复盘:每次触发现算一遍近 7 天运行统计拼在指令前面,让复盘有数字可用
    # (job 里存的 prompt 是创建时定死的,统计只能在触发时现拼)
    if job.get("role") == "goal_review" and job.get("agent_id"):
        from ..memory import agents

        try:
            turn_prompt = agents.stats_text(job["agent_id"]) + "\n\n" + turn_prompt
        except Exception as exc:  # noqa: BLE001 —— 统计失败照常复盘
            print(f"[cron] 复盘统计失败:{exc}", flush=True)
    # 编辑页选的模型是这条任务唯一的权威来源:每次触发都同步进任务会话的
    # chosen_model,不能只在首次 dispatch 时写一次——否则编辑页把模型改了,
    # 后续触发走 append() 不会重新传 model,会静默延续上一次(甚至用户在
    # 任务会话里手动切过的)旧模型,跟编辑页显示的对不上。
    if job.get("model"):
        session_store.set_chosen_model(job["conv"], job["model"])
    task = bg_tasks.task_for_job(job_id)
    if task is None or bg_tasks.session_key(task["id"]) != job["conv"]:
        task_runner.dispatch(
            title=job.get("name") or "定时任务", prompt=turn_prompt,
            cwd=job.get("cwd"), model=job.get("model"), origin="cron",
            session_key=job["conv"], job_id=job_id,
        )
    else:
        # cron 自动触发不续接上次上下文——prompt 本身是完整指令,不依赖历史;
        # 清掉 sdk_session_id 让下一轮从零开始,避免上下文无限膨胀。
        # 用户通过 web UI 手动发消息走 gateway/core.py converse(),
        # 仍会 resume 最近一次运行的 SDK session,可用于排查。
        session_store.set_sdk_session_id(bg_tasks.session_key(task["id"]), None)
        append = asyncio.create_task(task_runner.append(task["id"], turn_prompt, fresh=True))
        # append 尚未开始时任务行可能仍是终态，但已经取到了旧指令。
        _pending_agent_appends[append] = job_id
        append.add_done_callback(_agent_append_done)


_push: PushFn | None = None  # run_scheduler 起来后记下推送出口,供「试跑」(run_now)用
_pending_agent_appends: dict[asyncio.Task, str] = {}


@_with_jobs_lock
def _agent_append_done(append: asyncio.Task) -> None:
    _pending_agent_appends.pop(append, None)


@_with_jobs_lock
def run_now(job_id: str) -> dict | None:
    """「试跑」:不改下次到点时间,立刻触发一次。任务不存在返回 None;调度器没起来抛 RuntimeError。"""
    job = next((j for j in load_jobs() if j.get("id") == job_id), None)
    if job is None:
        return None
    require_job_agent(job)
    if _push is None:
        raise RuntimeError("调度器没在运行")
    _run_job(job, _push)
    return job


async def _push_job_result(
    job_id: str, status: str, text: str, push: PushFn, metrics: dict | None = None,
    silent: bool = False, run_id: str | None = None, session_key: str | None = None,
    turn_id: int | None = None, *, needs_attention: bool = False,
) -> dict | None:
    """脚本结果进入统一完成入口；保留总览到实际结果轮次的关联。"""
    from ..core import completion

    job = next((job for job in load_jobs() if job["id"] == job_id), None)
    if job is None:
        return None
    runner = getattr(push, "__self__", None)
    if (run_id and not silent and job.get("reminders_enabled") is not False
            and hasattr(runner, "adapters") and "web" not in runner.adapters):
        raise RuntimeError("巡检通知通道不可用，保留未确认运行")
    event = completion.Completion(
        session_key or job["conv"], "failed" if status == "error" else "done", text,
        turn_id=turn_id, run_id=run_id or "", job_id=job_id, metrics=metrics, silent=silent,
        needs_attention=needs_attention,
    )
    completion.register_policy(_prepare_completion)
    delivered = await completion.publish(event)
    return event.job if delivered or silent else None


def _completion_reminder_enabled(job: dict, event) -> bool:
    setting = job.get("reminders_enabled")
    if setting is not None:
        return setting is True
    # 以本轮是否取得回执编号为准，避免途中编辑任务模式导致误确认。
    return bool(event.run_id or event.needs_attention or event.status == "failed"
                or (job.get("schedule") or {}).get("kind") == "once")


def _prepare_completion(event) -> None:
    """只处理本次实际自动触发的规则，不根据会话历史来源重新推送。"""
    with JOBS_LOCK:
        jobs = load_jobs()
        job = next((job for job in jobs if job["id"] == event.job_id), None)
        if job is None or job.get("conv") != event.session_key:
            event.silent = True
            return  # 在途旧运行不覆盖已转移/删除的规则；人工续聊没有 job_id。
        status = "error" if event.status == "failed" else "success"
        job["last_run_at"], job["last_status"] = int(time.time()), status
        if event.run_id:
            job["last_run_id"] = event.run_id
        scheduled_for = job.get("running_scheduled_for")
        if event.run_id and job.get("running_run_id") == event.run_id and type(scheduled_for) in (int, float):
            job["last_run_scheduled_for"] = scheduled_for
        else:
            job.pop("last_run_scheduled_for", None)
        quiet, notice = _track_failure(job, status, event.text)
        save_jobs(jobs)
    event.job = job
    if event.silent:
        return
    event.notify = _completion_reminder_enabled(job, event)
    # 关闭提醒不影响结果未读；重复失败仍沿用通知去重与补播规则。
    event.silent = quiet and event.notify
    if quiet:
        event.copies.clear()
    # 运行记录保留源轮正文，任务转移归属后仍能定位原结果；附注只给通知。
    _record_agent_run(job, status, event.text, event.metrics, source_turn_id=event.turn_id)
    event.text += notice
    event.title = job.get("name") or event.title
    target = job.get("target") or {}
    if not quiet and target.get("platform") and target.get("chat_id") is not None:
        event.copies.append((target["platform"], str(target["chat_id"]), event.text))


# 同错抑制(2026-10-03):Upwork/猎聘这类登录态或改版坏掉的任务,会一天几次推送一模一样的
# 报错,看多了反而淹没真问题。同一错误第 2 次起不推送;连续 FAIL_DISABLE_STREAK 次、且从第一次
# 算起已超过 FAIL_DISABLE_SPAN_SEC 才自动停用(高频任务碰上几小时的临时故障不至于被误停)。
FAIL_DISABLE_STREAK = 5
FAIL_DISABLE_SPAN_SEC = 24 * 3600
_FAIL_KEYS = ("fail_streak", "fail_digest", "fail_since")
_DIGEST_NOISE_RE = re.compile(r"\d+")


def _failure_digest(text: str) -> str:
    """报错指纹:去掉数字(时间/计数/耗时每次都不同)后比较,前 300 字足够区分错误类型。"""
    return _DIGEST_NOISE_RE.sub("#", text or "").strip()[:300]


def reset_failures(job: dict) -> None:
    """清掉连续失败计数:编辑 / 手动启停任务后从零算,修完试跑能正常收到推送。"""
    for key in _FAIL_KEYS:
        job.pop(key, None)


def _track_failure(job: dict, status: str, text: str) -> tuple[bool, str]:
    """更新 job 的连续失败计数,返回 (本次是否静默, 追加到推送末尾的说明)。"""
    policy = job.get("failure_policy", "default")
    if (status != "error" or policy == "always_notify"
            or (policy == "always_notify_script" and job.get("mode") == "script")):
        reset_failures(job)
        return False, ""
    digest = _failure_digest(text)
    if job.get("fail_digest") == digest:
        streak = job.get("fail_streak", 0) + 1
    else:
        streak = 1
        job["fail_since"] = int(time.time())
    job["fail_streak"], job["fail_digest"] = streak, digest
    span = time.time() - job.get("fail_since", time.time())
    if streak >= FAIL_DISABLE_STREAK and span >= FAIL_DISABLE_SPAN_SEC:
        job["enabled"] = False
        job["next_run_at"] = None
        reset_failures(job)  # 手动重新启用后从零算起
        return False, f"\n\n⏸ 同一错误已连续 {streak} 次,已自动停用这个任务。修好后在「定时」里重新启用。"
    if streak == 2:  # 第 2 次推最后一次,说清后面不再推送
        return False, (f"\n\n🔕 同一错误连续第 2 次,之后不再推送;连续 {FAIL_DISABLE_STREAK} 次"
                       "且持续超过一天会自动停用。")
    return streak > 2, ""


def _record_agent_run(
    job: dict, status: str, text: str, metrics: dict | None, *, source_turn_id: int | None = None,
) -> None:
    if not job.get("agent_id"):
        return
    from ..memory import agents

    try:
        agent = agents.get(job["agent_id"])
        if agent is None:
            return
        agents.record_run(agent["id"], job, status, text, metrics=metrics,
                          to_main=False, source_turn_id=source_turn_id)
        task_events._bridge_event({"type": "agent_run", "conv": agent["main_conv"], "history_changed": False})
    except Exception as exc:  # noqa: BLE001 —— 动态写入失败不影响任务本身
        print(f"[cron] 写入 Agent 运行记录失败:{exc}", flush=True)


_SIGNAL_RE = re.compile(r"[ \t]*##CRON_SIGNAL:([01])##[ \t]*\n?")
_ATTENTION_RE = re.compile(r"^[ \t]*##CRON_ATTENTION##[ \t]*(?:\n|$)", re.MULTILINE)
_script_running: set[str] = set()  # 脚本任务正在跑的 job_id,防同一任务并发触发
_script_tasks: dict[str, asyncio.Task] = {}  # 包含尚未进入协程的脚本,删除时也能取消
_script_processes: dict[str, asyncio.subprocess.Process] = {}
_script_sessions: dict[str, str] = {}  # 启动时的会话；编辑规则不改变正在运行的归属
_deleting_jobs: set[str] = set()


def script_session_busy(session_key: str) -> bool:
    active = _script_running | set(_script_tasks)
    current = {job["id"]: job.get("conv") for job in load_jobs()}
    return any(_script_sessions.get(job_id, current.get(job_id)) == session_key for job_id in active)


def script_owner_id(job_id: str) -> str | None:
    key = _script_sessions.get(job_id)
    if key:
        return session_store.session_binding(key).get("agent_id")
    job = next((job for job in load_jobs() if job["id"] == job_id), None)
    return job.get("agent_id") if job else None


def _script_finished(job_id: str) -> None:
    _script_tasks.pop(job_id, None)
    _script_sessions.pop(job_id, None)


def _job_can_run(job_id: str) -> bool:
    with JOBS_LOCK:
        return job_id not in _deleting_jobs and any(j.get("id") == job_id for j in load_jobs())


def begin_job_delete(job_id: str) -> bool:
    with JOBS_LOCK:
        if job_id in _deleting_jobs:
            return False
        if any(job.get("id") == job_id and _is_memory_audit_job(job) for job in load_jobs(migrate=False)):
            _reflect_migrated()
        _deleting_jobs.add(job_id)
        return True


def end_job_delete(job_id: str) -> None:
    with JOBS_LOCK:
        _deleting_jobs.discard(job_id)


async def stop_script_job(job_id: str, timeout: float = 10) -> bool:
    """等待清理完成；超时不再次取消清理协程,也不允许删除数据。"""
    task = _script_tasks.get(job_id)
    if task is not None:
        if not task.done() and not task.cancelling():
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            return False
        if not task.cancelled() and task.exception() is not None:
            return False
    proc = _script_processes.get(job_id)
    if proc is not None:
        try:
            await _terminate_script_process(proc)
        except (OSError, asyncio.TimeoutError):
            return False
        _script_processes.pop(job_id, None)
    return True


async def _wait_script_group_exit(proc: asyncio.subprocess.Process) -> None:
    await proc.wait()
    deadline = asyncio.get_running_loop().time() + 1
    while True:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise asyncio.TimeoutError("脚本子进程组仍未退出")
        await asyncio.sleep(0.05)


async def _terminate_script_process(proc: asyncio.subprocess.Process) -> None:
    """shell 退出不代表子进程结束,必须检查整个独立进程组。"""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        await proc.wait()
        return
    deadline = asyncio.get_running_loop().time() + 5
    while asyncio.get_running_loop().time() < deadline:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await _wait_script_group_exit(proc)


async def _start_script_process(job: dict, extra_env: dict | None):
    # 取消不能丢掉刚创建的子进程句柄,否则删除恰好撞上启动时会留下孤儿。
    spawn = asyncio.create_task(asyncio.create_subprocess_shell(
        job["command"], cwd=job.get("cwd") or None,
        env={**os.environ, **extra_env} if extra_env else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    ))
    try:
        return await asyncio.shield(spawn)
    except asyncio.CancelledError:
        proc = await spawn
        await _terminate_script_process(proc)
        raise


def _ack_script_runs(job_id: str, run_id: str, acknowledged: list[str]) -> None:
    with JOBS_LOCK:
        jobs = load_jobs()
        job = next((item for item in jobs if item.get("id") == job_id), None)
        if job is None:
            return
        job["pending_run_ids"] = [item for item in job.get("pending_run_ids", []) if item not in acknowledged]
        if not job["pending_run_ids"]:
            job.pop("pending_run_ids")
        if job.get("running_run_id") == run_id:
            job.pop("running_run_id", None)
            job.pop("running_scheduled_for", None)
        save_jobs(jobs)


async def _run_script_job(job: dict, push: PushFn, extra_env: dict | None = None, *,
                          scheduled_for: int | float | None = None) -> None:
    """脚本任务模式(mode=="script",见模块头说明):直接跑 job["command"],不进
    Agent 会话——没有系统提示/工具定义的打包成本。命令输出末尾若带
    ##CRON_SIGNAL:0/1## 标记,0 表示没有实质产出,原始输出直接当结果、零 LLM
    调用;1(或没带标记,保守当"有事")才用 job 可选的 summarize_prompt 通过
    providers.sidecar_chat 追加一次轻量总结,失败/未配置就原样回退到脚本输出,
    不阻塞主流程。"""
    job_id = job["id"]
    if not _job_can_run(job_id):
        return
    require_job_agent(job)
    _bind_job_session(job)
    if job_id in _script_running:  # 上一轮还没跑完,这一跳先不重复触发
        return
    _script_running.add(job_id)
    silent = False
    conv = job.get("conv") or f"task:{job_id}"
    _script_sessions[job_id] = conv
    # 脚本任务不走 task_runner,永远不会触发 on_task_activity 的 start/done 桥接
    # ——侧栏的 S.live 因此收不到事件,闪烁点永远不亮(2026-08-21 排查定位)。
    # 这里手动补一次同样的 SSE 事件,跟 Agent 任务共用同一套侧栏渲染逻辑。
    task_events._bridge_event({"conv": conv, "type": "start", "task_id": None,
                               "job_id": job_id, "conversation_id": conv})
    try:
        run_id = None
        if job.get("track_script_runs") is True and job.get("mode") == "script":
            run_id = uuid.uuid4().hex
            with JOBS_LOCK:
                jobs = load_jobs()
                current = next((item for item in jobs if item.get("id") == job_id), None)
                if current is None:
                    return
                pending = list(current.get("pending_run_ids", []))
                previous_running = current.get("running_run_id")
                if previous_running and previous_running not in pending:
                    pending.append(previous_running)
                current["pending_run_ids"] = pending + [run_id]
                current["running_run_id"] = run_id
                if type(scheduled_for) in (int, float):
                    current["running_scheduled_for"] = scheduled_for
                else:
                    current.pop("running_scheduled_for", None)
                save_jobs(jobs)
            extra_env = {**(extra_env or {}), "VOCOCO_CRON_RUN_ID": run_id,
                         "VOCOCO_CRON_PENDING_RUN_IDS": json.dumps(pending)}
        proc: asyncio.subprocess.Process | None = None
        try:
            # 独立进程组:超时后能连同 shell 拉起的子进程一起收回。
            proc = await _start_script_process(job, extra_env)
            _script_processes[job_id] = proc
            out, _ = await asyncio.wait_for(
                proc.communicate(), timeout=config.TASK_TIMEOUT_MIN * 60
            )
            raw = out.decode("utf-8", errors="replace").strip()
            ok = proc.returncode == 0
        except asyncio.TimeoutError:
            if proc is not None:
                await _terminate_script_process(proc)
            raw, ok = f"脚本执行超时:超过 {config.TASK_TIMEOUT_MIN} 分钟仍未完成,已终止。", False
        except OSError as exc:
            detail = str(exc) or type(exc).__name__
            raw, ok = f"脚本执行出错:{detail}", False

        raw, attention_markers = _ATTENTION_RE.subn("", raw)
        m = _SIGNAL_RE.search(raw)
        has_signal = (m.group(1) == "1") if m else True
        stripped = _SIGNAL_RE.sub("", raw).strip()
        replayed = "## 上次通知未确认，保守重播" in stripped
        if run_id and pending and not replayed:
            warning = "上次巡检结果未确认送达，未能重播，请人工核查：" + ", ".join(pending)
            stripped = warning + ("\n\n" + stripped if stripped else "")
        # 静默约定:成功 + 信号 0 + 除标记外没有任何输出 = "没事别打扰"——只回填
        # last_run_at/last_status,不落会话、不推送(如询盘快扫无新回复时)。
        if ok and m and not has_signal and not stripped and not attention_markers:
            silent = True
            await _push_job_result(job_id, "success", "", push, silent=True, run_id=run_id, session_key=conv)
            if run_id:
                _ack_script_runs(job_id, run_id, [run_id])
            return
        text = stripped or "(无输出)"

        if ok and has_signal and job.get("summarize_prompt"):
            summarized = await providers.sidecar_chat(
                f"{job['summarize_prompt']}\n\n[原始运行结果]\n{text}"
            )
            if summarized:
                text = summarized

        if not _job_can_run(job_id):
            return
        report_id = _memory_audit_report_id(job, text) if ok else None
        if report_id:
            turn_id = session_store.append_external(conv, text, f"memory-audit:{report_id}")
        else:
            turn_id = session_store.start_turn(conv, f"[脚本任务] {job.get('name','')}")
            session_store.finish_turn(turn_id, text, session_key=conv)
        delivered = await _push_job_result(job_id, "success" if ok else "error", text, push,
                                           run_id=run_id, session_key=conv, turn_id=turn_id,
                                           needs_attention=bool(attention_markers or report_id))
        if report_id:
            from ..memory import audit

            with audit.run_lock() as acquired:
                if acquired:
                    audit.acknowledge_report(report_id)
        if run_id and delivered is not None:
            _ack_script_runs(job_id, run_id, (pending if replayed else []) + [run_id])
    finally:
        try:
            proc = _script_processes.get(job_id)
            if proc is not None and asyncio.current_task().cancelling():
                await _terminate_script_process(proc)
            _script_processes.pop(job_id, None)
        finally:
            _script_running.discard(job_id)
            if job_id not in _script_tasks:
                _script_sessions.pop(job_id, None)
            # silent:前端只熄灭闪烁点、拆掉开跑时建的空气泡,不标未读(见 stream.js)
            task_events._bridge_event({"conv": conv, "type": "done", "silent": silent,
                                       "task_id": None, "job_id": job_id, "conversation_id": conv})


@_with_jobs_lock
def _tick(push: PushFn) -> None:
    """检查到期任务并触发——本身是同步/瞬时的(触发只是把任务丢给后台引擎,不等
    它跑完),不会因为某个任务耗时长而拖住心跳/其它到期任务(2026-07-29 前这里
    整段 await _run_job 到底,一个慢任务能卡住整个调度循环)。"""
    jobs = load_jobs()
    now = time.time()
    changed = False
    for job in jobs:
        if not job.get("enabled"):
            continue
        if events.is_event_kind(job.get("schedule")):
            continue  # 事件触发的任务不按时间跑,由 events.tick 负责
        if job.get("next_run_at") is None:
            job["next_run_at"] = _next_run(job["schedule"], now)
            changed = True
            continue
        if job["next_run_at"] <= now:
            # 先推进(at-most-once),再触发。记录本来该执行的时点，不用延迟后的开跑时间代替。
            due = job["next_run_at"]
            if job["schedule"].get("kind") == "once":
                job["enabled"] = False
                job["next_run_at"] = None
            else:
                job["next_run_at"] = _next_run(job["schedule"], now)
            changed = True
            try:
                if job.get("mode") == "script" and job.get("track_script_runs") is True and job["schedule"].get("kind") == "cron":
                    _run_job(job, push, scheduled_for=due)
                else:
                    _run_job(job, push)
            except Exception as e:  # 单个任务触发失败不拖垮调度
                job["last_status"] = f"error: {e}"
    if changed:
        save_jobs(jobs)


# === 共享记忆库体检：未迁移的实例保留原调度 ===
def _is_memory_audit_job(job: dict) -> bool:
    from ..memory.audit import VISIBLE_TASK_MODULE

    if job.get("mode") != "script":
        return False
    try:
        command = shlex.split(job.get("command") or "")
    except ValueError:
        return False
    return len(command) == 3 and command[1:] == ["-m", VISIBLE_TASK_MODULE]


def _memory_audit_report_id(job: dict, text: str) -> str | None:
    if not _is_memory_audit_job(job):
        return None
    from ..memory import audit

    queued = audit.pending_report()
    if queued and text == f"{audit.REPORT_TITLE}\n\n{queued['text']}".strip():
        return queued["id"]
    return None


def _reflect_migrated() -> bool:
    marker = config.DATA_DIR / "memory-audit-migrated"
    if marker.is_file():
        return True
    if any(_is_memory_audit_job(job) for job in load_jobs(migrate=False)):
        # 停用或删除新任务也不能意外恢复旧入口。
        marker.touch(exist_ok=True)
        return True
    return False


async def _reflect(push: PushFn) -> None:
    from ..memory import audit
    from ..tools.danger import redact_secrets

    with audit.run_lock() as acquired:
        if not acquired:
            return
        try:
            queued = await audit.stage_report()
        except Exception as error:
            detail = str(error) or type(error).__name__
            await _reflect_notify(push, redact_secrets(f"⚠️ 记忆库体检未完成：{detail}。请核对备份及进度。"))
            return
        if queued:
            await _reflect_notify(push, queued["text"], report_id=queued["id"])
            audit.acknowledge_report(queued["id"])


async def _reflect_notify(push: PushFn, summary: str, *, report_id: str = "") -> None:
    if not summary:
        return
    target = config.REFLECT_TARGET
    if ":" not in target:
        print(f"[记忆体检] {summary}")
        return
    platform, _, chat_id = target.partition(":")
    platform, chat_id = platform.strip(), chat_id.strip()
    from ..memory.audit import REPORT_TITLE

    text = f"{REPORT_TITLE}\n\n{summary}"
    # 这里只写通知结果，从不把此会话或历史复盘读作审计来源。
    session_store.append_external(config.resolve_session_key(platform, chat_id), text,
                                  f"reflection:{report_id or uuid.uuid4().hex}")
    await push(platform, chat_id, text)


def _schedule_after(expr: str, after: float) -> float:
    # 同 _next_run 的时区修法(见其注释),避免反思 cron 也按 UTC 解析。
    nxt = croniter(expr, datetime.datetime.fromtimestamp(after)).get_next(datetime.datetime)
    return time.mktime(nxt.timetuple())


async def run_scheduler(push: PushFn) -> None:
    """常驻调度循环:心跳 + 到期任务 +(可选)定时反思/人脉扫描。启动时播种起步建议目录。"""
    from ..core import completion

    completion.register_policy(_prepare_completion)
    global _push
    _push = push
    try:
        from . import suggestions
        n = suggestions.seed_catalog()
        if n:
            print(f"💡 已登记 {n} 条起步自动化建议(用 /建议 查看接受)")
    except Exception as e:  # 播种失败不拖垮调度
        print(f"[建议] 播种起步目录出错: {e}")
    extra = f" · 反思 {config.REFLECT_CRON}" if config.REFLECT_ENABLED else ""
    print(f"⏱  调度器启动(每 {config.SCHEDULER_TICK_SEC}s 一跳{extra})")
    # 人脉画像更新已改为 cron_jobs.json 里的可见任务(每天 7 点,定时 tab 可
    # 查看运行状态与结果),不再是代码内置分支——见 memory/people_scan_cli.py
    # 业务 CLI 入口,以及 cron_jobs.json 的「人脉画像更新」条目(mode=="script",
    # 见模块头「脚本任务」模式说明)。
    reflect_next: float | None = None
    while True:
        try:
            _write_heartbeat()
            _tick(push)
            await events.tick(push)
            if config.REFLECT_ENABLED:
                now = time.time()
                if reflect_next is None:
                    reflect_next = _schedule_after(config.REFLECT_CRON, now)
                elif now >= reflect_next:
                    reflect_next = _schedule_after(config.REFLECT_CRON, now)
                    try:
                        if not _reflect_migrated():
                            await _reflect(push)
                    except Exception as e:  # 反思失败不拖垮调度
                        print(f"[反思] 出错: {e}")
        except Exception as e:
            print(f"[调度器] tick 出错: {e}")
        await anyio.sleep(config.SCHEDULER_TICK_SEC)
