"""只用合成 Git 仓库和隔离状态验证自研人工副本流程。"""
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from test_business_repositories import git, repository
from vococo import config
from vococo.core import business_repositories as repos, free_engine, free_repository, free_tools, permissions, worktree
from vococo.gateway import clarify
from vococo.memory import agents, chats, free_operations, session_store
from vococo.tools import danger

MODEL = "deepseek-flash"


@pytest.fixture
def key_and_source(isolated, monkeypatch):
    source = repository(isolated / "synthetic-source")
    key = chats.create("general")["key"]
    session_store.set_chat_engine(key, "free", MODEL)
    monkeypatch.setattr(chats, "mode", lambda _: "task")
    monkeypatch.setattr(permissions, "is_full", lambda *_: False)
    return key, source


def open_turn(key, text, *, source_access=None, attachments=None):
    turn_id = session_store.start_turn(key, text, source_access=source_access, replay_excluded=bool(attachments))
    binding = clarify.set_current(key, SimpleNamespace(platform="web"), key, turn_id)
    tools = free_tools.Tools(key, worktree.conversation_workspace(key), attachments, user_text=text)
    tools.turn_id = turn_id
    return turn_id, tools, binding


async def prepare(turn, tools, source):
    return await turn.invoke(tools, free_repository.NAME, {"path": str(source)})


def runner(key, turn_id):
    return free_engine.Turn(MODEL, execution=free_operations.Execution.begin(key, turn_id))


def checkout(key, source):
    return repos.copy_for_source(agents.GENERAL_ID, key, str(source)).checkout


@pytest.mark.anyio
async def test_prepare_approved_copy_then_edit_reuse_and_revoke(key_and_source, monkeypatch):
    key, source = key_and_source
    original = source / "article.md"
    original.write_text("原仓未提交改动\n")
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", ask)
    turn_id, tools, token = open_turn(key, f"在 `{source}` 准备副本并修改样本。")
    target = checkout(key, source)
    try:
        turn = runner(key, turn_id)
        assert free_repository.NAME in {row["function"]["name"] for row in tools.specs()}
        ok, message = await prepare(turn, tools, source)
        assert ok and str(target) in message
        assert (target / original.name).read_text() == "原文\n"
        assert not (await turn.invoke(tools, "read_file", {"path": str(original)}))[0]
        assert (await turn.invoke(tools, "edit_file", {"path": str(target / original.name),
                                                     "old_text": "原文", "new_text": "副本内容"}))[0]
        assert (await prepare(turn, tools, source))[0]
        assert (target / original.name).read_text() == "副本内容\n"
        assert original.read_text() == "原仓未提交改动\n" and git(source, "branch", "--show-current") == "main"
        ask.assert_awaited_once()
        with session_store._conn() as connection:
            connection.execute("DELETE FROM session_repositories WHERE session_key=?", (key,))
        assert not (await turn.invoke(tools, "read_file", {"path": str(target / original.name)}))[0]
        assert not (await turn.invoke(tools, "edit_file", {"path": str(target / original.name),
                                                         "old_text": "副本内容", "new_text": "越权"}))[0]
        assert (target / original.name).read_text() == "副本内容\n"
    finally:
        clarify.reset_current(token)


@pytest.mark.anyio
async def test_linked_repository_needs_no_new_approval_and_unlink_revokes_tool_roots(key_and_source, monkeypatch):
    _, source = key_and_source
    owner = agents.create("合成仓库 Agent")
    agents.update(owner["id"], repositories=[str(source)])
    key = chats.create(owner["id"])["key"]
    session_store.set_chat_engine(key, "free", MODEL)
    turn_id, tools, token = open_turn(key, "准备唯一一个已关联的仓库")
    ask = AsyncMock(side_effect=AssertionError("关联原仓不能重复弹授权"))
    monkeypatch.setattr(danger, "require_approval", ask)
    try:
        turn = runner(key, turn_id)
        binding = repos.copy_for_source(owner["id"], key, str(source))
        assert (await prepare(turn, tools, source))[0]
        assert not session_store.repository_grants(key, owner["id"])
        assert (await turn.invoke(tools, "read_file", {"path": str(binding.checkout / "article.md")}))[0]
        agents.update(owner["id"], repositories=[])
        assert not (await turn.invoke(tools, "read_file", {"path": str(binding.checkout / "article.md")}))[0]
        assert binding.checkout.is_dir()
    finally:
        clarify.reset_current(token)
    ask.assert_not_awaited()


