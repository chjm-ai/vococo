"""多仓库优先读会话副本；尚无副本时只读原仓库，不隐式创建副本。"""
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
    assert result["changed_repos"] == 2
    assert result["dirty"] == 3  # 未跟踪目录按文件计数，而不是算作一个目录。
    assert (result["added"], result["removed"], result["unmerged"]) == (2, 1, 1)
    assert result["unavailable"] == 0
    assert [row["dirty"] for row in result["repositories"]] == [1, 2, 0]


@pytest.mark.anyio
async def test_missing_copies_read_source_without_initializing_or_writing(isolated):
    _, sources, key = owner_with_repositories(isolated)
    (sources[0] / "dirty.txt").write_text("主目录的变化\n")
    before = git(sources[0], "status", "--porcelain=v1")
    index_stamp = (sources[0] / ".git" / "index").stat().st_mtime_ns
    result = await git_status.session_repository_status(key)
    assert result["repo_count"] == 3
    assert result["unavailable"] == 0
    assert result["dirty"] == result["changed_repos"] == 1
    assert [row["dirty"] for row in result["repositories"]] == [1, 0, 0]
    for row, source in zip(result["repositories"], sources):
        assert row["state"] == "ready"
        assert row["scope"] == "shared"
        assert row["path"] == row["project_path"] == str(source)
    assert (sources[0] / ".git" / "index").stat().st_mtime_ns == index_stamp
    assert git(sources[0], "status", "--porcelain=v1") == before
    assert not (config.AGENT_WORKSPACES_DIR / ".repositories").exists()


@pytest.mark.anyio
@pytest.mark.parametrize("missing_copy", [None, "removed-copy"])
async def test_missing_project_copy_reads_original_repository(isolated, missing_copy):
    source = repository(isolated / "project")
    (source / "file.txt").write_text("shared change\n")
    copy_path = str(isolated / missing_copy) if missing_copy else None
    result = await git_status._repository_status({"project_path": str(source), "path": copy_path})
    assert result["state"] == "ready"
    assert result["scope"] == "shared"
    assert result["path"] == str(source)
    assert result["dirty"] == 1
    assert not copy_path or not Path(copy_path).exists()


@pytest.mark.anyio
@pytest.mark.parametrize("problem", ["missing", "broken_index"])
async def test_unavailable_original_without_copy_is_error_not_clean(isolated, problem):
    source = repository(isolated / "project")
    if problem == "missing":
        source.rename(source.with_name("moved-project"))
    else:
        (source / ".git" / "index").write_text("损坏的索引\n")
    result = await git_status._repository_status({"project_path": str(source), "path": None})
    assert result["state"] == "error"
    assert result["scope"] == "shared"
    assert result["path"] == str(source)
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
    assert result["unavailable"] == result["dirty"] == result["changed_repos"] == 1


@pytest.mark.anyio
async def test_project_worktree_and_bound_copies_are_deduplicated(isolated):
    source, extra = repository(isolated / "project"), repository(isolated / "extra")
    owner = agents.create("开发", str(source))
    agents.update(owner["id"], repositories=[str(source), str(extra)])
    key = agents.main_session_key(owner)
    worktree = isolated / "session-worktree"
    git(source, "worktree", "add", "-b", "session", str(worktree))
    session_store.set_worktree(key, str(worktree))
    (worktree / "file.txt").write_text("only-session\n")
    (source / "unrelated.txt").write_text("不能计入\n")
    result = await git_status.session_repository_status(key)
    assert result["repo_count"] == 2
    assert result["dirty"] == 1
    assert result["unavailable"] == 0
    assert result["repositories"][0]["path"] == str(worktree)
    session_store.set_worktree(key, "")
    result = await git_status.session_repository_status(key)
    assert result["dirty"] == 1
    assert result["unavailable"] == 0
    assert result["repositories"][0]["path"] == str(source)
    assert all(row["scope"] == "shared" for row in result["repositories"])


