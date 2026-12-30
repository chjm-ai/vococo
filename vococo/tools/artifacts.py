"""私有文件成果快照；与 HTML 预览共用文件读取及会话附件存储。"""
from __future__ import annotations

import asyncio
import errno
import io
import lzma
import os
import stat
import tarfile
import zipfile
import zlib
from pathlib import Path

from . import danger
from .file_snapshot import check_parts as _check_parts, read_regular

MAX_BYTES = 64 * 1024 * 1024
ARCHIVES = {".zip", ".pptx", ".docx", ".xlsx"}
KEY_CONTAINERS = {".key", ".pem", ".der", ".p12", ".pfx", ".p8", ".jks", ".keystore", ".kdbx"}


def _delivery_links(session_key: str) -> tuple[Path, ...]:
    from .. import config
    from ..core.execution import linked_file_roots

    safe = []
    for root in linked_file_roots(session_key):
        # 运行状态、Agent 配置及其他会话不能因一次关联授权变成下载源。
        if root.is_relative_to(config.DATA_DIR.resolve()) or Path.home().resolve().is_relative_to(root):
            continue
        try:
            _check_parts(root.parts[1:])
        except ValueError:
            continue
        safe.append(root)
    return tuple(safe)


def _repository_checkouts(session_key: str) -> tuple[Path, ...]:
    from ..core.business_repositories import copies_for_session
    from ..memory import agents

    owner = agents.agent_for_session(session_key)
    return tuple(binding.checkout for binding in copies_for_session(owner, session_key)) if owner else ()


def _inside_protected(path: Path, root: Path) -> bool:
    # macOS 默认卷不区分大小写；拒绝时覆盖别名，授权仍要求精确匹配。
    return Path(str(path).casefold()).is_relative_to(Path(str(root).casefold()))


def _checked_root(root: Path, reserved: Path | None = None) -> Path:
    parts = root.parts[1:]
    if reserved is not None:
        index = len(reserved.parts) - 2
        parts = (*parts[:index], *parts[index + 1:])
    _check_parts(parts)
    return root


def _worktree_root(candidate: Path, session_key: str) -> Path | None:
    from .. import config
    from ..memory import session_store

    bound = session_store.get_worktree(session_key)
    current = Path(bound) if bound else None
    runtime = config.DATA_DIR.resolve()
    in_runtime = _inside_protected(candidate, runtime)
    if any(_inside_protected(candidate, Path(path))
           for path in session_store.all_worktree_paths(excluding_session=session_key)):
        raise ValueError("不允许交付其他会话的工作树文件。")
    if current and candidate.is_relative_to(current):
        if not in_runtime or current.is_relative_to(runtime / "worktrees"):
            # 旧版 SDK 工作树只豁免已登记根路径上的 .claude 这一段。
            legacy = next((p for p in current.parents if p.name == "worktrees" and p.parent.name == ".claude"), None)
            return _checked_root(current, legacy.parent if legacy else None)
    if in_runtime:
        raise ValueError("不允许交付运行数据或其他会话的工作树文件。")
    return None


def _managed_root(candidate: Path, session_key: str) -> Path | None:
    from ..core import workspace_volume
    from ..core.worktree import conversation_workspace_path

    for base in workspace_volume.roots():
        conversations = base / '.conversations'
        if _inside_protected(candidate, conversations):
            workspace = conversation_workspace_path(session_key)
            if candidate.is_relative_to(workspace):
                return _checked_root(workspace, conversations)
            raise ValueError("不允许交付其他会话的工作目录文件。")
        repositories = base / '.repositories'
        if _inside_protected(candidate, repositories):
            for checkout in _repository_checkouts(session_key):
                if candidate.is_relative_to(checkout):
                    return _checked_root(checkout, repositories)
            raise ValueError("不允许交付未授权的仓库副本文件。")
    return _worktree_root(candidate, session_key)


def _source_root(candidate: Path, session_key: str, cwd: str) -> Path | None:
    from ..core.execution import policy_for_session
    from ..core.permissions import is_full

    root = _managed_root(candidate, session_key)
    if root is not None:
        return root
    _check_parts(candidate.parts[1:])
    if is_full(session_key):
        # 普通文件不检查无关的 cwd、成果目录或关联目录。
        return candidate.parent
    policy = policy_for_session(session_key, cwd)
    roots = (policy.workspace, policy.output_dir) if policy else (Path(cwd),)
    if policy and policy.source_dir in getattr(policy, "writable_roots", ()):
        roots = (*roots, policy.source_dir)
    home = Path.home().resolve()
    return next((root for root in (*roots, *_delivery_links(session_key))
                 if not home.is_relative_to(root) and candidate.is_relative_to(root)), None)


