"""自研的只读 Git 状态：短命 Git 元数据，不载入原仓配置。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import stat
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

import anyio

from .. import config
from ..gateway import codex_tools
from ..memory import agents, session_store
from . import worktree

_OID = re.compile(rb"[0-9a-f]{40}")
_FANOUT = re.compile(r"(?:[0-9a-f]{2}|pack)")
_SHARED_INDEX = re.compile(r"sharedindex\.[0-9a-f]{40}")
_PRIVATE_GLOBS = (
    ".git", ".codex", ".claude", ".mcp.json", ".env", ".env.*", ".ssh", ".aws", ".netrc", ".npmrc", ".pypirc",
    "*.pem", "*.key", "*.p12", "*.pfx", "*credential*", "*secret*",
)
_INDEX_LIMIT = 16 * 1024 * 1024
_REF_LIMIT = 8 * 1024 * 1024


class StatusError(ValueError):
    pass


def _read(path: Path, limit: int) -> bytes:
    # 不跟随元数据路径中的链接，也不读取目录、FIFO 或设备节点。
    with codex_tools._directory(path.parent) as folder:
        fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise StatusError("Git 元数据不是受支持的普通文件或超过检查上限。")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise StatusError("Git 元数据超过检查上限。")
            return data


def _head(common: Path, branch: bytes) -> bytes:
    ref = branch.decode("ascii")
    try:
        oid = _read(common / ref, 128).strip()
    except FileNotFoundError:
        packed = _read(common / "packed-refs", _REF_LIMIT)
        oid = next((line.split(b" ", 1)[0] for line in packed.splitlines() if line.endswith(b" " + branch)), b"")
    if not _OID.fullmatch(oid):
        raise StatusError("自研状态检查只支持有提交的普通 SHA-1 工作树。")
    return oid


def _origin(key: str) -> str | None:
    # 不调用会推断 Agent 模式的运行时解析：旧配置的推断会在原仓运行 Git。
    binding = session_store.session_binding(key)
    agent_id = binding.get("agent_id")
    if agent_id == agents.GENERAL_ID:
        return config.execution_project_root_for(key)
    if not agents.valid_id(agent_id):
        return None
    meta = agents._read_meta(agent_id)
    if not isinstance(meta, dict):
        return None
    source, denied = meta.get("workdir"), meta.get("disallowed_tools")
    mode = meta.get("execution_mode")
    if (mode not in (None, "project") or not isinstance(source, str) or not Path(source).is_absolute()
            or (denied is not None and not isinstance(denied, list))
            or codex_tools._matches_denied(("git_status", "Bash", "Read"), denied or ())):
        return None
    if mode is None:
        # 默认创建的 Agent 不保存模式。只接受已绑定的同一原仓，工作树仍须通过反向登记验证。
        registered = session_store.path_for_hash(binding.get("project_hash")) if binding.get("project_hash") else None
        root = Path(source).resolve()
        if (not registered or Path(registered).resolve() != root
                or {"Mobile Documents", "com~apple~CloudDocs"}.intersection(root.parts)):
            return None
    return source


def allowed(key: str) -> bool:
    return bool(session_store.get_worktree(key) and _origin(key))


def _metadata(key: str):
    checkout = session_store.get_worktree(key)
    source = _origin(key)
    slug = worktree._slug(key.split(":")[-1])
    if not checkout or not source:
        raise StatusError("本会话没有已登记的项目工作树；未读取原仓。")
    root, source = Path(checkout), Path(source).resolve()
    if (not root.is_absolute() or root.resolve() != root or root == source
            or root.name not in (slug, slug + "-2")):
        raise StatusError("项目工作树登记不匹配。")
    common = source / ".git"
    if common.resolve() != common or not common.is_dir():
        raise StatusError("自研状态检查暂只支持普通 Git 主检出的项目。")
    marker = root / ".git"
    marker_text = _read(marker, 4096).decode("utf-8").strip()
    if not marker_text.startswith("gitdir: "):
        raise StatusError("工作树 Git 元数据无效。")
    private_git = Path(marker_text[8:])
    if (private_git.parent != common / "worktrees" or private_git.resolve() != private_git
            or _read(private_git / "commondir", 64).strip() != b"../.."
            or _read(private_git / "gitdir", 4096).decode("utf-8").strip() != str(marker)):
        raise StatusError("工作树来源或反向登记不匹配。")
    branch = f"refs/heads/vococo/{root.name}".encode("ascii")
    if _read(private_git / "HEAD", 512).strip() != b"ref: " + branch:
        raise StatusError("工作树已切离会话分支，请先在可信环境核对。")
    return root, common, private_git, _head(common, branch), _read(private_git / "index", _INDEX_LIMIT)


def _shared_indexes(private_git: Path, clean: Path) -> None:
    count, used = 0, 0
    for entry in private_git.iterdir():
        if not _SHARED_INDEX.fullmatch(entry.name):
            continue
        count += 1
        if count > 8:
            raise StatusError("分离索引版本过多，无法建立只读快照。")
        data = _read(entry, min(_INDEX_LIMIT, 2 * _INDEX_LIMIT - used))
        used += len(data)
        (clean / entry.name).write_bytes(data)


def _snapshot(key: str, scratch: Path):
    root, common, private_git, oid, index = _metadata(key)
    objects = common / "objects"
    if not objects.is_dir() or objects.resolve() != objects:
        raise StatusError("项目对象目录无效。")
    clean = scratch / "git"
    (clean / "objects").mkdir(parents=True)
    (clean / "refs").mkdir()
    # 只借用对象数据；不要继承 info/alternates、refs、原仓/工作树配置或执行钩子。
    for entry in objects.iterdir():
        if _FANOUT.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink():
            (clean / "objects" / entry.name).symlink_to(entry, target_is_directory=True)
    (clean / "HEAD").write_bytes(oid + b"\n")
    (clean / "index").write_bytes(index)
    _shared_indexes(private_git, clean)
    (clean / "config").write_text("[core]\nrepositoryformatversion=0\nfilemode=true\nfsmonitor=false\nhooksPath=/dev/null\n",
                                 encoding="utf-8")
    return root, objects, clean


def _profile(root: Path, objects: Path, scratch: Path, git: Path) -> list[str]:
    fs = {":minimal": "read", str(git.parent.parent): "read", str(root): "read",
          str(objects): "read", str(scratch): "read", str(root / ".git"): "none"}
    for pattern in _PRIVATE_GLOBS:
        fs[str(root / pattern)] = "none"
        fs[str(root / "**" / pattern)] = "none"
    rules = ",".join(f"{json.dumps(path)}={json.dumps(mode)}" for path, mode in fs.items())
    return ["-P", "vococo", "-c", f"permissions.vococo.filesystem={{{rules}}}",
            "-c", "permissions.vococo.network={enabled=false}"]


_STATUS = ("status", "--porcelain=v1", "--untracked-files=no", "--ignore-submodules=all", "--no-renames")
_OUTPUT_LIMIT = 48 * 1024


async def _read_output(stdout: asyncio.StreamReader) -> bytes:
    data = bytearray()
    while part := await stdout.read(8192):
        if len(data) + len(part) > _OUTPUT_LIMIT:
            raise StatusError("Git 状态超过检查上限，未返回不完整结果。")
        data.extend(part)
    return bytes(data)


async def _inspect(key: str, command: tuple[str, ...], *, is_current=None) -> bytes:
    from ..gateway.codex_native import cli_binary

    binary = cli_binary()
    tools = (Path("/Library/Developer/CommandLineTools/usr/bin/git"),
             Path("/Applications/Xcode.app/Contents/Developer/usr/bin/git"))
    git = next((path.resolve() for path in tools if path.is_file()), None)
    if sys.platform != "darwin" or not binary or git is None:
        raise StatusError("没有可用的无网 Git 沙箱。")
    excludes = [f":(exclude,glob,icase)**/{pattern}{suffix}"
                for pattern in _PRIVATE_GLOBS for suffix in ("", "/**")]
    with tempfile.TemporaryDirectory(prefix="vococo-git-status-") as directory:
        scratch = Path(directory).resolve()
        root, objects, clean = await anyio.to_thread.run_sync(_snapshot, key, scratch)
        def check_scope():
            source = _origin(key)
            if (not source or Path(source).resolve() / ".git/objects" != objects
                    or session_store.get_worktree(key) != str(root) or (is_current is not None and not is_current())):
                raise StatusError("本轮或工作树权限已变化，未返回 Git 结果。")

        check_scope()
        env = {"PATH": f"{git.parent}:/usr/bin:/bin", "HOME": str(scratch), "TMPDIR": str(scratch), "LANG": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": "",
               "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
        proc = await asyncio.create_subprocess_exec(
            binary, "sandbox", "-C", str(scratch), *_profile(root, objects, scratch, git), "--", str(git),
            f"--git-dir={clean}", f"--work-tree={root}", "--no-pager", *command,
            "--", ":(top,glob)**", *excludes, cwd=scratch, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
        )
        finished = False
        try:
            async with asyncio.timeout(15):
                result = await _read_output(proc.stdout)
                status = await proc.wait()
                finished = True
                if status != 0:
                    raise StatusError("沙箱内无法读取 Git 状态，未回退至原仓配置。")
        finally:
            if not finished:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                with anyio.CancelScope(shield=True), suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), 2)
        check_scope()
    return result


async def inspect(key: str, mode: str, *, is_current=None) -> str:
    command = {
        "status": _STATUS,
        "staged_stat": ("diff", "--cached", "--stat", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all"),
        "unstaged_stat": ("diff", "--stat", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all"),
    }.get(mode)
    if command is None:
        raise StatusError("不支持的 Git 查看操作。")
    result = await _inspect(key, command, is_current=is_current)
    return "已追踪文件快照（不含未跟踪文件、私密路径和子模块）：\n" + (result.decode(errors="replace").strip() or "无改动。")


async def tracked_files(key: str, *, is_current) -> tuple[int, list[dict]]:
    from ..tools import danger

    result = await _inspect(key, (*_STATUS, "-z"), is_current=is_current)
    if not result:
        return 0, []
    rows = result.split(b"\0")
    if rows.pop() or any(len(row) < 4 or row[2:3] != b" " or not re.fullmatch(rb"[ MADTCU]{2}", row[:2]) for row in rows):
        raise StatusError("无法识别 Git 状态输出。")
    files = []
    for row in rows[:60]:
        path = danger.redact_secrets(row[3:].decode(errors="replace"))
        path = session_store._HANDOFF_CREDENTIAL_URL.sub("[已省略凭据地址]", path)
        path = session_store._HANDOFF_CREDENTIAL.sub("[已省略凭据]", path)
        files.append({"x": row[:2].decode("ascii"), "path": path})
    return len(rows), files
