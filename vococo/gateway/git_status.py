"""项目 git 状态:跑 git 子进程 + 解析 porcelain 输出,供 Web 侧边栏的项目卡片用。

2026-07-23 从 gateway/adapters/web.py 的 WebAdapter 拆出——git porcelain 解析跟
"把请求翻译成 HTTP 响应"是两件事,原先当作 WebAdapter 的私有方法,现在独立成
不依赖 adapter 状态的纯函数,web.py 只负责调用 + 包装成 JSON 响应。
"""
from __future__ import annotations

import asyncio
import os
import re
import shlex
from contextvars import ContextVar
from pathlib import Path

# 仅 SDK 状态汇总设置；切换引擎后不再启动下一条旧 Git 命令。
_status_current = ContextVar("git_status_current", default=None)


async def run_git(cwd: str, *args: str) -> tuple[int, str, str]:
    """在 cwd 里跑一条 git 命令,返回 (returncode, stdout, stderr)。"""
    if (is_current := _status_current.get()) is not None and not is_current():
        return 125, "", "会话引擎已变化"
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=cwd,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=10)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            return 124, "", "Git 状态读取超时"
    except (OSError, ValueError) as e:
        return 127, "", str(e)
    return (
        proc.returncode or 0,
        out.decode("utf-8", "replace"),
        err.decode("utf-8", "replace"),
    )


async def git_status(cwd: str) -> dict:
    """收集一份 git 状态:分支、领先/落后、改动文件清单。"""
    code, out, _ = await run_git(cwd, "rev-parse", "--is-inside-work-tree")
    if code != 0 or out.strip() != "true":
        return {"is_repo": False}
    code, raw, _ = await run_git(cwd, "status", "--porcelain=v1", "--branch", "--untracked-files=all")
    if code != 0:
        return {"is_repo": True, "error": "读取失败"}
    branch, ahead, behind = "", 0, 0
    unborn = False
    files: list[dict] = []
    for line in raw.splitlines():
        if line.startswith("## "):
            # 形如 "main...origin/main [ahead 1, behind 2]" / "HEAD (no branch)"
            # / "No commits yet on main"
            head = line[3:]
            if head.startswith("No commits yet on "):
                unborn = True
                branch = head[len("No commits yet on "):].strip()
                continue
            branch = head.split(" ", 1)[0].split("...", 1)[0]
            if m := re.search(r"ahead (\d+)", head):
                ahead = int(m.group(1))
            if m := re.search(r"behind (\d+)", head):
                behind = int(m.group(1))
        elif line:
            files.append({"x": line[:2], "path": line[3:]})  # XY 状态码 + 路径
    # 未合并提交:相对默认分支(main/master)的领先提交数——「这个分支干的活还没回到主
    # 分支」。注意与上面的 ahead 是两回事:status --branch 的 ahead 相对【远程上游】,
    # 本地开发分支(vococo/xxx)常不 push 远程、没有上游,ahead 恒为 0,标题栏只看 ahead
    # 会以为没改动;这里用 rev-list 数 main..HEAD,与 worktree_dirty_summary 同一语义。
    unmerged = 0
    default_branch = ""
    for b in ("main", "master"):
        code, _, _ = await run_git(cwd, "rev-parse", "--verify", "--quiet", f"refs/heads/{b}")
        if code == 0:
            default_branch = b
            break
        if code != 1:
            return {"is_repo": True, "error": "读取失败"}
    if default_branch and not unborn:
        code, out, _ = await run_git(cwd, "rev-list", "--count", f"{default_branch}..HEAD")
        if code != 0 or not out.strip().isdigit():
            return {"is_repo": True, "error": "读取失败"}
        unmerged = int(out.strip())
    added, removed = 0, 0
    base = "HEAD"
    if unborn:
        code, base, _ = await run_git(cwd, "hash-object", "-t", "tree", "/dev/null")
        if code != 0:
            return {"is_repo": True, "error": "读取失败"}
        base = base.strip()
    code, stat_out, _ = await run_git(cwd, "diff", base, "--shortstat")
    if code != 0:
        return {"is_repo": True, "error": "读取失败"}
    if stat_out.strip():
        if m := re.search(r"(\d+) insertion", stat_out):
            added = int(m.group(1))
        if m := re.search(r"(\d+) deletion", stat_out):
            removed = int(m.group(1))
    return {
        "is_repo": True,
        "branch": branch or "(游离 HEAD)",
        "ahead": ahead,
        "behind": behind,
        "unmerged": unmerged,
        "default_branch": default_branch,
        "dirty": len(files),
        "files": files[:60],  # 改动太多只回前 60 条,够看
        "added": added,
        "removed": removed,
    }


