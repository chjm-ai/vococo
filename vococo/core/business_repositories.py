"""关联目录自动识别 Git 仓库，每会话使用独立副本避免并发覆盖。"""
from __future__ import annotations

import asyncio
import hashlib
import fcntl
import logging
import os
import subprocess
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

from . import workspace_volume


@dataclass(frozen=True)
class RepositoryCopy:
    source: Path
    checkout: Path
    branch: str


class RepositoryPathError(ValueError):
    """所选路径不是 Git 原仓根目录。"""


class RepositoryBranchError(ValueError):
    """工作树仍属本会话，但已切离会话分支。"""


def normalize_repositories(value) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
        raise ValueError("代码仓库必须是目录路径列表")
    paths = list(dict.fromkeys(str(Path(x).expanduser().resolve()) for x in value))
    for path in paths:
        try:
            root = _git(Path(path), "rev-parse", "--show-toplevel")
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            raise RepositoryPathError(f"请选择有效的 Git 仓库根目录：{path}") from exc
        if Path(root).resolve() != Path(path):
            raise RepositoryPathError(f"请选择仓库根目录，而不是子目录：{path}")
    return paths


def repository_sources(agent: dict, *, is_current=None) -> list[str]:
    """只识别关联目录本身，不递归扫描；保留旧仓库配置的兼容读取。"""
    roots = list(agent.get("repositories", []))
    for link in agent.get("links", []):
        path = Path(link["path"]).expanduser().resolve()
        if not path.is_dir():
            continue
        if is_current is not None and not is_current():
            return []
        try:
            result = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=2, env=_local_git_env(),
            )
        except (OSError, subprocess.TimeoutExpired):
            continue  # 目录授权不依赖 Git 是否可用；状态面板单独报告仓库故障。
        if result.returncode == 0:
            detected = Path(result.stdout.strip())
            if detected.is_absolute() and path.is_relative_to(detected.resolve()):
                roots.append(str(detected.resolve()))
    return list(dict.fromkeys(roots))


def session_sources(agent: dict, session_key: str, *, is_current=None) -> list[str]:
    from ..memory import session_store
    from . import permissions

    roots = repository_sources(agent) if is_current is None else repository_sources(agent, is_current=is_current)
    if is_current is not None and not is_current():
        return []
    access = session_store.active_source_access(session_key)
    if access and access.get("mode") != permissions.FULL:
        turn = session_store.active_repository_turn(session_key)
        if turn:
            roots.extend(source for agent_id, source in turn[1] if agent_id == agent["id"])
        return list(dict.fromkeys(roots))  # 不继承其它轮次或交互会话的临时授权。
    full = permissions.is_full(session_key)
    roots.extend(source for source, authorization in
                 session_store.repository_grants(session_key, agent["id"]).items()
                 if authorization == "approved" or full)
    return list(dict.fromkeys(roots))


def session_copy_root(agent_id: str, session_key: str) -> Path:
    from .repository_locks import session_digest

    return workspace_volume.directory(Path('.repositories') / agent_id / session_digest(session_key))


def copy_for_source(agent_id: str, session_key: str, source: str) -> RepositoryCopy:
    base = session_copy_root(agent_id, session_key)
    root = Path(source).expanduser().resolve()
    digest = hashlib.sha256(str(root).encode()).hexdigest()[:12]
    checkout = base / digest
    if checkout.absolute() != checkout.resolve():
        raise ValueError(f"仓库副本路径不能经过软链接：{checkout}")
    return RepositoryCopy(root, checkout, f"vococo/business-{base.name}-{digest}")


def copies_for_session(agent: dict, session_key: str) -> tuple[RepositoryCopy, ...]:
    sources = session_sources(agent, session_key)
    try:
        return tuple(copy_for_source(agent['id'], session_key, source) for source in sources)
    except workspace_volume.VolumeError:
        # 只撤下离线副本的权限，不中断本机业务聊天。显式准备仍会报告原始错误。
        return ()


