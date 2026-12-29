"""会话持久化 —— SQLite。

- 按 session_key 隔离(CLI 用 "cli",Web 用 "web:<conv_id>")
- load_recent 取最近 N 轮喂上下文 → 重启不失忆
- search 用 LIKE 子串匹配(中文友好;FTS5 默认分词器切不开中文,个人规模 LIKE 足够)

本文件只管「会话的轮次(turns)+ session_meta」这一个关注点。图片 blob(images.py)、
项目路径哈希(projects.py)、worktree 绑定(worktrees.py)、检索(search.py)、用户偏好
(prefs.py)已拆成同包兄弟模块各自维护——2026-07-23 前这些都挤在本文件里,45 个函数
只共享一份连接单例,现按关注点收口成各自的深模块(连接单例本身也收口进 _db.py)。
下面仍原样 re-export 它们的公开函数,是为了不动全仓库几十处 `session_store.xxx(...)`
调用点(此次拆分只重排内部结构,不改对外接口)。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from typing import TYPE_CHECKING, NamedTuple

from . import _db, artifact_retention
from .audio import (  # noqa: F401 (re-export)
    audio_path,
    clone_turn_audio,
    purge_session_audio,
    save_turn_audio,
)
from .files import (  # noqa: F401 (re-export)
    clone_turn_files,
    purge_session_files,
    save_turn_files,
    save_turn_media,
)
from .images import (  # noqa: F401 (re-export)
    AI_IMAGE_PREFIX,
    append_turn_image,
    backfill_thumbs,
    clone_turn_images,
    image_path,
    purge_session_images,
    save_turn_images,
    thumb_path,
)
from .prefs import compare_and_set_pref, get_prefs, set_prefs  # noqa: F401 (re-export)
from .projects import (  # noqa: F401 (re-export)
    hide_project,
    list_projects,
    normalize_project_path,
    path_for_hash,
    project_hash,
    reorder_projects,
    touch_project,
    upsert_project,
)
from .search import search, search_sessions  # noqa: F401 (re-export)
from .videos import (  # noqa: F401 (re-export)
    AI_VIDEO_PREFIX,
    VIDEO_EXTS,
    append_turn_video,
    clone_turn_videos,
    ensure_preview as ensure_video_preview,
    needs_preview as video_needs_preview,
    preview_path as video_preview_path,
    probe_meta as video_probe_meta,
    purge_session_videos,
    save_turn_videos,
    video_path,
)
from .worktrees import (  # noqa: F401 (re-export)
    all_worktree_paths,
    clear_worktree,
    get_worktree,
    set_worktree,
)

if TYPE_CHECKING:  # 仅类型注解;运行时延迟 import,避免 agent↔store 循环导入
    from ..core.agent import Turn


def _conn():
    return _db.conn()


def bind_session(key: str, *, agent_id: str | None = None,
                 project_hash: str | None = None) -> None:
    """首次绑定归属；重复同值幂等，新会话的归属不可修改。"""
    if key.startswith("session:") and not agent_id:
        raise ValueError("新会话必须显式绑定 Agent")
    c = _conn()
    with c:
        c.execute(
            "INSERT INTO session_meta(session_key,agent_id,project_hash,bound_at) VALUES (?,?,?,?) "
            "ON CONFLICT(session_key) DO UPDATE SET agent_id=excluded.agent_id, "
            "project_hash=excluded.project_hash,bound_at=excluded.bound_at "
            "WHERE session_meta.bound_at IS NULL",
            (key, agent_id, project_hash, time.time()),
        )
        existing = session_binding(key)
        if existing != {"agent_id": agent_id, "project_hash": project_hash}:
            raise ValueError("会话已绑定其他归属")


def session_binding(key: str) -> dict:
    """只读持久绑定；尚未绑定（包括历史会话）返回空字典。"""
    row = _conn().execute(
        "SELECT agent_id,project_hash FROM session_meta WHERE session_key=? AND bound_at IS NOT NULL",
        (key,),
    ).fetchone()
    return dict(zip(("agent_id", "project_hash"), row)) if row else {}


def _ownership_fields(key: str) -> dict:
    from .. import config

    binding = session_binding(key)
    if binding:
        return binding
    if key.startswith("session:"):
        return {"agent_id": None, "project_hash": None}
    from . import agents

    return {"agent_id": agents.legacy_owner_id(key),
            "project_hash": config.project_hash_from_key(key)}


def _watermark(c, session_key: str) -> int:
    row = c.execute(
        "SELECT watermark_id FROM session_meta WHERE session_key=?", (session_key,)
    ).fetchone()
    return row[0] if row else 0


def starts_with_user_prompt(session_key: str, prompt: str) -> bool:
    c = _conn()
    row = c.execute("SELECT user_text FROM turns WHERE session_key=? AND id>? ORDER BY id LIMIT 1",
                    (session_key, _watermark(c, session_key))).fetchone()
    return bool(row and row[0] == prompt)


def _loads_list(raw: str | None) -> list:
    """turns 里 images/audios/files 三列都是 JSON 列表;坏数据当空列表,别让整轮炸掉。"""
    try:
        value = json.loads(raw) if raw else []
    except (json.JSONDecodeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _user_image_paths(raw: str | None) -> list[str]:
    """把用户上传图的文件名还原成模型可读取的本机路径。"""
    try:
        names = json.loads(raw) if raw else []
    except (json.JSONDecodeError, ValueError):
        return []
    return [
        str(path) for name in names
        if isinstance(name, str)
        and not name.startswith(AI_IMAGE_PREFIX)
        and (path := image_path(name)) is not None
    ]


def _user_attachment_refs(files: str | None, audios: str | None, videos: str | None,
                          *, turn_id: int | None = None, images: str | None = None) -> list[str]:
    """重建模型上下文时只恢复受控文件引用，不重放附件正文。"""
    import re
    from .. import config

    refs = []
    for kind, raw, directory in (("文件", files, config.FILES_DIR),
                                  ("音频", audios, config.AUDIO_DIR),
                                  ("视频", videos, config.VIDEOS_DIR)):
        for index, entry in enumerate(_loads_list(raw)):
            if not isinstance(entry, dict) or str(entry.get("file", "")).startswith("ai_"):
                continue
            info = {"类型": kind, "文件名": str(entry.get("name") or entry.get("filename") or "")}
            for field, label in (("file", "本机文件"), ("transcript_file", "转写文字稿")):
                name = entry.get(field)
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
                    continue
                path = directory / name
                if path.is_file() and not path.is_symlink():
                    info[label] = str(path)
            if kind == "音频" and "转写文字稿" not in info and turn_id is not None:
                from .audio import restore_transcript
                if transcript := restore_transcript(entry, turn_id, index):
                    info["转写文字稿"] = transcript
            if "本机文件" not in info:
                info["状态"] = "原文件缺失，不能假装已读取"
            refs.append(json.dumps(info, ensure_ascii=False))
    from pathlib import Path
    for original in _user_image_paths(images):
        path = Path(original + ".vision.txt")
        if path.is_file() and not path.is_symlink():
            refs.append(json.dumps({"类型": "图片识别文字", "本机文件": str(path)}, ensure_ascii=False))
    return refs


def latest_turn_id(session_key: str) -> int | None:
    c = _conn()
    return c.execute("SELECT MAX(id) FROM turns WHERE session_key=? AND id>?",
                     (session_key, _watermark(c, session_key))).fetchone()[0]


def latest_user_turn_id(session_key: str) -> int | None:
    """审批依据实际对话轮，不能被外部结果回执挤掉。"""
    c = _conn()
    return c.execute("SELECT MAX(id) FROM turns WHERE session_key=? AND id>? AND user_text!=''",
                     (session_key, _watermark(c, session_key))).fetchone()[0]


def load_recent(session_key: str, limit: int = 40, *, after_id: int = 0) -> list[Turn]:
    """只取当前会话(水位线之后)的最近 N 轮;跳过进行中(assistant_text='')的 turn。"""
    from ..core.agent import Turn  # 延迟 import:打破模块级循环依赖

    c = _conn()
    wm = _watermark(c, session_key)
    rows = c.execute(
        "SELECT id, user_text, assistant_text, images, files, audios, videos FROM turns "
        "WHERE session_key=? AND id>? AND assistant_text!='' ORDER BY id DESC LIMIT ?",
        (session_key, max(wm, after_id), limit),
    ).fetchall()
    return [
        Turn(user=u, assistant=a, image_paths=_user_image_paths(images),
             attachment_refs=_user_attachment_refs(files, audios, videos, turn_id=tid, images=images))
        for tid, u, a, images, files, audios, videos in reversed(rows)
    ]


# 与前端 tool-card.js 的 renderToolCard() 决策保持一致:这几个工具名不看 input 内容,
# 一定会渲出卡片;其余工具只有 input 里带 file_path/path/pattern/query/url 这类"提示字段"
# 才会渲卡。瘦身时算出 hasCard(该不该占位)+ hint(提示字段本身,通常很短),
# 这样空壳阶段就能还原出「这一条要不要显示卡片」,不必等点开才知道。
_ALWAYS_CARD_TOOLS = {"Task", "Agent", "ExitPlanMode", "Write", "Edit", "MultiEdit", "Bash"}
_HINT_KEYS = ("file_path", "path", "pattern", "query", "url")


def _strip_tool_block(blk: dict) -> dict:
    """工具块瘦身成"空壳":砍掉 input/preview/detail(单个工具调用输出可能几KB到几十KB),
    只留渲染占位卡够用的字段。前端点开卡片时靠 load_turn_events 单独按需补全。"""
    name = blk.get("name")
    inp = blk.get("input") or {}
    failed = blk.get("ok", True) is False
    detail = (blk.get("detail") or "").strip()
    hint = ""
    if name == "TodoWrite":
        produced = bool(inp.get("todos"))
    elif name in _ALWAYS_CARD_TOOLS:
        produced = True
    else:
        hint = next((inp.get(k) for k in _HINT_KEYS if inp.get(k)), "")
        produced = bool(hint)
    light: dict = {
        "type": "tool", "name": name, "id": blk.get("id"),
        "ok": blk.get("ok", True), "done": "preview" in blk,
        "hasCard": produced or failed or bool(detail),
    }
    if hint:
        light["hint"] = hint
    if blk.get("subs"):
        light["subs"] = blk["subs"]  # 子代理步骤本就轻(仅 name/ok),原样带上
    return light


def load_checklist(session_key: str, sdk_session_id: str) -> list[dict]:
    """只续接同一 SDK 会话的最新快照，换模型/重开会话不串清单。"""
    row = _conn().execute(
        "SELECT checklist_json FROM session_meta WHERE session_key=?", (session_key,),
    ).fetchone()
    try:
        snapshot = json.loads(row[0]) if row and row[0] else {}
    except (ValueError, TypeError):
        return []
    if not isinstance(snapshot, dict) or snapshot.get("session_id") != sdk_session_id:
        return []
    from ..core.checklist import normalize_items
    return normalize_items(snapshot.get("items", []))


def flush_events(session_key: str, turn_id: int, events: list) -> None:
    """清单确认后立即存检查点，进程中断也不依赖内存事件流恢复。"""
    c = _conn()
    cursor = c.execute(
        "UPDATE turns SET events=? WHERE session_key=? AND id=? AND in_progress=1",
        (json.dumps(events, ensure_ascii=False), session_key, turn_id),
    )
    snapshots = [block for block in events if block.get("type") == "checklist"]
    if cursor.rowcount and snapshots:
        # 重新生成会删除 turn，但 SDK 内部任务不会随之删除。
        c.execute(
            "INSERT INTO session_meta(session_key, checklist_json) VALUES (?,?) "
            "ON CONFLICT(session_key) DO UPDATE SET checklist_json=excluded.checklist_json",
            (session_key, json.dumps(snapshots[-1], ensure_ascii=False)),
        )
    c.commit()


def _strip_events(events: list) -> list:
    return [_strip_tool_block(b) if b.get("type") == "tool" else b for b in events]


def load_history(
    session_key: str,
    limit: int = 40,
    *,
    full_events: bool = False,
    before_id: int | None = None,
) -> list[dict]:
    """历史展示用:含进行中 turn,pending=True 标注;events 是该轮过程时间线。

    pending 轮有 draft_text 时一并返回 —— 前端刷新后可用部分内容起底重建气泡,
    避免「刷新时进行中的回复一片空白」;SSE 恢复后同 seg 全文覆盖无缝续上。

    ``before_id`` 不为空时只取它之前的更早轮次,供 Web 端滚到顶部继续加载历史。

    full_events=False(默认)时,tool 块的 input/preview/detail 会被砍掉只留空壳
    ——这几个字段是单轮体积的大头(工具调用多的一轮能到几十KB),前端只在用户
    点开某个工具卡片时才用 load_turn_events(turn_id) 单独按需取那一轮的完整版。
    """
    c = _conn()
    wm = _watermark(c, session_key)
    where = "WHERE session_key=? AND id>?"
    params: list[object] = [session_key, wm]
    if before_id is not None:
        where += " AND id<?"
        params.append(before_id)
    params.append(limit)
    rows = c.execute(
        "SELECT id, ts, user_text, assistant_text, events, draft_text, images, audios, files, videos, html_previews, in_progress "
        "FROM turns "
        f"{where} ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    out: list[dict] = []
    for tid, ts, u, a, ev, draft, imgs, auds, files, vids, htmls, in_progress in reversed(rows):
        try:
            events = json.loads(ev) if ev else []
        except (json.JSONDecodeError, ValueError):
            events = []
        if events and not full_events:
            events = _strip_events(events)
        entry: dict = {"id": tid, "ts": ts, "user": u, "assistant": a, "pending": bool(in_progress), "events": events}
        if in_progress and draft:
            entry["draft"] = draft
        # 图片:库里存文件名,给前端换成取图 URL(前端 <img src> 直接用)
        try:
            names = json.loads(imgs) if imgs else []
        except (json.JSONDecodeError, ValueError):
            names = []
        # AI 主动发的图("ai_"前缀)贴回 AI 气泡,用户上传图贴回用户气泡——
        # 混在一条 images 里的话,前端要么两边都不认(见 buildTurnBlock 只读
        # user 气泡的 images),要么误把 AI 发的图也画到用户自己发的那条气泡上。
        user_names = [n for n in names if not n.startswith(AI_IMAGE_PREFIX)]
        ai_names = [n for n in names if n.startswith(AI_IMAGE_PREFIX)]
        if user_names:
            entry["images"] = ["/image?name=" + n for n in user_names]
        if ai_names:
            entry["ai_images"] = ["/image?name=" + n for n in ai_names]
        # 音频:库里存 [{file,filename,text}],给前端换成取音频 URL + 原始文件名 + 转写文字
        try:
            audio_entries = json.loads(auds) if auds else []
        except (json.JSONDecodeError, ValueError):
            audio_entries = []
        if audio_entries:
            entry["audios"] = [
                {
                    "url": "/audio?name=" + e.get("file", ""),
                    "filename": e.get("filename", ""),
                    "text": e.get("text", ""),
                }
                for e in audio_entries
                if e.get("file")
            ]
        try:
            file_entries = json.loads(files) if files else []
        except (json.JSONDecodeError, ValueError):
            file_entries = []
        if file_entries:
            entry["files"] = [
                {
                    "name": str(e.get("name") or e.get("filename") or ""),
                    "media_type": str(e.get("media_type") or ""),
                }
                for e in file_entries
                if isinstance(e, dict) and (e.get("name") or e.get("filename"))
            ]
        # 视频:库里存 [{file,filename,media_type}],换成取流 URL;同图片那样按
        # "ai_"前缀拆成用户气泡的 videos 和 AI 气泡的 ai_videos
        try:
            video_entries = json.loads(vids) if vids else []
        except (json.JSONDecodeError, ValueError):
            video_entries = []
        user_vids, ai_vids = [], []
        for e in video_entries:
            if not isinstance(e, dict) or not e.get("file"):
                continue
            item = {
                "url": "/video?name=" + e["file"],
                "filename": str(e.get("filename") or ""),
                "media_type": str(e.get("media_type") or ""),
            }
            (ai_vids if e["file"].startswith(AI_VIDEO_PREFIX) else user_vids).append(item)
        if user_vids:
            entry["videos"] = user_vids
        if ai_vids:
            entry["ai_videos"] = ai_vids
        artifacts, previews = _turn_file_cards(session_key, tid, htmls)
        if previews:
            entry["html_previews"] = previews
        if artifacts:
            entry["artifacts"] = artifacts
        out.append(entry)
    return out


def turn_artifacts(session_key: str, turn_id: int | None) -> list:
    rows = _conn().execute(
        f"SELECT {artifact_retention.FIELDS} FROM artifacts a {artifact_retention.JOIN}"
        "JOIN turns t ON t.id=a.turn_id AND t.session_key=a.session_key "
        "WHERE a.session_key=? AND a.turn_id=? ORDER BY a.rowid",
        (session_key, turn_id),
    ).fetchall()
    return [artifact_retention.card(row) for row in rows]


def append_artifact(session_key: str, turn_id: int, filename: str, title: str, content: bytes) -> dict:
    import secrets
    from ..tools.artifacts import MAX_BYTES

    if not 0 < len(content) <= MAX_BYTES:
        raise ValueError("成果不能为空，且单个不能超过 64MB。")
    c = _conn()
    with c:
        active = c.execute("SELECT 1 FROM turns WHERE id=? AND session_key=? AND in_progress=1",
                           (turn_id, session_key)).fetchone()
        if not active:
            raise ValueError("执行回合已结束或不属于当前会话。")
        existing = c.execute(
            f"SELECT {artifact_retention.FIELDS} FROM artifacts a {artifact_retention.JOIN}"
            "WHERE a.session_key=? AND a.turn_id=? AND a.filename=? AND a.content=?",
            (session_key, turn_id, filename, content),
        ).fetchone()
        if existing:
            return artifact_retention.card(existing)
        entries = turn_artifacts(session_key, turn_id)
        if len(entries) >= 10 or sum(e["size"] for e in entries) + len(content) > MAX_BYTES * 2:
            raise ValueError("每轮最多 10 个成果、合计不超过 128MB。")
        entry = artifact_retention.card((secrets.token_urlsafe(32), filename, title, len(content), 0, None, 0))
        c.execute("INSERT INTO artifacts(id,session_key,turn_id,filename,title,size,content) VALUES(?,?,?,?,?,?,?)",
                  (entry["id"], session_key, turn_id, filename, title, len(content), content))
        if entry.get("retention") == "active":
            c.execute("INSERT INTO artifact_retention(artifact_id,delivered_at) VALUES(?,?)",
                      (entry["id"], time.time()))
    return entry


def artifact_content(session_key: str, artifact_id: str) -> tuple | None:
    return _conn().execute(
        "SELECT a.filename, a.content FROM artifacts a " + artifact_retention.JOIN +
        "JOIN turns t ON t.id=a.turn_id AND t.session_key=a.session_key "
        "WHERE a.id=? AND a.session_key=? AND r.expired_at IS NULL", (artifact_id, session_key),
    ).fetchone()


def artifact_availability(session_key: str, artifact_id: str) -> str:
    row = _conn().execute(
        "SELECT r.expired_at FROM artifacts a " + artifact_retention.JOIN +
        "JOIN turns t ON t.id=a.turn_id AND t.session_key=a.session_key "
        "WHERE a.id=? AND a.session_key=?", (artifact_id, session_key),
    ).fetchone()
    return "missing" if row is None else "expired" if row[0] is not None else "available"


def update_artifact_retention(session_key: str, artifact_id: str, action: str) -> dict | None:
    return artifact_retention.set_status(_conn(), session_key, artifact_id, action)


def _render_artifact_previews(rows, legacy: str | None) -> tuple[list, list]:
    from ..tools.html_preview import snapshot_id, validate_source

    cards = []
    previews = _loads_list(legacy)
    by_id = {row["id"]: row for row in previews if isinstance(row, dict) and isinstance(row.get("id"), str)}
    for *metadata, content in rows:
        card = artifact_retention.card(metadata)
        cards.append(card)
        if content is None:
            continue
        try:
            source = validate_source(content)
        except (ValueError, UnicodeError):
            continue
        item_id = snapshot_id(card["filename"], content)
        if item_id in by_id:
            by_id[item_id]["artifact"] = card
        else:
            previews.append({"id": item_id, "html": source, "title": card["title"], "artifact": card})
    return cards, previews


def _turn_file_cards(session_key: str, turn_id: int | None, legacy: str | None) -> tuple[list, list]:
    from ..tools.html_preview import MAX_BYTES

    # 一条查询中同时判断卡片状态和预览内容，避免巡检恰好夹在两次读取之间。
    rows = _conn().execute(
        f"SELECT {artifact_retention.FIELDS}, CASE WHEN r.expired_at IS NULL AND a.size<=? "
        "AND (lower(a.filename) LIKE '%.html' OR lower(a.filename) LIKE '%.htm') THEN a.content END "
        f"FROM artifacts a {artifact_retention.JOIN} JOIN turns t ON t.id=a.turn_id AND t.session_key=a.session_key "
        "WHERE a.session_key=? AND a.turn_id=? ORDER BY a.rowid", (MAX_BYTES, session_key, turn_id),
    ).fetchall()
    return _render_artifact_previews(rows, legacy)


def turn_file_cards(session_key: str, turn_id: int | None) -> tuple[list, list]:
    row = _conn().execute("SELECT html_previews FROM turns WHERE id=? AND session_key=?",
                          (turn_id, session_key)).fetchone()
    return _turn_file_cards(session_key, turn_id, row[0] if row else None)


def turn_html_previews(session_key: str, turn_id: int | None) -> list:
    return turn_file_cards(session_key, turn_id)[1]


def append_html_preview(session_key: str, turn_id: int, entry: dict,
                        filename: str = "preview.html", content: bytes | None = None) -> bool:
    from ..tools.html_preview import validate_source

    data = content if content is not None else entry["html"].encode("utf-8")
    if validate_source(data) != entry["html"]:
        raise ValueError("HTML 快照与原文件不一致。")
    active = _conn().execute(
        "SELECT 1 FROM turns WHERE id=? AND session_key=? AND in_progress=1",
        (turn_id, session_key),
    ).fetchone()
    if not active:
        raise ValueError("执行回合已结束或不属于当前会话。")
    entries = turn_html_previews(session_key, turn_id)
    if any(item["id"] == entry["id"] for item in entries):
        return False
    if len(entries) >= 10:
        raise ValueError("每轮最多展示 10 个 HTML 快照。")
    append_artifact(session_key, turn_id, filename, entry.get("title", ""), data)
    return True


def history_outline(session_key: str, before_id: int, page_size: int = 40) -> list[dict]:
    """只读旧提问的短标题。按原始轮次划页，系统消息和后台结果占位置但不列为提问。"""
    from .agents import SYS_MARKER

    c = _conn()
    rows = c.execute(
        "SELECT id, ts, substr(user_text,1,160), CASE WHEN trim(user_text)='' THEN CASE "
        "WHEN images NOT IN ('','[]') THEN '图片' WHEN audios NOT IN ('','[]') THEN '语音' "
        "WHEN videos NOT IN ('','[]') THEN '视频' WHEN files NOT IN ('','[]') THEN '附件' END END "
        "FROM turns WHERE session_key=? AND id>? AND id<? ORDER BY id DESC",
        (session_key, _watermark(c, session_key), before_id),
    )
    pages = []
    for i, (tid, ts, text, media) in enumerate(rows):
        if i % page_size == 0:
            pages.append({"before": before_id, "items": []})
        before_id = tid
        pages[-1]["first"] = tid
        label = " ".join(text.split()) or media
        if label and not text.startswith(SYS_MARKER):
            pages[-1]["items"].append({"id": tid, "ts": ts, "label": label})
    for page in pages:
        page["items"].reverse()
    return pages[::-1]


def has_history_before(session_key: str, before_id: int) -> bool:
    """判断水位线之后、指定轮次之前是否还有更早历史。"""
    c = _conn()
    wm = _watermark(c, session_key)
    row = c.execute(
        "SELECT 1 FROM turns WHERE session_key=? AND id>? AND id<? LIMIT 1",
        (session_key, wm, before_id),
    ).fetchone()
    return row is not None


def load_document_events(session_key: str, limit: int = 10_000) -> list[dict]:
    """只取含文档创建/编辑工具的事件，避免文档列表扫描整段会话正文与无关工具输出。"""
    c = _conn()
    wm = _watermark(c, session_key)
    tool_markers = ("Write", "Edit", "MultiEdit", "NotebookEdit")
    clauses = " OR ".join("events LIKE ?" for _ in tool_markers)
    rows = c.execute(
        "SELECT ts, events FROM turns "
        f"WHERE session_key=? AND id>? AND events IS NOT NULL AND ({clauses}) "
        "ORDER BY id DESC LIMIT ?",
        (session_key, wm, *(f'%\"name\": \"{name}\"%' for name in tool_markers), limit),
    ).fetchall()
    out: list[dict] = []
    for ts, ev in reversed(rows):
        try:
            events = json.loads(ev)
        except (json.JSONDecodeError, ValueError):
            continue
        out.append({"ts": ts, "events": events})
    return out


def recent_manual_tool_inputs(session_key: str, name: str, limit: int = 12, *, floor: int = 0,
                              before_id: int | None = None, accept_result=None) -> list[dict]:
    """只读本会话真人轮的工具实参，不携带正文、外部回执或自动轮授权。"""
    return [event['input'] for _, events in recent_manual_tool_turns(
        session_key, name, limit, floor=floor, before_id=before_id, accept_result=accept_result,
    ) for event in events]


def recent_manual_tool_turns(session_key: str, name: str, limit: int = 12, *, floor: int = 0,
                             before_id: int | None = None, accept_result=None) -> list[tuple[str, list[dict]]]:
    """保留真人轮的回复与匹配的顶层工具回执一一对应；正文不是授权凭据。"""
    c = _conn()
    rows = c.execute(
        "SELECT assistant_text, events FROM turns WHERE session_key=? AND id>? AND user_text<>'' AND in_progress=0 "
        "AND COALESCE(source_access,'{}')='{}' AND COALESCE(replay_excluded,0)=0 "
        "AND COALESCE(outbox_attempt,0)=0 AND events LIKE ? "
        "AND (? IS NULL OR id<?) ORDER BY id DESC LIMIT ?",
        (session_key, max(floor, _watermark(c, session_key)), f'%"name": "{name}"%', before_id, before_id, limit),
    ).fetchall()
    turns = []
    for answer, raw in rows:
        try:
            events = json.loads(raw)
        except (TypeError, ValueError):
            continue
        events = [event for event in events if isinstance(event, dict) and event.get('name') == name
                  and event.get('type') == 'tool' and not event.get('parent_id')
                  and isinstance(event.get('input'), dict) and (accept_result is None or accept_result(event))]
        if events:
            turns.append((answer or '', events))
    return turns


def load_turn_events(session_key: str, turn_id: int) -> list | None:
    """按 id 精确取某一轮的完整过程时间线(懒加载工具卡详情用)。

    带 session_key 一起查,防止越权拿到别的会话的轮次;查不到/对不上返回 None。
    """
    row = _conn().execute(
        "SELECT events FROM turns WHERE id=? AND session_key=?", (turn_id, session_key)
    ).fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except (json.JSONDecodeError, ValueError):
        return None


def new_session(session_key: str) -> None:
    """开新会话:把水位线推到当前最大 id —— 旧轮次保留在库(可 search),但不再载入上下文。"""
    c = _conn()
    row = c.execute(
        "SELECT COALESCE(MAX(id),0) FROM turns WHERE session_key=?", (session_key,)
    ).fetchone()
    # 保留引擎选择，但每次清空都换段；旧网页的消息不能进入新上下文。
    context = (json.dumps(dict(segment=uuid.uuid4().hex, cutoff=row[0], floor=row[0], carry=False))
               if get_chat_engine(session_key) == "free" else None)
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, ctx_tokens, total_tokens, engine_context) "
        "VALUES (?,?,0,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET "
        "watermark_id=excluded.watermark_id, ctx_tokens=0, total_tokens=0, engine_context=excluded.engine_context, "
        "codex_native_session=NULL, ctx_cli_window=0, ctx_compact_threshold=0, "
        "last_in=0, last_cache=0, last_out=0, sdk_session_id=NULL, checklist_json=NULL, "
        "cache_read_total=0, input_fresh_total=0",
        (session_key, row[0], context),
    )
    c.commit()


def update_context(session_key: str, tokens: int, window: int, model: str) -> None:
    """窗口快照；(0, 0) 表示占用未知，不累加或改写计费明细。"""
    if tokens < 0 or window < 0 or (tokens > 0 and window == 0):
        return
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key,watermark_id,ctx_tokens,ctx_window,model) "
        "VALUES (?,0,?,?,?) ON CONFLICT(session_key) DO UPDATE SET "
        "ctx_tokens=excluded.ctx_tokens,ctx_window=excluded.ctx_window,model=excluded.model, "
        "ctx_cli_window=CASE WHEN session_meta.model=excluded.model THEN ctx_cli_window ELSE 0 END, "
        "ctx_compact_threshold=CASE WHEN session_meta.model=excluded.model THEN ctx_compact_threshold ELSE 0 END",
        (session_key, tokens, window, model),
    )
    c.commit()


def record_usage(
    session_key: str,
    ctx_tokens: int,
    add_tokens: int,
    *,
    window: int = 0,
    cli_window: int = 0,
    compact_threshold: int = 0,
    last_in: int = 0,
    last_cache: int = 0,
    last_out: int = 0,
    model: str = "",
) -> None:
    """一轮结束后更新 token 计量:ctx_tokens/明细取最新(=当前上下文占用),
    total_tokens 累加(=当前窗口的消耗)。ctx_tokens=0 代表本轮真实查询失败
    (agent.py 不再用不可靠的累计值兜底),此时保留数据库里的旧值,不拿 0 覆盖。

    cache_read_total/input_fresh_total 跟 total_tokens 一样是全会话累加(不是
    last_cache/last_in 那种覆盖式快照),供算「会话累计缓存命中率」=
    cache_read_total/(cache_read_total+input_fresh_total)。换模型也照样累加——
    数值本身不区分模型,调用方展示时要注意跨模型混算的口径问题(见函数外说明)。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta"
        "(session_key, watermark_id, ctx_tokens, total_tokens, ctx_window, "
        " last_in, last_cache, last_out, model, cache_read_total, input_fresh_total, "
        " ctx_cli_window, ctx_compact_threshold) "
        "VALUES (?,0,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(session_key) DO UPDATE SET "
        "ctx_tokens=CASE WHEN excluded.ctx_tokens>0 THEN excluded.ctx_tokens "
        "ELSE session_meta.ctx_tokens END, "
        "total_tokens=COALESCE(session_meta.total_tokens,0)+excluded.total_tokens, "
        "ctx_window=excluded.ctx_window, last_in=excluded.last_in, "
        "last_cache=excluded.last_cache, last_out=excluded.last_out, "
        "model=excluded.model, ctx_cli_window=excluded.ctx_cli_window, "
        "ctx_compact_threshold=excluded.ctx_compact_threshold, "
        "cache_read_total=COALESCE(session_meta.cache_read_total,0)+excluded.cache_read_total, "
        "input_fresh_total=COALESCE(session_meta.input_fresh_total,0)+excluded.input_fresh_total",
        (
            session_key, ctx_tokens, add_tokens, window, last_in, last_cache, last_out, model,
            last_cache, last_in, cli_window, compact_threshold,
        ),
    )
    c.commit()


