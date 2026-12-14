"""自研 Git 查询只使用独立的只读快照；测试仅操作临时仓库。"""
import subprocess
import sys
from pathlib import Path

import pytest

from vococo import config
from vococo.core import isolated_git_status, worktree
from vococo.gateway.codex_native import cli_binary
from vococo.memory import agents, session_store


@pytest.fixture
def repo(isolated):
    source = isolated / "source"
    source.mkdir()
    key = "session:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    slug = worktree._slug(key.split(":")[-1])
    checkout = isolated / "copies" / slug
    checkout.parent.mkdir()

    def git(directory, *args):
        subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True)

    git(source, "init", "-b", "main")
    (source / "notes.txt").write_text("original\n", encoding="utf-8")
    (source / ".env").write_text("FIXTURE=old\n", encoding="utf-8")
    git(source, "add", "notes.txt", ".env")
    git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture")
    git(source, "worktree", "add", "-b", "vococo/" + slug, str(checkout))
    (checkout / "notes.txt").write_text("staged\n", encoding="utf-8")
    git(checkout, "add", "notes.txt")
    git(checkout, "update-index", "--split-index")
    (checkout / "notes.txt").write_text("unstaged\n", encoding="utf-8")
    (checkout / ".env").write_text("FIXTURE=new\n", encoding="utf-8")
    (checkout / "local.txt").write_text("untracked\n", encoding="utf-8")
    project = session_store.upsert_project(str(source))
    session_store.bind_session(key, agent_id="general", project_hash=project["hash"])
    session_store.set_worktree(key, str(checkout))
    return key, source, checkout


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "darwin" or not cli_binary() or not Path("/Library/Developer/CommandLineTools/usr/bin/git").is_file(),
                    reason="实际 Git 沙箱测试需要本机工具链")
async def test_safe_status_and_stats_do_not_read_original_config(repo):
    key, source, checkout = repo
    meta = Path((checkout / ".git").read_text().strip().removeprefix("gitdir: "))
    before = (meta / "index").read_bytes()
    assert list(meta.glob("sharedindex.*"))
    config_file = source / ".git/config"
    config_file.write_text("[deliberately malformed\n", encoding="utf-8")
    status = await isolated_git_status.inspect(key, "status")
    assert "MM notes.txt" in status and "local.txt" not in status and ".env" not in status
    for mode in ("staged_stat", "unstaged_stat"):
        summary = await isolated_git_status.inspect(key, mode)
        assert "notes.txt" in summary and "local.txt" not in summary and ".env" not in summary
    assert (meta / "index").read_bytes() == before
    assert config_file.read_text(encoding="utf-8") == "[deliberately malformed\n"
    assert (source / "notes.txt").read_text(encoding="utf-8") == "original\n"


def test_snapshot_refuses_original_wrong_source_and_detached_checkout(repo, isolated, monkeypatch):
    key, source, checkout = repo
    scratch = isolated / "snapshot"
    scratch.mkdir()
    session_store.set_worktree(key, str(source))
    with pytest.raises(isolated_git_status.StatusError, match="登记不匹配"):
        isolated_git_status._snapshot(key, scratch)
    session_store.set_worktree(key, str(checkout))
    monkeypatch.setattr(config, "execution_project_root_for", lambda _: str(checkout.parent))
    with pytest.raises(isolated_git_status.StatusError, match="普通 Git 主检出"):
        isolated_git_status._snapshot(key, scratch)
    monkeypatch.setattr(config, "execution_project_root_for", lambda _: str(source))
    meta = Path((checkout / ".git").read_text().strip().removeprefix("gitdir: "))
    (meta / "HEAD").write_text("deadbeef\n", encoding="utf-8")
    with pytest.raises(isolated_git_status.StatusError, match="切离会话分支"):
        isolated_git_status._snapshot(key, scratch)
    assert not list(scratch.iterdir())


def test_scope_ignores_workspace_agents_and_never_probes_legacy_mode(isolated, monkeypatch):
    key = "session:scope-git-status"
    session_store.bind_session(key, agent_id="ab12345678")
    session_store.set_worktree(key, str(isolated / "previous"))
    meta = {"workdir": str(isolated / "project")}
    monkeypatch.setattr(agents, "_read_meta", lambda _: meta)

    def no_git_probe(*_, **__):
        pytest.fail("状态权限检查不得走自动模式探测")

    monkeypatch.setattr(agents, "agent_for_session", no_git_probe)
    assert not isolated_git_status.allowed(key)
    meta["execution_mode"] = "workspace"
    assert not isolated_git_status.allowed(key)
    meta["execution_mode"] = "project"
    assert isolated_git_status.allowed(key)
    meta["disallowed_tools"] = ["Read"]
    assert not isolated_git_status.allowed(key)
