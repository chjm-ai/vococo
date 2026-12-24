"""远程 MCP 的 Markdown 文件边界；不依赖 Obsidian 插件。"""
from __future__ import annotations

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import stat
import sys
import unicodedata
import uuid
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

MAX_NOTE_BYTES = 512 * 1024
MAX_PATH = 1024
MAX_DEPTH = 32
SCAN_BATCH = 500
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_DATALESS = getattr(stat, "UF_DATALESS", 0x40000000)
# 该库中的 AI_Brain 是服务指令和记忆来源，不是远程 MCP 可读写的业务笔记。
_PROTECTED = "ai_brain"
_LIBC = ctypes.CDLL(None, use_errno=True) if sys.platform == "darwin" else None
_RENAME_SWAP, _RENAME_EXCL = 2, 4
_COPYFILE_ACL_AND_XATTR = (1 << 0) | (1 << 2)
_ACL_TYPE_EXTENDED = 0x100
if _LIBC is not None:
    _LIBC.acl_get_fd_np.restype = ctypes.c_void_p
    _LIBC.acl_free.argtypes = [ctypes.c_void_p]


class VaultError(Exception):
    def __init__(self, code: str, **details):
        super().__init__(code)
        self.result = {"ok": False, "error": code, **details}


def _allowed(part: str) -> bool:
    normalized = unicodedata.normalize("NFKC", part).casefold()
    return (bool(part.strip()) and not normalized.startswith(".") and normalized != _PROTECTED
            and not any(c in "/\\:" or unicodedata.category(c) in {"Cc", "Cs"} for c in part))


def _parts(path: str, *, directory: bool = False) -> tuple[str, ...]:
    if directory and path == ".":
        return ()
    parts = tuple(path.split("/"))
    if (len(path) > MAX_PATH or len(parts) > MAX_DEPTH
            or not all(_allowed(p) and len(p.encode("utf-8")) <= 255 for p in parts)):
        raise VaultError("path_not_allowed")
    if not directory and not parts[-1].casefold().endswith(".md"):
        raise VaultError("markdown_only")
    return parts