def append(session_key: str, user_text: str, assistant_text: str, *, replay_excluded: bool = False) -> None:
    c = _conn()
    c.execute(
        "INSERT INTO turns(session_key, ts, user_text, assistant_text, replay_excluded) "
        "VALUES (?,?,?,?,?)",
        (session_key, time.time(), user_text, assistant_text, int(replay_excluded)),
    )
    c.commit()


def append_external(session_key: str, assistant_text: str, event_key: str) -> int:
    """外部后台结果幂等入库；标识与正文同一条 INSERT 提交，重启重试不重复。"""
    connection = _conn()
    events = json.dumps([{"type": "external_result", "key": event_key}], ensure_ascii=False)
    connection.execute(
        "INSERT INTO turns(session_key,ts,user_text,assistant_text,events) "
        "SELECT ?,?,'',?,? WHERE NOT EXISTS "
        "(SELECT 1 FROM turns WHERE session_key=? AND events=?)",
        (session_key, time.time(), assistant_text, events, session_key, events),
    )
    connection.commit()
    return connection.execute(
        "SELECT id FROM turns WHERE session_key=? AND events=? ORDER BY id LIMIT 1",
        (session_key, events),
    ).fetchone()[0]


def external_context_state(session_key: str, sdk_id: str | None) -> tuple[int, list[dict]]:
    """读取指定 SDK 会话尚未吸收的回执快照，不改变原会话上下文。"""
    c = _conn()
    c.execute("CREATE TABLE IF NOT EXISTS sdk_external_context("
              "session_key TEXT NOT NULL, sdk_id TEXT NOT NULL, revision INTEGER NOT NULL, "
              "PRIMARY KEY(session_key,sdk_id))")
    watermark = max(_watermark(c, session_key), engine_context(session_key).get("cutoff", 0))
    revision = c.execute(
        "SELECT COALESCE(MAX(id),0) FROM turns WHERE session_key=? AND id>? "
        "AND events LIKE '%\"type\": \"external_result\"%'",
        (session_key, watermark),
    ).fetchone()[0]
    saved = c.execute("SELECT revision FROM sdk_external_context WHERE session_key=? AND sdk_id=?",
                      (session_key, sdk_id)).fetchone() if sdk_id else None
    since = max(watermark, saved[0] if saved else 0)
    rows = c.execute(
        "SELECT id,assistant_text FROM turns WHERE session_key=? AND id>? AND id<=? "
        "AND events LIKE '%\"type\": \"external_result\"%' ORDER BY id",
        (session_key, since, revision),
    ).fetchall()
    return revision, [{"id": row[0], "text": row[1]} for row in rows]


