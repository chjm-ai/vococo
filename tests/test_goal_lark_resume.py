import json

import pytest

from vococo import config
from vococo.core import goal_lark_resume, goal_lark_writes, goals, lark_accounts, task_runner, tasks
from vococo.gateway.adapters.base import Incoming
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner
from vococo.memory import session_store
from vococo.tools import danger

KEY = 'web:yxx-resume'
URL = 'https://team.feishu.cn/base/BaseObjectABC123?table=tblA&view=vewA'
TARGET = {'base-token': 'BaseObjectABC123', 'table-id': 'tblA'}
UPLOAD = 'base.record-upload-attachment'
DENIAL = '未在持续目标已确认的表格和账号范围内，未写入飞书。'


@pytest.fixture(autouse=True)
def isolated_tasks(isolated, monkeypatch):
    monkeypatch.setattr(tasks, '_DB', None)
    yield
    if tasks._DB:
        tasks._DB.close()


def tool(command, *, profile='yxx', detail='{"ok":true,"data":{}}', options=None):
    return {'type': 'tool', 'name': 'mcp__vococo__lark_document', 'ok': True, 'detail': detail,
            'input': {'operation': 'table', 'profile': profile, 'table_command': command,
                      'table_options': options if options is not None else TARGET}}


def paused(*, history=True, history_profile='yxx', mixed=False, structured=False, locked=False,
           wrong_resolution=False):
    if history:
        manual = session_store.start_turn(KEY, '把图上传到飞书')
        session_store.finish_turn(manual, '已上传', session_key=KEY, events=[tool(UPLOAD, profile=history_profile)])
    _, state = goals.parse('补齐')
    state.update(inline=True, model=config.MODEL, paused_sdk='prior-sdk', steps=1, used=123)
    if structured:
        state.update(lark_scope_pending=True, steps=2)
    if locked:
        state.update(lark_base=URL, lark_profile='yxx', lark_resolved=TARGET)
    task = tasks.create('图片', '补齐', origin='chat', dispatch_platform='web', kind='goal', goal=state,
                        source_session_key=KEY, source_access={'session': KEY, 'mode': 'standard'})
    assert tasks.set_status(task['id'], 'running')
    running = tasks.get(task['id'])
    tid = session_store.start_turn(KEY, '', source_access={'session': KEY, 'inline_goal_id': task['id'],
                                                         'inline_goal_run': running['run_version'],
                                                         'denied': ['Bash'] if structured else []})
    resolution = json.dumps({'ok': True, 'data': {'base_token': TARGET['base-token'],
                                                  'table_id': 'tblWrong' if wrong_resolution else TARGET['table-id']}})
    if structured:
        proof = {'base': TARGET['base-token'], 'table': TARGET['table-id'], 'profile': 'yxx',
                 'binding': lark_accounts.scope_binding({'identity': 'fixture'}), 'rejected': False}
        state['lark_scope_receipts'] = [{**proof, 'command': 'base.record-list'},
                                        {**proof, 'command': UPLOAD, 'rejected': True}]
        if not wrong_resolution:
            state['lark_scope_links'] = [{**proof, 'command': 'base.url-resolve', 'url': URL}]
        if mixed:
            state['lark_scope_receipts'].append({**proof, 'command': 'base.record-list', 'table': 'tblB'})
        events = []  # 新路径不能依赖容量受限的展示时间线。
    else:
        events = [tool('base.url-resolve', options={'url': URL}, detail=resolution), tool('base.record-list'),
                  tool(UPLOAD, detail=DENIAL)]
        if mixed:
            events.append(tool('base.record-list', options={**TARGET, 'table-id': 'tblB'}))
    session_store.finish_turn(tid, '已保存已做的图片', session_key=KEY, events=events)
    state['turn_id'] = tid
    state['waiting'] = True
    assert tasks.finish_goal_segment(running, state, 'paused', '', '未锁定表格')
    return tasks.get(task['id'])


@pytest.mark.anyio
@pytest.mark.parametrize('mode', ['legacy', 'discovered', 'locked'])
async def test_human_continue_restores_same_goal_without_running_tools(isolated, monkeypatch, mode):
    row = paused(history=mode == 'legacy', structured=mode != 'legacy', locked=mode == 'locked')
    monkeypatch.setattr(lark_accounts, 'for_session', lambda key: [
        {'profile': 'yxx', 'access': 'write', 'identity': 'fixture'}] if key == KEY else [])
    queued, cards = [], []
    monkeypatch.setattr(task_runner, '_maybe_start_next', lambda: queued.append(row['id']))
    adapter = WebAdapter()

    async def present_choice(chat_id, choice):
        assert chat_id == 'yxx-resume'
        cards.append(choice)

    monkeypatch.setattr(adapter, 'present_choice', present_choice)
    runner = GatewayRunner([adapter])
    automatic = Incoming('web', 'yxx-resume', '继续', manual_web=True, source_access={'cross_session_delivery': True})
    assert '已暂停' in await runner._handle(adapter, automatic)
    assert not queued and tasks.get(row['id'])['status'] == 'paused'
    manual = Incoming('web', 'yxx-resume', '继续', manual_web=True)
    assert '继续此目标' in await runner._handle(adapter, manual)
    assert len(cards) == 1 and 'yxx' in cards[0].prompt
    assert not queued and tasks.get(row['id'])['status'] == 'paused'
    confirm = Incoming('web', 'yxx-resume', cards[0].options[0][0], manual_web=True)
    assert '继续原目标' in await runner._handle(adapter, confirm)
    current = tasks.get(row['id'])
    state = tasks.goal_state(current)
    assert current['status'] == 'queued' and queued == [row['id']]
    assert (state['lark_base'], state['lark_profile'], state['lark_resume_commands']) == (URL, 'yxx', [UPLOAD])
    assert state['used'] == 123 and state['turn_id'] == tasks.goal_state(row)['turn_id']
    assert state['resume_generation'] == 1 and 'lark_scope_pending' not in state
    assert state.get('lark_resolved') == (TARGET if mode == 'locked' else None)
    assert '仍在执行' in await runner._handle(adapter, manual)
    assert queued == [row['id']]


