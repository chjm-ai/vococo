"""自研副作用只在隔离库、合成副本和假命令执行器中做中断回归。"""
import asyncio
import json
import threading
from unittest.mock import AsyncMock

import pytest

from vococo.core import free_engine, free_tools
from vococo.gateway import codex_tools
from vococo.memory import chats, free_operations, session_store

MODEL = "deepseek-flash"
COMMAND = {"command": "synthetic-test-command", "cwd": "."}


def _turn(key):
    turn_id = session_store.start_turn(key, "核对合成副本")
    return free_engine.Turn(MODEL, execution=free_operations.Execution.begin(key, turn_id))


@pytest.fixture
def harness(isolated, monkeypatch):
    key = chats.create("general")["key"]
    session_store.set_chat_engine(key, "free", MODEL)
    monkeypatch.setattr(chats, "mode", lambda _: "task")
    root = isolated / "synthetic-copy"
    root.mkdir()
    tools = free_tools.Tools(key, str(root))
    monkeypatch.setattr(tools.code, "_roots", lambda: {root})
    monkeypatch.setattr(tools.code, "_prepared", AsyncMock(return_value=root))
    monkeypatch.setattr(tools.code, "_approve", AsyncMock())
    return key, tools, root


def rows(key):
    return session_store._conn().execute(
        "SELECT id,state,approved_at,started_at,target_version,approval_digest,execution_id,evidence "
        "FROM free_operations WHERE session_key=? ORDER BY rowid", (key,),
    ).fetchall()


@pytest.mark.anyio
async def test_command_duplicate_uses_receipt_but_same_test_reruns_after_host_edit(harness, monkeypatch):
    key, tools, root = harness
    turn = _turn(key)
    source = root / "fixture.txt"
    source.write_text("before")
    seen = []

    async def fake_test(_root, _cwd, command, *, before_spawn):
        assert command == COMMAND["command"]
        before_spawn()
        assert rows(key)[-1][1] == "executing"
        seen.append(source.read_text())
        (root / "test-output").write_text("独立产物")
        ok = seen[-1] == "after"
        return ok, f"退出码 {int(not ok)}\n合成结果"

    monkeypatch.setattr(codex_tools, "_run_command", fake_test)
    assert (await turn.invoke(tools, "run_command", COMMAND))[0] is False
    ok, repeat = await turn.invoke(tools, "run_command", {**COMMAND, "cwd": str(root)})
    assert not ok and "未重复执行" in repeat
    assert (await turn.invoke(tools, "edit_file", {"path": "fixture.txt", "old_text": "before", "new_text": "after"}))[0]
    assert (await turn.invoke(tools, "run_command", COMMAND))[0]
    turn.checkpoint("model_stopped")
    first, duplicate, edit, second = rows(key)
    assert [r[1] for r in (first, duplicate, edit, second)] == ["failed", "not_run", "confirmed", "confirmed"]
    assert first[4] != second[4] and first[5] == second[5] == free_operations.digest({"command": COMMAND["command"]})
    assert first[2] and first[3] and not duplicate[2] and not duplicate[3]
    assert first[-1] == "退出码 1" and second[-1] == "退出码 0"
    assert tools.code._approve.await_count == 3 and seen == ["before", "after"]
    serialized = session_store._conn().execute("SELECT free_checkpoint FROM turns WHERE id=?",
                                               (turn.execution.turn_id,)).fetchone()[0]
    assert COMMAND["command"] not in serialized and "合成结果" not in serialized
    checkpoint = json.loads(serialized)
    assert checkpoint["status"] == "model_stopped" and checkpoint["receipts"][-1]["operation"] == second[0]


@pytest.mark.anyio
async def test_unavailable_sandbox_is_approved_but_not_started(harness, monkeypatch):
    from vococo.gateway import codex_native

    key, tools, _ = harness
    turn = _turn(key)
    monkeypatch.setattr(codex_native, "cli_binary", lambda: None)
    ok, note = await turn.invoke(tools, "run_command", COMMAND)
    assert not ok and "没有可用的 Codex 命令沙箱" in note
    _, state, approved, started, *_ = rows(key)[0]
    assert state == "not_run" and approved is not None and started is None

    async def fake_sandbox(*args, before_spawn):
        before_spawn()
        return True, "退出码 0"

    monkeypatch.setattr(codex_tools, "_run_command", fake_sandbox)
    assert (await turn.invoke(tools, "run_command", COMMAND))[0]
    assert tools.code._approve.await_count == 2