@pytest.mark.anyio
async def test_agent_without_repositories_hides_git_and_legacy_session_falls_back(isolated):
    owner = agents.create("没有仓库")
    assert await git_status.session_repository_status(agents.main_session_key(owner)) == {"is_project": False}
    assert await git_status.session_repository_status("web:legacy-chat") is None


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
@pytest.mark.parametrize("writable", [True, False])
async def test_linked_git_directory_is_shown_without_repository_binding(isolated, monkeypatch, writable):
    source = repository(isolated / "linked-repo")
    (source / "file.txt").write_text("linked change\n")
    documents = isolated / "documents"
    documents.mkdir()
    owner = agents.create("业务")
    agents.update(owner["id"], links=[{"path": str(source), "writable": writable},
                                     {"path": str(documents), "writable": False}])
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    app = web.Application()
    app.add_routes([web.get("/conv/git", WebAdapter()._handle_conv_git)])
    before = git(source, "status", "--porcelain=v1")
    index_stamp = (source / ".git" / "index").stat().st_mtime_ns
    async with TestClient(TestServer(app)) as client:
        response = await client.get("/conv/git", params={"conv": owner["main_conv"]})
        assert response.status == 200
        result = await response.json()
    assert result["is_project"] is True
    assert result["repo_count"] == result["dirty"] == 1
    row, = result["repositories"]
    assert row["scope"] == "shared"
    assert row["path"] == row["project_path"] == str(source)
    assert row["state"] == "ready"
    assert (source / ".git" / "index").stat().st_mtime_ns == index_stamp
    assert git(source, "status", "--porcelain=v1") == before
    assert not (config.AGENT_WORKSPACES_DIR / ".repositories").exists()


@pytest.mark.anyio
async def test_linked_subdirectory_and_alias_are_deduplicated(isolated):
    source = repository(isolated / "source")
    nested = source / "nested"
    nested.mkdir()
    alias = isolated / "alias"
    alias.symlink_to(source, target_is_directory=True)
    owner = agents.create("业务")
    agents.update(owner["id"], links=[{"path": str(path), "writable": True}
                                     for path in (source, nested, alias)])
    result = await git_status.session_repository_status(agents.main_session_key(owner))
    assert result["repo_count"] == 1
    assert result["repositories"][0]["path"] == str(source)


@pytest.mark.anyio
async def test_bound_session_copy_takes_priority_over_linked_source(isolated):
    owner, sources, key = owner_with_repositories(isolated)
    agents.update(owner["id"], links=[{"path": str(sources[0]), "writable": True}])
    policy = execution.policy_for_session(key)
    await execution.prepare_repositories(policy)
    (sources[0] / "source-only.txt").write_text("不混入会话副本\n")
    linked = repository(isolated / "extra-linked")
    (linked / "file.txt").write_text("shared\n")
    agents.update(owner["id"], links=[{"path": str(path), "writable": True}
                                     for path in (sources[0], linked)])
    result = await git_status.session_repository_status(key)
    assert result["repo_count"] == 2  # 关联列表是完整配置，取消的旧仓库不会复活。
    assert result["dirty"] == 1
    assert result["repositories"][0]["scope"] == "session"
    assert result["repositories"][-1]["scope"] == "shared"


@pytest.mark.anyio
async def test_broken_linked_repository_does_not_hide_healthy_link(isolated):
    source, healthy = repository(isolated / "broken"), repository(isolated / "healthy")
    owner = agents.create("业务")
    agents.update(owner["id"], links=[{"path": str(path), "writable": True}
                                     for path in (source, healthy)])
    (source / ".git" / "index").write_text("损坏索引\n")
    (healthy / "file.txt").write_text("healthy\n")
    result = await git_status.session_repository_status(agents.main_session_key(owner))
    assert result["repo_count"] == 2
    assert result["unavailable"] == result["dirty"] == 1
    assert result["repositories"][0]["scope"] == "shared"
    assert result["repositories"][0]["state"] == "error"


@pytest.mark.anyio
async def test_conv_git_endpoint_returns_multi_repo_summary(isolated, monkeypatch):
    owner, _, _ = owner_with_repositories(isolated)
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