def test_old_confirmation_cannot_authorize_a_rebound_account(isolated, monkeypatch):
    row = paused()
    account = {'profile': 'yxx', 'access': 'write', 'identity': 'original'}
    monkeypatch.setattr(lark_accounts, 'for_session', lambda _: [account])
    state = tasks.goal_state(row)
    scope = goal_lark_resume.recover(row, state)
    with pytest.raises(goal_lark_resume.ScopeOffer) as first:
        goal_lark_resume.confirm(row, scope, None)
    old_token = first.value.command.rsplit(' ', 1)[-1]
    account['identity'] = 'different-login'
    new_scope = goal_lark_resume.recover(row, state)
    with pytest.raises(goal_lark_resume.ScopeOffer):
        goal_lark_resume.confirm(row, new_scope, old_token)
    assert tasks.get(row['id'])['status'] == 'paused'


@pytest.mark.parametrize('case', ['no-proof', 'wrong-account', 'multiple-tables', 'readonly'])
def test_missing_or_conflicting_proof_leaves_original_goal_paused(isolated, monkeypatch, case):
    row = paused(history=case != 'no-proof', history_profile='other' if case == 'wrong-account' else 'yxx',
                 mixed=case == 'multiple-tables')
    monkeypatch.setattr(lark_accounts, 'for_session', lambda _: [
        {'profile': 'yxx', 'access': 'read' if case == 'readonly' else 'write', 'identity': 'fixture'}])
    with pytest.raises(ValueError):
        goal_lark_resume.recover(row, tasks.goal_state(row))
    assert tasks.get(row['id'])['status'] == 'paused'


@pytest.mark.parametrize('case', ['wrong-resolution', 'two-tables', 'readonly', 'rebound-before-offer'])
def test_structured_scope_needs_unique_verified_target_and_write_account(isolated, monkeypatch, case):
    row = paused(history=False, structured=True, mixed=case == 'two-tables', wrong_resolution=case == 'wrong-resolution')
    identity = 'different-login' if case == 'rebound-before-offer' else 'fixture'
    monkeypatch.setattr(lark_accounts, 'for_session', lambda _: [
        {'profile': 'yxx', 'access': 'read' if case == 'readonly' else 'write', 'identity': identity}])
    with pytest.raises(ValueError):
        goal_lark_resume.recover(row, tasks.goal_state(row))
    assert not tasks.resume_paused_goal(row)
    assert tasks.get(row['id'])['status'] == 'paused'


@pytest.mark.anyio
async def test_recovered_scope_does_not_allow_other_write_login_or_duplicate(isolated, monkeypatch):
    row = paused()
    monkeypatch.setattr(lark_accounts, 'for_session', lambda _: [
        {'profile': 'yxx', 'access': 'write', 'identity': 'original'}])
    scope = goal_lark_resume.recover(row, tasks.goal_state(row))
    assert tasks.resume_paused_goal(row, recovered_scope=scope)
    assert tasks.set_status(row['id'], 'running')
    running = tasks.get(row['id'])
    goal = tasks.goal_state(running)
    goal['lark_resolved'] = TARGET
    assert tasks.bind_goal_reply(running, goal)
    session_store.start_turn(KEY, '', source_access={'inline_goal_id': row['id'],
                                                    'inline_goal_run': running['run_version']})
    args = {'operation': 'table', 'table_command': UPLOAD, 'profile': 'yxx',
            'table_options': {**TARGET, 'record-id': 'recA', 'field-id': 'fldA'}}
    guard = goal_lark_writes.for_write(KEY, args, b'image', account={'identity': 'original', 'profile': 'yxx'})
    assert guard and guard.empty_attachment_only

    async def occupied(record_id):
        return {'ok': True, 'data': {'record_id_list': [record_id], 'fields': ['成衣图'],
                                     'field_id_list': ['fldA'], 'data': [[[{'file_token': 'oldImage'}]]]}}

    with pytest.raises(ValueError, match='现值非空'):
        await guard.preflight(occupied)
    with pytest.raises(ValueError, match='不能写入其他飞书文档'):
        goal_lark_writes.reject_document_write(KEY)
    with pytest.raises(ValueError, match='超出续办'):
        goal_lark_writes.for_write(KEY, args, b'image', account={'identity': 'other'})
    with pytest.raises(ValueError, match='超出续办'):
        goal_lark_writes.for_write(KEY, {**args, 'table_command': 'base.record-batch-update'}, None,
                                   account={'identity': 'original', 'profile': 'yxx'})
