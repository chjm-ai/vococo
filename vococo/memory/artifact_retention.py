"""聊天交付快照保留策略；到期只隐藏，宽限结束后清内容、保留卡片。"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import stat
import time

from ..config import ARTIFACT_RETENTION_FILE

_DAY = 86400
_PURGE_BUDGET = 128 * 1024**2
# 0 是普通回合，2 是无需重发的历史状态；两者仍须已结束。
_FINISHED = "t.in_progress=0 AND t.restart_recovery IN (0,2)"
_CONFIG_NAMES = frozenset("makefile gnumakefile dockerfile containerfile gemfile rakefile procfile justfile".split())
_EXTENSIONS = frozenset((
    "zip tar gz tgz bz2 tbz2 xz txz 7z rar zst tzst "
    "py pyi pyw ipynb js mjs cjs jsx ts tsx sh bash zsh fish bat ps1 rb php go rs c h cc cpp hpp cs java kt "
    "swift lua r sql css scss vue svelte json jsonl yaml yml toml xml ini cfg conf tf "
    "pdf doc docx odt rtf md markdown txt rst xls xlsx xlsm ods csv tsv ppt pptx odp htm html"
).split())
FIELDS = "a.id,a.filename,a.title,a.size,r.pinned,r.expired_at,r.purged"
JOIN = " LEFT JOIN artifact_retention r ON r.artifact_id=a.id "


def eligible(filename: str) -> bool:
    name = filename.lower()
    _, dot, suffix = name.rpartition(".")
    return name in _CONFIG_NAMES or bool(dot and suffix in _EXTENSIONS)


def card(row) -> dict:
    artifact_id, filename, title, size, pinned, expired_at, purged = row
    result = dict(id=artifact_id, filename=filename, title=title, size=size)
    if eligible(filename):
        result["retention"] = ("purged" if purged else "expired" if expired_at is not None
                               else "pinned" if pinned else "active")
    return result


def set_status(db: sqlite3.Connection, key: str, artifact_id: str, action: str) -> dict | None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(f"SELECT {FIELDS} FROM artifacts a {JOIN} JOIN turns t "
                         "ON t.id=a.turn_id AND t.session_key=a.session_key "
                         "WHERE a.id=? AND a.session_key=?", (artifact_id, key)).fetchone()
        if row is None:
            return None
        entry = card(row)
        if (action, entry.get("retention")) not in {
            ("pin", "active"), ("pin", "pinned"), ("unpin", "pinned"), ("restore", "expired"),
        }:
            raise ValueError("附件状态已变更，请刷新聊天后重试。")
        pinned = action != "unpin"
        db.execute("INSERT INTO artifact_retention(artifact_id,pinned) VALUES(?,?) "
                   "ON CONFLICT(artifact_id) DO UPDATE SET pinned=excluded.pinned,expired_at=NULL",
                   (artifact_id, pinned))
        entry["retention"] = "pinned" if pinned else "active"
        return entry


def _expire(db: sqlite3.Connection, now: float) -> tuple[int, int]:
    rows = db.execute("SELECT a.id,a.filename,a.size FROM artifacts a " + JOIN +
                      "JOIN turns t ON t.id=a.turn_id AND t.session_key=a.session_key "
                      "WHERE COALESCE(r.delivered_at,t.ts)<=? AND COALESCE(r.pinned,0)=0 "
                      "AND r.expired_at IS NULL AND " + _FINISHED,
                      (now - 30 * _DAY,))
    candidates = [(key, size) for key, filename, size in rows if eligible(filename)]
    db.executemany("INSERT INTO artifact_retention(artifact_id,expired_at) VALUES(?,?) "
                   "ON CONFLICT(artifact_id) DO UPDATE SET expired_at=excluded.expired_at",
                   ((key, now) for key, _ in candidates))
    return len(candidates), sum(size for _, size in candidates)


def _purge(db: sqlite3.Connection, now: float) -> tuple[int, int]:
    rows = db.execute("SELECT a.id,a.filename,a.size FROM artifact_retention r "
                      "JOIN artifacts a ON a.id=r.artifact_id JOIN turns t ON t.id=a.turn_id "
                      "AND t.session_key=a.session_key WHERE r.purged=0 AND r.pinned=0 AND r.expired_at<=? "
                      "AND " + _FINISHED + " ORDER BY r.expired_at,a.rowid",
                      (now - 14 * _DAY,)).fetchall()
    count = total = 0
    for key, filename, size in rows:
        if not eligible(filename) or size <= 0:
            continue
        if total + size > _PURGE_BUDGET:
            break  # 有界维护，不让积存快照在单次事务撑大 WAL 或长时间占写锁。
        db.execute("UPDATE artifacts SET content=X'' WHERE id=?", (key,))
        db.execute("UPDATE artifact_retention SET purged=1 WHERE artifact_id=?", (key,))
        count += 1
        total += size
    return count, total


def enabled(data: Path) -> bool:
    try:
        marker = (data / ARTIFACT_RETENTION_FILE).lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(marker.st_mode) and marker.st_nlink == 1


def maintain(data: Path, now: float | None = None) -> dict:
    if not enabled(data):
        return {}
    path = data / "state.db"
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("附件快照账本路径异常")
    now = time.time() if now is None else now
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not enabled(data):
            return {}
        purged, purged_bytes = _purge(db, now)
        expired, expired_bytes = _expire(db, now)
    return dict(expired=expired, expired_bytes=expired_bytes, purged=purged, purged_bytes=purged_bytes)
