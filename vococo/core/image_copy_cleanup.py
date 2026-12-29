"""仅养护已收录作品的旧图片副本，不修改会话或作品库。"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

_DAY = 86400
_MARKER = "image-copy-cleanup.enabled"
_TRASH = "image-copy-trash"
# 只处理生图工具的落盘副本；ai_ 和数字前缀是聊天媒体，不纳入回收范围。
_COPY = re.compile(r"gen_\d{8}_\d{6}_[0-9a-f]{6}\.(?:png|jpg)")
_ORIGINAL = re.compile(r"([0-9a-f]{64})\.(?:png|jpg|jpeg|gif|webp)")
_BATCH = re.compile(r"(\d{10,12})-[a-z0-9_]{8}")


def _directory(path: Path) -> bool:
    if path.resolve() != path or path.is_symlink():
        raise ValueError("图片养护目录经过软链接")
    return path.is_dir()


def _regular(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 else None


def _select(path: Path, sql: str) -> list[tuple]:
    if not _regular(path):
        raise ValueError("缺少可核验的附件或作品库账本")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        return db.execute(sql).fetchall()


def _references(data: Path) -> set[str]:
    names = set()
    for (encoded,) in _select(data / "state.db", "SELECT images FROM turns WHERE images IS NOT NULL AND images != ''"):
        values = json.loads(encoded)
        if not isinstance(values, list) or any(not isinstance(name, str) for name in values):
            raise ValueError("图片引用记录无法核验")
        names.update(values)
    return names


def _originals(data: Path) -> dict[int, dict[str, Path]]:
    folder = data / "library" / "images"
    if not _directory(folder):
        raise ValueError("缺少作品库图片目录")
    by_size = defaultdict(dict)
    sql = "SELECT DISTINCT storage_key FROM library_items WHERE kind='image' AND inactive=0"
    for (key,) in _select(data / "library.db", sql):
        if not isinstance(key, str) or not (match := _ORIGINAL.fullmatch(key)):
            continue
        path = folder / key
        if info := _regular(path):
            by_size[info.st_size][match[1]] = path
    return by_size


def _unchanged(actual: os.stat_result | None, expected: os.stat_result) -> bool:
    if actual is None or not os.path.samestat(actual, expected):
        return False
    return (actual.st_mode, actual.st_nlink, actual.st_size, actual.st_mtime_ns, actual.st_ctime_ns) == (
        expected.st_mode, expected.st_nlink, expected.st_size, expected.st_mtime_ns, expected.st_ctime_ns)


def _digest(path: Path, expected: os.stat_result) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not _unchanged(os.fstat(fd), expected):
            raise ValueError("图片在核验期间改变")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if not _unchanged(os.fstat(fd), expected):
            raise ValueError("图片在核验期间改变")
    return digest


def _duplicate(path: Path, info: os.stat_result, originals: dict) -> bool:
    if not (same_size := originals.get(info.st_size)):
        return False
    digest = _digest(path, info)
    original = same_size.get(digest)
    if original is None or not (source := _regular(original)):
        return False
    return (not os.path.samestat(source, info) and _digest(original, source) == digest
            and _unchanged(_regular(original), source) and _unchanged(_regular(path), info))


def _quarantine(path: Path, trash: Path, now: float) -> None:
    # 独占目录中原子改名；不会覆盖同名备份，进程中断也不会丢掉两边的文件。
    batch = Path(tempfile.mkdtemp(dir=trash, prefix=f"{math.ceil(now)}-"))
    path.rename(batch / path.name)


def _move_candidates(images: Path, trash: Path, refs: set, originals: dict, now: float, apply: bool, result: dict) -> None:
    for path in images.iterdir():
        if not _COPY.fullmatch(path.name) or path.name in refs:
            continue
        try:
            info = _regular(path)
            if not info or now - info.st_mtime < 30 * _DAY or not _duplicate(path, info, originals):
                continue
            if apply:
                _quarantine(path, trash, now)
            result["quarantined"] += 1
            result["quarantined_bytes"] += info.st_blocks * 512
        except (OSError, ValueError):
            result["errors"] += 1


def _purge(trash: Path, refs: set, originals: dict, now: float, apply: bool, result: dict) -> None:
    for batch in trash.iterdir():
        match = _BATCH.fullmatch(batch.name)
        if not match or now - int(match[1]) < 14 * _DAY:
            continue
        try:
            if not _directory(batch):
                continue
            files = list(batch.iterdir())
            if len(files) != 1 or not _COPY.fullmatch(files[0].name):
                continue
            path = files[0]
            info = _regular(path)
            if not info or path.name in refs or not _duplicate(path, info, originals):
                result["errors"] += 1  # 原件或引用状态改变时，回收区中的副本继续保留。
                continue
            if apply:
                path.unlink()
            result["purged"] += 1
            result["purged_bytes"] += info.st_blocks * 512
            if apply:
                batch.rmdir()
        except (OSError, ValueError):
            result["errors"] += 1


def _scan(data: Path, trash: Path, now: float, apply: bool, result: dict) -> None:
    images = data / "images"
    have_images, have_trash = _directory(images), _directory(trash)
    if not have_images and not have_trash:
        return
    refs, originals = _references(data), _originals(data)
    if have_trash:
        _purge(trash, refs, originals, now, apply, result)
    if have_images:
        _move_candidates(images, trash, refs, originals, now, apply, result)


@contextmanager
def _locked(trash: Path):
    fd = os.open(trash, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def wait_until_stopped(data: Path) -> None:
    if not _directory(data) or enabled(data):
        raise ValueError("请先移开启用文件，再等待进行中的养护结束")
    trash = data / _TRASH
    if _directory(trash):
        with _locked(trash):
            if enabled(data):
                raise ValueError("等待期间重新启用了图片副本养护")


def sweep(data: Path, *, now: float | None = None, apply: bool = False) -> dict:
    """预览不写盘；实际运行须经实例开关启用，且与其他养护进程互斥。"""
    result = dict.fromkeys(("quarantined", "quarantined_bytes", "purged", "purged_bytes", "errors"), 0)
    now = time.time() if now is None else now
    if not _directory(data):
        raise ValueError("图片养护数据目录不存在")
    trash = data / _TRASH
    if not apply:
        _scan(data, trash, now, False, result)
    elif enabled(data):
        if not _directory(trash):
            trash.mkdir(mode=0o700, exist_ok=True)
        with _locked(trash):
            if enabled(data):
                _scan(data, trash, now, True, result)
    return result


def enabled(data: Path) -> bool:
    return _regular(data / _MARKER) is not None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--apply", action="store_true", help="实例已启用时实际执行；默认仅预览")
    modes.add_argument("--wait-stopped", action="store_true", help="暂停后等待正在运行的养护完成")
    args = parser.parse_args()
    data = args.data.absolute()
    if args.wait_stopped:
        wait_until_stopped(data)
        print("图片副本养护已暂停，无运行中的清理")
        return 0
    if args.apply and not enabled(data):
        parser.error("当前实例未启用图片副本养护")
    result = sweep(data, apply=args.apply)
    print(json.dumps(result))
    return int(result["errors"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