def sync_external_context(session_key: str, sdk_id: str, revision: int) -> None:
    """仅成功轮次确认已发送快照，不吞掉轮次执行期间新来的回执。"""
    c = _conn()
    c.execute("INSERT INTO sdk_external_context VALUES (?,?,?) ON CONFLICT(session_key,sdk_id) DO UPDATE SET "
              "revision=MAX(revision,excluded.revision)", (session_key, sdk_id, revision))
    c.commit()


def approval_origin(session_key: str, turn_id: int | None, notice_ts: float) -> dict | None:
    """旧通知没有轮次 ID，只能用审批登记前的最近一轮判定该轮是否受限。"""
    c = _conn()
    row = c.execute(
        "SELECT source_access FROM turns WHERE session_key=? "
        "AND ((? IS NOT NULL AND id=?) OR (? IS NULL AND ts<=?)) ORDER BY id DESC LIMIT 1",
        (session_key, turn_id, turn_id, turn_id, notice_ts),
    ).fetchone()
    return json.loads(row[0]) if row and row[0] else ({} if row else None)


def active_source_access(session_key: str) -> dict:
    """只有当前执行轮的服务端来源有效；真人新轮次不继承自动派单权限。"""
    # 持续段是助手气泡；段内的 /goal 查状态不能覆盖正在生效的来源权限。
    inline = ("(in_progress=1 AND user_text='' AND "
              "CASE WHEN json_valid(source_access) THEN json_extract(source_access,'$.inline_goal_id') END IS NOT NULL)")
    row = _conn().execute(
        f"SELECT source_access,in_progress FROM turns WHERE session_key=? AND (user_text!='' OR {inline}) "
        f"ORDER BY {inline} DESC, id DESC LIMIT 1",
        (session_key,),
    ).fetchone()
    return json.loads(row[0]) if row and row[0] and row[1] else {}


def has_live_manual_turn(session_key: str, turn_id: int) -> bool:
    """有活动的本轮人工请求才允许自研发出 MCP 调用。"""
    return _conn().execute(
        "SELECT 1 FROM turns WHERE session_key=? AND id=? AND in_progress=1 AND replay_excluded=0 "
        "AND COALESCE(source_access,'{}')='{}'", (session_key, turn_id),
    ).fetchone() is not None