@contextmanager
def _opened(path, flags: int, *, parent: int | None = None, mode: int = 0o600):
    fd = os.open(path, flags, mode, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _identity(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def _stamp(st: os.stat_result) -> tuple:
    return _identity(st), st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_nlink


def _entry(parent: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


def _dataless(st: os.stat_result) -> bool:
    return bool(getattr(st, "st_flags", 0) & _DATALESS)


def _note_stat(parent: int, name: str) -> os.stat_result:
    try:
        st = _entry(parent, name)
    except FileNotFoundError:
        with suppress(FileNotFoundError):
            _entry(parent, f".{name}.icloud")
            raise VaultError("not_downloaded")
        raise
    if _dataless(st):
        raise VaultError("not_downloaded")
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_dev != os.fstat(parent).st_dev:
        raise VaultError("path_not_allowed")
    if st.st_size > MAX_NOTE_BYTES:
        raise VaultError("note_too_large")
    return st


def _read_note(parent: int, name: str) -> tuple[bytes, os.stat_result]:
    before = _note_stat(parent, name)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
        if _stamp(os.fstat(stream.fileno())) != _stamp(before):
            raise VaultError("version_conflict")
        data = stream.read(MAX_NOTE_BYTES + 1)
        if _stamp(os.fstat(stream.fileno())) != _stamp(before):
            raise VaultError("version_conflict")
    if len(data) > MAX_NOTE_BYTES:
        raise VaultError("note_too_large")
    data.decode("utf-8")
    return data, before


def _version(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _write_new(parent: int, name: str, data: bytes, *, metadata_from: int | None = None) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(name, flags, 0o600, dir_fd=parent), "wb") as stream:
        stream.write(data)
        stream.flush()
        if metadata_from is not None:
            fd = stream.fileno()
            source = os.fstat(metadata_from)
            if source.st_gid != os.fstat(fd).st_gid:
                os.fchown(fd, -1, source.st_gid)
            if _LIBC.fcopyfile(metadata_from, fd, ctypes.c_void_p(), _COPYFILE_ACL_AND_XATTR):
                raise OSError(ctypes.get_errno(), "copy note metadata")
            os.fchmod(fd, source.st_mode & 0o777)
        os.fsync(stream.fileno())


def _absent(parent: int, name: str) -> None:
    try:
        _note_stat(parent, name)
    except FileNotFoundError:
        return
    raise VaultError("already_exists")


def _rename(parent: int, source: str, target: str, flags: int, *, destination: int | None = None) -> None:
    dest = parent if destination is None else destination
    if _LIBC.renameatx_np(parent, os.fsencode(source), dest, os.fsencode(target), flags):
        raise OSError(ctypes.get_errno(), "rename note")


def _stage_replacement(parent, name, temp, data, before):
    if before is None:
        _write_new(parent, temp, data)
        return
    with _opened(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, parent=parent) as source:
        if _stamp(os.fstat(source)) != _stamp(before):
            raise VaultError("version_conflict")
        if before.st_uid != os.geteuid() or before.st_flags:
            raise VaultError("unsupported_note_metadata")
        _write_new(parent, temp, data, metadata_from=source)


def _archive_displaced(parent, saved, state, receipt) -> dict:
    # 外部编辑器仍可能持有旧 inode 的可写句柄，不能把实际移出的文件直接删掉。
    archive = f"{receipt}.displaced"
    try:
        _rename(parent, saved, archive, _RENAME_EXCL, destination=state)
    except OSError:
        # 跨卷或 Provider 禁止移动时，原 inode 依然留在笔记旁的隐藏文件中。
        return {"recovery_file": saved, "recovery_directory": "same_as_note"}
    os.fsync(state)
    return {"recovery_file": archive, "recovery_directory": "private_state"}


def _finish_displacement(parent, name, saved, before, state, receipt, *, deleting):
    moved = _entry(parent, saved)
    unchanged = (_identity(moved), moved.st_mtime_ns, moved.st_size, moved.st_nlink) == (
        _identity(before), before.st_mtime_ns, before.st_size, 1)
    if not unchanged and deleting:
        try:
            _rename(parent, saved, name, _RENAME_EXCL)
        except OSError:
            pass
        else:
            os.fsync(parent)
            raise VaultError("version_conflict")
    recovery = _archive_displaced(parent, saved, state, receipt)
    if not unchanged:
        raise VaultError("concurrent_change_preserved", **recovery)
    return recovery


def _commit(parent, name, data, before, state, receipt) -> dict:
    temp = f".vococo-{receipt}.tmp"
    displaced, recovery = False, {}
    try:
        if data is not None:
            _stage_replacement(parent, name, temp, data, before)
        if before is None:
            _absent(parent, name)
            _rename(parent, temp, name, _RENAME_EXCL)
        elif _stamp(_note_stat(parent, name)) != _stamp(before):
            raise VaultError("version_conflict")
        else:
            if data is None:
                _rename(parent, name, temp, _RENAME_EXCL)
            else:
                _rename(parent, temp, name, _RENAME_SWAP)
            displaced = True
            os.fsync(parent)
            recovery = _finish_displacement(parent, name, temp, before, state, receipt, deleting=data is None)
        os.fsync(parent)
        return recovery
    finally:
        if not displaced and data is not None:
            with suppress(FileNotFoundError):
                os.unlink(temp, dir_fd=parent)


def _audit(state: int, record: dict) -> None:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open("audit.jsonl", flags, 0o600, dir_fd=state), "ab") as log:
        _require_private(log.fileno(), regular=True)
        record = {"time": datetime.now(timezone.utc).isoformat(), **record}
        log.write((json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
        log.flush()
        os.fsync(log.fileno())


def _require_private(fd: int, *, regular: bool = False) -> None:
    st = os.fstat(fd)
    if (st.st_uid != os.geteuid() or st.st_mode & 0o077
            or (regular and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1))):
        raise VaultError("state_not_private")
    acl = _LIBC.acl_get_fd_np(fd, _ACL_TYPE_EXTENDED)
    if acl:
        _LIBC.acl_free(acl)
        raise VaultError("state_not_private")
    if ctypes.get_errno() not in (errno.ENOENT, getattr(errno, "ENOATTR", errno.ENOENT)):
        raise VaultError("state_not_private")


def _safe_dir(parent: int, name: str) -> os.stat_result:
    st = _entry(parent, name)
    if _dataless(st) or not stat.S_ISDIR(st.st_mode) or st.st_dev != os.fstat(parent).st_dev:
        raise VaultError("path_not_allowed")
    return st


@contextmanager
def _descend(parent: int, parts: tuple[str, ...], *, create: bool = False):
    if not parts:
        yield parent
        return
    name, *rest = parts
    try:
        before = _safe_dir(parent, name)
    except FileNotFoundError:
        if not create:
            raise
        os.mkdir(name, 0o700, dir_fd=parent)
        os.fsync(parent)
        before = _safe_dir(parent, name)
    with _opened(name, _DIRECTORY, parent=parent) as child:
        if _identity(os.fstat(child)) != _identity(before):
            raise VaultError("path_not_allowed")
        # 防止文件系统把规范化后的其他拼法解析为内部记忆目录。
        with suppress(FileNotFoundError):
            if _identity(_entry(parent, "AI_Brain")) == _identity(before):
                raise VaultError("path_not_allowed")
        with _descend(child, tuple(rest), create=create) as destination:
            yield destination


def _entries(parent: int):
    for name in sorted(os.listdir(parent)):
        if not _allowed(name):
            continue
        try:
            st = _entry(parent, name)
        except FileNotFoundError:
            continue
        if _dataless(st) or st.st_dev != os.fstat(parent).st_dev:
            continue
        if stat.S_ISDIR(st.st_mode):
            yield name, "directory", st
        elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and name.casefold().endswith(".md"):
            yield name, "note", st


def _path_error(exc: OSError) -> str:
    return {errno.ENOENT: "not_found", errno.EEXIST: "already_exists", errno.ELOOP: "path_not_allowed",
            errno.ENOTDIR: "path_not_allowed", errno.ENAMETOOLONG: "path_not_allowed",
            errno.EACCES: "permission_denied", errno.EPERM: "permission_denied"}.get(exc.errno, "io_error")


def _check_roots(root: Path, state: Path) -> None:
    if not all(path.is_absolute() and path == path.resolve(strict=True) for path in (root, state)):
        raise ValueError
    if not all(_allowed(part) for part in root.parts[1:]):
        raise ValueError
    home = _identity(Path.home().stat())
    root_ids = [_identity(path.stat()) for path in (root, *root.parents)]
    state_ids = [_identity(path.stat()) for path in (state, *state.parents)]
    # APFS 上同一目录可能有多种大小写或 Unicode 拼法，只比较路径字符串会漏掉嵌套关系。
    if len(root_ids) == 1 or root_ids[0] == home or root_ids[0] in state_ids or state_ids[0] in root_ids:
        raise ValueError


def _check_memory(root: Path, state: Path, brain: Path | None) -> None:
    if brain is None:
        return
    real = brain.resolve()
    with suppress(FileNotFoundError):
        ident = _identity(real.stat())
        if ident in {_identity(path.stat()) for path in (root, *root.parents, state, *state.parents)}:
            raise ValueError
    root_id, state_id = _identity(root.stat()), _identity(state.stat())
    descendants = []
    for path in (real, *real.parents):
        with suppress(FileNotFoundError):
            ident = _identity(path.stat())
            if ident == state_id:
                raise ValueError
            if ident == root_id:
                if not any(unicodedata.normalize("NFKC", item).casefold() == _PROTECTED for item in descendants):
                    raise ValueError
                break
        descendants.append(path.name)


class ObsidianVault:
    def __init__(self, root: str, state: str, brain: Path | None = None):
        if _LIBC is None:
            raise ValueError("Obsidian MCP 当前仅支持 macOS 文件操作")
        try:
            self.root, self.state, self.brain = Path(root), Path(state), brain
            _check_roots(self.root, self.state)
            _check_memory(self.root, self.state, self.brain)
            self.identities = {}
            for path in (self.root, self.state):
                with _opened(path, _DIRECTORY) as fd:
                    st = os.fstat(fd)
                    if path == self.state:
                        _require_private(fd)
                    self.identities[path] = _identity(st)
        except (OSError, ValueError, RuntimeError, VaultError):
            raise ValueError("Obsidian MCP 需配置实际库的绝对路径和库外私有状态目录（0700）") from None

    @contextmanager
    def _open(self, path: Path):
        with _opened(path, _DIRECTORY) as fd:
            if _identity(os.fstat(fd)) != self.identities[path]:
                raise VaultError("directory_changed")
            if path == self.state:
                _require_private(fd)
            yield fd

    def _guard_memory(self) -> None:
        try:
            _check_memory(self.root, self.state, self.brain)
        except (OSError, RuntimeError, ValueError):
            raise VaultError("unsafe_memory_location") from None

    def run(self, operation: str, path: str, **args) -> dict:
        try:
            self._guard_memory()
            parts = _parts(path, directory=operation in {"list_dir", "search"})
            with self._open(self.root) as root:
                if operation in {"list_dir", "search", "read"}:
                    result = getattr(self, f"_{operation}")(root, parts, **args)
                    self._guard_memory()
                else:
                    result = self._mutate(root, operation, parts, **args)
            return {"ok": True, "path": path, **result}
        except VaultError as exc:
            return exc.result
        except (UnicodeDecodeError, UnicodeEncodeError):
            return {"ok": False, "error": "not_utf8"}
        except OSError as exc:
            # 不把系统路径或文件内容写进 MCP 回执。
            return {"ok": False, "error": _path_error(exc)}

    def _list_dir(self, root, parts, offset, limit):
        with _descend(root, parts) as folder:
            entries = [{"name": name, "type": kind, "path": "/".join((*parts, name)), "size_bytes": st.st_size}
                       for name, kind, st in _entries(folder)]
        end = offset + limit
        return {"entries": entries[offset:end], "next_offset": end if end < len(entries) else None}

    def _read(self, root, parts, offset, length, expected_version):
        with _descend(root, parts[:-1]) as folder:
            data, _ = _read_note(folder, parts[-1])
        version = _version(data)
        if (offset or expected_version is not None) and expected_version != version:
            raise VaultError("version_conflict", current_version=version)
        text = data.decode("utf-8")
        end = offset + length
        return {"content": text[offset:end], "version": version,
                "next_offset": end if end < len(text) else None, "total_chars": len(text)}

    def _walk(self, folder, prefix, after):
        for name, kind, _ in _entries(folder):
            parts = (*prefix, name)
            if len("/".join(parts)) > MAX_PATH or len(parts) > MAX_DEPTH:
                continue
            if kind == "note" and parts > after:
                yield folder, parts
            if kind == "directory" and (parts > after or parts == after[:len(parts)]):
                try:
                    with _descend(folder, (name,)) as child:
                        yield from self._walk(child, parts, after)
                except (FileNotFoundError, PermissionError, VaultError):
                    continue

    def _search(self, root, parts, query, after, limit):
        cursor = _parts(after) if after else ()
        if cursor and cursor[:len(parts)] != parts:
            raise VaultError("invalid_cursor")
        matches, scanned, skipped = [], 0, 0
        query = query.casefold()
        with _descend(root, parts) as folder:
            for parent, candidate in self._walk(folder, parts, cursor):
                if scanned == SCAN_BATCH or len(matches) == limit:
                    return {"matches": matches, "next_after": "/".join(cursor), "skipped": skipped}
                cursor, scanned = candidate, scanned + 1
                try:
                    match = _match(parent, candidate, query)
                except (OSError, VaultError, UnicodeError):
                    skipped += 1
                    continue
                if match:
                    matches.append(match)
        return {"matches": matches, "next_after": None, "skipped": skipped}

    def _mutate(self, root, operation, parts, content=None, expected_version=None):
        data = content.encode("utf-8") if content is not None else None
        if data is not None and len(data) > MAX_NOTE_BYTES:
            raise VaultError("note_too_large")
        with self._open(self.state) as state:
            # 全库写入串行，避免 APFS 大小写/Unicode 别名映射到不同锁。
            try:
                fcntl.flock(state, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise VaultError("vault_busy") from None
            receipt = uuid.uuid4().hex
            record = {"operation": operation, "path": "/".join(parts), "receipt": receipt}
            _audit(state, {**record, "status": "requested"})
            try:
                self._guard_memory()
                with _descend(root, parts[:-1], create=operation == "create") as folder:
                    result = self._write(state, folder, parts[-1], operation, data, expected_version, receipt)
            except (OSError, VaultError, UnicodeError):
                with suppress(OSError, VaultError):
                    _audit(state, {**record, "status": "not_confirmed"})
                raise
            try:
                _audit(state, {**record, **result, "status": "complete"})
            except (OSError, VaultError):
                result["audit_warning"] = "completion_not_logged"
            return {**result, "receipt": receipt}

    def _write(self, state, folder, name, operation, data, expected, receipt):
        if operation == "create":
            _commit(folder, name, data, None, state, receipt)
            return {"version": _version(data)}
        old, before = _read_note(folder, name)
        current = _version(old)
        if expected != current:
            raise VaultError("version_conflict", current_version=current)
        if operation == "append":
            data = old + (b"\n" if old and not old.endswith(b"\n") else b"") + data
        if data == old:
            return {"version": current, "unchanged": True}
        if data is not None and len(data) > MAX_NOTE_BYTES:
            raise VaultError("note_too_large")
        backup = f"{receipt}.md"
        _write_new(state, backup, old)
        os.fsync(state)
        try:
            recovery = _commit(folder, name, data, before, state, receipt)
        except VaultError as exc:
            if exc.result.get("recovery_file"):
                exc.result.update(backup=backup, receipt=receipt)
            raise
        return {"previous_version": current, "backup": backup, **recovery,
                **({"deleted": True} if data is None else {"version": _version(data)})}


def _match(parent, parts, query):
    name = parts[-1]
    path = "/".join(parts)
    if query in name.casefold():
        return {"path": path, "line": None, "excerpt": name}
    data, _ = _read_note(parent, name)
    for index, line in enumerate(data.decode("utf-8").splitlines(), 1):
        pos = line.casefold().find(query)
        if pos >= 0:
            return {"path": path, "line": index, "excerpt": line[max(0, pos - 80):pos + 160]}
    return None
