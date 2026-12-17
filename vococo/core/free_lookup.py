"""自研聊天只查当前执行段可复用的原话和附件名称。"""
import json
from pathlib import PurePath

from ..memory import session_store
from . import free_attachments


def _excerpt(text: str, query: str) -> str:
    position = text.casefold().find(query)
    if position < 0:
        return ""
    lo, hi = max(0, position - 160), min(len(text), position + len(query) + 200)
    return ("…" if lo else "") + text[lo:hi] + ("…" if hi < len(text) else "")


def _latest_names(key, turn_id, model, context, floor, query, safe_text) -> list[dict]:
    row = session_store.latest_attachment_turn(key, floor=floor)
    if not row or row[0] >= turn_id or not row[-1] or not row[2] or not row[3]:
        return []
    try:
        stamp, entries = json.loads(row[3]), json.loads(row[2])
        if stamp["model"] != model or stamp["segment"] != context["segment"] or not isinstance(entries, list):
            return []
        free_attachments.check_originals(row)
        names = [entry.get("name", "") for entry in entries[:8]]
    except (TypeError, KeyError, AttributeError, ValueError):
        return []
    return [{"turn": row[0], "file_name": name} for name in names
            if isinstance(name, str) and len(name) <= 160 and PurePath(name).name == name
            and "\\" not in name and query in name.casefold() and safe_text(name)]


def find(key, turn_id, model, context, query, *, include_files, safe_text) -> dict:
    floor = max(context.get("floor", 0), context.get("cutoff", 0))
    query = query.strip().casefold()
    rows = session_store.full_handoff_rows(key, floor=floor, before_id=turn_id, limit=64, text_only=True)
    matches = []
    for identifier, user, answer, *_ in reversed(rows):
        if not safe_text(user) or not safe_text(answer):
            continue
        u, a = _excerpt(user, query), _excerpt(answer, query)
        if u or a:
            matches.append({"turn": identifier, "user_match": u, "answer_match": a})
        if len(matches) >= 5:
            break
    files = _latest_names(key, turn_id, model, context, floor, query, safe_text) if include_files else []
    return {"scope": "当前会话的当前模型段，最多回查 64 条可重用文字轮和最近一批可复用文件名；不返回文件路径。",
            "matches": matches, "files": files}
