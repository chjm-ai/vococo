"""Agent —— 「项目」的升级版:一个工作目录 + 自己的人格/目标/笔记 + 挂在它名下的定时任务。

2026-09-29 设计定稿(demo 见 /tmp/agent-demo,讨论记录在 AI_BRAIN/memory/vococo/goals-multibot-research.md):
- Agent 与项目一一对应:每个项目自动就是一个 Agent,id 直接用项目哈希(不变);
  另有一个「通用」Agent(id=general),接住不属于任何项目的会话,它的主会话就是全局主会话。
- 家目录 data/agents/<id>/ 由 vococo 管,不往用户的项目目录里写东西:
    agent.json  名称 / 头像 / 工作目录 / 关联 / 技能与 MCP 名单 / 默认模型 / 禁用工具(系统要读的结构化设置)
    AGENT.md    人格、技能、目标(纯文本,你写,它每次开工都读)
    NOTES.md    它的笔记
    (新建 Agent 且没指定目录时,默认工作目录不在这里,而在 config.AGENT_WORKSPACES_DIR/<id>,
     避开 vococo 仓库;2026-10-12 之前建的可能还留着 workspace/)
- 工作目录 = 项目文件夹(会话 key 里的 p<hash>);子会话就是这个项目下原有的会话,不搬数据。
- 主会话固定为 web:p<hash>:main(通用 Agent 为全局主会话)。定时任务结果留在自己的会话，
  所属 Agent 通过 agent_runs 表查看「动态」，不在主会话复制结果。
- 这个 Agent 名下的会话和定时任务,每轮都把 AGENT.md / GOAL.md / PLAN.md / NOTES.md / 关联清单
  作为 system_prompt_extra 带进提示词(prompt_extra_for_session)。

技能与 MCP(2026-09-30):agent.json 的 skills / mcp 两份名单,不写 = 跟随设置页的全局配置;
写了(哪怕是空列表)= 这个 Agent 名下的会话和定时任务只用名单里的(runtime_for_session)。
MCP 名单里的外部 server 每轮都挂,不再按关键词临时挂。通用 Agent 不单独配,它就是全局配置本身。
记忆分区(2026-10-01):项目 Agent 的经验存进 AI_BRAIN/memory/<项目文件夹名>/(仍在唯一主库里,
目录规则和落盘见 memory/deposit.py),索引是该目录的 INDEX.md,只注入这个 Agent 的提示词;
沉淀时按实例的记忆规则判专用还是通用(note_memory / save_memory 的 scope)。
全局记忆索引(AI_BRAIN/MEMORY.md)只注入 memory_sections 列出的分节,不写 = 实例配置的默认分节;
同时关掉 CLI 的 auto-memory(它会把整份索引再注一遍),见 core/agent.stream_turn、core/prompt.build_system_prompt。
同一套规则还有一项(2026-10-01):disallowed_tools = 硬拦的工具名(如 Bash、mcp__vococo__dispatch_session),在 core/agent.stream_turn 里生效,
子代理也拿不到(父会话的禁用会传给子代理,实测过)。

目标闭环(同日追加):目标 ──拆解──> 计划 ──执行──> 采集数据 ──复盘──> 修正 ──写回目标文件
- GOAL.md  目标 / 成功标准 / 不做(你定);「当前进展」「复盘记录」两节由复盘任务写回
- PLAN.md  里程碑 + 任务清单(它拆、它勾)
- runs/    每次定时任务的结果按月追加(record_run),复盘时当数据读
- 目标一写上就自动挂一条每周「目标复盘」定时任务(ensure_goal_review),它按 REVIEW_PROMPT
  读上面三样、写回进展和计划;目标本身只有你同意才改。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from pathlib import Path
from typing import Callable

from .. import config
from . import _db, projects

GENERAL_ID = "general"
DOC_NAMES = ("AGENT.md", "GOAL.md", "PLAN.md", "NOTES.md")
PROMPT_MAX_CHARS = 8000  # 注入提示词的上限,超了截断(常驻上下文要小,见调研结论)
# 系统注入轮的标记:前端遇到它渲染成居中一行灰字。与 tools/selfops.SYS_MARKER、前端 SYS_MARK 一致
SYS_MARKER = "⚙️[系统]"

# 像素头像的可选值(前端 agents.js 按这三个键画图,改这里要同步改前端)
AVATAR_SHAPES = ("xiaoyou", "ghost", "blob", "square", "cat", "drop")
AVATAR_COLORS = ("orange", "coral", "lime", "lake", "grape", "pink", "gold", "teal")
AVATAR_EYES = ("dot", "small", "squint")

# 「常用资源」只是给它看的提示(常用的服务器、脚本、数据源);真正能用哪些技能 / MCP 由 agent.json 的名单管,
# 2026-10-01 前这一节叫「技能范围」,容易被当成权限限制
AGENT_TEMPLATE = "# {name}\n\n## 职责与人格\n\n\n## 常用资源\n\n"
GOAL_TEMPLATE = "# 目标\n\n\n## 成功标准\n\n\n## 不做\n\n\n## 当前进展\n\n\n## 复盘记录\n\n"
PLAN_TEMPLATE = "# 计划\n\n## 里程碑\n\n\n## 任务\n\n"
def default_memory_sections() -> list[str]:
    from ..instance_config import strings

    return strings("preferences", "memory_sections")


REVIEW_CRON = "0 9 * * 1"  # 目标复盘默认每周一早 9 点
REVIEW_ROLE = "goal_review"  # 复盘任务在 cron_jobs.json 里的 role 标记,一个 Agent 只挂一条
REVIEW_PROMPT = """【目标复盘】给「{name}」做一次复盘,文件都在 {home}/ 下:
1. 读 GOAL.md、PLAN.md、NOTES.md,以及 runs/ 里最近 7 天的运行记录(每条标题带 token / 耗时 / 工具次数)
2. 对照「成功标准」判断进展,用 runs 里的具体数字和本条消息开头的【运行统计】说话,没数据就明说缺什么数据;
   成功率低、token 花得多却没产出的任务,点名指出
3. 改写 GOAL.md 的「当前进展」一节;在「复盘记录」末尾追加一行:日期 · 进展 · 偏差 · 下步
4. 更新 PLAN.md:勾掉做完的,补上下一步任务;已完成的里程碑/任务和过期备注整段挪到 PLAN-archive.md
   末尾(带日期标题),PLAN.md 只留进行中和未开始的——它每轮都进提示词,超 {max_chars} 字会被截断
