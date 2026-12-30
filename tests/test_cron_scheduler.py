"""cron 调度器的测试(2026-07-29 随统一后台任务引擎改写)。

_run_job 现在只是"触发"——真正跑一轮走 core/task_runner.py 那套语音/cron/chat
三方共用的引擎(job_id 与 task_id 独立映射)，跑完后进入统一完成入口做
回填统计 + 推送,不再像以前那样在 _run_job 里同步等 run_turn 跑完再处理。

创建/管理走 web 接口(见 test_web_cron_sidebar.py);这里测两段:
1. _run_job 触发后,任务真正落进它自己的专属会话,且第二次触发是原地续聊
   (不产生新任务行)。
2. 统一完成入口收到终态任务后正确回填 last_status/last_run_at，并按
   "专属会话 + 可选额外目标"的规则推送——独立测,不用等真的跑一轮。
"""
from __future__ import annotations

import asyncio

import pytest

from vococo.core import completion, task_events, task_runner
from vococo.core import tasks as bg_tasks
from vococo.core.task_runner import _SUMMARY_TAG_INSTRUCTION
from vococo.core.agent import AgentReply, Done, SessionStarted
from vococo.cron import scheduler
from vococo.memory import audit, session_store
from vococo.voice import notify


@pytest.fixture
def cron_env(isolated, monkeypatch):
    data = isolated / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(scheduler.config, "CRON_JOBS_PATH", data / "cron_jobs.json")
    monkeypatch.setattr(bg_tasks, "_DB", None)
    task_runner._running.clear()
    scheduler._script_running.clear()
    monkeypatch.setattr(completion, "_policy", scheduler._prepare_completion)
    monkeypatch.setattr(completion, "_platform_push", None)
    from vococo.gateway.adapters.web_push import PUSH

    monkeypatch.setattr(PUSH, "notify", _noop_coro)
    yield data
    if bg_tasks._DB is not None:
        bg_tasks._DB.close()
        bg_tasks._DB = None


async def _noop_coro(*_a, **_k) -> None:
    return None


def _capture_delivery(monkeypatch, push):
    """只替换实际传输边界，策略和统一完成入口仍跑真实实现。"""
    from vococo.gateway.adapters.web_push import PUSH

    async def notify(**payload):
        await push("web", payload["conv"], payload["body"])
        return 1

    monkeypatch.setattr(PUSH, "notify", notify)
    monkeypatch.setattr(completion, "_platform_push", push)


@pytest.mark.parametrize("mode", ["agent", "script"])
@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6-luna", None])
def test_job_model_edits_sync_conversation(cron_env, mode, model):
    options = {"mode": "script", "command": "true"} if mode == "script" else {}
    job = scheduler.create_job(name="模型同步", prompt="p", schedule={"kind": "cron", "expr": "*/5 * * * *"},
                            model="gemini-4-argon", **options)
    assert session_store.get_chosen_model(job["conv"]) == "gemini-4-argon"
    updated = scheduler.update_job(job["id"], name=job["name"], prompt=job["prompt"],
                                   schedule=job["schedule"], model=model)
    assert updated["model"] == model
    assert session_store.get_chosen_model(job["conv"]) == (model or "")
    scheduler.update_job(job["id"], name="只改标题", prompt=job["prompt"], schedule=job["schedule"])
    assert session_store.get_chosen_model(job["conv"]) == (model or "")


# ── 内置记忆复盘:通知前先保存到实际目标会话 ──────────────────────────────


@pytest.mark.anyio
@pytest.mark.parametrize("conv", ["main", "reflection-target"])
async def test_reflect_persists_before_notifying(cron_env, monkeypatch, conv):
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.gateway.run import GatewayRunner

    monkeypatch.setattr(scheduler.config, "REFLECT_TARGET", f"web:{conv}")
    session_store.append(scheduler.config.SESSION_KEY, "记住这个", "已记住")

    async def fake_review():
        return audit.AuditResult("发现一条待确认的记忆冲突，未修改文件", {"version": 1})

    monkeypatch.setattr(audit, "review", fake_review)
    adapter = WebAdapter()
    emitted = []
    key = scheduler.config.resolve_session_key("web", conv)

    def capture(event):
        history = session_store.load_history(key)
        assert history[-1]["assistant"] == event["text"], "发通知时必须已经能从历史读到"
        assert history[-1]["events"][0]["type"] == "external_result"
        emitted.append(event)

    monkeypatch.setattr(adapter, "_emit", capture)
    monkeypatch.setattr(adapter, "_push_notify", lambda **kw: None)
    await scheduler._reflect(GatewayRunner([adapter]).push)
    assert emitted[0]["conv"] == conv
    assert "记忆复盘" in emitted[0]["text"]
    assert next(r for r in session_store.list_sessions("") if r["key"] == key)["pending_review"]


