"""为飞书表格持续目标保留可定位对象；预检只读，不扩大原轮权限。"""
from __future__ import annotations

import json
import re
from fnmatch import fnmatchcase
from urllib.parse import parse_qs, urlsplit

TOOL = "mcp__vococo__lark_document"
_URL = re.compile(r"https://[^\s<>()\[\]\"'，。；、]+", re.IGNORECASE)
_FOLLOWUP = re.compile(r"继续|回填|补齐|补全|补充")
_LARK = re.compile(r"飞书|多维表格")
_SKIP = re.compile(r'只(?:在|整理|处理)?本地|(?:不要|别|先不|不许).{0,8}(?:飞书|表格)|(?:飞书|表格).{0,8}(?:别碰|不要动|先不动)')
_ACCOUNT = re.compile(r'(?:profile\s*[=:：]\s*|飞书账号\s*[:：]\s*|用\s+)([A-Za-z0-9][A-Za-z0-9_.-]{0,62})(?![A-Za-z0-9_.-])')
_RECORD_READS = {'base.record-list', 'base.record-get'}
_RECORD_WRITES = {'base.record-batch-update', 'base.record-upload-attachment'}
_RECORD_ACTIONS = _RECORD_READS | _RECORD_WRITES | {'base.record-batch-create', 'base.record-remove-attachment'}


def _target(url: str) -> tuple[str, str, str] | None:
    from ..tools.lark_tables import _validate_url

    try:
        _validate_url(url, base=True)
        parsed = urlsplit(url)
        table = parse_qs(parsed.query).get("table")
    except ValueError:
        return None
    # 只保留明确指定表的链接，不把工作簿默认首表猜成写入目标。
    return (parsed.hostname, parsed.path.rstrip('/'), table[0]) if table else None


def _input_url(args: dict) -> str:
    if args.get("operation") == "fetch":
        return args.get("doc") or ""
    if args.get("operation") == "table" and args.get("table_command") == "base.url-resolve":
        options = args.get("table_options")
        return (options.get("url") or "") if isinstance(options, dict) else ""
    return ""


def mentions_lark(text: str) -> bool:
    return bool(_LARK.search(text))


def _credible_reference(event: dict) -> bool:
    text = event.get('detail') or event.get('preview') or ''
    if event['input'].get('operation') == 'fetch' and text == '只接受飞书 HTTPS 文档链接或字母数字 token':
        return True  # 记住明确送错入口的链接，不把它宣称为曾经读通。
    record_action = event['input'].get('table_command') in _RECORD_ACTIONS
    if record_action and event.get('ok') is not True:
        return False
    try:
        result = json.loads(text)
    except (TypeError, ValueError):
        # 时间线只存开头的工具回执；不从表格单元格正文判断是否成功。
        return bool(record_action and isinstance(text, str) and re.match(r'\s*\{\s*"ok"\s*:\s*true\s*,', text))
    return isinstance(result, dict) and result.get('ok') is True


def _history(key: str) -> list[tuple[str, list[dict]]]:
    from ..memory import session_store

    engine = session_store.engine_context(key)
    floor = engine.get('floor', 0) if engine.get('carry') else max(engine.get('cutoff', 0), engine.get('floor', 0))
    return session_store.recent_manual_tool_turns(key, TOOL, floor=floor, accept_result=_credible_reference)