@pytest.mark.anyio
async def test_edit_back_to_prior_value_still_applies_on_new_target_version(harness):
    key, tools, root = harness
    turn = _turn(key)
    file = root / "fixture.txt"
    file.write_text("first")
    for previous, updated in (("first", "second"), ("second", "first"), ("first", "second")):
        ok, note = await turn.invoke(tools, "edit_file", {"path": file.name, "old_text": previous, "new_text": updated})
        assert ok and "未重复执行" not in note and file.read_text() == updated
    assert len({r[4] for r in rows(key) if r[1] == "confirmed"}) == 3
    assert tools.code._approve.await_count == 3


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["approval", "execute"])
async def test_cancellation_keeps_not_run_separate_from_unknown(harness, monkeypatch, stage):
    key, tools, _ = harness
    turn = _turn(key)
    reached = asyncio.Event()

    async def pause(*args):
        reached.set()
        await asyncio.Future()

    async def started(*args, before_spawn):
        before_spawn()
        if not reached.is_set():
            await pause()
        return True, "退出码 0"

    command = AsyncMock(side_effect=started)
    monkeypatch.setattr(codex_tools, "_run_command", command)
    if stage == "approval":
        tools.code._approve.side_effect = pause
    task = asyncio.create_task(turn.invoke(tools, "run_command", COMMAND))
    await asyncio.wait_for(reached.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    turn.checkpoint("cancelled")
    previous, = rows(key)
    assert previous[1] == ("unknown" if stage == "execute" else "not_run")
    assert bool(previous[2]) == (stage == "execute")
    session_store.finish_turn(turn.execution.turn_id, "已取消", session_key=key, failed=True)
    tools.code._approve.side_effect = None
    newer = _turn(key)
    ok, note = await newer.invoke(tools, "run_command", COMMAND)
    if stage == "execute":
        assert not ok and "结果不明" in note and previous[0] in note
    else:
        assert ok
    assert command.await_count == 1


@pytest.mark.anyio
async def test_target_changed_during_approval_and_new_turn_prevent_old_writeback(harness, monkeypatch):
    key, tools, root = harness
    turn = _turn(key)
    target = root / "fixture.txt"
    target.write_text("before")

    async def target_changes(*args):
        target.write_text("updated elsewhere")

    tools.code._approve.side_effect = target_changes
    ok, note = await turn.invoke(tools, "edit_file", {"path": target.name, "old_text": "before", "new_text": "stale"})
    assert not ok and "版本已变化" in note and target.read_text() == "updated elsewhere"
    assert rows(key)[-1][1] == "not_run"
    tools.code._approve.side_effect = None
    original_stamp = session_store.live_turn_stamp(key, turn.execution.turn_id)

    async def command_finishes_after_new_turn(*args, before_spawn):
        before_spawn()
        _turn(key)
        return True, "退出码 0\n旧回执不交回"

    monkeypatch.setattr(codex_tools, "_run_command", command_finishes_after_new_turn)
    ok, note = await turn.invoke(tools, "run_command", COMMAND)
    assert not ok and "旧回执不交回" not in note
    assert rows(key)[-1][1] == "unknown"
    assert not session_store.finish_turn(turn.execution.turn_id, "旧结果", session_key=key, expected_stamp=original_stamp)


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["before_read", "in_read"])
async def test_interrupted_read_has_no_effect_receipt_and_can_read_again(harness, monkeypatch, stage):
    key, tools, root = harness
    turn = _turn(key)
    target = root / "fixture.txt"
    target.write_text("合成正文")
    reached = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    read = codex_tools._read

    def delayed_read(path):
        loop.call_soon_threadsafe(reached.set)
        release.wait(2)
        return read(path)

    async def approval(*args):
        reached.set()
        await asyncio.Future()

    if stage == "before_read":
        tools.code._approve.side_effect = approval
    else:
        monkeypatch.setattr(codex_tools, "_read", delayed_read)
    task = asyncio.create_task(turn.invoke(tools, "read_file", {"path": target.name}))
    try:
        await asyncio.wait_for(reached.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert rows(key) == []
    tools.code._approve.side_effect = None
    assert await turn.invoke(tools, "read_file", {"path": target.name}) == (True, "合成正文")


@pytest.mark.anyio
async def test_write_that_loses_its_receipt_stops_even_if_file_was_committed(harness, monkeypatch):
    key, tools, root = harness
    turn = _turn(key)
    write = codex_tools._write

    def lose_receipt(*args):
        write(*args)
        raise OSError("合成断点在写入后")

    monkeypatch.setattr(codex_tools, "_write", lose_receipt)
    args = {"path": "note.txt", "content": "只提交一次"}
    ok, note = await turn.invoke(tools, "write_file", args)
    assert not ok and turn.execution.needs_check and "结果不明" in note
    assert (root / "note.txt").read_text() == "只提交一次" and rows(key)[0][1] == "unknown"
    assert (await turn.invoke(tools, "read_file", {"path": args["path"]}))[0]
    ok, note = await turn.invoke(tools, "write_file", args)
    assert not ok and "不重复执行" in note
    assert tools.code._approve.await_count == 2  # 一次写入审批、一次合成读取检查；没有二次写入。


@pytest.mark.anyio
@pytest.mark.parametrize("tool", ["write_file", "edit_file"])
async def test_unknown_file_can_be_verified_without_changing_history_or_authorizing_retry(harness, monkeypatch, tool):
    key, tools, root = harness
    turn = _turn(key)
    target = root / "verify.txt"
    args = {"path": target.name, "content": "预期文本\n"}
    if tool == "edit_file":
        target.write_text("原文\n")
        args = {"path": target.name, "old_text": "原文", "new_text": "预期文本"}
    write = codex_tools._write

    def lose_receipt(*args):
        write(*args)
        raise OSError("合成中断")

    monkeypatch.setattr(codex_tools, "_write", lose_receipt)
    assert not (await turn.invoke(tools, tool, args))[0]
    assert turn.tool_evidence == "unknown_operation"
    identifier = rows(key)[0][0]
    verify = {"path": target.name, "operation_id": identifier}
    monkeypatch.setattr(free_tools.free_mcp, "manual_task_active", lambda *_: True)
    tools.turn_id = turn.execution.turn_id
    assert not (await tools.run("verify_file_operation", verify))[0]
    session_store.finish_turn(turn.execution.turn_id, "结果不明", session_key=key, failed=True)
    later = _turn(key)
    tools.turn_id = later.execution.turn_id
    ok, detail = await later.invoke(tools, "verify_file_operation", verify)
    assert ok and "不能证明原操作成功" in detail and "预期文本" not in detail
    assert later.tool_evidence == "verification_match"
    assert rows(key)[0][1] == "unknown"
    assert not (await later.invoke(tools, tool, args))[0]
    assert not (await tools.run("verify_file_operation", {**verify, "path": "another.txt"}))[0]
    target.write_text("之后被修改")
    assert not (await later.invoke(tools, "verify_file_operation", verify))[0]
    assert later.tool_evidence == "verification_mismatch"
    target.unlink()
    ok, detail = await later.invoke(tools, "verify_file_operation", verify)
    assert not ok and "目标文件不存在" in detail and later.tool_evidence == "verification_missing"
    monkeypatch.setattr(codex_tools, "_allowed", lambda *_: False)
    assert not (await tools.run("verify_file_operation", verify))[0]


@pytest.mark.anyio
async def test_restart_recovers_before_start_and_after_start_without_requeue(harness, monkeypatch):
    key, tools, _ = harness
    turn = _turn(key)
    op = turn.execution.open("run_command", "command", COMMAND)
    version = codex_tools._target_version(tools.code.cwd)[:3]
    op.prepare(str(tools.code.cwd), version, canonical_args={"command": COMMAND["command"]})
    readied = turn.execution.open("write_file", "file", {"path": "fixture.txt"})
    readied.prepare("fixture.txt", None)
    readied.approve()
    op.approve()
    op.start()
    turn.usage.output = 15
    turn.checkpoint("running")
    assert session_store.recover_interrupted_turns()[0]["turn_id"] == turn.execution.turn_id
    assert [row[1] for row in rows(key)] == ["unknown", "not_run"]
    assert session_store.pending_restart_retries() == []
    recovered_text = session_store.load_recent(key)[-1].assistant
    assert "结果不明" in recovered_text and op.identifier in recovered_text
    assert free_operations.checkpoint_tokens(key, turn.execution.turn_id, turn.execution.identifier) == 15
    assert session_store.recover_interrupted_turns() == []
    monkeypatch.setattr(codex_tools, "_run_command", AsyncMock())
    newer = _turn(key)
    ok, note = await newer.invoke(tools, "run_command", COMMAND)
    assert not ok and op.identifier in note and "结果不明" in note
    tools.code._approve.assert_not_awaited()
    codex_tools._run_command.assert_not_awaited()