def has_live_attachment_turn(session_key: str, turn_id: int) -> bool:
    c = _conn()
    return c.execute(
        "SELECT 1 FROM turns WHERE session_key=? AND id=? AND id>? AND in_progress=1 AND replay_excluded=1 "
        "AND COALESCE(source_access,'{}')='{}' AND id=(SELECT MAX(id) FROM turns WHERE session_key=? AND user_text!='')",
        (session_key, turn_id, _watermark(c, session_key), session_key),
    ).fetchone() is not None


def active_repository_turn(session_key: str) -> tuple[tuple[int, float], list] | None:
    """只接受本机续接轮；仓库批准与可被转发的来源快照分开存。"""
    row = _conn().execute(
        "SELECT id,ts,source_access,in_progress,repository_access FROM turns "
        "WHERE session_key=? AND user_text!='' ORDER BY id DESC LIMIT 1", (session_key,),
    ).fetchone()
    if not row or not row[2] or not row[3]:
        return None
    access = json.loads(row[2])
    if not (access.get("cross_session_delivery") and access.get("repository_approval")) or access.get("remote_brain"):
        return None
    grants = json.loads(row[4] or "[]")
    if any(len(grant) > 2 for grant in grants):
        from ..core import permissions

        if not permissions.continuation_auto_allows(session_key):
            grants = [grant for grant in grants if len(grant) == 2]
    return (row[0], row[1]), [grant[:2] for grant in grants]


def historical_turn_repository_sources(session_key: str, agent_id: str) -> list[str]:
    """只读状态面板识别已创建的副本，不能用作执行授权。"""
    c = _conn()
    rows = c.execute(
        "SELECT DISTINCT json_extract(g.value,'$[1]') FROM turns t, json_each(t.repository_access) g "
        "WHERE t.session_key=? AND t.id>? AND json_extract(g.value,'$[0]')=?",
        (session_key, _watermark(c, session_key), agent_id),
    )
    return [row[0] for row in rows]


def grant_turn_repository(session_key: str, turn: tuple[int, float], agent_id: str, source: str,
                          *, requires_dual_full: bool = False) -> bool:
    grant = [agent_id, source, "dual_full"] if requires_dual_full else [agent_id, source]
    c = _conn()
    result = c.execute(
        "UPDATE turns SET repository_access=json_insert(COALESCE(repository_access,'[]'),'$[#]',json(?)) "
        "WHERE session_key=? AND id=? AND ts=? AND in_progress=1 AND id=("
        "SELECT MAX(id) FROM turns WHERE session_key=? AND user_text!='')",
        (json.dumps(grant), session_key, *turn, session_key),
    )
    c.commit()
    return result.rowcount == 1


# 值 0/1 曾用于可执行的自动重发。新轮不用它们，旧进程回滚后也不会误重发。
_RESTART_RETRIED = 2
_RESTART_ARMED = 3
_RESTART_PENDING = 4


def can_resend_outbox(session_key: str, outbox_id: int | None, original: int,
                      text: str, route: str, *, task: dict | None) -> bool:
    if not _resend_matches(session_key, outbox_id, original, text, route):
        return False
    return _conn().execute(
        "SELECT 1 FROM turns WHERE id=? AND session_key=? AND outbox_task_run IS ?",
        (original, session_key, web_task_run(task)),
    ).fetchone() is not None


def _resend_matches(session_key: str, outbox_id: int | None, original: int,
                    text: str, route: str | None) -> bool:
    return (outbox_id is not None and route is not None and route != ""
            and outbox_restart_state(session_key, outbox_id) == ("interrupted", original)
            and _outbox_retry_matches(_conn(), session_key, original, text, route))


def web_task_run(task: dict | None) -> str | None:
    return f"{task['id']}:{task['run_version']}" if task else None


def web_task_result(task: dict) -> tuple[str, str] | None:
    """只用同一执行版本的人工轮收尾，不能拿旧回复替后来的后台执行结账。"""
    row = _conn().execute(
        "SELECT assistant_text,failed,outbox_cancelled FROM turns WHERE session_key=? AND outbox_task_run=? "
        "AND outbox_id IS NOT NULL AND restart_route IS NOT NULL AND in_progress=0 ORDER BY id DESC LIMIT 1",
        (task["session_key"], web_task_run(task)),
    ).fetchone()
    if not row:
        return None
    text, failed, cancelled = row
    return ("cancelled" if cancelled else "failed" if failed else "done"), text


def resume_goal_turn(session_key: str, turn_id: int, access: dict) -> tuple[str, list]:
    """从已提交检查点续到同一条回复，缺失或归属不符时不重做。"""
    db = _conn()
    with db:
        row = db.execute(
            "UPDATE turns SET source_access=? WHERE id=? AND session_key=? AND in_progress=1 "
            "AND CASE WHEN json_valid(source_access) THEN json_extract(source_access,'$.inline_goal_id') END=? "
            "RETURNING draft_text,events",
            (json.dumps(access), turn_id, session_key, access['inline_goal_id']),
        ).fetchone()
    if row is None:
        raise ValueError('找不到持续目标的原回复，未自动重做。')
    return row[0] or '', _loads_list(row[1])


def finish_pending_goal_reply(task: dict, turn_id: int, note: str) -> str | None:
    """排队期间取消或执行器退出时，收尾已经打开的同一条回复。"""
    key = task['session_key']
    row = _conn().execute(
        "SELECT draft_text,events FROM turns WHERE id=? AND session_key=? AND in_progress=1 "
        "AND CASE WHEN json_valid(source_access) THEN json_extract(source_access,'$.inline_goal_id') END=?",
        (turn_id, key, task['id']),
    ).fetchone()
    if row is None:
        return None
    text = '\n\n'.join(x for x in (row[0], note) if x)
    blocks = [*_loads_list(row[1]), {'type': 'text', 'text': '\n\n' + note}]
    return text if finish_turn(turn_id, text, blocks, session_key=key, failed=True) else None


def recovered_goal_turn(task: dict) -> bool:
    """这个执行版本已有重启中断气泡；恢复任务账本时不要重复追加。"""
    return _conn().execute(
        "SELECT 1 FROM turns WHERE session_key=? AND restart_recovery=? AND "
        "CASE WHEN json_valid(source_access) THEN json_extract(source_access,'$.inline_goal_id') END=? AND "
        "CASE WHEN json_valid(source_access) THEN json_extract(source_access,'$.inline_goal_run') END=? LIMIT 1",
        (task['session_key'], _RESTART_RETRIED, task['id'], task['run_version']),
    ).fetchone() is not None


def start_turn(session_key: str, user_text: str, *, source_access: dict | None = None,
               replay_excluded: bool = False, retry_model: str | None = None,
               restart_route: str | None = None, free_file_replay: str | None = None,
               outbox_id: int | None = None, resend_of: int | None = None,
               outbox_task_run: str | None = None) -> int:
    """先原子登记来源和尝试次数，再允许这一轮进入模型。"""
    c = _conn()
    with c:
        if resend_of is not None and not _resend_matches(session_key, outbox_id, resend_of, user_text, restart_route):
            return 0
        cur = c.execute(
            "INSERT OR IGNORE INTO turns(session_key,ts,user_text,assistant_text,source_access,in_progress,"
            "replay_excluded,retry_model,restart_route,free_file_replay,outbox_id,outbox_attempt,outbox_task_run) "
            "VALUES (?,?,?,'',?,1,?,?,?,?,?,?,?)",
            (session_key, time.time(), user_text, json.dumps(source_access) if source_access else None,
             int(replay_excluded), retry_model, restart_route, free_file_replay, outbox_id,
             int(resend_of is not None), outbox_task_run),
        )
    return int(cur.lastrowid) if cur.rowcount == 1 else 0


def outbox_restart_state(session_key: str, outbox_id: int) -> tuple[str, int | None]:
    row = _conn().execute(
        "SELECT id,in_progress,events,outbox_attempt,restart_route,outbox_cancelled FROM turns WHERE session_key=? "
        "AND outbox_id=? ORDER BY outbox_attempt DESC LIMIT 1", (session_key, outbox_id),
    ).fetchone()
    if not row:
        return "unknown", None
    turn_id, in_progress, events, attempt, route, cancelled = row
    if in_progress:
        return "unknown", turn_id
    if cancelled or not any(isinstance(item, dict) and item.get("type") == "interrupted" for item in _loads_list(events)):
        return "finished", turn_id  # 已完成、正常报错或用户取消，均不可再投递。
    if attempt or not route or latest_user_turn_id(session_key) != turn_id:
        return "unknown", turn_id
    return "interrupted", turn_id


def mark_outbox_cancelled(session_key: str) -> None:
    c = _conn()
    with c:
        c.execute("UPDATE turns SET outbox_cancelled=1 WHERE session_key=? AND in_progress=1 AND outbox_id IS NOT NULL",
                  (session_key,))


def active_outbox_resend(session_key: str) -> bool:
    return bool(session_key and _conn().execute(
        "SELECT 1 FROM turns WHERE session_key=? AND in_progress=1 AND outbox_attempt=1", (session_key,),
    ).fetchone())


def release_unstarted_outbox(session_key: str, turn_id: int) -> None:
    c = _conn()
    with c:
        c.execute("UPDATE turns SET outbox_id=NULL WHERE session_key=? AND id=? AND in_progress=1 AND outbox_attempt=0",
                  (session_key, turn_id))


def _outbox_retry_matches(c, session_key: str, turn_id: int, text: str, route: str) -> bool:
    cutoff = engine_context(session_key).get("cutoff", 0)
    return turn_id > cutoff and c.execute(
        "SELECT 1 FROM turns WHERE session_key=? AND id=? AND user_text=? AND restart_route=? "
        "AND source_access IS NULL AND replay_excluded=0 AND NOT EXISTS "
        "(SELECT 1 FROM session_meta WHERE session_key=? AND archived=1)",
        (session_key, turn_id, text, route, session_key),
    ).fetchone() is not None


def start_restart_review(session_key: str, turn_id: int, text: str, model: str, route: str) -> tuple[int, float] | None:
    """原轮只消费一次，自动核对作为系统回复，不伪造一条新用户消息。"""
    c = _conn()
    with c:
        if (get_chat_engine(session_key) != "sdk" or get_chosen_model(session_key) != model
                or turn_id <= engine_context(session_key).get("cutoff", 0)
                or restart_text(session_key, turn_id, model, route=route) != text
                or not _discard_restart_retry(c, session_key, turn_id)):
            return None
        stamp = time.time()
        cur = c.execute(
            "INSERT INTO turns(session_key,ts,user_text,assistant_text,in_progress,restart_recovery) "
            "VALUES (?,?,'','',1,?)", (session_key, stamp, _RESTART_RETRIED),
        )
    return int(cur.lastrowid), stamp


def save_restart_receipts(session_key: str, turn_id: int, receipts: list[dict]) -> None:
    c = _conn()
    with c:
        c.execute("UPDATE turns SET restart_receipts=? WHERE session_key=? AND id=? AND in_progress=1",
                  (json.dumps(receipts, ensure_ascii=False), session_key, turn_id))


def restart_evidence(session_key: str, turn_id: int, route: str) -> dict:
    c = _conn()
    cutoff = max(_watermark(c, session_key), engine_context(session_key).get("cutoff", 0))
    rows = c.execute(
        "SELECT id,user_text,assistant_text FROM turns "
        "WHERE session_key=? AND id>? AND id<? AND in_progress=0 AND user_text!='' AND failed=0 "
        "AND source_access IS NULL AND replay_excluded=0 AND restart_route=? ORDER BY id DESC LIMIT 5",
        (session_key, cutoff, turn_id, route),
    ).fetchall()
    row = c.execute("SELECT draft_text, restart_receipts, events FROM turns WHERE session_key=? AND id=?",
                    (session_key, turn_id)).fetchone()
    draft, receipts, events = row or ("", None, None)
    checklist = next((item.get("items", []) for item in _loads_list(events)
                      if isinstance(item, dict) and item.get("type") == "checklist"), None)
    if checklist is None and (sid := get_sdk_session_id(session_key)):
        checklist = load_checklist(session_key, sid)
    return {"历史": list(reversed(rows)), "中断前草稿": draft, "工具回执": _loads_list(receipts), "清单": checklist or []}


