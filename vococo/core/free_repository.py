"""自研人工仓库准备：复用宿主审批、租约与隔离副本，不开放任意 Git 操作。"""
from __future__ import annotations

import asyncio
import re
import stat
import subprocess
from pathlib import Path
from threading import Event

from .. import config
from ..memory import agents, free_operations, session_store
from ..tools import repository_gate
from . import business_repositories as repos, permissions
from . import free_mcp

NAME = "prepare_repository"
_PATHS = re.compile(r"`(/[^`\r\n]+)`|\"(/[^\"\r\n]+)\"|(?<![\w./~=-])(/[^\s`\"'，。；、？！）】”’:,;!?()\[\]<>]+)")


def _mentioned(text: str, source: str) -> bool:
    return any(source in match.groups() for match in _PATHS.finditer(text))


def valid(args: dict) -> bool:
    if not isinstance(args, dict) or set(args) != {"path"}:
        return False
    raw = args["path"]
    return (isinstance(raw, str) and 0 < len(raw) <= 2048 and raw.startswith("/")
            and not any(ord(char) < 32 for char in raw) and str(Path(raw)) == raw and ".." not in Path(raw).parts)


def _guard_source(key, raw, user_text, current):
    if not current():
        raise ValueError("原执行已结束，未检查或准备仓库。")
    owner = agents.agent_for_session(key)
    sources = repos.session_sources(owner, key, is_current=current) if owner else ()
    project = config.project_root_for(key)
    if not owner or not (raw in sources or raw == project or _mentioned(user_text, raw)):
        raise ValueError("请在本轮明确给出原仓绝对路径，或选用已授权的关联仓库。")
    root = Path(raw)
    if root.resolve() != root or root.is_relative_to(config.AGENT_WORKSPACES_DIR.expanduser().resolve()):
        raise ValueError("请指定原仓路径，不能用软链接或会话副本。")
    if not current():
        raise ValueError("原执行已结束，未检查或准备仓库。")
    return root, _source_version(root), owner["id"]


def _source_version(root: Path):
    git_dir = root / ".git"
    settings = git_dir / "config"
    if git_dir.resolve() != git_dir or not git_dir.is_dir() or not stat.S_ISREG(settings.lstat().st_mode):
        raise ValueError("自研准备仅支持真实本地 Git 主检出，不支持软链接或工作树作为原仓。")
    # 拒绝可能调用外部程序或借其他配置改写本地检出行为的仓库；不读取配置值。
    keys = repos._git(root, "config", "--local", "--no-includes", "--name-only", "--list").casefold().splitlines()
    if any(key.startswith(("filter.", "include.", "includeif.")) or key in (
        "core.worktree", "extensions.partialclone", "extensions.worktreeconfig",
    ) or (key.startswith("remote.") and key.endswith((".promisor", ".partialclonefilter"))) for key in keys):
        raise ValueError("仓库有外部过滤器、附加 Git 配置或部分克隆，自研未准备副本。")
    repos.normalize_repositories([str(root)])
    info = settings.stat()
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size,
            repos._git(root, "rev-parse", "--revs-only", "HEAD"))


def _classic(key: str, source: Path) -> repos.RepositoryCopy | None:
    # 已登记的经典项目副本继续复用；不在自研准备中清理项目或改写主仓 exclude。
    classic = session_store.get_worktree(key)
    project = config.resolve_execution_root(session_key=key)
    if not classic or not project or Path(project).resolve() != source:
        return None
    checkout = Path(classic)
    if checkout == source or checkout.resolve() != checkout or not repository_gate.is_prepared_write(key, classic, None):
        raise ValueError("已有项目副本无法复核，未改用另一份副本。")
    return repos.RepositoryCopy(source, checkout, "vococo/" + checkout.name)


def _scope_stamp(key, owner):
    if not owner:
        return None
    return free_operations.digest((owner["id"], owner.get("repositories"), owner.get("links"),
                                   session_store.repository_grants(key, owner["id"]), permissions.is_full(key)))