@pytest.mark.anyio
@pytest.mark.parametrize("summary,target", [("", "web:main"), ("摘要", "")])
async def test_reflect_without_output_or_target_does_not_append(cron_env, monkeypatch, summary, target):
    session_store.append(scheduler.config.SESSION_KEY, "问题", "回复")
    monkeypatch.setattr(scheduler.config, "REFLECT_TARGET", target)

    async def fake_review():
        return audit.AuditResult(summary, {"version": 1})

    async def unexpected_push(*args):
        raise AssertionError("无输出或无目标不应推送")

    monkeypatch.setattr(audit, "review", fake_review)
    await scheduler._reflect(unexpected_push)
    assert len(session_store.load_history(scheduler.config.SESSION_KEY)) == 1


@pytest.mark.anyio
async def test_reflect_push_failure_keeps_saved_message(cron_env, monkeypatch):
    monkeypatch.setattr(scheduler.config, "REFLECT_TARGET", "web:main")
    session_store.append(scheduler.config.SESSION_KEY, "问题", "回复")

    async def fake_review():
        return audit.AuditResult("可找回的摘要", {"version": 1})

    async def failed_push(*args):
        raise RuntimeError("通知暂时不可用")

    monkeypatch.setattr(audit, "review", fake_review)
    with pytest.raises(RuntimeError, match="通知暂时不可用"):
        await scheduler._reflect(failed_push)
    assert session_store.load_history(scheduler.config.SESSION_KEY)[-1]["assistant"].endswith("可找回的摘要")


@pytest.mark.anyio
async def test_visible_memory_audit_persists_report_and_acknowledges(cron_env, monkeypatch):
    job = scheduler.create_job(name="记忆复盘", prompt="", schedule={"kind": "cron", "expr": "0 23 * * *"},
                               mode="script", command="python -m vococo.memory.audit_cli")
    queued = {"id": "test-receipt", "text": "自动修复 2 处 · 待确认 1 项"}
    audit.save_result(audit.AuditResult("", {"version": 1, "outbox": queued}))

    class Process:
        returncode = 0

        async def communicate(self):
            return f"{audit.REPORT_TITLE}\n\n{queued['text']}\n##CRON_SIGNAL:0##\n".encode(), None

    async def start(*_args):
        return Process()

    monkeypatch.setattr(scheduler, "_start_script_process", start)
    await scheduler._run_script_job(job, _noop_coro)
    saved = session_store.load_history(job["conv"])
    assert len(saved) == 1 and saved[0]["events"][0]["key"] == "memory-audit:test-receipt"
    assert audit.pending_report() == {}


# ── _run_job:触发后落进专属会话,job_id 与 task_id 独立映射 ───────────────────────


