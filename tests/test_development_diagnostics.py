"""诊断只读、异常降级、去噪销账和静默信号协议，不读取真实运行目录。"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "development_diagnostics", Path(__file__).resolve().parents[1] / "scripts" / "diagnose_development.py")
diag = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(diag)

_MIB = 1048576
_GIB = 1073741824


@pytest.fixture
def environment(tmp_path, monkeypatch):
    root, data = tmp_path / "source", tmp_path / "runtime"
    root.mkdir()
    data.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=测试", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-m", "初始内容"], check=True, capture_output=True)
    with sqlite3.connect(data / "state.db") as connection:
        connection.executescript("CREATE TABLE projects(path TEXT); "
                                 "CREATE TABLE session_meta(session_key TEXT, worktree_path TEXT);")
    (data / "heartbeat").write_text(str(time.time()))
    (data / "repository-cleanup.json").write_text(json.dumps({"at": time.time(), "results": []}))
    (data / "storage-maintenance.json").write_text(json.dumps(
        {"at": time.time(), "sizes": {}, "limits": {}, "samples": [], "errors": []}))
    monkeypatch.setattr(diag, "machine_issues", lambda _: [])
    return root, data


def fake_disk(monkeypatch, free, total=500 * _GIB):
    monkeypatch.setattr(diag.shutil, "disk_usage",
                        lambda _: type("Usage", (), {"free": free, "total": total})())


def test_storage_budgets_and_growth_only_report_safe_numeric_summary(environment, monkeypatch):
    _, data = environment
    fake_disk(monkeypatch, 400 * _GIB)
    now = time.time()
    report = {"at": now, "sizes": {"附件": 1300 * _MIB},
              "limits": {"附件": 200 * _MIB}, "errors": ["PRIVATE_SECRET"],
              "samples": [{"at": now - 7 * 86400, "sizes": {"附件": 10 * _MIB}}]}
    (data / "storage-maintenance.json").write_text(json.dumps(report))
    issues = diag.storage_issues(data, now)
    # 附件看增长+磁盘，不看固定提醒线；其它类仍保留提醒线。
    assert not any("附件" in issue and "提醒线" in issue for issue in issues)
    assert any("附件增长偏快" in issue for issue in issues)
    assert "PRIVATE_SECRET" not in str(issues)
    assert any("1 项" in issue for issue in issues)


def test_fixed_reminder_line_alone_is_not_an_issue_when_disk_is_roomy(environment, monkeypatch):
    _, data = environment
    fake_disk(monkeypatch, 300 * _GIB)
    now = time.time()
    report = {"at": now, "sizes": {"附件": 2464 * _MIB, "工作树": 2503 * _MIB, "业务副本": 1800 * _MIB},
              "limits": {"附件": 2048 * _MIB, "工作树": 2048 * _MIB, "业务副本": 2048 * _MIB},
              "samples": [{"at": now - 86400, "sizes": {"附件": 2440 * _MIB, "工作树": 2490 * _MIB,
                                                        "业务副本": 1790 * _MIB}}]}
    (data / "storage-maintenance.json").write_text(json.dumps(report))
    assert diag.storage_issues(data, now) == []


def test_capacity_reports_when_remaining_disk_would_be_consumed(environment, monkeypatch):
    _, data = environment
    fake_disk(monkeypatch, 40 * _GIB)
    now = time.time()
    report = {"at": now, "sizes": {"附件": 30 * _GIB, "工作树": 2 * _GIB},
              "limits": {"附件": 2048 * _MIB, "工作树": 2048 * _MIB},
              "samples": [{"at": now - 7 * 86400, "sizes": {"附件": 6 * _GIB, "工作树": 2 * _GIB}}]}
    (data / "storage-maintenance.json").write_text(json.dumps(report))
    issues = diag.storage_issues(data, now)
    assert any("附件增长偏快" in issue for issue in issues)
    assert any("附件占用较大" in issue for issue in issues)
    assert not any("工作树" in issue for issue in issues)


@pytest.mark.parametrize("kind", ["missing", "expired", "future", "symlink", "corrupt"])
def test_storage_receipt_failures_are_actionable(environment, kind):
    root, data = environment
    path = data / "storage-maintenance.json"
    if kind == "missing":
        path.unlink()
    elif kind == "symlink":
        path.unlink()
        path.symlink_to(data / "state.db")
    elif kind == "corrupt":
        path.write_text("PRIVATE_SECRET")
    else:
        value = json.loads(path.read_text())
        value["at"] = 0 if kind == "expired" else time.time() + 86400
        path.write_text(json.dumps(value))
    output = diag.render(diag.diagnose(root, data))
    assert "存储养护" in output and "PRIVATE_SECRET" not in output
    assert output.endswith("##CRON_SIGNAL:1##")


def test_healthy_diagnostics_are_completely_silent_except_signal(environment):
    root, data = environment
    assert diag.diagnose(root, data) == []
    assert diag.render([]) == "##CRON_SIGNAL:0##"


@pytest.mark.parametrize("age", [0, 901, -120])
def test_heartbeat_boundaries(environment, age):
    _, data = environment
    now = time.time()
    os.utime(data / "heartbeat", (now - age, now - age))
    issues = diag.heartbeat_issues(data, now)
    assert bool(issues) == (age != 0)


@pytest.mark.parametrize("kind", ["missing", "corrupt", "symlink"])
def test_database_failures_produce_sanitized_actionable_anomaly(environment, kind):
    root, data = environment
    database = data / "state.db"
    if kind == "missing":
        database.unlink()
    elif kind == "corrupt":
        database.write_text("PRIVATE_SECRET_DATABASE_CONTENT")
    else:
        saved = data / "saved.db"
        database.rename(saved)
        database.symlink_to(saved)
    output = diag.render(diag.diagnose(root, data))
    assert "工作树检查失败" in output
    assert "PRIVATE_SECRET" not in output
    assert output.endswith("##CRON_SIGNAL:1##")
    assert "已自动完成只读检查" in output


def test_notifications_are_a_single_summary_without_repairs(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    diag.reconcile(["磁盘空间不足：剩余 9 GiB", "15 分钟负载偏高：30.0，逻辑核心 10"], "general", root, isolated)
    opened = notices.list_open()
    assert len(opened) == 1
    assert opened[0]["kind"] == "decision"
    assert opened[0]["options"] == ["评估恢复方案", "暂时观察"]
    assert "未修改、删除或重启" in opened[0]["prompt"]
    assert "磁盘" in opened[0]["reason"] and "负载" not in opened[0]["reason"]


def test_same_class_does_not_duplicate_and_class_change_leaves_one(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    diag.reconcile(["运行心跳异常：距当前 20 分钟"], "general", root, isolated)
    diag.reconcile(["运行心跳异常：距当前 30 分钟"], "general", root, isolated)
    opened = notices.list_open()
    assert len(opened) == 1 and "30 分钟" in opened[0]["prompt"]
    diag.reconcile(["磁盘空间不足：剩余 5 GiB"], "general", root, isolated)
    opened = notices.list_open()
    assert len(opened) == 1 and "磁盘" in opened[0]["reason"]


def test_quiet_day_does_not_reopen_a_dismissed_notice(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    issues = ["工作树占用较大：14 GiB"]
    diag.reconcile(issues, "general", root, isolated)
    assert notices.list_open() == []  # 常规异常只汇报，连首轮也不要求用户拍板


def test_dismissed_diagnosis_returns_only_when_severity_changes(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    issues = diag.Issues()
    issues.append("运行心跳异常：距当前 20 分钟")
    now = time.time()
    diag._notify(issues, root, isolated, "general", now)
    notices.set_status(notices.list_open()[0]["id"], "dismissed")
    assert diag._notify(issues, root, isolated, "general", now + 86400) == "##CRON_SIGNAL:0##"
    assert "周汇总" in diag._notify(issues, root, isolated, "general", now + 7 * 86400)
    assert notices.list_open() == []
    issues[0] = "运行心跳异常：距当前 90 分钟"
    assert "90 分钟" in diag._notify(issues, root, isolated, "general", now + 8 * 86400)
    [notice] = notices.list_open()
    assert "90 分钟" in notice["prompt"]


def test_quiet_day_removes_resolved_disk_issue_from_existing_notice(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    heartbeat = "运行心跳异常：距当前 20 分钟"
    diag.reconcile([heartbeat, "磁盘空间不足：剩余 2 GiB"], "general", root, isolated)
    original = notices.list_open()[0]
    diag.reconcile([heartbeat], "general", root, isolated, announce=False)
    current, = notices.list_open()
    assert current["id"] != original["id"]
    assert notices.get(original["id"])["status"] == "dismissed"
    assert "磁盘空间不足" not in current["prompt"] and heartbeat in current["prompt"]


def test_failed_probe_does_not_close_existing_critical_notice(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    diag.reconcile(["磁盘空间不足：剩余 2 GiB"], "general", root, isolated)
    [original] = notices.list_open()
    diag.reconcile(["机器状态检查失败：TimeoutExpired"], "general", root, isolated)
    [current] = notices.list_open()
    assert current["id"] == original["id"]


def test_healthy_probe_can_raise_and_upgrade_alert_while_other_probe_fails(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    issues = ["运行心跳检查失败：TimeoutExpired", "磁盘空间不足：剩余 9 GiB"]
    diag.reconcile(issues, "general", root, isolated)
    [original] = notices.list_open()
    issues[1] = "磁盘空间不足：剩余 2 GiB"
    diag.reconcile(issues, "general", root, isolated)
    [critical] = notices.list_open()
    assert critical["id"] != original["id"] and "2 GiB" in critical["prompt"]
    assert notices.get(original["id"])["status"] == "dismissed"


def test_each_distinct_worktree_stock_increase_is_reported():
    issues, record = diag.Issues(), {}
    issues.append("开发工作树存量增加：50 → 60")
    assert diag._notification_lines(issues, record, 100)[0] == issues
    issues[0] = "开发工作树存量增加：60 → 70"
    assert diag._notification_lines(issues, record, 200)[0] == issues


def test_resolved_issue_closes_old_notice(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    diag.reconcile(["磁盘空间不足：剩余 9 GiB"], "general", root, isolated)
    assert len(notices.list_open()) == 1
    closed = diag.reconcile([], "general", root, isolated)
    assert notices.list_open() == []
    # 销账原因写进运行回执，铃铛里不是无声消失。
    assert any("磁盘" in label for label in closed)
    assert "已自动关闭旧提醒：磁盘" in diag.render([], closed=closed)


def test_other_decisions_are_not_touched(isolated):
    from vococo.memory import notices

    root = Path(__file__).resolve().parents[1]
    notices.add(session_key="session:general", kind="decision", status="expired",
                reason="其他事项", detail="其他事项", prompt="别人登记的事项", options=["好"])
    diag.reconcile(["磁盘空间不足：剩余 9 GiB"], "general", root, isolated)
    diag.reconcile([], "general", root, isolated)
    opened = notices.list_open()
    assert [row["reason"] for row in opened] == ["其他事项"]


def test_stock_baseline_is_silent_and_only_changes_are_reported(environment):
    root, data = environment
    with sqlite3.connect(data / "state.db") as connection:
        connection.execute("INSERT INTO session_meta VALUES (?,?)", ("session:test", str(root / "missing")))
    first = diag.diagnose(root, data)
    assert not any("失效" in issue for issue in first)
    assert not data.joinpath("development-diagnostics.json").exists()  # diagnose 自己不写状态
    state = {"worktrees": {}, "cleanup": {}}
    facts = ["治理存量记录：失效/异常工作树绑定或 Git 登记 1 个（不改动）"]
    assert diag._compare(facts, {}) == []
    label = "失效/异常工作树绑定或 Git 登记"
    assert diag._compare(facts, {label: 3}) == []
    assert diag._compare(facts, {"开发工作树": 2}) == []
    # 状态里按标签存最新数字，下次同类变化能对上。
    assert state == {"worktrees": {}, "cleanup": {}}
    tracking = {"开发工作树": 2}
    diag._compare(facts, tracking)
    assert tracking == {label: 1}
    assert diag._compare(facts, tracking) == []


def test_stock_growth_accumulates_and_decreases_reset_baseline():
    label = "开发工作树"
    state = {label: 50}
    facts = lambda count: [f"治理存量记录：{label} {count} 个"]
    assert diag._compare(facts(59), state) == []
    assert state == {label: 50}
    assert diag._compare(facts(60), state) == [f"{label}存量增加：50 → 60"]
    assert state == {label: 60}
    assert diag._compare(facts(60), state) == []
    assert diag._compare(facts(40), state) == []
    assert state == {label: 40}
    # 兼容旧版本用整句作为键的账本。
    old = {facts(40)[0]: 40}
    assert diag._compare(facts(40), old) == []
    assert old == {label: 40}


@pytest.mark.parametrize("total,orphaned,expected", [(56, 4, 0), (99, 9, 0), (100, 9, 1), (99, 10, 1)])
def test_worktree_raised_thresholds(environment, monkeypatch, total, orphaned, expected):
    root, data = environment
    monkeypatch.setattr(diag, "_worktree_inventory", lambda *args: {
        "total": total, "orphaned": orphaned, "broken": 337, "unreadable": 0})
    issues = diag.diagnose(root, data)
    assert len(issues) == expected


@pytest.mark.parametrize("old_mib,new_mib,alarmed", [
    (2000, 2742, False), (2000, 3023, False), (2000, 3024, True),
    (4096, 6143, False), (4096, 6144, True), (3000, 2000, False),
])
def test_capacity_raised_growth_thresholds(environment, monkeypatch, old_mib, new_mib, alarmed):
    root, _ = environment
    fake_disk(monkeypatch, 300 * _GIB)
    now = time.time()
    report = {"sizes": {"工作树": new_mib * _MIB}, "limits": {"工作树": 2048 * _MIB},
              "samples": [{"at": now - 86400, "sizes": {"工作树": old_mib * _MIB}}]}
    assert bool(diag._capacity_issues(report, now, root)) == alarmed


def test_long_term_growth_informs_prediction_after_one_flat_day(environment, monkeypatch):
    root, _ = environment
    fake_disk(monkeypatch, 35 * _GIB)
    now = time.time()
    report = {"at": now, "sizes": {"工作树": 23 * _GIB}, "limits": {"工作树": 2048 * _MIB},
              "samples": [{"at": now - 30 * 86400, "sizes": {"工作树": 20 * _GIB}},
                          {"at": now - 86400, "sizes": {"工作树": 23 * _GIB}}]}
    assert any("占用较大" in issue for issue in diag._capacity_issues(report, now, root))


def test_weekly_growth_informs_prediction_when_other_windows_are_flat(environment, monkeypatch):
    root, _ = environment
    fake_disk(monkeypatch, 35 * _GIB)
    now = time.time()
    report = {"at": now, "sizes": {"工作树": 23 * _GIB}, "limits": {"工作树": 2048 * _MIB},
              "samples": [{"at": now - 30 * 86400, "sizes": {"工作树": 23 * _GIB}},
                          {"at": now - 7 * 86400, "sizes": {"工作树": 20 * _GIB}},
                          {"at": now - 86400, "sizes": {"工作树": 23 * _GIB}}]}
    assert any("占用较大" in issue for issue in diag._capacity_issues(report, now, root))


def test_legacy_inventory_is_counted_without_listing_identifiers(environment):
    _, data = environment
    rows = [{"path": f"/PRIVATE/path/{index}", "reason": "旧存量仅列清单；有本地配置"} for index in range(25)]
    (data / "repository-cleanup.json").write_text(json.dumps({"at": time.time(), "results": rows}))
    issues, facts = diag.cleanup_issues(data, time.time())
    assert issues == []
    assert len(facts) == 1 and "25 个" in facts[0]
    assert "PRIVATE" not in str(facts)


def test_readonly_database_does_not_allow_writes(environment):
    _, data = environment
    with diag.readonly_database(data / "state.db") as connection:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE forbidden(value TEXT)")
    with sqlite3.connect(data / "state.db") as connection:
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name='forbidden'").fetchone()


def test_unbound_managed_worktree_is_reported_without_removing_it(environment):
    root, data = environment
    path = root / "data" / "worktrees" / "hash" / "test"
    path.parent.mkdir(parents=True)
    subprocess.run(["git", "-C", str(root), "worktree", "add", "-b", "vococo/test", str(path)],
                   check=True, capture_output=True)
    issues, facts = diag.worktree_issues(root, data, max_worktrees=1)
    assert any("数量偏多" in issue for issue in issues)
    assert not any("无会话绑定" in issue for issue in issues)
    assert any("无会话绑定的受管工作树 1 个" in fact for fact in facts)
    assert any("开发工作树 1 个" in fact for fact in facts)
    assert path.is_dir()


def test_broken_binding_is_stock_not_daily_issue(environment):
    root, data = environment
    with sqlite3.connect(data / "state.db") as connection:
        connection.execute("INSERT INTO session_meta VALUES (?,?)", ("session:test", str(root / "missing")))
    issues, facts = diag.worktree_issues(root, data, 30)
    assert not any("失效" in issue for issue in issues)
    assert any("失效/异常工作树绑定或 Git 登记 1 个" in fact for fact in facts)


def test_unreadable_project_repository_is_reported_not_silently_skipped(environment):
    root, data = environment
    broken = root.parent / "broken-project"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nonexistent")
    with sqlite3.connect(data / "state.db") as connection:
        connection.execute("INSERT INTO projects VALUES (?)", (str(broken),))
    issues, _ = diag.worktree_issues(root, data, 30)
    # 读不了的仓库不能悄悄少算，否则存量“看起来减少了”。
    unreadable = [issue for issue in issues if "1 个项目仓库读取工作树登记失败" in issue]
    assert unreadable and diag.classify(unreadable[0]) == "工作树"


@pytest.mark.parametrize("status", ["running", "queued", "done"])
def test_old_task_status_is_checked_without_reading_prompts(environment, status):
    _, data = environment
    folder = data / "voice"
    folder.mkdir()
    with sqlite3.connect(folder / "voice.db") as connection:
        connection.execute("CREATE TABLE tasks(status TEXT, updated_at REAL, prompt TEXT)")
        connection.execute("INSERT INTO tasks VALUES (?,?,?)", (status, time.time() - 90000, "PRIVATE_PROMPT"))
    issues = diag.task_issues(data, time.time())
    assert bool(issues) == (status != "done")
    assert "PRIVATE_PROMPT" not in str(issues)


def test_cleanup_inventory_only_exposes_counts_and_stable_hashes(environment):
    _, data = environment
    rows = [{"path": "/PRIVATE/path/credential-file", "reason": "旧存量仅列清单；有本地配置"},
            {"path": "/PRIVATE/another", "reason": "检查或回收失败：ValueError"}]
    (data / "repository-cleanup.json").write_text(json.dumps({"at": time.time(), "results": rows}))
    output = diag.render(diag.cleanup_issues(data, time.time())[0])
    assert "1 项检查失败" in output and "旧开发工作树" not in output
    assert "PRIVATE" not in output and "credential-file" not in output
    assert output.endswith("##CRON_SIGNAL:1##")


@pytest.mark.parametrize("corrupt", [False, True])
def test_stale_or_corrupt_cleanup_receipt_is_anomaly(environment, corrupt):
    root, data = environment
    report = data / "repository-cleanup.json"
    report.write_text("{BROKEN_SECRET" if corrupt else json.dumps({"at": 0, "results": []}))
    issues = diag.diagnose(root, data)
    assert issues
    assert "BROKEN_SECRET" not in diag.render(issues)


def test_probe_exception_does_not_expose_command_or_secret(environment, monkeypatch):
    root, data = environment
    def fail(_):
        raise RuntimeError("Authorization: Bearer SECRET_MUST_NOT_LEAK")
    monkeypatch.setattr(diag, "machine_issues", fail)
    output = diag.render(diag.diagnose(root, data))
    assert "机器状态检查失败：RuntimeError" in output
    assert "Authorization" not in output and "SECRET" not in output


def test_entrypoint_emits_exactly_one_signal_and_does_not_modify_receipts(environment, monkeypatch, capsys):
    root, data = environment
    names = ("repository-cleanup.json", "storage-maintenance.json", "state.db")
    before = {name: (data / name).read_bytes() for name in names}
    monkeypatch.setattr(sys, "argv", ["diagnose_development.py", "--root", str(root), "--data-dir", str(data)])
    diag.main()
    assert capsys.readouterr().out == "##CRON_SIGNAL:0##\n"
    assert before == {name: (data / name).read_bytes() for name in names}


def test_growth_reminds_weekly_with_latest_sample_and_agent_scope(environment, monkeypatch):
    root, data = environment
    now = time.time()
    issues = diag.Issues()
    issues.extend(["工作树增长偏快：累计新增 12000 MiB", "工作树占用较大：14 GiB"])
    seen = []
    monkeypatch.setattr(diag, "reconcile", lambda rows, *a, announce: seen.append((list(rows), announce)) or [])
    assert "12000 MiB" in diag._notify(issues, root, data, "general", now)
    issues[:] = ["工作树近七天增长偏快：新增 11600 MiB", "工作树占用较大：13 GiB"]
    assert diag._notify(issues, root, data, "general", now + 86400) == "##CRON_SIGNAL:0##"
    assert "11600 MiB" in diag._notify(issues, root, data, "other", now + 86400)
    assert seen[-2] == (list(issues), False)
    assert diag._notify(issues, root, data, "general", now + 7 * 86400 - 1) == "##CRON_SIGNAL:0##"
    summary = diag._notify(issues, root, data, "general", now + 7 * 86400)
    assert "诊断周汇总" in summary and "11600 MiB" in summary and "13 GiB" in summary


def test_new_cleanup_failure_alerts_even_when_count_is_unchanged(environment):
    _, data = environment
    now = time.time()
    path = data / "repository-cleanup.json"
    record = {}
    for day, failed_path, announced in [(0, "/PRIVATE/a", True), (1, "/PRIVATE/a", False), (2, "/PRIVATE/b", True)]:
        at = now + day * 86400
        path.write_text(json.dumps({"at": at, "results": [
            {"path": failed_path, "reason": "检查或回收失败：ValueError", "removed": False}]}))
        issues = diag.Issues()
        issues.extend(diag.cleanup_issues(data, at, issues)[0])
        lines, _ = diag._notification_lines(issues, record, at)
        assert bool(lines) is announced
        assert "PRIVATE" not in str(record) + str(lines)


def test_persistent_storage_failure_waits_but_a_new_failure_alerts(environment):
    _, data = environment
    path = data / "storage-maintenance.json"
    record = {}
    now = time.time()
    for day, errors, announced in [(0, ["日志容量检查失败"], True), (1, ["日志容量检查失败"], False),
                                   (2, ["数据库容量检查失败"], True)]:
        at = now + day * 86400
        path.write_text(json.dumps({"at": at, "sizes": {}, "limits": {}, "errors": errors}))
        issues = diag.Issues()
        issues.extend(diag.storage_issues(data, at, snapshot=issues))
        assert bool(diag._notification_lines(issues, record, at)[0]) is announced


@pytest.mark.parametrize("hours, delta, expected", [(24, 2, True), (24, 1.99, False), (48, 3, False)])
def test_rapid_worktree_growth_uses_real_daily_samples(environment, monkeypatch, hours, delta, expected):
    _, data = environment
    fake_disk(monkeypatch, 300 * _GIB)
    now = time.time()
    path = data / "storage-maintenance.json"
    path.write_text(json.dumps({"at": now, "sizes": {"工作树": int((20 + delta) * _GIB)}, "limits": {},
                                "samples": [{"at": now - hours * 3600, "sizes": {"工作树": 20 * _GIB}}]}))
    issues = diag.Issues()
    issues.extend(diag.storage_issues(data, now, snapshot=issues))
    record = {"weekly_at": now - 86400, "weekly_keys": ["工作树增长偏快", "工作树占用较大"]}
    lines, _ = diag._notification_lines(issues, record, now)
    assert any("单日净增" in line for line in lines) is expected
    assert not any("单日净增" in line for line in diag._notification_lines(issues, record, now + 1)[0])
    issues.extend(["磁盘空间不足：剩余 2 GiB", "运行心跳异常：距当前 40 分钟"])
    assert diag._notification_lines(issues, record, now + 2)[0][-2:] == list(issues[-2:])
    assert diag._notification_lines(issues, record, now + 3)[0] == []


def test_cleanup_release_is_reported_once_without_opening_notice(environment, monkeypatch):
    root, data = environment
    now = time.time()
    (data / "repository-cleanup.json").write_text(json.dumps({"at": now - 1, "results": [
        {"path": "/PRIVATE/a", "reason": "已回收", "removed": True, "bytes": 2 * _GIB},
        {"path": "/PRIVATE/b", "reason": "已回收", "removed": True, "bytes": 512 * _MIB},
        {"path": "/PRIVATE/c", "reason": "成果保留", "removed": False, "bytes": 4 * _GIB}]}))
    issues = diag.diagnose(root, data)
    issues.storage_at, issues.worktree_change = now, (now - 86400, -2 * _GIB)
    calls = []
    monkeypatch.setattr(diag, "reconcile", lambda rows, *a, announce: calls.append((list(rows), announce)) or [])
    first = diag._notify(issues, root, data, "general", now)
    assert "本次清理 2 个工作树，原占用约 2.50 GiB" in first
    assert "净减少" not in first and "PRIVATE" not in first and "诊断异常" not in first
    assert first.endswith("##CRON_SIGNAL:1##")
    assert diag._notify(issues, root, data, "general", now + 1) == "##CRON_SIGNAL:0##"
    assert calls == [([], False), ([], False)]


def test_cleanup_report_catches_up_after_new_empty_receipt(environment):
    _, data = environment
    now = time.time()
    path = data / "repository-cleanup.json"
    path.write_text(json.dumps({"at": now, "results": [], "releases": [
        {"at": now - 86400, "count": 2, "bytes": _GIB},
        {"at": now - 8 * 86400, "count": 10, "bytes": 10 * _GIB}]}))
    issues = diag.Issues()
    assert diag.cleanup_issues(data, now, issues) == ([], [])
    record = {}
    assert diag._worktree_updates(issues, record) == ["补报回收记录：1 轮共清理 2 个工作树，原占用约 1.00 GiB"]
    assert diag._worktree_updates(issues, record) == []


def test_cleanup_and_urgent_issue_share_one_notification(environment, monkeypatch):
    root, data = environment
    now = time.time()
    issues = diag.Issues()
    issues.append("磁盘空间不足：剩余 2 GiB")
    issues.cleanup_receipt_at = now
    issues.releases = [{"at": now, "count": 1, "bytes": None}]
    monkeypatch.setattr(diag, "reconcile", lambda rows, *a, announce: [])
    output = diag._notify(issues, root, data, "general", now)
    assert "磁盘空间不足" in output and "本次清理 1 个工作树" in output
    assert "原占用约" not in output and output.count("##CRON_SIGNAL:") == 1


def test_unconfirmed_worktree_decline_is_not_called_cleanup(environment, monkeypatch):
    _, data = environment
    fake_disk(monkeypatch, 300 * _GIB)
    now = time.time()
    path = data / "storage-maintenance.json"
    path.write_text(json.dumps({"at": now, "sizes": {"工作树": 12 * _GIB}, "limits": {},
                                "samples": [{"at": now - 86400, "sizes": {"工作树": 14 * _GIB}}]}))
    issues = diag.Issues()
    diag.storage_issues(data, now, snapshot=issues)
    record = {}
    assert diag._worktree_updates(issues, record) == ["工作树占用较上次采样净减少 2.00 GiB（未计作清理释放）"]
    assert diag._worktree_updates(issues, record) == []


def test_growth_notice_failure_does_not_suppress_retry(environment, monkeypatch, capsys):
    root, data = environment
    issues = diag.Issues()
    issues.append("工作树增长偏快：一段增长")
    monkeypatch.setattr(diag, "diagnose", lambda *a, **kw: issues)
    monkeypatch.setattr(sys, "argv", ["diagnose_development.py", "--root", str(root),
                                  "--data-dir", str(data), "--notify-agent", "general"])
    monkeypatch.setattr(diag, "reconcile", lambda *a, **kw: (_ for _ in ()).throw(ValueError()))
    diag.main()
    assert "诊断通知登记失败" in capsys.readouterr().out
    monkeypatch.setattr(diag, "reconcile", lambda *a, **kw: [])
    diag.main()
    assert "工作树增长偏快" in capsys.readouterr().out


def test_machine_disk_and_load_thresholds_are_numeric_only(tmp_path, monkeypatch):
    monkeypatch.setattr(diag.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 1, "total": 100})())
    monkeypatch.setattr(diag.os, "getloadavg", lambda: (100, 100, 100))
    monkeypatch.setattr(diag.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(diag.sys, "platform", "linux")
    issues = diag.machine_issues(tmp_path)
    assert len(issues) == 2
    assert "磁盘空间不足" in issues[0] and "负载偏高" in issues[1]


def test_worktree_capacity_works_without_separate_business_copy_key(environment, monkeypatch):
    _, data = environment
    fake_disk(monkeypatch, 20 * _GIB)
    now = time.time()
    report = {"at": now, "sizes": {"工作树": 21 * _GIB}, "limits": {"工作树": 2048 * _MIB},
              "samples": [{"at": now - 21 * 86400, "sizes": {"工作树": 3 * _GIB}}]}
    (data / "storage-maintenance.json").write_text(json.dumps(report))
    issues = diag.storage_issues(data, now)
    assert any("工作树增长偏快" in issue for issue in issues)
    assert any("工作树占用较大" in issue for issue in issues)


def test_slow_growth_is_seen_over_the_full_sample_window(environment, monkeypatch):
    _, data = environment
    fake_disk(monkeypatch, 60 * _GIB)
    now = time.time()
    # 每天 50 MiB：单次对比看不出，29 天累计 1450 MiB 且超过 50% 要能被识别。
    samples = [{"at": now - day * 86400, "sizes": {"附件": (3072 - day * 50) * _MIB}} for day in range(29, -1, -1)]
    report = {"at": now, "sizes": {"附件": 3072 * _MIB}, "limits": {"附件": 2048 * _MIB}, "samples": samples}
    (data / "storage-maintenance.json").write_text(json.dumps(report))
    assert any("附件增长偏快" in issue for issue in diag.storage_issues(data, now))


def test_same_class_pending_notice_is_not_closed_and_other_sessions_untouched(isolated):
    from vococo.memory import agents, notices

    root = Path(__file__).resolve().parents[1]
    diag.reconcile(["运行心跳异常：距当前 20 分钟"], "general", root, isolated)
    owner_session = agents.main_session_key(agents.get("general"))
    notices.add(session_key="session:other", kind="decision", status="expired",
                reason="机器诊断：磁盘", detail="机器诊断：磁盘", prompt="别处登记", options=["好"])
    diag.reconcile([], "general", root, isolated)
    opened = notices.list_open()
    assert [row["session_key"] for row in opened] == ["session:other"]
    assert owner_session