def _publish_scope(key, owner_id, source, authorization, current):
    owner = agents.agent_for_session(key) if current() else None
    if not owner or owner["id"] != owner_id:
        return None
    stamp = _scope_stamp(key, owner)
    if authorization == "full":
        return stamp if permissions.is_full(key) else None
    if authorization == "approved" or source in repos.session_sources(owner, key, is_current=current):
        return stamp
    return None


def _bound_version(source, version, current):
    if not current() or _source_version(source) != version or not current():
        raise ValueError("本轮已结束或原仓版本已变化，请重新核对现有副本。")


async def _prepare(key, source, version, authorization, permitted, operation):
    loop = asyncio.get_running_loop()
    closed = Event()

    def current():
        return not closed.is_set() and permitted()

    async def start():
        if not current():
            raise ValueError("原轮已结束，未准备副本。")
        operation.start()

    def before_checkout():
        _bound_version(source, version, current)
        # 只有实际 checkout 或移动前才登记已开始，且账本只在事件循环写入。
        pending = asyncio.run_coroutine_threadsafe(start(), loop)
        try:
            pending.result(timeout=15)
        except TimeoutError:
            pending.cancel()
            raise
        _bound_version(source, version, current)

    def worker():
        binding = repos.prepare_for_session(key, str(source), authorization, is_current=current, publish=False,
                                            before_checkout=before_checkout, approved_head=version[-1])
        repos.verify_checkout_branch(binding.checkout, binding.branch)
        _bound_version(source, version, current)
        return binding

    try:
        return await asyncio.to_thread(worker)
    finally:
        closed.set()


async def _prepare_new(key, source, version, owner_id, operation, current):
    operation.prepare(str(source), version, approval_detail={"path": str(source)})
    requested, authorization, turn = await repos.authorize_source(key, str(source))

    def permitted():
        return current() and (authorization != "full" or permissions.is_full(key))

    if turn is not None or requested != str(source) or not permitted():
        raise ValueError("仓库授权已经变化，未准备副本。")
    operation.approve()
    if await asyncio.to_thread(_source_version, source) != version or not permitted():
        raise ValueError("审批后原仓版本或权限已变化，未准备副本。")
    binding = await _prepare(key, source, version, authorization, permitted, operation)
    stamp = await asyncio.to_thread(_publish_scope, key, owner_id, requested, authorization, current)
    owner = agents.agent_for_session(key) if permitted() else None
    if not stamp or stamp != _scope_stamp(key, owner):
        raise ValueError("原轮或仓库权限已变化，未登记新的会话授权。")
    if operation.state == "approved":
        operation.start()  # 已有副本只做了读校验，现在才登记本次确认或授权。
    if authorization:
        session_store.grant_repository(key, owner_id, requested, authorization)
    return binding


async def invoke(key, turn_id, args, *, user_text, operation, tool_allowed) -> tuple[bool, str]:
    def current():
        return (operation.execution.active() and tool_allowed() and free_mcp.manual_task_active(key, turn_id))

    if not valid(args) or not current():
        return False, "仓库准备只用于当前网页人工任务，且需要有效的原仓绝对路径。"
    try:
        with repos.local_preparation():
            source, version, owner_id = await asyncio.to_thread(_guard_source, key, args["path"], user_text, current)
            if (binding := await asyncio.to_thread(_classic, key, source)) is not None:
                operation.prepare(str(source), version, approval_detail="复核已绑定的项目副本")
                operation.approve()
                operation.start()
            else:
                binding = await _prepare_new(key, source, version, owner_id, operation, current)
    except subprocess.TimeoutExpired:
        return False, "仓库准备超时，未确认副本可用；请先核对现有副本。"
    except (OSError, ValueError) as exc:
        return False, str(exc)
    if not current():
        return False, "原轮已结束，不交回旧仓库准备结果。"
    operation.receipt(True, "已核对本会话仓库副本")
    return True, f"仓库副本已就绪：{binding.checkout}\n原目录：{binding.source}\n分支：{binding.branch}"
