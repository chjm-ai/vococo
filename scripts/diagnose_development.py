#!/usr/bin/env python3
"""机器及开发工作树自动只读诊断；常规异常只汇报，需人工介入才进铃铛。

去噪与销账约定（2026-11-14）：
- 已确认保留、且不再变化的存量记入 data/development-diagnostics.json，不再每天要求拍板；
  存量累计新增 10 个才提醒，减少不报警，不逐个罗列（2026-11-15 上调阈值）。
- 容量只在“增长速度偏快”或“磁盘剩余会因此吃紧”时报警，不因超过固定提醒线就报。
- 持续异常首次提醒，之后每七天汇总；关键故障和工作树单日大幅增长不等周报。
- 确认回收或占用明显下降只播报变化，不进铃铛；诊断不删除目录、分支或附件原件。
"""
from __future__ import annotations

import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time

_MIB = 1048576
_GIB = 1073741824
_WEEK = 7 * 86400
_RAPID_GROWTH = "工作树单日净增"
_CLEANUP_FAILURE = "仓库巡检有"
_STORAGE_FAILURE = "存储养护有"
# 容量组拆开算：业务副本是否正常占用不该让工作树单独背锅。
_CAPACITY_GROUPS = {"附件": ("附件",), "工作树": ("工作树", "业务副本")}
_REASON_PREFIX = "机器诊断："
_FACT = re.compile(r"：(\D*?)\s*(\d+)")


