"""合并入口用本地裸仓模拟远端，只隔离外部测试命令。"""
import os
from pathlib import Path
import runpy
import shutil
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy/merge-main.sh"
pytestmark = pytest.mark.skipif(not shutil.which("zsh"), reason="合并入口依赖 zsh")


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


def commit(directory, name, content):
    (directory / name).write_text(content)
    git(directory, "add", name)
    git(directory, "commit", "-m", name)
    return git(directory, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for var in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"):
        monkeypatch.setenv(var, os.devnull)
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Merge Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.invalid")
    remote = tmp_path / "remote.git"
    publisher = tmp_path / "publisher"
    original = tmp_path / "original"
    worktree = tmp_path / "session"
    git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    git(tmp_path, "clone", str(remote), str(publisher))
    base = commit(publisher, "base.txt", "base\n")
    git(publisher, "push", "origin", "main")
    git(tmp_path, "clone", str(remote), str(original))
    git(original, "worktree", "add", "-b", "session", str(worktree))
    verify_log = tmp_path / "verified"
    bins = tmp_path / "bin"
    bins.mkdir()
    uv = bins / "uv"
    uv.write_text('''#!/bin/sh
set -eu
[ "$*" = 'run --locked --extra dev pytest -q tests/test_merge_main.py tests/test_session_git_status.py tests/test_business_repositories.py tests/test_development_cleanup.py' ]
git rev-parse HEAD > "$MERGE_TEST_LOG"
if [ -n "${MERGE_TEST_PUBLISHER:-}" ]; then
  git -C "$MERGE_TEST_PUBLISHER" push origin main
fi
exit "${MERGE_TEST_EXIT:-0}"
''')
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bins}:{os.environ['PATH']}")
    monkeypatch.setenv("MERGE_TEST_LOG", str(verify_log))
    return remote, publisher, original, worktree, base, verify_log


def merge(worktree):
    return subprocess.run(["zsh", "-f", str(SCRIPT)], cwd=worktree, text=True, capture_output=True, timeout=20)


def test_fetches_and_integrates_remote_before_testing_and_merging(repos):
    remote, publisher, original, worktree, base, checked = repos
    session_tip = commit(worktree, "session.txt", "session\n")
    remote_tip = commit(publisher, "remote.txt", "remote\n")
    git(publisher, "push", "origin", "main")
    assert git(original, "rev-parse", "origin/main") == base
    result = merge(worktree)
    assert result.returncode == 0, result.stdout + result.stderr
    candidate = checked.read_text().strip()
    assert git(original, "rev-parse", "HEAD") == git(worktree, "rev-parse", "HEAD") == candidate
    assert {session_tip, remote_tip} == set(git(worktree, "show", "-s", "--format=%P").split())
    assert git(remote, "rev-parse", "main") == remote_tip  # 合并入口不推送。


def test_retains_local_main_commits_not_yet_pushed(repos):
    remote, _, original, worktree, base, checked = repos
    local = commit(original, "local.txt", "local\n")
    commit(worktree, "session.txt", "session\n")
    result = merge(worktree)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git(original, "merge-base", local, "main") == local
    assert git(original, "rev-parse", "HEAD") == checked.read_text().strip()
    assert git(remote, "rev-parse", "main") == base


def test_original_index_lock_prevents_parallel_checkout(repos, monkeypatch):
    _, _, original, worktree, base, _ = repos
    remote = commit(worktree, "session.txt", "session\n")
    git(original, "branch", "other")
    fast_forward = runpy.run_path(str(SCRIPT.with_name("fast-forward-main.py")))["fast_forward"]
    update = fast_forward.__globals__["merge_with_alternate_index"]

    def try_checkout(*args):
        switch = subprocess.run(["git", "-C", str(original), "switch", "other"], capture_output=True, text=True)
        assert switch.returncode and "index.lock" in switch.stderr
        return update(*args)

    monkeypatch.setitem(fast_forward.__globals__, "merge_with_alternate_index", try_checkout)
    fast_forward(str(original), base, remote)
    assert git(original, "branch", "--show-current") == "main"
    assert git(original, "rev-parse", "other") == base
    assert git(original, "rev-parse", "main") == remote
    assert git(original, "status", "--porcelain") == ""


@pytest.mark.parametrize("reason", ["diverged", "unavailable", "original-dirty", "session-dirty", "merge-conflict", "test-failure", "remote-moved"])
def test_stops_without_updating_original_main(repos, monkeypatch, reason):
    _, publisher, original, worktree, base, checked = repos
    original_tip = base
    commit(worktree, "base.txt" if reason == "merge-conflict" else "session.txt", "session\n")
    if reason in ("diverged", "merge-conflict", "remote-moved"):
        commit(publisher, "base.txt" if reason == "merge-conflict" else "remote.txt", "remote\n")
        if reason != "remote-moved":
            git(publisher, "push", "origin", "main")
    if reason == "diverged":
        original_tip = commit(original, "local.txt", "local\n")
    elif reason == "unavailable":
        git(original, "remote", "set-url", "origin", str(original / "missing"))
    elif reason == "original-dirty":
        (original / "base.txt").write_text("原仓的工作\n")
    elif reason == "session-dirty":
        (worktree / "unsaved.txt").write_text("会话的工作\n")
    elif reason == "test-failure":
        monkeypatch.setenv("MERGE_TEST_EXIT", "1")
    elif reason == "remote-moved":
        monkeypatch.setenv("MERGE_TEST_PUBLISHER", str(publisher))

    result = merge(worktree)
    assert result.returncode != 0
    expected = {"diverged": "已分叉", "unavailable": "获取 origin/main 失败", "original-dirty": "原仓 工作区不干净",
                "session-dirty": "会话副本 工作区不干净", "merge-conflict": "会话副本整合失败",
                "test-failure": "候选 Git 回归测试失败", "remote-moved": "测试期间远端主干变化"}
    assert expected[reason] in result.stderr
    assert git(original, "rev-parse", "HEAD") == original_tip
    assert checked.exists() == (reason in ("test-failure", "remote-moved"))
    if reason == "original-dirty":
        assert (original / "base.txt").read_text() == "原仓的工作\n"
    if reason == "merge-conflict":
        assert git(worktree, "status", "--porcelain") == "UU base.txt"
