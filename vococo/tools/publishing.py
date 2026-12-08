"""受控网站发布：激活和 HTTP 验活分开，不接受 shell 或远端地址。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
import fcntl
from html.parser import HTMLParser
import os
import hashlib
import json
import re
import shutil
import stat
import tempfile
import uuid
from pathlib import Path

from .. import config
from ..deployment_settings import kimmy_target, require_target_binding, target_fingerprint
from . import danger
from .file_snapshot import check_parts, open_directory, read_regular

_LOCKS: dict[str, asyncio.Lock] = {}


class ActivationNotStartedError(ValueError):
    """已确认失败发生在触碰在线站点之前，可以恢复原可信状态。"""


class ActivationNotStartedCancelledError(asyncio.CancelledError):
    """取消仍需向上传播，只额外标记尚未触碰在线站点。"""


class EntryChangedError(ValueError):
    """审批快照已失效且尚未修改线上站点；可以另起一次审批。"""


def _private_path(name: str) -> Path:
    path = config.DATA_DIR / name
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("发布状态或备份路径不能包含软链接")
    if path.resolve().is_relative_to(config.PUBLISHED_DIR.resolve()):
        raise ValueError("发布状态及备份必须位于公开目录之外")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


@contextmanager
def publication_guard(source_key: str):
    match = re.fullmatch(r'publish:(local|kimmy):([a-z0-9]+(?:-[a-z0-9]+)*)', source_key)
    if not match:
        raise ValueError('仅支持受控站点的封面写入锁')
    _state_path(match[1], match[2])
    path = _private_path('publish_locks') / f'{match[1]}-{match[2]}.lock'
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


@asynccontextmanager
async def _site_lock(target: str, slug: str):
    async with _LOCKS.setdefault(f"{target}:{slug}", asyncio.Lock()):
        path = _private_path('publish_locks') / f'{target}-{slug}.lock'
        descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            yield
        finally:
            os.close(descriptor)


def _state_path(target: str, slug: str) -> Path:
    if target not in {"local", "kimmy"} or not isinstance(slug, str) or len(slug) > 64 or not _SLUG.fullmatch(slug):
        raise ValueError("下线目标或 slug 无效，仅支持 local/kimmy 和安全站点名")
    path = _private_path("publish_states") / f"{target}-{slug}.json"
    if path.is_symlink():
        raise ValueError("发布状态不能是软链接")
    return path


def publication_state(source_key: str) -> dict | None:
    match = re.fullmatch(r"publish:(local|kimmy):([a-z0-9]+(?:-[a-z0-9]+)*)", source_key)
    if not match:
        return None
    path = _state_path(match[1], match[2])
    state = json.loads(path.read_text()) if path.exists() else None
    if state and state.get('status') == 'prepared' and match[1] == 'local':
        destination = config.PUBLISHED_DIR / match[2]
        backup = Path(state['backup_path'])
        record = config.DATA_DIR / 'publish_manifests' / f'{match[2]}.json'
        if (not destination.exists() and not destination.is_symlink() and backup.is_dir()
                and not backup.is_symlink() and backup.parent == _private_path('publish_backups')
                and not record.is_symlink() and record.is_file()
                and _manifest(backup) == json.loads(record.read_text())):
            return {**state, 'status': 'inactive'}
        return state.get('previous')
    return state


def _write_state(target: str, slug: str, state: dict) -> None:
    path = _state_path(target, slug)
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _offline_local(slug: str, previous: dict | None) -> dict:
    root = config.PUBLISHED_DIR
    if any(part.is_symlink() for part in (root, *root.parents)):
        raise ValueError("公开目录不能包含软链接")
    destination = root / slug
    record = config.DATA_DIR / "publish_manifests" / f"{slug}.json"
    if record.is_symlink():
        raise ValueError("发布记账不能是软链接")
    if not destination.exists() and not destination.is_symlink():
        raise ValueError("站点不存在，且没有可信下线回执；未移除作品库记录")
    _check_existing(destination, record)
    token = uuid.uuid4().hex
    backup = _private_path("publish_backups") / f"{slug}-offline-{token}"
    state = {"status": "prepared", "token": token, "backup_path": str(backup), "previous": previous}
    _write_state("local", slug, state)
    try:
        _check_existing(destination, record)
        destination.rename(backup)
    except BaseException:
        _restore_state('local', slug, previous)
        raise
    return {**state, "status": "inactive"}


def _sync_offline(target: str, slug: str, state: dict) -> dict:
    from ..memory import library

    result = {"deactivation": "succeeded", "backup_path": state["backup_path"]}
    try:
        library.deactivate_website(f"publish:{target}:{slug}", state["token"])
        result["library_sync"] = "succeeded"
    except Exception as exc:
        result.update(library_sync="failed", error=f"站点已下线，但作品库同步失败：{exc}",
                      retry={"target": target, "slug": slug, "sync_token": state["token"]})
    return result


async def unpublish(args: dict) -> dict:
    target, slug = args.get("target", ""), args.get("slug", "")
    _state_path(target, slug)
    async with _site_lock(target, slug):
        state = publication_state(f"publish:{target}:{slug}")
        deployment = kimmy_target() if target == "kimmy" else None
        if deployment is not None:
            if state is None:
                raise ValueError("缺少绑定当前部署目标的发布记录，拒绝下线")
            require_target_binding(state, deployment)
        token = args.get("sync_token")
        if token is not None:
            if not state or state.get("status") != "inactive" or token != state.get("token"):
                raise ValueError("同步凭据已失效；不会再次下线或修改作品库")
            return _sync_offline(target, slug, state)
        if state and state.get("status") == "inactive":
            return _sync_offline(target, slug, state)
        if not await danger.require_approval("下线网站(SSH/移出公开目录/停用作品)",
                                             f"目标 {target}；站点 {slug}；核对受控内容后移入非公开备份，可恢复"):
            return {"deactivation": "denied", "error": "下线未获批准，未改动站点或作品库"}
        if target == "local":
            state = _offline_local(slug, state)
        else:
            from . import publishing_kimmy
            result = await publishing_kimmy.unpublish(slug, target=deployment)
            if result.get("deactivation") != "succeeded":
                return result
            state = {"status": "inactive", "token": result["token"], "backup_path": result["backup_path"],
                     "deployment_fingerprint": target_fingerprint(deployment)}
        return _finish_offline(target, slug, state)


def _finish_offline(target: str, slug: str, state: dict) -> dict:
    try:
        _write_state(target, slug, state)
    except OSError as exc:
        recovered = publication_state(f'publish:{target}:{slug}')
        if not recovered or recovered.get('status') != 'inactive' or recovered.get('token') != state['token']:
            return {'deactivation': 'unknown', 'error': f'站点可能已下线，但可信回执保存失败：{exc}；请核对备份',
                    'backup_path': state['backup_path']}
        result = _sync_offline(target, slug, recovered)
        result['state_warning'] = str(exc)
        return result
    return _sync_offline(target, slug, state)


_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_MAX_BYTES = 100 * 1024 * 1024
_MAX_FILES = 2000
_DENIED_NAMES = {".git", ".env", ".ssh", ".aws", "node_modules", ".venv", "__pycache__",
                 "credentials.json", "credentials.txt", "service-account.json", "secrets.json"}
_SECRET_CONTENT = re.compile(rb"-----BEGIN (?:[A-Z ]*PRIVATE KEY|OPENSSH PRIVATE KEY)-----|"
                             rb'[\"\'](?:private_key|client_secret|aws_secret_access_key|api_key)[\"\']\s*[:=]', re.I)
_OAUTH_CREDENTIAL = re.compile(rb'''["'](?:refresh_token|access_token)["']\s*:\s*["'][^"'\s]+''', re.I)
_PUBLIC_EXTENSIONS = {".html", ".css", ".js", ".mjs", ".json", ".svg", ".png", ".jpg", ".jpeg",
                      ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".otf", ".txt", ".xml",
                      ".mp4", ".webm", ".mp3", ".wav", ".ogg", ".pdf"}


def _public_file(path: Path, remaining: int, *, dir_fd: int | None = None) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f'发布目录不能包含硬链接或特殊文件：{path.name}')
        if info.st_size > remaining or len(data := handle.read(remaining + 1)) > remaining:
            raise ValueError('发布目录超过 100MB 或 2000 个文件')
        return data


def _denied_source_name(name: str) -> bool:
    name = name.lower()
    return name in _DENIED_NAMES or name.startswith('.env.') or name == '.gnupg'


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _manifest_file(name: str, fd: int, *, external: bool) -> Path | None:
    mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
    if stat.S_ISLNK(mode):
        raise ValueError(f"发布目录不能包含软链接：{name}")
    # 已登记站点仍按旧规则核对；更严格的来源检查只用于新发布。
    denied = _denied_source_name(name) if external else name in _DENIED_NAMES or name.startswith('.env.')
    if denied:
        raise ValueError(f"发布目录包含私密文件或依赖目录：{name}；请准备干净的静态产物目录")
    path, directory = Path(name), stat.S_ISDIR(mode)
    if external and (directory or path.suffix.lower() in {'.json', '.txt', '.xml'}):
        check_parts((name,), allow_hidden=True)
    if directory:
        return None
    if not stat.S_ISREG(mode) or path.suffix.lower() not in _PUBLIC_EXTENSIONS:
        raise ValueError("发布目录只能包含静态文件；不允许密钥、数据库或可执行脚本")
    return path


def _contains_source_secret(content: bytes, known: tuple[bytes, ...]) -> bool:
    return bool(_OAUTH_CREDENTIAL.search(content)) or any(secret in content for secret in known)


def _manifest(source: Path, *, check_directory=None, copy_to: Path | None = None) -> dict[str, str]:
    entries, size = {}, 0
    external = check_directory is not None
    known = danger.known_secret_bytes() if external else ()
    with open_directory(source, check_directory=check_directory) as root:
        for relative, directories, files, fd in os.fwalk('.', dir_fd=root, onerror=_raise_walk_error):
            if check_directory is not None:
                check_directory(source / relative, fd)
            if copy_to is not None:
                (copy_to / relative).mkdir(exist_ok=True)
            for name in (*directories, *files):
                path = _manifest_file(name, fd, external=external)
                if path is None:
                    continue
                if len(entries) >= _MAX_FILES:
                    raise ValueError("发布目录超过 100MB 或 2000 个文件")
                content = _public_file(path, _MAX_BYTES - size, dir_fd=fd)
                size += len(content)
                if _SECRET_CONTENT.search(content) or (external and _contains_source_secret(content, known)):
                    raise ValueError(f"发布目录包含疑似凭据：{name}；请移除后重试")
                relfile = Path(relative) / name
                entries[relfile.as_posix()] = hashlib.sha256(content).hexdigest()
                if copy_to is not None:
                    (copy_to / relfile).write_bytes(content)
    return entries


def _check_source_path(path: Path) -> None:
    if '..' in path.parts or path.resolve(strict=True) != path:
        raise ValueError('发布来源不能经过软链接或上级路径')
    parts = path.parts[1:]
    if any(_denied_source_name(part) for part in parts):
        raise ValueError('发布来源不能位于凭据、Git 元数据或依赖目录')
    check_parts(parts, allow_hidden=True)


def _source_dir(raw: str) -> Path:
    path = Path(raw)
    if path.anchor != '/':
        raise ValueError("source_dir 必须是静态产物目录的绝对路径")
    if Path.home().resolve().is_relative_to(path):
        raise ValueError("不能发布根目录、家目录或其上级目录；请指定静态产物目录")
    _check_source_path(path)
    if not path.is_dir():
        raise ValueError("source_dir 必须是静态产物目录")
    return path


def _read_publish_entry(raw: str) -> bytes:
    from .artifacts import protected_source_guard

    path = Path(raw)
    if path.anchor != '/' or path.suffix.lower() not in {'.html', '.htm'}:
        raise ValueError('entry_file 必须是待公开 HTML 的绝对路径')
    _check_source_path(path)
    guard = protected_source_guard(path, danger.repository_session_key())
    return read_regular(path.parent, (path.name,), _MAX_BYTES, check_directory=guard)


class _StandaloneHTML(HTMLParser):
    _ASSET_LINKS = {'stylesheet', 'icon', 'apple-touch-icon', 'manifest', 'preload', 'modulepreload', 'prefetch'}
    _CSS_ASSETS = re.compile(r'''@import\s+['"]([^'"]+)|url\(\s*['"]?([^)'"\s]+)''', re.I)
    _ERROR = '单文件 HTML 引用了外部资源；请内联资源或使用 source_dir 发布完整产物'

    def __init__(self):
        super().__init__()
        self.style = False

    def _check(self, value):
        if (address := (value or '').strip()) and not address.lower().startswith(('data:', '#')):
            raise ValueError(self._ERROR)

    def handle_starttag(self, tag, attrs):
        data = dict(attrs)
        for name in ('src', 'poster', 'background'):
            self._check(data.get(name))
        if data.get('srcset') or (tag == 'base' and data.get('href')):
            raise ValueError(self._ERROR)
        if tag in {'image', 'use'} or (tag == 'link' and self._ASSET_LINKS.intersection((data.get('rel') or '').lower().split())):
            self._check(data.get('href') or data.get('xlink:href'))
        if tag == 'object':
            self._check(data.get('data'))
        self._check_css(data.get('style') or '')
        self.style |= tag == 'style'

    def handle_endtag(self, tag):
        if tag == 'style':
            self.style = False

    def handle_data(self, data):
        if self.style:
            self._check_css(data)

    def _check_css(self, css):
        for imported, url in self._CSS_ASSETS.findall(css):
            self._check(imported or url)


def _validate_single_html(content: bytes):
    if _SECRET_CONTENT.search(content) or _contains_source_secret(content, danger.known_secret_bytes()):
        raise ValueError('入口文件包含疑似凭据')
    parser = _StandaloneHTML()
    parser.feed(content.decode('utf-8-sig'))
    parser.close()


def _directory_manifest(raw: str, copy_to: Path | None = None) -> dict[str, str]:
    from .artifacts import protected_source_guard

    source = _source_dir(raw)
    if source.is_relative_to(config.PUBLISHED_DIR.resolve()):
        raise ValueError('source_dir 不能位于发布目录内')
    guard = protected_source_guard(source, danger.repository_session_key())
    manifest = _manifest(source, check_directory=guard, copy_to=copy_to)
    if 'index.html' not in manifest:
        raise ValueError('静态发布目录必须包含 index.html')
    return manifest


@asynccontextmanager
async def _publication_input(args: dict):
    if ('entry_file' in args) == ('source_dir' in args):
        raise ValueError('必须且只能指定 entry_file 或 source_dir')
    with tempfile.TemporaryDirectory(prefix='input-', dir=_private_path('publish_inputs')) as work:
        snapshot = Path(work)
        if 'source_dir' in args:
            origin = args['source_dir']
            manifest = await asyncio.to_thread(_directory_manifest, origin, snapshot)
        else:
            entry = args['entry_file']
            try:
                content = await asyncio.to_thread(_read_publish_entry, entry)
                _validate_single_html(content)
            except (OSError, ValueError) as exc:
                raise ValueError(f'发布打包失败：{exc}') from exc
            (snapshot / 'index.html').write_bytes(content)
            origin = f'{entry} → index.html'
            manifest = {'index.html': hashlib.sha256(content).hexdigest()}
        yield snapshot, origin, manifest


def _check_existing(destination: Path, manifest_file: Path) -> None:
    if not destination.exists() and not destination.is_symlink():
        return
    if destination.is_symlink() or not manifest_file.is_file():
        raise ValueError("已有站点不受此发布器管理，拒绝覆盖；请使用新 slug")
    recorded = json.loads(manifest_file.read_text(encoding="utf-8"))
    if _manifest(destination) != recorded:
        raise ValueError("已发布目录有未登记的改动，拒绝覆盖；请先保留这些改动或使用新 slug")


def _activate(source: Path, slug: str, version: str, approved_manifest: dict, root: Path) -> dict:
    if config.PUBLISHED_DIR.resolve() != root or root.resolve() != root:
        raise ValueError('审批期间本机发布目录已改变，请重新审批')
    root.mkdir(parents=True, exist_ok=True)
    manifests = config.DATA_DIR / "publish_manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    destination, record = root / slug, manifests / f"{slug}.json"
    _check_existing(destination, record)
    staging_root = config.DATA_DIR / "publish_staging"
    staging_root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f"{slug}-", dir=staging_root))
    try:
        # 保留软链接再校验，绝不把审批等待期间新加入的链接解引用进公开目录。
        shutil.copytree(source, stage, dirs_exist_ok=True, symlinks=True)
        snapshot = _manifest(stage)
        if snapshot != approved_manifest:
            raise ValueError("来源目录在审批期间发生改动，请核对后重新发布")
        _check_existing(destination, record)
        backup = _private_path("publish_backups") / f"{slug}-{version}"
        if destination.exists():
            destination.rename(backup)
        try:
            stage.rename(destination)
        except Exception:
            if backup.exists():
                backup.rename(destination)
            raise
        # 记账文件在公开目录外；失败时保留已激活的站点，不重做发布。
        metadata = {"target": "local", "slug": slug, "version": version,
                    "activation": "succeeded", "http_verification": "not_checked",
                    "local_path": f"/pub/{slug}/"}
        try:
            record.write_text(json.dumps(snapshot, sort_keys=True), encoding="utf-8")
        except OSError as exc:
            metadata["manifest_warning"] = str(exc)
        return metadata
    finally:
        if stage.exists():
            shutil.rmtree(stage)


async def _activate_local(source: Path, slug: str, version: str, approved_manifest: dict, root: Path) -> dict:
    operation = asyncio.create_task(asyncio.to_thread(_activate, source, slug, version, approved_manifest, root))
    cancellation_requested = False
    while True:
        try:
            metadata = await asyncio.shield(operation)
            break
        except asyncio.CancelledError:
            if operation.cancelled():
                raise
            # 线程不能取消；写入和记账结束前不得释放锁。成功后继续返回回执，
            # 让调用方完成同步作品库登记，避免已激活却被当成未发布重试。
            cancellation_requested = True
    if cancellation_requested:
        metadata["cancellation_requested"] = True
    return metadata


def _restore_state(target: str, slug: str, previous: dict | None) -> None:
    if previous is None:
        _state_path(target, slug).unlink(missing_ok=True)
    else:
        _write_state(target, slug, previous)


async def _publish_receipt(source: Path, target: str, slug: str, approved_manifest: dict, deployment: dict) -> dict:
    if target == 'kimmy':
        from . import publishing_kimmy
        return await publishing_kimmy.publish(source, slug, approved_manifest, target=deployment)
    version = uuid.uuid4().hex
    try:
        if config.WEB_PORT != deployment['port']:
            raise ValueError('审批期间本机发布端口已改变，请重新审批')
        metadata = await _activate_local(source, slug, version, approved_manifest, Path(deployment['root']))
    except ValueError as exc:
        raise ActivationNotStartedError(str(exc)) from exc
    return {'url': f"http://127.0.0.1:{deployment['port']}/pub/{slug}/",
            'source_key': f'publish:local:{slug}', 'metadata': metadata,
            'activation': 'succeeded', 'event_key': f'publish:{version}'}


async def publish(args: dict) -> dict:
    target, slug = args.get("target", ""), args.get("slug", "")
    if target not in {"local", "kimmy", "site"}:
        raise ValueError("target 仅支持 local / kimmy / site")
    if not isinstance(slug, str) or len(slug) > 64 or not _SLUG.fullmatch(slug):
        raise ValueError("slug 必须是 1–64 位小写英文、数字或短横线")
    if args.get("type", "static") != "static":
        raise ValueError("当前仅可靠支持 static；Node/Python 的端口和激活契约尚未接入")
    if target == "site":
        raise ValueError("未支持 site：现有脚本会清理旧 release，且缺少在线目录未登记改动保护；不会切换部署系统")
    async with _publication_input(args) as (snapshot, origin, manifest):
        return await _publish_snapshot(args, target, slug, snapshot, origin, manifest)


def _recheck_source(args: dict, approved_manifest: dict[str, str]) -> None:
    try:
        if 'entry_file' in args:
            content = _read_publish_entry(args['entry_file'])
            _validate_single_html(content)
            current = {'index.html': hashlib.sha256(content).hexdigest()}
        else:
            current = _directory_manifest(args['source_dir'])
    except (OSError, ValueError) as exc:
        raise EntryChangedError(f'发布来源在审批期间发生改动：{exc}') from exc
    if current != approved_manifest:
        raise EntryChangedError('发布来源在审批期间发生改动，请按新版重新发起发布审批')


async def _publish_snapshot(args: dict, target: str, slug: str, source: Path, origin: str,
                            approved_manifest: dict[str, str]) -> dict:
    deployment = kimmy_target() if target == 'kimmy' else {'root': str(config.PUBLISHED_DIR.resolve()), 'port': config.WEB_PORT}
    if target == 'local':
        # 明知不会执行的发布不弹卡；激活时仍重复核验，不能相信审批前的快照。
        async with _site_lock(target, slug):
            _check_existing(Path(deployment['root']) / slug,
                            config.DATA_DIR / 'publish_manifests' / f'{slug}.json')
    channel = (f"{deployment['ssh_host']} SSH + rsync 上传 + {deployment['deploy_root']}/deploy.sh；公开地址 {deployment['public_origin']}/"
               if target == "kimmy" else "本机 /pub/（不要求登录，绑定外网或隧道时可公开访问）")
    detail = f"目标 {target}；站点 {slug}；来源 {origin}；{channel}；先备份，拒绝覆盖未登记/未提交改动"
    scope = [target, slug, origin, approved_manifest, deployment, args.get('title')]
    digest = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    detail += f"；发布快照 {digest}"
    if not await danger.require_approval(danger.PUBLISH_REASON, detail):
        return {"activation": "denied", "error": "发布未获批准，未改动站点"}
    async with _site_lock(target, slug):
        await asyncio.to_thread(_recheck_source, args, approved_manifest)
        previous = publication_state(f'publish:{target}:{slug}')
        if previous and previous.get('status') == 'publishing':
            previous = previous.get('previous')
        binding = {}
        if target == 'kimmy':
            if kimmy_target() != deployment:
                raise ValueError('审批期间部署配置已改变，请重新审批')
            require_target_binding(previous, deployment)
            binding['deployment_fingerprint'] = target_fingerprint(deployment)
        _write_state(target, slug, {'status': 'publishing', 'previous': previous, **binding})
        try:
            receipt = await _publish_receipt(source, target, slug, approved_manifest, deployment)
        except (ActivationNotStartedError, ActivationNotStartedCancelledError):
            # 仅恢复已确认未进入激活阶段的失败或取消，随后原样向上传播。
            _restore_state(target, slug, previous)
            raise
        if receipt.get('activation') in {'denied', 'failed'}:
            _restore_state(target, slug, previous)
        if receipt.get("activation") == "succeeded":
            try:
                _write_state(target, slug, {"status": "active", "receipt": receipt})
            except OSError as exc:
                return {**receipt, 'activation': 'unknown',
                        'error': f'站点已激活，但可信状态写入失败：{exc}；请核对，不要盲目重新发布'}
        return receipt
