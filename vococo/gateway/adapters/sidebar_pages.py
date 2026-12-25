"""侧栏分页：先在私有只读连接上选键，再仅为当前页补详情；旧全量接口不受影响。"""
from __future__ import annotations

import hashlib
import json
import math

from aiohttp import web

from ... import config
from ...core import tasks
from ...memory import _db, agents, projects, session_store


PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


def add_search_flags(items):
    """页外搜索命中可能是唯一的菜单数据源，按命中的键批读标志。"""
    if not items:
        return
    flags = {key: (bool(pinned), bool(unread)) for key, pinned, unread in _db.conn().execute(
        "SELECT session_key,pinned,pending_review FROM session_meta WHERE session_key IN ("
        + ",".join("?" for _ in items) + ")", [r["key"] for r in items],
    )}
    for row in items:
        row["pinned"], row["pending_review"] = flags.get(row["key"], (False, False))


def read_page(query, *, voice, cron_keys, live, metadata):
    try:
        limit = int(query.get("limit", PAGE_SIZE))
        if not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError
        cursor = json.loads(query["cursor"]) if "cursor" in query else None
        if "cursor" in query and not (isinstance(cursor, list) and len(cursor) == 2
                and type(cursor[0]) in (int, float) and math.isfinite(cursor[0])
                and isinstance(cursor[1], str) and 0 < len(cursor[1]) <= 512):
            raise ValueError
        scope = query.get("scope", "all")
        if scope not in {"all", "pinned", "recent", "agent"} or (scope == "agent" and not query.get("agent_id")):
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise web.HTTPBadRequest(text="无效的侧栏分页参数") from None

    db = _db.conn()
    # 两个库都只读。只选任务身份和状态，不带 prompt/result_full；内联研究不占用来源会话的身份。
    db.execute("ATTACH DATABASE ? AS bg", (tasks._db_path().resolve().as_uri() + "?mode=ro",))
    phashes = agents._agents_by_project_hash()
    mains = {config.SESSION_KEY: "general"}
    visible = {"general"}
    for p in projects.list_projects():
        aid = phashes.get(p["hash"], p["hash"])
        meta = agents._read_meta(aid)
        if not agents.is_current_project(meta, p["hash"]) or (
                not meta.get("name") and not (agents.home(aid) / "AGENT.md").is_file()):
            continue
        visible.add(aid)
        main = meta.get("main_conv") or f"p{p['hash']}:main"
        mains[config.resolve_session_key("web", main)] = aid

    def owner(key, bound, task_owner):
        aid = mains.get(key) or bound or task_owner
        if not aid and key.startswith("web:") and (phash := config.project_hash_from_key(key)):
            aid = phashes.get(phash, phash)
        return aid if aid in visible else "general"

    db.create_function("owner", 3, owner)
    db.create_function("is_main", 1, lambda k: k in mains)
    db.create_function("is_cron", 1, lambda k: k in cron_keys)
    db.create_function("is_live", 1, lambda k: k in live)
    # 历史轮次只取索引上的会话键；排序时间只探测每个会话最近一轮，不做全文/用量聚合。
    # 没有轮次的绑定会话用稳定的创建时间，避免第二页的游标随当前时间漂移。
    prefix = "session_key GLOB 'session:*' OR " + ("session_key GLOB 'task:*'" if voice else "session_key GLOB 'web:*'")
    eligibility = ("(b.id IS NOT NULL OR k.session_key GLOB 'task:*') AND coalesce(b.origin,'')!='cron'"
                   " AND coalesce(b.job_id,'')=''" if voice else
                   "b.id IS NULL AND (is_main(k.session_key) OR (coalesce(m.conversation_mode,'task')!='chat'"
                   " AND k.session_key NOT IN ('main','web:main','voice-chat:main')))"
                   " AND (k.session_key=:main OR coalesce(m.title,'')!='' OR EXISTS"
                   " (SELECT 1 FROM turns WHERE session_key=k.session_key))")
    candidates = f"""
        WITH keys AS (
          SELECT DISTINCT session_key FROM turns WHERE {prefix}
          UNION SELECT session_key FROM session_meta WHERE ({prefix}) AND
              (bound_at IS NOT NULL OR coalesce(title,'')!='' OR session_key=:main)
          {'' if voice else 'UNION SELECT :main'}
        )
        SELECT k.session_key AS key, owner(k.session_key,m.agent_id,b.agent_id) AS aid,
          is_main(k.session_key) AS main, coalesce(m.pinned,0) AS pinned,
          coalesce(m.archived,0) AS archived, coalesce(m.pending_review,0) AS pending,
          coalesce(m.last_error,0) AS last_error, coalesce(m.title,b.title,'') AS title,
          (is_live(k.session_key) OR coalesce(b.status,'')='running') AS busy,
          coalesce(b.status,'') AS task_status, b.id AS task_id, b.updated_at AS task_updated_at,
          coalesce((SELECT ts FROM turns WHERE session_key=k.session_key
                    AND id>coalesce(m.watermark_id,0) ORDER BY id DESC LIMIT 1),
                   b.created_at,m.bound_at,0) AS ts
        FROM keys k LEFT JOIN session_meta m ON k.session_key=m.session_key
        LEFT JOIN bg.tasks b ON b.rowid=(SELECT rowid FROM bg.tasks WHERE session_key=k.session_key
            AND NOT (kind='research' AND source_session_key IS NOT NULL)
            AND NOT (kind='goal' AND session_key=COALESCE(source_session_key,''))
            ORDER BY created_at DESC,rowid DESC LIMIT 1)
        WHERE NOT is_cron(k.session_key) AND coalesce(b.relation,'independent')!='child' AND {eligibility}
    """
    # 首屏复用一次窄投影算计数；「更多」只查下一页，不重复物化和传输所有 Agent 的汇总。
    with_summary = query.get("summary") != "0"
    if with_summary:
        db.execute("CREATE TEMP TABLE sidebar AS " + candidates, {"main": config.SESSION_KEY})
    source = "sidebar" if with_summary else f"({candidates})"
    archive = {"active": 0, "archived": 1}.get(query.get("filter"), -1)
    visible_filter = "(:arch=-1 OR archived=:arch)"
    params = {"arch": archive, "main": config.SESSION_KEY, "aid": query.get("agent_id"), "n": limit + 1}
    # 先应用分组/筛选再分页；主入口单独返回，不占任何页的容量。
    scope_where = {"all": "1", "pinned": "pinned", "recent": "NOT pinned",
                   "agent": "aid=:aid AND NOT main AND NOT pinned"}[scope]
    if scope == "recent":
        if query.get("show_main") != "1":
            scope_where += " AND NOT main"
        if query.get("agent_id"):
            scope_where += " AND aid=:aid"
    where = f"key!=:main AND {visible_filter} AND {scope_where}"
    if cursor:
        where += " AND (ts,key)<(:ts,:key)"
        params.update(ts=cursor[0], key=cursor[1])
    keys = db.execute("SELECT key,ts,archived,pending,pinned,task_status,task_updated_at,aid,busy,main,last_error "
                      f"FROM {source} WHERE {where} ORDER BY ts DESC,key DESC LIMIT :n", params).fetchall()
    result = []
    for key, ts, arch, pending, pinned, status, updated, aid, busy, main, error in keys[:limit]:
        row = metadata(session_store.session_summary(key))
        row.update(last_ts=ts, archived=bool(arch), pending_review=bool(pending), pinned=bool(pinned),
                   agent_id=aid, is_agent_main=bool(main), last_error=bool(error),
                   badge_unread=bool(pending and not arch and not busy))
        if status:
            row.update(task_status=status, task_updated_at=updated)
        result.append(row)
    more = len(keys) > limit
    page = {"tasks" if voice else "conversations": result, "filter": query.get("filter", "all"),
            "has_more": more, "next_cursor": json.dumps([keys[limit-1][1], keys[limit-1][0]], separators=(",", ":"))
            if more else None}
    if not with_summary:
        return page
    # 跨页计数独立于当前 filter/scope；只传计数和工作中的键，不传全量未读列表。
    # 「稍后处理」单独统计，供 Agent 可见性使用，不改变原有角标和展开列表。
    summary = {}
    for aid, unread, children, busy_count, pinned_unread in db.execute(
        f"SELECT aid,sum(pending AND NOT archived AND NOT busy AND (NOT pinned OR main)),"
        f"sum(NOT main AND NOT pinned AND {visible_filter}),sum(busy AND (NOT pinned OR main)),"
        "sum(pending AND NOT archived AND NOT busy AND pinned AND NOT main) "
        "FROM sidebar GROUP BY aid", params,
    ):
        summary[aid] = {"unread": unread, "children": children, "working_count": busy_count, "working": [],
                        "pinned_unread": pinned_unread}
    for key, aid, ts, archived, pending, busy, pinned in db.execute(
        "SELECT key,aid,ts,archived,pending,busy,pinned FROM sidebar WHERE main"
    ):
        summary[aid]["main"] = {"conv": "main" if key == config.SESSION_KEY else config.conversation_id_for_key(key),
                                "last_ts": ts, "archived": bool(archived), "pending_review": bool(pending),
                                "pinned": bool(pinned) or key == config.SESSION_KEY,
                                "badge_unread": bool(pending and not archived and not busy)}
    for key, aid, status, tid, updated, archived, pending, pinned in db.execute(
        "SELECT key,aid,task_status,task_id,task_updated_at,archived,pending,pinned AND NOT main FROM sidebar "
        "WHERE busy ORDER BY ts DESC,key DESC"
    ):
        item = {"conv": "main" if key == config.SESSION_KEY else config.conversation_id_for_key(key),
                "archived": bool(archived), "pending_review": bool(pending), "pinned": bool(pinned)}
        if status:
            item.update(task_status=status, task_id=tid, task_updated_at=updated)
        if len(summary[aid]["working"]) < PAGE_SIZE:
            summary[aid]["working"].append(item)
        else:
            # 超过展示上限也要能逐个核销终态，只传判定工作状态所需的身份/版本。
            summary[aid].setdefault("working_extra", []).append([item["conv"], tid, updated, status, archived, pending, pinned])
    # 各分组只校验通用第一页之后的窄投影。同条数的换位、归属/标题变化也会使游标链失效。
    tails = {}
    if more and scope == "all" and not cursor:
        boundary_ts, boundary_key = keys[limit-1][1], keys[limit-1][0]
        for aid, main, pin, signature in db.execute(
            "SELECT aid,main,pinned,json_array(key,ts,aid,main,pinned,archived,pending,last_error,title,"
            "busy,task_status,task_id) FROM sidebar "
            f"WHERE {where} AND (ts,key)<(:boundary_ts,:boundary_key) ORDER BY ts DESC,key DESC",
            {**params, "boundary_ts": boundary_ts, "boundary_key": boundary_key},
        ):
            groups = ["pinned"] if pin else ["recent_main"]
            if not (pin or main):
                groups.extend(("recent", f"agent:{aid}"))
            # 纯进度会改变任务更新时间但不改变侧栏状态或排序，无须重拉旧页。
            data = signature.encode() + b"\n"
            for group in groups:
                if group not in tails:
                    tails[group] = hashlib.blake2s(digest_size=12)
                tails[group].update(data)
    pinned, recent, recent_main = db.execute(
        f"SELECT count(*) FILTER (WHERE pinned),count(*) FILTER (WHERE NOT pinned AND NOT main),"
        f"count(*) FILTER (WHERE NOT pinned) FROM sidebar WHERE key!=:main AND {visible_filter}", params,
    ).fetchone()
    return {**page, "agent_summary": summary, "tail_versions": {k: v.hexdigest() for k, v in tails.items()},
            "totals": {"pinned": pinned, "recent": recent, "recent_main": recent_main}}
