"""只在 SDK 任务中查询仓库；聊天和旧自研任务都不启动 Git。"""
import asyncio
import subprocess

import pytest

from vococo.core import business_repositories
from vococo.gateway import git_status
from vococo.memory import chats, session_store


@pytest.mark.anyio
@pytest.mark.parametrize("key", ["web:main", "session:legacy-task"])
async def test_free_session_has_no_repository_status(isolated, monkeypatch, key):
    session_store.set_worktree(key, str(isolated / "historical-copy"))
    session_store.set_chat_engine(key, "free", "deepseek-flash")

    def no_probe(*_, **__):
        pytest.fail("自研会话不检查任何仓库信息")

    monkeypatch.setattr(chats, "mode", no_probe)
    monkeypatch.setattr(git_status, "run_git", no_probe)
    monkeypatch.setattr(git_status, "_sdk_repository_status", no_probe)
    assert await git_status.session_repository_status(key) == {"is_project": False}


@pytest.mark.anyio
async def test_web_sdk_lookup_stops_launching_git_after_route_change(isolated, monkeypatch):
    key = "session:task"
    session_store.set_chat_engine(key, "sdk", "deepseek-flash")

    async def sdk_lookup(_):
        session_store.set_chosen_model(key, "another-model", handoff="fresh")
        code, _, _ = await git_status.run_git("/unused", "status")
        assert code == 125
        return {"is_project": True}

    async def no_subprocess(*_, **__):
        pytest.fail("上下文已变，不应再启动原仓 Git 子进程")

    monkeypatch.setattr(git_status, "_sdk_repository_status", sdk_lookup)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_subprocess)
    assert await git_status.session_repository_status(key) == {"is_project": False}


def test_link_probe_stops_when_sdk_status_becomes_stale(isolated, monkeypatch):
    key = "session:task"
    paths = [isolated / name for name in ("source", "checkout")]
    for path in paths:
        path.mkdir()
    calls = []

    def first_probe(*_, **__):
        calls.append(1)
        session_store.set_chosen_model(key, "another-model", handoff="fresh")
        return subprocess.CompletedProcess([], 0, stdout=str(paths[0]))

    monkeypatch.setattr(business_repositories.subprocess, "run", first_probe)
    owner = {"links": [{"path": str(path)} for path in paths]}
    assert not business_repositories.repository_sources(owner, is_current=lambda: not session_store.engine_context(key))
    assert calls == [1]
