"""为缺少表范围的旧目标复用已证实的同账号、同一表，不发起写入。"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets

from ..memory import session_store
from . import goal_lark, lark_accounts, tasks

_SCOPE_DENIAL = '未在持续目标已确认的表格和账号范围内，未写入飞书。'
_WRITES = {'base.record-upload-attachment', 'base.record-batch-update'}
_CANNOT_RECOVER = '无法从本目标核对出唯一的飞书表、账号和操作，已保留暂停状态，没有重新上传。'
_SCOPE_KEY = secrets.token_bytes(32)


class ScopeOffer(Exception):
    def __init__(self, scope: dict, token: str):
        action = '追加缺失的图片' if scope['lark_resume_commands'] == ['base.record-upload-attachment'] else '补齐空白字段或附件'
        self.prompt = (f"已找回原目标的[飞书表]({scope['lark_base']})。将用账号 `{scope['lark_profile']}` {action}；"
                       '保留已有内容和进度。')
        self.command = f'/goal scope-confirm {token}'
        super().__init__(self.prompt)


def confirm(row: dict, scope: dict, given: str | None) -> None:
    payload = json.dumps([row['id'], row['session_key'], row['run_version'], row['updated_at'], scope], sort_keys=True)
    token = hmac.new(_SCOPE_KEY, payload.encode(), hashlib.sha256).hexdigest()
    if not given or not hmac.compare_digest(given, token):
        raise ScopeOffer(scope, token)


def _returned(event: dict) -> bool:
    output = event.get('detail') or event.get('preview') or ''
    return (event.get('ok') is True and isinstance(output, str)
            and bool(re.match(r'\s*\{\s*"ok"\s*:\s*true\s*[,}]', output)))


def _scope(args: dict) -> tuple[str, str, str] | None:
    options = args.get('table_options')
    if args.get('operation') != 'table' or not isinstance(options, dict):
        return None
    base, table, profile = options.get('base-token'), options.get('table-id'), args.get('profile')
    if all(isinstance(value, str) for value in (base, table, profile)):
        if (re.fullmatch(r'[A-Za-z0-9]{1,128}', base) and re.fullmatch(r'tbl[A-Za-z0-9]{1,125}', table)
                and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', profile)):
            return base, table, profile
    return None


def _events(key: str, turn_id: int) -> list[dict]:
    return [event for event in session_store.load_turn_events(key, turn_id) or []
            if isinstance(event, dict) and event.get('name') == goal_lark.TOOL and event.get('type') == 'tool'
            and event.get('parent_id') is None and isinstance(event.get('input'), dict)]


def _previous_writes(key: str, turn_id: int, target: tuple[str, str, str]) -> set[str]:
    engine = session_store.engine_context(key)
    floor = engine.get('floor', 0) if engine.get('carry') else max(engine.get('cutoff', 0), engine.get('floor', 0))
    history = session_store.recent_manual_tool_inputs(key, goal_lark.TOOL, floor=floor,
                                                    before_id=turn_id, accept_result=_returned)
    return {args['table_command'] for args in history if args.get('table_command') in _WRITES
            and _scope(args) == target}


def _resolved_link(events: list[dict], target: tuple[str, str, str]) -> str | None:
    base, table, profile = target
    for event in events:
        args = event['input']
        if args.get('table_command') != 'base.url-resolve' or args.get('profile') != profile or not _returned(event):
            continue
        url = goal_lark._input_url(args)
        if not isinstance(url, str) or not (parts := goal_lark._target(url)) or parts[2] != table:
            continue
        if parts[1] == f'/base/{base}':
            return url
        if parts[1].startswith('/wiki/'):
            try:
                answer = json.loads(event.get('detail') or event.get('preview') or '{}').get('data') or {}
            except (ValueError, TypeError, AttributeError):
                continue
            if isinstance(answer, dict) and (answer.get('base_token'), answer.get('table_id')) == (base, table):
                return url
    return None


def recover(row: dict, state: dict) -> dict | None:
    if state.get('lark_base') or not (turn_id := state.get('turn_id')):
        return None
    key = row['session_key']
    events = _events(key, turn_id)
    blocked = [event['input'] for event in events if event['input'].get('table_command') in _WRITES
               and (event.get('detail') or event.get('preview')) == _SCOPE_DENIAL]
    if not blocked:
        return None
    origin = session_store.approval_origin(key, turn_id, 0) or {}
    if (row['status'] != 'paused' or state.get('steps') != 1 or not tasks.is_inline_goal(row) or row['origin'] != 'chat'
            or row['dispatch_platform'] != 'web' or origin.get('session') != key
            or origin.get('inline_goal_id') != row['id'] or origin.get('inline_goal_run') != row['run_version']
            or any(origin.get(flag) for flag in ('cross_session_delivery', 'remote_brain', 'denied'))):
        raise ValueError(_CANNOT_RECOVER)
    targets = {_scope(args) for args in blocked}
    read = {_scope(e['input']) for e in events if _returned(e)
            and e['input'].get('table_command') in ('base.record-list', 'base.record-get')}
    if None in targets or len(targets) != 1 or targets != read:
        raise ValueError(_CANNOT_RECOVER)
    target = next(iter(targets))
    commands = {args['table_command'] for args in blocked}
    if not commands <= _previous_writes(key, turn_id, target) or not (url := _resolved_link(events, target)):
        raise ValueError(_CANNOT_RECOVER)
    # 只保存当前绑定的身份摘要；续跑定位和真正写入都必须重新校验。
    account = lark_accounts.select(lark_accounts.for_session(key), target[2], write=True)
    return {'lark_base': url, 'lark_profile': target[2], 'lark_resume_base': target[0],
            'lark_resume_commands': sorted(commands), 'lark_resume_identity': account['identity']}
