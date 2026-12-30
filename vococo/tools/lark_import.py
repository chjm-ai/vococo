"""飞书产品库清单导入：宿主审批、逐图快照、持久回执。"""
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
from .artifacts import snapshot
from .lark_images import normalize_image
from .lark_tables import _exact_base_table, _fixed_argv

MAX_MANIFEST_BYTES = 4 * 1024 * 1024
ROWS_PER_WRITE = 40
MAX_WRITE_BYTES = 48 * 1024
HEX = re.compile(r'[0-9a-f]{64}')
TOKEN = re.compile(r'[A-Za-z0-9_-]{1,128}')
log = logging.getLogger(__name__)
_jobs: dict[tuple, asyncio.Task] = {}
VERIFY_DELAYS = (1, 3)


class _UnconfirmedResult(ValueError):
    pass


class _VerificationError(ValueError):
    """只使用固定文案，可直接返回给调用方。"""


class _AttachmentNotVisible(_VerificationError):
    pass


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


def _batches(rows):
    size, batch = 32, {}
    for rid, values in rows.items():
        for field, value in values.items():
            item_size = len(json.dumps({rid: {field: value}}, ensure_ascii=False).encode()) + 1
            if size + item_size > MAX_WRITE_BYTES or (rid not in batch and len(batch) >= ROWS_PER_WRITE):
                yield batch
                size, batch = 32, {}
            batch.setdefault(rid, {})[field] = value
            size += item_size
    if batch:
        yield batch


def _matches(actual, expected):
    return actual == expected or (isinstance(expected, str) and expected.startswith(('https://', 'http://'))
                                  and actual == f'[{expected}]({expected})')


def _tokens(cell):
    if not isinstance(cell, list):
        return set()
    return {v['file_token'] for v in cell if isinstance(v, dict) and isinstance(v.get('file_token'), str)}


def _cell(row, name):
    values = row[name]
    if values is None:
        return {}
    if (not isinstance(values, list) or len(_tokens(values)) != len(values)
            or not all(TOKEN.fullmatch(v['file_token']) for v in values)):
        raise _VerificationError('附件验收失败：附件标识缺失、重复或无效。')
    return {v['file_token']: v.get('size') for v in values}