def command(*args: str) -> str:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1")
    result = subprocess.run(args, env=environment, capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise ValueError("诊断命令失败")
    return result.stdout.strip()


def readonly_database(path: Path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("数据库不存在或路径异常")
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    connection.execute("PRAGMA query_only=ON")
    return closing(connection)


class Issues(list):
    """异常清单及本轮实际读到的采样；变化信息不作为异常入铃铛。"""

    def __init__(self):
        super().__init__()
        self.failures: dict[str, set[str]] = {}
        self.cleanup_receipt_at: float | None = None
        self.releases: list[dict] = []
        self.storage_at: float | None = None
        self.worktree_change: tuple[float, int] | None = None


def machine_issues(root: Path) -> list[str]:
    issues = []
    disk = shutil.disk_usage(root)
    free_gb = disk.free / _GIB
    if free_gb < 10 or disk.free / disk.total < 0.05:
        issues.append(f"磁盘空间不足：剩余 {free_gb:.1f} GiB（{disk.free / disk.total:.1%}）")
    load = os.getloadavg()[2]
    cores = os.cpu_count() or 1
    if load > cores * 1.5:
        issues.append(f"15 分钟负载偏高：{load:.1f}，逻辑核心 {cores}")
    if sys.platform == "darwin":
        pressure = int(command("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"))
        if pressure not in (1,):
            issues.append(f"系统内存压力告警：级别 {pressure}")
    return issues


def heartbeat_issues(data: Path, now: float) -> list[str]:
    heartbeat = data / "heartbeat"
    if heartbeat.is_symlink() or not heartbeat.is_file():
        return ["运行心跳缺失或路径异常，请核对是否正在运行服务"]
    age = now - heartbeat.stat().st_mtime
    if age > 900 or age < -60:
        return [f"运行心跳异常：距当前 {age / 60:.0f} 分钟"]
    return []


def task_issues(data: Path, now: float) -> list[str]:
    path = data / "voice" / "voice.db"
    if not path.exists():
        return []
    with readonly_database(path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE status IN ('running','queued') AND updated_at<?",
            (now - 86400,),
        ).fetchone()[0]
    return [f"有 {count} 个运行/排队任务超过 24 小时未更新，需核对，勿自动取消"] if count else []


def worktree_listing(root: Path) -> list[dict]:
    text = command("git", "--no-replace-objects", "-C", str(root), "worktree", "list", "--porcelain", "-z")
    rows = []
    for block in text.split("\0\0"):
        fields = [field for field in block.split("\0") if field]
        if fields:
            rows.append(dict(field.split(" ", 1) if " " in field else (field, "") for field in fields))
    return rows


def _worktree_inventory(roots: list[Path], bindings: set[str], data: Path) -> dict:
    total, orphaned, broken = set(), set(), set()
    unreadable = 0
    for root in roots:
        if not (root / ".git").exists():
            continue
        try:
            rows = worktree_listing(root)[1:]
        except (OSError, ValueError, subprocess.SubprocessError):
            # 读不了就少统计了这个仓库，必须报出来，不能让存量“看起来减少了”。
            unreadable += 1
            continue
        for row in rows:
            path = Path(row["worktree"])
            if not (path.is_relative_to(root / "data" / "worktrees")
                    or path.is_relative_to(data / "worktrees") or str(path) in bindings):
                continue
            total.add(str(path))
            if str(path) not in bindings:
                orphaned.add(str(path))
            if "prunable" in row or not path.is_dir() or path.is_symlink():
                broken.add(str(path))
    broken.update(path for path in bindings if not Path(path).is_dir())
    return {"total": len(total), "orphaned": len(orphaned), "broken": len(broken), "unreadable": unreadable}


def worktree_issues(root: Path, data: Path, max_worktrees: int) -> tuple[list[str], list[str]]:
    """返回 (每次都要人看的异常, 只在变化时报告一次的存量)。"""
    with readonly_database(data / "state.db") as connection:
        roots = {root, *(Path(row[0]).expanduser().resolve()
                         for row in connection.execute("SELECT path FROM projects"))}
        bindings = {row[0] for row in connection.execute(
            "SELECT worktree_path FROM session_meta WHERE worktree_path IS NOT NULL AND worktree_path!=''")}
    inventory = _worktree_inventory(sorted(roots), bindings, data)
    issues = []
    if inventory["total"] >= max_worktrees:
        issues.append(f"开发工作树数量偏多：{inventory['total']} 个（阈值 {max_worktrees}）")
    if inventory["orphaned"] >= 10:
        issues.append(f"发现 {inventory['orphaned']} 个无会话绑定的受管工作树（阈值 10）；仅列清单，不自动删除")
    if inventory["unreadable"]:
        issues.append(f"工作树统计可能不全：有 {inventory['unreadable']} 个项目仓库读取工作树登记失败，请只读排查")
    facts = [f"治理存量记录：失效/异常工作树绑定或 Git 登记 {inventory['broken']} 个（不改动）",
             f"治理存量记录：无会话绑定的受管工作树 {inventory['orphaned']} 个（不改动）",
             f"治理存量记录：开发工作树 {inventory['total']} 个"]
    return issues, facts


def _failure_keys(values) -> set[str]:
    # 原始路径和错误文案只用于识别新失败，不写入通知或状态文件。
    return {hashlib.sha256(json.dumps(value).encode()).hexdigest() for value in values}


def _cleanup_releases(report: dict, at: float) -> list[dict]:
    if "releases" in report:
        return [row for row in report["releases"] if isinstance(row, dict)
                and type(row.get("at")) in (int, float) and at - _WEEK <= row["at"] <= at
                and type(row.get("count")) is int and row["count"] > 0]
    # 旧服务还未重启时只提供最近一次回执。
    removed = [row.get("bytes") for row in report["results"] if row.get("removed") is True]
    if not removed:
        return []
    size = sum(removed) if all(type(value) is int and value >= 0 for value in removed) else None
    return [{"at": at, "count": len(removed), "bytes": size}]


def cleanup_issues(data: Path, now: float, snapshot: Issues | None = None) -> tuple[list[str], list[str]]:
    path = data / "repository-cleanup.json"
    if not path.exists():
        return ["尚无每日仓库巡检回执，请核对服务版本和巡检是否启用"], []
    if path.is_symlink():
        raise ValueError("巡检回执路径异常")
    report = json.loads(path.read_text())
    at = float(report["at"])
    if now - at > 2 * 86400:
        return ["每日仓库巡检回执已超过 48 小时未更新"], []
    if not at <= now:
        return ["每日仓库巡检回执时间异常"], []
    rows = report["results"]
    failed = [row for row in rows if "失败" in row["reason"]]
    legacy = [row for row in rows if row["reason"].startswith("旧存量仅列清单")]
    issues = [f"{_CLEANUP_FAILURE} {len(failed)} 项检查失败，成果已保留"] if failed else []
    if snapshot is not None:
        snapshot.releases = _cleanup_releases(report, at)
        snapshot.cleanup_receipt_at = at
        snapshot.failures[_CLEANUP_FAILURE] = _failure_keys([row.get("path"), row["reason"]] for row in failed)
    facts = []
    if legacy:
        # 只报数量变化，不逐个列 ID；确认保留后不再每天要求拍板。
        digest = hashlib.sha256("\0".join(sorted(row["path"] for row in legacy)).encode()).hexdigest()[:10]
        facts.append(f"治理存量记录：待人工确认的旧开发工作树 {len(legacy)} 个（组 {digest}）")
    return issues, facts


def _capacity_issues(report: dict, now: float, root: Path) -> list[str]:
    """容量看增长速度和磁盘剩余：超过固定提醒线本身不算异常。"""
    issues = []
    sizes, limits = report["sizes"], report["limits"]
    samples = report.get("samples", [])
    disk = shutil.disk_usage(root)
    free, total = disk.free, disk.total
    for label, members in _CAPACITY_GROUPS.items():
        # 上游把业务副本并进了“工作树”，没有单独的“业务副本”键；有就加，没有就只算工作树。
        if any(sizes.get(name) is None for name in members if name != "业务副本"):
            continue
        members = [name for name in members if sizes.get(name) is not None]
        size = sum(sizes[name] for name in members)
        limit = max(sum(limits.get(name, 0) for name in members) or 2048 * _MIB, 256 * _MIB)
        daily = 0
        # 用实际采样时间，而不是诊断运行时间，避免旧回执每天多算一天。
        sampled_at = report.get("at", now)
        previous = [row for row in samples
                    if 20 * 3600 <= sampled_at - row["at"] <= 31 * 86400
                    and all(name in row["sizes"] for name in members)]
        if previous:
            old = max(previous, key=lambda row: row["at"])
            old_size = sum(old["sizes"][name] for name in members)
            growth = size - old_size
            days = (sampled_at - old["at"]) / 86400
            if growth >= _GIB and growth >= old_size * 0.5:
                start = time.strftime("%m-%d %H:%M", time.localtime(old["at"]))
                end = time.strftime("%m-%d %H:%M", time.localtime(sampled_at))
                issues.append(f"{label}增长偏快：{start} 至 {end} 新增 {growth / _MIB:.0f} MiB；需人工审核")
            daily = growth / days
        trend = [row for row in previous if sampled_at - row["at"] <= 8 * 86400]
        if trend:
            week = min(trend, key=lambda row: abs(sampled_at - row["at"] - 7 * 86400))
            week_old = sum(week["sizes"][name] for name in members)
            week_growth = size - week_old
            daily = max(daily, week_growth / ((sampled_at - week["at"]) / 86400))
            if week["at"] != old["at"] and week_growth >= _GIB and week_growth >= week_old * 0.5:
                start = time.strftime("%m-%d %H:%M", time.localtime(week["at"]))
                end = time.strftime("%m-%d %H:%M", time.localtime(sampled_at))
                issues.append(f"{label}近七天增长偏快：{start} 至 {end} 新增 {week_growth / _MIB:.0f} MiB；需人工审核")
        if previous:
            oldest = min(previous, key=lambda row: row["at"])
            oldest_size = sum(oldest["sizes"][name] for name in members)
            long_growth = size - oldest_size
            daily = max(daily, long_growth / ((sampled_at - oldest["at"]) / 86400))
            if (oldest["at"] != old["at"] and sampled_at - oldest["at"] > 8 * 86400
                    and long_growth >= _GIB and long_growth >= oldest_size * 0.5):
                start = time.strftime("%m-%d %H:%M", time.localtime(oldest["at"]))
                end = time.strftime("%m-%d %H:%M", time.localtime(sampled_at))
                issues.append(f"{label}增长偏快：{start} 至 {end} 累计新增 {long_growth / _MIB:.0f} MiB；需人工审核")
        if size < max(3 * limit, 10 * _GIB):
            continue
        # 按日均增速外推，看会不会在半年内把磁盘余量吃光（扣除 5% 系统缓冲）。
        days_left = (free - 0.05 * total) / daily if daily > 0 else float("inf")
        if size >= 0.15 * total or days_left < 180:
            issues.append(f"{label}占用较大：{size / _GIB:.1f} GiB，磁盘仅剩 {free / _GIB:.1f} GiB；"
                          "按当前增速会挤占运行空间，需审核保留策略，不自动删除成果")
    return issues


def _worktree_daily_change(report: dict, at: float) -> tuple[float, int] | None:
    group = _CAPACITY_GROUPS["工作树"]
    sizes = report["sizes"]
    if sizes.get("工作树") is None:
        return None
    members = tuple(name for name in group if sizes.get(name) is not None)
    # 跳过漏采后跨多天的比较，也不混用包含或不包含业务副本的口径。
    recent = [row for row in report.get("samples", []) if 20 * 3600 <= at - row["at"] <= 28 * 3600
              and tuple(name for name in group if row["sizes"].get(name) is not None) == members]
    if not recent:
        return None
    old = max(recent, key=lambda row: row["at"])
    return old["at"], sum(sizes[name] - old["sizes"][name] for name in members)


def storage_issues(data: Path, now: float, root: Path | None = None,
                   snapshot: Issues | None = None) -> list[str]:
    path = data / "storage-maintenance.json"
    if not path.exists():
        return ["尚无每日存储养护回执，请核对服务版本和巡检是否启用"]
    if path.is_symlink():
        raise ValueError("存储回执路径异常")
    report = json.loads(path.read_text())
    at = float(report["at"])
    if not 0 <= now - at <= 2 * 86400:
        return ["每日存储养护回执已过期或时间异常"]
    issues = _capacity_issues(report, now, root or data)
    change = _worktree_daily_change(report, at)
    if change and change[1] >= 2 * _GIB:
        issues.insert(0, f"{_RAPID_GROWTH} {change[1] / _GIB:.2f} GiB；需人工审核")
    for label in ("恢复备份", "数据库", "日志", "提示词缓存", "视频预览"):
        size = report["sizes"].get(label)
        if size is None:
            continue
        if size >= report["limits"][label]:
            issues.append(f"{label}容量偏高：{size / _MIB:.0f} MiB；请审核保留策略，不自动删除成果")
        sampled_at = float(report["at"])
        samples = [row for row in report.get("samples", [])
                   if 20 * 3600 <= sampled_at - row["at"] <= 8 * 86400 and label in row["sizes"]]
        if samples:
            previous = min(samples, key=lambda row: abs(sampled_at - row["at"] - 7 * 86400))
            growth = size - previous["sizes"][label]
            if growth >= 256 * _MIB and growth >= previous["sizes"][label] * 0.2:
                start = time.strftime("%m-%d %H:%M", time.localtime(previous["at"]))
                end = time.strftime("%m-%d %H:%M", time.localtime(sampled_at))
                issues.append(f"{label}增长偏快：{start} 至 {end} 新增 {growth / _MIB:.0f} MiB；需人工审核")
    errors = report.get("errors", [])
    if errors:
        issues.append(f"{_STORAGE_FAILURE} {len(errors)} 项检查或回收失败；未处理内容已保留")
    if snapshot is not None:
        snapshot.storage_at, snapshot.worktree_change = at, change
        snapshot.failures[_STORAGE_FAILURE] = _failure_keys(errors)
    return issues


# 每条异常归到固定分类，作为铃铛去重键；未列出的按前缀截取。
_CLASSIFY = (
    ("心跳", ("运行心跳",)),
    ("任务滞留", ("运行/排队任务",)),
    ("工作树检查失败", ("工作树检查失败",)),
    ("工作树", ("工作树", "无会话绑定")),
    ("磁盘", ("磁盘空间",)),
    ("负载", ("负载偏高",)),
    ("内存", ("内存压力",)),
    ("巡检失败", ("检查失败", "验证未通过", "尚未初始化", "回收失败", "超过 48 小时未更新", "尚无每日")),
    ("容量", ("容量", "增长偏快", "占用较大")),
)


def classify(issue: str) -> str:
    for label, prefixes in _CLASSIFY:
        if issue.startswith(prefixes):
            return label
    return issue.split("：", 1)[0][:12]


def _state_path(data) -> Path:
    return Path(data) / "development-diagnostics.json"


def _load_state(data) -> dict:
    path = _state_path(data)
    if path.is_symlink() or not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _save_state(data, state: dict, now: float) -> None:
    # 账本写不进去不影响诊断本身，只是明天还会再报一次；路径异常同样不溯源。
    path = _state_path(data)
    try:
        path.write_text(json.dumps({**state, "at": now}, ensure_ascii=False, indent=2))
    except OSError:
        pass


def _compare(facts: list[str], previous: dict) -> list[str]:
    """存量累计新增 10 个才报告；下降更新基线，小幅增长保留原基线，避免漏掉慢增长。"""
    issues = []
    current = {}
    for fact in facts:
        match = _FACT.search(fact)
        if not match:
            continue
        label, count = match.group(1).strip(), int(match.group(2))
        # 按标签对上一条旧记录：数量变了文字也变，不能拿整句当键。
        previous = previous if isinstance(previous, dict) else {}
        old = previous.get(label, previous.get(fact))
        current[label] = count
        if old is None:
            continue  # 首次采样只建立基线，已确认的历史存量不重新报警。
        if count - old >= 10:
            issues.append(f"{label}存量增加：{old} → {count}")
        elif count > old:
            current[label] = old
    if isinstance(previous, dict):
        # 原地保存提醒基线；旧版本整句键在下一次比对后自然淘汰。
        previous.clear()
        previous.update(current)
    return issues


def diagnose(root: Path, data: Path, *, max_worktrees: int = 100,
             state: dict | None = None) -> Issues:
    now = time.time()
    if state is None:
        state = _load_state(data)
    issues = Issues()

    probes = {"机器状态": lambda: machine_issues(root),
              "运行心跳": lambda: heartbeat_issues(data, now),
              "任务状态": lambda: task_issues(data, now)}
    for label, probe in probes.items():
        try:
            issues.extend(probe())
        except Exception as exc:
            # 命令异常可能带配置/凭据，不输出 stderr 或异常原文。
            issues.append(f"{label}检查失败：{type(exc).__name__}；未执行任何修复或删除")
    try:
        found, facts = worktree_issues(root, data, max_worktrees)
        issues.extend(found + _compare(facts, state.setdefault("worktrees", {})))
    except Exception as exc:
        issues.append(f"工作树检查失败：{type(exc).__name__}；未执行任何修复或删除")
    try:
        found, facts = cleanup_issues(data, now, issues)
        issues.extend(found + _compare(facts, state.setdefault("cleanup", {})))
    except Exception as exc:
        issues.append(f"回收巡检检查失败：{type(exc).__name__}；未执行任何修复或删除")
    try:
        issues.extend(storage_issues(data, now, root, issues))
    except Exception as exc:
        issues.append(f"存储养护检查失败：{type(exc).__name__}；未执行任何修复或删除")
    return issues


def render(issues: list[str], updates: list[str] | None = None, *,
           weekly: bool = False, closed: list[str] | None = None) -> str:
    if not issues and not updates and not closed:
        return "##CRON_SIGNAL:0##"
    lines = ["运行机器 / 开发工作树诊断周汇总" if weekly else
             "运行机器 / 开发工作树诊断异常" if issues else
             "开发工作树占用变化" if updates else "巡检复查结果"]
    lines.extend(f"- {line}" for line in [*issues, *(updates or [])])
    if issues:
        lines.append("已自动完成只读检查；仅需人工介入的告警才进铃铛。未执行修复、删除或重启。")
    if closed:
        lines.append("已自动关闭旧提醒：" + "、".join(closed))
    return "\n".join([*lines, "##CRON_SIGNAL:1##"])


def _keep_state(state: dict) -> dict:
    return {key: value for key, value in state.items() if key != "at"}


def _urgent_key(issue: str) -> str:
    if issue.startswith("磁盘空间不足："):
        match = re.search(r"剩余 ([0-9.]+) GiB", issue)
        return "磁盘严重不足" if match and float(match[1]) < 3 else "磁盘不足"
    if issue.startswith(("运行心跳异常：", "运行心跳缺失")):
        match = re.search(r"当前 (-?\d+) 分钟", issue)
        return "心跳长时间中断" if match and int(match[1]) >= 60 else "心跳异常"
    if issue.startswith("系统内存压力告警：级别 4"):
        return "内存严重不足"
    return ""


def _weekly_key(issue: str) -> str | None:
    for prefix in (_CLEANUP_FAILURE, _STORAGE_FAILURE, "系统内存压力告警：级别 2", "开发工作树数量偏多"):
        if issue.startswith(prefix):
            return prefix
    if issue.startswith("发现 ") and "无会话绑定的受管工作树" in issue:
        return "无会话绑定的受管工作树"
    heading = issue.split("：", 1)[0]
    for suffix in ("增长偏快", "容量偏高", "占用较大"):
        if heading.endswith(suffix):
            return heading.replace("近七天增长偏快", "增长偏快")
    return None


def _notification_lines(issues: Issues, record: dict, now: float) -> tuple[list[str], bool]:
    keys = [_weekly_key(issue) or classify(issue) for issue in issues]
    urgent = {_urgent_key(issue) for issue in issues} - {""}
    prior_urgent = set(record.get("urgent_keys", []))
    active = {key for issue, key in zip(issues, keys) if not issue.startswith(_RAPID_GROWTH)}
    previous = set(record.get("weekly_keys", []))
    last = record.get("weekly_at")
    weekly = bool(active and last is not None and (now < last or now - last >= _WEEK))
    old_failures = record.get("failures", {})
    new_failures = {key for key, hashes in issues.failures.items() if hashes - set(old_failures.get(key, []))}
    lines = []
    for issue, key in zip(issues, keys):
        if issue.startswith(_RAPID_GROWTH):
            if issues.storage_at is not None and issues.storage_at > record.get("rapid_at", 0):
                lines.append(issue)
                record["rapid_at"] = issues.storage_at
        elif (weekly or key not in previous or key in new_failures or "存量增加：" in issue
              or _urgent_key(issue) in urgent - prior_urgent):
            lines.append(issue)
    record["urgent_keys"] = sorted(urgent)
    record["weekly_keys"] = sorted(active)
    if not active:
        record.pop("weekly_at", None)
    elif last is None or weekly:
        record["weekly_at"] = now
    record["failures"] = {**old_failures, **{key: sorted(hashes) for key, hashes in issues.failures.items()}}
    return lines, weekly


def _worktree_updates(issues: Issues, record: dict) -> list[str]:
    last_cleanup = record.get("released_at", 0)
    unseen = [row for row in issues.releases if row["at"] > last_cleanup]
    updates = []
    if unseen:
        record["released_at"] = max(row["at"] for row in unseen)
        count = sum(row["count"] for row in unseen)
        sizes = [row.get("bytes") for row in unseen]
        if len(unseen) == 1 and record["released_at"] == issues.cleanup_receipt_at:
            line = f"本次清理 {count} 个工作树"
        else:
            line = f"补报回收记录：{len(unseen)} 轮共清理 {count} 个工作树"
        if all(type(size) is int and size >= 0 for size in sizes):
            line += f"，原占用约 {sum(sizes) / _GIB:.2f} GiB"
        updates.append(line)
    if issues.worktree_change is None or issues.storage_at is None:
        return updates
    start, change = issues.worktree_change
    if change > -_GIB or issues.storage_at <= record.get("decline_at", 0):
        return updates
    record["decline_at"] = issues.storage_at
    cleanup_times = [last_cleanup, *(row["at"] for row in issues.releases)]
    if not any(start <= at <= issues.storage_at for at in cleanup_times):
        updates.append(f"工作树占用较上次采样净减少 {-change / _GIB:.2f} GiB（未计作清理释放）")
    return updates


def _unread_health(issues: list[str]) -> tuple[str, ...]:
    prefixes = []
    if any(issue.startswith("机器状态检查失败：") for issue in issues):
        prefixes.extend(("磁盘", "内存"))
    if any(issue.startswith("运行心跳检查失败：") for issue in issues):
        prefixes.append("心跳")
    return tuple(prefixes)


def _urgent_notice_lines(issues: list[str], open_rows: list[dict]) -> list[str]:
    urgent = [issue for issue in issues if _urgent_key(issue)]
    unread = _unread_health(issues)
    for row in open_rows:
        for line in row["prompt"].splitlines():
            issue = line.removeprefix("- ").removesuffix("（本轮未复核）")
            if (key := _urgent_key(issue)) and key.startswith(unread):
                urgent.append(issue + "（本轮未复核）")
    return list(dict.fromkeys(urgent))


def reconcile(issues: list[str], agent_id: str, root: Path, data, now: float | None = None,
              *, announce: bool = True) -> list[str]:
    """同次巡检只留一条提醒、只登记需要拍板的；问题消失后自动关闭旧提醒。"""
    now = time.time() if now is None else now
    state = _load_state(data)
    sys.path.insert(0, str(root))
    from vococo.memory import agents, notices

    owner = agents.get(agent_id)
    if not owner:
        raise ValueError("诊断归属 Agent 不存在")
    session_key = agents.main_session_key(owner)
    open_rows = [row for row in notices.list_open(1000)
                 if row["kind"] == "decision" and row["reason"].startswith(_REASON_PREFIX)
                 and row["session_key"] == session_key]
    urgent = _urgent_notice_lines(issues, open_rows)
    keep = _sync_notice(notices, session_key, open_rows, urgent, announce) if urgent else set()
    if not issues:
        # 没异常但存量有变化：结果写进状态文件，不进铃铛（不需要拍板）。
        for row in open_rows:
            detail = row["prompt"].split("\n", 1)[1].split("\n尚未判断根因")[0] if "\n" in row["prompt"] else ""
            if "存量" not in detail:
                continue
            state.setdefault("changes", []).append({"at": now, "detail": detail, "text": "已复查，无需拍板"})
        state["changes"] = state.get("changes", [])[-30:]
        _save_state(data, _keep_state(state), now)
    # 本次仍存在的提醒保留；其余（含同会话旧分类、已解决分类）一律销账。
    closed = []
    for row in open_rows:
        if row["id"] in keep or row["status"] != "expired":
            continue  # 正在处理的决定不替主人关
        if notices.set_status(row["id"], "dismissed", "已按本轮巡检结果更新提醒", expected="expired"):
            closed.append(row["reason"][len(_REASON_PREFIX):] or row["reason"])
    return closed


def _sync_notice(notices, session_key: str, open_rows: list[dict], issues: list[str], announce: bool) -> set[str]:
    reason = _REASON_PREFIX + "、".join(sorted({_urgent_key(issue) for issue in issues}))
    prompt = ("机器诊断已自动完成只读检查：\n" + "\n".join(f"- {issue}" for issue in issues)
              + "\n未修改、删除或重启。请决定是否安排处理；选择不会批准修复操作。")
    options = ["评估恢复方案", "暂时观察"]
    for row in open_rows:
        if row["status"] == "expired" and row["options"] == options and row["reason"] == reason:
            notices.refresh_expired_decision(row["id"], reason=reason, detail=reason, prompt=prompt)
            return {row["id"]}
    # 告警类型换了，不能让用户拿着旧磁盘卡的按钮去处理另一个心跳事件。
    if not announce and not any(row["status"] == "expired" and row["options"] == options for row in open_rows):
        return set()
    return {notices.add(session_key=session_key, kind="decision", status="expired", reason=reason,
                        detail="待人工介入：" + reason, prompt=prompt, options=options)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--max-worktrees", type=int, default=100)
    parser.add_argument("--notify-agent", help="确需拍板的异常登记到指定 Agent 的铃铛；省略时只读")
    args = parser.parse_args()
    if args.max_worktrees < 1:
        parser.error("工作树阈值必须大于零")
    root = args.root.expanduser().resolve()
    data = (args.data_dir or root / "data").expanduser().resolve()
    lock_path = data / "development-diagnostics.lock"
    try:
        descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        _run_diagnostics(args, root, data)
        return
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _run_diagnostics(args, root, data)


def _notify(issues: Issues, root: Path, data: Path, agent: str, now: float) -> str:
    state = _load_state(data)
    records = state.get("notifications_by_agent", {})
    if not isinstance(records, dict):
        records = {}
    record = records.get(agent, {})
    if not isinstance(record, dict):
        record = {}
    updates = _worktree_updates(issues, record)
    candidate = record.copy()
    lines, weekly = _notification_lines(issues, candidate, now)
    prior_urgent = set(record.get("urgent_keys", []))
    urgent = set(candidate["urgent_keys"])
    closed = []
    try:
        closed = reconcile(issues, agent, root, data, now, announce=bool(urgent - prior_urgent))
        unread = _unread_health(issues)
        candidate["urgent_keys"] = sorted(urgent | {k for k in prior_urgent if k.startswith(unread)})
        record = candidate
    except Exception as exc:
        lines.append(f"诊断通知登记失败：{type(exc).__name__}；请人工查看诊断结果")
    records[agent] = record
    state = _load_state(data)  # reconcile 可能已写入销账记录。
    state["notifications_by_agent"] = records
    _save_state(data, _keep_state(state), now)
    return render(lines, updates, weekly=weekly, closed=closed)


def _run_diagnostics(args, root: Path, data: Path) -> None:
    now = time.time()
    state = _load_state(data)
    issues = diagnose(root, data, max_worktrees=args.max_worktrees, state=state)
    _save_state(data, _keep_state(state), now)
    if args.notify_agent:
        print(_notify(issues, root, data, args.notify_agent, now))
    else:
        print(render(issues, _worktree_updates(issues, {})))


if __name__ == "__main__":
    main()
