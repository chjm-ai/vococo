import json
from unittest.mock import AsyncMock

import pytest

from vococo.core import goal_lark, goals, tasks
from vococo.core.agent import ToolFinished, ToolInput
from vococo.gateway import settings_store
from vococo.memory import session_store
from vococo.tools import danger, lark_documents

KEY = 'web:goal-lark'
SOURCE = 'https://team.feishu.cn/base/BaseObjectABC123?table=tblA'
OTHER = 'https://team.feishu.cn/base/BaseObjectABC123?table=tblOther'
RESOLVED = {'base-token': 'BaseObjectABC123', 'table-id': 'tblA'}


def save_use(url, *, key=KEY, access=None, detail='只接受飞书 HTTPS 文档链接或字母数字 token'):
    turn_id = session_store.start_turn(key, '核对产品表', source_access=access)
    session_store.finish_turn(turn_id, '继续补资料', session_key=key, events=[{
        'type': 'tool', 'name': goal_lark.TOOL, 'detail': detail,
        'input': {'operation': 'fetch', 'doc': url, 'profile': 'work'},
    }])


def test_continue_goal_recovers_only_the_unique_target_from_same_manual_session(isolated):
    save_use(SOURCE)
    save_use(OTHER, access={'cross_session_delivery': True})
    save_use(OTHER, key='web:another')
    save_use(OTHER, detail='没有权限')
    assert goal_lark.find_target(KEY, '继续补充图片和资料', '飞书表仍有空项') == (SOURCE, 'work')
    assert not goal_lark.find_target(KEY, '继续补本地图片和资料', '飞书表仍有空项')
    assert not goal_lark.find_target(KEY, '继续整理本地图片资料，飞书先别碰', '飞书表仍有空项')
    assert goal_lark.find_target(KEY, f'用 work 只读核对此表 {OTHER}', '') == (OTHER, 'work')
    assert not goal_lark.find_target(KEY, '整理下载目录', '飞书表仍有空项')
    assert not goal_lark.find_target(KEY, '更新飞书云文档中的项目进度表', '飞书表仍有空项')
    assert not goal_lark.field_only('核对飞书文档中的字段，并把结论追加到文档末尾')
    assert goal_lark.find_target(KEY, f'核对这张表 {OTHER}', '飞书表') == (OTHER, None)
    save_use(OTHER)
    assert not goal_lark.find_target(KEY, '继续补充图片和资料', '飞书表仍有空项')
    session_store.new_session(KEY)
    assert not goal_lark.find_target(KEY, '继续补充图片和资料', '飞书表仍有空项')


def save_record_turn(*, table='tblA', profile='work', key=KEY, access=None, write=True, link=SOURCE,
                     read=True, detail='{"ok": true}', resolve_wiki=False):
    commands = (['base.record-list'] if read else []) + (['base.record-batch-update'] if write else [])
    events = [{'type': 'tool', 'name': goal_lark.TOOL, 'ok': True, 'detail': detail,
               'input': {'operation': 'table', 'table_command': command, 'profile': profile,
                         'table_options': {**RESOLVED, 'table-id': table}}} for command in commands]
    if resolve_wiki:
        events.insert(0, {'type': 'tool', 'name': goal_lark.TOOL, 'ok': True, 'input': goal_lark.args_for(link, profile),
                          'detail': json.dumps({'ok': True, 'data': {'base_token': RESOLVED['base-token'],
                                                                     'table_id': table}})})
    tid = session_store.start_turn(key, '继续补充图片', source_access=access)
    session_store.finish_turn(tid, f'已核对[飞书产品表]({link})。', session_key=key, events=events)


