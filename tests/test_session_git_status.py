"""标题栏只读当前会话已准备的 Git 副本。"""
import subprocess
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import business_repositories, execution, tasks
from vococo.gateway import git_status
from vococo.gateway.adapters.web import WebAdapter
from vococo.memory import agents, session_store


@pytest.fixture
def anyio_backend():
    return "asyncio"


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def repository(path):
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "测试")
    git(path, "config", "user.email", "test@example.invalid")
    (path / "file.txt").write_text("original\n")
    git(path, "add", ".")
    git(path, "commit", "-m", "初始内容")
    return path


def owner_with_repositories(root):
    sources = [repository(root / name) for name in ("first", "second", "third")]
    owner = agents.create("业务")
    agents.update(owner["id"], repositories=[str(path) for path in sources])
    return owner, sources, agents.main_session_key(owner)


@pytest.mark.anyio
async def test_totals_include_all_current_session_copies_not_source_or_other_session(isolated):
    owner, sources, key = owner_with_repositories(isolated)
    policy = execution.policy_for_session(key)
    await execution.prepare_repositories(policy)
    first, second, _ = [row.checkout for row in policy.repositories]
    (first / "file.txt").write_text("changed\nextra\n")
    (second / "new").mkdir()
    for name in ("a.txt", "b.txt"):
        (second / "new" / name).write_text("new\n")
    git(second, "-c", "user.name=测试", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "独立提交")
    (sources[2] / "source-only.txt").write_text("不能计入\n")
    other_key = config.new_session_key()
    session_store.bind_session(other_key, agent_id=owner["id"])
    other = execution.policy_for_session(other_key)
    await execution.prepare_repositories(other)
    (other.repositories[2].checkout / "other-session.txt").write_text("不能计入\n")

    result = await git_status.session_repository_status(key)
    assert result["repo_count"] == 3
    assert result["dirty"] == 3  # 未跟踪目录按文件计数，而不是算作一个目录。
    assert (result["added"], result["removed"], result["unmerged"]) == (2, 1, 1)
    assert result["unavailable"] == 0
    assert [row["dirty"] for row in result["repositories"]] == [1, 2, 0]


@pytest.mark.anyio
async def test_agent_candidate_repositories_are_not_status_until_prepared(isolated):
    _, sources, key = owner_with_repositories(isolated)
    (sources[0] / "dirty.txt").write_text("主目录的变化\n")
    assert await git_status.session_repository_status(key) == {"is_project": False}
    assert not (config.AGENT_WORKSPACES_DIR / ".repositories").exists()
    binding = business_repositories.prepare_for_session(key, str(sources[0]))
    result = await git_status.session_repository_status(key)
    row, = result["repositories"]
    assert (row["path"], row["scope"], row["dirty"]) == (str(binding.checkout), "session", 0)


@pytest.mark.anyio
async def test_checkout_without_git_marker_cannot_read_parent_repository(isolated):
    source = repository(isolated / "project")
    invalid_copy = source / "not-a-worktree"
    invalid_copy.mkdir()
    (source / "file.txt").write_text("不显示原仓改动\n")
    result = await git_status._repository_status({"project_path": str(source), "path": str(invalid_copy)})
    assert result["state"] == "error"
    assert "dirty" not in result