5. 「目标」「成功标准」「不做」三节不许改;觉得该改,在汇报里提建议,等我同意
6. 最近两次复盘都没进展,直说,建议暂停或换方向
最后用 3-5 行汇报:进展、偏差、下步、要我拍板的事(拍板的事每件先用 request_decision 放进铃铛,汇报里一句话带过)。"""
PLAN_PROMPT = """【拆解计划】按 {home}/GOAL.md 的目标和成功标准,拆成 3-5 个里程碑(各带完成标志)和最近一周要做的任务清单(- [ ] 格式),写进 {home}/PLAN.md。需要定时跑的环节,列出来问我要不要建定时任务。最后几行说清拆了什么。"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_runs(
  id INTEGER PRIMARY KEY,
  agent_id TEXT NOT NULL,
  job_id TEXT NOT NULL,
  job_name TEXT NOT NULL DEFAULT '',
  ts REAL NOT NULL,
  status TEXT NOT NULL DEFAULT '',
  text TEXT NOT NULL DEFAULT '',
  turn_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_agent_runs ON agent_runs(agent_id, ts);
"""
# 运行指标列(2026-10-01 追加):老库逐列补,已存在就跳过
_METRIC_COLUMNS = (
    "tokens INTEGER NOT NULL DEFAULT 0",
    "duration REAL NOT NULL DEFAULT 0",
    "tool_calls INTEGER NOT NULL DEFAULT 0",
    "source_turn_id INTEGER",
    "source_text_hash TEXT",
)
_ready_for = None  # 已建表的那条连接(测试会换库重连,换了就重新建表)
_listener: Callable[[str], None] | None = None


def _conn():
    global _ready_for
    c = _db.conn()
    if c is not _ready_for:
        c.executescript(_SCHEMA)
        have = {r[1] for r in c.execute("PRAGMA table_info(agent_runs)").fetchall()}
        for ddl in _METRIC_COLUMNS:
            if ddl.split()[0] not in have:
                c.execute(f"ALTER TABLE agent_runs ADD COLUMN {ddl}")
        c.commit()
        _ready_for = c
    return c


def set_listener(fn: Callable[[str], None] | None) -> None:
    """定时结果写进主会话后回调(参数是主会话的 conv),Web 端据此刷新。"""
    global _listener
    _listener = fn


# ── 家目录与 agent.json ──────────────────────────────────────────────────
def root_dir() -> Path:
    return config.DATA_DIR / "agents"


_ID_RE = re.compile(r"^[0-9a-f]{6,32}$")


def valid_id(agent_id: str) -> bool:
    """id 会拼进文件路径,只认 general 和十六进制串(项目哈希 / uuid 片段),挡住 ../ 之类。"""
    return agent_id == GENERAL_ID or bool(_ID_RE.match(agent_id or ""))


def home(agent_id: str) -> Path:
    if not valid_id(agent_id):
        raise ValueError(f"非法 Agent id:{agent_id!r}")
    return root_dir() / agent_id


def _default_avatar(agent_id: str) -> dict:
    n = sum(ord(c) for c in agent_id)
    return {
        "shape": AVATAR_SHAPES[n % len(AVATAR_SHAPES)],
        "color": AVATAR_COLORS[(n // len(AVATAR_SHAPES)) % len(AVATAR_COLORS)],
        "eyes": "dot",
    }


# 删掉的 Agent 家目录挪进这里,不真删(可回滚);所有扫家目录的枚举都要跳过它
DELETED_DIR = ".deleted"


_READ_SNAPSHOT: ContextVar[dict | None] = ContextVar("agent_read_snapshot", default=None)


@contextmanager
def read_snapshot():
    """仅供一批只读查询复用；请求结束即丢弃，不缓存后续执行的权限。"""
    token = _READ_SNAPSHOT.set({})
    try:
        yield
    finally:
        _READ_SNAPSHOT.reset(token)


def _snapshot_read(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        cache = _READ_SNAPSHOT.get()
        if cache is None:
            return fn(*args, **kwargs)
        key = (fn.__name__, args, tuple(sorted(kwargs.items())))
        if key not in cache:
            cache[key] = fn(*args, **kwargs)
        return deepcopy(cache[key])
    return wrapper


def _read_meta(agent_id: str) -> dict:
    try:
        return json.loads((home(agent_id) / "agent.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def has_persisted_agent(agent_id: str) -> bool:
    """调度锁内只读，不补建旧项目，也不取得 Agent 更新锁。"""
    if not isinstance(agent_id, str) or not valid_id(agent_id):
        return False
    if agent_id == GENERAL_ID:
        return True
    meta = _read_meta(agent_id)
    return isinstance(meta, dict) and bool(meta.get("workdir"))


def _write_meta(agent_id: str, meta: dict) -> None:
    with _UPDATE_LOCK:
        d = home(agent_id)
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / "agent.json.tmp"
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, d / "agent.json")


def _normalize_avatar(av: dict | None, agent_id: str) -> dict:
    base = _default_avatar(agent_id)
    av = av or {}
    return {
        "shape": av.get("shape") if av.get("shape") in AVATAR_SHAPES else base["shape"],
        "color": av.get("color") if av.get("color") in AVATAR_COLORS else base["color"],
        "eyes": av.get("eyes") if av.get("eyes") in AVATAR_EYES else base["eyes"],
    }


def _normalize_links(links) -> list[dict]:
    out = []
    for x in links or []:
        if not isinstance(x, dict) or not str(x.get("path") or "").strip():
            continue
        path = projects.normalize_project_path(str(x["path"]).strip())
        if any(item["path"] == path for item in out):
            continue
        out.append({
            "path": path,
            "note": str(x.get("note") or "").strip()[:80],
            "writable": True,  # 关联即授权读写；兼容旧字段，但不再提供第二个权限开关。
        })
    return out


def _folder_pins(meta: dict) -> dict:
    pins = meta.get("folder_identities")
    return pins if isinstance(pins, dict) else {}


def _matches_folder(path: str, fingerprint) -> bool:
    try:
        folder = Path(path)
        info = folder.stat()
        return folder.resolve(strict=True) == folder and folder.is_dir() and fingerprint == [info.st_dev, info.st_ino]
    except (OSError, ValueError):
        return False


def _effective_links(meta: dict) -> list[dict]:
    pins = _folder_pins(meta)
    raw = [*(meta.get("links") or []), *({"path": p} for p in meta.get("repositories", []) if isinstance(p, str))]
    return _normalize_links([item for item in raw if isinstance(item, dict) and isinstance(item.get("path"), str)
                             and (item["path"] not in pins or _matches_folder(item["path"], pins[item["path"]]))])


def _normalize_names(names) -> list[str] | None:
    """技能 / MCP 名单:None = 跟随全局;列表去重去空(空列表也是有效名单 = 一个都不用)。"""
    if names is None:
        return None
    if not isinstance(names, list):
        raise ValueError("名单必须是列表")
    return list(dict.fromkeys(str(x).strip() for x in names if str(x).strip()))


def _build(agent_id: str, meta: dict, workdir: str | None) -> dict:
    """把 agent.json + 项目信息拼成对外的 Agent 字典。"""
    if agent_id == GENERAL_ID:
        name = meta.get("name") or "通用"
        phash, main = None, "main"
    else:
        phash = registered_project_hash(meta, workdir)
        name = meta.get("name") or (os.path.basename(workdir or "") or agent_id)
        main = f"p{phash}:main" if phash else "main"
    from ..core.execution import execution_mode
    from ..core.lark_accounts import public_profiles, stored_profiles

    return {
        "id": agent_id,
        "name": name,
        "execution_mode": "project" if agent_id == GENERAL_ID else execution_mode(
            workdir, meta.get("execution_mode"),
        ),
        "avatar": _normalize_avatar(meta.get("avatar"), agent_id),
        "workdir": workdir,
        "workdir_available": (bool(workdir and _matches_folder(workdir, meta["workdir_identity"]))
                              if "workdir_identity" in meta else None),
        "memory_workdir": meta.get("memory_workdir"),
        "output_dir": meta.get("output_dir") or workdir,
        "project_hash": phash,
        "main_conv": meta.get("main_conv") or main,
        "links": _effective_links(meta),
        "repositories": meta.get("repositories") if isinstance(meta.get("repositories"), list) else [],
        # agent.json 可以手改,坏值当「跟随全局」,不让整个列表接口报错
        "skills": _normalize_names(meta["skills"]) if isinstance(meta.get("skills"), list) else None,
        "mcp": _normalize_names(meta["mcp"]) if isinstance(meta.get("mcp"), list) else None,
        "lark_profiles": public_profiles(stored_profiles(meta)),
        "disallowed_tools": _normalize_names(meta["disallowed_tools"])
        if isinstance(meta.get("disallowed_tools"), list) else None,
        "memory_sections": _normalize_names(meta["memory_sections"])
        if isinstance(meta.get("memory_sections"), list) else None,
        # 权限档位:full = 完全访问(审批闸自动放行,见 core/permissions.py);其余值都当标准
        "permission": "full" if meta.get("permission") == "full" else "standard",
        "created_at": meta.get("created_at") or 0,
        "home": str(home(agent_id)),
    }


def list_agents() -> list[dict]:
    """通用 Agent + 每个可见项目各一个(按项目排序)。

    只有配置过名称或存在 AGENT.md 的项目才列出,不自动补建空壳。
    新建 Agent 时 id 不是项目哈希(见 create),所以另按工作目录反查一遍。"""
    out = [_build(GENERAL_ID, _read_meta(GENERAL_ID), None)]
    by_hash = _agents_by_project_hash()
    for p in projects.list_projects():
        aid = by_hash.get(p["hash"], p["hash"])
        # 已落 agent.json 的历史空壳也要跳过,不能只检查未建目录的项目
        meta = _read_meta(aid)
        if not is_current_project(meta, p["hash"]) or (
                not meta.get("name") and not (home(aid) / "AGENT.md").is_file()):
            continue
        if p["hash"] not in by_hash:
            # 补建只走旧项目分支；锁内重新查归属，避免与显式创建撞出两个 Agent。
            with _UPDATE_LOCK, read_snapshot():
                aid = _agents_by_project_hash().get(p["hash"])
                if aid is None:
                    aid = p["hash"]
                    meta = _materialize(aid)
                else:
                    meta = _read_meta(aid)
            if not meta:
                continue
        out.append(_build(aid, meta, p["path"]))
    return out


def registered_project_hash(meta: dict, workdir: str | None) -> str | None:
    return (meta.get("workdir_project_hash") or projects.project_hash(workdir)) if workdir else None


def _former_project_hashes(meta: dict) -> list[str]:
    hashes = meta.get("former_project_hashes")
    return [h for h in hashes if isinstance(h, str) and valid_id(h)] if isinstance(hashes, list) else []


def is_current_project(meta: dict, phash: str) -> bool:
    return phash not in _former_project_hashes(meta)


@_snapshot_read
def migrated_project_hash(agent_id: str, phash: str) -> str | None:
    meta = _read_meta(agent_id)
    if not is_current_project(meta, phash):
        return registered_project_hash(meta, meta.get("workdir"))
    return None


@_snapshot_read
def _agents_by_project_hash() -> dict[str, str]:
    """旧会话按旧项目哈希继续找到原 Agent；实际目录的归属优先。"""
    out: dict[str, str] = {}
    former: dict[str, str] = {}
    r = root_dir()
    if not r.is_dir():
        return out
    for d in r.iterdir():
        if not d.is_dir() or d.name == GENERAL_ID or d.name == DELETED_DIR or not valid_id(d.name):
            continue
        meta = _read_meta(d.name)
        if phash := registered_project_hash(meta, meta.get("workdir")):
            out.setdefault(phash, d.name)
            for phash in _former_project_hashes(meta):
                former.setdefault(phash, d.name)
    return {**former, **out}


def _materialize(phash: str) -> dict:
    """显式访问可见项目时按项目哈希落配置;隐藏项目不能补建,避免删除后复活。"""
    # 多个侧栏会并发访问同一旧项目；检查和补建必须与配置更新共用一把锁。
    with _UPDATE_LOCK:
        meta = _read_meta(phash)
        if not meta.get("workdir"):
            if (owner := _agents_by_project_hash().get(phash)) and owner != phash:
                return {}
            path = next((p["path"] for p in projects.list_projects() if p["hash"] == phash), None)
            if not path:
                return {}
            meta.update(workdir=path)
            meta.setdefault("created_at", time.time())
            _write_meta(phash, meta)
        return meta


@_snapshot_read
def get(agent_id: str) -> dict | None:
    if not valid_id(agent_id):
        return None
    if agent_id == GENERAL_ID:
        return _build(GENERAL_ID, _read_meta(GENERAL_ID), None)
    meta = _read_meta(agent_id) or _materialize(agent_id)
    if not meta.get("workdir"):
        return None
    return _build(agent_id, meta, meta["workdir"])


def delete(agent_id: str, *, expected_project_hash: str | None = None) -> dict:
    """停用任务、隐藏项目、归档配置;工作目录与会话历史保留。"""
    from ..cron import scheduler

    with _UPDATE_LOCK, scheduler.JOBS_LOCK:
        if agent_id == GENERAL_ID:
            raise ValueError("通用 Agent 不能删除")
        # 删除只接受真实配置 id,不能用项目哈希临时补建另一个 Agent。
        meta = _read_meta(agent_id)
        if not meta.get("workdir"):
            raise ValueError("Agent 不存在")
        a = _build(agent_id, meta, meta["workdir"])
        if expected_project_hash is not None and a["project_hash"] != expected_project_hash:
            raise ValueError("Agent 工作目录已迁移，请刷新列表。")
        if home(agent_id).resolve() in {Path(a[key]).resolve() for key in ("workdir", "output_dir")}:
            raise ValueError("工作目录与配置目录重合,请先迁移工作目录")
        jobs = scheduler.disable_agent_jobs(agent_id)
        for phash in [a["project_hash"], *_former_project_hashes(meta)]:
            projects.hide_project(phash)
        _archive_home(a)
        return {"id": agent_id, "name": a["name"],
                "disabled_jobs": [j.get("name") or j.get("id") for j in jobs],
                "job_ids": [j["id"] for j in scheduler.load_jobs() if j.get("agent_id") == agent_id]}


def _cancel_agent_work(agent_id: str) -> set[asyncio.Task]:
    from ..core import task_runner, tasks
    from ..cron import scheduler

    waiting = set()
    with scheduler.JOBS_LOCK:
        # 删除在线程里完成后,任务可能已转交给别的 Agent;取消前重读,不能沿用旧快照。
        job_ids = [j["id"] for j in scheduler.load_jobs() if j.get("agent_id") == agent_id]
        active = [row for row in tasks.active_for_agent(agent_id, job_ids)
                  if task_runner.task_owner_id(row) == agent_id]
        for row in active:
            task_runner.cancel(row["id"])
            running = task_runner._running.get(row["id"])
            if running is not None:
                waiting.add(running)
        for job_id, script in list(scheduler._script_tasks.items()):
            if scheduler.script_owner_id(job_id) == agent_id:
                script.cancel()
                waiting.add(script)
    return waiting


async def delete_and_stop(agent_id: str, *, expected_project_hash: str | None = None) -> dict:
    """先封住新派发,再在事件循环里取消旧任务;超时必须告知调用方。"""
    from ..core import task_runner, tasks
    from ..cron import scheduler

    result = await asyncio.to_thread(delete, agent_id, expected_project_hash=expected_project_hash)
    waiting = _cancel_agent_work(agent_id)
    pending = set()
    if waiting:
        _, pending = await asyncio.wait(waiting, timeout=10)
    result["pending_tasks"] = [row["id"] for row in tasks.active_for_agent(agent_id, result["job_ids"])
                               if task_runner.task_owner_id(row) == agent_id]
    result["pending_tasks"].extend(job_id for job_id, script in scheduler._script_tasks.items()
                                   if script in pending)
    return result


def _archive_home(agent: dict) -> None:
    """旧版工作目录可能在家目录内,必须原地保留而不是跟配置一起搬走。"""
    d = home(agent["id"])
    archive = root_dir() / DELETED_DIR / f"{agent['id']}-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:8]}"
    archive.parent.mkdir(parents=True, exist_ok=True)
    root = d.resolve()
    retained = [Path(agent[key]).resolve() for key in ("workdir", "output_dir") if agent.get(key)]
    if not any(path.is_relative_to(root) for path in retained):
        d.rename(archive)
        return
    archive.mkdir()
    for child in d.iterdir():
        if not any(path.is_relative_to(child.resolve()) for path in retained):
            child.rename(archive / child.name)


def by_project_hash(phash: str) -> dict | None:
    aid = _agents_by_project_hash().get(phash)
    return get(aid) if aid else get(phash)


_UPDATE_LOCK = threading.RLock()


def create(name: str, path: str | None = None) -> dict:
    with _UPDATE_LOCK:
        return _create(name, path)


def _create(name: str, path: str | None = None) -> dict:
    """新建 Agent。path 为空 → 在 config.AGENT_WORKSPACES_DIR/<id> 建工作目录;否则绑定指定目录。

    绑定的目录已经是某个 Agent 的工作目录时,不重复建,直接返回那个 Agent(改个名)。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("名字不能为空")
    if path:
        workdir = projects.normalize_project_path(path)
        if not os.path.isdir(workdir):
            raise ValueError(f"目录不存在:{workdir}")
        existing = _agents_by_project_hash().get(projects.project_hash(workdir))
        if existing:
            if not is_current_project(_read_meta(existing), projects.project_hash(workdir)):
                raise ValueError("此目录保留历史会话归属，不能另建 Agent。")
            update(existing, name=name)
            projects.upsert_project(workdir)
            return get(existing)  # type: ignore[return-value]
        aid = uuid.uuid4().hex[:10]
    else:
        aid = uuid.uuid4().hex[:10]
        workdir = str(config.AGENT_WORKSPACES_DIR / aid)
        Path(workdir).mkdir(parents=True, exist_ok=True)
        workdir = projects.normalize_project_path(workdir)
    from . import session_store

    main = config.new_session_key()
    session_store.bind_session(main, agent_id=aid, project_hash=projects.project_hash(workdir))
    _write_meta(aid, {"name": name, "workdir": workdir, "created_at": time.time(),
                      "avatar": _default_avatar(aid), "main_conv": main, "lark_profiles": []})
    write_doc(aid, "AGENT.md", AGENT_TEMPLATE.format(name=name))
    projects.upsert_project(workdir)
    return get(aid)  # type: ignore[return-value]