async def _read_delays():
    for seconds in (0, *VERIFY_DELAYS):
        if seconds:
            await asyncio.sleep(seconds)
        yield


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
            raise ValueError('此表有一笔上传结果待核对，禁止自动重传。')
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

    async def read_record(self, rid, sku):
        row = _records(await self.call('base.record-get', {'record-id': rid})).get(rid)
        if row is None or row.get(self.manifest['key-field']) != sku:
            raise ValueError('记录的产品编号已变化，停止导入。')
        return row

    def _blank_patch(self, wants, rows, identity):
        patch = {}
        for rid, values in wants.items():
            current = rows.get(rid, {})
            if current.get(self.manifest['key-field']) != identity[rid] or not values.keys() <= current.keys():
                raise ValueError('飞书记录编号或回传字段不匹配，停止回填。')
            if blanks := {k: v for k, v in values.items() if current[k] in (None, '')}:
                patch[rid] = blanks
        return patch

    async def fill_rows(self, skus, rows, state):
        wants = {skus[sku]: values for sku, values in self.manifest['rows'].items()}
        identity = {skus[sku]: sku for sku in self.manifest['rows']}
        pending = self._blank_patch(wants, rows, identity)
        state.update(fields_verified=0, fields_preserved=sum(map(len, wants.values())) - sum(map(len, pending.values())))
        for batch in _batches(pending):
            patch = self._blank_patch(batch, await self.read_all(), identity)
            count = sum(map(len, patch.values()))
            state['fields_preserved'] += sum(map(len, batch.values())) - count
            if not patch:
                continue
            await self.call('base.record-batch-update', {'json': {'update_records': patch}}, write=True)
            async for _ in _read_delays():
                actual = await self.read_all()
                self._blank_patch(patch, actual, identity)
                if all(_matches(actual[rid][k], v) for rid, values in patch.items() for k, v in values.items()):
                    break
            else:
                raise _VerificationError('明细读回不匹配，停止导入。')
            state['fields_verified'] += count
            _save(self.state_path, state)
        _save(self.state_path, state)

    @staticmethod
    def operation_key(item, rid, field):
        return digest(json.dumps([rid, field, item['sha256']]).encode())

    async def check_cell(self, item, rid, expected):
        async for _ in _read_delays():
            try:
                row = await self.read_record(rid, item['sku'])
            except (_UnconfirmedResult, TimeoutError):
                continue
            current = _cell(row, item['field'])
            if current.keys() == expected:
                return current
            if current.keys() - expected:
                raise _VerificationError('出现未登记的新增附件。')
        raise _AttachmentNotVisible('多次读回仍未能核实预期附件。')

    async def confirm_upload(self, result, item, rid, field, expected, size):
        # 不能只凭大小认领新图；必须有本次写入返回的唯一新标识。
        receipts = result.get('attachments')
        if not isinstance(receipts, dict) or set(receipts) != {rid}:
            raise _VerificationError('未收到唯一目标记录回执。')
        cell = receipts[rid]
        if not isinstance(cell, dict) or set(cell) != {field}:
            raise _VerificationError('未收到唯一目标字段回执。')
        reported = _cell(cell, field)
        added = reported.keys() - expected
        if len(added) != 1:
            raise _VerificationError('未收到唯一新增附件标识。')
        token = next(iter(added))
        actual = await self.check_cell(item, rid, expected | added)
        if reported[token] not in (None, size) or actual[token] not in (None, size):
            raise _VerificationError('新增附件大小不符。')
        return token

    async def upload(self, item, index, rid, field, state, journal, expected):
        name, raw = await snapshot(str(self.root / item['file']), self.session)
        if digest(raw) != item['sha256']:
            raise ValueError('图片与已审批摘要不一致，未上传。')
        image = await asyncio.to_thread(normalize_image, name, raw)
        await self.check_cell(item, rid, expected)
        op_key = self.operation_key(item, rid, field)
        state['inflight'] = {'index': index, 'sku': item['sku'], 'field': item['field']}
        journal['pending'] = {'operation': op_key, 'record': rid, 'field': field, 'sha256': item['sha256']}
        _save(self.journal_path, journal)
        _save(self.state_path, state)
        result = await self.call('base.record-upload-attachment', {'record-id': rid, 'field-id': field}, image, write=True)
        token = await self.confirm_upload(result, item, rid, field, expected, len(image))
        journal['receipts'][op_key] = token
        journal['pending'] = None
        _save(self.journal_path, journal)
        return token

    async def preview(self):
        skus, rows, fields = await self.scope()
        self.require_available()
        matched = self.match_images(skus, rows, fields, self.state(), self.journal())
        return {**self.summary(), 'images_matched': len(matched),
                'images_to_upload': len(self.manifest['images']) - len(matched)}

    def match_images(self, skus, rows, fields, state, journal):
        seen, matched = set(), {}
        for index, item in enumerate(self.manifest['images']):
            key, rid, name = str(index), skus[item['sku']], item['field']
            op_key = self.operation_key(item, rid, fields[name]['id'])
            tokens = {journal['receipts'].get(op_key), state['done'].get(key), item.get('verified-token')} - {None}
            if not tokens:
                continue
            if len(tokens) != 1:
                raise _VerificationError('附件验收失败：清单或历史回执有冲突，请先核对。')
            token = tokens.pop()
            row = rows.get(rid, {})
            cell_token = (rid, name, token)
            if row.get(self.manifest['key-field']) != item['sku'] or name not in row:
                raise _VerificationError('附件验收失败：记录编号或附件列变化，已停止。')
            if cell_token in seen:
                raise _VerificationError('附件验收失败：同一附件对应多张图片，已停止。')
            if token not in _tokens(row[name]):
                raise _AttachmentNotVisible('附件验收未通过：目标格未读到已登记附件，请核对，不要重传。')
            seen.add(cell_token)
            matched[key] = token
        self.check_baseline(skus, rows, journal, seen)
        return matched

    def check_baseline(self, skus, rows, journal, seen):
        # 基线与回执共用目标表台账，同一清单换会话也不能重置原有附件。
        targets = {(skus[i['sku']], i['field']) for i in self.manifest['images']}
        baselines = journal.setdefault('baselines', {})
        if self.sha not in baselines:
            baselines[self.sha] = [[r, n, sorted(_cell(rows[r], n))] for r, n in sorted(targets)]
        cells = {(r, n): set(tokens) for r, n, tokens in baselines[self.sha]}
        if cells.keys() != targets:
            raise _VerificationError('附件验收失败：目标记录变化。')
        for rid, name, token in seen:
            cells[rid, name].add(token)
        for (rid, name), expected in cells.items():
            current = _cell(rows[rid], name).keys()
            if current - expected:
                raise _VerificationError('附件验收失败：出现额外附件。')
            if expected - current:
                raise _AttachmentNotVisible('附件验收失败：缺少历史附件。')

    async def final_check(self, skus, fields, state, journal):
        # 上传回执可能早于列表可见；只重读，不重入上传或字段写入流程。
        state['images_checked'] = 0
        for attempt, delay in enumerate((0, *VERIFY_DELAYS)):
            if delay:
                await asyncio.sleep(delay)
            try:
                rows = await self.read_all()
                matched = self.match_images(skus, rows, fields, state, journal)
                if len(matched) != len(self.manifest['images']):
                    raise _VerificationError('附件验收失败：缺少上传回执，请核对。')
                state['images_checked'] = len(matched)
                return
            except (_AttachmentNotVisible, _UnconfirmedResult, TimeoutError) as exc:
                if attempt < len(VERIFY_DELAYS):
                    continue
                if isinstance(exc, _AttachmentNotVisible):
                    raise
                raise _VerificationError('附件验收多次读回失败，请重新预检，不要重传。') from exc

    async def fill_images(self, skus, rows, fields, state, journal):
        cells = {}
        for index, item in enumerate(self.manifest['images']):
            key, rid, name = str(index), skus[item['sku']], item['field']
            if key in state['done']:
                continue
            if (rid, name) not in cells:
                cells[rid, name] = set(_cell(rows[rid], name))
            expected = cells[rid, name]
            token = await self.upload(item, index, rid, fields[name]['id'], state, journal, expected)
            expected.add(token)
            state['done'][key] = token
            state['images_checked'] = len(state['done'])
            state['inflight'] = None
            _save(self.state_path, state)
        await self.final_check(skus, fields, state, journal)

    async def work(self):
        state = self.state()
        state['images_checked'] = 0
        try:
            journal = self.journal()
            if journal['pending']:
                raise ValueError('此表有一笔上传结果待核对，禁止自动重传。')
            skus, rows, fields = await self.scope()
            matched = self.match_images(skus, rows, fields, state, journal)
            if self.manifest['images']:
                _save(self.journal_path, journal)
            state['done'].update(matched)
            state['images_checked'] = len(matched)
            state['inflight'] = None
            _save(self.state_path, state)
            if self.manifest['rows']:
                await self.fill_rows(skus, rows, state)
            if self.manifest['images']:
                await self.fill_images(skus, rows, fields, state, journal)
            state['status'] = 'completed'
        except (ValueError, OSError, TimeoutError, KeyError, TypeError) as exc:
            state['status'] = 'needs_reconciliation' if state['inflight'] else 'stopped'
            state['note'] = (str(exc) if isinstance(exc, _VerificationError) else
                             '导入未完成。已确认附件不会重传；有待对账项时，先核对飞书。')
            log.warning('飞书批量导入停止，清单摘要 %s，原因 %s', self.sha, type(exc).__name__)
        finally:
            _save(self.state_path, state)

    def start(self):
        self.require_available()
        state = self.state()
        state.update(status='running')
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
