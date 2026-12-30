"""可选的外置工作区。内置盘记录归属，绝不通过外盘上有什么文件来认领会话。"""
from __future__ import annotations

import fcntl
import json
import os
import plistlib
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from .. import config


class VolumeError(ValueError):
    pass


def local_root() -> Path:
    return config.AGENT_WORKSPACES_DIR.expanduser().resolve()


def _state() -> Path:
    return config.DATA_DIR.resolve() / 'workspace-volume'


def _present(path: Path) -> bool:
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


@dataclass(frozen=True)
class Volume:
    mount: Path
    uuid: str
    mode: str

    @property
    def root(self) -> Path:
        # 与已搬出的部分历史素材隔开，避免误认残缺的会话为完整工作区。
        return self.mount / 'VococoWork'

    def checked_device(self) -> int:
        try:
            if self.mount.resolve() != self.mount or not self.mount.is_mount():
                raise VolumeError('工作盘未挂载，请接回原盘或新建本机聊天。')
            device = self.mount.stat().st_dev
            _verify_mount(self)
            if (self.root.resolve() != self.root or not self.root.is_dir()
                    or self.root.stat().st_dev != device or not os.access(self.root, os.W_OK | os.X_OK)
                    or os.statvfs(self.root).f_flag & os.ST_RDONLY):
                raise VolumeError('外置工作区缺失、只读或指向其他位置。')
            return device
        except (OSError, RuntimeError, subprocess.SubprocessError, plistlib.InvalidFileException) as exc:
            raise VolumeError('外置工作区不可用，未切换目录。') from exc


def _verify_mount(volume: Volume) -> None:
    # 每次从文件系统读取实际卷 UUID。只缓存同一卷、同一设备的静态信息，不能只记 diskN。
    import ctypes
    import struct
    import sys

    if sys.platform != 'darwin':
        raise VolumeError('外置工作盘仅支持 macOS。')
    attrs = struct.pack('=HHIIIII', 5, 0, 0, 0x80040000, 0, 0, 0)  # ATTR_VOL_INFO | ATTR_VOL_UUID
    buf = ctypes.create_string_buffer(20)
    rc = ctypes.CDLL(None).getattrlist(os.fsencode(volume.mount), attrs, buf, len(buf), 0)
    if rc or str(UUID(bytes=buf.raw[4:])).upper() != volume.uuid:
        raise VolumeError('卷 UUID 不匹配，请接回原工作盘。')
    _check_format(volume, volume.mount.stat().st_dev)


@lru_cache(maxsize=4)
def _check_format(volume: Volume, device: int) -> None:
    result = subprocess.run(['/usr/sbin/diskutil', 'info', '-plist', str(volume.mount)],
                            capture_output=True, timeout=2, check=True)
    info = plistlib.loads(result.stdout)
    if (not isinstance(info, dict) or info.get('Internal') is not False
            or info.get('MountPoint') != str(volume.mount) or info.get('FilesystemType') != 'apfs'
            or info.get('Writable') is not True or info.get('VolumeUUID') != volume.uuid):
        raise VolumeError('外置工作盘身份或写入状态不符，已停止访问。')


def _anchor() -> Path:
    # 不随路由目录一起移动。切换分配模式也不能替换这个锁文件。
    return _state().with_suffix('.json')


def binding() -> Volume | None:
    state, path = _state(), _anchor()
    if not _present(state) and not _present(path):
        return None
    mode_file = state / 'mode'
    try:
        if (state.is_symlink() or path.is_symlink() or not path.is_file()
                or mode_file.is_symlink() or not mode_file.is_file()):
            raise ValueError
        raw = json.loads(path.read_text(encoding='utf-8'))
        mode = mode_file.read_text(encoding='utf-8').strip()
        mount = Path(raw['mount'])
        if (mount.parent != Path('/Volumes') or mount.name in ('.', '..')
                or str(mount) != raw['mount'] or mode not in ('off', 'conversations', 'all')
                or raw['state_inode'] != state.stat().st_ino):
            raise ValueError
        return Volume(mount, str(UUID(raw['uuid'])).upper(), mode)
    except (KeyError, OSError, ValueError, TypeError, AttributeError) as exc:
        raise VolumeError('外置工作盘配置不完整，不能推断会话归属。') from exc


def roots() -> tuple[Path, ...]:
    """权限判定始终保护两个命名空间，包括掉线和暂停新分配时。"""
    volume = binding()
    return (local_root(), volume.root) if volume else (local_root(),)


def is_external(path: Path) -> bool:
    volume = binding()
    return bool(volume and path.is_relative_to(volume.root))


def checkout_lock(checkout: Path) -> Path:
    base = repository_base(checkout)
    if base is None:
        raise VolumeError('副本不在受管目录内。')
    relative = checkout.parent.relative_to(base.parent)
    if directory(relative) != checkout.parent or checkout.parent.resolve() != checkout.parent:
        raise VolumeError('副本归属已变更。')
    if base.parent == local_root():
        checkout.parent.mkdir(parents=True, exist_ok=True)
        return checkout.parent / f'.{checkout.name}.lock'
    return _state() / f'{relative.name}-{checkout.name}.lock'


