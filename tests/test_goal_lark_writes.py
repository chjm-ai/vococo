"""用真实回执形状的隔离表测试，不触达飞书。"""
import asyncio
import json
import time
from contextvars import ContextVar

import pytest

from vococo.core import goal_lark, goal_lark_writes, goal_review, goals, tasks
from vococo.core.agent import ToolInput
from vococo.core.lark_errors import error_info
from vococo.core.turn_types import ToolFinished
from vococo.memory import session_store
from vococo.tools import lark_documents

KEY = 'web:fixture-lark'
TARGET = {'base-token': 'baseFixture0123', 'table-id': 'tblFixture'}


@pytest.fixture
def anyio_backend():
    return 'asyncio'


def snapshot(records):
    return {'ok': True, 'data': {'has_more': False, 'record_id_list': list(records),
                                 'fields': ['布号', '图片原址', '备注'],
                                 'field_id_list': ['fldCode', 'fldImage', 'fldNotes'],
                                 'data': [[*row, None] for row in records.values()]}}


def update(rid, value='已核素材'):
    return {'operation': 'table', 'table_command': 'base.record-batch-update', 'table_options': {
        **TARGET, 'json': {'update_records': {rid: {'图片原址': value}}}}}


def _goal(objective, key=KEY, **state):
    row = tasks.create('目标', objective, origin='chat', kind='goal', source_session_key=key,
                       goal={'inline': True, 'lark_resolved': TARGET, 'deadline': time.time() + 60} | state)
    assert tasks.set_status(row['id'], 'running')
    session_store.start_turn(key, '', source_access={'inline_goal_id': row['id'], 'inline_goal_run': 1})
    return row['id']


@pytest.fixture
def connector(isolated, monkeypatch):
    monkeypatch.setattr(tasks, '_DB', None)
    table = {'recA': ['W016', None], 'recB': ['W018', None], 'recBlank': [None, None], 'recOutside': ['W099', None]}
    writes, prompts = [], []
    scenario = {'deny': False, 'timeout': False, 'race': False}

    async def fake_cli(argv, content, image=None, *, account, write, **_):
        if not write:
            rid = next(opt.split('=', 1)[1] for opt in argv if opt.startswith('--record-id='))
            return snapshot({rid: table[rid]})
        await asyncio.sleep(0)
        if '+record-upload-attachment' in argv:
            writes.append('recA')
            if not scenario.get('missing_attachment'):
                table['recA'][1].append({'file_token': 'new-token'})
            return {'ok': True, 'data': {'attachments': {'recA': {'fldImage': [{'file_token': 'new-token'}]}}}}
        payload = json.loads(next(opt.split('=', 1)[1] for opt in argv if opt.startswith('--json=')))
        for rid, value in payload['update_records'].items():
            table[rid][1] = value['图片原址']
            writes.append(rid)
        if scenario['timeout']:
            raise TimeoutError
        return {'ok': True}

    async def approval(*_, receipt, **kwargs):
        prompts.append(kwargs.get('force_prompt', False))
        if scenario['deny']:
            receipt.notice_id = 'fixture-notice'
            receipt.decision = 'timeout'
            return False
        if scenario['race']:
            table['recA'][1] = '外部先写入'
        receipt.decision = 'approved_once'
        return True

    monkeypatch.setattr(lark_documents.lark_accounts, 'session_key', lambda: KEY)
    monkeypatch.setattr(lark_documents, '_managed_account', lambda *_, **__: {'identity': 'test', 'profile': 'test'})
    monkeypatch.setattr(lark_documents, 'run_cli', fake_cli)
    monkeypatch.setattr(lark_documents.danger, 'require_approval', approval)
    yield table, writes, prompts, scenario
    if tasks._DB:
        tasks._DB.close()


@pytest.mark.anyio
@pytest.mark.parametrize('wording,locked,code', [
    ('把所有产品的图片和字段都补齐完整', False, 'goal_scope_missing'),
    ('按刚才核实的资料把它办完', False, 'goal_scope_missing'),
    ('按刚才核实的资料把它办完', True, 'goal_write_intent_unconfirmed'),
    ('只核对飞书表，不要改动', False, 'goal_read_only'),
    ('核对飞书表的字段和选项', False, 'goal_read_only'),
    ('补齐产品图源，只在本地处理', True, 'goal_read_only'),
])
async def test_flybook_scope_receipt_pauses_without_submitting(connector, wording, locked, code):
    _goal(wording, lark_resolved=TARGET if locked else None, lark_profile='test',
          lark_field_only=goal_lark.field_only(wording))
    _, writes, prompts, _ = connector
    args = update('recA')
    reply = await lark_documents.execute(args)
    text = reply['content'][0]['text']
    assert reply['isError'] and error_info(text)['code'] == code
    assert writes == prompts == []
    _, state = goals.parse(wording)
    state.update(inline=True, turn_id=1)
    evidence = goals.Evidence(state['criterion'])
    evidence.observe(ToolInput(goal_lark.TOOL, 'attempt', args))
    evidence.observe(ToolFinished(goal_lark.TOOL, False, text, 'attempt'))
    status, _ = goals.checkpoint(state, evidence, '', 0, blocked=False, reviewed=True)
    assert (status == 'paused') == (code != 'goal_read_only')
    if code == 'goal_read_only':
        doc = await lark_documents.execute({'operation': 'update', 'doc': 'docFixture', 'content': '不要提交'})
        assert error_info(doc['content'][0]['text'])['code'] == code
        assert writes == prompts == []