def check_workdir_migration(agent: dict, path: str) -> str:
    if agent["id"] == GENERAL_ID or agent["execution_mode"] != "workspace":
        raise ValueError("仅支持迁移使用独立运行空间的业务 Agent。")
    phash = projects.project_hash(path)
    owner = _agents_by_project_hash().get(phash)
    if owner and owner != agent["id"] or (not owner and projects.path_for_hash(phash)):
        raise ValueError("目标已登记为其他项目或保留历史会话，不能合并归属。")
    return phash


def migrate_workdir(agent_id: str, expected: str, path: str, identity: tuple[int, int]) -> dict:
    """旧项目哈希只保留作历史路由；不搬资料、不重写会话键。"""
    with _UPDATE_LOCK, read_snapshot():
        current = get(agent_id)
        if not current or current["workdir"] != expected or not _matches_folder(path, list(identity)):
            raise ValueError("工作目录或目录身份在审批期间发生变化。")
        phash = check_workdir_migration(current, path)
        previous = _read_meta(agent_id)
        former = dict.fromkeys([*_former_project_hashes(previous), current["project_hash"]])
        former.pop(phash, None)
        meta = dict(previous, workdir=path, workdir_identity=list(identity), workdir_project_hash=phash,
                    former_project_hashes=list(former), execution_mode="workspace", main_conv=current["main_conv"],
                    memory_workdir=current["memory_workdir"] or expected, output_dir=current["output_dir"])
        _write_meta(agent_id, meta)
        try:
            projects.upsert_project(path)
        except Exception:
            _write_meta(agent_id, previous)
            raise
        return _build(agent_id, meta, path)