def repository_base(path: Path) -> Path | None:
    folded = Path(str(path).casefold())
    return next((root / '.repositories' for root in roots()
                 if folded.is_relative_to(Path(str(root / '.repositories').casefold()))), None)


def external_inventory(digest: str):
    volume = binding()
    if not volume:
        return
    prefix, suffix = '.repositories-', f'-{digest}.route'
    for marker in _state().glob(f'{prefix}*{suffix}'):
        agent = marker.name.removeprefix(prefix).removesuffix(suffix)
        relative = Path('.repositories') / agent / digest
        try:
            parent = directory(relative)
            paths = [p for p in parent.iterdir() if not p.is_symlink() and p.is_dir()]
            yield from paths
        except (VolumeError, OSError):
            # 无盘时只能根据内置盘记录保留整个会话，不能扫描同名卷。
            yield volume.root / relative


def _mkdir_on_disk(root: Path, relative: Path, device: int) -> int:
    # 不用 mkdir(parents=True)：拔盘时禁止在 /Volumes 下补建同名目录。
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(root, flags)
    try:
        for i, name in enumerate(relative.parts):
            if os.fstat(fd).st_dev != device:
                raise VolumeError('工作盘已切换。')
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                if i == len(relative.parts) - 1:
                    raise VolumeError('外盘已有未绑定的同名工作区，拒绝覆盖。') from None
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return os.fstat(fd).st_ino
    finally:
        os.close(fd)


def _bound_path(volume: Volume, relative: Path, marker: Path) -> Path:
    target = volume.root / relative
    if marker.is_symlink() or not marker.is_file():
        raise VolumeError('外置工作区绑定记录不符。')
    if _present(local_root() / relative):
        raise VolumeError('会话同时存在内外两份目录，需人工核对。')
    device = volume.checked_device()
    if target.resolve() != target or not target.is_dir() or target.stat().st_dev != device:
        raise VolumeError('原外置工作区缺失或已重定向，不新建空目录。')
    if marker.read_text(encoding='utf-8') != f'{volume.uuid}:{target.stat().st_ino}:{target}':
        raise VolumeError('工作区目录已被替换或绑定记录不符。')
    return target


def check_use(path: Path, key: str) -> None:
    """工具执行前复核受管目录；长会话不能只依赖启动时的盘符。"""
    from .repository_locks import session_digest

    volume = binding()
    if not volume or not Path(str(path).casefold()).is_relative_to(Path(str(volume.root).casefold())):
        return
    if not key or not path.is_relative_to(volume.root):
        raise VolumeError('无法确认工作盘路径归属。')
    parts = path.relative_to(volume.root).parts
    if parts[:1] == ('.conversations',):
        relative = Path('.conversations') / session_digest(key)
    elif parts[:1] == ('.repositories',) and len(parts) >= 3:
        relative = Path('.repositories') / parts[1] / session_digest(key)
    else:
        raise VolumeError('不能把工作盘根目录当作会话目录。')
    if not path.is_relative_to(directory(relative)):
        raise VolumeError('外置路径不属于本会话。')


def _allocate(volume: Volume, relative: Path, marker: Path) -> Path:
    local = local_root() / relative
    if _present(marker):
        return _bound_path(volume, relative, marker)
    if local.resolve() != local:
        raise VolumeError('本机工作区路径不能经过软链接。')
    if _present(local):
        return local
    chat = relative.parts[0] == '.conversations'
    if volume.mode == 'off' or (not chat and volume.mode != 'all'):
        return local
    try:
        device = volume.checked_device()
    except VolumeError:
        if not chat:
            raise
        # 只给从未绑定的新会话留出本机救援入口，重连后仍沿用内置目录。
        return local
    inode = _mkdir_on_disk(volume.root, relative, device)
    with marker.open('x', encoding='utf-8') as stream:
        stream.write(f'{volume.uuid}:{inode}:{volume.root / relative}')
        stream.flush()
        os.fsync(stream.fileno())
    return _bound_path(volume, relative, marker)


def directory(relative: Path, *, allocate: bool = False) -> Path:
    """只读查询不分配；首次分配由本机锁串行化，避免并发选择不同盘。"""
    parts = relative.parts
    if (relative.is_absolute() or '..' in parts or not parts
            or (parts[0], len(parts)) not in (('.conversations', 2), ('.repositories', 3))):
        raise VolumeError('非法工作区相对路径。')
    volume = binding()
    local = local_root() / relative
    if not volume:
        return local
    marker = _state() / ('-'.join(parts) + '.route')
    if not allocate and not _present(marker):
        return local
    with _anchor().open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if allocate else fcntl.LOCK_SH)
        current = binding()
        if not current or not os.path.samestat(os.fstat(lock.fileno()), _anchor().lstat()):
            raise VolumeError('等待期间工作盘绑定已更换。')
        if not allocate:
            return _bound_path(current, relative, marker)
        path = _allocate(current, relative, marker)
        if path == local:
            local.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path
