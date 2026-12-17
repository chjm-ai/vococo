"""网页待发送队列：只保存已接受的消息；发送回执不保留正文或附件。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from .base import AudioAttachment, FileAttachment, ImageAttachment, Incoming, VideoAttachment

_ATTACHMENTS = {"images": ImageAttachment, "audios": AudioAttachment,
                "files": FileAttachment, "videos": VideoAttachment}
_MAX_BYTES = 1024 ** 3
_MAX_PER_SESSION = 3
_MAX_ITEMS = 128
_RECEIPT_TTL = 86400
_RESTART_UNCERTAIN = "重启前的发送结果未确认，请核对聊天记录后再决定是否重新发送。"
_RETIRED_CHAT_ENGINE = "旧自研任务已停用，该消息保留但不会自动发送。"


class QueueFull(ValueError):
    pass


class WebOutbox:
    def __init__(self, path: Path):
        self.path = path
        self._initialized = False

    @contextmanager
    def _db(self):
        if not self._initialized:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            except FileExistsError:
                pass
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=FAST")
            if not self._initialized:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS outbox (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, session_key TEXT NOT NULL, request_id TEXT NOT NULL,
                        fingerprint TEXT NOT NULL, conv TEXT NOT NULL, text TEXT NOT NULL,
                        route TEXT NOT NULL, names TEXT NOT NULL, size INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'waiting', priority INTEGER NOT NULL DEFAULT 0,
                        error TEXT NOT NULL DEFAULT '', retryable INTEGER NOT NULL DEFAULT 0,
                        updated REAL NOT NULL, UNIQUE(session_key, request_id)
                    );
                    CREATE INDEX IF NOT EXISTS outbox_order ON outbox(session_key, priority DESC, id);
                    CREATE TABLE IF NOT EXISTS outbox_attachments (
                        message_id INTEGER NOT NULL REFERENCES outbox(id) ON DELETE CASCADE,
                        kind TEXT NOT NULL, media_type TEXT NOT NULL, filename TEXT NOT NULL,
                        transcript TEXT NOT NULL, data BLOB NOT NULL
                    );
                """)
                self._initialized = True
            yield db

    def receipt(self, key: str, request_id: str) -> str | None:
        with self._db() as db:
            row = db.execute("SELECT fingerprint FROM outbox WHERE session_key=? AND request_id=?",
                             (key, request_id)).fetchone()
        return row[0] if row else None

    def record_answer(self, key: str, conv: str, request_id: str, fingerprint: str) -> None:
        with self._db() as db:
            self._prune(db)
            db.execute("""INSERT INTO outbox(session_key,request_id,fingerprint,conv,text,route,names,size,status,updated)
                VALUES(?,?,?,?,'','','',0,'closed',?)""", (key, request_id, fingerprint, conv, time.time()))

    def _prune(self, db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM outbox WHERE status='closed' AND updated<?", (time.time() - _RECEIPT_TTL,))

    def add(self, key: str, request_id: str, fingerprint: str, message: Incoming, route: dict) -> None:
        attachments = [(kind, a.media_type, getattr(a, "filename", ""), getattr(a, "transcript", ""), a.data)
                       for kind in _ATTACHMENTS for a in getattr(message, kind)]
        size = len(message.text.encode()) + sum(len(data) + len(transcript.encode())
                                                for _, _, _, transcript, data in attachments)
        names = [name or "图片" for _, _, name, _, _ in attachments]
        with self._db() as db:
            self._prune(db)
            count, used = db.execute("SELECT count(*), coalesce(sum(size), 0) FROM outbox WHERE status!='closed'").fetchone()
            in_session = db.execute("SELECT count(*) FROM outbox WHERE session_key=? AND status IN ('waiting','failed') "
                                    "AND error!=?", (key, _RETIRED_CHAT_ENGINE)).fetchone()[0]
            if in_session >= _MAX_PER_SESSION or count >= _MAX_ITEMS or used + size > _MAX_BYTES:
                raise QueueFull("待发送队列已满，请等待发送或取消一条后再试。")
            cur = db.execute("""INSERT INTO outbox(session_key,request_id,fingerprint,conv,text,route,names,size,updated)
                VALUES(?,?,?,?,?,?,?,?,?)""", (key, request_id, fingerprint, message.chat_id, message.text,
                                               json.dumps(route), json.dumps(names), size, time.time()))
            db.executemany("INSERT INTO outbox_attachments VALUES(?,?,?,?,?,?)",
                           ((cur.lastrowid, *attachment) for attachment in attachments))

    def items(self, key: str) -> list[dict]:
        with self._db() as db:
            rows = db.execute("""SELECT request_id AS id, text, names, status, error, retryable FROM outbox
                WHERE session_key=? AND status IN ('waiting','failed','claimed') ORDER BY priority DESC, id""", (key,)).fetchall()
        return [{**dict(row), "names": json.loads(row["names"])} for row in rows]

    def ready_keys(self) -> list[str]:
        with self._db() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT session_key FROM outbox WHERE status='waiting'")]

    def has_waiting(self, key: str) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM outbox WHERE session_key=? AND status IN ('waiting','claimed','running') LIMIT 1",
                              (key,)).fetchone() is not None

    def head(self, key: str) -> sqlite3.Row | None:
        # 已封存的不明结果或退役消息不阻塞新消息，但仍作为旧记录保留。
        with self._db() as db:
            row = db.execute("""SELECT id, request_id, conv, text, route, status FROM outbox
                WHERE session_key=? AND status!='closed'
                    AND NOT (status='failed' AND retryable=0 AND error IN (?,?))
                ORDER BY priority DESC, id LIMIT 1""", (key, _RESTART_UNCERTAIN, _RETIRED_CHAT_ENGINE)).fetchone()
        return row if row and row["status"] == "waiting" else None

    def retire_chat_engine(self, key: str) -> None:
        with self._db() as db:
            db.execute("""UPDATE outbox SET status='failed', error=?, retryable=0
                WHERE session_key=? AND status IN ('waiting','failed') AND error!=?""",
                       (_RETIRED_CHAT_ENGINE, key, _RESTART_UNCERTAIN))

    def attachments(self, item_id: int) -> dict:
        found = {kind: [] for kind in _ATTACHMENTS}
        with self._db() as db:
            rows = db.execute("""SELECT kind, media_type, filename, transcript, data FROM outbox_attachments
                WHERE message_id=? ORDER BY rowid""", (item_id,))
            for kind, media_type, filename, transcript, data in rows:
                params = {"data": data, "media_type": media_type}
                if kind != "images":
                    params["filename"] = filename
                if kind == "audios":
                    params["transcript"] = transcript
                found[kind].append(_ATTACHMENTS[kind](**params))
        return found

    def claim(self, item_id: int) -> bool:
        with self._db() as db:
            return bool(db.execute("UPDATE outbox SET status='claimed' WHERE id=? AND status='waiting'", (item_id,)).rowcount)

    def mark_started(self, item_id: int) -> None:
        with self._db() as db:
            db.execute("UPDATE outbox SET status='running' WHERE id=? AND status='claimed'", (item_id,))

    def fail(self, item_id: int, error: str, *, retryable: bool = False) -> None:
        with self._db() as db:
            db.execute("UPDATE outbox SET status='failed', error=?, retryable=? WHERE id=? AND status='claimed'",
                       (error, retryable, item_id))

    def recover(self) -> None:
        # 崩溃时无法判定已领取的消息是否进了模型，宁可提示核对，也不自动重复执行。
        with self._db() as db:
            self._prune(db)
            db.execute("UPDATE outbox SET status='failed', error=?, retryable=0 WHERE status IN ('claimed','running')",
                       (_RESTART_UNCERTAIN,))

    def _close(self, db: sqlite3.Connection, item_id: int) -> None:
        db.execute("DELETE FROM outbox_attachments WHERE message_id=?", (item_id,))
        db.execute("""UPDATE outbox SET status='closed', text='', route='', names='', error='',
                   size=0, retryable=0, updated=? WHERE id=?""", (time.time(), item_id))

    def finish(self, item_id: int) -> None:
        with self._db() as db:
            self._close(db, item_id)

    def action(self, key: str, request_id: str, action: str) -> bool:
        with self._db() as db:
            row = db.execute("SELECT id,status,retryable FROM outbox WHERE session_key=? AND request_id=?",
                             (key, request_id)).fetchone()
            if not row or row["status"] not in {"waiting", "failed"}:
                return False
            if action == "cancel":
                self._close(db, row["id"])
                return True
            if action == "retry" and row["status"] == "failed" and row["retryable"]:
                return bool(db.execute("UPDATE outbox SET status='waiting',error='',retryable=0 WHERE id=?", (row["id"],)).rowcount)
            if action == "now" and row["status"] == "waiting":
                db.execute("UPDATE outbox SET priority=0 WHERE session_key=? AND priority!=0", (key,))
                db.execute("UPDATE outbox SET priority=1 WHERE id=?", (row["id"],))
                return True
        return False

    def discard_session(self, key: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM outbox WHERE session_key=?", (key,))