@pytest.mark.parametrize('case', ['same-table', 'another-table', 'another-profile', 'wrong-link', 'read-only', 'reset'])
def test_product_goal_uses_only_corroborated_manual_history(isolated, case):
    if case == 'same-table':
        save_use(OTHER)  # 历史定位线索不能覆盖最近实际读写的表。
        save_record_turn(table='tblOther', key='web:another', link=OTHER)
        save_record_turn(table='tblOther', access={'cross_session_delivery': True}, link=OTHER)
    save_record_turn(write=case != 'read-only', link=OTHER if case == 'wrong-link' else SOURCE)
    if case == 'another-table':
        save_record_turn(table='tblOther', link=OTHER)
    if case == 'another-profile':
        save_record_turn(profile='another')
    if case == 'reset':
        session_store.new_session(KEY)
    objective = '把所有产品的图片和字段都补齐完整'
    scope = '已有图片已上传飞书'
    assert goal_lark.needs_target(objective, scope)
    expected = (SOURCE, 'work') if case == 'same-table' else None
    assert goal_lark.find_target(KEY, objective, scope) == expected
    assert goal_lark.find_target(KEY, f'{objective}，只在本地处理', scope) is None


@pytest.mark.parametrize('case', ['truncated', 'other-write', 'verified-wiki', 'default', 'ambiguous-default'])
def test_contextual_goal_uses_real_tool_scope(isolated, monkeypatch, case):
    from vococo.core import lark_accounts

    target = 'https://team.feishu.cn/wiki/WikiFixture?table=tblA' if case == 'verified-wiki' else SOURCE
    if case == 'truncated':
        save_use(OTHER)
    if case == 'other-write':
        save_record_turn(table='tblOther', link=OTHER, read=False)
    if case in ('default', 'ambiguous-default'):
        names = ['work'] if case == 'default' else ['work', 'another']
        monkeypatch.setattr(lark_accounts, 'for_session', lambda _: [{'profile': name} for name in names])
    save_record_turn(link=target, resolve_wiki=case == 'verified-wiki',
                     profile=None if case in ('default', 'ambiguous-default') else 'work',
                     detail='{"ok": true, "data": {' if case == 'truncated' else '{"ok": true}')
    expected = None if case in ('other-write', 'ambiguous-default') else (target, 'work')
    assert goal_lark.find_target(KEY, '把所有产品的图片和字段都补齐完整', '已有图片已上传飞书') == expected


@pytest.mark.parametrize('confirmed', [True, False])
def test_product_goal_binds_table_before_dispatch(isolated, monkeypatch, confirmed):
    from vococo import config
    from vococo.core import task_runner

    save_record_turn(write=confirmed)
    states = []
    monkeypatch.setattr(task_runner, 'dispatch', lambda *_, goal, **__: states.append(goal))
    reply = goals.command('把所有产品的图片和字段都补齐完整', KEY, config.MODEL, 'goal-lark')
    assert reply == goals.STARTED
    if confirmed:
        assert [(s['lark_base'], s['lark_profile']) for s in states] == [(SOURCE, 'work')]
    else:
        assert len(states) == 1 and 'lark_base' not in states[0] and states[0]['lark_table_expected']


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['allowed', 'denied', 'wrong-table', 'wrong-base', 'remote'])
async def test_probe_reads_only_its_bound_goal_target(isolated, monkeypatch, case):
    captured = tasks.capture_source_access(KEY)
    row = tasks.create('补表', '补齐资料', kind='goal', origin='chat', dispatch_platform='web',
                       source_session_key=KEY, source_access=captured,
                       goal={'inline': True, 'lark_base': SOURCE, 'lark_profile': 'work'})
    assert tasks.set_status(row['id'], 'running')
    access = {**captured, 'inline_goal_id': row['id'], 'inline_goal_run': tasks.get(row['id'])['run_version']}
    if case == 'denied':
        access['denied'] = ['mcp__vococo__lark_document']
    if case == 'remote':
        access['remote_brain'] = True
    session_store.start_turn(KEY, '', source_access=access)
    monkeypatch.setattr(settings_store, 'vococo_enabled', lambda: True)
    call = AsyncMock(return_value={'isError': False, 'content': [{'text': json.dumps({
        'ok': True, 'data': {'base_token': 'AnotherBase' if case == 'wrong-base' else 'BaseObjectABC123',
                             'table_id': 'tblOther' if case == 'wrong-table' else 'tblA'},
    })}]})
    monkeypatch.setattr(lark_documents, 'execute', call)
    token = danger.set_task_session(KEY)
    try:
        if case == 'allowed':
            assert await goal_lark.probe(KEY, SOURCE, 'work') == RESOLVED
        else:
            with pytest.raises(ValueError):
                await goal_lark.probe(KEY, SOURCE, 'work')
    finally:
        danger.reset_task_session(token)
    if case in ('allowed', 'wrong-table', 'wrong-base'):
        call.assert_awaited_once_with(goal_lark.args_for(SOURCE, 'work'))
    else:
        call.assert_not_awaited()