def _directory_rules(root: Path, session_key: str):
    from .. import config
    from ..core.repository_cleanup import retained_copy_paths
    from ..core.worktree import _wt_base, conversation_workspace_path
    from ..memory import session_store

    from ..core import workspace_volume

    bound = session_store.get_worktree(session_key)
    owns_tree = bound is not None and root == Path(bound)
    runtime = config.DATA_DIR.resolve()
    for base in workspace_volume.roots():
        conversations = base / '.conversations'
        repositories = base / '.repositories'
        yield conversations, root.parent == conversations and root == conversation_workspace_path(session_key)
        yield repositories, root.is_relative_to(repositories)  # 已由 _managed_root 校验归属。
    yield runtime, owns_tree and root.is_relative_to(runtime / "worktrees")
    for project in session_store.list_projects(include_hidden=True):
        base = _wt_base(project["path"])
        yield base, owns_tree and root.is_relative_to(base)
    for path in session_store.all_worktree_paths(excluding_session=session_key):
        yield Path(path), False
    # 先查现有绑定，再读删除前落盘的保留记录，避免会话在两次读取之间被删除。
    for path in retained_copy_paths():
        yield path, False


def _directory_guard(root: Path, session_key: str, extra_rules=()):
    rules: dict[tuple[int, int], Path | None] = {}
    for path, allowed in (*_directory_rules(root, session_key), *extra_rules):
        try:
            info = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        identity = (info.st_dev, info.st_ino)
        permitted = path if allowed else None
        if rules.setdefault(identity, permitted) != permitted:
            rules[identity] = None

    def check(path: Path, fd: int) -> None:
        # 按实际打开的目录身份检查，路径的 Unicode、大小写或挂载别名不扩大授权。
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        if identity in rules and rules[identity] != path:
            raise ValueError("不允许交付其他会话的私有目录或运行数据文件。")

    return check


def protected_source_guard(candidate: Path, session_key: str):
    """公开发布另有快照审批，此处只校验运行目录与会话归属。"""
    from .. import config

    managed = _managed_root(candidate, session_key)
    workspace = Path(danger.current_cwd() or '/')
    roots = tuple(config.AGENT_WORKSPACES_DIR.resolve() / name for name in ('agy-handoff', 'agy-native'))
    extra = []
    for root in roots:
        owns_workspace = workspace.parent == root and candidate.is_relative_to(workspace)
        if _inside_protected(candidate, root) and not owns_workspace:
            raise ValueError('不允许发布其他会话的私有工作目录。')
        extra.append((root, owns_workspace))
        if owns_workspace:
            extra.extend((workspace / name, False) for name in ('context', '.agents', '.antigravity', '.claude'))
    return _directory_guard(managed if managed is not None else candidate.parent, session_key, extra)


def _read_source(root: Path, parts: tuple[str, ...], session_key: str) -> bytes:
    try:
        return read_regular(root, parts, MAX_BYTES, check_directory=_directory_guard(root, session_key))
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ValueError("不接受软链或无效目录。") from exc
        raise OSError(f"无法读取本地文件：{exc.strerror or exc}") from exc


def _check_key_container(filename: str) -> None:
    if Path(filename).suffix.lower() in KEY_CONTAINERS:
        raise ValueError("不接受可能包含私钥的密钥容器。")


def _looks_der(data: bytes) -> bool:
    if len(data) < 2 or data[0] != 0x30:
        return False
    size = data[1]
    if size < 128:
        return size + 2 == len(data)
    width = size & 0x7f
    if not 1 <= width <= 4 or len(data) < 2 + width:
        return False
    return int.from_bytes(data[2:2 + width], "big") + 2 + width == len(data)


def _check_secrets(data: bytes) -> None:
    # 无法安全区分 DER 私钥和证书，也不能可靠扫描数据库内的敏感字段。
    if _looks_der(data) or data.startswith(b"SQLite format 3\x00"):
        raise ValueError("不接受可能含凭据的 DER 容器或数据库。")
    texts = [data.decode("utf-8", errors="ignore")]
    if data.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in data[:4096]:
        texts.extend(data.decode(encoding, errors="ignore") for encoding in ("utf-16-le", "utf-16-be"))
    for text in texts:
        if danger.redact_secrets(text) != text or "-----BEGIN " in text and "PRIVATE KEY-----" in text:
            raise ValueError("成果含疑似密钥，拒绝交付。")


def _is_zip(data: bytes) -> bool:
    return zipfile.is_zipfile(io.BytesIO(data))


