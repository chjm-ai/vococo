import asyncio
import json
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import goal_lark_writes, goal_review, goals, task_events, task_runner, tasks
from vococo.core.agent import AgentReply, Done, TextDelta, ToolFinished, ToolInput, ToolStarted
from vococo.gateway import clarify, core, notice_actions
from vococo.gateway.adapters.base import Incoming
from vococo.memory import notices, session_store
from vococo.gateway.adapters.web import WebAdapter
from vococo.gateway.run import GatewayRunner


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
def env(isolated, monkeypatch):
    monkeypatch.setattr(tasks, '_DB', None)
    monkeypatch.setattr(task_runner, '_running', {})
    monkeypatch.setattr(task_events, '_terminal_handlers', [])
    monkeypatch.setattr(task_events, '_main_event_bridge', None)
    monkeypatch.setattr(task_events, '_stream_sink_factory', None)
    yield isolated
    if tasks._DB:
        tasks._DB.close()


@pytest.mark.parametrize('suffix', ['', '\n限时：0', '\n限时：1441', '\n预算：5000001', '\n验收：文件 extra.md 包含 完成'])
def test_parse_limits_and_requires_one_criterion(suffix):
    raw = '检查导入\n验收：文件 report.md 包含 完成' + suffix
    if suffix:
        with pytest.raises(ValueError):
            goals.parse(raw)
    else:
        title, state = goals.parse(raw)
        assert title == '检查导入'
        assert state['criterion'] == {'file': 'report.md', 'contains': '完成'}
        assert (state['minutes'], state['budget']) == (720, 2_000_000)


def test_goal_keeps_making_progress_past_eight_segments(tmp_path):
    _, override = goals.parse('整理全部产品\n限时：1440\n预算：5000000')
    assert (override['minutes'], override['budget']) == (1440, 5_000_000)
    _, state = goals.parse('整理全部产品')
    for step in range(20):
        evidence = goals.Evidence(state['criterion'])
        evidence.actions.add(f'verified-action-{step}')
        assert goals.checkpoint(state, evidence, str(tmp_path), 70_000, blocked=False)[0] == 'queued'
    assert (state['steps'], state['used']) == (20, 1_400_000)
    for expected in ('queued', 'failed'):
        assert goals.checkpoint(state, evidence, str(tmp_path), 100, blocked=False)[0] == expected


@pytest.mark.parametrize('target', ['../outside', '.env', '/tmp/a', 'a/../b'])
def test_file_verifier_rejects_unsafe_paths(target):
    with pytest.raises(ValueError):
        goals.parse(f'交付\n验收：文件 {target} 包含 完成')


def test_verifier_rejects_symlinks_and_does_not_interpret_shell(tmp_path):
    outside = tmp_path / 'other.md'
    outside.write_text('完成')
    (tmp_path / 'memo.md').symlink_to(outside)
    assert not goals.Evidence({'file': 'memo.md', 'contains': '完成'}).verified(str(tmp_path))
    assert goals.Evidence({'file': 'other.md', 'contains': '完成'}).verified(str(tmp_path))
    with pytest.raises(ValueError):
        goals.parse('检查导入\n验收：pytest tests/test_y.py')


def test_recovery_keeps_only_committed_boundary_and_rejects_stale_run(env):
    _, state = goals.parse('写报告\n验收：文件 report.md 包含 完成')
    assert not tasks.latest_goal('web:owner')
    safe = tasks.create('safe', '稿件', origin='chat', kind='goal', goal=state, source_session_key='web:owner')
    unsafe = tasks.create('unsafe', '稿件', origin='chat', kind='goal', goal=state, source_session_key='web:other')
    assert tasks.set_status(safe['id'], 'running') and tasks.set_status(unsafe['id'], 'running')
    old = tasks.get(safe['id'])
    state['steps'] = 1
    assert tasks.finish_goal_segment(old, state, 'queued', '', '继续')
    assert [row['id'] for row in tasks.mark_orphans_failed()] == [unsafe['id']]
    assert tasks.goal_state(tasks.latest_goal('web:owner'))['steps'] == 1
    assert tasks.set_status(safe['id'], 'running')
    assert not tasks.finish_goal_segment(old, state, 'done', '', '错误的旧回执')


