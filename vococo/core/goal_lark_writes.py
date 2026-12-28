"""持续目标的飞书回填边界。授权由原工具处理；账本不授予权限。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import weakref
from dataclasses import dataclass, field

from . import tasks
from .goal_lark import local_only
from .lark_errors import LarkError

_LOCKS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


def write_lock(base: str, table: str) -> asyncio.Lock:
    key = (base, table)
    lock = _LOCKS.get(key)
    if lock is None:
        _LOCKS[key] = lock = asyncio.Lock()
    return lock


def read_only(objective: str) -> bool:
    return bool(re.search(r'只读|(?:只|仅)(?:需|要)?(?:查看|查询|读取|核对|检查|审查)|'
                          r'(?:不(?:要|得|能)?|禁止|勿)(?:对.{1,20})?(?:修改|改动|写入|写回|更新|编辑)', objective))


def _conn():
    db = tasks._conn()
    db.execute('CREATE TABLE IF NOT EXISTS goal_lark_writes('
               'goal_id TEXT NOT NULL, op TEXT NOT NULL, cells TEXT NOT NULL, targets TEXT NOT NULL, '
               'status TEXT NOT NULL, generation INTEGER NOT NULL, notice_id TEXT, expected TEXT NOT NULL, '
               'PRIMARY KEY(goal_id,op))')
    return db


def _empty(value):
    return value is None or value == '' or value == [] or value == {}


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def single_field(objective: str) -> bool:
    return bool(re.search(r'(?:只|仅)(?:允许)?(?:补|填|回填|更新|改|写)(?:齐|填|入)?\s*'
                          r'(?:[一1]\s*(?:个|格|项)|W\d{3}\s*的\s*\S)', objective, re.I))


def rows_from_result(response: dict) -> dict[str, dict]:
    data = response.get('data')
    if response.get('ok') is not True or not isinstance(data, dict):
        return {}
    ids, fields, values = (data.get(k) for k in ('record_id_list', 'fields', 'data'))
    if not all(isinstance(v, list) for v in (ids, fields, values)) or len(ids) != len(values):
        return {}
    if (not all(isinstance(v, str) and v for v in [*fields, *ids])
            or len(set(fields)) != len(fields) or len(set(ids)) != len(ids)):
        return {}
    if not all(isinstance(row, list) and len(row) == len(fields) for row in values):
        return {}
    names = data.get('field_id_list')
    aliases = names if isinstance(names, list) and len(names) == len(fields) and all(isinstance(x, str) for x in names) else []
    return {rid: {**dict(zip(aliases, row)), **dict(zip(fields, row))} for rid, row in zip(ids, values)}


def journal(goal_id: str) -> list:
    return _conn().execute('SELECT * FROM goal_lark_writes WHERE goal_id=?', (goal_id,)).fetchall()


def blocked_notices(goal_id: str) -> set[str]:
    return {row['notice_id'] for row in journal(goal_id) if row['status'] == 'blocked' and row['notice_id']}


def waiting_for_write(goal_id: str) -> bool:
    rows = journal(goal_id)
    verified = set().union(*(set(json.loads(r['cells'])) for r in rows if r['status'] == 'verified'))
    return any(r['status'] in ('unconfirmed', 'written') or
               (r['status'] == 'blocked' and set(json.loads(r['cells'])) - verified) for r in rows)


def _attachment_tokens(entries) -> set[str]:
    if not isinstance(entries, list):
        return set()
    return {entry.get('file_token') or entry.get('token') for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get('file_token') or entry.get('token'), str)}


def verified_single(goal_id: str, objective: str) -> bool:
    if not single_field(objective):
        return False
    operations = [row for row in journal(goal_id) if row['status'] != 'blocked']
    return len(operations) == 1 and operations[0]['status'] == 'verified'


@dataclass
class Guard:
    goal_id: str
    generation: int
    run_version: int
    objective: str
    base: str
    table: str
    changes: dict
    image_digest: str = ''
    before_attachments: set[str] = field(default_factory=set)
    empty_attachment_only: bool = False

    @property
    def operation(self) -> str:
        return _digest([self.base, self.table, self.changes, self.image_digest])

    @property
    def cells(self) -> set[str]:
        return {_digest([self.base, self.table, rid, field, self.image_digest])
                for rid, fields in self.changes.items() for field in fields}

    @property
    def targets(self) -> set[str]:
        return {_digest([self.base, self.table, rid]) for rid in self.changes}

    def ensure_current(self, key: str) -> None:
        if _active_task(key, self.goal_id)['run_version'] != self.run_version:
            raise ValueError('持续目标的原执行轮次已结束，未写入飞书。')

    def needs_fresh_confirmation(self) -> bool:
        return any(row['status'] == 'blocked' and self.targets.intersection(json.loads(row['targets']))
                   for row in journal(self.goal_id))

    def check(self) -> None:
        for old in journal(self.goal_id):
            if old['status'] == 'blocked':
                if self.targets.intersection(json.loads(old['targets'])) and old['generation'] >= self.generation:
                    raise ValueError('此项仍待确认，未重新申请或执行；先推进其余可核实的项目。')
                continue
            uncertain_target = (old['status'] in ('unconfirmed', 'written')
                                and self.targets.intersection(json.loads(old['targets'])))
            if single_field(self.objective) or uncertain_target or self.cells.intersection(json.loads(old['cells'])):
                raise ValueError('本目标已尝试这个写入或已达到单格上限；只可回读，不可重复写。')

    async def preflight(self, read) -> None:
        self.check()
        scope = re.search(r'(?<![A-Za-z0-9])W(\d{3})\s*[-–—至到]\s*W(\d{3})(?![A-Za-z0-9])', self.objective, re.I)
        codes = set(re.findall(r'(?<![A-Za-z0-9])W(\d{3})(?![A-Za-z0-9])', self.objective, re.I))
        named_fields = set(re.findall(r'[「『“]([^」』”]+)[」』”]', self.objective))
        self.before_attachments.clear()
        product = bool(codes or re.search(r'布号|面料|产品', self.objective))
        for rid, fields in self.changes.items():
            snapshot = await read(rid)
            row = rows_from_result(snapshot).get(rid)
            if row is None or ((product or '布号' in row) and not str(row.get('布号') or '').strip()):
                raise ValueError('未确认目标记录或产品布号为空，未写入飞书。')
            if codes:
                code = re.fullmatch(r'W(\d{3})', str(row['布号']).strip(), re.I)
                if not code or not (int(scope[1]) <= int(code[1]) <= int(scope[2]) if scope else code[1] in codes):
                    raise ValueError('记录不在指定布号范围，未写入飞书。')
            if single_field(self.objective):
                data = snapshot['data']
                names = data['fields']
                aliases = dict(zip(data.get('field_id_list') or [], names))
                specified = (named_fields.intersection(names) if named_fields
                             else {n for n in names if n != '布号' and n in self.objective})
                if (named_fields or specified) and any(aliases.get(k, k) not in specified for k in fields):
                    raise ValueError('不是目标指定的单格字段，未写入飞书。')
            if any(field not in row or ((not self.image_digest or self.empty_attachment_only)
                                         and not _empty(row[field])) for field in fields):
                raise LarkError('goal_data_protection', '字段无法核验或现值非空；持续回填不会覆盖。')
            if self.image_digest:
                self.before_attachments.update(_attachment_tokens(row[next(iter(fields))]))

    def _record(self, status: str, notice_id: str | None = None, expected: dict | None = None) -> None:
        db = _conn()
        if expected is None:
            expected = ({} if self.image_digest else {
                _digest(rid): sorted(_digest([name, value]) for name, value in fields.items())
                for rid, fields in self.changes.items()
            })
        with db:
            db.execute('INSERT INTO goal_lark_writes VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(goal_id,op) '
                       'DO UPDATE SET status=excluded.status,generation=excluded.generation,notice_id=excluded.notice_id, '
                       "expected=excluded.expected WHERE excluded.status!='blocked' OR goal_lark_writes.status='blocked'",
                       (self.goal_id, self.operation, json.dumps(sorted(self.cells)), json.dumps(sorted(self.targets)),
                        status, self.generation, notice_id, json.dumps(expected)))

    def block(self, notice_id: str | None) -> None:
        self._record('blocked', notice_id)

    def reserve(self) -> None:
        self.check()
        self._record('unconfirmed')  # 持久记录先于外部提交。断线、超时、重启都不自动重发。

    async def finish(self, result: dict, read) -> None:
        if result.get('ok') is not True:
            return
        self._record('written')
        if self.image_digest:
            rid, fields = next(iter(self.changes.items()))
            column = next(iter(fields))
            data = result.get('data') or {}
            attachments = data.get('attachments') if isinstance(data, dict) else None
            added = (attachments or {}).get(rid) if isinstance(attachments, dict) else None
            tokens = _attachment_tokens(added.get(column) if isinstance(added, dict) else None) - self.before_attachments
            if not tokens:
                return
            expected = {_digest(rid): sorted(_digest(['attachment', column, token]) for token in tokens)}
            self._record('written', expected=expected)
            restored = rows_from_result(await read(rid)).get(rid, {})
            if tokens <= _attachment_tokens(restored.get(column)):
                self._record('verified', expected=expected)
            return
        if await self.values_match(read):
            self._record('verified')

    async def values_match(self, read) -> bool:
        for rid, fields in self.changes.items():
            row = rows_from_result(await read(rid)).get(rid, {})
            if any(k not in row or _digest(row[k]) != _digest(v) for k, v in fields.items()):
                return False
        return True

def reconcile_read(key: str, args: dict, result: dict) -> None:
    if args['table_command'] not in ('base.record-get', 'base.record-list'):
        return
    if not (task := _active_task(key)):
        return
    state = tasks.goal_state(task)
    target, options = state.get('lark_resolved') or {}, args['table_options']
    if (not all(target.get(k) and target[k] == options.get(k) for k in ('base-token', 'table-id'))
            or (state.get('lark_profile') and args.get('profile') != state['lark_profile'])):
        return
    pending = [r for r in journal(task['id']) if r['status'] in ('unconfirmed', 'written')]
    if not pending:
        return
    rows = {}
    for rid, fields in rows_from_result(result).items():
        hashes = {_digest([name, value]) for name, value in fields.items()}
        hashes.update(_digest(['attachment', name, token]) for name, value in fields.items()
                      for token in _attachment_tokens(value))
        rows[_digest(rid)] = hashes
    for operation in pending:
        expected = json.loads(operation['expected'])
        remaining = {rid: values for rid, values in expected.items() if not set(values) <= rows.get(rid, set())}
        if len(remaining) == len(expected):
            continue
        db = _conn()
        with db:
            db.execute('UPDATE goal_lark_writes SET status=?,expected=? WHERE goal_id=? AND op=? '
                       "AND status IN ('unconfirmed','written')",
                       (operation['status'] if remaining else 'verified', json.dumps(remaining), task['id'], operation['op']))


def _active_task(key: str, expected: str | None = None) -> dict | None:
    from ..memory import session_store

    access = session_store.active_source_access(key)
    goal_id = access.get('inline_goal_id')
    if not goal_id and not expected:
        return None
    task = tasks.get(goal_id) if goal_id else None
    if (not task or not tasks.is_inline_goal(task) or task['status'] != 'running'
            or (expected and goal_id != expected)
            or task['session_key'] != key or task['run_version'] != access.get('inline_goal_run')):
        raise ValueError('持续目标的来源或当前轮次已变化，未写入飞书。')
    return task


def reject_document_write(key: str) -> None:
    if task := _active_task(key):
        state = tasks.goal_state(task)
        if _goal_read_only(task, state):
            raise LarkError('goal_read_only', '当前目标只读或仅限本地处理，未写入飞书。')
        if state.get('lark_base') or state.get('lark_resolved') or state.get('lark_table_expected'):
            raise LarkError('goal_scope_mismatch', '当前持续目标只允许核实的表格操作，不能写入其他飞书文档。')


def _goal_read_only(task: dict, state: dict) -> bool:
    return bool(state.get('lark_field_only') or read_only(task['prompt']) or local_only(task['prompt']))


def for_write(key: str, args: dict, image: bytes | None, *, account: dict | None = None) -> Guard | None:
    if not (task := _active_task(key)):
        return None
    state = tasks.goal_state(task)
    target = state.get('lark_resolved') or {}
    opt = args.get('table_options') or {}
    base, table = opt.get('base-token'), opt.get('table-id')
    if _goal_read_only(task, state):
        raise LarkError('goal_read_only', '当前目标只读或仅限本地处理，未写入飞书。')
    command = args.get('table_command')
    resumed = state.get('lark_resume_commands')
    if resumed and (command not in resumed or (account or {}).get('identity') != state.get('lark_resume_identity')):
        raise LarkError('goal_scope_mismatch', '当前账号或操作超出续办时核实的范围，未写入飞书。')
    if command == 'base.record-batch-update':
        changes = opt['json']['update_records']
        if any(_empty(value) or isinstance(value, str) and not value.strip()
               for fields in changes.values() for value in fields.values()):
            raise ValueError('持续模式只补空项，不自动清空；请核对后另行明确确认纠错。')
    elif command == 'base.record-upload-attachment' and image:
        changes = {opt['record-id']: {opt['field-id']: True}}
    else:
        raise ValueError('持续表格目标只允许回填已有记录或追加附件，不自动新增、移除或清空。')
    if single_field(task['prompt']) and (image or sum(map(len, changes.values())) != 1):
        raise LarkError('goal_data_protection', '这个目标只允许回填一个字段。')
    if not target and state.get('lark_base'):
        raise LarkError('goal_scope_unresolved', '绑定账号可写，但目标表尚未定位成功，未提交飞书。')
    profile = (account or {}).get('profile')
    if not target:
        raise LarkError('goal_scope_missing', '绑定账号可写，但当前目标未锁定表格，未提交飞书。'
                        '请先显式传实际账号定位并读回该表；不要重试写入。')
    if (base, table) != (target.get('base-token'), target.get('table-id')) or (
            state.get('lark_profile') and profile != state['lark_profile']):
        raise LarkError('goal_scope_mismatch', '绑定账号可写，但本次表格或账号与目标锁定的范围不同，未提交飞书。')
    if not resumed and not re.search(r'补|填写|填入|写入|更新|上传|追加', task['prompt']):
        raise LarkError('goal_write_intent_unconfirmed', '已锁定表格，账号可写；请先用实际账号读回目标表，'
                        '再在原会话确认这类操作，未提交飞书。')
    return Guard(task['id'], int(state.get('resume_generation', 0)), task['run_version'], task['prompt'], base, table,
                 changes, hashlib.sha256(image).hexdigest() if image else '',
                 empty_attachment_only=bool(resumed))
