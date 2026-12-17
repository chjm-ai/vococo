"""旧自研任务的历史回执兼容：封存中断状态，不再执行或重放。"""
import json


def _evidence(c, key, execution_id) -> list[dict]:
    rows = c.execute("SELECT id,tool,state,evidence FROM free_operations WHERE session_key=? AND execution_id=? "
                     "ORDER BY rowid", (key, execution_id)).fetchall()
    return [dict(zip(("operation", "tool", "state", "evidence"), row)) for row in rows]


def recover(c) -> dict[tuple[int, str], list[str]]:
    c.execute("UPDATE free_operations SET state='not_run', evidence='执行前中断' "
              "WHERE state IN ('intent','prepared','approved')")
    c.execute("UPDATE free_operations SET state='unknown', evidence='开始后未收到终态回执' "
              "WHERE state='executing'")
    outcomes = {}
    for turn_id, key, execution_id, prior in c.execute(
        "SELECT id,session_key,free_execution_id,free_checkpoint FROM turns "
        "WHERE in_progress=1 AND free_execution_id IS NOT NULL"
    ).fetchall():
        receipts = _evidence(c, key, execution_id)
        unknown = [row["operation"] for row in receipts if row["state"] == "unknown"]
        state = dict(json.loads(prior) if prior else {}, status="interrupted", receipts=receipts,
                     next_step="只读核对结果不明的目标，不重做" if unknown else "核对已有回执，人工决定剩余事项")
        c.execute("UPDATE turns SET free_checkpoint=? WHERE id=? AND session_key=? AND free_execution_id=? AND in_progress=1",
                  (json.dumps(state, ensure_ascii=False), turn_id, key, execution_id))
        outcomes[turn_id, key] = unknown
    return outcomes