async def _wait_for_task(task_id):
    async with asyncio.timeout(4):
        while task := task_runner._running.get(task_id):
            await asyncio.shield(task)
    return tasks.get(task_id)


@pytest.mark.anyio
@pytest.mark.parametrize('case, expected', [('verify', 'done'), ('stall', 'failed'), ('budget', 'failed'),
                                            ('chain_cap', 'failed'), ('deadline_cap', 'failed'),
                                            ('waiting', 'paused'), ('stop', 'cancelled')])
async def test_goal_runs_in_existing_queue_and_verifies_before_success(env, monkeypatch, case, expected):
    if case == 'chain_cap':
        from vococo.core import dispatch

        monkeypatch.setattr(dispatch, 'enabled', lambda: True)
        monkeypatch.setenv('VOCOCO_TASK_CHAIN_TOKEN_BUDGET', '15')
    if case == 'deadline_cap':
        monkeypatch.setattr(config, 'CHAT_TASK_TIMEOUT_MIN', 1)
    calls = []
    started = asyncio.Event()
    terminal = []

    async def record(task_id):
        terminal.append(task_id)

    async def stream(*args, cwd=None, **kwargs):
        calls.append(kwargs['token_budget'])
        if case == 'stop':
            started.set()
            await asyncio.Event().wait()
        elif case == 'verify' and len(calls) == 2:
            Path(cwd, 'report.md').write_text('核对完成')
        turn_tokens = 15 if case == 'budget' else 10
        yield Done(AgentReply('声称已经完成', [], None, False, turn_tokens=turn_tokens))

    monkeypatch.setattr(task_runner, 'stream_turn', stream)
    monkeypatch.setattr(task_runner.notices, 'turn_waiting', lambda *_: case == 'waiting')
    monkeypatch.setattr(task_events, '_terminal_handlers', [record])
    owner = 'web:goal-test'
    msg = goals.command('写报告\n验收：文件 report.md 包含 核对完成\n预算：15' if case == 'budget'
                        else '写报告\n验收：文件 report.md 包含 核对完成', owner, config.MODEL, 'goal-test')
    row = tasks.latest_goal(owner)
    assert '会在当前会话继续做' in msg and row['id'] not in msg
    if case == 'stop':
        await asyncio.wait_for(started.wait(), 3)
        assert '已请求取消' in goals.command('cancel', owner, config.MODEL, 'goal-test')
    final = await _wait_for_task(row['id'])
    assert final['status'] == expected, final['result_full']
    assert calls == {'verify': [2_000_000, 1_999_990], 'stall': [2_000_000, 1_999_990], 'budget': [15],
                     'chain_cap': [15, 5], 'deadline_cap': [2_000_000, 1_999_990],
                     'waiting': [2_000_000], 'stop': [2_000_000]}[case]
    if case == 'deadline_cap':
        assert tasks.goal_state(final)['deadline'] == final['created_at'] + 60
    if case == 'budget':
        assert '累计 15 / 15' in final['result_full']
    assert terminal == []  # 原会话已有完成回复，不再走派发任务的通知与状态卡。
    assert row['session_key'] == owner and not tasks.task_for_session(owner)
    assert all(t['user'] == '' for t in session_store.load_history(owner))
    if case == 'waiting':
        assert '等待处理' in goals.command('', owner, config.MODEL, 'goal-test')
        assert '当前会话已有目标' in goals.command('再写一份报告', owner, config.MODEL, 'goal-test')
        assert tasks.latest_goal(owner)['id'] == row['id']
        assert '已请求取消' in goals.command('cancel', owner, config.MODEL, 'goal-test')
        await asyncio.sleep(0)
        assert not session_store.load_history(owner)[-1]['pending']
        assert not task_runner.can_start_approval_retry(tasks.get(row['id']))