@pytest.mark.anyio
async def test_scope_proof_uses_selected_identity_with_custom_acceptance(connector):
    _goal('按刚才核实的资料把它办完', lark_resolved=None)
    read = {'operation': 'table', 'table_command': 'base.record-get',
            'table_options': {**TARGET, 'record-id': 'recA'}}
    state = goals.parse('把缺失数据处理好')[1]
    state.update(inline=True, turn_id=1, criterion={'auto': False})
    evidence = goals.Evidence(state['criterion'])
    for tool_id, args in [('read', read), ('write', update('recA'))]:
        result = await lark_documents.execute(args)  # 两个调用都省略 profile，宿主选中同一账号。
        text = result['content'][0]['text']
        evidence.observe(ToolInput(goal_lark.TOOL, tool_id, args))
        evidence.observe(ToolFinished(goal_lark.TOOL, not result['isError'], text, tool_id))
    assert goals.checkpoint(state, evidence, '', 0, blocked=False)[0] == 'paused'
    seen = state['lark_scope_receipts']
    assert len(seen) == 2 and seen[0]['binding'] == seen[1]['binding'] and seen[1]['profile'] == 'test'
    assert not seen[0]['rejected'] and seen[1]['rejected']


@pytest.mark.anyio
async def test_scope_compares_selected_profile_not_omitted_argument(connector):
    _goal('补齐产品图源', lark_profile='test')
    _, writes, _, _ = connector
    wrong = update('recA')
    wrong['table_options']['table-id'] = 'tblDifferent'
    denied = await lark_documents.execute(wrong)
    assert error_info(denied['content'][0]['text'])['code'] == 'goal_scope_mismatch'
    assert not (await lark_documents.execute(update('recA')))['isError']
    assert not (await lark_documents.execute({**update('recB'), 'profile': 'test'}))['isError']
    assert writes == ['recA', 'recB']


@pytest.mark.anyio
async def test_product_scope_protects_blank_and_outside_rows_and_single_cell(connector):
    gid = _goal('在 W014–W044 只补一个有来源的字段')
    _, writes, _, _ = connector
    assert (await lark_documents.execute(update('recBlank')))['isError']
    assert (await lark_documents.execute(update('recOutside')))['isError']
    assert (await lark_documents.execute(update('recA', '')))['isError']
    assert not (await lark_documents.execute(update('recA')))['isError']
    assert goal_lark_writes.verified_single(gid, '只补一个有来源的字段')
    assert (await lark_documents.execute(update('recB')))['isError']
    assert writes == ['recA']


@pytest.mark.anyio
async def test_timeout_does_not_replay_write_but_other_row_can_continue(connector):
    gid = _goal('补齐产品图源')
    table, writes, _, scenario = connector
    scenario['timeout'] = True
    assert (await lark_documents.execute(update('recA')))['isError']
    scenario['timeout'] = False
    assert (await lark_documents.execute(update('recA', '不同来源')))['isError']
    assert not (await lark_documents.execute(update('recB')))['isError']
    assert {row['status'] for row in goal_lark_writes.journal(gid)} == {'unconfirmed', 'verified'}
    read = {'operation': 'table', 'table_command': 'base.record-get',
            'table_options': {**TARGET, 'record-id': 'recA'}}
    table['recA'][1] = None  # 模拟写入尚不可见：不因回读为空而重试。
    assert not (await lark_documents.execute(read))['isError']
    assert goal_lark_writes.waiting_for_write(gid)
    table['recA'][1] = '已核素材'
    assert not (await lark_documents.execute(read))['isError']
    assert not goal_lark_writes.waiting_for_write(gid)
    assert (await lark_documents.execute(update('recA')))['isError']
    assert writes == ['recA', 'recB']


@pytest.mark.anyio
async def test_uncertain_batch_can_be_verified_one_record_at_a_time(connector):
    gid = _goal('补齐产品图源')
    _, writes, _, scenario = connector
    batch = update('recA')
    batch['table_options']['json']['update_records']['recB'] = {'图片原址': '已核素材'}
    scenario['timeout'] = True
    assert (await lark_documents.execute(batch))['isError']
    for rid, waiting in [('recA', True), ('recB', False)]:
        read = {'operation': 'table', 'table_command': 'base.record-get',
                'table_options': {**TARGET, 'record-id': rid}}
        assert not (await lark_documents.execute(read))['isError']
        assert goal_lark_writes.waiting_for_write(gid) is waiting
    assert writes == ['recA', 'recB']


