"""真实网关、任务执行器和 SDK MCP 桥接闭环，仅替换模型传输。"""
from unittest.mock import AsyncMock

import pytest

from test_delegation import anyio_backend, env, call, settle
from vococo import config
from vococo.core import dispatch as d, tasks
from vococo.gateway.adapters.base import Incoming
from vococo.gateway.run import GatewayRunner
from vococo.tools import builtin, sessions


@pytest.mark.anyio
async def test_sdk_dispatch_error_and_first_request_model(env, monkeypatch):
    from claude_agent_sdk import create_sdk_mcp_server
    from claude_agent_sdk._internal.sdk_mcp_bridge import SdkMcpBridge
    from vococo.gateway import clarify

    choices = [('gpt-6.2-sol', 'Sol', 'api'), ('gpt-6.2-astra', 'Astra', 'api')]
    monkeypatch.setattr(d.providers, 'available_models', lambda *_: choices)
    monkeypatch.setattr(d.providers, 'resolve', lambda model, default: (model or default, {}))
    server = create_sdk_mcp_server(name='vococo', tools=[builtin.dispatch_session, builtin.switch_model])
    bridge = SdkMcpBridge('vococo', server['instance'])

    async def request(method, params, number):
        response = await bridge.handle({'jsonrpc': '2.0', 'id': number, 'method': method, 'params': params})
        return response['result']

    token = clarify.bind_turn(env.source, env.turn, model='gpt-6.2-sol')
    try:
        await request('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                     'clientInfo': {'name': 'test', 'version': '1'}}, 1)
        await bridge.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        refused = await request('tools/call', {'name': 'switch_model', 'arguments': {'model': 'gpt-6.2-astra'}}, 2)
        assert refused['isError'] and '无法切换' in str(refused)
        for index, model in enumerate(('GPT6.2', 'gpt-6.2-astra', None), 3):
            args = {'title': '积木', 'prompt': '设计海龟'}
            if model:
                args['model'] = model
            result = await request('tools/call', {'name': 'dispatch_session', 'arguments': args}, index)
            if index == 3:
                assert result['isError'] and '歧义' in str(result) and not tasks.list_recent(1)
            else:
                assert not result.get('isError') and '已派发' in str(result)
    finally:
        await bridge.aclose()
        clarify.unbind_turn(env.source, env.turn, token)
    await settle()
    assert sorted(c.options.model for c in env.clients) == ['gpt-6.2-astra', 'gpt-6.2-sol']
    assert all(row['status'] == 'done' for row in tasks.list_recent(2))


@pytest.mark.anyio
@pytest.mark.parametrize('change', ['default', 'chosen', 'removed', 'provider'])
async def test_queued_dispatch_rechecks_selection_and_route(env, monkeypatch, change):
    from vococo.core import task_runner
    from vococo.memory import session_store

    choices = [('gpt-6.2-sol', 'Sol', 'api')]
    monkeypatch.setattr(d.providers, 'available_models', lambda *_: choices)
    monkeypatch.setattr(config, 'TASK_MAX_CONCURRENCY', 0)
    await builtin.dispatch_session.handler({'title': '积木', 'prompt': '设计海龟', 'model': 'gpt-6.2-sol'})
    row, = tasks.list_queued()
    if change == 'default':
        monkeypatch.setattr(config, 'MODEL', 'other')
    elif change == 'chosen':
        session_store.set_chosen_model(row['session_key'], 'other')
    elif change == 'removed':
        choices.clear()
    else:
        monkeypatch.setattr(d.providers, 'resolve', lambda *_: ('different-upstream', {}))
    monkeypatch.setattr(config, 'TASK_MAX_CONCURRENCY', 1)
    task_runner._maybe_start_next()
    await settle()
    finished = tasks.get(row['id'])
    if change == 'default':
        assert finished['status'] == 'done' and len(env.clients) == 1
    else:
        assert finished['status'] == 'failed' and not env.clients
        assert '模型' in finished['result_summary'] and finished['model'] == 'gpt-6.2-sol'


@pytest.mark.anyio
async def test_nested_dispatch_does_not_inherit_synthetic_native_denials(env, monkeypatch):
    monkeypatch.setenv("VOCOCO_TASK_DISPATCH_V2", "1")
    monkeypatch.setattr(d, "wake", lambda: None)
    d.begin(env.source, env.turn)
    children = []
    async def nested(client):
        result = await call(client, "dispatch_task", {"title": "第二层", "prompt": "背景"})
        assert "task_id" in result, result
        children.append(result["task_id"])
    env.behavior["第一层"] = nested
    d.dispatch(env.source, "child", "第一层", "背景")
    await settle()
    assert len(children) == 1
    assert tasks.get(children[0])["status"] == "done"


@pytest.mark.anyio
async def test_resume_startup_failure_releases_claim(env, monkeypatch):
    monkeypatch.setenv("VOCOCO_TASK_DISPATCH_V2", "1")
    monkeypatch.setattr(d, "wake", lambda: None)
    identifier = d.begin(env.source, env.turn)
    connection = d.connection()
    connection.execute("UPDATE dispatch_executions SET state='claimed',claim='claim',resumes=1 WHERE id=?", (identifier,))
    connection.commit()
    access = d._resume_access(d.current(env.source), "claim")
    adapter = Adapter()
    adapter.send = AsyncMock()
    gateway = GatewayRunner([adapter])
    monkeypatch.setattr(gateway, "_handle", AsyncMock(side_effect=RuntimeError("worktree 创建失败")))
    await gateway._dispatch(adapter, Incoming(platform="web", chat_id=env.source.removeprefix("web:"), text="自动继续", source_access=access))
    assert d.current(env.source)["state"] == "failed"
    assert d.running_resumes() == 0


@pytest.mark.anyio
@pytest.mark.parametrize("exhausted", [False, True])
async def test_voice_children_and_automatic_resume_keep_daily_budget(env, monkeypatch, exhausted):
    monkeypatch.setenv("VOCOCO_TASK_DISPATCH_V2", "1")
    monkeypatch.setattr(config, "MODEL", "fixture-model")
    monkeypatch.setattr(config, "BG_DAILY_TOKEN_BUDGET", 10000)
    monkeypatch.setattr(d, "wake", lambda: None)
    from vococo.gateway import web_bridge
    monkeypatch.setattr(web_bridge, "keyed_available", lambda: True)
    monkeypatch.setattr(web_bridge, "session_busy", lambda *_: False)
    queued, children = [], []
    monkeypatch.setattr(sessions, "_enqueue", lambda *args: queued.append(args))
    async def spawn(client):
        result = await call(client, "dispatch_task", {"title": "语音子", "prompt": "背景"})
        assert "task_id" in result, result
        children.append(result["task_id"])
    env.behavior["语音父"] = spawn
    row = d.dispatch(env.source, "independent", "语音父", "完整背景", origin="voice")
    await settle()
    assert tasks.get(children[0])["origin"] == "voice"
    assert tasks.daily_usage() == 220
    del env.behavior["语音父"]
    await d.drain()
    assert len(queued) == 1
    if exhausted:
        tasks.add_daily_usage(10000)
    before, clients = tasks.daily_usage(), len(env.clients)
    session, text, access = queued[0]
    adapter = Adapter()
    await GatewayRunner([adapter])._dispatch(adapter, Incoming(platform="web", chat_id=session, text=text, source_access=access))
    assert tasks.daily_usage() == before + (0 if exhausted else 110)
    assert len(env.clients) == clients + (0 if exhausted else 1)
    assert d.current(row["session_key"])["state"] == ("failed" if exhausted else "completed")


class Sink:
    def __getattr__(self, _):
        return AsyncMock()


class Adapter:
    platform = "web"

    async def send(self, *args, **kwargs):
        pytest.fail(str(args))

    def make_sink(self, _):
        return Sink()


@pytest.mark.anyio
async def test_parent_child_resume_at_single_concurrency(env, monkeypatch):
    monkeypatch.setenv("VOCOCO_TASK_DISPATCH_V2", "1")
    monkeypatch.setattr(config, "TASK_MAX_CONCURRENCY", 1)
    monkeypatch.setattr(d, "wake", lambda: None)
    queued, dispatched = [], []
    monkeypatch.setattr(sessions, "_enqueue", lambda *args: queued.append(args))
    from vococo.gateway import web_bridge
    monkeypatch.setattr(web_bridge, "keyed_available", lambda: True)
    monkeypatch.setattr(web_bridge, "session_busy", lambda *_: False)

    async def spawn(client):
        result = await call(client, "dispatch_task", {"title": "新子任务", "prompt": "完整背景", "agent": env.b["id"]})
        assert "task_id" in result, result
        dispatched.append(result["task_id"])
        client.text = "已安排分工"
    env.source_behavior = spawn
    adapter = Adapter()
    gateway = GatewayRunner([adapter])
    await gateway._dispatch(adapter, Incoming(platform="web", chat_id=env.source.removeprefix("web:"), text="开始工作"))
    await settle()
    assert tasks.get(dispatched[0])["status"] == "done"
    assert d.current(env.source)["state"] == "waiting"
    await d.drain()
    assert len(queued) == 1
    assert d.running_resumes() == 1
    session, text, access = queued[0]
    await gateway._dispatch(adapter, Incoming(platform="web", chat_id=session.removeprefix("web:"), text=text, source_access=access))
    assert d.current(env.source)["state"] == "completed"
    assert d.running_resumes() == 0
    assert d.tree(env.source)["children"][0]["receipt_state"] == "processed"
    assert "执行结果" in str(env.clients[-1].prompt)

    # 自动父轮再次派单时，释放的并发位必须立即调度新子任务。
    root = d.current(env.source)
    connection = d.connection()
    connection.execute("UPDATE dispatch_executions SET state='waiting' WHERE id=?", (root["id"],))
    connection.execute("UPDATE dispatch_receipts SET processed=0 WHERE execution_id=?", (root["id"],))
    connection.commit()
    await d.drain()
    env.source_behavior = spawn
    session, text, access = queued[-1]
    await gateway._dispatch(adapter, Incoming(platform="web", chat_id=session.removeprefix("web:"), text=text, source_access=access))
    await settle()
    assert len(dispatched) == 2
    assert tasks.get(dispatched[-1])["status"] == "done"


@pytest.mark.anyio
async def test_review_profile_remains_read_only_when_switch_is_off(env, monkeypatch):
    monkeypatch.setenv("VOCOCO_TASK_DISPATCH_V2", "1")
    monkeypatch.setattr(d, "wake", lambda: None)
    d.begin(env.source, env.turn)
    row = d.dispatch(env.source, "child", "只读评审", "检查代码", review_cwd=str(config.DATA_DIR.parent))
    await settle()
    client = next(c for c in env.clients if getattr(c, "row", None) and c.row["id"] == row["id"])
    assert client.options.tools == ["Read", "Grep", "Glob"]
    assert not client.options.mcp_servers
    assert client.options.plugins == []
    monkeypatch.delenv("VOCOCO_TASK_DISPATCH_V2")
    adapter = Adapter()
    await GatewayRunner([adapter])._dispatch(adapter, Incoming(platform="web", chat_id=row["session_key"], text="继续评审"))
    assert env.clients[-1].options.tools == ["Read", "Grep", "Glob"]
    assert not env.clients[-1].options.mcp_servers
