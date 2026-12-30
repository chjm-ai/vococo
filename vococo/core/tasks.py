"""统一后台任务表:任务 CRUD + 状态机(data/voice/voice.db 的 tasks 表)。

独立连接、独立表,不碰 session.py 的 turns/meta 表,同一 db 文件下互不干扰
(见 00-overview.md §2.4 的隔离约束)。

2026-07-29 通用化:原来叫 voice/tasks.py,只服务语音派发的后台任务。语音派发、
cron 定时、普通会话发起"独立新会话"三种触发方式本质是同一件事——都是"没人盯着、
后台自己跑一轮,需要并发上限/进度追踪/完成通知"——只是"谁触发的"不同,所以搬出
voice 包、session_key 前缀从 voice-task: 改成中性的 task:,并加 origin 字段
(voice/cron/chat)区分触发方,不再靠前缀名字猜。db 文件路径(data/voice/voice.db)
和表名(tasks)保留不动,只是历史遗留,不影响功能,避免无谓的文件搬迁风险。

状态机:queued → running → {done, failed, cancelled};running → cancelled;
另有两条纠错/续接通道:failed → done、{done,failed,cancelled} → running
(追问/cron 再次触发在原任务上原地重开一轮,见 task_runner.append,不再产生新任务行)。
不允许的迁移一律拒绝,由 set_status() 返回 False 体现。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .. import config
from .task_words import status_word

_DB: sqlite3.Connection | None = None

TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})

# 仅旧任务使用 task:<id>；新任务显式关联 session:<id>，执行 id 不再编码会话身份。
# 调用方统一使用 session_key()/task_id_from_session_key()，不得手写拼接或截前缀。
SESSION_KEY_PREFIX = "task:"

# 触发方枚举：UI/通知按来源及显式关联分组，不靠会话前缀猜。
ORIGINS = frozenset({"voice", "cron", "chat"})
_SDK_TASK_TOOL_NAMES = frozenset({"TaskCreate", "TaskGet", "TaskList", "TaskUpdate", "TaskDelete"})
_INLINE_GOAL_SQL = "(kind='goal' AND session_key=COALESCE(source_session_key,''))"


def is_sdk_task_tool(name: str) -> bool:
    """SDK 待办工具不进入命令过程；聊天清单通过独立快照事件展示。"""
    return name in _SDK_TASK_TOOL_NAMES


def session_key(task_id: str) -> str:
    """任务 id → 该任务对应的会话 key。"""
    row = get(task_id)
    return (row or {}).get("session_key") or f"{SESSION_KEY_PREFIX}{task_id}"


def task_for_session(key: str) -> dict | None:
    """按映射找独立执行，内联研究不占用来源会话的任务身份。"""
    row = _conn().execute(
        "SELECT * FROM tasks WHERE session_key=? "
        "AND NOT (kind='research' AND source_session_key IS NOT NULL) "
        f"AND NOT {_INLINE_GOAL_SQL} ORDER BY created_at DESC, rowid DESC LIMIT 1", (key,),
    ).fetchone()
    return _row(row) if row else None


def conversation_title(key: str, fallback: str = "新对话") -> str:
    """会话标题优先；未写会话标题的历史任务才回退到执行名。"""
    from ..memory import session_store

    title = session_store.get_title(key)
    if title:
        return title
    task = task_for_session(key)
    return task["title"] if task else fallback


def legacy_title_matches(query: str) -> list[str]:
    """只补查尚无会话标题的历史任务，不让旧执行名命中已重命名会话。"""
    from ..memory import session_store

    if not query.strip():
        return []
    rows = _conn().execute(
        "SELECT DISTINCT session_key FROM tasks WHERE instr(lower(title),?)>0 "
        "AND NOT (kind='research' AND source_session_key IS NOT NULL)", (query.casefold(),),
    ).fetchall()
    return [key for (key,) in rows if not session_store.get_title(key)
            and query.casefold() in conversation_title(key).casefold()]


def task_for_job(job_id: str) -> dict | None:
    row = _conn().execute(
        "SELECT * FROM tasks WHERE job_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    return _row(row) if row else None


def cron_execution_active(job_id: str, session_key: str) -> bool:
    """旧会话仍可能在执行；不能让新会话的终态遮住旧执行。"""
    return _conn().execute(
        "SELECT 1 FROM tasks WHERE status IN ('queued','running') AND "
        "(job_id=? OR session_key=? OR (origin='cron' AND job_id IS NULL AND id=?)) LIMIT 1",
        (job_id, session_key, job_id),
    ).fetchone() is not None


def task_id_from_session_key(key: str) -> str | None:
    row = task_for_session(key) if key else None
    if row:
        return row["id"]
    if not key or not key.startswith(SESSION_KEY_PREFIX):
        return None
    tid = key[len(SESSION_KEY_PREFIX):]
    # 只兼容尚无任务记录的旧键，不能把新任务伪装成旧会话。
    return tid if tid and get(tid) is None else None

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled"}),
    "running": frozenset({"done", "failed", "cancelled"}),
    # done/cancelled → running:「追问」/cron 再次触发的重开通道——在同一个任务上
    # 原地续接一轮(resume 同一条 SDK 会话、复用同一个 worktree),不产生新任务行。
    "done": frozenset({"running"}),
    # failed → done 是纠错通道:任务可能被外部误标失败(如另一进程的孤儿回收),
    # 而真正执行它的 task_runner 随后如实收尾——task_runner 是任务结局的唯一权威,
    # 它说 done 就允许把误标改回来。2026-07-12 事故:任务干完活提交了代码,
    # finish('done') 却被终态规则静默拒绝,任务板永远停在"失败"。
    # failed → running 同样是追问/cron 重开通道。
    "failed": frozenset({"done", "running"}),
    "cancelled": frozenset({"running"}),
}


def _db_path() -> Path:
    return config.DATA_DIR / "voice" / "voice.db"


_READ_DB: ContextVar[sqlite3.Connection | None] = ContextVar("tasks_read_db", default=None)


@contextmanager
def read_connection():
    """侧栏线程只查任务，不借用执行器正在写入的连接。"""
    connection = sqlite3.connect(_db_path().resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    token = _READ_DB.set(connection)
    try:
        yield
    finally:
        _READ_DB.reset(token)
        connection.close()


def _conn() -> sqlite3.Connection:
    if (reader := _READ_DB.get()) is not None:
        return reader
    global _DB
    if _DB is None:
        path = _db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _DB = sqlite3.connect(path, check_same_thread=False)
        _DB.row_factory = sqlite3.Row
        _DB.execute(
            "CREATE TABLE IF NOT EXISTS tasks("
            "id TEXT PRIMARY KEY,"
            "title TEXT NOT NULL,"
            "prompt TEXT NOT NULL,"
            "cwd TEXT,"
            "cwd_explicit INTEGER NOT NULL DEFAULT 0,"
            "status TEXT NOT NULL,"
            "progress_note TEXT NOT NULL DEFAULT '',"
            "result_summary TEXT NOT NULL DEFAULT '',"
            "result_full TEXT NOT NULL DEFAULT '',"
            "dispatch_platform TEXT,"
            "dispatch_chat_id TEXT,"
            "parent_task_id TEXT,"
            "created_at REAL NOT NULL,"
            "updated_at REAL NOT NULL)"
        )
        # 向后兼容:为旧表加 dispatch_platform/dispatch_chat_id/parent_task_id/origin(幂等)
        for col, ddl in (
            ("dispatch_platform", "dispatch_platform TEXT"),
            ("dispatch_chat_id", "dispatch_chat_id TEXT"),
            ("parent_task_id", "parent_task_id TEXT"),
            ("cwd_explicit", "cwd_explicit INTEGER NOT NULL DEFAULT 0"),
            # 老数据(改名前落库的行)一律是语音派发的,默认值 'voice' 准确反映历史事实。
            ("origin", "origin TEXT NOT NULL DEFAULT 'voice'"),
            ("kind", "kind TEXT NOT NULL DEFAULT 'chat'"),
            ("source_session_key", "source_session_key TEXT"),
            ("source_access", "source_access TEXT"),
            ("run_version", "run_version INTEGER NOT NULL DEFAULT 0"),
            ("relation", "relation TEXT NOT NULL DEFAULT 'independent'"),
            ("parent_execution_id", "parent_execution_id TEXT"),
            ("execution_profile", "execution_profile TEXT NOT NULL DEFAULT ''"),
            ("review_cwd", "review_cwd TEXT"),
            ("goal_state", "goal_state TEXT"),
            ("research_delivered_at", "research_delivered_at REAL"),
            ("agy_delivery_ts", "agy_delivery_ts REAL"),
            # 所属 Agent(派发时从来源会话推出来,见 task_runner.dispatch)+ 最近一轮的运行指标
            # (见 set_run_metrics),给 Agent 的运行记录 / 复盘当数据
            ("agent_id", "agent_id TEXT"),
            ("session_key", "session_key TEXT"),
            ("job_id", "job_id TEXT"),
            ("last_tokens", "last_tokens INTEGER NOT NULL DEFAULT 0"),
            ("last_duration", "last_duration REAL NOT NULL DEFAULT 0"),
            ("last_tool_calls", "last_tool_calls INTEGER NOT NULL DEFAULT 0"),
            # 任务自己最近一轮实际执行的模型(执行时写死)。会话的 session_meta.model
            # 会被网页端追问改写，回执必须以任务这里记下的为准。
            ("model", "model TEXT NOT NULL DEFAULT ''"),
            ("model_plan", "model_plan TEXT"),  # 首次派发快照，与后续执行记录分开。
        ):
            try:
                _DB.execute(f"ALTER TABLE tasks ADD COLUMN {ddl}")
            except sqlite3.OperationalError:
                pass
        _DB.execute("UPDATE tasks SET session_key='task:' || id WHERE session_key IS NULL")
        _DB.execute("UPDATE tasks SET job_id=id WHERE origin='cron' AND job_id IS NULL "
                    "AND session_key='task:' || id")
        _DB.execute("CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_key)")
        _DB.execute("CREATE INDEX IF NOT EXISTS idx_tasks_job ON tasks(job_id)")
        # 旧委托只迁移来源信任元数据，执行不再依赖旧权限快照或预算。
        if _DB.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_delegations'").fetchone():
            for row in _DB.execute("SELECT d.*, t.session_key AS task_session FROM agent_delegations d JOIN tasks t ON t.id=d.task_id "
                                   "WHERE t.source_access IS NULL").fetchall():
                access = {"session": row["source_session"], "denied": json.loads(row["denied"]),
                          "mode": "standard", "chain_session": row["task_session"]}
                _DB.execute("UPDATE tasks SET source_access=? WHERE id=?", (json.dumps(access), row["task_id"]))
        # 无人值守后台任务(cron/语音派活)每天累计的新鲜 token,供每日总量上限判断
        _DB.execute(
            "CREATE TABLE IF NOT EXISTS bg_usage_daily(day TEXT PRIMARY KEY, tokens INTEGER NOT NULL)"
        )
        _DB.execute(
            "CREATE TABLE IF NOT EXISTS bg_research_usage("
            "task_id TEXT PRIMARY KEY, tokens INTEGER NOT NULL, accounted_day TEXT NOT NULL)"
        )
        # 已移除 SDK 任务清单到任务表的镜像。历史镜像任务没有后台执行器,
        # 启动后必须静默冻结,避免被排队器误跑或被重启孤儿回收误报失败。
        _DB.execute(
            "UPDATE tasks SET status='cancelled', progress_note=?, updated_at=? "
            "WHERE origin='task' AND status IN ('queued','running')",
            ("SDK任务清单同步已停用", time.time()),
        )
        _DB.commit()
    return _DB


def _row(r: sqlite3.Row) -> dict:
    return dict(r)


def create(
    title: str,
    prompt: str,
    cwd: str | None = None,
    cwd_explicit: bool = False,
    dispatch_platform: str | None = None,
    dispatch_chat_id: str | None = None,
    origin: str = "voice",
    task_id: str | None = None,
    agent_id: str | None = None,
    kind: str = "chat",
    source_session_key: str | None = None,
    commit: bool = True,
    source_access: dict | None = None,
    session_key: str | None = None,
    job_id: str | None = None,
    goal: dict | None = None,
    model_plan: dict | None = None,
) -> dict:
    """落库一条 queued 任务,返回完整行。

    新独立任务生成会话身份并持久绑定归属。cron 旧调用传的 task_id 视为 job_id，
    执行 id 始终独立生成；其他调用保留显式 task_id 兼容。内联研究复用来源会话。

    dispatch_platform/dispatch_chat_id: 任务是从哪个平台、哪个会话派来的——终态
    通知时靠它们回推该发给谁(见 voice/notify.py)。origin 标记触发方,必须是
    ORIGINS 之一。
    """
    c = _conn()
    tid = secrets.token_hex(4) if origin == "cron" else task_id or secrets.token_hex(4)
    job_id = job_id or (task_id if origin == "cron" else None)
    inline = kind == 'research' and source_session_key is not None
    inline_goal = kind == 'goal' and bool(source_session_key) and bool((goal or {}).get('inline'))
    key = source_session_key if inline_goal else session_key or (f'task:{tid}' if inline else config.new_session_key())
    if not (inline or inline_goal):
        agent_id = _bind_task_session(key, agent_id, cwd, source_session_key)
        from ..memory import session_store

        # 先锁定新会话的模型，再让队列看见任务；写入失败不能留下按默认值启动的任务。
        if model_plan:
            session_store.set_chosen_model(key, model_plan["model"])
        if not session_store.get_title(key):
            session_store.set_title(key, title)
    now = time.time()
    c.execute(
        "INSERT INTO tasks(id,title,prompt,cwd,cwd_explicit,status,progress_note,result_summary,"
        "result_full,dispatch_platform,dispatch_chat_id,origin,agent_id,kind,source_session_key,source_access,"
        "session_key,job_id,created_at,updated_at,goal_state,model,model_plan) "
        "VALUES (?,?,?,?,?,'queued','','','',?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, title, prompt, cwd, int(cwd_explicit), dispatch_platform, dispatch_chat_id, origin,
         agent_id, kind, source_session_key, json.dumps(source_access) if source_access else None,
         key, job_id, now, now, json.dumps(goal) if goal else None,
         model_plan["model"] if model_plan else "", json.dumps(model_plan) if model_plan else None),
    )
    if commit:
        c.commit()
    return get(tid)


def _bind_task_session(key: str, agent_id: str | None, cwd: str | None,
                       source: str | None) -> str:
    from ..memory import agents, session_store

    binding = session_store.session_binding(key)
    if binding:
        owner = agents.get(binding.get("agent_id")) if binding.get("agent_id") else None
        if owner is None:
            raise ValueError("会话所属 Agent 不存在")
        # 已绑定的 None 也代表明确归属，不能再按执行目录重新推断项目。
        return owner["id"]
    owner = agents.get(agent_id) if agent_id else None
    if agent_id and owner is None:
        raise ValueError("任务所属 Agent 不存在")
    if owner is None and source:
        owner = agents.agent_for_session(source)
    phash = session_store.upsert_project(cwd)["hash"] if cwd else None
    if owner is None and phash:
        owner = agents.by_project_hash(phash)
    owner = owner or agents.get(agents.GENERAL_ID)
    phash = phash or owner.get("project_hash")
    session_store.bind_session(key, agent_id=owner["id"], project_hash=phash)
    return owner["id"]


def capture_source_access(source: str, denied=()) -> dict:
    """服务端捕获来源；替代派发入口也不能丢掉上游禁用项或审批档位。"""
    from ..memory import agents, session_store
    from . import permissions

    inherited = session_store.active_source_access(source)
    inherited.pop("repository_approval", None)  # 普通续接的审批资格不随派单或自动回传继承。
    inherited.pop("dual_full", None)
    runtime = agents.runtime_for_session(source)
    return {**inherited, "session": source,
            "denied": sorted(set([*denied, *inherited.get("denied", []),
                                  *(runtime.get("disallowed_tools") or [])])),
            "mode": permissions.state(source)["mode"]}


def automatic_access(task: dict) -> dict:
    if task.get("source_access"):
        return json.loads(task["source_access"])
    source = task.get("source_session_key")
    return capture_source_access(source) if source else {}


def is_inline_research(task: dict) -> bool:
    # NULL 是旧任务；空串表示新任务缺少来源，也不能再新建 task: 会话。
    return task.get("kind") == "research" and task.get("source_session_key") is not None


def is_agy_web_dispatch(task: dict) -> bool:
    return task.get("agy_delivery_ts") is not None


def pending_agy_results() -> list[dict]:
    rows = _conn().execute(
        "SELECT * FROM tasks WHERE agy_delivery_ts<updated_at AND status IN ('done','failed','cancelled') "
        "ORDER BY updated_at"
    ).fetchall()
    return [_row(row) for row in rows]


def mark_agy_delivered(task: dict) -> None:
    connection = _conn()
    connection.execute("UPDATE tasks SET agy_delivery_ts=? WHERE id=? AND agy_delivery_ts<?",
                       (task["updated_at"], task["id"], task["updated_at"]))
    connection.commit()


def conversation_id(task: dict) -> str:
    """前端会话标识；来源存储键可能是自定义主会话名。"""
    key = task.get("source_session_key") if is_inline_research(task) else session_key(task["id"])
    if key == config.SESSION_KEY:
        return "main"
    return config.conversation_id_for_key(key or "")


def mark_research_delivered(task_id: str) -> None:
    connection = _conn()
    connection.execute("UPDATE tasks SET research_delivered_at=? WHERE id=?", (time.time(), task_id))
    connection.commit()



def fail_research(task_id: str, reason: str) -> bool:
    """重启校验不通过的研究即使还在排队也必须明确失败，不能留下悬空任务。"""
    connection = _conn()
    changed = connection.execute(
        "UPDATE tasks SET status='failed', progress_note=?, result_summary=?, updated_at=? "
        "WHERE id=? AND kind='research' AND status IN ('queued','running')",
        (reason, reason, time.time(), task_id),
    ).rowcount
    connection.commit()
    return bool(changed)


def list_research() -> list[dict]:
    return [_row(row) for row in _conn().execute(
        "SELECT * FROM tasks WHERE kind='research'"
    ).fetchall()]


def update_prompt(task_id: str, new_prompt: str) -> None:
    """只在任务还没起跑(queued)时用:追问撞上还在排队的任务,把新指令并进
    待执行的 prompt——还没开始跑,不涉及 resume,直接改内容最简单。"""
    c = _conn()
    c.execute(
        "UPDATE tasks SET prompt=?, updated_at=? WHERE id=? AND status='queued'",
        (new_prompt, time.time(), task_id),
    )
    c.commit()


def get(task_id: str) -> dict | None:
    row = _conn().execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return _row(row) if row else None


def list_recent(
    limit: int = 20,
    origin: str | None = None,
    dispatch_chat_id: str | None = None,
) -> list[dict]:
    """最近的任务,按 origin/dispatch_chat_id 可选过滤。"""
    c = _conn()
    params: list = []
    where: list[str] = []
    if origin is not None:
        where.append("origin=?")
        params.append(origin)
    if dispatch_chat_id is not None:
        where.append("dispatch_chat_id=?")
        params.append(dispatch_chat_id)
    sql = "SELECT * FROM tasks"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    rows = c.execute(sql, params).fetchall()
    return [_row(r) for r in rows]


def list_recent_for_source(
    limit: int = 20,
    source: str = "conversation",
    dispatch_chat_id: str | None = None,
) -> list[dict]:
    """按中性任务来源查询,兼容旧表里的 origin 字段。

    conversation 包含历史上的 voice/chat 两种来源;它们是同一种后台任务,
    只保留 origin 是为了兼容旧数据和旧通知逻辑。
    """
    origin_groups = {
        "conversation": ("voice", "chat"),
        "cron": ("cron",),
        "all": tuple(ORIGINS),
    }
    origins = origin_groups.get(source)
    if origins is None:
        return []

    clauses = [f"origin IN ({','.join('?' for _ in origins)})", f"NOT {_INLINE_GOAL_SQL}"]
    params: list[object] = list(origins)
    if dispatch_chat_id is not None:
        clauses.append("dispatch_chat_id=?")
        params.append(dispatch_chat_id)
    params.append(limit)
    rows = _conn().execute(
        "SELECT * FROM tasks WHERE " + " AND ".join(clauses)
        + " ORDER BY created_at DESC LIMIT ?",
        params,
    ).fetchall()
    return [_row(row) for row in rows]


def active_for_agent(agent_id: str, job_ids: list[str]) -> list[dict]:
    """关联任务不设条数上限;旧 cron 行可能没有正确保存 agent_id。"""
    from ..memory import session_store

    rows = _conn().execute("SELECT * FROM tasks WHERE status IN ('queued','running')").fetchall()
    result = []
    for row in rows:
        task = _row(row)
        binding = session_store.session_binding(task["session_key"])
        owner = binding.get("agent_id") if binding else task.get("agent_id")
        if owner == agent_id or (not binding and not owner and task.get("job_id") in job_ids):
            result.append(task)
    return result


def list_running() -> list[dict]:
    return [_row(row) for row in _conn().execute("SELECT * FROM tasks WHERE status='running'")]


def latest_goal(source: str) -> dict | None:
    row = _conn().execute(
        "SELECT * FROM tasks WHERE source_session_key=? AND kind='goal' "
        "ORDER BY created_at DESC LIMIT 1", (source,)
    ).fetchone()
    return _row(row) if row else None


def is_inline_goal(row: dict) -> bool:
    return bool(row.get('kind') == 'goal' and row.get('source_session_key')
                and row['source_session_key'] == row.get('session_key'))


def active_inline_goal(key: str) -> dict | None:
    row = _conn().execute(f"SELECT * FROM tasks WHERE session_key=? AND {_INLINE_GOAL_SQL} "
                          "AND status IN ('queued','running') ORDER BY created_at DESC LIMIT 1", (key,)).fetchone()
    return _row(row) if row else None


def goal_state(row: dict) -> dict:
    return json.loads(row.get('goal_state') or '{}')


def bind_goal_reply(row: dict, goal: dict) -> bool:
    c = _conn()
    with c:
        return bool(c.execute(
            "UPDATE tasks SET goal_state=? WHERE id=? AND kind='goal' AND status='running' AND run_version=?",
            (json.dumps(goal), row['id'], row['run_version']),
        ).rowcount)


def finish_goal_segment(row: dict, goal: dict, status: str, result: str, note: str) -> bool:
    """仅原运行者可提交：段结果、预算和队列游标要么一起落库，要么都不写。"""
    c = _conn()
    with c:
        changed = c.execute(
            "UPDATE tasks SET goal_state=?,status=?,progress_note=?,result_summary=?,result_full=?,updated_at=? "
            "WHERE id=? AND kind='goal' AND status='running' AND run_version=?",
            (json.dumps(goal), status, note, note, result, time.time(), row['id'], row['run_version']),
        ).rowcount
    return bool(changed)


def paused_inline_goal(key: str) -> dict | None:
    row = latest_goal(key)
    return row if row and row['status'] == 'paused' and is_inline_goal(row) else None


def recoverable_goal_replies() -> list[dict]:
    return [_row(row) for row in _conn().execute(
        f"SELECT * FROM tasks WHERE {_INLINE_GOAL_SQL} AND status IN ('queued','paused')")]


def resume_paused_goal(row: dict, *, recovered_scope: dict | None = None) -> bool:
    state = goal_state(row)
    if not is_inline_goal(row) or row['status'] != 'paused' or time.time() >= state['deadline']:
        return False
    if recovered_scope:
        if locked := state.get('lark_base'):
            if (not state.get('lark_scope_pending') or state.get('lark_resume_commands')
                    or locked != recovered_scope['lark_base']
                    or state.get('lark_profile') not in (None, recovered_scope['lark_profile'])
                    or (state.get('lark_resolved') or {}).get('base-token') != recovered_scope['lark_resume_base']):
                return False  # 已锁定的表不能在续办时换掉。
        for key in ('lark_base', 'lark_profile', 'lark_resume_base', 'lark_resume_commands', 'lark_resume_identity'):
            state[key] = recovered_scope[key]
        state.pop('lark_scope_pending', None)
        state.pop('lark_scope_receipts', None)
        state.pop('lark_scope_links', None)
    elif state.get('lark_scope_pending'):
        return False
    state['waiting'] = False
    state['idle'] = state['lark_missed'] = 0
    state['resume_generation'] = int(state.get('resume_generation', 0)) + 1
    state['resumed_at'] = time.time()
    c = _conn()
    with c:
        return bool(c.execute(
            "UPDATE tasks SET goal_state=?,status='queued',progress_note='准备继续',updated_at=? "
            "WHERE id=? AND status='paused' AND run_version=? AND updated_at=?",
            (json.dumps(state), time.time(), row['id'], row['run_version'], row['updated_at']),
        ).rowcount)


def cancel_waiting_goal(row: dict) -> bool:
    state = goal_state(row)
    if row['kind'] != 'goal' or row['status'] not in ('failed', 'paused') or not state.get('waiting'):
        return False
    state['waiting'] = False
    c = _conn()
    with c:
        return bool(c.execute(
            "UPDATE tasks SET goal_state=?, status='cancelled', result_summary='已取消', "
            "progress_note='已取消', updated_at=? WHERE id=? AND status=? AND run_version=?",
            (json.dumps(state), time.time(), row['id'], row['status'], row['run_version']),
        ).rowcount)


def list_queued() -> list[dict]:
    rows = _conn().execute(
        "SELECT * FROM tasks WHERE status='queued' "
        "ORDER BY CASE WHEN kind='goal' THEN updated_at ELSE created_at END ASC"
    ).fetchall()
    return [_row(r) for r in rows]


def count_running() -> int:
    row = _conn().execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE status='running'"
    ).fetchone()
    return int(row["n"])


def set_status(task_id: str, status: str, progress_note: str | None = None) -> bool:
    """按状态机校验后迁移;非法迁移(如终态再迁移)返回 False,不改库。"""
    cur = get(task_id)
    if cur is None:
        return False
    if status not in _ALLOWED_TRANSITIONS.get(cur["status"], frozenset()):
        return False
    c = _conn()
    if progress_note is None:
        changed = c.execute(
            "UPDATE tasks SET status=?, updated_at=?, run_version=run_version+? WHERE id=? AND status=? AND run_version=?",
            (status, time.time(), int(status == "running"), task_id, cur["status"], cur["run_version"]),
        ).rowcount
    else:
        changed = c.execute(
            "UPDATE tasks SET status=?, progress_note=?, updated_at=?, run_version=run_version+? WHERE id=? AND status=? AND run_version=?",
            (status, progress_note, time.time(), int(status == "running"), task_id, cur["status"], cur["run_version"]),
        ).rowcount
    c.commit()
    return bool(changed)


def set_progress(task_id: str, note: str) -> None:
    """只更新 progress_note(不涉及状态迁移)。终态任务跳过不写——已结束的任务
    不该再有"进展",而且失败原因(如"服务重启,任务中断")就存在 progress_note 里,
    被迟到的进度更新覆盖掉会销毁排障线索(2026-07-12 事故教训)。"""
    c = _conn()
    c.execute(
        "UPDATE tasks SET progress_note=?, updated_at=? WHERE id=? "
        "AND status NOT IN ('done','failed','cancelled')",
        (note, time.time(), task_id),
    )
    c.commit()


def set_run_metrics(task_id: str, tokens: int, duration: float, tool_calls: int) -> None:
    """记下最近一轮的新鲜 token / 耗时(秒)/ 顶层工具调用次数。在 finish 前写,
    终态处理器(record_run)读 tasks.get 时就能拿到。"""
    c = _conn()
    c.execute(
        "UPDATE tasks SET last_tokens=?, last_duration=?, last_tool_calls=? WHERE id=?",
        (int(tokens), round(float(duration), 1), int(tool_calls), task_id),
    )
    c.commit()


def set_run_model(task_id: str, model: str) -> None:
    """记下任务最近一轮实际执行的模型，供回执如实报告；网页端事后改会话模型不影响它。"""
    c = _conn()
    c.execute("UPDATE tasks SET model=? WHERE id=?", (model or "", task_id))
    c.commit()


def finish(task_id: str, status: str, result_full: str, result_summary: str) -> bool:
    """写终态 + 完整结果 + 摘要。status 必须是 done/failed/cancelled 之一。"""
    if status not in TERMINAL_STATUSES:
        return False
    cur = get(task_id)
    if cur is None or status not in _ALLOWED_TRANSITIONS.get(cur["status"], frozenset()):
        return False
    if cur['kind'] == 'goal' and status == 'done':
        return False  # 持续目标只能由段末验收事务标记成功。
    c = _conn()
    c.execute(
        "UPDATE tasks SET status=?, result_full=?, result_summary=?, updated_at=? WHERE id=?",
        (status, result_full, result_summary, time.time(), task_id),
    )
    c.commit()
    return True


def snapshot_for_prompt(done_limit: int = 5, done_window_sec: int = 86400, origin: str | None = None) -> str:
    """把任务板此刻的真实状态压成几行人话,每轮注入语音会话的指令块(见 voice/prompts.py)。

    origin='voice' 时只给语音看它自己派发的任务(2026-07-29:任务板现在也装着
    cron/chat 触发的任务,语音不该替用户口头汇报"你刚在网页上让我开的那个调研"
    这类它没有上下文的任务)。

    2026-07-10 真机事故:任务 19:22:54 就完成了,19:23 模型还嘴硬"那个任务还在跑"
    ——它没调 voice_query_session,纯靠印象猜。模型的临场判断靠不住,就把事实每轮
    塞到它眼前:进行中/排队的全列,24 小时内结束的带摘要列出来。

    2026-08-04:done 窗口从 30 分钟放宽到 24h,且每行带 session_id——续接决策
    (voice/prompts.py 规则8)需要"任务做完隔了一阵又说接着做"时快照里还能看到
    原任务,并能直接拿 id 调 voice_continue_session,不用再绕 voice_list_sessions。
    """
    rows = list_recent(20, origin=origin)
    now = time.time()
    active = [r for r in rows if r["status"] in ("queued", "running")]
    recent_done = [
        r for r in rows
        if r["status"] in TERMINAL_STATUSES and now - r["updated_at"] <= done_window_sec
    ][:done_limit]
    if not active and not recent_done:
        return "(任务板是空的:没有在跑的任务,最近半小时也没有刚结束的任务)"
    lines: list[str] = []
    for r in active:
        if r["status"] == "queued":
            lines.append(f"-「{r['title']}」(session_id={r['id']})排队中,还没开始跑")
        else:
            mins = int((now - r["created_at"]) // 60)
            note = r["progress_note"] or "刚启动"
            lines.append(f"-「{r['title']}」(session_id={r['id']})进行中,已跑约 {mins} 分钟,最新动作:{note}")
    for r in recent_done:
        summary = r["result_summary"] or r["progress_note"] or "(没有摘要)"
        lines.append(f"-「{r['title']}」(session_id={r['id']}){status_word(r['status'])}:{summary}")
    return "\n".join(lines)


def mark_orphans_failed(exclude_ids: set[str] | frozenset[str] = frozenset()) -> list[dict]:
    """serve 重启后调用一次:把残留的 queued/running 任务标记失败(不续跑)。

    queued 一并处理,而不只是 running——本进程的执行器队列在内存里,重启后
    queued 任务永远不会被捡起,放着不管会变成"永远排队中"的僵尸记录。
    exclude_ids:本进程正在跑的任务 id,一律跳过——"孤儿"的定义是没有执行器
    在管的任务,活任务绝不能标死(2026-07-12 "假失败"事故的防线之一)。
    返回受影响的任务(供 task_runner 逐个走通知分发)。
    """
    c = _conn()
    rows = c.execute(
        "SELECT * FROM tasks WHERE status IN ('queued','running')"
    ).fetchall()
    orphans = [_row(r) for r in rows if r["id"] not in exclude_ids
               and not (r["kind"] == "goal" and r["status"] == "queued")]
    if orphans:
        now = time.time()
        c.executemany(
            "UPDATE tasks SET status='failed', progress_note=?, updated_at=? WHERE id=?",
            [("服务重启,任务中断", now, o["id"]) for o in orphans],
        )
        c.commit()
    return orphans


# ── 无人值守后台任务的每日 token 用量(每日总量上限用,见 task_runner._token_budget)──
def _today() -> str:
    return time.strftime("%Y-%m-%d")


def add_daily_usage(tokens: int) -> None:
    if tokens <= 0:
        return
    c = _conn()
    c.execute(
        "INSERT INTO bg_usage_daily(day, tokens) VALUES(?,?) "
        "ON CONFLICT(day) DO UPDATE SET tokens=tokens+excluded.tokens",
        (_today(), int(tokens)),
    )
    c.commit()


def reconcile_research_usage(task_id: str, total_tokens: int) -> int:
    """研究累计检查点与每日账本原子对账，重复回调/恢复只补差额。

    检查点只有累计用量、没有逐日明细：无法确定日期的未记账差额保守归本次对账日。
    已入账的旧日用量不会搬到今天，普通任务仍使用 add_daily_usage。
    """
    connection, day = _conn(), _today()
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT tokens FROM bg_research_usage WHERE task_id=?", (task_id,),
        ).fetchone()
        accounted = int(row[0]) if row else 0
        delta = max(0, int(total_tokens) - accounted)
        if not delta:
            return 0
        connection.execute(
            "INSERT INTO bg_usage_daily(day,tokens) VALUES(?,?) "
            "ON CONFLICT(day) DO UPDATE SET tokens=tokens+excluded.tokens", (day, delta),
        )
        connection.execute(
            "INSERT INTO bg_research_usage(task_id,tokens,accounted_day) VALUES(?,?,?) "
            "ON CONFLICT(task_id) DO UPDATE SET tokens=excluded.tokens, accounted_day=excluded.accounted_day",
            (task_id, int(total_tokens), day),
        )
    return delta


def daily_usage(day: str | None = None) -> int:
    row = _conn().execute(
        "SELECT tokens FROM bg_usage_daily WHERE day=?", (day or _today(),)
    ).fetchone()
    return int(row[0]) if row else 0
