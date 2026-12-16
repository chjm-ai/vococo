"""自研副作用操作账本。只记摘要与宿主回执，不存参数原文，也不重放。"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field

from . import _db, session_store


class OperationStopped(ValueError):
    pass


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def interrupt(c, where: str = "1=1", params: tuple = ()) -> None:
    c.execute("UPDATE free_operations SET state='not_run', evidence='执行前中断' "
              "WHERE state IN ('intent','prepared','approved') AND " + where, params)
    c.execute("UPDATE free_operations SET state='unknown', evidence='开始后未收到终态回执' "
              "WHERE state='executing' AND " + where, params)


def _evidence(c, key, execution_id) -> list[dict]:
    rows = c.execute("SELECT id,tool,state,evidence FROM free_operations WHERE session_key=? AND execution_id=? "
                     "ORDER BY rowid", (key, execution_id)).fetchall()
    return [dict(zip(("operation", "tool", "state", "evidence"), row)) for row in rows]


def _checkpoint(c, key, turn_id, execution_id, extra) -> None:
    receipts = _evidence(c, key, execution_id)
    unknown = any(row["state"] == "unknown" for row in receipts)
    next_step = ("只读核对结果不明的目标，不重做" if unknown else
                 "核对已有回执，人工决定剩余事项" if extra["status"] != "running" else "仅继续当前轮计划")
    state = dict(extra, receipts=receipts, next_step=next_step)
    c.execute("UPDATE turns SET free_checkpoint=? WHERE id=? AND session_key=? AND free_execution_id=? AND in_progress=1",
              (json.dumps(state, ensure_ascii=False), turn_id, key, execution_id))


def checkpoint_tokens(key, turn_id, execution_id) -> int:
    row = _db.conn().execute("SELECT free_checkpoint FROM turns WHERE session_key=? AND id=? AND free_execution_id=?",
                             (key, turn_id, execution_id)).fetchone()
    return int(json.loads(row[0]).get("tokens", 0)) if row and row[0] else 0


def expected_file_digest(key: str, identifier: str, path: str, before_turn: int) -> str | None:
    row = _db.conn().execute(
        "SELECT expected_file_digest FROM free_operations WHERE id=? AND session_key=? AND kind='file' "
        "AND state='unknown' AND target_digest=? AND turn_id<?",
        (identifier, key, digest(path), before_turn),
    ).fetchone()
    return row[0] if row else None


def unconfirmed(key, turn_id) -> bool:
    return _db.conn().execute(
        "SELECT 1 FROM turns t JOIN free_operations o ON o.session_key=t.session_key "
        "AND o.execution_id=t.free_execution_id WHERE t.session_key=? AND t.id=? "
        "AND o.state IN ('executing','unknown') LIMIT 1", (key, turn_id),
    ).fetchone() is not None


def recover(c) -> dict[tuple[int, str], list[str]]:
    interrupt(c)
    outcomes = {}
    for turn_id, key, execution_id, prior in c.execute(
        "SELECT id,session_key,free_execution_id,free_checkpoint FROM turns "
        "WHERE in_progress=1 AND free_execution_id IS NOT NULL"
    ).fetchall():
        state = json.loads(prior) if prior else {}
        _checkpoint(c, key, turn_id, execution_id, dict(state, status="interrupted"))
        outcomes[turn_id, key] = [row["operation"] for row in _evidence(c, key, execution_id) if row["state"] == "unknown"]
    return outcomes


@dataclass
class Execution:
    key: str
    turn_id: int
    identifier: str
    segment: str
    chosen_model: str
    revisions: dict[str, int] = field(default_factory=dict)
    needs_check: bool = False

    @classmethod
    def begin(cls, key, turn_id, execution_id=None):
        identifier = execution_id or uuid.uuid4().hex
        if (session_store.get_chat_engine(key) != "free" or session_store.latest_user_turn_id(key) != turn_id
                or not session_store.has_live_manual_turn(key, turn_id)):
            raise OperationStopped("当前不是可执行工具的自研人工轮。")
        c = _db.conn()
        with c:
            result = c.execute("UPDATE turns SET free_execution_id=?, retry_model=NULL WHERE session_key=? AND id=? "
                               "AND in_progress=1 AND free_execution_id IS NULL", (identifier, key, turn_id))
            if result.rowcount != 1:
                raise OperationStopped("原轮已结束或已经领取执行。")
            interrupt(c, "session_key=? AND execution_id!=?", (key, identifier))
        return cls(key, turn_id, identifier, session_store.engine_context(key).get("segment"),
                   session_store.get_chosen_model(key))

    def active(self) -> bool:
        return (session_store.get_chat_engine(self.key) == "free"
                and session_store.engine_context(self.key).get("segment") == self.segment
                and session_store.get_chosen_model(self.key) == self.chosen_model
                and session_store.latest_user_turn_id(self.key) == self.turn_id
                and _db.conn().execute("SELECT 1 FROM turns WHERE session_key=? AND id=? AND free_execution_id=? "
                                       "AND in_progress=1", (self.key, self.turn_id, self.identifier)).fetchone() is not None)

    def require_active(self):
        if not self.active():
            raise OperationStopped("执行已取消、被新轮取代或模型已切换，不继续操作。")

    def open(self, tool, kind, args) -> Operation:
        self.require_active()
        operation = Operation(self, uuid.uuid4().hex, tool, kind, digest(args))
        c = _db.conn()
        with c:
            c.execute("INSERT INTO free_operations(id,session_key,turn_id,execution_id,tool,kind,intent_digest,state) "
                      "VALUES(?,?,?,?,?,?,?,'intent')", (operation.identifier, self.key, self.turn_id,
                                                        self.identifier, tool, kind, operation.intent_digest))
        return operation

    def checkpoint(self, status, *, tokens, seconds, token_cap, seconds_cap):
        if not self.active():
            return
        c = _db.conn()
        with c:
            if status != "running":
                interrupt(c, "session_key=? AND execution_id=?", (self.key, self.identifier))
            _checkpoint(c, self.key, self.turn_id, self.identifier,
                        dict(status=status, tokens=tokens, seconds=round(seconds, 2),
                             token_cap=token_cap, seconds_cap=seconds_cap))


@dataclass
class Operation:
    execution: Execution
    identifier: str
    tool: str
    kind: str
    intent_digest: str
    scope: str = ""
    state: str = "intent"
    prior_confirmed: bool = False

    def _update(self, state: str, sql: str = "", params: tuple = ()):
        c = _db.conn()
        with c:
            result = c.execute("UPDATE free_operations SET state=?" + sql + " WHERE id=? AND state=?",
                               (state, *params, self.identifier, self.state))
            if result.rowcount != 1:
                raise OperationStopped("宿主操作已结束，不使用旧批准或旧回执。")
        self.state = state

    def prepare(self, target, version, *, scope=None, canonical_args=None, approval_detail=None):
        self.execution.require_active()
        if self.state != "intent":
            raise OperationStopped("同一宿主操作不能重新绑定目标。")
        target = digest(target)
        self.scope = digest(scope) if scope is not None else target
        revision = self.execution.revisions.get(self.scope, 0)
        version = digest([version, revision if self.kind == "command" else None])
        replay_digest = digest(canonical_args) if canonical_args is not None else self.intent_digest
        if prior := self._prior(target, version, replay_digest):
            self._update("not_run", ", evidence=?", (f"已有操作 {prior[0]}，未重复执行",))
            if prior[1] in ("unknown", "executing"):
                self.execution.needs_check = True
                raise OperationStopped(f"原操作 {prior[0]} 结果不明；先只读核对，不重复执行。")
            self.prior_confirmed = prior[1] == "confirmed"
            status = "成功" if self.prior_confirmed else "失败"
            raise OperationStopped(f"同轮已有操作 {prior[0]} 的{status}回执，未重复执行。{prior[2]}")
        self._update("prepared", ", target_digest=?, target_version=?, replay_digest=?, approval_digest=?",
                     (target, version, replay_digest, digest(approval_detail)))

    def _prior(self, target, version, replay_digest):
        return _db.conn().execute(
            "SELECT id,state,evidence FROM free_operations WHERE session_key=? AND target_digest=? "
            "AND ((tool=? AND replay_digest=?) OR (? AND kind='mcp_write' "
            "AND (state IN ('unknown','executing') OR replay_digest=?))) "
            "AND (state IN ('unknown','executing') OR (execution_id=? AND state IN ('confirmed','failed') "
            "AND kind!='repository' AND (kind IN ('create','mcp_write') OR target_version=?))) "
            "ORDER BY (state IN ('unknown','executing')) DESC, rowid DESC LIMIT 1",
            (self.execution.key, target, self.tool, replay_digest, self.kind == "mcp_write", replay_digest,
             self.execution.identifier, version),
        ).fetchone()

    def approve(self):
        self.execution.require_active()
        if self.state != "prepared":
            raise OperationStopped("目标尚未绑定，未登记批准。")
        self._update("approved", ", approved_at=?", (time.time(),))

    def start(self):
        self.execution.require_active()
        if self.state != "approved":
            raise OperationStopped("没有本次操作的批准，未执行。")
        self._update("executing", ", started_at=?", (time.time(),))

    def expect_file(self, text: str) -> None:
        self.execution.require_active()
        if self.state != "executing" or self.kind != "file":
            raise OperationStopped("只有已批准的当前文件操作可以登记预期内容。")
        self._update("executing", ", expected_file_digest=?", (digest(text),))

    def receipt(self, ok: bool, evidence: str = ""):
        self.execution.require_active()
        if self.state != "executing":
            raise OperationStopped("不是已开始的操作，不能登记终态回执。")
        self._update("confirmed" if ok else "failed", ", evidence=?", (evidence,))
        if ok and self.kind == "file":
            revisions = self.execution.revisions
            revisions[self.scope] = revisions.get(self.scope, 0) + 1

    def settle(self):
        if self.state not in ("intent", "prepared", "approved", "executing"):
            return
        if not self.execution.active():
            return  # 新执行或启动恢复会收尾；旧执行不补写确认结果。
        if self.state == "executing":
            self.execution.needs_check = True
            self._update("unknown", ", evidence=?", ("开始后未收到终态回执",))
        else:
            self._update("not_run", ", evidence=?", ("未到执行边界",))
