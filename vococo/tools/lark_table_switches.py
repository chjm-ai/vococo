"""运行时启停已审核的多维表格只读操作，不从配置接收命令或参数。"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from .. import config

_MAX_BYTES = 4096
_last_valid: dict[Path, frozenset[str]] = {}


def _read(path: Path, allowed: frozenset[str]) -> frozenset[str]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
            raise ValueError("扩展清单必须是小型普通文件。")
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("扩展清单过大。")
    names = json.loads(raw.decode("utf-8"))
    if (not isinstance(names, list) or len(names) > len(allowed)
            or any(not isinstance(name, str) or name not in allowed for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("扩展清单只接受不重复的已审核操作名。")
    return frozenset(names)


def enabled(allowed: frozenset[str]) -> tuple[frozenset[str], str]:
    path = config.DATA_DIR / config.LARK_TABLE_EXTENSIONS_FILE
    try:
        names = _read(path, allowed)
    except FileNotFoundError:
        _last_valid.pop(path, None)
        return frozenset(), "default"
    except (OSError, ValueError, RecursionError):
        if path in _last_valid:
            return _last_valid[path], "invalid_using_previous"
        return frozenset(), "invalid_using_defaults"
    _last_valid[path] = names
    return names, "active"
