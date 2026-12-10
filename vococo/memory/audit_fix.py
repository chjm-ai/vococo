"""记忆体检的确定性修复；模型输出不进入这里。"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath

_LINK = re.compile(r"^(→[ \t]+)([\w./-]+\.md)(?=[ \t]|$)")


def _repair_target(source: str, link: str, paths: set[str]) -> str | None:
    parts = PurePosixPath(link).parts
    if link != "/".join(parts) or ".." in parts or len(parts) < 2:
        return None
    base = PurePosixPath() if parts[0] == "memory" else PurePosixPath(source).parent
    if str(base / link) in paths:
        return None
    # 仅纠正「重复当前目录名」这一种错误，不凭相似文件名猜目标。
    if parts[0] != base.name or str(base / "/".join(parts[1:])) not in paths:
        return None
    candidate = "/".join(parts[1:])
    # 索引协议把 memory/ 开头的链接解释为库根路径，不可改出这种歧义。
    if candidate.startswith("memory/") or sum(PurePosixPath(path).name.casefold() == parts[-1].casefold()
                                              for path in paths) != 1:
        return None
    return candidate


def _rewrite(raw: bytes, source: str, paths: set[str]) -> tuple[bytes, list[tuple[int, str]]]:
    lines = raw.decode("utf-8").splitlines(keepends=True)
    repairs = []
    # 含 HTML 块的索引只报告，避免修改示例、注释或由 HTML 隐藏的内容。
    if re.search(r"<[/!a-zA-Z]", raw.decode("utf-8")):
        return raw, []
    fence = None
    for number, line in enumerate(lines, 1):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            token, rest = marker.groups()
            if fence is None:
                fence = token
            elif token.startswith(fence) and not rest.strip():
                fence = None
            continue
        match = _LINK.match(line) if fence is None else None
        if not match or not (target := _repair_target(source, match[2], paths)):
            continue
        lines[number - 1] = line[:match.start(2)] + target + line[match.end(2):]
        repairs.append((number, target))
    return "".join(lines).encode("utf-8"), repairs


def _regular(root: Path, relpath: str):
    path = root / relpath
    info = path.lstat()
    if path.resolve(strict=True) != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"非独立普通文件：{relpath}")
    return path, info


def _write_temp(directory: Path, raw: bytes, *, mode: int = 0o600) -> Path:
    with tempfile.NamedTemporaryFile(dir=directory, prefix="memory-audit-", delete=False) as stream:
        path = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), mode)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return path


def _read_regular(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("索引在读取时已不是普通文件")
        raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError("索引在读取时已超过安全上限")
        return raw


def _identity(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _swap(left: Path, right: Path) -> None:
    # 交换而不是覆盖：无法要求 Obsidian/iCloud 遵守进程锁，必须保留下线的版本。
    libc = ctypes.CDLL(None, use_errno=True)
    name, cwd = ("renameatx_np", -2) if sys.platform == "darwin" else ("renameat2", -100)
    fn = getattr(libc, name, None)
    if fn is None:
        raise OSError("当前平台不支持保留两版的原子交换")
    fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    fn.restype = ctypes.c_int
    if fn(cwd, os.fsencode(left), cwd, os.fsencode(right), 2) != 0:
        raise OSError(ctypes.get_errno(), "原子交换失败；未覆盖索引")


def _install(path: Path, info, raw: bytes, updated: bytes, backup_dir: Path) -> None:
    temporary = _write_temp(path.parent, updated, mode=stat.S_IMODE(info.st_mode))
    swapped = False
    try:
        if _identity(path.lstat()) != _identity(info) or _read_regular(path) != raw:
            raise ValueError("提交前发现并发保存")
        _swap(temporary, path)
        swapped = True
        displaced = temporary.lstat()
        if not stat.S_ISREG(displaced.st_mode):
            if _read_regular(path) == updated:
                _swap(temporary, path)
            raise ValueError(f"遇到非普通文件并发替换，保留现场 {temporary.name}")
        previous = _read_regular(temporary)
        if (displaced.st_ino, displaced.st_dev) != (info.st_ino, info.st_dev) or previous != raw:
            # 并发版本先保留到私有区；若替换路径又被修改，不再继续写它。
            other = _write_temp(backup_dir, previous)
            if _read_regular(path) == updated:
                _swap(temporary, path)
            raise ValueError(f"遇到并发保存，保留并发版本 {other.name} 与现场 {temporary.name}")
        if _read_regular(path) != updated:
            raise ValueError(f"写后校验未通过，保留现场 {temporary.name}")
    except BaseException:
        if not swapped:
            temporary.unlink(missing_ok=True)
        raise
    temporary.unlink()


def _apply(root: Path, relpath: str, fingerprint: str, paths: set[str], backup_dir: Path) -> dict | None:
    path, info = _regular(root, relpath)
    raw = _read_regular(path)
    if hashlib.sha256(raw).hexdigest() != fingerprint:
        raise ValueError(f"扫描后文件有改动：{relpath}")
    updated, repairs = _rewrite(raw, relpath, paths)
    if not repairs:
        return None
    for _, target in repairs:
        base = PurePosixPath(relpath).parent
        if (root / base / base.name / target).exists():
            raise ValueError("旧链接仍可解析")
        _regular(root, str(base / target))
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if backup_dir.resolve(strict=True) != backup_dir or stat.S_IMODE(backup_dir.stat().st_mode) != 0o700:
        raise ValueError("自动修复备份目录不是受控私有目录")
    backup = _write_temp(backup_dir, raw)
    record = {"path": relpath, "lines": [line for line, _ in repairs], "backup": backup.name,
              "after": hashlib.sha256(updated).hexdigest()}
    journal = _write_temp(backup_dir, json.dumps(record, ensure_ascii=False).encode())
    receipt = backup.with_suffix(".receipt")
    os.replace(journal, receipt)
    _install(path, info, raw, updated, backup_dir)
    os.replace(receipt, backup.with_suffix(".verified"))
    return record


def recover_repairs(backup_dir: Path, fingerprints: dict, reported: set[str]) -> list[dict]:
    if not backup_dir.is_dir() or backup_dir.resolve(strict=True) != backup_dir:
        return []
    receipts = []
    for path in sorted([*backup_dir.glob("*.receipt"), *backup_dir.glob("*.verified")]):
        if path.stem in reported or path.is_symlink():
            continue
        record = json.loads(_read_regular(path))
        if record["backup"] == path.stem and (path.suffix == ".verified"
                                             or fingerprints.get(record["path"]) == record["after"]):
            receipts.append(record)
    return receipts


def repair_indexes(root: Path, documents: dict, fingerprints: dict, backup_dir: Path) -> tuple[list[dict], list[str]]:
    paths = set(documents)
    repaired, errors = [], []
    for source, text in documents.items():
        if PurePosixPath(source).name != "INDEX.md" or not _rewrite(text.encode("utf-8"), source, paths)[1]:
            continue
        try:
            if result := _apply(root, source, fingerprints[source], paths, backup_dir):
                repaired.append(result)
        except (OSError, ValueError) as error:
            errors.append(f"索引自动修复未确认：{source}（{error}）")
    return repaired, errors