@pytest.mark.anyio
async def test_expired_approval_parks_only_one_operation_and_resume_requires_fresh_confirmation(connector):
    gid = _goal('补齐产品图源')
    _, writes, prompts, scenario = connector
    scenario['deny'] = True
    assert (await lark_documents.execute(update('recA')))['isError']
    assert goal_lark_writes.blocked_notices(gid) == {'fixture-notice'}
    scenario['deny'] = False
    assert (await lark_documents.execute(update('recA')))['isError']
    assert not (await lark_documents.execute(update('recB')))['isError']
    row = tasks.get(gid)
    state = tasks.goal_state(row)
    assert tasks.finish_goal_segment(row, {**state, 'waiting': True}, 'paused', '', '')
    assert tasks.resume_paused_goal(tasks.get(gid)) and tasks.set_status(gid, 'running')
    session_store.start_turn(KEY, '', source_access={'inline_goal_id': gid, 'inline_goal_run': 2})
    assert not (await lark_documents.execute(update('recA')))['isError']
    assert writes == ['recB', 'recA'] and prompts == [False, False, True]
    assert not goal_lark_writes.waiting_for_write(gid)


@pytest.mark.anyio
async def test_changed_value_during_approval_is_not_overwritten(connector):
    _goal('补齐产品图源')
    table, writes, _, scenario = connector
    scenario['race'] = True
    assert (await lark_documents.execute(update('recA')))['isError']
    assert table['recA'][1] == '外部先写入' and writes == []


@pytest.mark.anyio
@pytest.mark.parametrize('objective', ['只补一格：W018 的「图片原址」', '只补 W018 的图片原址'])
async def test_explicit_single_cell_rejects_other_product_and_field(connector, objective):
    gid = _goal(objective)
    _, writes, _, _ = connector
    wrong = update('recB')
    wrong['table_options']['json']['update_records']['recB'] = {'fldNotes': '错误字段'}
    assert (await lark_documents.execute(update('recA')))['isError']
    assert (await lark_documents.execute(wrong))['isError']
    assert not (await lark_documents.execute(update('recB')))['isError']
    assert goal_lark_writes.verified_single(gid, objective)
    assert writes == ['recB']


@pytest.mark.anyio
@pytest.mark.parametrize('objective', ['只查看这张飞书表的记录，不要修改任何内容', '只核对这张飞书表，请勿编辑'])
async def test_readonly_goal_cannot_fill_an_empty_cell(connector, objective):
    _goal(objective)
    _, writes, prompts, _ = connector
    assert (await lark_documents.execute(update('recA')))['isError']
    assert writes == prompts == []


@pytest.mark.anyio
async def test_parallel_goals_cannot_both_fill_one_cell(connector, monkeypatch):
    other = 'web:fixture-lark-other'
    _goal('补齐产品图源')
    _goal('补齐产品图源', key=other)
    key = ContextVar('session_key', default=KEY)
    monkeypatch.setattr(lark_documents.lark_accounts, 'session_key', key.get)

    async def fill(session, value):
        key.set(session)
        return await lark_documents.execute(update('recA', value))

    table, writes, _, _ = connector
    results = await asyncio.gather(fill(KEY, '来源 A'), fill(other, '来源 B'))
    assert [r['isError'] for r in results] == [False, True]
    assert table['recA'][1] == '来源 A' and writes == ['recA']


@pytest.mark.anyio
@pytest.mark.parametrize('visible', [True, False])
async def test_attachment_requires_new_token_in_readback(connector, monkeypatch, visible):
    gid = _goal('补齐产品图片')
    table, writes, _, scenario = connector
    table['recA'][1] = [{'file_token': 'old-token'}]
    scenario['missing_attachment'] = not visible

    async def image(_):
        return b'fixture-image'

    monkeypatch.setattr(lark_documents.lark_tables, 'attachment_for', image)
    args = {'operation': 'table', 'table_command': 'base.record-upload-attachment', 'image_path': 'fixture.png',
            'table_options': {**TARGET, 'record-id': 'recA', 'field-id': 'fldImage'}}
    assert not (await lark_documents.execute(args))['isError']
    assert goal_lark_writes.waiting_for_write(gid) is not visible
    assert (await lark_documents.execute(args))['isError']
    if not visible:
        table['recA'][1].append({'file_token': 'new-token'})
        read = {'operation': 'table', 'table_command': 'base.record-get',
                'table_options': {**TARGET, 'record-id': 'recA'}}
        assert not (await lark_documents.execute(read))['isError']
        assert not goal_lark_writes.waiting_for_write(gid)
    assert writes == ['recA']


def test_whole_table_accepts_matrix_shape_but_not_filtered_subset():
    result = json.dumps(snapshot({'recA': ['W016', '图源']}))
    opts = {'base_object_id': TARGET['base-token'], 'table-id': TARGET['table-id']}
    assert goal_review._whole_table(opts, result)
    assert not goal_review._whole_table({**opts, 'filter-json': {}}, result)