def abandon_restart_review(session_key: str, turn_id: int, stamp: float, message: str) -> None:
    """核对被新轮抢先时只结束自己的旧占位，不覆盖新轮或复用过的 ID。"""
    c = _conn()
    with c:
        c.execute("UPDATE turns SET assistant_text=?,failed=1,in_progress=0 WHERE session_key=? AND id=? "
                  "AND ts=? AND in_progress=1 AND restart_recovery=?", (message, session_key, turn_id, stamp, _RESTART_RETRIED))


def _discard_restart_retry(c, session_key: str, turn_id: int) -> bool:
    return bool(c.execute(
        "UPDATE turns SET restart_recovery=? WHERE id=? AND session_key=? AND restart_recovery=?",
        (_RESTART_RETRIED, turn_id, session_key, _RESTART_PENDING),
    ).rowcount)


def discard_restart_retry(session_key: str, turn_id: int) -> None:
    c = _conn()
    with c:
        _discard_restart_retry(c, session_key, turn_id)


def pending_restart_retries() -> list[tuple[str, int]]:
    return _conn().execute(
        "SELECT session_key,id FROM turns WHERE restart_recovery=? ORDER BY id DESC",
        (_RESTART_PENDING,),
    ).fetchall()


def live_turn_stamp(session_key: str, turn_id: int) -> float | None:
    row = _conn().execute("SELECT ts FROM turns WHERE id=? AND session_key=? AND in_progress=1 AND NOT EXISTS "
                          "(SELECT 1 FROM turns WHERE session_key=? AND id>? AND user_text!='')",
                          (turn_id, session_key, session_key, turn_id)).fetchone()
    return row[0] if row else None


def finish_turn(
    turn_id: int,
    assistant_text: str,
    events: list | None = None,
    *,
    session_key: str | None = None,
    failed: bool = False,
    agy_usage: dict[str, str | int] | None = None,
    free_attachment_result: dict | None = None,
    expected_stamp: float | None = None,
) -> bool:
    """用 AI 回复填完 start_turn 占的坑;events=该轮过程时间线(可选)。

    ``session_key`` 是流式调用方必须传入的归属校验。删除会话后 SQLite 可能复用
    turn id;旧请求不能只凭 id 把回复写进后来新建的会话。保留空值仅兼容历史测试
    和一次性脚本路径，运行中的 Agent 均要传入自己的 session_key。

    顺手把 ts 刷到回复完成的时刻——侧边栏排序按 ts 取最新,这样"AI 回复完"
    和"用户发消息"两个动作都会把会话顶到最前面,而不是停在用户发消息那一刻。
    """
    c = _conn()
    ev_json = None
    if events:
        try:
            ev_json = json.dumps(events, ensure_ascii=False)
        except (TypeError, ValueError):
            ev_json = None  # 时间线序列化失败不影响正文落库
    sql = "UPDATE turns SET assistant_text=?, events=?, draft_text='', restart_receipts=NULL, failed=?, ts=?, in_progress=0"
    params: tuple = (assistant_text, ev_json, int(failed), time.time())
    if free_attachment_result is not None and not failed and assistant_text.strip() and session_key:
        provenance = dict(free_attachment_result, version=1, session=session_key, result_turn=turn_id,
                          result_sha256=hashlib.sha256(assistant_text.encode("utf-8")).hexdigest())
        sql += ", free_attachment_result=? WHERE id=? AND in_progress=1 AND replay_excluded=1"
        params += (json.dumps(provenance), turn_id)
    else:
        sql += " WHERE id=?"
        params += (turn_id,)
    if session_key is not None:
        sql += " AND session_key=?"
        params += (session_key,)
    if expected_stamp is not None:
        sql += (" AND in_progress=1 AND ts=? AND NOT EXISTS (SELECT 1 FROM turns newer "
                "WHERE newer.session_key=turns.session_key AND newer.id>turns.id AND newer.user_text!='')")
        params += (expected_stamp,)
    with c:
        cur = c.execute(sql, params)
        if cur.rowcount == 1 and agy_usage:
            c.execute(
                "INSERT INTO agy_turn_usage(turn_id, session_key, ts, model, in_tok, out_tok, total_tokens)"
                " SELECT id, session_key, ts, ?, ?, ?, ? FROM turns WHERE id=?"
                " ON CONFLICT(turn_id) DO NOTHING",
                (agy_usage["model"], agy_usage.get("in_tok"), agy_usage.get("out_tok"),
                 agy_usage.get("total_tokens"), turn_id),
            )
    return cur.rowcount == 1


def cancel_turn(turn_id: int, *, session_key: str | None = None) -> bool:
    """AI 回复出错/取消时删掉进行中的 turn,避免孤儿 pending 行残留。"""
    c = _conn()
    sql = "DELETE FROM turns WHERE id=? AND in_progress=1"
    params: tuple = (turn_id,)
    if session_key is not None:
        sql += " AND session_key=?"
        params += (session_key,)
    cur = c.execute(sql, params)
    c.commit()
    return cur.rowcount == 1


def retry_text(session_key: str, turn_id: int, model: str) -> str | None:
    """只重试有可信网页来源且模型未变的最新纯文本轮。"""
    return _retry_text(session_key, turn_id, model, route=None)


def restart_text(session_key: str, turn_id: int, model: str, *, route: str | None = None) -> str | None:
    """仅核对供应商未变且有新版本恢复标记的中断轮。"""
    from ..core.agent import sdk_route_fingerprint

    try:
        return _retry_text(session_key, turn_id, model, route=route or sdk_route_fingerprint(model))
    except ValueError:
        return None


def _retry_text(session_key: str, turn_id: int, model: str, *, route: str | None) -> str | None:
    if latest_user_turn_id(session_key) != turn_id:
        return None
    predicate = "retry_model=?"
    params = (session_key, turn_id, model)
    if route:
        predicate = ("restart_route=? AND restart_recovery=? "
                     "AND NOT EXISTS (SELECT 1 FROM session_meta m WHERE m.session_key=turns.session_key AND m.archived=1)")
        params = (session_key, turn_id, route, _RESTART_PENDING)
    row = _conn().execute(
        "SELECT user_text,in_progress,source_access,replay_excluded,images,audios,files,videos "
        f"FROM turns WHERE session_key=? AND id=? AND {predicate}", params,
    ).fetchone()
    if not row or not row[0].strip() or any(row[1:4]):
        return None
    if route:
        images, audios, files, videos = row[4:]
        if (_has_user_media(images, AI_IMAGE_PREFIX) or _has_user_media(videos, AI_VIDEO_PREFIX, "file")
                or any(value not in (None, '', '[]') for value in (audios, files))):
            return None
    elif any(value not in (None, '', '[]') for value in row[4:]):
        return None
    return row[0]


def _has_user_media(raw: str | None, prefix: str, field: str = "") -> bool:
    for entry in _loads_list(raw):
        name = entry.get(field) if field and isinstance(entry, dict) else entry
        if not isinstance(name, str) or not name.startswith(prefix):
            return True
    return False


def delete_last_turn(session_key: str, turn_id: int) -> str | None:
    """删掉某会话「最后一轮」,返回其 user_text 供调用方重新入队(= 前端"重新生成")。

    只允许删最新一轮(核对 id 与 DESC LIMIT 1 查到的一致)且该轮已完成，
    防止前端拿着过期/进行中的 turn_id 误删,打乱
    后续轮次的上下文连续性。不满足条件返回 None,调用方据此拒绝这次请求。

    注:SDK 会话走 resume 续聊,被删掉这轮的问答在模型侧 resume 的 transcript
    里仍"读得到"——重新生成能让用户不再看到旧回复,但不能让模型真正忘记它答过
    什么,这是 resume 模式续聊的固有限制,不在这里解决。
    """
    c = _conn()
    row = c.execute(
        "SELECT id, user_text, in_progress FROM turns WHERE session_key=? ORDER BY id DESC LIMIT 1",
        (session_key,),
    ).fetchone()
    if not row or row[0] != turn_id or row[2]:
        return None
    c.execute("DELETE FROM turns WHERE id=?", (turn_id,))
    c.commit()
    return row[1]


def _interrupted_events(raw: str | None) -> str:
    snapshots = [block for block in _loads_list(raw)
                 if isinstance(block, dict) and block.get("type") == "checklist"]
    return json.dumps(snapshots[-1:] + [{"type": "interrupted"}], ensure_ascii=False)


def recover_interrupted_turns(*, queued_goals: dict[int, tuple[str, str]] | None = None) -> list[dict]:
    """先落库中断或已确认取消，再由带原件的发送队列判断是否重发。"""
    message = "⚠️ 服务重启导致本轮回复中断。若有已开始的操作，请先核对结果，不要直接重试。"
    c = _conn()
    with c:
        # 不再运行旧版纯文本重发或只读核对。
        c.execute("UPDATE turns SET restart_recovery=? WHERE restart_recovery IN (1,3,4)", (_RESTART_RETRIED,))
        rows = c.execute(
            "SELECT id,session_key,user_text,events,outbox_cancelled,draft_text, "
            "CASE WHEN json_valid(source_access) THEN json_extract(source_access,'$.inline_goal_id') END "
            "FROM turns WHERE in_progress=1"
        ).fetchall()
        updates, interrupted = [], []
        for tid, key, user, events, cancelled, draft, goal_id in rows:
            if goal_id and not cancelled and (queued_goals or {}).get(tid) == (key, goal_id):
                continue  # 已完成的段落已落盘；保留同一回复，等待任务队列续接。
            text = '(上一条回复已被取消)' if cancelled else message
            blocks = events if cancelled else _interrupted_events(events)
            if goal_id and not cancelled:
                text = '\n\n'.join(x for x in (draft, text) if x)
                blocks = json.dumps([*_loads_list(events), {'type': 'text', 'text': '\n\n' + message}],
                                    ensure_ascii=False)
            updates.append((text, blocks, time.time(), _RESTART_RETRIED, tid))
            interrupted.append({'turn_id': tid, 'session_key': key, 'user_text': user})
        c.executemany(
            "UPDATE turns SET assistant_text=?,events=?,failed=1,ts=?,in_progress=0, "
            "draft_text='',restart_recovery=? WHERE id=?", updates,
        )
    return interrupted


def flush_draft(turn_id: int, text: str, *, session_key: str | None = None) -> bool:
    """流式进行中:把当前已输出的正文节流写进 draft_text 列,供刷新后兜底。"""
    c = _conn()
    sql = "UPDATE turns SET draft_text=? WHERE id=?"
    params: tuple = (text, turn_id)
    if session_key is not None:
        sql += " AND session_key=?"
        params += (session_key,)
    cur = c.execute(sql, params)
    c.commit()
    return cur.rowcount == 1


def set_permission(session_key: str, mode: str, until: float = 0) -> None:
    """会话级权限覆盖:mode 空串=跟随 Agent,standard/full=覆盖;until=到期时间戳,0=不过期。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, perm_mode, perm_until) VALUES (?,0,?,?) "
        "ON CONFLICT(session_key) DO UPDATE SET perm_mode=excluded.perm_mode, "
        "perm_until=excluded.perm_until",
        (session_key, mode or None, float(until or 0)),
    )
    c.commit()


def get_permission(session_key: str) -> tuple[str, float]:
    """(mode, until);没设过 → ("", 0)。过期判断交给调用方(core/permissions.py)。"""
    row = _conn().execute(
        "SELECT perm_mode, perm_until FROM session_meta WHERE session_key=?", (session_key,)
    ).fetchone()
    if not row:
        return "", 0.0
    return row[0] or "", float(row[1] or 0)


def repository_grants(session_key: str, agent_id: str) -> dict[str, str]:
    """仅记录本会话的仓库授权来源，不改变 Agent 长期关联。"""
    return dict(_conn().execute(
        "SELECT source, authorization FROM session_repositories WHERE session_key=? AND agent_id=?",
        (session_key, agent_id),
    ).fetchall())


def grant_repository(session_key: str, agent_id: str, source: str, authorization: str) -> None:
    c = _conn()
    c.execute(
        "INSERT INTO session_repositories(session_key,agent_id,source,authorization) VALUES (?,?,?,?) "
        "ON CONFLICT(session_key,agent_id,source) DO UPDATE SET authorization=excluded.authorization",
        (session_key, agent_id, source, authorization),
    )
    c.commit()


def set_external_mcp_names(session_key: str, names: set[str]) -> None:
    """保存用户手动开启的外部 MCP；状态只属于当前会话。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, external_mcp_names) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET external_mcp_names=excluded.external_mcp_names",
        (session_key, json.dumps(sorted(names), ensure_ascii=False)),
    )
    c.commit()


