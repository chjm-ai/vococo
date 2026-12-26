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
    assert goal_lark.find_target(KEY, f'核对这张表 {OTHER}', '飞书表') == (OTHER, None)
    save_use(OTHER)
    assert not goal_lark.find_target(KEY, '继续补充图片和资料', '飞书表仍有空项')
    session_store.new_session(KEY)
    assert not goal_lark.find_target(KEY, '继续补充图片和资料', '飞书表仍有空项')


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['allowed', 'denied', 'wrong-table', 'remote'])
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
        'ok': True, 'data': {'base_token': 'BaseObjectABC123', 'table_id': 'tblOther' if case == 'wrong-table' else 'tblA'},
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
    if case in ('allowed', 'wrong-table'):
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
