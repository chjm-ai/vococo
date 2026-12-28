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
        labels = {'base.record-upload-attachment': '给空附件栏追加图片', 'base.record-batch-update': '补齐空白字段'}
        action = '、'.join(labels[command] for command in scope['lark_resume_commands'])
        self.prompt = (f"已核对原目标的[飞书表]({scope['lark_base']})。将用账号 `{scope['lark_profile']}` {action}；"
                       '保留已有内容和进度。')
        if scope.get('legacy_identity_unverified'):
            self.prompt += '旧记录无法证明登录身份未变。确认只授权当前绑定身份，不能沿用旧授权。'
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


def _confirmed_scope(key: str, target: tuple, commands: set[str], url: str, *, binding: str | None = None) -> dict:
    account = lark_accounts.select(lark_accounts.for_session(key), target[2], write=True)
    if binding is not None and binding != lark_accounts.scope_binding(account):
        raise ValueError('核对目标表后，绑定的飞书登录身份已变化；未恢复写入。')
    return {'lark_base': url, 'lark_profile': target[2], 'lark_resume_base': target[0],
            'lark_resume_commands': sorted(commands), 'lark_resume_identity': account['identity']}


def _from_receipts(key: str, state: dict) -> dict:
    entries = state.get('lark_scope_receipts') or []
    if len(entries) > 24:
        raise ValueError(_CANNOT_RECOVER)

    def target(entry):
        return tuple(entry[k] for k in ('base', 'table', 'profile', 'binding'))

    blocked = [entry for entry in entries if entry['rejected'] and entry['command'] in _WRITES]
    targets = {target(entry) for entry in blocked}
    reads = {target(entry) for entry in entries
             if not entry['rejected'] and entry['command'] in ('base.record-list', 'base.record-get')}
    if len(targets) != 1 or targets != reads:
        raise ValueError(_CANNOT_RECOVER)
    scope = next(iter(targets))
    if url := state.get('lark_base'):
        resolved = state.get('lark_resolved') or {}
        if ((resolved.get('base-token'), resolved.get('table-id')) != scope[:2]
                or state.get('lark_profile') not in (None, scope[2]) or state.get('lark_resume_commands')):
            raise ValueError(_CANNOT_RECOVER)
    else:
        located = state.get('lark_scope_links') or []
        if len(located) > 24:
            raise ValueError(_CANNOT_RECOVER)
        urls = {entry['url'] for entry in (*entries, *located)
                if not entry['rejected'] and entry['command'] == 'base.url-resolve' and target(entry) == scope}
        links = {goal_lark._target(link): link for link in urls}
        if None in links or len(links) != 1:
            raise ValueError(_CANNOT_RECOVER)
        url = next(iter(links.values()))
    return _confirmed_scope(key, scope, {entry['command'] for entry in blocked}, url, binding=scope[3])


def recover(row: dict, state: dict) -> dict | None:
    pending = state.get('lark_scope_pending')
    if (state.get('lark_base') and not pending) or not (turn_id := state.get('turn_id')):
        return None
    key = row['session_key']
    events = [] if pending else _events(key, turn_id)
    blocked = [event['input'] for event in events if event['input'].get('table_command') in _WRITES
               and (event.get('detail') or event.get('preview')) == _SCOPE_DENIAL]
    if not pending and not blocked:
        return None
    origin = session_store.approval_origin(key, turn_id, 0) or {}
    if (row['status'] != 'paused' or (not pending and state.get('steps') != 1)
            or not tasks.is_inline_goal(row) or row['origin'] != 'chat' or row['dispatch_platform'] != 'web'
            or origin.get('session') != key or origin.get('inline_goal_id') != row['id']
            or origin.get('inline_goal_run') != row['run_version']
            or origin.get('cross_session_delivery') or origin.get('remote_brain')
            or goal_lark.tool_denied(origin.get('denied') or ())):
        raise ValueError(_CANNOT_RECOVER)
    if pending:
        return _from_receipts(key, state)
    targets = {_scope(args) for args in blocked}
    reads = {_scope(e['input']) for e in events if _returned(e)
             and e['input'].get('table_command') in ('base.record-list', 'base.record-get')}
    if None in targets or len(targets) != 1 or targets != reads:
        raise ValueError(_CANNOT_RECOVER)
    target = next(iter(targets))
    commands = {args['table_command'] for args in blocked}
    if not (url := _resolved_link(events, target)) or not commands <= _previous_writes(key, turn_id, target):
        raise ValueError(_CANNOT_RECOVER)
    # 旧版只有账号名，不把它当登录身份证明；必须明确由真人确认当前绑定。
    return {**_confirmed_scope(key, target, commands, url), 'legacy_identity_unverified': True}