@pytest.mark.anyio
async def test_run_job_dispatches_and_persists_to_own_conv(cron_env, monkeypatch):
    async def fake_stream_turn(history, prompt, cwd=None, session_key=None, **kw):
        yield Done(AgentReply(text="今天没什么特别的", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(task_runner, "stream_turn", fake_stream_turn)
    monkeypatch.setattr(notify, "on_task_terminal", _noop_coro)

    job = scheduler.create_job(
        name="晨间简报", prompt="汇总今天安排", schedule={"kind": "cron", "expr": "0 8 * * *"}
    )
    scheduler._run_job(job, _noop_coro)
    await task_runner._running[bg_tasks.task_for_job(job["id"])["id"]]

    row = bg_tasks.task_for_job(job["id"])
    assert row["id"] != job["id"]
    assert row["session_key"] == job["conv"]
    assert row["origin"] == "cron"
    assert row["status"] == "done"

    turns = session_store.load_recent(job["conv"])
    assert len(turns) == 1
    assert turns[0].user == "汇总今天安排"
    assert "今天没什么特别的" in turns[0].assistant


@pytest.mark.anyio
async def test_run_job_second_trigger_appends_same_task_no_new_row(cron_env, monkeypatch):
    """cron 到点第二次触发同一个 job:不产生新任务行,是对同一个 task 原地续接一轮
    (job_id 与 task_id 独立映射 的设计,见 core/tasks.py 模块头说明)。"""
    calls = []

    async def fake_stream_turn(history, prompt, cwd=None, session_key=None, **kw):
        calls.append(prompt)
        yield Done(AgentReply(text=f"第{len(calls)}次结果", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(task_runner, "stream_turn", fake_stream_turn)
    monkeypatch.setattr(notify, "on_task_terminal", _noop_coro)

    job = scheduler.create_job(
        name="晨间简报", prompt="汇总今天安排", schedule={"kind": "cron", "expr": "0 8 * * *"}
    )
    scheduler._run_job(job, _noop_coro)
    await task_runner._running[bg_tasks.task_for_job(job["id"])["id"]]

    # 第二次触发落在"终态续聊"分支,_run_job 内部用 asyncio.create_task 包了一层
    # append()(不阻塞 _tick),要先让出一次事件循环,_running[task_id] 才会被
    # append() 内部的 _start_one 填上。
    scheduler._run_job(job, _noop_coro)
    await asyncio.sleep(0)
    await task_runner._running[bg_tasks.task_for_job(job["id"])["id"]]

    assert len(bg_tasks.list_recent()) == 1  # 没有产生第二条任务行
    # 实际发给模型的文本会带上摘要标记指令(见 task_runner._SUMMARY_TAG_INSTRUCTION),
    # 落库的 turn 本身仍是干净的原文(见另一个用例的断言)。
    expected = "汇总今天安排" + _SUMMARY_TAG_INSTRUCTION
    assert calls == [expected, expected]


@pytest.mark.anyio
async def test_cron_second_trigger_starts_fresh_no_resume(cron_env, monkeypatch):
    """cron 自动触发每次从零开始:第二次触发不 resume 上一次的 SDK session,
    避免上下文无限膨胀。用户手动消息(走 converse)不受影响。"""
    resume_args = []
    histories = []

    async def fake_stream_turn(history, prompt, cwd=None, session_key=None, resume=None, **kw):
        histories.append(list(history))
        resume_args.append(resume)
        yield SessionStarted(session_id=f"sid-{len(resume_args)}")
        yield Done(AgentReply(text=f"第{len(resume_args)}次", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(task_runner, "stream_turn", fake_stream_turn)
    monkeypatch.setattr(notify, "on_task_terminal", _noop_coro)

    job = scheduler.create_job(
        name="测试任务", prompt="测试", schedule={"kind": "cron", "expr": "0 8 * * *"}
    )

    # 第一次触发(dispatch):没有 resume
    scheduler._run_job(job, _noop_coro)
    await task_runner._running[bg_tasks.task_for_job(job["id"])["id"]]
    assert resume_args[0] is None

    # 第一次跑完后 SDK session id 应已存入
    sk = bg_tasks.session_key(bg_tasks.task_for_job(job["id"])["id"])
    assert session_store.get_sdk_session_id(sk) == "sid-1"

    # 第二次触发(append):我们的改动应清掉 sdk_session_id,使 resume=None
    scheduler._run_job(job, _noop_coro)
    await asyncio.sleep(0)
    await task_runner._running[bg_tasks.task_for_job(job["id"])["id"]]
    assert resume_args[1] is None, "cron 第二次触发不应 resume,应从零开始"
    assert histories == [[], []], "定时独立执行不能重新注入上轮历史"

    # 跑完后新的 sdk_session_id 仍会存回去(供用户手动排查时 resume)
    assert session_store.get_sdk_session_id(sk) == "sid-2"

    # 语音/通知等入口人工续聊走 append，不按 cron 来源误清空上下文。
    assert (await task_runner.append(bg_tasks.task_for_job(job["id"])["id"], "人工追问"))["ok"]
    await task_runner._running[bg_tasks.task_for_job(job["id"])["id"]]
    assert resume_args[2] == "sid-2"
    assert histories[2]


# ── _completion_entry:回填统计 + 推送(真实任务映射,不启动执行进程) ──


def _terminal_task(job, status="done", text=""):
    task = bg_tasks.create(
        title=job["name"], prompt=job["prompt"], origin="cron",
        job_id=job["id"], session_key=job["conv"], agent_id=job.get("agent_id"),
    )
    assert task["id"] != job["id"]
    assert bg_tasks.session_key(task["id"]) == job["conv"]
    assert bg_tasks.set_status(task["id"], "running")
    assert bg_tasks.finish(task["id"], status, text, text)
    return bg_tasks.get(task["id"])


@pytest.mark.anyio
async def test_completion_entry_persists_status_without_default_success_push(cron_env, monkeypatch):
    job = scheduler.create_job(
        name="晨间简报", prompt="汇总今天安排", schedule={"kind": "cron", "expr": "0 8 * * *"}
    )
    pushes = []

    async def fake_push(platform, chat_id, text):
        pushes.append((platform, chat_id, text))

    _capture_delivery(monkeypatch, fake_push)

    task = _terminal_task(job, text="今天没什么特别的")
    await task_events.emit_terminal(task["id"])

    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["last_status"] == "success"
    assert updated["last_run_at"] is not None

    assert pushes == []


@pytest.mark.anyio
async def test_completion_entry_preserves_explicit_extra_target(cron_env, monkeypatch):
    job = scheduler.create_job(
        name="每周复盘", prompt="回顾这周", schedule={"kind": "cron", "expr": "0 21 * * 0"},
        target={"platform": "web", "chat_id": "conv1"},
    )
    pushes = []

    async def fake_push(platform, chat_id, text):
        pushes.append((platform, chat_id))

    _capture_delivery(monkeypatch, fake_push)

    task = _terminal_task(job, text="本周进展良好")
    await task_events.emit_terminal(task["id"])

    assert pushes == [("web", "conv1")]


@pytest.mark.anyio
async def test_completion_entry_marks_failed_status(cron_env, monkeypatch):
    job = scheduler.create_job(
        name="任务", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"}
    )

    async def fake_push(platform, chat_id, text):
        pass

    task = _terminal_task(job, status="failed")
    await task_events.emit_terminal(task["id"])

    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["last_status"] == "error"


@pytest.mark.anyio
async def test_completion_entry_skips_deleted_job(cron_env, monkeypatch):
    """任务定义已被删除:只是一次孤立的收尾,不报错、不推送(job 已经不存在了)。"""
    async def fake_push(platform, chat_id, text):
        raise AssertionError("job 已删除不该推送")

    job = scheduler.create_job(
        name="已删除任务", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"}
    )
    task = _terminal_task(job, text="x")
    scheduler.save_jobs([])
    await task_events.emit_terminal(task["id"])  # 不抛异常即通过
    assert scheduler.load_jobs() == []


@pytest.mark.anyio
async def test_repeated_same_error_goes_quiet_then_auto_disables(cron_env, monkeypatch):
    """同一错误:第 1、2 次推送(第 2 次带「不再推送」说明),第 3、4 次静默,第 5 次停用并推送。"""
    monkeypatch.setattr(scheduler, "FAIL_DISABLE_SPAN_SEC", 0)
    job = scheduler.create_job(name="扫描", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"})
    pushes = []

    async def fake_push(platform, chat_id, text):
        pushes.append(text)

    _capture_delivery(monkeypatch, fake_push)

    for i in range(scheduler.FAIL_DISABLE_STREAK):
        # 数字每次不同(耗时/计数),仍算同一错误
        await scheduler._push_job_result(job["id"], "error", f"卡片 0 · 耗时 {i} 秒 · PARSE_FAIL", fake_push)

    assert len(pushes) == 3
    assert "不再推送" in pushes[1]
    assert "自动停用" in pushes[2]
    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["enabled"] is False
    assert "fail_streak" not in updated


@pytest.mark.anyio
@pytest.mark.parametrize("policy", ["always_notify_script", "always_notify"])
async def test_policy_script_repeated_errors_always_push_and_remain_enabled(cron_env, monkeypatch, policy):
    monkeypatch.setattr(scheduler, "FAIL_DISABLE_SPAN_SEC", 0)

    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc(b"script failed", returncode=1)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    job = _make_script_job(failure_policy=policy, fail_streak=4, fail_digest="old", fail_since=1)
    pushes = []

    async def fake_push(platform, chat_id, text):
        pushes.append(text)

    _capture_delivery(monkeypatch, fake_push)

    for _ in range(scheduler.FAIL_DISABLE_STREAK + 1):
        await scheduler._run_script_job(job, fake_push)
        updated = scheduler.load_jobs()[0]
        assert updated["last_status"] == "error"
        assert updated["last_run_at"] is not None
        assert updated["enabled"] is True

    assert len(pushes) == scheduler.FAIL_DISABLE_STREAK + 1
    assert all("script failed" in text for text in pushes)
    assert all("不再推送" not in text and "自动停用" not in text for text in pushes)
    assert not any(key in updated for key in ("fail_streak", "fail_digest", "fail_since"))


@pytest.mark.anyio
@pytest.mark.parametrize("job_id", ["13f146ce", "f4a2a099", "ordinary"])
async def test_unconfigured_ids_use_standard_policy_without_run_tracking(cron_env, monkeypatch, job_id):
    monkeypatch.setattr(scheduler, "FAIL_DISABLE_SPAN_SEC", 0)

    async def fake_subprocess_shell(cmd, **kw):
        assert "VOCOCO_CRON_RUN_ID" not in (kw["env"] or {})
        assert "VOCOCO_CRON_PENDING_RUN_IDS" not in (kw["env"] or {})
        return _FakeProc(b"script failed", returncode=1)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    job = _make_script_job(id=job_id)
    for _ in range(scheduler.FAIL_DISABLE_STREAK):
        await scheduler._run_script_job(job, _noop_coro)
    saved = scheduler.load_jobs()[0]
    assert saved["enabled"] is False
    assert not any(key in saved for key in ("last_run_id", "running_run_id", "pending_run_ids"))


@pytest.mark.anyio
async def test_tracked_script_run_ids_are_unique_and_running_is_persisted(cron_env, monkeypatch):
    seen = []

    async def fake_subprocess_shell(cmd, **kw):
        run_id = kw["env"]["VOCOCO_CRON_RUN_ID"]
        assert scheduler.load_jobs()[0]["running_run_id"] == run_id
        assert kw["env"]["EXTRA_TEST"] == "yes"
        seen.append(run_id)
        return _FakeProc(b"##CRON_SIGNAL:0##", returncode=0)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    job = _make_script_job(track_script_runs=True)
    for _ in range(2):
        await scheduler._run_script_job(job, _noop_coro, extra_env={"EXTRA_TEST": "yes", "VOCOCO_CRON_RUN_ID": "wrong"})
        saved = scheduler.load_jobs()[0]
        assert saved["last_run_id"] == seen[-1]
        assert "running_run_id" not in saved
    assert len(set(seen)) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("exit_code", [0, 1])
async def test_tracked_real_script_receipt_and_notification(cron_env, monkeypatch, exit_code):
    import shlex
    import sys

    script = cron_env / "fixture.py"
    receipt = cron_env / "receipt.txt"
    script.write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "Path(sys.argv[1]).write_text(os.environ['VOCOCO_CRON_RUN_ID'])\n"
        "if int(sys.argv[2]): print('fixture failed')\n"
        "print('##CRON_SIGNAL:0##')\nsys.exit(int(sys.argv[2]))\n"
    )
    command = shlex.join([sys.executable, str(script), str(receipt), str(exit_code)])
    job = _make_script_job(command=command, track_script_runs=True,
                           summarize_prompt="不应使用", failure_policy="always_notify_script")

    def forbidden(*args, **kwargs):
        pytest.fail("信号 0 不得触发总结或派发")

    monkeypatch.setattr(scheduler.providers, "sidecar_chat", forbidden)
    monkeypatch.setattr(task_runner, "dispatch", forbidden)
    pushes = []

    async def push(*args):
        pushes.append(args[-1])

    _capture_delivery(monkeypatch, push)
    await scheduler._run_script_job(job, push)
    saved, = scheduler.load_jobs()
    assert saved["last_status"] == ("error" if exit_code else "success")
    assert saved["last_run_id"] == receipt.read_text()
    assert not saved.get("running_run_id")
    if exit_code:
        notice, = pushes
        assert "fixture failed" in notice and "CRON_SIGNAL" not in notice
    else:
        assert not pushes


@pytest.mark.anyio
async def test_tracked_cron_persists_original_due_slot_but_manual_run_clears_it(cron_env, monkeypatch):
    due = int(scheduler.time.time()) - 7200
    slots = []

    async def fake_subprocess_shell(cmd, **kw):
        current, = scheduler.load_jobs()
        assert kw["env"]["VOCOCO_CRON_RUN_ID"] == current["running_run_id"]
        slots.append(current.get("running_scheduled_for"))
        return _FakeProc(b"##CRON_SIGNAL:0##", returncode=0)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    monkeypatch.setattr(scheduler, "_push", _noop_coro)
    job = _make_script_job(track_script_runs=True, next_run_at=due)
    scheduler._tick(_noop_coro)
    await scheduler._script_tasks[job["id"]]
    saved, = scheduler.load_jobs()
    assert saved["last_run_scheduled_for"] == due < saved["last_run_at"]
    assert "running_scheduled_for" not in saved
    old_id = saved["last_run_id"]
    await asyncio.sleep(0)
    scheduler.run_now(job["id"])
    await scheduler._script_tasks[job["id"]]
    manual, = scheduler.load_jobs()
    assert manual["last_run_id"] != old_id
    assert "last_run_scheduled_for" not in manual
    assert slots == [due, None]


@pytest.mark.anyio
async def test_pending_run_survives_push_failure_and_is_acknowledged_after_delivery(cron_env, monkeypatch):
    import json
    seen = []

    async def fake_subprocess_shell(cmd, **kw):
        seen.append(json.loads(kw["env"]["VOCOCO_CRON_PENDING_RUN_IDS"]))
        output = "## 上次通知未确认，保守重播\nreport\n##CRON_SIGNAL:0##".encode()
        return _FakeProc(output, returncode=0)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    job = _make_script_job(track_script_runs=True)
    async def fail(*args):
        raise RuntimeError("channel down")
    _capture_delivery(monkeypatch, fail)
    await scheduler._run_script_job(job, fail)
    first = scheduler.load_jobs()[0]["running_run_id"]
    assert scheduler.load_jobs()[0]["pending_run_ids"] == [first]
    async def push(*args):
        assert first in scheduler.load_jobs()[0]["pending_run_ids"]
    _capture_delivery(monkeypatch, push)
    await scheduler._run_script_job(job, push)
    assert seen == [[], [first]]
    assert "pending_run_ids" not in scheduler.load_jobs()[0]
    assert "running_run_id" not in scheduler.load_jobs()[0]


@pytest.mark.anyio
async def test_suppressed_failure_keeps_pending_until_actual_delivery(cron_env, monkeypatch):
    import time

    text = "## 上次通知未确认，保守重播\nsame error"
    job = _make_script_job(track_script_runs=True, pending_run_ids=["old"],
                           failure_policy="default", fail_streak=2,
                           fail_digest=scheduler._failure_digest(text), fail_since=int(time.time()))
    code = 1

    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc((text + "\n##CRON_SIGNAL:0##").encode(), returncode=code)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    pushes = []

    async def push(*args):
        pushes.append(args)

    _capture_delivery(monkeypatch, push)

    await scheduler._run_script_job(job, push)
    saved = scheduler.load_jobs()[0]
    assert pushes == []
    assert saved["pending_run_ids"] == ["old", saved["running_run_id"]]
    assert saved["last_run_id"] == saved["running_run_id"]
    code = 0
    await scheduler._run_script_job(saved, push)
    assert len(pushes) == 1
    assert not scheduler.load_jobs()[0].get("pending_run_ids")
    assert "running_run_id" not in scheduler.load_jobs()[0]


@pytest.mark.anyio
async def test_failed_replay_warns_and_keeps_old_run_pending(cron_env, monkeypatch):
    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc(b"##CRON_SIGNAL:0##", returncode=0)
    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    job = _make_script_job(track_script_runs=True, pending_run_ids=["old"])
    pushes = []
    async def push(platform, chat_id, text):
        pushes.append(text)
    _capture_delivery(monkeypatch, push)
    await scheduler._run_script_job(job, push)
    assert "未能重播" in pushes[0] and "old" in pushes[0]
    assert scheduler.load_jobs()[0]["pending_run_ids"] == ["old"]


@pytest.mark.anyio
async def test_script_only_failure_policy_does_not_apply_to_agent(cron_env, monkeypatch):
    monkeypatch.setattr(scheduler, "FAIL_DISABLE_SPAN_SEC", 0)
    job = scheduler.create_job(name="Agent", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"})
    job["failure_policy"] = "always_notify_script"
    scheduler.save_jobs([job])
    for _ in range(scheduler.FAIL_DISABLE_STREAK):
        await scheduler._push_job_result(job["id"], "error", "失败", _noop_coro)
    assert scheduler.load_jobs()[0]["enabled"] is False


@pytest.mark.anyio
async def test_always_notify_agent_repeated_failures_remain_enabled(cron_env, monkeypatch):
    monkeypatch.setattr(scheduler, "FAIL_DISABLE_SPAN_SEC", 0)
    job = scheduler.create_job(name="Agent", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"})
    job["failure_policy"] = "always_notify"
    scheduler.save_jobs([job])
    for _ in range(scheduler.FAIL_DISABLE_STREAK + 1):
        await scheduler._push_job_result(job["id"], "error", "失败", _noop_coro)
    assert scheduler.load_jobs()[0]["enabled"] is True


@pytest.mark.anyio
async def test_short_burst_of_same_error_does_not_disable(cron_env):
    """连续次数够了但持续不到一天(高频任务碰上临时故障):保持静默,不停用。"""
    job = scheduler.create_job(name="快扫", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"})

    async def fake_push(platform, chat_id, text):
        pass

    for _ in range(scheduler.FAIL_DISABLE_STREAK + 2):
        await scheduler._push_job_result(job["id"], "error", "网络超时", fake_push)
    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["enabled"] is True
    assert updated["fail_streak"] == scheduler.FAIL_DISABLE_STREAK + 2


def test_update_job_resets_failure_streak(cron_env):
    job = scheduler.create_job(name="扫描", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"})
    jobs = scheduler.load_jobs()
    jobs[0].update(fail_streak=3, fail_digest="x", fail_since=1)
    scheduler.save_jobs(jobs)
    scheduler.update_job(job["id"], name="扫描", prompt="p2", schedule=job["schedule"])
    updated = scheduler.load_jobs()[0]
    assert not any(k in updated for k in ("fail_streak", "fail_digest", "fail_since"))


@pytest.mark.anyio
async def test_different_error_or_success_resets_streak(cron_env, monkeypatch):
    job = scheduler.create_job(name="扫描", prompt="p", schedule={"kind": "cron", "expr": "0 8 * * *"})
    pushes = []

    async def fake_push(platform, chat_id, text):
        pushes.append(text)

    _capture_delivery(monkeypatch, fake_push)

    await scheduler._push_job_result(job["id"], "error", "BLOCKED", fake_push)
    await scheduler._push_job_result(job["id"], "error", "PARSE_FAIL", fake_push)  # 换了错误 → 从 1 算
    await scheduler._push_job_result(job["id"], "success", "ok", fake_push)
    await scheduler._push_job_result(job["id"], "error", "PARSE_FAIL", fake_push)  # 成功过 → 从 1 算

    assert pushes == ["BLOCKED", "PARSE_FAIL", "PARSE_FAIL"]
    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["fail_streak"] == 1 and updated["enabled"] is True


# ── load_jobs:老数据迁移 ────────────────────────────────────────────────────


def test_load_jobs_backfills_missing_conv(cron_env):
    scheduler.save_jobs([{"id": "legacy1", "name": "老任务", "prompt": "x",
                           "schedule": {"kind": "cron", "expr": "0 8 * * *"}, "enabled": True}])
    jobs = scheduler.load_jobs()
    assert jobs[0]["conv"] == "task:legacy1"
    # 迁移结果应落盘,下次读取仍然一致
    assert scheduler.load_jobs()[0]["conv"] == "task:legacy1"


def test_load_jobs_migrates_legacy_cron_task_prefix(cron_env):
    """2026-07-29 前缀统一:老库里 conv=cron-task:xxx 的 job 定义要自动迁移成
    task:xxx,不然下次触发会写去一个"新"会话,跟历史对不上号。"""
    scheduler.save_jobs([{"id": "legacy2", "name": "老任务2", "prompt": "x",
                           "conv": "cron-task:legacy2",
                           "schedule": {"kind": "cron", "expr": "0 8 * * *"}, "enabled": True}])
    jobs = scheduler.load_jobs()
    assert jobs[0]["conv"] == "task:legacy2"
    assert scheduler.load_jobs()[0]["conv"] == "task:legacy2"


# ── 脚本任务模式(mode=="script"):直接跑命令,不进 Agent 会话 ────────────────
# 2026-08-15 加:有信号(更新/待确认)才值得花一次 LLM 总结,没信号时原始脚本
# 输出直接当结果——零 LLM 调用。见模块头「脚本任务」模式说明、
# memory/people_scan_cli.py 的 ##CRON_SIGNAL## 约定。


class _FakeProc:
    """假的 asyncio subprocess,communicate() 直接吐预设 stdout,不真的起进程。"""

    def __init__(self, stdout: bytes, returncode: int = 0):
        self._stdout = stdout
        self.returncode = returncode

    async def communicate(self):
        return self._stdout, b""


def _make_script_job(**overrides) -> dict:
    job = scheduler.create_job(
        name="人脉画像更新", prompt="[脚本任务模式,此 prompt 仅供参考]",
        schedule={"kind": "cron", "expr": "0 7 * * *"},
    )
    job.update(mode="script", command="echo hi", summarize_prompt="把统计总结成一句话")
    job.update(overrides)
    scheduler.save_jobs([job])
    return job


@pytest.mark.anyio
async def test_run_script_job_no_signal_skips_llm(cron_env, monkeypatch):
    """没信号(##CRON_SIGNAL:0##):原始脚本输出直接当结果,绝不调 sidecar_chat。"""
    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc("没有新/改动的笔记,画像无更新。\n##CRON_SIGNAL:0##\n".encode())

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)

    async def fail_sidecar_chat(*a, **k):
        raise AssertionError("没信号不该调 LLM")

    monkeypatch.setattr(scheduler.providers, "sidecar_chat", fail_sidecar_chat)

    job = _make_script_job()
    pushes = []

    async def fake_push(platform, chat_id, text):
        pushes.append((platform, chat_id, text))

    _capture_delivery(monkeypatch, fake_push)

    await scheduler._run_script_job(job, fake_push)

    turns = session_store.load_recent(job["conv"])
    assert len(turns) == 1
    assert "没有新/改动的笔记" in turns[0].assistant
    assert "CRON_SIGNAL" not in turns[0].assistant  # 标记已被剥掉,不该出现在展示文本里

    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["last_status"] == "success"
    assert updated["last_run_at"] is not None
    assert pushes == []


@pytest.mark.anyio
async def test_run_script_job_bare_zero_signal_is_silent(cron_env, monkeypatch):
    """只输出 ##CRON_SIGNAL:0##、别无内容:完全静默——不落会话、不推送,只回填运行状态。"""
    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc(b"##CRON_SIGNAL:0##\n")

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    events = []
    monkeypatch.setattr(scheduler.task_events, "_bridge_event", events.append)
    job = _make_script_job()
    pushes = []

    async def fake_push(platform, chat_id, text):
        pushes.append(text)

    _capture_delivery(monkeypatch, fake_push)

    await scheduler._run_script_job(job, fake_push)

    assert pushes == []
    assert session_store.load_recent(job["conv"]) == []
    activity = {"conv": job["conv"], "type": "script_activity", "job_id": job["id"]}
    assert events == [{**activity, "running": True}, {**activity, "running": False, "turn_id": None}]
    assert job["id"] not in scheduler._script_running
    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["last_status"] == "success"
    assert updated["last_run_at"] is not None


@pytest.mark.anyio
async def test_run_script_job_with_signal_calls_summarizer(cron_env, monkeypatch):
    """有信号(##CRON_SIGNAL:1##):追加一次轻量总结,总结结果替换成展示文本。"""
    raw = "共处理 3 篇笔记:更新 1 / 待确认 0 / 无人物跳过 2 / 错误 0\n  · a: 胜源\n##CRON_SIGNAL:1##\n"

    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc(raw.encode())

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)

    calls = []

    async def fake_sidecar_chat(prompt, **kw):
        calls.append(prompt)
        return "今天更新了胜源的画像。"

    monkeypatch.setattr(scheduler.providers, "sidecar_chat", fake_sidecar_chat)

    job = _make_script_job()
    await scheduler._run_script_job(job, _noop_coro)

    assert len(calls) == 1
    assert "把统计总结成一句话" in calls[0] and "胜源" in calls[0]
    turns = session_store.load_recent(job["conv"])
    assert turns[0].assistant == "今天更新了胜源的画像。"


@pytest.mark.anyio
async def test_run_script_job_summarizer_failure_falls_back_to_raw(cron_env, monkeypatch):
    """总结调用失败(返回 None,如未配置 DeepSeek/网络错误):原样回退到脚本原文,
    不能把这轮结果丢了。"""
    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc("共处理 1 篇笔记:更新 1 / 待确认 0 / 无人物跳过 0 / 错误 0\n##CRON_SIGNAL:1##\n".encode())

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)

    async def fake_sidecar_chat(*a, **k):
        return None

    monkeypatch.setattr(scheduler.providers, "sidecar_chat", fake_sidecar_chat)

    job = _make_script_job()
    await scheduler._run_script_job(job, _noop_coro)

    turns = session_store.load_recent(job["conv"])
    assert "共处理 1 篇笔记" in turns[0].assistant


@pytest.mark.anyio
async def test_run_script_job_no_summarize_prompt_skips_llm_even_with_signal(cron_env, monkeypatch):
    """job 没配 summarize_prompt:哪怕有信号也不调 LLM(该字段本来就是可选的)。"""
    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc("共处理 1 篇笔记:更新 1 / 待确认 0 / 无人物跳过 0 / 错误 0\n##CRON_SIGNAL:1##\n".encode())

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)

    async def fail_sidecar_chat(*a, **k):
        raise AssertionError("没配 summarize_prompt 不该调 LLM")

    monkeypatch.setattr(scheduler.providers, "sidecar_chat", fail_sidecar_chat)

    job = _make_script_job(summarize_prompt="")
    await scheduler._run_script_job(job, _noop_coro)  # 不抛异常即通过


@pytest.mark.anyio
async def test_run_script_job_command_error_marks_failed_no_summarizer(cron_env, monkeypatch):
    """命令本身跑失败(非 0 退出码):标记 error,原样展示报错,不调 LLM 润色。"""
    async def fake_subprocess_shell(cmd, **kw):
        return _FakeProc(b"Traceback...\nModuleNotFoundError", returncode=1)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)

    async def fail_sidecar_chat(*a, **k):
        raise AssertionError("执行失败不该调 LLM")

    monkeypatch.setattr(scheduler.providers, "sidecar_chat", fail_sidecar_chat)

    job = _make_script_job()
    await scheduler._run_script_job(job, _noop_coro)

    updated = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert updated["last_status"] == "error"
    turns = session_store.load_recent(job["conv"])
    assert "ModuleNotFoundError" in turns[0].assistant


@pytest.mark.anyio
async def test_run_script_job_timeout_explains_and_terminates(cron_env, monkeypatch):
    """超时不能只留下空白异常文本,且必须请求终止遗留脚本进程。"""
    proc = _FakeProc(b"")
    proc.returncode = None

    async def fake_subprocess_shell(cmd, **kw):
        assert kw["start_new_session"] is True
        return proc

    async def fake_wait_for(awaitable, **kw):
        awaitable.close()  # 模拟 wait_for 取消 communicate() 协程
        raise asyncio.TimeoutError

    stopped = []

    async def fake_terminate(p):
        stopped.append(p)

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_shell", fake_subprocess_shell)
    monkeypatch.setattr(scheduler.asyncio, "wait_for", fake_wait_for)
    monkeypatch.setattr(scheduler, "_terminate_script_process", fake_terminate)

    job = _make_script_job()
    await scheduler._run_script_job(job, _noop_coro)

    assert stopped == [proc]
    turns = session_store.load_recent(job["conv"])
    assert f"超过 {scheduler.config.TASK_TIMEOUT_MIN} 分钟" in turns[0].assistant


@pytest.mark.anyio
async def test_run_job_routes_script_mode_to_run_script_job(cron_env, monkeypatch):
    """_run_job 按 mode 路由:script 模式绝不该碰 task_runner/Agent 那条路径。"""
    called = []

    async def fake_run_script_job(job, push, extra_env=None):
        called.append(job["id"])

    monkeypatch.setattr(scheduler, "_run_script_job", fake_run_script_job)

    def fail_dispatch(**kw):
        raise AssertionError("script 模式不该走 task_runner.dispatch")

    monkeypatch.setattr(task_runner, "dispatch", fail_dispatch)

    job = _make_script_job()
    scheduler._run_job(job, _noop_coro)
    await asyncio.sleep(0)  # 让 create_task 包的协程有机会跑一次

    assert called == [job["id"]]


# ── 创建/编辑:脚本模式配置校验与转换 ───────────────────────────────────────


def test_create_and_update_script_job(cron_env):
    """脚本任务持久化 command/总结提示;切回 Agent 时必须清掉脚本字段。"""
    job = scheduler.create_job(
        name="固定巡检", prompt="检查外部服务状态",
        schedule={"kind": "cron", "expr": "0 8 * * *"}, mode="script",
        command="python3 ~/scripts/check.py", summarize_prompt="有异常才简短说明",
    )
    assert job["mode"] == "script"
    assert job["command"] == "python3 ~/scripts/check.py"
    assert job["summarize_prompt"] == "有异常才简短说明"

    updated = scheduler.update_job(
        job["id"], name="固定巡检", prompt="检查外部服务状态",
        schedule={"kind": "cron", "expr": "0 8 * * *"}, mode="agent",
        command="", summarize_prompt="",
    )
    assert updated is not None
    assert "mode" not in updated and "command" not in updated and "summarize_prompt" not in updated


def test_script_job_requires_command(cron_env):
    """脚本任务没命令时拒绝,避免到点后才发现无法运行。"""
    with pytest.raises(ValueError, match="需要非空 command"):
        scheduler.create_job(
            name="坏脚本", prompt="说明", schedule={"kind": "cron", "expr": "0 8 * * *"},
            mode="script", command="",
        )
