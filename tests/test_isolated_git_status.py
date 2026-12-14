"""自研 Git 查询只使用独立的只读快照；测试仅操作临时仓库。"""
import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

from vococo import config
from vococo.core import business_repositories, isolated_git_status, worktree
from vococo.gateway import git_status
from vococo.gateway.codex_native import cli_binary
from vococo.memory import agents, chats, session_store


@pytest.fixture
def repo(isolated, monkeypatch, request):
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
    agent = getattr(request, "param", "general")
    session_store.bind_session(key, agent_id=agent, project_hash=project["hash"])
    if agent != "general":
        monkeypatch.setattr(agents, "_read_meta", lambda _: {"workdir": str(source), "main_conv": key})
        with chats._db.conn() as conn:
            conn.execute("UPDATE session_meta SET conversation_mode='chat' WHERE session_key=?", (key,))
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


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != "darwin" or not cli_binary() or not Path("/Library/Developer/CommandLineTools/usr/bin/git").is_file(),
                    reason="实际 Git 沙箱测试需要本机工具链")
@pytest.mark.parametrize("repo", ["general", "ab12345678"], indirect=True)
async def test_web_status_uses_only_sandbox_for_free_sessions(repo, monkeypatch):
    key, source, checkout = repo
    session_store.set_chat_engine(key, "free", "deepseek-flash")
    (source / ".git/config").write_text("[deliberately malformed\n", encoding="utf-8")

    def no_raw_git(*_, **__):
        pytest.fail("自研网页状态不得使用旧 Git 入口")

    monkeypatch.setattr(agents, "agent_for_session", no_raw_git)
    monkeypatch.setattr(git_status, "run_git", no_raw_git)
    assert await git_status.session_repository_status(key) == {
        "is_project": True, "isolated_git": True, "state": "ready", "dirty": 1,
        "files": [{"x": "MM", "path": "notes.txt"}],
    }
    session_store.set_worktree(key, str(source))
    assert await git_status.session_repository_status(key) == {
        "is_project": True, "isolated_git": True, "state": "unavailable",
    }
    session_store.set_worktree(key, str(checkout))
    monkeypatch.setattr(isolated_git_status, "_OUTPUT_LIMIT", 4)
    assert (await git_status.session_repository_status(key))["state"] == "unavailable"


@pytest.mark.anyio
async def test_web_git_discards_results_after_engine_round_trip(repo, monkeypatch):
    key, _, _ = repo
    session_store.set_chat_engine(key, "free", "deepseek-flash")
    acquired, resume = asyncio.Event(), asyncio.Event()

    async def pending_status(_, *, is_current):
        assert is_current()
        acquired.set()
        await resume.wait()
        assert not is_current()
        return 1, [{"x": " M", "path": "stale.txt"}]

    monkeypatch.setattr(isolated_git_status, "tracked_files", pending_status)
    lookup = asyncio.create_task(git_status.session_repository_status(key))
    await acquired.wait()
    session_store.set_chat_engine(key, "sdk", "deepseek-flash")
    session_store.set_chat_engine(key, "free", "deepseek-flash")
    resume.set()
    assert await lookup == {"is_project": False}


@pytest.mark.anyio
async def test_web_free_chat_never_infers_legacy_agent_mode(isolated, monkeypatch):
    key = chats.create("general")["key"]
    session_store.set_chat_engine(key, "free", "deepseek-flash")
    monkeypatch.setattr(chats, "_is_agent_main", lambda *_: pytest.fail("不应探查原仓"))
    assert await git_status.session_repository_status(key) == {"is_project": False}


@pytest.mark.anyio
async def test_web_sdk_lookup_stops_launching_git_after_switch(repo, monkeypatch):
    key, _, _ = repo

    async def sdk_lookup(_):
        session_store.set_chat_engine(key, "free", "deepseek-flash")
        code, _, _ = await git_status.run_git("/unused", "status")
        assert code == 125
        return {"is_project": True}

    async def no_subprocess(*_, **__):
        pytest.fail("切换后不应再启动原仓 Git 子进程")

    monkeypatch.setattr(git_status, "_sdk_repository_status", sdk_lookup)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_subprocess)
    assert await git_status.session_repository_status(key) == {"is_project": False}


def test_link_probe_stops_when_sdk_status_becomes_stale(repo, monkeypatch):
    key, source, checkout = repo
    calls = []

    def first_probe(*_, **__):
        calls.append(1)
        session_store.set_chat_engine(key, "free", "deepseek-flash")
        return subprocess.CompletedProcess([], 0, stdout=str(source))

    monkeypatch.setattr(business_repositories.subprocess, "run", first_probe)
    owner = {"links": [{"path": str(path)} for path in (source, checkout)]}
    assert not business_repositories.repository_sources(
        owner, is_current=lambda: session_store.get_chat_engine(key) == "sdk",
    )
    assert calls == [1]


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
