"""仅用合成资料验收计算和本会话查找。"""
import json

import pytest

from vococo.core import free_attachments, free_calculation, free_tools
from vococo.core.turn_types import FileAttachment
from vococo.memory import chats, session_store


def test_decimal_and_leap_day_calculation():
    assert free_calculation.arithmetic("(0.1+0.2)*100") == "30.0"
    assert free_calculation.arithmetic("-0.20 + 0.25") == "0.05"
    large = 10**21 - 1
    assert free_calculation.arithmetic(f"{large}*{large}") == str(large * large)
    assert free_calculation.arithmetic("1/3").startswith("约 0.333")
    assert free_calculation.days_between("2024-02-28", "2024-03-01") == 2
    assert free_calculation.days_between("2024-03-01", "2024-02-28") == -2
    with pytest.raises(free_calculation.CalculationError):
        free_calculation.days_between("2025-02-29", "2025-03-01")


@pytest.mark.parametrize("text", ["1/0", "9**99", "print(1)", "1e9", "2//3", "(" * 161])
def test_calculation_rejects_unbounded_or_invalid_input(text):
    with pytest.raises(free_calculation.CalculationError):
        free_calculation.arithmetic(text)


@pytest.mark.anyio
async def test_lookup_only_returns_visible_current_segment_matches_and_names(isolated):
    key = chats.create("general")["key"]
    other = chats.create("general")["key"]
    model = "gpt-6.2-sol"
    session_store.append(other, "跨会话样本", "OTHER_CHAT")
    session_store.append(key, "SDK 样本", "OTHER_ENGINE")
    session_store.set_chat_engine(key, "free", model)
    session_store.append(key, "查样本 C42", "本会话样本 C42")
    restricted = session_store.start_turn(key, "会话来源样本", source_access={"mode": "full"})
    session_store.finish_turn(restricted, "RESTRICTED")
    files = [FileAttachment(b"quantity,42\n", "text/csv", "样本.csv")]
    segment = session_store.engine_context(key)["segment"]
    stamp = free_attachments.recall_stamp(files, segment, model)
    original = session_store.start_turn(key, "附件", replay_excluded=True, free_file_replay=stamp)
    session_store.save_turn_files(original, files)
    session_store.finish_turn(original, "已看附件")
    turn = session_store.start_turn(key, "找上次样本")
    tools = free_tools.Tools(key, turn, user_text="找上次样本", model=model)
    ok, result = await tools.run("lookup_chat", {"query": "样本"})
    assert ok and all(secret not in result for secret in ("OTHER_CHAT", "OTHER_ENGINE", "RESTRICTED"))
    body = json.loads(result.split("\n", 1)[1])
    assert "C42" in body["matches"][0]["answer_match"]
    assert body["files"] == [{"turn": original, "file_name": "样本.csv"}]
    from vococo import config

    (config.FILES_DIR / f"{original}_0.csv").write_text("fixture changed\n")
    _, result = await tools.run("lookup_chat", {"query": "样本"})
    assert json.loads(result.split("\n", 1)[1])["files"] == []
    session_store.set_chosen_model(key, "gpt-6.3-astra", handoff="isolated")
    assert not (await tools.run("lookup_chat", {"query": "样本"}))[0]


@pytest.mark.anyio
async def test_local_chat_tools_are_not_exposed_to_unrelated_task_or_stale_turn(isolated):
    task = "session:ordinary-task"
    turn = session_store.start_turn(task, "计算")
    assert not (await free_tools.Tools(task, turn).run("calculate", {"expression": "1+1"}))[0]
    key = chats.create("general")["key"]
    session_store.set_chat_engine(key, "free", "gpt-6.2-sol")
    turn = session_store.start_turn(key, "计算")
    tools = free_tools.Tools(key, turn)
    assert await tools.run("calculate", {"expression": "0.1+0.2"}) == (True, "0.3")
    session_store.start_turn(key, "新问题")
    assert not (await tools.run("calculate", {"expression": "1+1"}))[0]