def get_external_mcp_names(session_key: str) -> set[str]:
    row = _conn().execute(
        "SELECT external_mcp_names FROM session_meta WHERE session_key=?", (session_key,)
    ).fetchone()
    try:
        names = json.loads(row[0]) if row and row[0] else []
    except (TypeError, json.JSONDecodeError):
        names = []
    return {name for name in names if isinstance(name, str)}


def external_mcp_revision(session_key: str) -> int:
    row = _conn().execute("SELECT external_mcp_revision FROM session_meta WHERE session_key=?", (session_key,)).fetchone()
    return row[0] if row else 0


def set_auto_external_mcp_names(session_key: str, names: set[str]) -> None:
    """记录自动命中的 MCP，供短时「继续」请求复用，不作为全局开关。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, auto_external_mcp_names, auto_external_mcp_at) "
        "VALUES (?,0,?,?) ON CONFLICT(session_key) DO UPDATE SET "
        "auto_external_mcp_names=excluded.auto_external_mcp_names, "
        "auto_external_mcp_at=excluded.auto_external_mcp_at",
        (session_key, json.dumps(sorted(names), ensure_ascii=False), time.time()),
    )
    c.commit()


def get_recent_auto_external_mcp_names(session_key: str, max_age: float = 1800) -> set[str]:
    row = _conn().execute(
        "SELECT auto_external_mcp_names, auto_external_mcp_at FROM session_meta WHERE session_key=?",
        (session_key,),
    ).fetchone()
    if not row or not row[0] or not row[1] or time.time() - float(row[1]) > max_age:
        return set()
    try:
        names = json.loads(row[0])
    except (TypeError, json.JSONDecodeError):
        names = []
    return {name for name in names if isinstance(name, str)}


def clear(session_key: str) -> None:
    c = _conn()
    c.execute("DELETE FROM session_repositories WHERE session_key=?", (session_key,))
    purge_session_images(c, session_key)  # 先清图片文件,再删轮次
    purge_session_audio(c, session_key)  # 音频同理
    purge_session_files(c, session_key)  # 通用附件同理
    purge_session_videos(c, session_key)  # 视频同理(体积最大,更不能留孤儿)
    c.execute("DELETE FROM turns WHERE session_key=?", (session_key,))
    c.execute(
        "UPDATE session_meta SET ctx_tokens=0, total_tokens=0, ctx_cli_window=0, ctx_compact_threshold=0, "
        "last_in=0, last_cache=0, last_out=0, sdk_session_id=NULL, checklist_json=NULL, "
        "cache_read_total=0, input_fresh_total=0, "
        "external_mcp_names=NULL, auto_external_mcp_names=NULL, auto_external_mcp_at=NULL, "
        "perm_mode=NULL, perm_until=0 "  # 新开一段对话 = 权限回到跟随 Agent
        "WHERE session_key=?",
        (session_key,),
    )
    c.commit()


# === Web 会话管理(侧边栏)===
# Web 端自带多会话:每个对话一个 session_key(如 web:1720000000abc)。
# 下面这几个 helper 让前端能列出/命名/删除会话,TG/CLI 不受影响。


def _clone_artifacts(c, source_key: str, source_turn: int, target_key: str, target_turn: int) -> None:
    import secrets

    rows = c.execute("SELECT id FROM artifacts WHERE session_key=? AND turn_id=? ORDER BY rowid",
                     (source_key, source_turn)).fetchall()
    for (artifact_id,) in rows:
        # 新下载 ID 独立存放，但不能用复制会话让已过期的副本重新可下载。
        new_id = secrets.token_urlsafe(32)
        c.execute(
            "INSERT INTO artifacts(id,session_key,turn_id,filename,title,size,content) "
            "SELECT ?,?,?,filename,title,size,content FROM artifacts WHERE id=? AND session_key=?",
            (new_id, target_key, target_turn, artifact_id, source_key),
        )
        c.execute("INSERT INTO artifact_retention(artifact_id,delivered_at,pinned,expired_at,purged) "
                  "SELECT ?,COALESCE(r.delivered_at,t.ts),COALESCE(r.pinned,0),r.expired_at,COALESCE(r.purged,0) "
                  "FROM artifacts a " + artifact_retention.JOIN + "JOIN turns t ON t.id=a.turn_id "
                  "AND t.session_key=a.session_key WHERE a.id=? AND a.session_key=?",
                  (new_id, artifact_id, source_key))


def duplicate_session(src_key: str, dst_key: str, title: str) -> None:
    """复制会话:全部轮次(含 images/audios/files/events/artifacts)搬到新 key,标题用新标题。

    ts 统一刷新为当前时间 —— 侧边栏按 MAX(t.ts) 倒序,新副本要顶到列表最前
    (保持原 ts 会沉到原会话旁边,用户复制完找不到)。
    图片/音频/附件的本体会连带复制一份、文件名改挂到新轮次上(2026-08-31 修):
    此前两个会话共享同一批磁盘文件,删掉任何一个都会把另一个的附件一起清空
    (purge_* 按文件名删),副本里只剩死链。
    不搬 watermark/token 计量(新会话从零开始,上下文窗口独立)、不搬置顶/
    归档/项目绑定 —— 副本是干净的新会话,只继承对话内容。
    """
    c = _conn()
    rows = c.execute(
        "SELECT id, user_text, assistant_text, draft_text, events, images, audios, files, videos, html_previews, failed, "
        "(replay_excluded OR COALESCE(source_access,'{}')!='{}') FROM turns WHERE session_key=? ORDER BY id",
        (src_key,),
    ).fetchall()
    now = time.time()
    for old_id, user_text, assistant_text, draft, events, imgs, auds, fs, vids, htmls, failed, excluded in rows:
        cur = c.execute(
            "INSERT INTO turns(session_key, ts, user_text, assistant_text, "
            "draft_text, events, failed, replay_excluded) VALUES (?,?,?,?,?,?,?,?)",
            (dst_key, now, user_text, assistant_text, draft, events, failed, excluded),
        )
        new_id = cur.lastrowid
        _clone_artifacts(c, src_key, old_id, dst_key, new_id)
        if htmls:
            c.execute("UPDATE turns SET html_previews=? WHERE id=?", (htmls, new_id))
        # 附件本体复制到以新 turn_id 命名的文件,让副本完全独立于原会话
        new_imgs = clone_turn_images(new_id, _loads_list(imgs))
        new_auds = clone_turn_audio(new_id, _loads_list(auds))
        new_files = clone_turn_files(new_id, _loads_list(fs))
        new_vids = clone_turn_videos(new_id, _loads_list(vids))
        if new_imgs or new_auds or new_files or new_vids:
            c.execute(
                "UPDATE turns SET images=?, audios=?, files=?, videos=? WHERE id=?",
                (
                    json.dumps(new_imgs, ensure_ascii=False) if new_imgs else None,
                    json.dumps(new_auds, ensure_ascii=False) if new_auds else None,
                    json.dumps(new_files, ensure_ascii=False) if new_files else None,
                    json.dumps(new_vids, ensure_ascii=False) if new_vids else None,
                    new_id,
                ),
            )
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, title) VALUES (?,0,?)",
        (dst_key, title),
    )
    c.commit()


def set_title(session_key: str, title: str) -> None:
    """给会话起个显示名(upsert,不动 watermark)。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, title) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET title=excluded.title",
        (session_key, title),
    )
    c.commit()


def get_title(session_key: str) -> str | None:
    row = _conn().execute(
        "SELECT title FROM session_meta WHERE session_key=?", (session_key,)
    ).fetchone()
    return row[0] if row and row[0] else None


def ensure_title(session_key: str, from_text: str, limit: int = 40) -> str | None:
    """会话还没名字时,拿首句用户输入截断当【兜底】标题。

    limit 与 core/title.MAX_LEN 保持一致。返回这次新设的兜底标题;已有标题
    返回 None——调用方(web 适配器)据此决定要不要异步起模型总结覆盖它。
    """
    if get_title(session_key):
        return None
    title = " ".join(from_text.split())[:limit].strip() or "新对话"
    set_title(session_key, title)
    return title


def list_sessions(prefix: str, *, archived: bool | None = None,
                  include_empty: bool = True) -> list[dict]:
    """列出 session_key 以 prefix 开头的会话摘要,最近活跃的排前面。

    返回 [{key, title, turns, last_ts}, ...]。turns 只算当前上下文窗口
    (水位线之后),= 该会话现在带着多少轮记忆。

    会话键来源取「有 turn」∪「有标题」:新建会话在 AI 回复完之前只写了
    session_meta 标题、还没有 turn 落库,若只按 turns 表列会导致它刚发完
    第一条就从侧边栏消失(要等回复完才出现)。带标题即视为一个会话。
    默认也包含仅绑定归属的记录，供工具查找尚未使用的 Agent 主会话；
    最近列表传 include_empty=False，避免把绑定占位误当成已经开始的对话。

    archived=None(默认)不过滤,兼容旧调用;传 True/False 时在 SQL 层
    (HAVING,因为 archived 是聚合后的字段)只取归档/未归档会话——过滤越境
    (跨境隧道带宽有限)传输,不要整包拉回来再在调用方/前端筛。
    """
    c = _conn()
    having = ""
    params: list = [prefix + "%", prefix + "%"]
    bound_clause = " OR bound_at IS NOT NULL" if include_empty else ""
    if archived is not None:
        having = " HAVING COALESCE(MAX(m.archived),0) = ?"
        params.append(1 if archived else 0)
    rows = c.execute(
        "WITH keys AS ("
        "  SELECT session_key FROM turns WHERE session_key LIKE ?"
        "  UNION"
        "  SELECT session_key FROM session_meta "
        "  WHERE session_key LIKE ? AND ((title IS NOT NULL AND title != '')"
        f"{bound_clause})"
        ") "
        # 还没 turn 的新会话用「当前时间」兜底,好让它在等首条回复期间稳定
        # 排在列表最前(前端按 last_ts 倒序);回复落库后自然换成真实 turn 时间。
        "SELECT k.session_key, COUNT(t.id), "
        "  COALESCE(MAX(t.ts), strftime('%s','now')), "
        "  COALESCE(MAX(m.ctx_tokens),0), COALESCE(MAX(m.total_tokens),0), "
        "  COALESCE(MAX(m.ctx_window),0), COALESCE(MAX(m.last_in),0), "
        "  COALESCE(MAX(m.last_cache),0), COALESCE(MAX(m.last_out),0), MAX(m.model), "
        "  MAX(m.chosen_model), "
        "  COALESCE(MAX(m.cache_read_total),0), COALESCE(MAX(m.input_fresh_total),0), "
        "  COALESCE(MAX(m.archived),0), "
        "  COALESCE(MAX(m.pending_review),0), COALESCE(MAX(m.pinned),0), "
        "  COALESCE(MAX(m.last_error),0), MAX(m.title), "
        "  MAX(m.ctx_cli_window), MAX(m.ctx_compact_threshold), "
        "  json_extract(MAX(m.engine_context), '$.segment') "
        "FROM keys k "
        "LEFT JOIN session_meta m ON k.session_key = m.session_key "
        "LEFT JOIN turns t ON t.session_key = k.session_key "
        "  AND t.id > COALESCE(m.watermark_id, 0) "
        "GROUP BY k.session_key" + having + " ORDER BY 3 DESC",
        params,
    ).fetchall()
    out: list[dict] = []
    for row in rows:
        key, turns, last_ts = row[0], row[1], row[2]
        item = {"key": key, "title": row[17] or "新对话", "turns": turns, "last_ts": last_ts}
        item.update(_usage_fields(row[3:13], *row[18:20]))
        item["engine_segment"] = row[20]
        item["archived"] = bool(row[13])
        item["pending_review"] = bool(row[14])
        item["pinned"] = bool(row[15])
        item["last_error"] = bool(row[16])
        item.update(_ownership_fields(key))
        out.append(item)
    return out


