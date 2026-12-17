"""memory 包内部共享的 SQLite 连接单例 + schema。

不对外(包外)暴露 —— 只给 session_store.py / images.py / projects.py / worktrees.py /
prefs.py / search.py 这几个同包兄弟模块用,它们共享同一个 state.db 文件/同一条连接
(而不是各开各的连接)。2026-07-23 从 session_store.py 拆出:原先 45 个函数、6 个不
相关关注点全挤在一个文件里,只共享这一份 _conn()/_DB——现在关注点各自成文件,
这份连接单例本身也单独成一个 seam,兄弟模块经 conn() 取用,不用互相挖对方的私有属性。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar

from .. import config

_DB: sqlite3.Connection | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY,
  session_key TEXT NOT NULL,
  ts REAL NOT NULL,
  user_text TEXT NOT NULL,
  assistant_text TEXT NOT NULL,
  draft_text TEXT NOT NULL DEFAULT '',
  in_progress INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_key, id);
CREATE TABLE IF NOT EXISTS free_operations(
  id TEXT PRIMARY KEY, session_key TEXT NOT NULL, turn_id INTEGER NOT NULL, execution_id TEXT NOT NULL,
  tool TEXT NOT NULL, kind TEXT NOT NULL, intent_digest TEXT NOT NULL, target_digest TEXT, target_version TEXT,
  replay_digest TEXT, approval_digest TEXT, state TEXT NOT NULL, approved_at REAL, started_at REAL,
  evidence TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_free_operations_session ON free_operations(session_key, execution_id);
CREATE TABLE IF NOT EXISTS agy_turn_usage(
  turn_id INTEGER UNIQUE,
  session_key TEXT,
  ts REAL NOT NULL,
  model TEXT NOT NULL,
  in_tok INTEGER,
  out_tok INTEGER,
  total_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_agy_usage_ts ON agy_turn_usage(ts);
-- 删除会话后仅保留模型总账，去掉聊天与轮次标识。
CREATE TRIGGER IF NOT EXISTS detach_agy_turn_usage AFTER DELETE ON turns
BEGIN
  UPDATE agy_turn_usage SET turn_id=NULL, session_key=NULL WHERE turn_id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS artifacts(
  id TEXT PRIMARY KEY,
  session_key TEXT NOT NULL,
  turn_id INTEGER NOT NULL,
  filename TEXT NOT NULL,
  title TEXT NOT NULL,
  size INTEGER NOT NULL,
  content BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_turn ON artifacts(session_key, turn_id);
CREATE TRIGGER IF NOT EXISTS delete_turn_artifacts AFTER DELETE ON turns
BEGIN
  DELETE FROM artifacts WHERE turn_id=OLD.id AND session_key=OLD.session_key;
END;
CREATE TABLE IF NOT EXISTS deleted_web_sessions(
  session_key TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS session_archive_times(
  session_key TEXT PRIMARY KEY,
  archived_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS session_meta(
  session_key TEXT PRIMARY KEY,
  watermark_id INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS session_repositories(
  session_key TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  source TEXT NOT NULL,
  authorization TEXT NOT NULL CHECK(authorization IN ('full', 'approved')),
  PRIMARY KEY(session_key, agent_id, source)
);
CREATE TRIGGER IF NOT EXISTS delete_session_repositories AFTER DELETE ON session_meta
BEGIN
  DELETE FROM session_repositories WHERE session_key=OLD.session_key;
END;
CREATE TABLE IF NOT EXISTS projects(
  hash TEXT PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  last_used REAL NOT NULL DEFAULT 0,
  hidden INTEGER NOT NULL DEFAULT 0,
  sort_order REAL,
  pinned INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS user_prefs(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workbench_projects(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  sort_order REAL NOT NULL DEFAULT 0,
  archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS workbench_tasks(
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  title TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'todo',
  date TEXT,
  month TEXT,
  week TEXT,
  images TEXT NOT NULL DEFAULT '[]',
  sort_order REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  deleted_at REAL,
  completed_at REAL,
  rolled TEXT
);
CREATE INDEX IF NOT EXISTS idx_wb_tasks_project ON workbench_tasks(project_id);
CREATE TABLE IF NOT EXISTS approval_rules(
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  scope TEXT NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  last_used_at REAL,
  hits INTEGER NOT NULL DEFAULT 0,
  UNIQUE(kind, scope)
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY,
  ts REAL NOT NULL,
  session_key TEXT NOT NULL DEFAULT '',
  tool TEXT NOT NULL DEFAULT '',
  tier TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  decision TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
CREATE TABLE IF NOT EXISTS missed_approvals(
  id TEXT PRIMARY KEY,
  ts REAL NOT NULL,
  session_key TEXT NOT NULL,
  tool TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  rule_kind TEXT,
  rule_scope TEXT,
  rule_label TEXT,
  status TEXT NOT NULL DEFAULT 'pending'
);
"""


