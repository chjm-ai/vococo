"""退役自研任务的历史回执保留，升级时不再执行。"""
import json

from vococo.memory import session_store


def test_old_operation_history_kept_without_restart_replay(isolated):
    key = "session:legacy-operations"
    session_store.set_chat_engine(key, "free", "deepseek-flash")
    turn_id = session_store.start_turn(key, "旧任务")
    db = session_store._conn()
    with db:
        db.execute("UPDATE turns SET free_execution_id='fixture' WHERE id=?", (turn_id,))
        db.executemany(
            "INSERT INTO free_operations(id,session_key,execution_id,turn_id,tool,kind,intent_digest,state) "
            "VALUES (?,?,'fixture',?,'edit_file','file','fixture',?)",
            [(name, key, turn_id, name) for name in ("approved", "executing", "confirmed")],
        )
    recovered = session_store.recover_interrupted_turns()
    assert [row["turn_id"] for row in recovered] == [turn_id]
    body, checkpoint = db.execute("SELECT assistant_text,free_checkpoint FROM turns WHERE id=?", (turn_id,)).fetchone()
    assert "结果不明" in body and "操作 ID：executing" in body
    receipt = json.loads(checkpoint)
    assert receipt["status"] == "interrupted"
    assert [row["state"] for row in receipt["receipts"]] == ["not_run", "unknown", "confirmed"]
    assert not session_store.recover_interrupted_turns()