def find_session(session_key: str) -> dict | None:
    """按完整 key 精确确认一个侧边栏会话，只取续接/状态查询所需字段。

    不能拿 list_sessions() 后再遍历：后者会为同一前缀下的每个会话聚合轮次、排序并
    组装 token 摘要。这里以 session_meta 的主键和 turns 的联合索引做两次精确探测，
    保持「有轮次或有标题才算会话」与 list_sessions() 相同的可见性语义。
    """
    row = _conn().execute(
        "SELECT EXISTS(SELECT 1 FROM turns WHERE session_key=?), "
        "m.title, COALESCE(m.last_error, 0), m.bound_at "
        "FROM (SELECT ? AS session_key) AS k "
        "LEFT JOIN session_meta AS m ON m.session_key=k.session_key",
        (session_key, session_key),
    ).fetchone()
    if not row or (not row[0] and not row[1] and row[3] is None):
        return None
    return {
        "key": session_key,
        "title": row[1] or "新对话",
        "last_error": bool(row[2]),
        **_ownership_fields(session_key),
    }


def _usage_fields(vals, cli_window: int = 0, compact_threshold: int = 0) -> dict:
    """把 (ctx, total, window, last_in, last_cache, last_out, model, chosen_model,
    cache_read_total, input_fresh_total) 组装成统一字段。"""
    ctx, total, window, l_in, l_cache, l_out, model, chosen, cache_read_total, input_fresh_total = vals
    # 早期 GPT-5.6 会话按官方 API 的 1.05M 写入，但本机 Codex 实际目录是
    # 272k × 95%=258,400。摘要是 Web 进度条唯一数据源，在此归一可立即修正旧
    # 会话显示，不必等下一轮成功请求覆盖数据库残值。
    effective_model = chosen or model or ""
    if not cli_window and effective_model.lower().startswith("gpt-5.6"):
        from ..core.agent import effective_context_window

        window = effective_context_window(effective_model, model)
    return {
        "ctx_tokens": ctx or 0,
        "total_tokens": total or 0,
        "ctx_window": cli_window or window or 0,
        "ctx_cli_window": cli_window or 0,
        "ctx_compact_threshold": compact_threshold or 0,
        "last_in": l_in or 0,
        "last_cache": l_cache or 0,
        "last_out": l_out or 0,
        "model": model or "",         # 实际跑过的模型(带日期,给 token 面板)
        "chosen_model": chosen or "",  # 会话选定的模型(给输入框胶囊,空=用默认)
        "cache_read_total": cache_read_total or 0,   # 全会话累计缓存命中(跨模型混算,见调用方)
        "input_fresh_total": input_fresh_total or 0,  # 全会话累计非缓存输入,配 cache_read_total 算命中率
    }


def session_summary(session_key: str) -> dict:
    """单个会话摘要(给固定入口如统一主会话用)。"""
    c = _conn()
    wm = _watermark(c, session_key)
    row = c.execute(
        "SELECT COUNT(*), MAX(ts) FROM turns WHERE session_key=? AND id>?",
        (session_key, wm),
    ).fetchone()
    turns = row[0] if row else 0
    last_ts = row[1] if row and row[1] else None
    trow = c.execute(
        "SELECT COALESCE(ctx_tokens,0), COALESCE(total_tokens,0), "
        "COALESCE(ctx_window,0), COALESCE(last_in,0), COALESCE(last_cache,0), "
        "COALESCE(last_out,0), model, chosen_model, "
        "COALESCE(cache_read_total,0), COALESCE(input_fresh_total,0), COALESCE(pinned,0), "
        "ctx_cli_window, ctx_compact_threshold, json_extract(engine_context, '$.segment'), chat_engine "
        "FROM session_meta WHERE session_key=?",
        (session_key,),
    ).fetchone()
    out = {
        "key": session_key,
        "title": get_title(session_key),
        "turns": turns,
        "last_ts": last_ts,
    }
    out["pinned"] = bool(trow[10]) if trow else False
    out["engine_segment"] = trow[13] if trow else None
    out["chat_engine"] = "free" if trow and trow[14] == "free" else "sdk"
    out.update(_usage_fields(trow[:10], *trow[11:13]) if trow else _usage_fields((0, 0, 0, 0, 0, 0, "", "", 0, 0)))
    out.update(_ownership_fields(session_key))
    return out


def pending_reviews(prefix: str) -> dict[str, bool]:
    """未读标记直接读元数据，不为侧栏重新统计历史或解析归属。"""
    rows = _conn().execute(
        "SELECT session_key FROM session_meta WHERE session_key LIKE ? AND pending_review=1",
        (prefix + "%",),
    ).fetchall()
    return {row[0]: True for row in rows}


def set_pending_review(session_key: str, pending: bool) -> None:
    """标记会话是否有新完成内容待用户查看;打开会话后清零。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, pending_review) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET pending_review=excluded.pending_review",
        (session_key, 1 if pending else 0),
    )
    c.commit()


def clear_pending_review_through(session_key: str, turn_id: int) -> bool:
    """仅在没有更新消息时清未读，避免迟到的已读请求吞掉新结果。"""
    c = _conn()
    cur = c.execute(
        "UPDATE session_meta SET pending_review=0 WHERE session_key=? "
        "AND NOT EXISTS (SELECT 1 FROM turns WHERE session_key=? AND id>?)",
        (session_key, session_key, turn_id),
    )
    c.commit()
    return cur.rowcount > 0


def set_conv_pinned(session_key: str, pinned: bool) -> None:
    """置顶/取消置顶:侧边栏顶部\"置顶\"分组的开关。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, pinned) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET pinned=excluded.pinned",
        (session_key, 1 if pinned else 0),
    )
    c.commit()


