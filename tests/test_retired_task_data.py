"""旧自研任务的账本只作为历史数据留存，不再由运行时维护。"""
from vococo.memory import session_store


def test_new_database_does_not_create_retired_task_ledger(isolated):
    db = session_store._conn()
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='free_operations'").fetchone()
    columns = {row[1] for row in db.execute("PRAGMA table_info(turns)")}
    assert not columns.intersection({"free_execution_id", "free_checkpoint"})


def test_recovery_leaves_old_task_ledger_untouched(isolated):
    key = "session:legacy-operations"
    session_store.set_chat_engine(key, "free", "deepseek-flash")
    turn_id = session_store.start_turn(key, "旧任务")
    db = session_store._conn()
    with db:
        db.execute("CREATE TABLE free_operations (turn_id INTEGER, state TEXT)")
        db.execute("INSERT INTO free_operations VALUES (?, 'executing')", (turn_id,))
    recovered = session_store.recover_interrupted_turns()
    assert [row["turn_id"] for row in recovered] == [turn_id]
    assert "不要直接重试" in session_store.load_history(key)[-1]["assistant"]
    assert db.execute("SELECT state FROM free_operations").fetchone() == ("executing",)
    assert not session_store.recover_interrupted_turns()