@pytest.mark.anyio
async def test_failed_repository_does_not_hide_healthy_one(isolated):
    _, _, key = owner_with_repositories(isolated)
    policy = execution.policy_for_session(key)
    await execution.prepare_repositories(policy)
    first = policy.repositories[0].checkout
    index = Path(git(first, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    index.write_text("损坏的索引\n")
    (policy.repositories[1].checkout / "file.txt").write_text("healthy\n")
    result = await git_status.session_repository_status(key)
    assert result["repositories"][0]["state"] == "error"
    assert result["unavailable"] == result["dirty"] == 1


@pytest.mark.anyio
async def test_project_worktree_and_bound_copies_are_deduplicated(isolated):
    source, extra = repository(isolated / "project"), repository(isolated / "extra")
    owner = agents.create("开发", str(source))
    agents.update(owner["id"], repositories=[str(source), str(extra)])
    key = agents.main_session_key(owner)
    assert await git_status.session_repository_status(key) == {"is_project": False}
    worktree = isolated / "session-worktree"
    git(source, "worktree", "add", "-b", "session", str(worktree))
    session_store.set_worktree(key, str(worktree))
    binding = business_repositories.prepare_for_session(key, str(source))
    extra_copy = business_repositories.prepare_for_session(key, str(extra))
    (worktree / "file.txt").write_text("only-session\n")
    (source / "unrelated.txt").write_text("不能计入\n")
    result = await git_status.session_repository_status(key)
    assert [row["path"] for row in result["repositories"]] == [str(worktree), str(extra_copy.checkout)]
    assert result["dirty"] == 1
    session_store.set_worktree(key, str(source))  # 不接受把原仓登记成工作树的旧记录。
    result = await git_status.session_repository_status(key)
    assert [row["path"] for row in result["repositories"]] == [str(binding.checkout), str(extra_copy.checkout)]
    assert result["dirty"] == 0


@pytest.mark.anyio
async def test_agent_and_legacy_sessions_without_worktrees_hide_git(isolated):
    owner = agents.create("没有仓库")
    assert await git_status.session_repository_status(agents.main_session_key(owner)) == {"is_project": False}
    assert await git_status.session_repository_status("web:legacy-chat") == {"is_project": False}


@pytest.mark.anyio
async def test_invalid_copy_path_does_not_hide_other_repositories(isolated):
    _, sources, key = owner_with_repositories(isolated)
    policy = execution.policy_for_session(key)
    await execution.prepare_repositories(policy)
    first = policy.repositories[0].checkout
    first.rename(first.with_name("saved-copy"))
    first.symlink_to(sources[0], target_is_directory=True)
    (policy.repositories[1].checkout / "file.txt").write_text("healthy\n")
    result = await git_status.session_repository_status(key)
    assert result["repo_count"] == 3
    assert result["repositories"][0]["state"] == "error"
    assert result["unavailable"] == result["dirty"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("command", ["rev-list", "diff"])
async def test_partial_git_failure_is_not_reported_as_zero(isolated, monkeypatch, command):
    _, _, key = owner_with_repositories(isolated)
    policy = execution.policy_for_session(key)
    await execution.prepare_repositories(policy)
    original = git_status.run_git
    failed_path = str(policy.repositories[0].checkout)

    async def fail_one(cwd, *args):
        if cwd == failed_path and args[0] == command:
            return 124, "", "超时"
        return await original(cwd, *args)

    monkeypatch.setattr(git_status, "run_git", fail_one)
    result = await git_status.session_repository_status(key)
    assert result["repositories"][0]["state"] == "error"
    assert result["unavailable"] == 1
    assert result["repositories"][1]["state"] == "ready"


@pytest.mark.anyio
@pytest.mark.parametrize("has_main", [False, True])
async def test_new_branch_without_commits_can_show_staged_lines(isolated, has_main):
    path = isolated / "new-repo"
    if has_main:
        repository(path)
        git(path, "switch", "--orphan", "new-branch")
    else:
        path.mkdir()
        git(path, "init", "-b", "main")
    (path / "first.txt").write_text("first\nsecond\n")
    git(path, "add", ".")
    result = await git_status.git_status(str(path))
    assert not result.get("error")
    assert result["dirty"] == 1
    assert result["added"] == 2
    assert result["unmerged"] == 0


@pytest.mark.anyio
async def test_linked_sources_show_only_after_current_task_prepares_them(isolated, monkeypatch):
    source, unused = repository(isolated / "source"), repository(isolated / "unused")
    nested = source / "nested"
    nested.mkdir()
    owner = agents.create("业务")
    key = agents.main_session_key(owner)
    agents.update(owner["id"], links=[{"path": str(path), "writable": True}
                                     for path in (source, nested, unused)])
    (unused / "file.txt").write_text("原仓改动，不计入\n")

    def unexpected_probe(_):
        pytest.fail("没有会话副本时不应探测 Agent 关联目录")

    with monkeypatch.context() as patch:
        patch.setattr(business_repositories, "repository_sources", unexpected_probe)
        assert await git_status.session_repository_status(key) == {"is_project": False}
    binding = business_repositories.prepare_for_session(key, str(source))
    (binding.checkout / "file.txt").write_text("会话改动\n")
    result = await git_status.session_repository_status(key)
    row, = result["repositories"]
    assert (row["path"], row["scope"], row["dirty"]) == (str(binding.checkout), "session", 1)


@pytest.mark.anyio
async def test_chat_hides_repositories_even_with_legacy_worktree_record(isolated):
    from vococo.memory import chats

    source = repository(isolated / "project")
    owner = agents.create("开发", str(source))
    key = chats.create(owner["id"])["conv"]
    checkout = isolated / "legacy-checkout"
    git(source, "worktree", "add", "-b", "legacy-chat", str(checkout))
    session_store.set_worktree(key, str(checkout))
    assert await git_status.session_repository_status(key) == {"is_project": False}


@pytest.mark.anyio
async def test_conv_git_endpoint_returns_multi_repo_summary(isolated, monkeypatch):
    owner, _, key = owner_with_repositories(isolated)
    await execution.prepare_repositories(execution.policy_for_session(key))
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    app = web.Application()
    app.add_routes([web.get("/conv/git", WebAdapter()._handle_conv_git)])
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/conv/git", params={"conv": owner["main_conv"]})
        assert response.status == 200
        data = await response.json()
    assert data["repo_count"] == 3
    assert data["unavailable"] == 0
    assert all(row["state"] == "ready" for row in data["repositories"])
    assert data["name"] == "业务"


@pytest.mark.anyio
@pytest.mark.parametrize("new_repo", [False, True])
async def test_general_chat_shows_only_its_prepared_repository(isolated, monkeypatch, new_repo):
    if new_repo:
        source = isolated / "new-project"
        source.mkdir()
        git(source, "init", "-b", "main")
    else:
        source = repository(isolated / "existing-project")
    owner = agents.get(agents.GENERAL_ID)
    key, other_key = config.new_session_key(), config.new_session_key()
    for session in (key, other_key):
        session_store.bind_session(session, agent_id=owner["id"])
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    monkeypatch.chdir(source)  # 服务 cwd 即使在 Git 仓库，也不是会话绑定。
    app = web.Application()
    app.add_routes([web.get("/conv/git", WebAdapter()._handle_conv_git)])
    async with TestClient(TestServer(app)) as client:
        async def status_for(session):
            response = await client.get("/conv/git", params={"conv": session})
            assert response.status == 200
            return await response.json()

        assert await status_for(key) == {"is_project": False}
        binding = business_repositories.prepare_for_session(key, str(source), "approved")
        (binding.checkout / "hello.py").write_text("# 会话修改\n")
        result = await status_for(key)
        row, = result["repositories"]
        assert (row["name"], row["path"], row["branch"]) == (source.name, str(binding.checkout), binding.branch)
        assert (row["scope"], row["state"], row["dirty"]) == ("session", "ready", 1)
        assert await status_for(other_key) == {"is_project": False}


@pytest.mark.anyio
async def test_approved_worktree_visible_during_limited_turn_without_granting_execution_access(isolated, monkeypatch):
    source = repository(isolated / "approved")
    owner = agents.create("业务")
    key = agents.main_session_key(owner)
    binding = business_repositories.prepare_for_session(key, str(source), "approved")
    monkeypatch.setattr(session_store, "active_source_access", lambda _: {"mode": "standard"})
    assert business_repositories.session_sources(owner, key) == []
    result = await git_status.session_repository_status(key)
    row, = result["repositories"]
    assert row["path"] == str(binding.checkout)
    assert row["state"] == "ready"


@pytest.mark.anyio
async def test_legacy_task_counts_worktree_alongside_prepared_repository(isolated):
    source = repository(isolated / "task-project")
    extra = repository(isolated / "extra")
    key = "task:legacy"
    session_store.bind_session(key, agent_id=agents.GENERAL_ID)
    tasks.create("旧任务", "任务内容", cwd=str(source), session_key=key)
    checkout = isolated / "task-checkout"
    git(source, "worktree", "add", "-b", "task-branch", str(checkout))
    session_store.set_worktree(key, str(checkout))
    (checkout / "file.txt").write_text("任务更改\n")
    business_repositories.prepare_for_session(key, str(extra), "approved")

    result = await git_status.session_repository_status(key)
    assert result["repo_count"] == 2
    primary, secondary = result["repositories"]
    assert (primary["name"], primary["branch"], primary["dirty"]) == (source.name, "task-branch", 1)
    assert (secondary["name"], secondary["scope"], secondary["dirty"]) == (extra.name, "session", 0)


def prepared_main_snapshot(isolated):
    source = repository(isolated / "sync-project")
    owner = agents.create("业务同步")
    agents.update(owner["id"], repositories=[str(source)])
    key = agents.main_session_key(owner)
    checkout = business_repositories.prepare_for_session(key, str(source)).checkout
    local = git(source, "rev-parse", "HEAD")
    (checkout / "file.txt").write_text("published\n")
    git(checkout, "commit", "-am", "已发布")
    remote = git(checkout, "rev-parse", "HEAD")
    git(source, "update-ref", "refs/remotes/origin/main", remote)
    return source, checkout, key, local, remote


@pytest.mark.anyio
async def test_published_branch_is_not_unmerged_just_because_local_main_is_behind(isolated):
    source, checkout, key, local, remote = prepared_main_snapshot(isolated)
    info = await git_status.session_repository_status(key)
    row, = info["repositories"]
    assert (row["unmerged"], info["remote_pending"], info["remote_unknown"]) == (1, 0, 0)
    main = dict(row["main_status"])
    assert "--ff-only" in main.pop("sync_command")
    assert main == {"branch": "main", "ref": "origin/main", "local": local, "remote": remote,
                    "ahead": 0, "behind": 1, "pending": 0, "sync_blocker": ""}
    git(checkout, "commit", "--allow-empty", "-m", "会话新增未推送")
    assert (await git_status.session_repository_status(key))["remote_pending"] == 1
    git(source, "update-ref", "-d", "refs/remotes/origin/main")
    no_remote = await git_status.session_repository_status(key)
    assert no_remote["remote_unknown"] == 1 and no_remote["repositories"][0]["main_status"] is None
    assert git(source, "rev-parse", "HEAD") == local


@pytest.mark.anyio
async def test_repository_path_aliases_do_not_duplicate_cards_or_totals(isolated, monkeypatch):
    source, checkout, key, _, _ = prepared_main_snapshot(isolated)
    alias = isolated / "old-project-path"
    alias.symlink_to(source, target_is_directory=True)
    (checkout / "file.txt").write_text("会话改动\n")
    monkeypatch.setattr(session_store, "historical_turn_repository_sources", lambda *_: [str(alias)])

    info = await git_status.session_repository_status(key)
    row, = info["repositories"]
    assert (row["project_path"], row["path"]) == (str(source), str(checkout))
    assert (info["repo_count"], info["dirty"], info["remote_pending"]) == (1, 1, 0)
    assert row["main_status"]["behind"] == 1


@pytest.mark.anyio
async def test_status_only_offers_terminal_command_and_it_fast_forwards_confirmed_main(isolated):
    source, checkout, key, local, remote = prepared_main_snapshot(isolated)
    git(source, "config", "branch.main.mergeOptions", "--squash")
    result = await git_status.session_repository_status(key)
    command = result["repositories"][0]["main_status"]["sync_command"]
    assert git(source, "rev-parse", "HEAD") == local  # 读面板不写原仓。
    git(source, "switch", "-c", "local-feature")
    assert subprocess.run(["sh", "-c", command], check=False).returncode != 0
    assert git(source, "rev-parse", "HEAD") == local
    git(source, "switch", "main")
    subprocess.run(["sh", "-c", command], check=True)
    assert git(source, "rev-parse", "HEAD") == git(checkout, "rev-parse", "HEAD") == remote
    assert git(source, "status", "--porcelain") == ""
    assert (source / "file.txt").read_text() == "published\n"
    main = (await git_status.session_repository_status(key))["repositories"][0]["main_status"]
    assert main["behind"] == 0 and "sync_command" not in main


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["dirty", "diverged", "different-branch", "merge-in-progress", "wrong-repository"])
async def test_sync_refuses_unsafe_original_state(isolated, state):
    source, checkout, _, local, remote = prepared_main_snapshot(isolated)
    message = {
        "dirty": "工作区不干净", "diverged": "独立提交", "different-branch": "没有检出",
        "merge-in-progress": "未完成的 Git 操作", "wrong-repository": "不属于同一个 Git 仓库"
    }[state]
    if state == "dirty":
        (source / "file.txt").write_text("uncommitted\n")
    elif state == "diverged":
        git(source, "commit", "--allow-empty", "-m", "原仓独立提交")
        local = git(source, "rev-parse", "HEAD")
    elif state == "different-branch":
        git(source, "switch", "-c", "local-feature")
    elif state == "merge-in-progress":
        (source / ".git" / "MERGE_HEAD").write_text(remote + "\n")
    else:
        source = repository(isolated / "unrelated")
    expected = git(source, "rev-parse", "HEAD")
    row = await git_status._repository_status({"path": str(checkout), "project_path": str(source)})
    assert message in row["main_status"]["sync_blocker"]
    assert "sync_command" not in row["main_status"]
    assert git(source, "rev-parse", "HEAD") == expected
    assert (source / "file.txt").read_text() == ("uncommitted\n" if state == "dirty" else "original\n")


@pytest.mark.anyio
async def test_sync_does_not_overwrite_ignored_files(isolated):
    source, checkout, _, local, _ = prepared_main_snapshot(isolated)
    (source / ".git" / "info" / "exclude").write_text("local-only.txt\n")
    (source / "local-only.txt").write_text("原仓私有内容\n")
    (checkout / "local-only.txt").write_text("新版跟踪文件\n")
    git(checkout, "add", "-f", "local-only.txt")
    git(checkout, "commit", "-m", "碰到原仓忽略文件")
    remote = git(checkout, "rev-parse", "HEAD")
    git(source, "update-ref", "refs/remotes/origin/main", remote)
    row = await git_status._repository_status({"path": str(checkout), "project_path": str(source)})
    command = row["main_status"]["sync_command"]
    assert subprocess.run(["sh", "-c", command], check=False).returncode != 0
    assert git(source, "rev-parse", "HEAD") == local
    assert (source / "local-only.txt").read_text() == "原仓私有内容\n"