@pytest.mark.anyio
async def test_web_commands_and_send_route(env, monkeypatch):
    monkeypatch.setattr(config, 'WEB_AUTH_TOKEN', 'goal-auth')
    monkeypatch.setattr(config, 'TASK_MAX_CONCURRENCY', 0)
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    app = web.Application()
    app.add_routes([web.get('/commands', adapter._handle_commands), web.post('/send', adapter._handle_send)])
    monkeypatch.setattr(adapter, '_emit', lambda *_: None)
    async with TestClient(TestServer(app), headers={'X-Auth-Token': 'goal-auth'}) as client:
        menu = await client.get('/commands')
        assert 'goal' in [c['name'] for c in (await menu.json())['commands']]
        raw = '/goal 把所有产品的图片和字段都补齐完整'
        rejected = await client.post('/send', json={'text': raw, 'files': [{'id': 'not-consumed'}]})
        assert rejected.status == 400
        response = await client.post('/send', json={'text': raw, 'client_request_id': 'goal-http'})
        assert response.status == 200, await response.text()
        incoming = await asyncio.wait_for(adapter._inbox.get(), 3)
        await runner._dispatch_one(adapter, incoming)
        goal = tasks.latest_goal(incoming.session_key)
        assert goal and goal['status'] == 'queued'
        state = tasks.goal_state(goal)
        assert state['criterion'] == {'auto': True}
        assert (state['minutes'], state['budget']) == (720, 2_000_000)


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['verified', 'rejected', 'partial', 'no_read', 'write_after_read'])
async def test_one_line_goal_requires_independent_review_of_fresh_receipts(env, monkeypatch, case):
    owner = 'web:auto-goal'
    session_store.append(owner, '目标是春季产品表，图片和型号必填', '表的范围已确认')
    session_store.append(owner, 'https://demo.feishu.cn/base/BascnExample?table=tblSpring', '收到')
    session_store.append(owner, '秘密 api_key: abcdefghi123456', '不转交凭据')
    checks = []
    runner_calls = []

    async def stream(_history, prompt, **kwargs):
        if kwargs.get('tool_guard'):
            checks.append(prompt)
            assert (await kwargs['tool_guard']({}, None, None))['hookSpecificOutput']['permissionDecision'] == 'deny'
            assert kwargs['expected_route'] and kwargs['include_external_context'] is False
            grade = '{"verified":true,"receipts":[1]}' if case in ('verified', 'partial') else '{"verified":false,"receipts":[]}'
            yield Done(AgentReply(grade, [], None, False, turn_tokens=5))
            return
        runner_calls.append(prompt)
        if case != 'no_read':
            yield ToolInput('mcp__vococo__lark_document', 'read',
                            {'operation': 'table', 'table_command': 'base.record-list',
                             'table_options': {'base-token': 'BascnExample', 'table-id': 'tblSpring'}})
            data = {'ok': True, 'data': {'has_more': case == 'partial', 'records': [{'image': ['图'], '型号': 'A1'}]}}
            yield ToolFinished('mcp__vococo__lark_document', True, json.dumps(data), 'read')
        if case == 'write_after_read':
            yield ToolInput('Write', 'write', {'file_path': 'other.md', 'content': '变动'})
            yield ToolFinished('Write', True, '已写入', 'write')
        yield Done(AgentReply('自报完成\n' + goal_review.READY, [], None, False, turn_tokens=10))

    monkeypatch.setattr(task_runner, 'stream_turn', stream)
    assert '已开启持续模式' in goals.command('把产品的图片和字段都补齐', owner, config.MODEL, 'auto-goal')
    row = await _wait_for_task(tasks.latest_goal(owner)['id'])
    assert '春季产品表' in runner_calls[0] and 'abcdefghi123456' not in runner_calls[0]
    assert 'https://demo.feishu.cn/base/BascnExample?table=tblSpring' in runner_calls[0]
    assert (row['status'] == 'done') == (case == 'verified')
    assert tasks.goal_state(row)['used'] == len(checks) * 5 + len(runner_calls) * 10
    assert bool(checks) == (case in ('verified', 'rejected', 'partial'))
    if checks:
        receipt = json.loads(checks[0].split('\n', 1)[1])['sdk_receipts'][0]
        assert receipt['whole_table'] == (case != 'partial')
        assert 'BascnExample' in receipt['request'] and '自报完成' not in checks[0]
    assert goal_review.READY not in row['result_full']