@pytest.mark.anyio
async def test_sdk_switch_reuses_self_prepared_project_checkout(key_and_source, monkeypatch):
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.tools import builtin

    key, source = key_and_source
    monkeypatch.setattr(config, "resolve_execution_root", lambda **kwargs: str(source))
    monkeypatch.setattr(config, "project_root_for", lambda *_: str(source))
    classic = AsyncMock(side_effect=AssertionError("切回 SDK 后不能再为同一原仓建副本"))
    monkeypatch.setattr(worktree, "ensure_worktree", classic)
    ask = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", ask)
    turn_id, tools, token = open_turn(key, f"准备 `{source}` 的副本")
    try:
        ok, _ = await prepare(runner(key, turn_id), tools, source)
        assert ok and session_store.get_worktree(key) is None
        session_store.finish_turn(turn_id, "已准备", session_key=key)
        session_store.set_chat_engine(key, "sdk", MODEL)
        prepared = await builtin.prepare_repository.handler({"path": str(source)})
        assert not prepared.get("isError") and str(checkout(key, source)) in prepared["content"][0]["text"]
        response = await WebAdapter()._create_session_branch(key, "fixture-other-branch")
        assert response.status == 409 and "未另建工作树" in json.loads(response.text)["error"]
    finally:
        clarify.reset_current(token)
    assert git(source, "worktree", "list", "--porcelain").count("worktree ") == 2
    ask.assert_awaited_once()
    classic.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["not_mentioned", "approval_denied", "source_changed", "filter_config", "revoked_during_approval"])
async def test_prepare_stops_before_checkout_when_scope_is_not_valid(key_and_source, monkeypatch, case):
    key, source = key_and_source
    text = "只读核对，未指定仓库" if case == "not_mentioned" else f"准备 `{source}` 的工作树"
    if case == "filter_config":
        git(source, "config", "filter.demo.required", "true")
    turn_id, tools, token = open_turn(key, text)

    async def approve(*args, **kwargs):
        if case == "source_changed":
            git(source, "commit", "--allow-empty", "-m", "审批期间移动 HEAD")
        if case == "revoked_during_approval":
            from vococo.gateway import codex_tools

            monkeypatch.setattr(codex_tools, "_allowed", lambda *_: False)
        return case != "approval_denied"

    ask = AsyncMock(side_effect=approve)
    monkeypatch.setattr(danger, "require_approval", ask)
    try:
        ok, _ = await prepare(runner(key, turn_id), tools, source)
        assert not ok
        assert not checkout(key, source).exists() and not session_store.repository_grants(key, agents.GENERAL_ID)
        assert ask.await_count == (0 if case in {"not_mentioned", "filter_config"} else 1)
    finally:
        clarify.reset_current(token)


