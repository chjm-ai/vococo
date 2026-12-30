"""飞书批量宿主：锁定权限、目标和版本，执行有限动作，独占快照与回执。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .. import config
from . import lark_runtime
from .artifacts import snapshot
from .lark_images import normalize_image
from .lark_tables import _exact_base_table, _fixed_argv

MAX_MANIFEST_BYTES = 4 * 1024 * 1024
HEX = re.compile(r'[0-9a-f]{64}')
TOKEN = re.compile(r'[A-Za-z0-9_-]{1,128}')
log = logging.getLogger(__name__)
_jobs: dict[tuple, asyncio.Task] = {}


class _UnconfirmedResult(ValueError):
    pass


class _VerificationError(ValueError):
    """只使用固定文案，可直接返回给调用方。"""


_ERRORS = {'fields': '明细读回不匹配，停止导入。', 'duplicate': '附件验收失败：同一附件重复映射。',
           'missing': '附件验收失败：多次读回仍缺少预期附件。', 'extra': '附件验收失败：出现额外附件。',
           'size': '附件验收失败：新增附件大小不符。'}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _invalid_json(_):
    raise ValueError('导入清单不能包含非有限数字。')


def _unique_dict(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('导入清单不能包含重复 JSON 键。')
    return result


def load_manifest(data: bytes) -> dict:
    if len(data) > MAX_MANIFEST_BYTES:
        raise ValueError('导入清单不能超过 4 MiB；拆分清单不影响总文件数。')
    obj = json.loads(data, object_pairs_hook=_unique_dict, parse_constant=_invalid_json)
    if not isinstance(obj, dict) or set(obj) != {'base-token', 'table-id', 'key-field', 'rows', 'images'}:
        raise ValueError('清单须包含 base-token、table-id、key-field、rows、images。')
    if not all(isinstance(obj[k], str) for k in ('base-token', 'table-id', 'key-field')) or not _exact_base_table(obj):
        raise ValueError('必须使用明确的多维表格和数据表 ID。')
    if not _name(obj['key-field']) or not isinstance(obj['rows'], dict) or not isinstance(obj['images'], list):
        raise ValueError('产品编号字段、字段回填或图片清单格式不正确。')
    for sku, fields in obj['rows'].items():
        if not _name(sku) or not isinstance(fields, dict) or not fields or obj['key-field'] in fields or not all(
                _name(name) and _value(value) for name, value in fields.items()):
            raise ValueError('明细只允许按产品编号填入非空文字与数字，不改编号、附件或关系字段。')
    seen, seeded = set(), set()
    for item in obj['images']:
        _validate_image(item)
        key = item['sku'], item['field'], item['sha256']
        if key in seen:
            raise ValueError('同一格不能重复导入相同图片内容。')
        seen.add(key)
        if token := item.get('verified-token'):
            cell_token = item['sku'], item['field'], token
            if cell_token in seeded:
                raise ValueError('同一附件不能验收为两张图片。')
            seeded.add(cell_token)
    if not obj['rows'] and not seen:
        raise ValueError('没有待导入项目。')
    return obj


def _name(item):
    return isinstance(item, str) and 1 <= len(item) <= 160 and item.isprintable() and item.strip() == item


def _value(value):
    if isinstance(value, str):
        return bool(value.strip()) and len(value) <= 4096
    return type(value) is int and abs(value) <= 2**53 or type(value) is float and math.isfinite(value)


def _validate_image(item):
    required = {'sku', 'field', 'file', 'sha256'}
    if (not isinstance(item, dict) or not required <= item.keys() or item.keys() - (required | {'verified-token'})
            or not all(isinstance(v, str) for v in item.values()) or not _name(item['sku'])
            or not _name(item['field']) or not HEX.fullmatch(item['sha256'])):
        raise ValueError('图片须指定产品编号、附件字段、相对文件路径及原文件摘要。')
    path = Path(item['file'])
    if (path.is_absolute() or '..' in path.parts or '\\' in item['file'] or ':' in item['file'] or not _name(item['file'])
            or path.suffix.lower() not in {'.jpg', '.jpeg', '.png', '.webp'}):
        raise ValueError('清单只接受同目录下的相对 PNG、JPEG、WebP 文件路径。')
    if 'verified-token' in item and not TOKEN.fullmatch(item['verified-token']):
        raise ValueError('已验收附件标识无效。')


def _checked(result):
    data = result.get('data')
    if result.get('ok') is not True or not isinstance(data, dict) or data.get('result') in {'failed', 'partial_success'}:
        raise _UnconfirmedResult('飞书未返回明确成功，请核对后再继续。')
    return data


def _field_map(data):
    raw = data.get('fields')
    if not isinstance(raw, list):
        raise ValueError('未读到飞书字段。')
    fields = {f['name']: f for f in raw}
    if len(fields) != len(raw):
        raise ValueError('飞书字段名称不唯一。')
    return fields


def _records(data):
    columns, ids, rows = (data.get(k) for k in ('fields', 'record_id_list', 'data'))
    if not all(isinstance(v, list) for v in (columns, ids, rows)) or len(ids) != len(rows):
        raise ValueError('未读到完整飞书记录。')
    if not all(isinstance(rid, str) and re.fullmatch(r'rec[A-Za-z0-9]{1,125}', rid) for rid in ids):
        raise ValueError('飞书记录标识无效。')
    if (len(set(columns)) != len(columns) or len(set(ids)) != len(ids)
            or any(not isinstance(row, list) or len(row) != len(columns) for row in rows)):
        raise ValueError('飞书记录的字段或行不唯一，或返回不完整。')
    return {rid: dict(zip(columns, row)) for rid, row in zip(ids, rows)}


def _cell(row, name):
    values = row[name]
    if values is None:
        return {}
    if (not isinstance(values, list) or not all(isinstance(v, dict) and isinstance(v.get('file_token'), str)
                                                and TOKEN.fullmatch(v['file_token']) for v in values)):
        raise _VerificationError('附件验收失败：附件标识缺失或无效。')
    tokens = {v['file_token']: v.get('size') for v in values}
    if len(tokens) != len(values):
        raise _VerificationError('附件验收失败：附件标识重复。')
    return tokens


def _save(path, state):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.state-', delete=False, mode='w') as f:
        json.dump(state, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
        tmp = f.name
    os.replace(tmp, path)


@dataclass
class Job:
    manifest: dict
    root: Path
    session: str
    account: dict
    sha: str
    cli: object
    release: tuple | None = None

    @property
    def target(self):
        return {k: self.manifest[k] for k in ('base-token', 'table-id')}

    @property
    def lock_key(self):
        return tuple(self.target.values())

    @property
    def state_path(self):
        owner = digest(json.dumps([self.session, self.account['profile'], self.account['identity']]).encode())
        return config.DATA_DIR / 'lark-import' / owner / (self.sha + '.json')

    @property
    def journal_path(self):
        target_id = digest(json.dumps(self.lock_key).encode())
        return config.DATA_DIR / 'lark-import' / 'targets' / (target_id + '.json')

    def journal(self):
        path = self.journal_path
        return json.loads(path.read_text()) if path.exists() else {'pending': None, 'receipts': {}}

    def require_available(self):
        if self.journal()['pending']:
            raise ValueError('此表有一笔写入结果待核对，禁止自动重传。')
        if self.lock_key in _jobs:
            raise ValueError('此表已有导入任务运行。')

    def state(self):
        path = self.state_path
        if path.exists():
            return json.loads(path.read_text())
        return {'status': 'ready', 'done': {}, 'images_checked': 0, 'inflight': None,
                'fields_verified': 0, 'fields_preserved': 0}

    def summary(self):
        state = self.state()
        status = state['status']
        if status == 'running' and self.lock_key not in _jobs:
            status = 'needs_reconciliation' if state['inflight'] else 'interrupted'
        return {**self.target, 'manifest_sha256': self.sha, 'status': status,
                'import_worker_version': state.get('import_worker_version'),
                'image_count': len(self.manifest['images']),
                'images_previously_verified': sum('verified-token' in i for i in self.manifest['images']),
                'images_received': len(state['done']), 'images_verified': state['images_checked'],
                'rows_requested': len(self.manifest['rows']), 'fields_verified': state['fields_verified'],
                'fields_preserved': state['fields_preserved'], 'pending_check': state['inflight'],
                **({'note': state['note']} if 'note' in state else {})}

    async def call(self, command, options=None, image=None, *, write=False):
        argv = _fixed_argv(command, {**self.target, **(options or {})})
        return _checked(await self.cli(argv, '', image, account=self.account, write=write))

    async def read_all(self):
        result = {}
        while True:
            page = await self.call('base.record-list', {'limit': '100', 'offset': str(len(result))})
            rows = _records(page)
            if rows.keys() & result.keys() or (not rows and page.get('has_more') is not False):
                raise ValueError('飞书分页有重复或为空，停止导入。')
            result.update(rows)
            if page.get('has_more') is False:
                return result
            if page.get('has_more') is not True:
                raise ValueError('飞书分页状态缺失，停止导入。')

    async def scope(self):
        fields = _field_map(await self.call('base.field-list'))
        rows = await self.read_all()
        key_field = self.manifest['key-field']
        if fields.get(key_field, {}).get('type') != 'text':
            raise ValueError('产品编号字段必须为文本列。')
        skus = {}
        for rid, values in rows.items():
            sku = values.get(key_field)
            if isinstance(sku, str) and sku:
                if sku in skus:
                    raise ValueError('飞书表中存在重复产品编号。')
                skus[sku] = rid
        targets = self.manifest['rows'].keys() | {item['sku'] for item in self.manifest['images']}
        if not targets <= skus.keys():
            raise ValueError('清单中有产品编号未在目标表找到。')
        self.validate_fields(fields)
        return skus, rows, fields

    def validate_fields(self, fields):
        for values in self.manifest['rows'].values():
            for name, value in values.items():
                if fields.get(name, {}).get('type') != ('text' if isinstance(value, str) else 'number'):
                    raise ValueError('清单明细与当前飞书字段类型不匹配。')
        for item in self.manifest['images']:
            field = fields.get(item['field'], {})
            if field.get('type') != 'attachment' or not re.fullmatch(r'fld[A-Za-z0-9]{1,125}', field.get('id', '')):
                raise ValueError('清单图片目标不是有效的附件字段。')

    async def _execute(self, state, preview):
        if self.release is None:
            self.release = await asyncio.to_thread(lark_runtime.import_release)
        try:
            skus, rows, fields = await self.scope()
            if preview:
                self.require_available()
            host = _ImportHost(self, state, skus, fields, preview)
            plan = host.plan(rows)
            await lark_runtime.run_import(self.release[1], plan, host.handle)
        except (KeyError, IndexError, TypeError, RecursionError) as exc:
            raise _VerificationError('飞书返回缺少目标列或批量执行器消息格式异常。') from exc
        return len(host.matched)

    async def preview(self):
        matched = await self._execute(self.state(), True)
        self.require_available()
        return {**self.summary(), 'preview_worker_version': self.release[0], 'images_matched': matched,
                'images_to_upload': len(self.manifest['images']) - matched}

    async def work(self):
        state = self.state()
        state['images_checked'] = 0
        try:
            await self._execute(state, False)
            state['status'] = 'completed'
        except (ValueError, OSError, TimeoutError, KeyError, TypeError, IndexError, RecursionError) as exc:
            if state['images_checked'] == len(self.manifest['images']):
                state['images_checked'] = 0  # 终验失败不沿用逐张确认的满额计数。
            state['status'] = 'needs_reconciliation' if state['inflight'] else 'stopped'
            state['note'] = (str(exc) if isinstance(exc, _VerificationError) else
                             '导入未完成。已确认附件不会重传；有待对账项时，先核对飞书。')
            log.warning('飞书批量导入停止，清单摘要 %s，原因 %s', self.sha, type(exc).__name__)
        finally:
            _save(self.state_path, state)

    def start(self):
        self.require_available()
        if self.release is None:
            raise ValueError('必须先预检并固定导入版本。')
        state = self.state()
        state.update(status='running', import_worker_version=self.release[0])
        state.pop('note', None)
        _save(self.state_path, state)
        task = asyncio.create_task(self.work())
        _jobs[self.lock_key] = task
        task.add_done_callback(self._finish)

    def _finish(self, task):
        if _jobs.get(self.lock_key) is task:
            _jobs.pop(self.lock_key)
        if not task.cancelled() and task.exception() is not None:
            log.error('飞书批量导入异常退出，清单摘要 %s', self.sha)


class _ImportHost:
    """每次执行只接受清单内的行、列和图片索引，不能接收命令、路径或回执替代值。"""

    def __init__(self, job, state, skus, fields, preview):
        self.job, self.state, self.preview = job, state, preview
        self.journal = job.journal()
        if self.journal['pending']:
            raise ValueError('此表有一笔写入结果待核对，禁止自动重传。')
        self.wants = {skus[s]: values for s, values in job.manifest['rows'].items()}
        self.identity = {rid: sku for sku, rid in skus.items()}
        self.images = job.manifest['images']
        self.targets = [(skus[i['sku']], i['field']) for i in self.images]
        self.cells = sorted(set(self.targets))
        self.ids = {name: fields[name]['id'] for _, name in self.cells}
        self.matched, self.pending_patch, self.written = {}, {}, set()
        self.active = self.checked = False
        self.pending_image = self.last_cell = self.observed = None

    def _row(self, rows, rid):
        if rows.get(rid, {}).get(self.job.manifest['key-field']) != self.identity[rid]:
            raise _VerificationError('验收失败：产品编号或目标记录变化。')
        return rows[rid]

    def _pending(self, rows):
        # 不向执行器发送已有的非空明细，只提供仍允许回填的部分。
        pending = {}
        for rid, fields in self.wants.items():
            current = self._row(rows, rid)
            missing = {k: v for k, v in fields.items() if current[k] in (None, '')}
            if missing:
                pending[rid] = missing
        return pending

    def _cells(self, rows):
        return [_cell(self._row(rows, r), n) for r, n in self.cells]

    def _key(self, index):
        rid, name = self.targets[index]
        return digest(json.dumps([rid, self.ids[name], self.images[index]['sha256']]).encode())

    def _known(self, index):
        key = str(index)
        tokens = {self.journal['receipts'].get(self._key(index)), self.state['done'].get(key),
                  self.images[index].get('verified-token')} - {None}
        if len(tokens) > 1:
            raise _VerificationError('附件验收失败：清单或历史回执有冲突。')
        if tokens:
            self.matched[key] = tokens.pop()
        return self.matched.get(key)

    def plan(self, rows):
        cells = self._cells(rows)
        saved = self.journal.setdefault('baselines', {}).setdefault(self.job.sha, [
            [r, n, sorted(cell)] for (r, n), cell in zip(self.cells, cells)])
        baseline = {(r, n): set(tokens) for r, n, tokens in saved}
        if set(self.cells) != baseline.keys():
            raise _VerificationError('附件验收失败：目标记录变化。')
        self.expected = {key: tokens.copy() for key, tokens in baseline.items()}
        positions = {key: i for i, key in enumerate(self.cells)}
        items = [(positions[key], self._known(i)) for i, key in enumerate(self.targets)]
        for key, token in self.matched.items():
            self.expected[self.targets[int(key)]].add(token)
        self.checked = self._exact(cells)
        pending = self._pending(rows)
        self.blank = {(r, k) for r, fields in pending.items() for k in fields}
        return {'protocol': 1, 'preview': self.preview, 'items': items, 'cells': cells,
                'baseline': [sorted(baseline[k]) for k in self.cells], 'pending': {} if self.preview else pending}

    def _exact(self, cells):
        return all(self.expected[k] == v.keys() for k, v in zip(self.cells, cells, strict=True))

    def ready(self):
        if self.active or not self.checked:
            raise _VerificationError('验收失败：导入前快照不一致。')
        self.active = True
        self.checked = not self.images
        if self.images:
            _save(self.job.journal_path, self.journal)
        self.state.update(done=self.matched, images_checked=len(self.matched), inflight=None,
                          import_worker_version=self.job.release[0], fields_verified=0,
                          fields_preserved=sum(map(len, self.wants.values())) - len(self.blank))
        _save(self.job.state_path, self.state)

    def _begin_patch(self, patch):
        # 任何进程中断都必须先看到这笔未决写，不能靠重跑时的空值判断是否重发。
        body = json.dumps(patch, ensure_ascii=False, sort_keys=True).encode()
        self.journal['pending'] = {'kind': 'fields', 'manifest': self.job.sha, 'sha256': digest(body),
                                   'selection': {r: list(fields) for r, fields in patch.items()}}
        self.state['inflight'] = {'kind': 'fields', 'rows': len(patch)}
        _save(self.job.journal_path, self.journal)
        _save(self.job.state_path, self.state)

    async def patch(self, selection):
        if self.pending_patch or self.pending_image or not isinstance(selection, dict) or not selection:
            raise ValueError('明细写入请求异常。')
        rows = await self.job.read_all()
        patch = {}
        for rid, names in selection.items():
            if rid not in self.wants or not isinstance(names, list) or not names or len(names) != len(set(names)):
                raise ValueError('明细选择无效。')
            current = self._row(rows, rid)
            for name in names:
                if (rid, name) not in self.blank:
                    raise ValueError('字段未授权或尝试重写。')
                self.blank.remove((rid, name))
                if current[name] in (None, ''):
                    patch.setdefault(rid, {})[name] = self.wants[rid][name]
                    self.written.add((rid, name))
                else:
                    self.state['fields_preserved'] += 1
        if patch:
            self.pending_patch = patch
            self.observed = None
            self._begin_patch(patch)
            await self.job.call('base.record-batch-update', {'json': {'update_records': patch}}, write=True)
        else:
            _save(self.job.state_path, self.state)
        return patch

    def accept_fields(self):
        if not self.pending_patch or not self.observed or any(
                self.observed[r][k] in (None, '') for r, fields in self.pending_patch.items() for k in fields):
            raise ValueError('明细未读回。')
        self.journal['pending'] = None
        _save(self.job.journal_path, self.journal)
        self.state['inflight'] = None
        self.pending_patch = {}
        self.state['fields_verified'] = len(self.written)
        _save(self.job.state_path, self.state)

    async def _image(self, index):
        item = self.images[index]
        filename, raw = await snapshot(str(self.job.root / item['file']), self.job.session)
        if digest(raw) != item['sha256']:
            raise _VerificationError('图片与已审批摘要不一致，未上传。')
        return await asyncio.to_thread(normalize_image, filename, raw)

    async def upload(self, index):
        target = rid, name = self.targets[index]
        if (self.pending_image or self.pending_patch or str(index) in self.matched or not self.last_cell
                or self.last_cell[0] != index or self.last_cell[1].keys() != self.expected[target]):
            raise _VerificationError('上传前目标未核实或存在重复写入。')
        item, field = self.images[index], self.ids[name]
        image = self.last_cell[2]
        self.checked, self.last_cell = False, None
        self.state['inflight'] = {'index': index, 'sku': item['sku'], 'field': name}
        self.journal['pending'] = {'operation': self._key(index), 'record': rid, 'field': field, 'sha256': item['sha256']}
        _save(self.job.journal_path, self.journal)
        _save(self.job.state_path, self.state)
        result = await self.job.call('base.record-upload-attachment', {'record-id': rid, 'field-id': field}, image, write=True)
        token = self._receipt(result.get('attachments'), target, len(image))
        self.pending_image = index, token, len(image)
        return {'token': token, 'size': len(image)}

    def _receipt(self, receipts, target, size):
        rid, name = target
        field = self.ids[name]
        if not isinstance(receipts, dict) or set(receipts) != {rid}:
            raise _VerificationError('未收到唯一目标记录回执。')
        if not isinstance(receipts[rid], dict) or set(receipts[rid]) != {field}:
            raise _VerificationError('未收到唯一目标字段回执。')
        reported = _cell(receipts[rid], field)
        added = reported.keys() - self.expected[target]
        if len(added) != 1:
            raise _VerificationError('未收到唯一新增附件标识。')
        token = added.pop()
        if reported[token] not in (None, size):
            raise _VerificationError(_ERRORS['size'])
        return token

    def accept_image(self, index):
        if not self.pending_image or self.pending_image[0] != index or not self.last_cell or self.last_cell[0] != index:
            raise ValueError('无对应的上传和读回记录。')
        _, token, size = self.pending_image
        current = self.last_cell[1]
        expected = self.expected[self.targets[index]]
        if current.keys() != expected | {token} or current[token] not in (None, size):
            raise _VerificationError('新增附件未通过宿主核验。')
        self.journal['receipts'][self._key(index)] = token
        self.journal['pending'] = None
        _save(self.job.journal_path, self.journal)
        expected.add(token)
        self.matched[str(index)] = token
        self.state.update(inflight=None, images_checked=len(self.matched))
        self.pending_image = self.last_cell = None
        _save(self.job.state_path, self.state)

    async def read(self, op, index):
        self.last_cell = None
        # 先做授权快照和转码，再读写入前的最新编号及附件；原图不进入子进程。
        image = None
        if op == 'cell' and not self.pending_image:
            if str(index) in self.matched or self.pending_patch:
                raise ValueError('禁止重复准备图片或跨过未决写入。')
            image = await self._image(index)
        try:
            if op == 'rows':
                if not self.pending_patch:
                    raise ValueError('缺少待核验的明细。')
                self.observed = None
                rows = await self.job.read_all()
                self.observed = {r: {k: self._row(rows, r)[k] for k in fields} for r, fields in self.pending_patch.items()}
                return self.observed
            if op == 'cells':
                self.checked = False
                cells = self._cells(await self.job.read_all())
                self.checked = self._exact(cells)
                return cells
            rid, name = self.targets[index]
            rows = _records(await self.job.call('base.record-get', {'record-id': rid}))
            self.last_cell = index, _cell(self._row(rows, rid), name), image
            return self.last_cell[1]
        except (_UnconfirmedResult, TimeoutError):
            return None

    def finish(self):
        if not self.checked or self.pending_image or self.pending_patch:
            raise _VerificationError('验收失败：尚有未确认的读写。')
        if self.preview:
            return
        if not self.active or self.blank or len(self.matched) != len(self.images):
            raise _VerificationError('验收失败：尚有未处理的字段或缺少图片回执。')
        self.state['fields_preserved'] = sum(map(len, self.wants.values())) - len(self.written)
        self.state['images_checked'] = len(self.matched)

    async def handle(self, message):
        op, index = message['op'], message.get('index')
        if op == 'stop':
            raise _VerificationError(_ERRORS.get(message.get('reason'), '执行器协议异常。'))
        if op == 'done':
            return self.finish()
        if self.preview:
            raise ValueError('预检不能执行导入动作。')
        if op == 'ready':
            return self.ready()
        if not self.active:
            raise ValueError('缺少导入前核验。')
        if op in ('cell', 'upload', 'accept_image') and (type(index) is not int or not 0 <= index < len(self.images)):
            raise ValueError('无效清单索引。')
        if op in ('rows', 'cells', 'cell'):
            return await self.read(op, index)
        if op == 'patch':
            return await self.patch(message['selection'])
        if op == 'accept_fields':
            return self.accept_fields()
        if op == 'upload':
            return await self.upload(index)
        if op == 'accept_image':
            return self.accept_image(index)
        raise ValueError('未知的批量执行动作。')
