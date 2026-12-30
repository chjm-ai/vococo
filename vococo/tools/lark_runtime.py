"""主仓按一次调用锁定飞书适配器版本；常驻进程不导入独立发布的模块。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path

from . import lark_table_switches, lark_tables

_ROOT = Path(__file__).resolve().parents[2]
_FILES = ('__main__.py', 'documents.py', 'tables.py')
_MAIN = (_ROOT / '.git').is_dir()
_ERROR = '飞书适配器版本异常，未调用飞书；请检查主线版本或回退适配器。'
_IMPORT_ERROR = '飞书批量执行器异常，已停止；请查询任务状态并核对已有回执，不要直接重传。'
_LIMIT = 4 * 1024 * 1024
_MENUS: dict[str, dict] = {}
DOC_READS = {'fetch', 'search'}
DOC_WRITES = {'insert_image', 'insert_video', 'create', 'update'}
# 网关限额在取得本次真实计划后核算，不能先按旧版分类、再按新版执行。
write_check = ContextVar('lark_write_check', default=None)


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(['git', '--no-replace-objects', '-C', str(root), *args],
                          env={'PATH': '/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin', 'GIT_NO_LAZY_FETCH': '1'},
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True, timeout=4).stdout


@lru_cache(maxsize=3)
def _snapshot(root: Path, tree: str) -> tuple[bytes, ...]:
    if not tree:
        return tuple((root / 'vococo/lark_worker' / name).read_bytes() for name in _FILES)
    return tuple(_git(root, 'cat-file', 'blob', f'{tree}:{name}') for name in _FILES)


def _release() -> tuple[str, tuple[bytes, ...]]:
    if not _MAIN:
        sources = _snapshot(_ROOT, '')
        return 'bundled-' + hashlib.sha256(b'\0'.join(sources)).hexdigest()[:12], sources
    tree = _git(_ROOT, 'rev-parse', '--verify', 'refs/heads/main:vococo/lark_worker').decode().strip()
    if not re.fullmatch(r'[0-9a-f]{40,64}', tree):
        raise ValueError(_ERROR)
    return tree, _snapshot(_ROOT, tree)


def import_release():
    """批量执行器单独取版，不能让它的故障影响普通飞书命令。"""
    try:
        if not _MAIN:
            code = (_ROOT / 'vococo/lark_worker/imports.py').read_bytes()
            return 'bundled-' + hashlib.sha256(code).hexdigest()[:12], code
        blob = _git(_ROOT, 'rev-parse', '--verify', 'refs/heads/main:vococo/lark_worker/imports.py').decode().strip()
        if not re.fullmatch(r'[0-9a-f]{40,64}', blob):
            raise ValueError(_ERROR)
        return blob, _git(_ROOT, 'cat-file', 'blob', blob)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValueError(_ERROR) from exc


async def _import_exchange(process, initial, handle):
    # 超时只覆盖进程间通信；宿主的飞书调用仍用原有独立超时。
    data = initial
    while True:
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
        if len(payload) > 8 * _LIMIT:
            raise ValueError('导入核验数据过大，请缩小清单。')
        async with asyncio.timeout(20):
            process.stdin.write(payload + b'\n')
            await process.stdin.drain()
            raw = await process.stdout.readline()
        if not raw:
            raise ValueError(_IMPORT_ERROR)
        request = json.loads(raw)
        if (not isinstance(request, dict) or request.get('protocol') != 1
                or not isinstance(request.get('op'), str)):
            raise ValueError(_IMPORT_ERROR)
        data = await handle(request)
        if request.get('op') == 'done':
            process.stdin.close()
            async with asyncio.timeout(5):
                if await process.stdout.read(1) or await process.wait():
                    raise ValueError(_IMPORT_ERROR)
            return


async def run_import(code, initial, handle):
    with tempfile.TemporaryDirectory(prefix='vococo-lark-batch-') as folder:
        script = Path(folder) / 'imports.py'
        script.write_bytes(code)
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-I', '-B', '-S', str(script), cwd=folder, env={},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, limit=_LIMIT)
        try:
            await _import_exchange(process, initial, handle)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                while await process.stdout.read(65536):
                    pass
                await process.wait()


async def _exchange(process, payload):
    async def send():
        process.stdin.write(payload)
        await process.stdin.drain()
        process.stdin.close()

    async def receive():
        data = bytearray()
        while chunk := await process.stdout.read(65536):
            data.extend(chunk)
            if len(data) > _LIMIT:
                raise ValueError(_ERROR)
        return data

    async with asyncio.TaskGroup() as group:
        group.create_task(send())
        output = group.create_task(receive())
    if await process.wait():
        raise ValueError(_ERROR)
    response = json.loads(output.result())
    if not isinstance(response, dict) or response.pop('protocol', None) != 1:
        raise ValueError(_ERROR)
    return response


async def _run(sources, payload):
    with tempfile.TemporaryDirectory(prefix='vococo-lark-worker-') as folder:
        for name, source in zip(_FILES, sources, strict=True):
            (Path(folder) / name).write_bytes(source)
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-I', '-B', '-S', folder, cwd=folder, env={},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            async with asyncio.timeout(8):
                return await _exchange(process, payload)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                # 输出超限时先排空管道，避免 asyncio 等待暂停读取的 transport。
                while await process.stdout.read(65536):
                    pass
                await process.wait()


def _request(args: dict, enabled) -> bytes:
    options = {k: v for k, v in args.items() if k != 'profile'}
    for key in ('image_path', 'video_path'):
        if key in options:
            path = options[key]
            if not isinstance(path, str) or not path.strip() or '\0' in path or len(path) > 200_000:
                raise ValueError(f'{key} 必须是已授权的本地路径。')
            options[key] = 'snapshot'
    payload = json.dumps({'args': options, 'enabled': sorted(enabled), 'status': 'default'},
                         ensure_ascii=False, allow_nan=False).encode()
    if len(payload) > _LIMIT:
        raise ValueError('飞书请求过大，请分批提交。')
    return payload


def _validate_menu(menu):
    for key, reads, writes in [('table_commands', lark_tables.READS, lark_tables.WRITES),
                               ('document_operations', DOC_READS, DOC_WRITES)]:
        commands = menu[key]
        if not isinstance(commands, dict):
            raise ValueError(_ERROR)
        for name, spec in commands.items():
            access = spec['access']
            if (access not in ('read', 'write', 'upload', 'remove') or (name in reads and access != 'read')
                    or (name in writes and access == 'read')):
                raise ValueError(_ERROR)
    if not isinstance(menu['optional_reads'], list) or any(
            menu['table_commands'][name]['access'] != 'read' for name in menu['optional_reads']):
        raise ValueError(_ERROR)


async def _menu(version, sources):
    if version not in _MENUS:
        response = await _run(sources, _request({'operation': 'table_capabilities'}, ()))
        menu = response['menu']
        _validate_menu(menu)
        if len(_MENUS) >= 3:
            _MENUS.pop(next(iter(_MENUS)))
        _MENUS[version] = menu
    menu = _MENUS[version]
    optional = frozenset(menu['optional_reads'])
    enabled, status = lark_table_switches.enabled(optional)
    commands = {k: v for k, v in menu['table_commands'].items() if k not in optional or k in enabled}
    return {**menu, 'table_commands': commands, 'extension_status': status,
            'worker_version': version, 'worker_protocol': 1}, enabled & optional


def _check_plan(args: dict, plan: dict, menu: dict) -> None:
    argv, content, write = plan.get('argv'), plan.get('content'), plan.get('write')
    if (not isinstance(argv, list) or len(argv) < 4 or type(write) is not bool or not isinstance(content, str)
            or not all(isinstance(arg, str) and '\0' not in arg for arg in argv)
            or any(arg.split('=', 1)[0] in {'--profile', '--config', '--as-user'} or arg.startswith('--as=') for arg in argv)
            or argv.count('--as') != 1 or argv[argv.index('--as'):][:2] != ['--as', 'user']):
        raise ValueError(_ERROR)
    operation = args.get('operation', 'fetch')
    if operation == 'table':
        command = args.get('table_command')
        if (argv[0] not in ('base', 'sheets') or not argv[1].startswith('+') or content
                or command != f'{argv[0]}.{argv[1][1:]}' or not isinstance(args.get('table_options'), dict)):
            raise ValueError(_ERROR)
        access = menu['table_commands'][command]['access']
    else:
        action = 'update' if operation in ('insert_image', 'insert_video') else operation
        if argv[:2] != ['docs', '+' + action] or 'table_command' in args or 'table_options' in args:
            raise ValueError(_ERROR)
        access = menu['document_operations'][operation]['access']
    if write != (access != 'read'):
        raise ValueError(_ERROR)


async def prepare(args: dict) -> dict:
    try:
        version, sources = await asyncio.to_thread(_release)
        menu, enabled = await _menu(version, sources)
        if args.get('operation') == 'table_capabilities':
            return menu
        response = await _run(sources, _request(args, enabled))
        if 'invalid' not in response:
            _check_plan(args, response, menu)
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError, KeyError, TypeError, ExceptionGroup) as exc:
        raise ValueError(_ERROR) from exc
    if 'invalid' in response:
        raise ValueError(str(response['invalid']))
    if response['write'] and (reserve := write_check.get()):
        reserve()
    return response