def set_last_error(session_key: str, is_error: bool) -> None:
    """记下该会话最近一轮是否以报错收尾(限流/超时/模型层错误等)——语音端
    voice_list_sessions(origin="web") 靠它筛出"卡住等续聊"的网页会话,不用去猜最后一条
    回复文本是不是错误提示。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, last_error) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET last_error=excluded.last_error",
        (session_key, 1 if is_error else 0),
    )
    c.commit()


def agy_native_session(session_key: str) -> dict | None:
    row = _conn().execute("SELECT agy_native_session FROM session_meta WHERE session_key=?", (session_key,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def save_agy_native_session(session_key: str, model: str, turn_id: int, native: dict,
                            *, previous: dict | None) -> bool:
    """只给当前分段的进行中轮次绑定原生会话；不覆盖更新的绑定。"""
    c = _conn()
    cur = c.execute(
        "UPDATE session_meta SET agy_native_session=? WHERE session_key=? AND chosen_model=? "
        "AND json_extract(engine_context, '$.segment') IS ? AND json(agy_native_session) IS json(?) "
        "AND EXISTS (SELECT 1 FROM turns WHERE session_key=? AND id=? AND in_progress=1)",
        (json.dumps(native), session_key, model, native.get("segment"),
         json.dumps(previous) if previous is not None else None, session_key, turn_id),
    )
    c.commit()
    return cur.rowcount == 1


def codex_native_session(session_key: str) -> dict | None:
    row = _conn().execute("SELECT codex_native_session FROM session_meta WHERE session_key=?", (session_key,)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def save_codex_native_session(session_key: str, model: str, turn_id: int, segment: str | None,
                              native: dict | None, *, previous: dict | None) -> bool:
    c = _conn()
    cur = c.execute(
        "UPDATE session_meta SET codex_native_session=? WHERE session_key=? AND chosen_model=? "
        "AND json_extract(engine_context, '$.segment') IS ? AND json(codex_native_session) IS json(?) "
        "AND EXISTS (SELECT 1 FROM turns WHERE session_key=? AND id=? AND in_progress=1)",
        (json.dumps(native) if native is not None else None, session_key, model, segment,
         json.dumps(previous) if previous is not None else None, session_key, turn_id),
    )
    c.commit()
    return cur.rowcount == 1


def engine_context(session_key: str) -> dict:
    row = _conn().execute("SELECT engine_context FROM session_meta WHERE session_key=?", (session_key,)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def get_chat_engine(session_key: str) -> str:
    row = _conn().execute("SELECT chat_engine FROM session_meta WHERE session_key=?", (session_key,)).fetchone()
    return "free" if row and row[0] == "free" else "sdk"


def set_chat_engine(session_key: str, engine: str, model: str, *, carry: bool = True) -> None:
    """跨执行引擎只接已有的文字记录，不复用另一边的 SDK 会话。"""
    if engine not in ("sdk", "free"):
        raise ValueError("未知聊天引擎")
    if get_chat_engine(session_key) == engine:
        return
    c = _conn()
    cutoff = c.execute("SELECT COALESCE(MAX(id),0) FROM turns WHERE session_key=?", (session_key,)).fetchone()[0]
    previous = engine_context(session_key)
    floor = previous.get("floor", 0)
    if previous and not previous.get("carry"):
        floor = max(floor, previous.get("cutoff", 0))
    context = dict(segment=uuid.uuid4().hex, cutoff=cutoff, floor=floor if carry else cutoff, carry=carry)
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, chosen_model, chat_engine, engine_context) "
        "VALUES (?,0,?,?,?) ON CONFLICT(session_key) DO UPDATE SET "
        "chosen_model=excluded.chosen_model, chat_engine=excluded.chat_engine, engine_context=excluded.engine_context, "
        "sdk_session_id=NULL, ctx_tokens=0, ctx_window=0, ctx_cli_window=0, ctx_compact_threshold=0, checklist_json=NULL",
        (session_key, model, engine, json.dumps(context)),
    )
    c.commit()


_HANDOFF_CREDENTIAL = re.compile(
    r'(?i)\b(?:(?:bearer|basic)\s+|(?:api[_-]?key|password|passwd|[\w-]*token|secret)["\']?\s*[:=]\s*)["\']?\S{8,}'
)
_HANDOFF_CREDENTIAL_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/?#@]+@", re.I)


def engine_handoff(session_key: str, context: dict, *, keep_lark_links: bool = False) -> list[tuple[str, str]]:
    """只交接切换时点之前的近期聊天正文，不携带附件或工具记录。"""
    if not context.get("carry"):
        return []
    from ..tools.danger import redact_secrets

    c = _conn()
    rows = c.execute(
        "SELECT user_text, assistant_text FROM turns WHERE session_key=? AND id>? AND id<=? "
        "AND assistant_text!='' AND user_text!='' AND substr(user_text,1,1)!='/' AND failed=0 "
        "AND replay_excluded=0 AND in_progress=0 AND COALESCE(source_access,'{}')='{}' "
        "AND COALESCE(images,'[]') IN ('','[]') AND COALESCE(files,'[]') IN ('','[]') "
        "AND COALESCE(audios,'[]') IN ('','[]') AND COALESCE(videos,'[]') IN ('','[]') "
        "ORDER BY id DESC LIMIT 6",
        (session_key, max(_watermark(c, session_key), context["floor"]), context["cutoff"]),
    ).fetchall()
    result = []
    for user, assistant in reversed(rows):
        text = f"{user}\n{assistant}"
        if redact_secrets(text) != text or _HANDOFF_CREDENTIAL.search(text) or _HANDOFF_CREDENTIAL_URL.search(text):
            continue
        # 作品库的网站引用作为独立 URL 行追加到用户消息；旧轮次也没有单独的附件字段。
        user = "\n".join(line for line in user.splitlines()
                         if not re.fullmatch(r"https?://\S+", line.strip(), re.I)
                         or (keep_lark_links and re.fullmatch(
                             r"https://(?:[A-Za-z0-9-]+\.)*(?:feishu\.cn|larksuite\.com)"
                             r"/(?:base|wiki|sheets)/[A-Za-z0-9]+/?(?:\?(?:table|view|sheet)=[A-Za-z0-9]+"
                             r"(?:&(?:table|view|sheet)=[A-Za-z0-9]+)*)?", line.strip())))
        if user.strip():
            result.append((user[:300], assistant[:600]))
    return result


def latest_attachment_turn(session_key: str, *, floor: int) -> tuple | None:
    """最近一批即使正在处理或失败也占位，不能回退到更早的原件。"""
    c = _conn()
    return c.execute(
        "SELECT id,user_text,files,free_file_replay, "
        "(in_progress=0 AND failed=0 AND assistant_text!='' AND replay_excluded=1 "
        "AND COALESCE(source_access,'{}')='{}') "
        "FROM turns WHERE session_key=? AND id>? AND (free_file_replay IS NOT NULL OR "
        + " OR ".join(f"COALESCE({column},'[]') NOT IN ('','[]')" for column in ("files", "images", "audios", "videos"))
        + ") ORDER BY id DESC LIMIT 1", (session_key, max(_watermark(c, session_key), floor)),
    ).fetchone()


class AttachmentAnswer(NamedTuple):
    turn_id: int
    user_text: str
    answer: str
    provenance: str | None
    success: bool


def attachment_answer_at_head(session_key: str, *, floor: int, before_id: int | None = None) -> AttachmentAnswer | None:
    """先找实际上一轮，再由调用方判断可否引用；不跳过失败、受限或进行中轮。"""
    c = _conn()
    args = (session_key, max(_watermark(c, session_key), floor))
    bounds = ""
    if before_id is not None:
        bounds = " AND id<?"
        args += (before_id,)
    row = c.execute(
        "SELECT id,user_text,assistant_text,free_attachment_result, "
        "(in_progress=0 AND failed=0 AND assistant_text!='' AND COALESCE(source_access,'{}')='{}') "
        "FROM turns WHERE session_key=? AND id>? AND user_text!=''" + bounds
        + " ORDER BY id DESC LIMIT 1", args,
    ).fetchone()
    return AttachmentAnswer(*row) if row else None


def full_handoff_rows(session_key: str, *, floor: int, before_id: int | None,
                      limit: int | None = None, text_only: bool = False) -> list[tuple]:
    """只读当前会话的已保存聊天；旧工具流程和受限来源不跨引擎交接。"""
    with _db.read_connection():
        c = _conn()
        bounds = " AND id<?" if before_id is not None else ""
        params = (session_key, max(_watermark(c, session_key), floor))
        if before_id is not None:
            params += (before_id,)
        if text_only:
            bounds += " AND failed=0 AND assistant_text!='' AND substr(user_text,1,1)!='/'"
            for column in ("images", "files", "audios", "videos"):
                bounds += f" AND COALESCE({column},'[]') IN ('','[]')"
        order = " ORDER BY id" if limit is None else " ORDER BY id DESC LIMIT ?"
        rows = c.execute(
            "SELECT id, user_text, assistant_text, failed, images, files, audios, videos FROM turns "
            "WHERE session_key=? AND id>? AND in_progress=0 AND user_text!='' AND replay_excluded=0 "
            "AND COALESCE(source_access,'{}')='{}'" + bounds + order,
            params if limit is None else (*params, limit),
        ).fetchall()
        return rows if limit is None else rows[::-1]


def remote_task_handoff_rows(session_key: str, task_id: str, agent_id: str, source_access: dict,
                             *, limit: int) -> list[tuple[str, str]]:
    """用运行记录确认成功；旧任务的 failed 列无法区分失败草稿。"""
    if not session_key.startswith(("session:", "task:")) or source_access.get("remote_brain") is not True:
        return []
    from . import agents

    c = agents._conn()
    floor = max(_watermark(c, session_key), engine_context(session_key).get("floor", 0))
    rows = c.execute(
        "SELECT DISTINCT t.id,t.user_text,t.assistant_text,r.source_text_hash FROM turns t "
        "JOIN agent_runs r ON r.source_turn_id=t.id AND r.ts>=t.ts "
        "WHERE r.agent_id=? AND r.job_id=? AND r.status='success' AND r.source_text_hash IS NOT NULL "
        "AND t.session_key=? AND t.id>? AND t.source_access=? AND t.in_progress=0 AND t.failed=0 "
        "AND t.replay_excluded=0 AND t.user_text!='' AND t.assistant_text!='' "
        "AND substr(t.user_text,1,1)!='/' AND t.user_text NOT LIKE '⚙️[系统]%' "
        "AND COALESCE(t.images,'[]') IN ('','[]') AND COALESCE(t.files,'[]') IN ('','[]') "
        "AND COALESCE(t.audios,'[]') IN ('','[]') AND COALESCE(t.videos,'[]') IN ('','[]') ORDER BY t.id LIMIT ?",
        (agent_id, task_id, session_key, floor, json.dumps(source_access), limit),
    ).fetchall()
    # turns.id 可以复用，不能单凭 id (或旧库缺少的源指纹)认定是同一轮。
    return [(user, answer) for _, user, answer, digest in rows
            if hashlib.sha256((session_key + "\0" + answer).encode()).hexdigest() == digest]


def set_chosen_model(session_key: str, model: str, *, handoff: str = "", portable: bool = False,
                     new_sdk_session: str | None = None, task_handoff_route: str = "") -> None:
    """记住某会话用户选定的模型(下一轮要用哪个);/model 切换时写入,刷新/重启都不丢。

    如果模型确实发生变化,同时清掉 sdk_session_id —— 不同模型/供应商的 CLI
    transcript 不兼容,resume 旧 session 会延续旧模型的调用身份,导致"切换了
    模型仍然报旧模型的限额/429"。清掉后下一轮用历史 blob 起新会话,真正切到
    新模型。
    """
    c = _conn()
    row = c.execute(
        "SELECT chosen_model, last_error FROM session_meta WHERE session_key=?",
        (session_key,),
    ).fetchone()
    if handoff in ("recent", "fresh", "full", "isolated"):
        previous = engine_context(session_key)
        cutoff = c.execute(
            "SELECT COALESCE(MAX(id),0) FROM turns WHERE session_key=?", (session_key,)
        ).fetchone()[0]
        # 仅明确选择从头开始才移动永久水位；不合格的目标只隔离自己的会话段。
        floor = cutoff if handoff == "fresh" else previous.get("floor", 0)
        context = dict(segment=uuid.uuid4().hex, cutoff=cutoff, floor=floor, carry=handoff in ("recent", "full"))
        if task_handoff_route:
            context["task_handoff_route"] = task_handoff_route
        if handoff == "full":
            context["full"] = True
            if portable:
                context["portable"] = True
        if row and row[1]:  # 兼容旧版只记录最后一轮失败的会话
            c.execute("UPDATE turns SET failed=1 WHERE id=(SELECT MAX(id) FROM turns "
                      "WHERE session_key=? AND user_text!='')", (session_key,))
        c.execute(
            "INSERT INTO session_meta(session_key, engine_context) VALUES (?,?) "
            "ON CONFLICT(session_key) DO UPDATE SET engine_context=excluded.engine_context, "
            "ctx_tokens=0, ctx_window=0, checklist_json=NULL",
            (session_key, json.dumps(context)),
        )
    elif row and row[0] and any(
        row[0].startswith(prefix) != model.startswith(prefix) for prefix in ("agy-native:", "codex-native:")
    ):
        return  # 跨通道由网页切换入口登记新的会话段
    if row and row[0] != model:
        # 老会话没记模型时也不能确认旧 transcript 的身份，保守地走历史恢复。
        c.execute(
            "UPDATE session_meta SET sdk_session_id=NULL, ctx_cli_window=0, ctx_compact_threshold=0, "
            "ctx_tokens=CASE WHEN ? THEN 0 ELSE ctx_tokens END, "
            "ctx_window=CASE WHEN ? THEN 0 ELSE ctx_window END WHERE session_key=?",
            (model.startswith("agy-native:"), model.startswith("agy-native:"), session_key),
        )
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, chosen_model) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET chosen_model=excluded.chosen_model",
        (session_key, model),
    )
    if new_sdk_session:
        c.execute("UPDATE session_meta SET sdk_session_id=? WHERE session_key=?", (new_sdk_session, session_key))
    c.commit()


def model_preferences(session_key: str) -> dict:
    """按模型保留本会话的参数；空字符串也是明确的选择（例如关闭优先档）。"""
    row = _conn().execute(
        "SELECT model_preferences FROM session_meta WHERE session_key=?", (session_key,),
    ).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def set_model_preferences(session_key: str, model: str, options: dict) -> None:
    saved = model_preferences(session_key)
    saved[model] = {**saved.get(model, {}), **options}
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, model_preferences) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET model_preferences=excluded.model_preferences",
        (session_key, json.dumps(saved, ensure_ascii=False)),
    )
    c.commit()


def get_chosen_model(session_key: str) -> str:
    """会话选定的模型;没设过返回空串(调用方回落到 config.MODEL 默认)。"""
    row = _conn().execute(
        "SELECT chosen_model FROM session_meta WHERE session_key=?", (session_key,)
    ).fetchone()
    return (row[0] if row else "") or ""


def get_actual_model(session_key: str) -> str:
    """会话最近一轮真实执行模型(SDK 回报写入 model 列);尚未执行过返回空串。"""
    row = _conn().execute(
        "SELECT model FROM session_meta WHERE session_key=?", (session_key,)
    ).fetchone()
    return (row[0] if row else "") or ""


def backfill_chosen_models() -> None:
    """把"已经聊过、但从没显式 /model 选过"的老会话,按它们最后一轮实际用的模型
    (model 列)冻结成 chosen_model —— 在全局默认模型即将改变的那一刻调用,防止这些
    老会话在下一轮读到新默认、被悄悄带跑(缓存/上下文错位)。"""
    c = _conn()
    c.execute(
        "UPDATE session_meta SET chosen_model = model "
        "WHERE (chosen_model IS NULL OR chosen_model = '') "
        "AND model IS NOT NULL AND model != ''"
    )
    c.commit()


def get_sdk_session_id(session_key: str) -> str | None:
    """该会话上一轮拿到的 SDK 会话 id;下一轮用它 resume 真·多轮历史。无则 None(起新会话)。"""
    row = _conn().execute(
        "SELECT sdk_session_id FROM session_meta WHERE session_key=?", (session_key,)
    ).fetchone()
    return (row[0] if row else None) or None


def set_sdk_session_id(session_key: str, sid: str, *, expected_model: str | None = None) -> None:
    """记住本轮 SDK 会话 id；传入开跑时的模型选择，避免轮中切换后写回旧会话。"""
    if expected_model is not None and get_chosen_model(session_key) != expected_model:
        return
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, sdk_session_id) VALUES (?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET sdk_session_id=excluded.sdk_session_id",
        (session_key, sid),
    )
    c.commit()


def forget_sdk_session(session_key: str, sid: str, *, model: str) -> None:
    """只清除上游明确找不到的旧续接点，不覆盖并发切换。"""
    c = _conn()
    c.execute("UPDATE session_meta SET sdk_session_id=NULL WHERE session_key=? AND sdk_session_id=? AND chosen_model=?",
              (session_key, sid, model))
    c.commit()


def is_deleted_web_session(session_key: str) -> bool:
    return _conn().execute("SELECT 1 FROM deleted_web_sessions WHERE session_key=?", (session_key,)).fetchone() is not None


def delete_session(session_key: str, *, prevent_web_revival: bool = False) -> None:
    """彻底删掉一个会话(所有轮次 + 元数据 + 图片文件)。"""
    c = _conn()
    purge_session_images(c, session_key)  # 先清图片文件,再删轮次
    purge_session_audio(c, session_key)  # 音频同理
    purge_session_files(c, session_key)  # 通用附件同理
    purge_session_videos(c, session_key)  # 视频同理(体积最大,更不能留孤儿)
    c.execute("DELETE FROM turns WHERE session_key=?", (session_key,))
    c.execute("DELETE FROM session_meta WHERE session_key=?", (session_key,))
    c.execute("DELETE FROM session_archive_times WHERE session_key=?", (session_key,))
    if prevent_web_revival:
        c.execute("INSERT OR IGNORE INTO deleted_web_sessions(session_key) VALUES (?)", (session_key,))
    c.commit()


def set_conv_archived(session_key: str, archived: bool) -> None:
    """设置会话归档状态;若 session_meta 行不存在则先插入。"""
    c = _conn()
    c.execute(
        "INSERT INTO session_meta(session_key, watermark_id, archived) VALUES(?,0,?) "
        "ON CONFLICT(session_key) DO UPDATE SET archived=excluded.archived",
        (session_key, 1 if archived else 0),
    )
    if archived:
        c.execute("INSERT OR IGNORE INTO session_archive_times(session_key, archived_at) VALUES (?,?)",
                  (session_key, time.time()))
    else:
        c.execute("DELETE FROM session_archive_times WHERE session_key=?", (session_key,))
    c.commit()