def _primary_repository(session_key: str, agent: dict | None) -> dict | None:
    from .. import config
    from ..core import tasks
    from ..memory import session_store

    if agent and agent.get("execution_mode") != "project":
        return None
    checkout = session_store.get_worktree(session_key)
    if not checkout or not Path(checkout).is_dir():
        return None
    task = tasks.task_for_session(session_key)
    source = (task or {}).get("cwd") or config.project_root_for(session_key) or (agent or {}).get("workdir")
    path = Path(checkout)
    if source and Path(source).resolve() == path.resolve():
        return None  # 旧记录可能指向原目录，不应把它计为当前会话的改动。
    if not source:
        source = path.parents[3] if len(path.parents) > 3 and path.parent.parent.name == "worktrees" else path
    return {"project_path": str(Path(source).resolve()), "path": checkout}


def _session_repositories(session_key: str, agent: dict | None) -> list[dict]:
    from ..core.business_repositories import copy_for_source, session_copy_root, session_sources
    from ..memory import session_store

    primary = _primary_repository(session_key, agent)
    repositories = [primary] if primary else []
    if not agent or not session_copy_root(agent["id"], session_key).is_dir():
        return repositories
    sources = session_sources(agent, session_key, is_current=_status_current.get())
    # 面板只读：回合中的自动权限隔离不能隐藏该会话已获批的工作树，也不授予写权限。
    approved = (source for source, grant in session_store.repository_grants(session_key, agent["id"]).items()
                if grant == "approved")
    turn_sources = session_store.historical_turn_repository_sources(session_key, agent["id"])
    seen = {primary["project_path"]} if primary else set()
    for source in dict.fromkeys([*sources, *approved, *turn_sources]):
        try:
            source = str(Path(source).expanduser().resolve())
            if source in seen:
                continue
            seen.add(source)
            binding = copy_for_source(agent["id"], session_key, source)
            if not binding.checkout.is_dir():
                continue  # Agent 配置只是候选，不能用原仓状态填充会话状态。
            repositories.append({"project_path": str(binding.source), "path": str(binding.checkout)})
        except (OSError, ValueError, RuntimeError):
            repositories.append({"project_path": source, "path": None, "state": "error"})
    return repositories


async def _remote_main_ref(cwd: str, branch: str) -> str:
    code, upstream, _ = await run_git(cwd, "for-each-ref", "--format=%(upstream)", f"refs/heads/{branch}")
    if code:
        return ""
    ref = upstream.strip() or f"refs/remotes/origin/{branch}"
    if ref.startswith("refs/remotes/") and ref.endswith(f"/{branch}"):
        return ref
    return ""


async def _main_snapshot(cwd: str, branch: str) -> dict | None:
    ref = await _remote_main_ref(cwd, branch)
    if not ref:
        return None
    code, hashes, _ = await run_git(cwd, "rev-parse", f"refs/heads/{branch}^{{commit}}", f"{ref}^{{commit}}")
    if code or not re.fullmatch(r"[0-9a-f]{40,64}\n[0-9a-f]{40,64}\n?", hashes):
        return None
    local, remote = hashes.split()
    code, counts, _ = await run_git(cwd, "rev-list", "--left-right", "--count", f"{local}...{remote}")
    if code or not re.fullmatch(r"\d+\s+\d+", counts.strip()):
        return None
    ahead, behind = map(int, counts.split())
    code, pending, _ = await run_git(cwd, "rev-list", "--count", f"{remote}..HEAD")
    return {"branch": branch, "ref": ref.removeprefix("refs/remotes/"), "local": local, "remote": remote,
            "ahead": ahead, "behind": behind, "pending": int(pending) if not code and pending.strip().isdigit() else None}


async def _checkout_identity(cwd: str) -> tuple[str, Path] | None:
    code, output, _ = await run_git(cwd, "rev-parse", "--path-format=absolute", "--show-toplevel",
                                    "--git-common-dir", "--absolute-git-dir")
    lines = output.splitlines()
    if code or len(lines) != 3 or Path(lines[0]).resolve() != Path(cwd).resolve():
        return None
    return str(Path(lines[1]).resolve()), Path(lines[2])


async def _sync_blocker(source: str, cwd: str, snapshot: dict) -> str:
    if snapshot["ahead"]:
        return "本地主分支有独立提交，不能快进"
    if not snapshot["behind"]:
        return "本地主分支已同步"
    if Path(source).resolve() == Path(cwd).resolve():
        return "原仓与会话副本未隔离"
    original, copy = await asyncio.gather(_checkout_identity(source), _checkout_identity(cwd))
    if not original or not copy or original[0] != copy[0]:
        return "原仓与会话副本不属于同一个 Git 仓库"
    code, head, _ = await run_git(source, "symbolic-ref", "--quiet", "HEAD")
    if code or head.strip() != f"refs/heads/{snapshot['branch']}":
        return f"原仓没有检出 {snapshot['branch']}"
    if any((original[1] / name).exists() for name in (
        "rebase-merge", "rebase-apply", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START"
    )):
        return "原仓有未完成的 Git 操作"
    code, status, _ = await run_git(source, "-c", "core.fsmonitor=false", "status", "--porcelain=v1",
                                     "--untracked-files=all", "--ignore-submodules=none")
    if code or status:
        return "原仓工作区不干净或无法读取"
    return ""