def has_session_copy(session_key: str, source: str) -> bool:
    """只检查是否已有目标位置，不能用作读取或写入授权。"""
    from ..memory import agents

    owner = agents.agent_for_session(session_key)
    if not owner:
        return False
    binding = copy_for_source(owner["id"], session_key, source)
    return binding.checkout.exists()


_LOCAL_PREPARATION = ContextVar("local_repository_preparation", default=False)


@contextmanager
def local_preparation():
    """自研人工准备不加载全局 Git 配置、项目钩子或远端传输。"""
    token = _LOCAL_PREPARATION.set(True)
    try:
        yield
    finally:
        _LOCAL_PREPARATION.reset(token)


def _local_git_env() -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}


def _git(cwd: Path, *args: str) -> str:
    timeout = 300 if args[:2] == ("worktree", "add") else 60
    command = ["git", "-C", str(cwd)]
    options = {}
    if _LOCAL_PREPARATION.get():
        command.extend(("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "submodule.recurse=false"))
        options["env"] = _local_git_env()
    result = subprocess.run([*command, *args], capture_output=True, text=True, timeout=timeout, **options)
    if result.returncode:
        # 不把可能含远程凭据的 Git stderr 带进提示词或接口回执。
        raise ValueError(f"仓库副本 Git 操作失败（{args[0]}），请检查目录和仓库状态：{cwd}")
    return result.stdout.strip()


def _git_path(checkout: Path, option: str) -> Path:
    return Path(_git(checkout, "rev-parse", "--path-format=absolute", option)).resolve()


def _verify_copy(binding: RepositoryCopy) -> None:
    checkout = binding.checkout
    marker = checkout / ".git"
    if checkout.absolute() != checkout.resolve() or marker.is_symlink() or not marker.exists():
        raise ValueError(f"仓库副本 Git 目录无效：{checkout}")
    if Path(_git(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout:
        raise ValueError(f"仓库副本根目录不匹配：{checkout}")
    common = _git_path(checkout, "--git-common-dir")
    if marker.is_dir():
        # 旧版本的完整克隆原地复用，不能丢弃已有提交或未提交改动。
        if (common != marker or (common / "objects/info/alternates").exists()
                or _git(checkout, "config", "--get", "vococo.source") != str(binding.source)):
            raise ValueError(f"仓库副本初始化未完成或来源不匹配：{checkout}")
        return
    git_dir = _git_path(checkout, "--git-dir")
    if ((checkout.name.startswith(".initializing-") and (git_dir / "locked").exists())
            or (not (git_dir / "index").exists()
                and _git(checkout, "rev-parse", "--revs-only", "HEAD"))):
        raise ValueError(
            f"仓库副本上次初始化未完成，现场已保留，未解锁或覆盖：{checkout}。"
            "普通聊天无需该副本；需要修改代码时请新建会话重试。"
        )
    if (common != _git_path(binding.source, "--git-common-dir")
            or git_dir.parent != common / "worktrees"
            or not (git_dir / "gitdir").is_file()
            or Path((git_dir / "gitdir").read_text().strip()).resolve() != marker):
        raise ValueError(f"仓库副本工作树来源不匹配：{checkout}")
    verify_checkout_branch(checkout, binding.branch)


def verify_checkout_branch(checkout: Path, branch: str) -> None:
    if _git(checkout, "branch", "--show-current") != branch:
        raise RepositoryBranchError(
            f"仓库副本已切离会话分支：{checkout}。请先检查并保留现有改动，"
            f"安全切回 {branch} 后再准备仓库；不要重置或在原仓库修改。"
        )


def _prepare_copy(binding: RepositoryCopy, *, is_current=None, before_checkout=None, approved_head=None) -> None:
    if is_current and not is_current():
        raise ValueError("会话仓库授权已过期，未准备副本。")
    # 锁留本机，不能因重新挂载换成另一把锁。
    lock_path = workspace_volume.checkout_lock(binding.checkout)
    if lock_path.is_symlink():
        raise ValueError('工作树锁不能经过软链接')
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if is_current and not is_current():
            raise ValueError("会话仓库授权已过期，未准备副本。")
        if workspace_volume.checkout_lock(binding.checkout) != lock_path:
            raise ValueError('等待期间工作盘已变更。')
        if binding.checkout.exists() or binding.checkout.is_symlink():
            _verify_and_protect(binding)
            return  # 保留现有提交和未提交改动，不自动重置或拉取。
        normalize_repositories([str(binding.source)])
        if is_current and not is_current():
            raise ValueError("会话仓库授权已过期，未准备副本。")
        if before_checkout is not None:
            _create_worktree(binding, approved_head=approved_head, before_checkout=before_checkout)
        else:
            _create_worktree(binding)
        _verify_and_protect(binding)


def _verify_and_protect(binding: RepositoryCopy) -> None:
    _verify_copy(binding)
    if not workspace_volume.is_external(binding.checkout):
        return
    # 可拔插介质离线期间，git worktree prune 不得清掉内置盘上的工作树登记。
    workspace_volume.checkout_lock(binding.checkout)
    if not (binding.checkout / '.git').is_file():
        raise ValueError('外置仓库仅支持独立工作树。')
    locked = _git_path(binding.checkout, '--git-dir') / 'locked'
    if not locked.exists():
        _git(binding.source, 'worktree', 'lock', '--reason', 'vococo external workspace', str(binding.checkout))
    if not locked.is_file():
        raise ValueError('外置工作树未获得 Git 离线保护锁。')


def _resume_worktree(binding: RepositoryCopy, *, before_checkout=None) -> bool:
    registered = _git(binding.source, "worktree", "list", "--porcelain", "-z")
    checkout = None
    for field in registered.split("\0"):
        if field.startswith("worktree "):
            checkout = Path(field.removeprefix("worktree "))
        elif field == f"branch refs/heads/{binding.branch}":
            if (checkout is None or checkout.parent != binding.checkout.parent
                    or not checkout.name.startswith(".initializing-")):
                raise ValueError(f"会话分支已被其它工作树使用：{binding.checkout}")
            _verify_copy(replace(binding, checkout=checkout))
            # 进程中断留下的工作树只移动不清空，保留其中可能存在的成果。
            if before_checkout is not None:
                before_checkout()
            _git(binding.source, "worktree", "move", str(checkout), str(binding.checkout))
            return True
    return False


def _add_args(binding: RepositoryCopy, target: Path, approved_head: str | None) -> tuple[str, ...]:
    ref = f"refs/heads/{binding.branch}"
    branches = _git(binding.source, "for-each-ref", "--format=%(refname)", "refs/heads/")
    if ref in branches.splitlines():
        if approved_head is not None and _git(binding.source, "rev-parse", "--verify", ref) != approved_head:
            raise ValueError("未绑定的会话分支不在本次批准的起点，请先核对原有成果。")
        return str(target), binding.branch
    if approved_head == "" or (approved_head is None and not _git(binding.source, "rev-parse", "--revs-only", "HEAD")):
        return "--orphan", "-b", binding.branch, str(target)
    return "-b", binding.branch, str(target), approved_head or "HEAD"


def _create_worktree(binding: RepositoryCopy, *, approved_head: str | None = None, before_checkout=None) -> None:
    if workspace_volume.is_external(binding.checkout):
        # Git 不允许移动已锁定的工作树；外盘从登记起加锁，失败时保留现场。
        args = _add_args(binding, binding.checkout, approved_head)
        if before_checkout is not None:
            before_checkout()
        workspace_volume.checkout_lock(binding.checkout)
        if os.path.lexists(binding.checkout):
            raise ValueError('外置副本目录已被占用。')
        _git(binding.source, 'worktree', 'add', '--lock', '--reason', 'vococo external workspace', *args)
        return
    if _resume_worktree(binding, before_checkout=before_checkout):
        return
    staging = Path(tempfile.mkdtemp(prefix=".initializing-", dir=binding.checkout.parent))
    try:
        args = _add_args(binding, staging, approved_head)
        if before_checkout is not None:
            before_checkout()
        _git(binding.source, "worktree", "add", *args)
        _git(binding.source, "worktree", "move", str(staging), str(binding.checkout))
    finally:
        _cleanup_staging(binding, staging)


def _cleanup_staging(binding: RepositoryCopy, staging: Path) -> None:
    if not staging.exists():
        return
    try:
        # 只清理已完整检出且无改动的本次临时副本；不强解锁或删除半成品。
        if (staging / ".git").is_file():
            _verify_copy(replace(binding, checkout=staging))
            if _git(staging, "status", "--porcelain", "--untracked-files=all", "--ignored=matching"):
                logging.getLogger(__name__).warning("仓库临时副本含改动，现场保留：%s", staging)
                return
            _git(binding.source, "worktree", "remove", str(staging))
        else:
            staging.rmdir()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        logging.getLogger(__name__).warning("仓库副本清理未完成，现场保留：%s", staging, exc_info=True)


def _authorization_target(session_key: str | None, source: str) -> tuple[str, bool]:
    from ..memory import agents

    owner = agents.agent_for_session(session_key) if session_key else None
    if not owner or not source.strip() or not Path(source).is_absolute():
        raise ValueError("需要有效会话及仓库原目录的绝对路径")
    requested = normalize_repositories([source])[0]
    if workspace_volume.repository_base(Path(requested)) is not None:
        raise ValueError("请指定原仓库，不能把其它会话的副本作为来源")
    return requested, requested in session_sources(owner, session_key)


async def authorize_source(session_key: str | None, source: str) -> tuple[str, str, tuple[int, float] | None]:
    from ..memory import session_store
    from ..tools import danger
    from . import permissions

    requested, available = await asyncio.to_thread(_authorization_target, session_key, source)
    if available:
        return requested, "", None
    was_full = permissions.is_full(session_key)
    access = session_store.active_source_access(session_key)
    scoped = bool(access and access.get("mode") != permissions.FULL)
    turn = session_store.active_repository_turn(session_key) if scoped else None
    if scoped and not turn:
        raise ValueError("此自动来源不能授权未关联仓库；请在原会话直接发起开发")
    reason = "写入未关联仓库（仅本轮使用隔离副本）" if turn else "写入未关联仓库（授权本会话使用隔离副本）"
    receipt = danger.ApprovalReceipt()
    if not await danger.require_approval(reason, requested, receipt=receipt):
        raise ValueError("未获仓库操作授权；未创建副本，无需到设置中关联仓库")
    if turn:
        return requested, "turn_full" if receipt.decision == "full_access" else "", turn[0]
    if was_full and not permissions.is_full(session_key):
        raise ValueError("完全访问已失效，请按当前权限重新授权")
    return requested, "full" if was_full else "approved", None


def prepare_for_session(session_key: str | None, source: str, authorization: str = "",
                        turn: tuple[int, float] | None = None, *, is_current=None, publish: bool = True,
                        before_checkout=None, approved_head: str | None = None) -> RepositoryCopy:
    from ..memory import agents, session_store
    from . import permissions
    from .repository_locks import lease, session_digest

    owner = agents.agent_for_session(session_key) if session_key else None
    if not owner or not source.strip():
        raise ValueError("需要有效会话及仓库的原目录路径")
    requested = Path(source).expanduser().resolve()
    if str(requested) != source:
        raise ValueError("仓库路径在授权后发生变化，请重新准备")
    with lease(owner["id"], session_digest(session_key)):
        if authorization == "full" and not permissions.is_full(session_key):
            raise ValueError("完全访问已失效，请按当前权限重新授权")
        if authorization == "turn_full" and (not turn or not permissions.continuation_auto_allows(session_key)):
            raise ValueError("跨会话免批已失效，请按当前权限重新授权")
        if turn:
            active = session_store.active_repository_turn(session_key)
            if not active or active[0] != turn:
                raise ValueError("仓库授权轮次已经结束，请重新发起开发")
        elif str(requested) not in session_sources(owner, session_key) and authorization not in ("full", "approved"):
            raise ValueError("尚未获得该仓库的会话授权；未创建或修改任何副本")
        if authorization and not turn:
            access = session_store.active_source_access(session_key)
            if access and access.get("mode") != permissions.FULL:
                raise ValueError("当前轮次不允许建立会话级仓库授权")
        if is_current and not is_current():
            raise ValueError('会话仓库授权已过期，未分配目录。')
        relative = Path('.repositories') / owner['id'] / session_digest(session_key)
        workspace_volume.directory(relative, allocate=True)
        binding = copy_for_source(owner["id"], session_key, str(requested))
        if is_current is None:
            _prepare_copy(binding)
        else:
            _prepare_copy(binding, is_current=is_current, before_checkout=before_checkout, approved_head=approved_head)
        if not publish:
            return binding  # 自研调用在事件循环复核仍属于原轮，再发布会话授权。
        if turn:
            if not session_store.grant_turn_repository(session_key, turn, owner["id"], source,
                                                       requires_dual_full=authorization == "turn_full"):
                raise ValueError("仓库授权轮次已经结束，已保留副本但不可写")
        elif authorization:
            access = session_store.active_source_access(session_key)
            if access and access.get("mode") != permissions.FULL:
                raise ValueError("当前轮次不允许建立会话级仓库授权")
            session_store.grant_repository(session_key, owner["id"], source, authorization)
        return binding


async def prepare_repositories(policy) -> None:
    for binding in policy.repositories:
        await asyncio.to_thread(_prepare_copy, binding)


def prompt_note(copies: tuple[RepositoryCopy, ...]) -> str:
    guidance = (
        "代码开发默认由当前 Agent 自行完成。Git 仓库无需单独绑定，关联目录会自动识别。"
        "没有关联目录不代表禁止开发：标准权限下写未关联目录需授权，完全访问无需绑定或重复审批。"
        "持久代码先定仓再写：优先查找并使用指定或关联主仓；多个候选先确认。确属新项目仅在专用代码目录 git init，不在资料目录初始化。"
        "不得复制工程代替分支或把验收快照作为下次开发起点。交付说明主仓、分支、提交和未提交状态。"
        "修改、构建或提交任何目标仓库前，直接调用 prepare_repository(path=原仓库绝对路径)；"
        "工具负责按当前权限授权并准备隔离副本，不要先要求主人到设置里关联仓库。"
        "并发开发默认在本地仓库创建会话分支和独立工作目录（git worktree），无需完整克隆；未列出的仓库也按此处理，不能把开发隔离当作权限拒绝。"
        "会话分支就是开发分支；不要在隔离副本切换到自命名功能分支。需要交付自命名分支时，先在会话分支提交，再按任务范围更新目标分支。"
        "修改前读取目标仓库的 AGENTS.md/CLAUDE.md，保留已有未提交修改。"
        "临时作品发布工具不适用于业务部署，业务部署沿用仓库部署脚本或 CI/CD；独立报告和仓库内的临时 HTML 分享仍走 publish_website。"
        "推送、发布按当前有效权限处理，不能一律宣称需要审批。"
    )
    if not copies:
        return guidance
    rows = "\n".join(f"- 原目录：{x.source} → 会话副本：{x.checkout}（分支 {x.branch}）" for x in copies)
    return (
        "\n## 本会话可用的 Git 仓库\n" + rows + "\n" + guidance
        + "这里只列出副本位置，不代表已经创建。普通聊天、读取资料、运行已有技能无需准备副本。"
        "需要修改、构建或提交关联仓库时，先调用 prepare_repository(path=原目录)，"
        "成功后使用返回的副本路径；失败不得使用未完成的目录。"
        "修改、构建及本地提交默认在会话副本进行，这不是原目录只读的权限限制。"
        "新工作目录共享本地 Git 历史和远程配置，只检出已提交文件，不复制历史、不带原目录未提交或忽略的文件（如 .env、node_modules），也不会自动同步远端；已有完整副本原地保留。"
        "缺少依赖或部署配置先说明，不得猜测或外发凭据。"
    )