@pytest.mark.anyio
async def test_inline_goal_streams_in_source_and_controls_do_not_interrupt_it(env, monkeypatch):
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    monkeypatch.setattr(clarify, '_bg_adapter', adapter)
    monkeypatch.setattr(adapter, '_push_notify', lambda **_: None)
    started, go = asyncio.Event(), asyncio.Event()
    owner = config.resolve_session_key('web', 'goal-inline')
    calls = 0

    async def stream(*_args, cwd=None, session_key=None, **_kwargs):
        nonlocal calls
        calls += 1
        ctx = clarify.current()
        assert ctx.session_key == owner == session_key and ctx.chat_id == 'goal-inline'
        assert callable(_kwargs['goal_stop_hook'])
        if calls == 1:
            yield TextDelta('第一部分已核对。')
            yield ToolStarted('Read', 'step')
            yield ToolInput('Read', 'step', {'file_path': 'input.md'})
            yield ToolFinished('Read', True, '第一段核对', 'step')
            started.set()
            await go.wait()
            assert session_store.active_source_access(owner)['inline_goal_id']
            path = Path(cwd, 'photo.png')
            path.write_bytes(b'synthetic image')
            assert await adapter.send_image(ctx.chat_id, path) is None
        else:
            Path(cwd, 'report.md').write_text('核对完成')
        yield Done(AgentReply(f'完成第 {calls} 段', [], None, False))

    monkeypatch.setattr(task_runner, 'stream_turn', stream)
    await runner._handle(adapter, Incoming('web', 'goal-inline', '/goal 写报告\n验收：文件 report.md 包含 核对完成', manual_web=True))
    await asyncio.wait_for(started.wait(), 3)
    row = tasks.latest_goal(owner)
    assert row['session_key'] == owner and not tasks.task_for_session(owner)
    assert row['id'] not in {r['id'] for r in tasks.list_recent_for_source()}
    assert '当前目标' in await asyncio.wait_for(runner._handle(
        adapter, Incoming('web', 'goal-inline', '/goal', manual_web=True)), .5)
    assert adapter._live['goal-inline']['frames']
    await adapter.send('goal-inline', '并行到达的通知', notify=False)
    assert adapter._live['goal-inline']['frames']
    go.set()
    assert (await _wait_for_task(row['id']))['status'] == 'done'
    events = [json.loads(raw) for _, raw in adapter._buffer]
    assert not any(e['type'] == 'task_update' for e in events)
    for name in ('start', 'tool_end', 'done'):
        assert {e['conv'] for e in events if e['type'] == name} == {'goal-inline'}
    for kind in ('start', 'done'):
        assert len([e for e in events if e['type'] == kind]) == 1
    assert not any('排队继续' in e.get('text', '') for e in events)
    assert 'goal-inline' not in adapter._live
    hist = session_store.load_history(owner)
    assert [t['user'] for t in hist if t['user']] == ['/goal 写报告\n验收：文件 report.md 包含 核对完成', '/goal']
    assert any('独立验收通过' in e.get('text', '') for e in events if e['type'] == 'text')
    replies = [t for t in hist if t['assistant'] and not t['user']]
    assert len(replies) == 1 and replies[0].get('ai_images')
    text = replies[0]['assistant']
    assert all(part in text for part in ('已开启持续模式', '第一部分已核对', '完成第 2 段', '独立验收通过'))


@pytest.mark.anyio
@pytest.mark.parametrize('legacy_waiting', [False, True])
async def test_new_goal_can_start_after_previous_goal_ended(env, monkeypatch, legacy_waiting):
    runner = GatewayRunner([adapter := WebAdapter()])
    conv = 'goal-successive'
    key = config.resolve_session_key('web', conv)

    async def stream(*_args, cwd, **_kwargs):
        step = tasks.active_inline_goal(key)['prompt']
        Path(cwd, 'report.md').write_text(step)
        yield Done(AgentReply(step, [], 'fixture-sdk', False))

    monkeypatch.setattr(task_runner, 'stream_turn', stream)

    async def run_goal(objective):
        reply = await runner._handle(adapter, Incoming(
            'web', conv, f'/goal {objective}\n验收：文件 report.md 包含 {objective}', manual_web=True))
        assert reply == goals.STARTED
        return await _wait_for_task(tasks.latest_goal(key)['id'])

    if legacy_waiting:
        first, state = goals.parse('第一目标\n验收：文件 report.md 包含 第一目标')
        state.update(inline=True, model=config.MODEL, waiting=True)
        row = tasks.create('第一目标', first, origin='chat', kind='goal', goal=state, source_session_key=key)
        assert tasks.set_status(row['id'], 'running')
        assert tasks.finish_goal_segment(tasks.get(row['id']), state, 'failed', '', '旧审批已超时')
        status = goals.command('', key, config.MODEL, conv)
        assert '旧审批已超时' in status and '旧审批不可续接；可直接发起新目标' in status
    else:
        row = await run_goal('第一目标')
        assert row['status'] == 'done'

    next_row = await run_goal('第二目标')
    assert next_row['id'] != row['id'] and next_row['session_key'] == key and next_row['status'] == 'done'
    assert tasks.get(row['id'])['status'] == ('failed' if legacy_waiting else 'done')
    assert not tasks.task_for_session(key)