def _sync_command(source: str, snapshot: dict) -> str:
    # 只生成供人在终端执行的命令；Web 服务不更新工作区。
    branch = snapshot["branch"]
    git = shlex.join(["git", "-C", source, "-c", "core.fsmonitor=false"])
    return (
        '(export GIT_NO_LAZY_FETCH=1 GIT_ALLOW_PROTOCOL=; '
        f'[ "$({git} symbolic-ref --quiet HEAD)" = {shlex.quote(f"refs/heads/{branch}")} ] && '
        f'[ "$({git} rev-parse --verify HEAD)" = {shlex.quote(snapshot["local"])} ] && '
        f'repo_state=$({git} status --porcelain=v1 --untracked-files=all --ignore-submodules=none) && '
        '[ -z "$repo_state" ] && '
        f'{git} -c {shlex.quote(f"branch.{branch}.mergeOptions=")} '
        f'-c submodule.recurse=false merge --ff-only --no-squash --no-autostash --no-overwrite-ignore -- '
        f'{shlex.quote(snapshot["remote"])} || {{ printf "%s\\n" "未能快进：请检查原仓状态并刷新 Git 面板。" >&2; exit 1; }})'
    )


async def _repository_status(repository: dict) -> dict:
    source, cwd = repository["project_path"], repository["path"]
    row = {"scope": "session", **repository, "name": Path(source).name}
    # 不回退原仓；连 .git 都没有时，也不能误读到上级目录的仓库。
    if not cwd or not (Path(cwd) / ".git").exists():
        return {**row, "state": "error"}
    info = await git_status(cwd)
    state = "error" if info.get("error") or not info.get("is_repo") else "ready"
    branch = info.get("default_branch")
    main = await _main_snapshot(cwd, branch) if state == "ready" and branch else None
    if main:
        main["sync_blocker"] = await _sync_blocker(source, cwd, main)
        if not main["sync_blocker"]:
            main["sync_command"] = _sync_command(source, main)
    return {**row, **info, "state": state, "main_status": main}


def _aggregate_repositories(repositories: list[dict], name: str) -> dict:
    ready = [row for row in repositories if row["state"] == "ready"]
    totals = {field: sum(row[field] for row in ready)
              for field in ("dirty", "added", "removed", "unmerged")}
    snapshots = [row.get("main_status") or {} for row in ready]
    known = [main["pending"] for main in snapshots if main.get("pending") is not None]
    return {"is_project": True, "name": name, "repositories": repositories,
            "repo_count": len(repositories), "unavailable": len(repositories) - len(ready),
            "remote_pending": sum(known), "remote_unknown": len(ready) - len(known), **totals}


async def _isolated_repository_status(key: str, is_current) -> dict:
    from ..core import isolated_git_status
    from ..memory import session_store

    if not session_store.get_worktree(key):
        return {"is_project": False}
    base = {"is_project": True, "isolated_git": True}
    try:
        if not isolated_git_status.allowed(key):
            return {**base, "state": "unavailable"}
        dirty, files = await isolated_git_status.tracked_files(key, is_current=is_current)
    except (OSError, ValueError, TimeoutError):
        return {**base, "state": "unavailable"}
    return {**base, "state": "ready", "dirty": dirty, "files": files}


async def session_repository_status(session_key: str) -> dict:
    """标题栏只汇总当前会话已准备的 Git 副本。"""
    from ..memory import chats, session_store

    engine = session_store.get_chat_engine(session_key)
    if (chats.mode(session_key, probe_legacy_git=False) if engine == "free" else chats.mode(session_key)) == "chat":
        return {"is_project": False}
    segment = session_store.engine_context(session_key).get("segment")

    def is_current():
        return (session_store.get_chat_engine(session_key) == engine
                and session_store.engine_context(session_key).get("segment") == segment)

    if engine == "free":
        def free_is_current():
            return is_current() and chats.mode(session_key, probe_legacy_git=False) != "chat"

        result = await _isolated_repository_status(session_key, free_is_current)
        return result if free_is_current() else {"is_project": False}
    token = _status_current.set(is_current)
    try:
        result = await _sdk_repository_status(session_key)
        return result if is_current() else {"is_project": False}
    finally:
        _status_current.reset(token)


async def _sdk_repository_status(session_key: str) -> dict:
    from ..memory import agents

    agent = agents.agent_for_session(session_key)
    repositories = await asyncio.to_thread(_session_repositories, session_key, agent)
    if not repositories:
        return {"is_project": False}
    # 限制同时运行的 Git 进程数，多个仓库故障时也不会无限阻塞标题栏。
    semaphore = asyncio.Semaphore(4)

    async def collect(repository):
        async with semaphore:
            try:
                return await _repository_status(repository)
            except (OSError, ValueError):
                return {**repository, "name": Path(repository["project_path"]).name, "state": "error"}

    rows = await asyncio.gather(*(collect(repository) for repository in repositories))
    return _aggregate_repositories(rows, agent["name"] if agent else rows[0]["name"])