def _is_tar(data: bytes) -> bool:
    if len(data) < 512:
        return False
    try:
        tarfile.TarInfo.frombuf(data[:512], "utf-8", "surrogateescape")
        return True
    except tarfile.HeaderError:
        return False


def _check_unsupported_archive(filename: str, data: bytes) -> None:
    suffixes = {".gz", ".bz2", ".xz", ".7z", ".rar", ".zst", ".tar", ".tgz", ".lz4"}
    signatures = (b"\x1f\x8b", b"BZh", b"\xfd7zXZ\x00", b"7z\xbc\xaf\x27\x1c",
                  b"Rar!\x1a\x07", b"\x28\xb5\x2f\xfd", b"\x04\x22\x4d\x18", b"\x02\x21\x4c\x18")
    lz4_skippable = len(data) >= 4 and 0x184D2A50 <= int.from_bytes(data[:4], "little") <= 0x184D2A5F
    if Path(filename).suffix.lower() in suffixes or data.startswith(signatures) or lz4_skippable or _is_tar(data):
        raise ValueError("此压缩格式暂无法安全检查，请使用 ZIP。")


def _archive_parts(entry: zipfile.ZipInfo) -> None:
    parts = Path(entry.filename).parts
    # OOXML 的标准关系文件 _rels/.rels 不是隐藏凭据；其他隐藏项仍拒绝。
    checked = (*parts[:-1], "relationships.rels") if parts and parts[-1] == ".rels" else parts
    _check_parts(checked)
    if not entry.is_dir():
        _check_key_container(entry.filename)
    if entry.filename.startswith("/") or ".." in parts or "\\" in entry.filename:
        raise ValueError("压缩包含越界路径。")
    if stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1:
        raise ValueError("不接受软链或加密压缩包。")


def _check_archive(data: bytes, depth: int = 0, budget: list[int] | None = None) -> None:
    budget = budget if budget is not None else [0, 0]
    if depth > 2:
        raise ValueError("压缩嵌套过深，无法安全检查。")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            budget[0] += len(entries)
            budget[1] += sum(e.file_size for e in entries)
            if budget[0] > 5000 or budget[1] > MAX_BYTES * 2:
                raise ValueError("压缩内容过大，无法安全检查。")
            for entry in entries:
                _archive_parts(entry)
                if entry.is_dir():
                    continue
                payload = archive.read(entry)
                _check_secrets(payload)
                _check_unsupported_archive(entry.filename, payload)
                # PPT 图表嵌入 XLSX 是正常成果，同样递归检查并共用解压预算。
                if _is_zip(payload) or payload.startswith(b"PK\x03\x04"):
                    _check_archive(payload, depth + 1, budget)
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, zlib.error, lzma.LZMAError, EOFError) as exc:
        raise ValueError("压缩包无法安全检查。") from exc


def _snapshot(path: str, session_key: str, cwd: str) -> tuple[str, bytes]:
    if not isinstance(path, str) or not path.strip() or "://" in path or "\x00" in path or "\\" in path:
        raise ValueError("path 必须是本地成果文件路径。")
    candidate = Path(path).expanduser()
    candidate = candidate if candidate.is_absolute() else Path(cwd).absolute() / candidate
    if candidate.anchor == "//":  # POSIX 可把双斜线作为独立锚点，目录检查与实际打开必须一致。
        candidate = Path("/", *candidate.parts[1:])
    if ".." in candidate.parts:
        raise ValueError("文件保护：不接受目录逃逸。")
    try:
        root = _source_root(candidate, session_key, cwd)
        if root is not None:
            parts = candidate.relative_to(root).parts
            if not parts:
                raise ValueError("请选择文件，不能交付目录本身。")
            _check_parts(parts)
            _check_key_container(candidate.name)
            data = _read_source(root, parts, session_key)
            _check_secrets(data)
            _check_unsupported_archive(candidate.name, data)
            if candidate.suffix.lower() in ARCHIVES or data.startswith(b"PK\x03\x04") or _is_zip(data):
                _check_archive(data)
            return candidate.name, data
    except ValueError as exc:
        raise ValueError(f"文件保护：{exc}") from exc
    raise ValueError("目录未授权：标准权限只允许交付本会话工作目录、正式成果目录或已授权目录内的文件。")


async def snapshot(path: str, session_key: str) -> tuple[str, bytes]:
    cwd = danger.current_cwd()
    if not cwd:
        raise ValueError("当前会话没有工作目录，无法安全交付。")
    return await asyncio.to_thread(_snapshot, path, session_key, cwd)