def _record_scope(args: dict) -> tuple[str, str, str | None] | None:
    options = args.get('table_options')
    if args.get('operation') != 'table' or not isinstance(options, dict):
        return None
    base, table, profile = options.get('base-token'), options.get('table-id'), args.get('profile')
    if (isinstance(base, str) and re.fullmatch(r'[A-Za-z0-9]{1,128}', base)
            and isinstance(table, str) and re.fullmatch(r'tbl[A-Za-z0-9]{1,125}', table)
            and (profile is None or isinstance(profile, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,62}', profile))):
        return base, table, profile
    return None


def _resolved_wiki(event: dict, base: str, table: str) -> str | None:
    if event['input'].get('table_command') != 'base.url-resolve' or event.get('ok') is not True:
        return None
    url = _input_url(event['input'])
    target = _target(url) if isinstance(url, str) else None
    if not target or not target[1].startswith('/wiki/') or target[2] != table:
        return None
    try:
        data = json.loads(event.get('detail') or event.get('preview') or '').get('data')
    except (ValueError, TypeError, AttributeError):
        return None
    return url if isinstance(data, dict) and (data.get('base_token'), data.get('table_id')) == (base, table) else None


def _confirmed_link(turns: list[tuple[str, list[dict]]], selected: tuple[str, str, str | None]) -> str | None:
    base, table, prior_profile = selected
    direct, wiki = {}, {}
    for answer, events in turns:
        inputs = [event['input'] for event in events if event['input'].get('profile') == prior_profile]
        candidates = [_input_url(args) for args in inputs]
        commands = {args.get('table_command') for args in inputs if _record_scope(args) == selected}
        if commands & _RECORD_READS and commands & _RECORD_WRITES:
            # 正文只提供入口地址，表和账号完全由同一真人轮的成功工具回执约束。
            candidates.extend(_URL.findall(answer))
        for url in candidates:
            if isinstance(url, str) and (target := _target(url)) and target[1:] == (f'/base/{base}', table):
                direct[target] = url
        for event in events:
            if event['input'].get('profile') == prior_profile and (url := _resolved_wiki(event, base, table)):
                wiki[_target(url)] = url
    links = direct or wiki  # 两种已核实入口等价；优先用能直接核对工作簿 ID 的直链。
    return next(iter(links.values())) if len(links) == 1 else None


def _confirmed_table(key: str, turns: list[tuple[str, list[dict]]], profile: str | None) -> tuple[str, str] | None:
    activity = [event['input'] for _, events in turns for event in events
                if event['input'].get('table_command') in _RECORD_ACTIONS]
    scopes = {_record_scope(args) for args in activity}
    if None in scopes or len(scopes) != 1 or not any(args['table_command'] in _RECORD_READS for args in activity):
        return None
    selected = next(iter(scopes))
    account = selected[2]
    if account is None:
        from . import lark_accounts

        bound = lark_accounts.for_session(key) or []
        if len(bound) != 1:
            return None
        account = bound[0]['profile']
    if profile is not None and profile != account:
        return None
    if url := _confirmed_link(turns, selected):
        return url, account
    return None


def local_only(objective: str) -> bool:
    return bool(_SKIP.search(objective))


def document_goal(objective: str) -> bool:
    return bool(re.search(r'飞书(?:云)?文档|云文档', objective)
                or any('/docx/' in link for link in _URL.findall(objective)))


def needs_target(objective: str, scope: str) -> bool:
    if local_only(objective):
        return False
    links = _URL.findall(objective)
    if any(_target(link) for link in links):
        return True
    if document_goal(objective):
        return False  # 文档内的表不等于多维表格，不引用历史 Base 写入范围。
    product_fields = '产品' in objective and '字段' in objective
    return bool(('表' in objective and mentions_lark(objective))
                or (_FOLLOWUP.search(objective) and '图片' in objective and ('资料' in objective or product_fields)
                    and '本地' not in objective and mentions_lark(scope)))


def field_only(objective: str) -> bool:
    return bool(re.search(r'字段|选项', objective) and re.search(r'只读|列出|查看|核对', objective)
                and not re.search(r'回填|补齐|补充|写入|写回|更新|修改|删除|上传|追加|插入|替换|编辑', objective))


def find_target(key: str, objective: str, scope: str) -> tuple[str, str | None] | None:
    if not needs_target(objective, scope):
        return None
    explicit = _URL.findall(objective)
    turns = _history(key)
    history = [event['input'] for _, events in turns for event in events]
    named = _ACCOUNT.search(objective)
    if not explicit and any(args.get('table_command') in _RECORD_ACTIONS for args in history):
        return _confirmed_table(key, turns, named[1] if named else None)
    links = explicit or [_input_url(args) for args in history]
    targets = {target: link for link in links if isinstance(link, str) and (target := _target(link))}
    if len(targets) != 1:
        return None
    target, url = next(iter(targets.items()))
    if named:
        return url, named[1]
    profiles = {profile for args in history if isinstance(link := _input_url(args), str) and _target(link) == target
                and isinstance(profile := args.get('profile'), str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,63}', profile)}
    return url, next(iter(profiles)) if len(profiles) == 1 else None


def tool_denied(patterns) -> bool:
    return any(pattern == 'mcp__vococo' or fnmatchcase(TOOL, pattern) or fnmatchcase('lark_document', pattern)
               for pattern in patterns)


def _can_probe(key: str, url: str, profile: str | None) -> bool:
    from ..gateway import settings_store
    from ..memory import agents, session_store
    from ..tools import danger
    from . import tasks

    access = session_store.active_source_access(key)
    denied = (*(agents.runtime_for_session(key).get('disallowed_tools') or ()), *(access.get('denied') or ()))
    if (danger.current_session_key() != key or not _target(url) or not settings_store.vococo_enabled()
            or not access.get('inline_goal_id') or access.get('remote_brain') or access.get('cross_session_delivery')
            or tool_denied(denied)):
        return False
    task = tasks.get(access['inline_goal_id'])
    if (not task or not tasks.is_inline_goal(task) or task['session_key'] != key or task['status'] != 'running'
            or task['origin'] != 'chat' or task['dispatch_platform'] != 'web'
            or task['run_version'] != access.get('inline_goal_run')):
        return False
    goal = tasks.goal_state(task)
    if goal.get('lark_base') != url or goal.get('lark_profile') != profile:
        return False
    if identity := goal.get('lark_resume_identity'):
        from . import lark_accounts

        account = lark_accounts.select(lark_accounts.for_session(key), profile, write=True)
        return bool(account and account['identity'] == identity)
    return True


async def probe(key: str, url: str, profile: str | None = None) -> dict:
    from ..tools import lark_documents
    from .goal_review import safe_excerpt

    if not _can_probe(key, url, profile):
        raise ValueError('当前目标没有获准使用绑定飞书表格入口，未发起预检。')
    result = await lark_documents.execute(args_for(url, profile))
    text = result['content'][0]['text']
    if result.get('isError'):
        raise ValueError('飞书多维表格预检失败：' + safe_excerpt(text, 360, lark=True))
    payload = json.loads(text)
    data = payload.get('data') or {}
    base, table = data.get('base_token'), data.get('table_id')
    _, path, expected_table = _target(url)
    if (not isinstance(base, str) or not re.fullmatch(r'[A-Za-z0-9]+', base)
            or table != expected_table or (path.startswith('/base/') and path != f'/base/{base}')):
        raise ValueError('飞书预检未返回原链接指定的表，未继续。')
    return {'base-token': base, 'table-id': table}


def args_for(url: str, profile: str | None = None) -> dict:
    args = {'operation': 'table', 'table_command': 'base.url-resolve', 'table_options': {'url': url}}
    if profile:
        args['profile'] = profile
    return args


def guidance(target: str, resolved: dict, profile: str | None, *, fields_only: bool = False) -> str:
    command = 'base.field-list' if fields_only else 'base.record-list'
    return ('\n宿主已用本会话绑定账号实际解析以下多维表格（只定位，不等于读记录或写入）：'
            + json.dumps({'url': target, 'profile': profile, **resolved}, ensure_ascii=False)
            + f'。先调用 mcp__vococo__lark_document（operation=table，table_command={command}，'
            'table_options 使用上面的 base-token/table-id；如提供了 profile，按原样传）读取现值。'
            '只有用户目标明确要求写入才可写，且写后读回。不要用普通文档 fetch 或 Bash 代替，'
            '也不要在没实际调用时断言飞书不可用。')
