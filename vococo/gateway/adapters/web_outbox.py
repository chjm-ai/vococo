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
_MAX_RECOVERIES = 2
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
                columns = {row[1] for row in db.execute("PRAGMA table_info(outbox)")}
                if "recovery_of" not in columns:
                    db.execute("ALTER TABLE outbox ADD COLUMN recovery_of INTEGER")
                if "linked_claim" not in columns:
                    db.execute("ALTER TABLE outbox ADD COLUMN linked_claim INTEGER NOT NULL DEFAULT 0")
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
                                    "AND error NOT IN (?,?)", (key, _RETIRED_CHAT_ENGINE, _RESTART_UNCERTAIN)).fetchone()[0]
            if in_session >= _MAX_PER_SESSION or count >= _MAX_ITEMS or used + size > _MAX_BYTES:
                raise QueueFull("待发送队列已满，请等待发送或取消一条后再试。")
            cur = db.execute("""INSERT INTO outbox(session_key,request_id,fingerprint,conv,text,route,names,size,updated)
                VALUES(?,?,?,?,?,?,?,?,?)""", (key, request_id, fingerprint, message.chat_id, message.text,
                                               json.dumps(route), json.dumps(names), size, time.time()))
            db.executemany("INSERT INTO outbox_attachments VALUES(?,?,?,?,?,?)",
                           ((cur.lastrowid, *attachment) for attachment in attachments))
            self._manual_waiting(db, key, cur.lastrowid)

    def _manual_waiting(self, db: sqlite3.Connection, key: str, item_id: int) -> None:
        if not self._merge_recovery_copies(db, item_id):
            self._supersede_recovery(db, key)

    @staticmethod
    def _supersede_recovery(db: sqlite3.Connection, key: str) -> None:
        # 新指令改变了上下文，保留原件供核对，但不能在新指令之后再自动执行旧指令。
        db.execute("UPDATE outbox SET recovery_of=NULL,priority=0 WHERE session_key=? "
                   "AND status='failed' AND recovery_of IS NOT NULL", (key,))

    def _merge_recovery_copies(self, db: sqlite3.Connection, item_id: int | None = None) -> bool:
        # 仅合并重发原件的副本。保留两个请求的回执，不合并普通消息之间的重复文本。
        pairs = db.execute("""SELECT w.id AS copy_id,r.id,r.session_key,r.status,r.recovery_of,r.text,r.route,r.names
            FROM outbox w JOIN outbox r ON r.session_key=w.session_key AND r.conv=w.conv AND r.recovery_of IS NOT NULL
            WHERE w.status='waiting' AND (? IS NULL OR w.id=?) AND w.size=r.size
              AND w.text=r.text AND w.route=r.route AND w.names=r.names ORDER BY w.id""", (item_id, item_id)).fetchall()
        merged = False
        for row in pairs:
            # 中间还有别的指令时，同文可能是对下一轮的追问。
            earlier = db.execute("SELECT 1 FROM outbox WHERE session_key=? AND status='waiting' AND id<? LIMIT 1",
                                 (row["session_key"], row["copy_id"])).fetchone()
            if earlier or not self._can_merge_recovery(row):
                continue
            if self._attachments_match(db, row["copy_id"], row["id"], len(json.loads(row["names"]))):
                self._close(db, row["copy_id"])
                merged = True
        return merged

    @staticmethod
    def _can_merge_recovery(row: sqlite3.Row) -> bool:
        from ...core import tasks
        from ...memory import session_store
        from .. import core

        if row["status"] == "running":
            return True
        key = row["session_key"]
        task = tasks.task_for_session(key)
        model = json.loads(row["route"])["model"]
        return core.supports_web_resend(task) and session_store.can_resend_outbox(
            key, row["id"], row["recovery_of"], row["text"], core.sdk_route_fingerprint(model), task=task,
        )

    @staticmethod
    def _attachments_match(db: sqlite3.Connection, left: int, right: int, count: int) -> bool:
        query = """SELECT kind,media_type,filename,transcript,data FROM outbox_attachments
                   WHERE message_id=? ORDER BY rowid"""
        a, b = db.execute(query, (left,)), db.execute(query, (right,))
        for _ in range(count):
            row = a.fetchone()
            if row is None or row != b.fetchone():
                return False
        return a.fetchone() is None and b.fetchone() is None

    def items(self, key: str) -> list[dict]:
        with self._db() as db:
            rows = db.execute("""SELECT request_id AS id, text, names,
                CASE WHEN status='failed' AND recovery_of IS NOT NULL THEN 'waiting' ELSE status END AS status,
                CASE WHEN recovery_of IS NOT NULL THEN '' ELSE error END AS error, retryable,
                recovery_of IS NOT NULL AS recovery FROM outbox
                WHERE session_key=? AND status IN ('waiting','failed','claimed') ORDER BY priority DESC, id""", (key,)).fetchall()
        return [{**dict(row), "names": json.loads(row["names"])} for row in rows]

    def ready_keys(self) -> list[str]:
        with self._db() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT session_key FROM outbox "
                                                "WHERE status='waiting' OR (status='failed' AND recovery_of IS NOT NULL)")]

    def has_waiting(self, key: str) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM outbox WHERE session_key=? AND "
                              "(status IN ('waiting','claimed','running') OR "
                              "(status='failed' AND recovery_of IS NOT NULL)) LIMIT 1",
                              (key,)).fetchone() is not None

    def head(self, key: str) -> sqlite3.Row | None:
        # 已封存的不明结果或退役消息不阻塞新消息，但仍作为旧记录保留。
        with self._db() as db:
            row = db.execute("""SELECT id, request_id, conv, text, route, names, status, recovery_of FROM outbox
                WHERE session_key=? AND status!='closed'
                    AND NOT (status='failed' AND retryable=0 AND recovery_of IS NULL AND error IN (?,?))
                ORDER BY priority DESC, (status='failed' AND recovery_of IS NOT NULL) DESC, id LIMIT 1""",
                (key, _RESTART_UNCERTAIN, _RETIRED_CHAT_ENGINE)).fetchone()
        return row if row and (row["status"] == "waiting"
                               or row["status"] == "failed" and row["recovery_of"] is not None) else None

    def retire_chat_engine(self, key: str) -> None:
        with self._db() as db:
            db.execute("""UPDATE outbox SET status='failed', error=?, retryable=0,recovery_of=NULL
                WHERE session_key=? AND status IN ('waiting','failed') AND (error!=? OR recovery_of IS NOT NULL)""",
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

    def claim(self, item_id: int, *, linked: bool = False) -> bool:
        with self._db() as db:
            # 检查名额和领取是同一次写入；没有名额时仍可取消，也不占网关的待派发计数。
            return bool(db.execute("""UPDATE outbox SET status='claimed',linked_claim=? WHERE id=? AND
                (status='waiting' OR (status='failed' AND recovery_of IS NOT NULL AND
                    (SELECT count(*) FROM outbox WHERE recovery_of IS NOT NULL
                     AND status IN ('claimed','running')) < ?))""",
                (int(linked), item_id, _MAX_RECOVERIES)).rowcount)

    def mark_started(self, item_id: int) -> None:
        with self._db() as db:
            db.execute("UPDATE outbox SET status='running' WHERE id=? AND status='claimed'", (item_id,))

    def fail(self, item_id: int, error: str, *, retryable: bool = False) -> None:
        with self._db() as db:
            db.execute("""UPDATE outbox SET status='failed',
                error=CASE WHEN recovery_of IS NOT NULL THEN ? ELSE ? END,
                retryable=CASE WHEN recovery_of IS NOT NULL THEN 0 ELSE ? END,recovery_of=NULL,linked_claim=0
                WHERE id=? AND status='claimed'""", (_RESTART_UNCERTAIN, error, retryable, item_id))

    def recover(self) -> int:
        """网关收尾中断轮之后执行；根据聊天库已登记的原轮而不是队列状态猜测。"""
        from ...memory import session_store

        scheduled = 0
        with self._db() as db:
            self._prune(db)
            rows = db.execute("SELECT id,session_key,status,linked_claim,recovery_of FROM outbox "
                              "WHERE status IN ('claimed','running')").fetchall()
            for item_id, key, status, linked_claim, previous_recovery in rows:
                state, original = session_store.outbox_restart_state(key, item_id)
                if linked_claim and status == "claimed" and original is None and previous_recovery is None:
                    # 新版直到轮次关联入库才调用模型；尚无轮次意味着这次未发送。
                    db.execute("UPDATE outbox SET status='waiting',linked_claim=0 WHERE id=?", (item_id,))
                    continue
                if state == "finished":
                    self._close(db, item_id)
                    continue
                # 用旧版可识别的失败状态留存，回滚到旧代码不会意外重发。
                recovery_of = original if state == "interrupted" else None
                db.execute("UPDATE outbox SET status='failed',error=?,retryable=0,recovery_of=?,linked_claim=0 WHERE id=?",
                           (_RESTART_UNCERTAIN, recovery_of, item_id))
                scheduled += int(recovery_of is not None)
            self._merge_recovery_copies(db)
        return scheduled

    def _close(self, db: sqlite3.Connection, item_id: int) -> None:
        db.execute("DELETE FROM outbox_attachments WHERE message_id=?", (item_id,))
        db.execute("""UPDATE outbox SET status='closed', text='', route='', names='', error='',
                   size=0, retryable=0, recovery_of=NULL, linked_claim=0, updated=? WHERE id=?""", (time.time(), item_id))

    def finish(self, item_id: int) -> None:
        with self._db() as db:
            self._close(db, item_id)

    def action(self, key: str, request_id: str, action: str) -> bool:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,status,retryable FROM outbox WHERE session_key=? AND request_id=?",
                             (key, request_id)).fetchone()
            if not row or row["status"] not in {"waiting", "failed"}:
                return False
            if action == "cancel":
                self._close(db, row["id"])
                return True
            if action == "retry" and row["status"] == "failed" and row["retryable"]:
                db.execute("UPDATE outbox SET status='waiting',error='',retryable=0 WHERE id=?", (row["id"],))
                self._manual_waiting(db, key, row["id"])
                return True
            if action == "now" and row["status"] == "waiting":
                self._supersede_recovery(db, key)
                db.execute("UPDATE outbox SET priority=0 WHERE session_key=? AND priority!=0", (key,))
                db.execute("UPDATE outbox SET priority=1 WHERE id=?", (row["id"],))
                return True
        return False

    def discard_session(self, key: str) -> None:
        with self._db() as db:
            db.execute("DELETE FROM outbox WHERE session_key=?", (key,))