_READ_DB: ContextVar[sqlite3.Connection | None] = ContextVar("state_read_db", default=None)


@contextmanager
def read_connection():
    """侧栏线程独占只读连接，避免与主线程写入共享事务或游标状态。"""
    connection = sqlite3.connect((config.DATA_DIR / "state.db").resolve().as_uri() + "?mode=ro", uri=True)
    token = _READ_DB.set(connection)
    try:
        yield
    finally:
        _READ_DB.reset(token)
        connection.close()


def conn() -> sqlite3.Connection:
    if (reader := _READ_DB.get()) is not None:
        return reader
    global _DB
    if _DB is None:
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _DB = sqlite3.connect(
            str(config.DATA_DIR / "state.db"), check_same_thread=False
        )
        _DB.execute("PRAGMA journal_mode=WAL")
        _DB.executescript(_SCHEMA)
        operation_cols = {r[1] for r in _DB.execute("PRAGMA table_info(free_operations)")}
        if "expected_file_digest" not in operation_cols:
            _DB.execute("ALTER TABLE free_operations ADD COLUMN expected_file_digest TEXT")
        turn_cols = {r[1] for r in _DB.execute("PRAGMA table_info(turns)")}
        if "source_access" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN source_access TEXT")
        if "repository_access" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN repository_access TEXT")
        if "retry_model" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN retry_model TEXT")
        if "restart_recovery" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN restart_recovery INTEGER NOT NULL DEFAULT 0")
        if "failed" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN failed INTEGER NOT NULL DEFAULT 0")
        if "replay_excluded" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN replay_excluded INTEGER NOT NULL DEFAULT 0")
        if "free_file_replay" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN free_file_replay TEXT")
        if "free_attachment_result" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN free_attachment_result TEXT")
        for col in ("free_execution_id", "free_checkpoint", "restart_route", "restart_receipts"):
            if col not in turn_cols:
                _DB.execute(f"ALTER TABLE turns ADD COLUMN {col} TEXT")
        if "outbox_id" not in turn_cols:
            _DB.execute("ALTER TABLE turns ADD COLUMN outbox_id INTEGER")
        for col in ("outbox_attempt", "outbox_cancelled"):
            if col not in turn_cols:
                _DB.execute(f"ALTER TABLE turns ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        _DB.execute("CREATE UNIQUE INDEX IF NOT EXISTS turns_outbox_attempt "
                    "ON turns(session_key,outbox_id,outbox_attempt) WHERE outbox_id IS NOT NULL")
        if "conversation_mode" not in {r[1] for r in _DB.execute("PRAGMA table_info(session_meta)")}:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN conversation_mode TEXT DEFAULT 'task'")
            _DB.execute("UPDATE session_meta SET conversation_mode='chat' WHERE session_key IN ('main','web:main','voice-chat:main')")
        # 迁移:session_meta 增列(老库平滑升级)
        cols = {r[1] for r in _DB.execute("PRAGMA table_info(session_meta)")}
        for col, kind in (("agent_id", "TEXT"), ("project_hash", "TEXT"), ("bound_at", "REAL"),
                          ("agy_native_session", "TEXT"), ("codex_native_session", "TEXT"),
                          ("engine_context", "TEXT"), ("chat_engine", "TEXT")):
            if col not in cols:
                _DB.execute(f"ALTER TABLE session_meta ADD COLUMN {col} {kind}")
        if "title" not in cols:  # Web 会话列表用
            _DB.execute("ALTER TABLE session_meta ADD COLUMN title TEXT")
        # token 计量:ctx=当前上下文占用,total=累计消耗,window=模型窗口,
        # last_*=最近一轮明细(展开面板用),model=实际模型
        for col in (
            "ctx_tokens",
            "total_tokens",
            "ctx_window",
            "ctx_cli_window",
            "ctx_compact_threshold",
            "last_in",
            "last_cache",
            "last_out",
            # cache_read_total/input_fresh_total=全会话累计(跟 total_tokens 一样只加不减,
            # /new /clear 才清零),供算「会话累计缓存命中率」= cache_read_total /
            # (cache_read_total+input_fresh_total)。last_cache/last_in 只是最近一轮快照,
            # 换模型/多轮之后就丢了历史,算不出全会话口径。
            "cache_read_total",
            "input_fresh_total",
        ):
            if col not in cols:
                _DB.execute(
                    f"ALTER TABLE session_meta ADD COLUMN {col} INTEGER DEFAULT 0"
                )
        if "model" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN model TEXT")
        # chosen_model=用户为该会话选定、下一轮要用的模型(与 model「实际跑过的带日期 id」分开)
        if "chosen_model" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN chosen_model TEXT")
        if "model_preferences" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN model_preferences TEXT")
        # sdk_session_id=SDK(claude CLI)自己维护的会话 id。存下它,下一轮用 resume=<id>
        # 让 SDK 从它自己的 transcript 重放【真·多轮历史】,而不是我们把历史拼成一坨文本喂进去
        # (后者会让模型误判自己"记不住/被压缩")。NULL=还没有,起新会话。
        if "sdk_session_id" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN sdk_session_id TEXT")
        if "checklist_json" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN checklist_json TEXT")
        if "archived" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN archived INTEGER DEFAULT 0")
        # 历史归档没有可靠时间，只从升级后首次看到开始计算观察期。
        _DB.execute("INSERT OR IGNORE INTO session_archive_times(session_key, archived_at) "
                    "SELECT session_key, CAST(strftime('%s','now') AS REAL) FROM session_meta WHERE archived=1")
        # worktree_path=该会话独占的 git worktree 目录(每会话一分支的物理隔离);
        # NULL=没有独立 worktree,回退项目根/进程默认目录。
        if "worktree_path" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN worktree_path TEXT")
        # pending_review=1 表示该会话已有新完成内容但用户还没打开看过;打开会话后清零。
        if "pending_review" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN pending_review INTEGER DEFAULT 0")
        # pinned: 侧边栏「置顶」分组标记(0=不置顶,1=置顶);老库默认 0。
        if "pinned" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN pinned INTEGER DEFAULT 0")
        # last_error=1 表示该会话最近一轮以报错收尾(限流/超时/模型层错误等)。
        # 语音端 voice_list_sessions(origin=web) 靠它筛出"卡住等续聊"的网页会话,不用去猜
        # 最后一条回复文本是不是错误提示。
        if "last_error" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN last_error INTEGER DEFAULT 0")
        # 外部 MCP 只能按会话临时启用，绝不再改全局设置；自动命中的短时续接状态也存这里。
        if "external_mcp_names" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN external_mcp_names TEXT")
        if "external_mcp_revision" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN external_mcp_revision INTEGER NOT NULL DEFAULT 0")
        # 即使关闭后立即重新挂载，也不能恢复已失效的在途外部写入批准。
        _DB.execute("""CREATE TRIGGER IF NOT EXISTS external_mcp_revision_changed
            AFTER UPDATE OF external_mcp_names ON session_meta
            WHEN COALESCE(OLD.external_mcp_names, '[]') != COALESCE(NEW.external_mcp_names, '[]')
            BEGIN UPDATE session_meta SET external_mcp_revision=OLD.external_mcp_revision+1
                  WHERE session_key=NEW.session_key; END""")
        if "auto_external_mcp_names" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN auto_external_mcp_names TEXT")
        if "auto_external_mcp_at" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN auto_external_mcp_at REAL")
        # 会话级权限覆盖(见 core/permissions.py):perm_mode 空=跟随 Agent,standard/full=覆盖;
        # perm_until=完全访问到期时间戳,0=本会话一直有效。
        if "perm_mode" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN perm_mode TEXT")
        if "perm_until" not in cols:
            _DB.execute("ALTER TABLE session_meta ADD COLUMN perm_until REAL DEFAULT 0")
        # 迁移:turns 增 events 列 —— 该轮的过程时间线(文字段+工具调用)JSON,
        # 供前端刷新后完整重建"工具卡与文字交错"的画面;老行为 NULL(只有纯文本)。
        tcols = {r[1] for r in _DB.execute("PRAGMA table_info(turns)")}
        if "in_progress" not in tcols:
            with _DB:
                _DB.execute("ALTER TABLE turns ADD COLUMN in_progress INTEGER NOT NULL DEFAULT 0")
                # 老进程没有显式状态：沿用原来的空正文判断，让重启恢复流程收尾。
                _DB.execute("UPDATE turns SET in_progress=1 WHERE assistant_text=''")
        if "events" not in tcols:
            _DB.execute("ALTER TABLE turns ADD COLUMN events TEXT")
        # draft_text: 流式进行中把"当前已输出的正文"节流写进该列;
        # 前端刷新后 /history 能拿到部分内容兜底,避免"刷新时进行中的回复一片空白"。
        # 轮末 finish_turn 把 assistant_text 写全并清空 draft(最终版都在 assistant_text)。
        if "draft_text" not in tcols:
            _DB.execute("ALTER TABLE turns ADD COLUMN draft_text TEXT NOT NULL DEFAULT ''")
        # images: 该轮用户发的图片文件名 JSON 列表(图片本体落盘在 config.IMAGES_DIR,
        # 这里只存文件名)。刷新后 /history 带出文件名 → 前端用 /image?name= 取回显示。
        if "images" not in tcols:
            _DB.execute("ALTER TABLE turns ADD COLUMN images TEXT")
        # audios: 该轮用户发的音频,JSON 列表 [{"file":落盘名,"filename":原始文件名,"text":转写文字}]。
        # 音频本体落盘在 config.AUDIO_DIR;转写文字随行一起存,不用每次刷新重新转写。
        if "audios" not in tcols:
            _DB.execute("ALTER TABLE turns ADD COLUMN audios TEXT")
        # files: 该轮用户发的通用附件元数据(JSON 列表),只存文件名和 MIME 类型,
        # 正文只在当前轮喂给模型;刷新后仍需把文件名还原到用户气泡。
        if "files" not in tcols:
            _DB.execute("ALTER TABLE turns ADD COLUMN files TEXT")
        # videos: 该轮的视频,JSON 列表 [{"file":落盘名,"filename":原始文件名,"media_type":MIME}]。
        # 本体落盘在 config.VIDEOS_DIR;视频没有多模态 block 可用,模型侧只拿到路径
        # (见 memory/videos.py),这一列纯粹是为了刷新后历史气泡里还能播。
        if "videos" not in tcols:
            _DB.execute("ALTER TABLE turns ADD COLUMN videos TEXT")
        # HTML 是有界静态快照，不提供文件路径路由；随回合复制/删除。
        if "html_previews" not in tcols:
            _DB.execute("ALTER TABLE turns ADD COLUMN html_previews TEXT")
        # sort_order: 侧边栏项目分组的手动拖拽顺序(升序);老库里全是 NULL,
        # 用 -last_used 补一次初值,让升级后的默认顺序等价于原来的"最近使用在前"。
        pcols = {r[1] for r in _DB.execute("PRAGMA table_info(projects)")}
        if "sort_order" not in pcols:
            _DB.execute("ALTER TABLE projects ADD COLUMN sort_order REAL")
            _DB.execute("UPDATE projects SET sort_order = -last_used WHERE sort_order IS NULL")
        # pinned: 侧边栏「置顶」分组标记,老库默认 0(不置顶)。
        if "pinned" not in pcols:
            _DB.execute("ALTER TABLE projects ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0")
        # 2026-07-29 统一后台任务引擎:voice-task:/cron-task: 两个各自为政的前缀合并
        # 成中性的 task:(见 core/tasks.py 模块头说明)。老库里这两个前缀的历史会话
        # 原地改名,不然改名上线那一刻这些会话就从所有查询里"消失"(代码只认新前缀)
        # ——语音任务/定时任务的完整历史、worktree 绑定(都在 session_meta 这两张表里)
        # 因此保留,用户看不出任何差异。用 REPLACE 把前缀替换成 task:,turns 和
        # session_meta 两张表都要改(query 每次重连都会跑,但改完之后 WHERE 命中 0 行,
        # 代价可忽略,不必再加一个「是否已迁移过」的标记列)。
        # deleted_at: 工作台任务软删除时间戳,NULL=未删除。删除改成"移入回收站"而不是
        # 直接 DELETE,配合 workbench.py 的 list_deleted_tasks/restore_task/purge_task。
        wtcols = {r[1] for r in _DB.execute("PRAGMA table_info(workbench_tasks)")}
        if "deleted_at" not in wtcols:
            _DB.execute("ALTER TABLE workbench_tasks ADD COLUMN deleted_at REAL")
        if "completed_at" not in wtcols:
            _DB.execute("ALTER TABLE workbench_tasks ADD COLUMN completed_at REAL")
        if "parent_id" not in wtcols:
            _DB.execute("ALTER TABLE workbench_tasks ADD COLUMN parent_id TEXT")
        if "assignee" not in wtcols:
            _DB.execute("ALTER TABLE workbench_tasks ADD COLUMN assignee TEXT NOT NULL DEFAULT 'human'")
        if "session_ids" not in wtcols:
            _DB.execute("ALTER TABLE workbench_tasks ADD COLUMN session_ids TEXT NOT NULL DEFAULT '[]'")
        # rolled: 'date'/'week'/'month'/NULL,标记该任务是不是被"过期未完成自动滚到当前
        # 周期"命中过(工作台顶部黄条提醒 + 任务名前小黄点用),点黄条"好"后清空。
        if "rolled" not in wtcols:
            _DB.execute("ALTER TABLE workbench_tasks ADD COLUMN rolled TEXT")
        # 2026-08-21 工作台去掉「来源文档」字段:老库里的 source_ids 列/workbench_sources
        # 表原样删掉,任务本身的其它数据不受影响。
        if "source_ids" in wtcols:
            _DB.execute("ALTER TABLE workbench_tasks DROP COLUMN source_ids")
        _DB.execute("DROP TABLE IF EXISTS workbench_sources")
        for table in ("turns", "session_meta"):
            for old_prefix in ("voice-task:", "cron-task:"):
                _DB.execute(
                    f"UPDATE {table} SET session_key = 'task:' || substr(session_key, ?) "
                    f"WHERE session_key LIKE ?",
                    (len(old_prefix) + 1, old_prefix + "%"),
                )
        _DB.commit()
    return _DB


def reset() -> None:
    """测试专用:关闭并清空连接单例(下次 conn() 重新建连,配合 tmp_path 隔离用例)。"""
    global _DB
    if _DB is not None:
        _DB.close()
        _DB = None