@pytest.mark.anyio
async def test_inline_goal_probes_bound_table_once_and_stops_if_model_never_calls_it(env, monkeypatch):
    from vococo.gateway import settings_store
    from vococo.tools import danger, lark_documents

    key = 'web:goal-base-probe'
    url = 'https://team.feishu.cn/base/BaseA?table=tblA'
    probes, prompts = [], []

    async def resolve(args):
        assert danger.current_session_key() == key and session_store.active_source_access(key)['inline_goal_id']
        probes.append(args)
        return {'content': [{'text': '{"ok":true,"data":{"base_token":"BaseA","table_id":"tblA"}}'}]}

    async def stream(_history, prompt, **_):
        prompts.append(prompt)
        assert 'base.record-list' in prompt and '已用本会话绑定账号实际解析' in prompt
        yield Done(AgentReply('工具不可用，没写入', [], 'test-sdk-id', False))

    monkeypatch.setattr(settings_store, 'vococo_enabled', lambda: True)
    monkeypatch.setattr(lark_documents, 'execute', resolve)
    monkeypatch.setattr(task_runner, 'stream_turn', stream)
    assert goals.command(f'补齐飞书表 {url}', key, config.MODEL, 'goal-base-probe') == goals.STARTED
    finished = await _wait_for_task(tasks.latest_goal(key)['id'])
    assert finished['status'] == 'failed' and len(prompts) == 2, (finished['result_full'], probes, prompts)
    assert '没有向目标表发起记录调用' in finished['result_full'] and '工具不可用' not in finished['result_full']
    assert probes == [{'operation': 'table', 'table_command': 'base.url-resolve', 'table_options': {'url': url}}]


@pytest.mark.anyio
async def test_goal_does_not_resume_a_write_without_a_tool_receipt(env, monkeypatch):
    calls = 0

    async def stream(*_, **__):
        nonlocal calls
        calls += 1
        yield ToolInput('Write', 'uncertain', {'file_path': 'report.md'})
        yield Done(AgentReply('回执未到', [], None, False))

    monkeypatch.setattr(task_runner, 'stream_turn', stream)
    key = 'web:uncertain-goal'
    goals.command('写报告\n验收：文件 report.md 包含 核对完成', key, config.MODEL, 'uncertain-goal')
    row = await _wait_for_task(tasks.latest_goal(key)['id'])
    assert row['status'] == 'failed' and calls == 1
    assert '工具回执未确认' in row['result_full']


@pytest.mark.anyio
async def test_stop_hook_continues_only_if_goal_has_unverified_progress(tmp_path):
    _, state = goals.parse('写报告\n验收：文件 report.md 包含 核对完成')
    evidence = goals.Evidence(state['criterion'])
    stop = goals.stop_hook(state, evidence, str(tmp_path), lambda: True)
    assert await stop({}, None, None) == {}
    evidence.actions.add('实际写入')
    assert (await stop({}, None, None))['decision'] == 'block'
    assert await stop({'stop_hook_active': True}, None, None) == {}
    evidence.actions.add('写完报告')
    (tmp_path / 'report.md').write_text('核对完成')
    assert await stop({}, None, None) == {}  # 已验收，不再强行继续。