def test_association_probe_ignores_ambient_git_repository_override(key_and_source, isolated, monkeypatch):
    _, source = key_and_source
    link = isolated / "linked-documents"
    link.mkdir()
    monkeypatch.setenv("GIT_DIR", str(source / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(source))
    assert repos.repository_sources({"links": [{"path": str(link)}]}) == []
    assert repos.repository_sources({"links": [{"path": str(source)}]}) == [str(source)]


@pytest.mark.anyio
@pytest.mark.parametrize("when", ["waiting_for_copy", "spawn"])
async def test_checkout_cannot_select_new_head_after_approval(key_and_source, monkeypatch, when):
    key, source = key_and_source
    approved = git(source, "rev-parse", "HEAD")
    turn_id, tools, token = open_turn(key, f"在 `{source}` 准备副本。")
    monkeypatch.setattr(danger, "require_approval", AsyncMock(return_value=True))
    copy = repos._prepare_copy
    run_git = repos._git

    def delayed_copy(binding, **kwargs):
        if when == "waiting_for_copy":
            git(source, "commit", "--allow-empty", "-m", "审批后原仓继续开发")
        return copy(binding, **kwargs)

    def delayed_spawn(path, *args):
        if when == "spawn" and args[:2] == ("worktree", "add"):
            assert args[-1] == approved
            git(source, "commit", "--allow-empty", "-m", "工作树启动前原仓继续开发")
        return run_git(path, *args)

    monkeypatch.setattr(repos, "_prepare_copy", delayed_copy)
    monkeypatch.setattr(repos, "_git", delayed_spawn)
    try:
        ok, _ = await prepare(runner(key, turn_id), tools, source)
        assert not ok and not session_store.repository_grants(key, agents.GENERAL_ID)
        made = checkout(key, source)
        if when == "spawn":
            assert git(made, "rev-parse", "HEAD") == approved
        else:
            assert not made.exists()
    finally:
        clarify.reset_current(token)


@pytest.mark.anyio
async def test_revocation_after_worker_scope_probe_cannot_publish_ready(key_and_source, monkeypatch):
    _, source = key_and_source
    owner = agents.create("合成撤权 Agent")
    agents.update(owner["id"], repositories=[str(source)])
    key = chats.create(owner["id"])["key"]
    session_store.set_chat_engine(key, "free", MODEL)
    turn_id, tools, token = open_turn(key, "准备关联仓库")
    to_thread = asyncio.to_thread

    async def revoke_between_worker_and_caller(func, *args, **kwargs):
        result = await to_thread(func, *args, **kwargs)
        if func is free_repository._publish_scope:
            assert result
            agents.update(owner["id"], repositories=[])
        return result

    monkeypatch.setattr(free_repository.asyncio, "to_thread", revoke_between_worker_and_caller)
    try:
        ok, text = await prepare(runner(key, turn_id), tools, source)
        assert not ok and "已就绪" not in text
        assert repos.copy_for_source(owner["id"], key, str(source)).checkout.is_dir()
        assert not session_store.repository_grants(key, owner["id"])
    finally:
        clarify.reset_current(token)


@pytest.mark.anyio
async def test_existing_checkout_on_other_branch_can_be_corrected_and_verified_again(key_and_source, monkeypatch):
    key, source = key_and_source
    monkeypatch.setattr(danger, "require_approval", AsyncMock(return_value=True))
    turn_id, tools, token = open_turn(key, f"在 `{source}` 准备副本。")
    try:
        turn = runner(key, turn_id)
        assert (await prepare(turn, tools, source))[0]
        target = checkout(key, source)
        branch = git(target, "branch", "--show-current")
        git(target, "switch", "--detach")
        ok, message = await prepare(turn, tools, source)
        assert not ok and "切离会话分支" in message
        assert not turn.execution.needs_check
        git(target, "switch", branch)
        assert (await prepare(turn, tools, source))[0]
    finally:
        clarify.reset_current(token)


@pytest.mark.anyio
async def test_cancelling_during_checkout_keeps_files_but_never_publishes_access(key_and_source, monkeypatch):
    key, source = key_and_source
    turn_id, tools, token = open_turn(key, f"在 `{source}` 准备副本。")
    monkeypatch.setattr(danger, "require_approval", AsyncMock(return_value=True))
    made = asyncio.Event()
    release = threading.Event()
    stopped = threading.Event()
    actual = repos._prepare_copy
    loop = asyncio.get_running_loop()

    def wait_after_checkout(binding, **kwargs):
        try:
            actual(binding, **kwargs)
            loop.call_soon_threadsafe(made.set)
            assert release.wait(5)
        finally:
            stopped.set()

    monkeypatch.setattr(repos, "_prepare_copy", wait_after_checkout)
    turn = runner(key, turn_id)
    task = asyncio.create_task(prepare(turn, tools, source))
    try:
        await asyncio.wait_for(made.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not session_store.repository_grants(key, agents.GENERAL_ID)
    finally:
        release.set()
        assert await asyncio.to_thread(stopped.wait, 5)
        clarify.reset_current(token)
    target = checkout(key, source)
    assert target.is_dir() and not session_store.repository_grants(key, agents.GENERAL_ID)
    assert not (await tools.run("read_file", {"path": str(target / "article.md")}))[0]
    receipt = session_store._conn().execute("SELECT state FROM free_operations WHERE session_key=? AND tool=?",
                                            (key, free_repository.NAME)).fetchone()
    assert receipt == ("unknown",)


@pytest.mark.anyio
@pytest.mark.parametrize("blocked", ["chat", "automatic", "attachments", "disabled"])
async def test_tool_is_not_advertised_outside_authorized_manual_task(key_and_source, monkeypatch, blocked):
    from vococo.core.free_attachments import Attachments
    from vococo.gateway import codex_tools

    key, source = key_and_source
    if blocked == "chat":
        monkeypatch.setattr(chats, "mode", lambda _: "chat")
    if blocked == "disabled":
        monkeypatch.setattr(codex_tools, "_allowed", lambda *_: False)
    turn_id, tools, token = open_turn(key, f"准备 `{source}`",
                                     source_access={"mode": "standard"} if blocked == "automatic" else None,
                                     attachments=Attachments("fixture", {}) if blocked == "attachments" else None)
    try:
        assert free_repository.NAME not in {row["function"]["name"] for row in tools.specs()}
        assert not (await tools.run(free_repository.NAME, {"path": str(source)}))[0]
        assert not checkout(key, source).exists()
    finally:
        clarify.reset_current(token)