_UNSET = object()


def read_lark_profiles(agent_id: str) -> list[dict] | None:
    from ..core.lark_accounts import stored_profiles

    try:
        meta = json.loads((home(agent_id) / "agent.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None  # 旧项目或总助理尚未落盘。
    except (OSError, ValueError):
        return []
    return stored_profiles(meta) if isinstance(meta, dict) else []


def update(agent_id: str, *, repositories=_UNSET, lark_profiles=_UNSET, lark_expected=_UNSET,
           lark_versions=None, **kwargs) -> dict | None:
    """慢速仓库和账号校验不持锁；保存时重读最新配置。"""
    if repositories is not _UNSET:
        from ..core.business_repositories import normalize_repositories

        repositories = normalize_repositories(repositories)
    if lark_profiles is not _UNSET:
        from ..core.lark_accounts import prepare_update, public_profiles

        current = read_lark_profiles(agent_id)
        if public_profiles(current) != lark_expected:
            raise ValueError("飞书绑定已变化，请刷新 Agent 设置后重试。")
        prepared = prepare_update(lark_profiles, current, lark_versions)
        with _UPDATE_LOCK:
            if read_lark_profiles(agent_id) != current:
                raise ValueError("飞书绑定已变化，请刷新 Agent 设置后重试。")
            return _update(agent_id, repositories=repositories, lark_profiles=prepared, **kwargs)
    with _UPDATE_LOCK:
        return _update(agent_id, repositories=repositories, **kwargs)


def _update(agent_id: str, *, name: str | None = None, avatar: dict | None = None,
           links: list | None = None, pinned_folder: tuple[str, tuple[int, int]] | None = None,
           repositories=_UNSET, skills=_UNSET, mcp=_UNSET,
           disallowed_tools=_UNSET, memory_sections=_UNSET, lark_profiles=_UNSET,
           permission: str | None = None) -> dict | None:
    """改名称 / 头像 / 关联 / 技能与 MCP 名单 / 默认模型 / 禁用工具 / 权限档位。目录名用 id,不随名称变。

    skills / mcp / disallowed_tools / memory_sections 传 None = 改回跟随全局;不传 = 不动。
    permission:"full" / "standard";None = 不动。总助理也能设(管主会话)。"""
    if agent_id != GENERAL_ID and get(agent_id) is None:
        return None
    meta = _read_meta(agent_id)
    if name is not None:
        name = name.strip()[:40]
        if not name:
            raise ValueError("名字不能为空")
        meta["name"] = name
        # AGENT.md 的一级标题跟着改,免得文件里和界面上不一致
        doc = read_doc(agent_id, "AGENT.md")
        if doc.startswith("# "):
            write_doc(agent_id, "AGENT.md", f"# {name}" + doc[doc.find("\n"):] if "\n" in doc else f"# {name}\n")
    if avatar is not None:
        meta["avatar"] = _normalize_avatar(avatar, agent_id)
    if links is not None:
        meta["links"] = _normalize_links(links)
        paths = {item["path"] for item in meta["links"]}
        pins = {path: val for path, val in _folder_pins(meta).items() if path in paths}
        if pinned_folder:
            path, identity = pinned_folder
            if path not in paths or not _matches_folder(path, list(identity)):
                raise ValueError("目录身份已经改变，未授予权限。")
            pins[path] = list(identity)
        meta["folder_identities"] = pins
        meta.pop("repositories", None)  # 统一入口保存后，删除旧仓库配置，避免取消关联后复活。
    if repositories is not _UNSET:
        meta["repositories"] = repositories
    if lark_profiles is not _UNSET:
        meta["lark_profiles"] = lark_profiles
    if permission is not None:
        if permission not in ("full", "standard"):
            raise ValueError("权限只能是 full / standard")
        if permission == "full":
            meta["permission"] = "full"
        else:
            meta.pop("permission", None)
    for key, val, norm in (("skills", skills, _normalize_names), ("mcp", mcp, _normalize_names),
                           ("disallowed_tools", disallowed_tools, _normalize_names),
                           ("memory_sections", memory_sections, _normalize_names)):
        if val is _UNSET:
            continue
        if agent_id == GENERAL_ID:
            raise ValueError("总助理用设置页的全局配置,不单独配")
        v = norm(val)
        if v is None:
            meta.pop(key, None)
        else:
            meta[key] = v
    _write_meta(agent_id, meta)
    return get(agent_id)


# ── AGENT.md / NOTES.md ─────────────────────────────────────────────────
def read_doc(agent_id: str, name: str) -> str:
    if name not in DOC_NAMES:
        raise ValueError("只能读写 " + " / ".join(DOC_NAMES))
    try:
        return (home(agent_id) / name).read_text(encoding="utf-8")
    except OSError:
        return ""


def write_doc(agent_id: str, name: str, text: str) -> None:
    if name not in DOC_NAMES:
        raise ValueError("只能读写 " + " / ".join(DOC_NAMES))
    d = home(agent_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")


def list_files(agent_id: str, limit: int = 200) -> dict:
    """「文件」面板:家目录(递归)+ 工作目录第一层 + 关联清单。"""
    a = get(agent_id)
    if a is None:
        return {}
    h = home(agent_id)
    own = []
    if h.is_dir():
        for p in sorted(h.rglob("*")):
            rel = p.relative_to(h)
            # agent.json 是系统设置(界面上改),workspace/ 在下面「工作目录」里单独列
            if p.is_file() and not rel.parts[0].startswith(".") and rel.parts[0] != "workspace" \
                    and rel.name not in ("agent.json", "agent.json.tmp"):
                own.append(str(rel))
            if len(own) >= limit:
                break
    top = []
    wd = a["workdir"]
    if wd and os.path.isdir(wd):
        try:
            for e in sorted(os.scandir(wd), key=lambda e: (not e.is_dir(), e.name.lower())):
                if not e.name.startswith("."):
                    top.append({"name": e.name, "dir": e.is_dir()})
                if len(top) >= limit:
                    break
        except OSError:
            pass
    return {"home": str(h), "files": own, "workdir": wd, "workdir_top": top, "links": a["links"]}


def has_content(doc: str) -> bool:
    """只有标题和空小节的模板不算内容。"""
    return any(line.strip() and not line.startswith("#") for line in (doc or "").splitlines())


def _without_section(doc: str, title: str) -> str:
    """去掉 markdown 里「## title」那一节(到下一个 ## 为止)。"""
    return re.sub(rf"^## {re.escape(title)}[ \t]*\n.*?(?=^## |\Z)", "", doc or "", flags=re.M | re.S).strip()


# ── 目标闭环 ────────────────────────────────────────────────────────────
def review_job(agent_id: str) -> dict | None:
    from ..cron import scheduler

    return next((j for j in scheduler.load_jobs()
                 if j.get("agent_id") == agent_id and j.get("role") == REVIEW_ROLE), None)


def ensure_goal_review(agent_id: str) -> dict | None:
    """查重、创建和补角色共用任务配置锁,不让并发操作覆盖新配置。"""
    from ..cron import scheduler

    with scheduler.JOBS_LOCK:
        return _ensure_goal_review(agent_id)


def _ensure_goal_review(agent_id: str) -> dict | None:
    """目标有内容、还没挂复盘任务 → 挂一条每周复盘(只建一次)。"""
    from ..cron import scheduler

    a = get(agent_id)
    if a is None or not has_content(read_doc(agent_id, "GOAL.md")):
        return None
    job = review_job(agent_id)
    if job:
        return job
    job = scheduler.create_job(
        name="目标复盘",
        prompt=REVIEW_PROMPT.format(name=a["name"], home=a["home"], max_chars=PROMPT_MAX_CHARS),
        schedule={"kind": "cron", "expr": REVIEW_CRON}, cwd=a["workdir"], agent_id=agent_id,
    )
    jobs = scheduler.load_jobs()
    for j in jobs:
        if j["id"] == job["id"]:
            j["role"] = REVIEW_ROLE
    scheduler.save_jobs(jobs)
    return job


def _first_line(doc: str, section: str | None = None) -> str:
    """取正文第一行(可限定某个 ## 小节),给欢迎屏当一句话简介。"""
    if section:
        m = re.search(rf"^## {re.escape(section)}[ \t]*\n(.*?)(?=^## |\Z)", doc or "", re.M | re.S)
        doc = m.group(1) if m else ""
    for line in (doc or "").splitlines():
        s = line.strip().lstrip("-*> ").strip()
        if s and not line.startswith("#"):
            return s[:120]
    return ""


def brief(agent_id: str) -> dict:
    """欢迎屏用的一句话:职责(AGENT.md「职责与人格」首行)、目标(GOAL.md 首行)、有没有计划。"""
    return {
        "summary": _first_line(read_doc(agent_id, "AGENT.md"), "职责与人格"),
        "goal": _first_line(read_doc(agent_id, "GOAL.md")),
        "has_plan": has_content(read_doc(agent_id, "PLAN.md")),
    }


def plan_prompt(agent: dict) -> str:
    return PLAN_PROMPT.format(home=agent["home"])


def metrics_from_task(row: dict | None) -> dict:
    """后台任务行(core/tasks)→ 运行指标。"""
    row = row or {}
    return {
        "tokens": int(row.get("last_tokens") or 0),
        "duration": float(row.get("last_duration") or 0),
        "tool_calls": int(row.get("last_tool_calls") or 0),
    }


def _fmt_tokens(n: int) -> str:
    return f"{n / 10000:.1f} 万 token" if n >= 10000 else f"{n} token"


def _fmt_duration(sec: float) -> str:
    return f"{sec / 60:.1f} 分钟" if sec >= 60 else f"{sec:.0f} 秒"


def _metrics_line(m: dict | None) -> str:
    """「12.3 万 token · 85 秒 · 23 次工具」;没有指标(脚本任务 / 老数据)返回空串。"""
    if not m or not (m.get("tokens") or m.get("duration") or m.get("tool_calls")):
        return ""
    return f"{_fmt_tokens(int(m.get('tokens') or 0))} · {_fmt_duration(float(m.get('duration') or 0))}" \
           f" · {int(m.get('tool_calls') or 0)} 次工具"


def _log_run(agent_id: str, name: str, status: str, text: str, ts: float, metrics: dict | None = None) -> None:
    """运行结果按月追加进 runs/YYYY-MM.md,复盘任务读它当数据。"""
    d = home(agent_id) / "runs"
    d.mkdir(parents=True, exist_ok=True)
    t = time.localtime(ts)
    head = " · ".join(x for x in (time.strftime("%m-%d %H:%M", t), name, status, _metrics_line(metrics)) if x)
    with open(d / time.strftime("%Y-%m.md", t), "a", encoding="utf-8") as f:
        f.write(f"\n## {head}\n\n{text.strip()[:4000]}\n")


# ── 会话 ↔ Agent ───────────────────────────────────────────────────────
def main_session_key(agent: dict) -> str:
    return config.resolve_session_key("web", agent["main_conv"])


@_snapshot_read
def _project_owner_id(phash: str) -> str | None:
    aid = _agents_by_project_hash().get(phash)
    if aid:
        return aid
    owner = get(phash)  # 保留尚未补建配置的旧项目兼容路径。
    return owner["id"] if owner else None


def legacy_owner_id(session_key: str) -> str | None:
    """摘要展示只需要归属 id；执行/权限判定仍须调用 agent_for_session 读取完整策略。"""
    if phash := config.project_hash_from_key(session_key):
        return _project_owner_id(phash)
    owner = agent_for_session(session_key)
    return owner["id"] if owner else None


def agent_for_session(session_key: str) -> dict | None:
    """会话属于哪个 Agent:项目会话按项目哈希;定时任务会话按 job 的 agent_id;其余 None。

    通用 Agent 不自动套到普通会话上——它的 AGENT.md 默认是空的,真写了内容再按需接。"""
    from . import session_store

    binding = session_store.session_binding(session_key)
    if session_key.startswith("session:") or binding:
        owner = get(binding["agent_id"]) if binding.get("agent_id") else None
        if owner is None:
            raise ValueError(f"会话未绑定有效 Agent: {session_key}")
        return owner
    phash = config.project_hash_from_key(session_key)
    if phash:
        return by_project_hash(phash)
    from ..core import tasks

    if session_key.startswith("task:"):
        return _legacy_task_owner(tasks.task_for_session(session_key), session_key)
    return get(GENERAL_ID) if session_key == config.SESSION_KEY else None


def _legacy_task_owner(row: dict | None, session_key: str) -> dict | None:
    from ..cron import scheduler

    job_id = row.get("job_id") if row else session_key.removeprefix("task:")
    job = next((j for j in scheduler.load_jobs(migrate=False) if j.get("id") == job_id), None) if job_id else None
    if job and job.get("agent_id"):
        return get(job["agent_id"])
    return get(row["agent_id"]) if row and row.get("agent_id") else None


def prompt_extra(agent: dict | None) -> str:
    """AGENT.md + NOTES.md + 关联清单 → 追加进 system prompt 的文本;都没内容时返回空串
    (不改动提示词,已有会话的缓存不受影响)。"""
    if not agent:
        return ""
    aid = agent["id"]
    doc = read_doc(aid, "AGENT.md").strip()
    doc = doc if has_content(doc) else ""
    # 复盘记录是历史,不常驻提示词(要看自己去读文件)
    goal = _without_section(read_doc(aid, "GOAL.md"), "复盘记录")
    goal = goal if has_content(goal) else ""
    plan = read_doc(aid, "PLAN.md").strip()
    plan = plan if goal and has_content(plan) else ""
    notes = read_doc(aid, "NOTES.md").strip()
    links = agent.get("links") or []
    lark = agent.get("lark_profiles")
    if not (doc or goal or notes or links or lark is not None):
        return ""
    head = [f"# 当前 Agent:{agent['name']}\n以下是这个 Agent 的设定,本会话里按它办事。"
            f"它的文件在 {agent['home']}/(GOAL.md 目标、PLAN.md 计划、NOTES.md 笔记、runs/ 运行记录)。"]
    if doc:
        head.append(doc)
    if goal:
        head.append("## 目标(GOAL.md)\n" + goal.removeprefix("# 目标").strip())
    tail = []
    if goal:
        tail.append("## 目标纪律\n- 做事前对照目标和「不做」;明显和目标无关的事,先提醒我再做\n"
                    "- 做完计划里的任务,顺手在 PLAN.md 里勾掉;整段做完的挪到 PLAN-archive.md(不进提示词)\n"
                    "- 「目标」「成功标准」「不做」只有我同意才能改")
    rules = ""
    if aid != GENERAL_ID:
        from . import deposit

        from ..instance_config import text

        tail.append(text("preferences", "decision_rules"))
        rules = text("preferences", "memory_rules").replace("{dir}", str(deposit.agent_memory_dir(agent)))
        tail.append(rules)
    if lark is not None:
        names = "、".join(f"{r['profile']}（{'可写' if r['access'] == 'write' else '只读'}）" for r in lark)
        tail.append("## 飞书\n" + (f"绑定账号：{names}。使用 lark_document 的 profile 指定；"
                    "账号或文档不明确时先问用户，不试号，不用 Bash 访问。" if names else "未绑定，不能调用飞书。"))
    if links:
        tail.append("## 关联目录/文件(需要时再打开)\n" + "\n".join(
            f"- {x['path']}" + (f" · {x['note']}" if x["note"] else "") + " · 已授权读写"
            for x in links))

    def _join(plan_text: str | None) -> str:
        mid = [] if plan_text is None else ["## 计划(PLAN.md)\n" + plan_text]
        return "\n\n".join(head + mid + tail)

    # 超长时按这个顺序让位:先截笔记(留最近写的),再截计划(先去掉已勾掉的旧任务,还不够截尾);
    # 设定 / 目标 / 记忆归属规则 / 关联清单一个字都不丢(2026-10-10:原来只截笔记,计划太长时
    # 最后一刀把后面的记忆归属规则整段切掉了)
    plan_text = None
    if goal:
        plan_text = plan.removeprefix("# 计划").strip() if plan else "还没拆。"
        room = PROMPT_MAX_CHARS - len(_join(""))
        if len(plan_text) > room:
            plan_text = _fit_plan(plan_text, room)
    text = _join(plan_text)
    if notes:
        room = PROMPT_MAX_CHARS - len(text) - 40
        if len(notes) > room:
            notes = "…(前面省略,完整见 NOTES.md)\n" + notes[-max(room, 0):] if room > 0 else ""
        if notes:
            text += "\n\n## 笔记(NOTES.md)\n" + notes
    if len(text) > PROMPT_MAX_CHARS and rules:
        # 兜底:光设定 + 目标就超了 → 截它们,记忆归属规则挪到最后原样保留
        rest = text.replace("\n\n" + rules, "", 1)
        return rest[:max(PROMPT_MAX_CHARS - len(rules) - 2, 0)] + "\n\n" + rules
    return text[:PROMPT_MAX_CHARS]


_DONE_TASK_RE = re.compile(r"^\s*[-*] \[[xX]\]")
PLAN_CUT_MARK = "\n…(后面省略,完整见 PLAN.md)"


def _fit_plan(plan: str, room: int) -> str:
    """计划塞不下:先删已勾掉的任务行(做完的就是旧内容),还超就截尾并注明。"""
    plan = "\n".join(ln for ln in plan.splitlines() if not _DONE_TASK_RE.match(ln))
    if len(plan) <= room:
        return plan
    keep = room - len(PLAN_CUT_MARK)
    return plan[:keep].rstrip() + PLAN_CUT_MARK if keep > 0 else "(太长放不下,见 PLAN.md)"


RUNTIME_KEYS = ("skills", "mcp", "disallowed_tools", "memory_sections")


def runtime_for_session(session_key: str | None) -> dict:
    """本轮该用的 Agent 运行设定:{"skills", "mcp", "disallowed_tools", "memory_sections"},None = 跟随全局。"""
    empty = dict.fromkeys(RUNTIME_KEYS)
    if not session_key:
        return empty
    try:
        a = agent_for_session(session_key)
    except Exception as exc:  # noqa: BLE001 —— 旧会话保留历史降级行为
        if session_key.startswith("session:"):
            raise
        print(f"[agents] 读取 Agent 名单失败:{exc}", flush=True)
        a = None
    return runtime_for_agent(a)


def runtime_for_agent(a: dict | None) -> dict:
    """用已校验的 Agent 描述计算运行设定，不要求会话先落库。"""
    if not a or a["id"] == GENERAL_ID:
        return dict.fromkeys(RUNTIME_KEYS)
    rt = {k: a.get(k) for k in RUNTIME_KEYS}
    # 业务执行目录已不再是项目目录；保留原 Git 目录的技能匹配，显式 Agent 名单仍优先。
    if a["execution_mode"] == "workspace" and rt["skills"] is None:
        from ..gateway import settings_store

        if settings_store.is_git_workspace(a["workdir"]):
            skills = settings_store.effective_skills(a["workdir"], is_explicit_project=True)
            if isinstance(skills, list):
                rt["skills"] = skills
    # 项目 Agent 一律分区:没自定义就带默认那几节通用的(None 只留给总助理/普通会话 = 整份索引)
    if rt["memory_sections"] is None:
        rt["memory_sections"] = default_memory_sections()
    # 它自己的记忆目录(不是配置项,按项目文件夹名推出来,见 memory/deposit.py),其 INDEX.md 进提示词
    from . import deposit

    rt["memory_dir"] = str(deposit.agent_memory_dir(a))
    return rt


# ── Agent 自有记忆 ──────────────────────────────────────────────────────
def owner_for_memory(session_key: str | None) -> dict | None:
    """这个会话里存的记忆归哪个 Agent;总助理 / 普通会话 → None(进全局 AI_BRAIN)。"""
    if not session_key:
        return None
    try:
        a = agent_for_session(session_key)
    except Exception:  # noqa: BLE001 —— 新会话不能把归属失败当全局记忆
        if session_key.startswith("session:"):
            raise
        return None
    return a if a and a["id"] != GENERAL_ID else None


def prompt_extra_for_session(session_key: str) -> str:
    try:
        return prompt_extra(agent_for_session(session_key))
    except Exception as exc:  # noqa: BLE001 —— 新会话必须确认身份后才能执行
        if session_key.startswith("session:"):
            raise
        print(f"[agents] 读取 Agent 设定失败:{exc}", flush=True)
        return ""


# ── 定时任务结果 → 主会话 + 动态 ─────────────────────────────────────────
def record_run(agent_id: str, job: dict, status: str, text: str, *,
               metrics: dict | None = None, to_main: bool = True,
               source_turn_id: int | None = None) -> int | None:
    """把一次运行结果记进动态(agent_runs + runs/)。

    to_main=True(定时任务):再往主会话写一轮(居中一行「⏰ 任务名」+ 结果)并标未读;
    to_main=False(从 Agent 会话派出的后台任务):用户已经在任务会话里看过了,只记数据。
    metrics:{tokens, duration, tool_calls},复盘按它算成本和成功率。"""
    from . import session_store

    agent = get(agent_id)
    if agent is None:
        return None
    key = main_session_key(agent)
    name = job.get("name") or "定时任务"
    now = time.time()
    m = metrics or {}
    try:
        _log_run(agent_id, name, status, text, now, m)
    except OSError as exc:
        print(f"[agents] 写运行记录失败:{exc}", flush=True)
    c = _conn()
    turn_id = None
    if to_main:
        cur = c.execute(
            "INSERT INTO turns(session_key, ts, user_text, assistant_text) VALUES (?,?,?,?)",
            (key, now, f"{SYS_MARKER} ⏰ {name}", text),
        )
        turn_id = cur.lastrowid
    source_hash = None
    if source_turn_id is not None:
        import hashlib

        source = c.execute('SELECT session_key,assistant_text FROM turns WHERE id=? AND ts<=?',
                           (source_turn_id, now)).fetchone()
        if source and session_store._ownership_fields(source[0]).get('agent_id') == agent_id:
            source_hash = hashlib.sha256((source[0] + '\0' + source[1]).encode()).hexdigest()
    c.execute(
        "INSERT INTO agent_runs(agent_id, job_id, job_name, ts, status, text, turn_id, tokens, duration, tool_calls, source_turn_id, source_text_hash)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (agent_id, job.get("id") or "", name, now, status, text[:4000], turn_id,
         int(m.get("tokens") or 0), float(m.get("duration") or 0), int(m.get("tool_calls") or 0), source_turn_id, source_hash),
    )
    c.commit()
    if not to_main:
        return None
    session_store.set_pending_review(key, True)
    if _listener is not None:
        try:
            _listener(agent["main_conv"])
        except Exception as exc:  # noqa: BLE001
            print(f"[agents] 刷新通知失败:{exc}", flush=True)
    return turn_id


def job_ids_for_turns(turn_ids: list[int]) -> dict[int, tuple[str, str]]:
    """主会话里的「⏰ 任务名」轮 → (定时任务 id, 任务名)(前端点胶囊据此跳到任务会话)。
    带上任务名供调用方核对胶囊文字:turns.id 无 AUTOINCREMENT,删轮后 id 会被复用。"""
    ids = [int(t) for t in turn_ids if t is not None][:500]
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = _conn().execute(
        f"SELECT turn_id, job_id, job_name FROM agent_runs WHERE turn_id IN ({marks}) AND job_id<>''", ids,
    ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def recent_runs(agent_id: str, limit: int = 50, job_id: str | None = None) -> list[dict]:
    sql = ("SELECT job_id, job_name, ts, status, text, turn_id, tokens, duration, tool_calls, source_turn_id"
           " FROM agent_runs WHERE agent_id=?")
    args: list = [agent_id]
    if job_id:
        sql += " AND job_id=?"
        args.append(job_id)
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    agent = get(agent_id)
    runs = []
    for r in _conn().execute(sql, args).fetchall():
        run = {"job_id": r[0], "job_name": r[1], "ts": r[2], "status": r[3], "text": r[4], "turn_id": r[5],
               "tokens": r[6], "duration": r[7], "tool_calls": r[8]}
        run.update(_run_anchor(agent, run, r[9]))
        runs.append(run)
    return runs


def _run_anchor(agent: dict | None, run: dict, source_turn_id: int | None) -> dict:
    """锚点带时间戳,避免删除后的轮次 ID 复用把动态指向别的消息。"""
    if run["turn_id"] is not None and agent:
        return {"target_conv": agent["main_conv"], "target_turn_id": run["turn_id"], "target_ts": run["ts"]}
    from ..core import tasks

    from ..cron import scheduler

    task = tasks.task_for_job(run["job_id"]) or tasks.get(run["job_id"]) if run["job_id"] else None
    job = next((j for j in scheduler.load_jobs() if j["id"] == run["job_id"]), None) if run["job_id"] else None
    key = tasks.session_key(task["id"]) if task else (job or {}).get("conv")
    key = key or ("task:" + run["job_id"] if run["job_id"] else None)
    # 脚本没有执行行；来源轮仍可精确定位转移归属前的历史会话。
    source = _conn().execute(
        "SELECT session_key FROM turns WHERE id=? AND ts<=? AND substr(assistant_text,1,4000)=?",
        (source_turn_id, run["ts"], run["text"]),
    ).fetchone() if source_turn_id is not None else None
    key = source[0] if source else key
    conv = config.conversation_id_for_key(key) if key else None
    # 后台任务不复制到主会话;旧记录也可从原任务结果找回锚点,但不能猜测最近一轮。
    clause = "id=?" if source_turn_id is not None else "substr(assistant_text,1,4000)=?"
    row = _conn().execute(
        "SELECT id, ts FROM turns WHERE session_key=? AND ts<=? "
        f"AND {clause} ORDER BY id DESC LIMIT 1",
        (key, run["ts"], source_turn_id if source_turn_id is not None else run["text"]),
    ).fetchone() if key else None
    return {"target_conv": conv, "target_turn_id": row[0] if row else None,
            "target_ts": row[1] if row else None}


def run_stats(agent_id: str, days: int = 7) -> dict:
    """最近 days 天:总次数 / 成功次数 / 成功率 / token 合计 / 平均耗时,外加按任务名的明细。"""
    since = time.time() - days * 86400
    rows = _conn().execute(
        "SELECT job_name, status, tokens, duration FROM agent_runs WHERE agent_id=? AND ts>=?",
        (agent_id, since),
    ).fetchall()
    by_job: dict[str, dict] = {}
    for name, status, tokens, duration in rows:
        j = by_job.setdefault(name, {"name": name, "runs": 0, "ok": 0, "tokens": 0, "duration": 0.0})
        j["runs"] += 1
        j["ok"] += 1 if str(status).startswith("success") else 0
        j["tokens"] += int(tokens or 0)
        j["duration"] += float(duration or 0)
    runs = sum(j["runs"] for j in by_job.values())
    ok = sum(j["ok"] for j in by_job.values())
    # 平均耗时只算有耗时的:脚本任务 / 老数据没有指标,记的是 0,算进分母会把平均拉低
    timed = sum(1 for r in rows if (r[3] or 0) > 0)
    return {
        "days": days, "runs": runs, "ok": ok,
        "success_rate": round(ok / runs, 3) if runs else None,
        "tokens": sum(j["tokens"] for j in by_job.values()),
        "avg_duration": round(sum(j["duration"] for j in by_job.values()) / timed, 1) if timed else 0,
        "jobs": sorted(by_job.values(), key=lambda j: -j["tokens"]),
    }


def stats_text(agent_id: str, days: int = 7) -> str:
    """【运行统计】文字块,复盘任务每次触发时拼在指令前面(见 cron/scheduler._run_job)。"""
    st = run_stats(agent_id, days)
    if not st["runs"]:
        return f"【运行统计·近 {days} 天】没有任何运行记录。"
    lines = [f"【运行统计·近 {days} 天】共 {st['runs']} 次,成功 {st['ok']} 次"
             f"({st['success_rate'] * 100:.0f}%),合计 {_fmt_tokens(st['tokens'])},"
             f"平均每次 {_fmt_duration(st['avg_duration'])}"]
    for j in st["jobs"]:
        lines.append(f"- {j['name']}:{j['runs']} 次,成功 {j['ok']},{_fmt_tokens(j['tokens'])}")
    return "\n".join(lines)