def _make_queued_goal_checkpoint(key):
    objective, state = goals.parse('写报告\n验收：文件 report.md 包含 核对完成')
    state.update(inline=True, model=config.MODEL)
    row = tasks.create('目标', objective, origin='chat', kind='goal', goal=state, source_session_key=key)
    assert tasks.set_status(row['id'], 'running')
    row = tasks.get(row['id'])
    tid = session_store.start_turn(key, '', source_access={'inline_goal_id': row['id'], 'inline_goal_run': row['run_version']})
    session_store.flush_draft(tid, '已核对第一部分。', session_key=key)
    session_store.flush_events(key, tid, [{'type': 'text', 'text': '已核对第一部分。'}])
    state.update(turn_id=tid, steps=1)
    assert tasks.finish_goal_segment(row, state, 'queued', '已核对第一部分。', '')
    return row['id'], tid


@pytest.mark.anyio
async def test_restarting_between_checkpoints_keeps_reply_id_and_history(env, monkeypatch):
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    key = 'web:checkpoint-goal'
    task_id, tid = _make_queued_goal_checkpoint(key)
    session_store.set_chosen_model(key, config.MODEL)
    session_store.set_sdk_session_id(key, 'verified-sdk-id')

    async def stream(*_args, cwd=None, resume=None, **kwargs):
        assert resume == 'verified-sdk-id' and kwargs['require_resume']
        Path(cwd, 'report.md').write_text('核对完成')
        yield Done(AgentReply('已完成报告。', [], None, False))

    monkeypatch.setattr(task_runner, 'stream_turn', stream)
    runner._recover_interrupted_turns()
    assert session_store.load_history(key)[0]['pending']
    await task_runner.heal_after_restart()
    assert (await _wait_for_task(task_id))['status'] == 'done'
    turns = session_store.load_history(key)
    assert len(turns) == 1 and turns[0]['id'] == tid and not turns[0]['pending']
    assert '已核对第一部分。' in turns[0]['assistant'] and '独立验收通过' in turns[0]['assistant']
    events = [json.loads(raw) for _, raw in adapter._buffer]
    assert any(e['type'] == 'text' and '已核对第一部分' in e['text'] for e in events)
    assert [e['turn_id'] for e in events if e['type'] == 'done'] == [tid]


@pytest.mark.anyio
async def test_cancel_between_checkpoints_finishes_existing_reply(env):
    key = 'web:queued-cancel'
    task_id, tid = _make_queued_goal_checkpoint(key)
    assert task_runner.cancel(task_id)
    await asyncio.sleep(0)
    turns = session_store.load_history(key)
    assert len(turns) == 1 and turns[0]['id'] == tid and not turns[0]['pending']
    assert '已停止持续执行' in turns[0]['assistant']