@pytest.mark.anyio
async def test_goal_without_real_calls_gets_one_correction_then_stops(tmp_path):
    objective, state = goals.parse('补齐飞书产品表')
    state.update(lark_base=SOURCE, lark_resolved=RESOLVED)
    evidence = goals.Evidence(state['criterion'])
    assert 'base.record-list' in goals.instruction(state, objective)
    evidence.observe(ToolInput(goal_lark.TOOL, 'probe', goal_lark.args_for(SOURCE)))
    # 宿主只定位过表；不能用定位回执或自述把记录任务判完成。
    evidence.pending.clear()
    stop = goals.stop_hook(state, evidence, str(tmp_path), lambda: True)
    assert (await stop(None, None, None))['decision'] == 'block'
    assert await stop(None, None, None) == {}
    assert goals.checkpoint(state, evidence, str(tmp_path), 0, blocked=False, reviewed=True)[0] == 'queued'
    status, note = goals.checkpoint(state, evidence, str(tmp_path), 0, blocked=False, reviewed=True)
    assert status == 'failed' and '没有向目标表发起记录调用' in note


def test_record_attempt_requires_exact_resolved_table(tmp_path):
    _, state = goals.parse('补齐飞书产品表')
    state.update(lark_base=SOURCE, lark_resolved=RESOLVED)
    evidence = goals.Evidence(state['criterion'])
    evidence.lark_target = ('BaseObjectABC123', 'tblA')
    evidence.observe(ToolInput(goal_lark.TOOL, 'wrong', {
        'operation': 'table', 'table_command': 'base.record-list', 'table_options': {**RESOLVED, 'table-id': 'tblOther'},
    }))
    evidence.observe(ToolFinished(goal_lark.TOOL, True, '{"ok":true,"data":{"items":[{}],"has_more":false}}', 'wrong'))
    assert not evidence.receipts and not evidence.lark_readback_ok
    assert goals.checkpoint(state, evidence, str(tmp_path), 0, blocked=False)[0] == 'queued'
    args = {'operation': 'table', 'table_command': 'base.record-list', 'table_options': RESOLVED}
    evidence.observe(ToolInput(goal_lark.TOOL, 'failed', args))
    evidence.observe(ToolFinished(goal_lark.TOOL, True, '{"ok":false,"error":{"code":403}}', 'failed'))
    assert not evidence.receipts and not evidence.lark_readback_ok
    evidence.observe(ToolInput(goal_lark.TOOL, 'right', args))
    evidence.observe(ToolFinished(goal_lark.TOOL, True, '{"ok":true,"data":{"items":[{}],"has_more":false}}', 'right'))
    goals.checkpoint(state, evidence, str(tmp_path), 0, blocked=False)
    assert evidence.lark_readback_ok and state['lark_missed'] == 0


def test_field_only_review_uses_selected_profile_and_actual_success_envelope():
    evidence = goals.Evidence({'auto': True})
    evidence.lark_target = ('BaseObjectABC123', 'tblA')
    evidence.lark_profile = 'work'
    evidence.lark_field_only = goal_lark.field_only('只读列出全部颜色字段选项')
    args = {'operation': 'table', 'table_command': 'base.field-list', 'table_options': RESOLVED}
    evidence.observe(ToolInput(goal_lark.TOOL, 'wrong-profile', {**args, 'profile': 'other'}))
    evidence.observe(ToolFinished(goal_lark.TOOL, True, '{"data":{"fields":[]},"ok":true}', 'wrong-profile'))
    assert not evidence.lark_readback_ok and not evidence.receipts
    evidence.observe(ToolInput(goal_lark.TOOL, 'right-profile', {**args, 'profile': 'work'}))
    evidence.observe(ToolFinished(goal_lark.TOOL, True, '{"data":{"fields":[]},"ok":true}', 'right-profile'))
    assert evidence.lark_readback_ok and len(evidence.receipts) == 1