@pytest.mark.anyio
async def test_interrupted_lark_write_resumes_same_reply_after_readback(env, monkeypatch):
    key = 'web:restart-lark-goal'
    adapter = WebAdapter()
    runner = GatewayRunner([adapter])
    objective, state = goals.parse('只补一格：W018 的「图片原址」')
    target = {'base-token': 'baseFixture', 'table-id': 'tblFixture'}
    state.update(inline=True, model=config.MODEL, lark_base='https://example.com/base/fixture',
                 lark_resolved=target, steps=1, used=180, segment_used=20, segment_sdk='original-sdk-session')
    row = tasks.create('目标', objective, origin='chat', kind='goal', goal=state, source_session_key=key)
    assert tasks.set_status(row['id'], 'running')
    row = tasks.get(row['id'])
    task_id = row['id']
    tid = session_store.start_turn(key, '', source_access={'inline_goal_id': task_id, 'inline_goal_run': row['run_version']})
    session_store.flush_draft(tid, '已找到可用来源。', session_key=key)
    session_store.set_chosen_model(key, config.MODEL)
    # 交接后的 SDK ID 已记入目标，但还没收到 Done，未提升为普通会话的 SDK ID。
    assert session_store.get_sdk_session_id(key) is None
    state['turn_id'] = tid
    assert tasks.bind_goal_reply(row, state)
    guard = goal_lark_writes.for_write(key, {'table_command': 'base.record-batch-update', 'table_options': {
        **target, 'json': {'update_records': {'recB': {'图片原址': '已核素材'}}}}}, None)
    guard.reserve()  # 外部已落地，但宿主被中断，没有回执。

    runner._recover_interrupted_turns()
    await task_runner.heal_after_restart()
    assert tasks.get(task_id)['status'] == 'paused' and not task_runner._running
    assert session_store.load_history(key)[0]['pending']
    assert tasks.goal_state(tasks.get(task_id))['used'] == 200

    async def stream(*_args, resume=None, **kwargs):
        assert resume == 'original-sdk-session' and kwargs['require_resume']
        resumed = tasks.goal_state(tasks.get(task_id))
        assert (resumed['turn_id'], resumed['used'], resumed['budget'], resumed['deadline']) == (
            tid, 200, state['budget'], state['deadline'])
        kwargs['usage_callback'](11)
        assert tasks.goal_state(tasks.get(task_id))['segment_used'] == 11
        goal_lark_writes.reconcile_read(key, {'table_command': 'base.record-get', 'table_options': target},
                                       {'ok': True, 'data': {'record_id_list': ['recB'],
                                                             'fields': ['图片原址'], 'data': [['已核素材']]}})
        yield Done(AgentReply('已核对。', [], None, False))

    monkeypatch.setattr(task_runner, 'stream_turn', stream)
    assert '继续原目标' in goals.command('resume', key, config.MODEL, key)
    assert (await _wait_for_task(task_id))['status'] == 'done'
    turns = session_store.load_history(key)
    assert len(turns) == 1 and turns[0]['id'] == tid and not turns[0]['pending']
    assert '已找到可用来源。' in turns[0]['assistant'] and '单格回填已通过' in turns[0]['assistant']
    events = [json.loads(raw) for _, raw in adapter._buffer]
    assert [e['turn_id'] for e in events if e['type'] == 'done'] == [tid]


@pytest.mark.anyio
async def test_inline_goal_restart_does_not_add_duplicate_interruption(env):
    key = 'web:restart-goal'
    row = tasks.create('目标', '写报告', origin='chat', kind='goal', goal={'inline': True}, source_session_key=key)
    assert tasks.set_status(row['id'], 'running')
    state = tasks.get(row['id'])
    session_store.start_turn(key, '', source_access={'inline_goal_id': row['id'], 'inline_goal_run': state['run_version']})
    session_store.recover_interrupted_turns()
    await task_runner.heal_after_restart()
    assert tasks.get(row['id'])['status'] == 'failed'
    assert len(session_store.load_history(key)) == 1


@pytest.mark.anyio
async def test_goal_transcript_is_not_a_task_completion_channel(env):
    _, state = goals.parse('交付\n验收：文件 report.md 包含 完成')
    row = tasks.create('目标', '交付', origin='chat', kind='goal', goal=state)
    assert tasks.set_status(row['id'], 'running')
    assert not tasks.finish(row['id'], 'done', '模型说完成', '没有验收')
    with pytest.raises(task_runner.ForegroundBusy):
        await core.converse(row['session_key'], '进度如何？', None, None)
    assert tasks.get(row['id'])['status'] == 'running'


@pytest.mark.anyio
@pytest.mark.parametrize('kind,label', [('approval', '允许一次'), ('ask', '继续')])
@pytest.mark.parametrize('inline', [True, False])
async def test_goal_late_answer_does_not_issue_grant_or_consume_notice(env, monkeypatch, kind, label, inline):
    from vococo.tools import danger

    _, state = goals.parse('交付\n验收：文件 report.md 包含 完成')
    row = tasks.create('目标', '交付', origin='chat', kind='goal', goal={**state, 'inline': inline},
                       source_session_key='web:old-approval')
    key = row['session_key']
    turn_id = None
    if inline:
        turn_id = session_store.start_turn(key, '', source_access={'inline_goal_id': row['id']})
        session_store.finish_turn(turn_id, '已停止', session_key=key)
        session_store.append(key, '另一个问题', '普通回复')
    granted = []
    monkeypatch.setattr(danger, 'grant_once', lambda *args: granted.append(args))
    notice_id = notices.add(session_key=key, kind=kind, prompt='是否继续？',
                            status='expired', options=[label], source_turn_id=turn_id)
    result = await notice_actions.act(notice_id, label)
    assert not result['ok'] and not granted
    assert notices.get(notice_id)['status'] == 'expired'
