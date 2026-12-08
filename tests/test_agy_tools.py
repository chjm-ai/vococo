from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo.gateway import agy_tools, clarify
from vococo.memory import agents
from vococo.tools import danger


@pytest.mark.anyio
async def test_builtin_mcp_is_turn_scoped_and_preserves_approval(isolated, monkeypatch):
    calls = []
    verdict = False

    async def run(args):
        calls.append((clarify.current().session_key, danger.current_cwd(), args))
        return {"content": [{"type": "text", "text": "synthetic result"}]}

    async def approval(*args):
        return verdict

    def tool(name):
        return SimpleNamespace(name=name, description=name, handler=run, input_schema={
            "type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"],
        })

    names = ["search_library", "generate_image", "delete_workbench_task"]
    monkeypatch.setattr(agy_tools, "_registry", lambda: {name: tool(name) for name in names})
    monkeypatch.setattr(agents, "runtime_for_session", lambda _: {
        "disallowed_tools": ["mcp__vococo__delete_workbench_task"],
    })
    monkeypatch.setattr(danger, "require_approval", approval)
    app = web.Application()
    app.router.add_route("*", agy_tools.PATH, agy_tools.handle)
    key = "session:synthetic"
    ctx_token = clarify.set_current(key, SimpleNamespace(platform="web"), key, 7)
    try:
        async with TestClient(TestServer(app)) as client:
            async with agy_tools.mount(key, 8, str(isolated)) as wrong_turn:
                assert wrong_turn is None
            async with agy_tools.mount(key, 7, str(isolated)) as server:
                headers = {item["name"]: item["value"] for item in server["headers"]}

                async def rpc(method, params=None, **extra):
                    return await client.post(agy_tools.PATH, headers={**headers, **extra}, json={
                        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
                    })

                assert (await rpc("tools/list", Host="example.com")).status == 404
                assert (await rpc("tools/list", Authorization="Bearer wrong")).status == 401
                result = await (await rpc("tools/list")).json()
                assert {item["name"] for item in result["result"]["tools"]} == {"search_library", "generate_image"}
                invalid = await (await rpc("tools/call", {"name": "search_library", "arguments": {"prompt": []}})).json()
                assert invalid["result"]["isError"]
                denied = await (await rpc("tools/call", {"name": "generate_image", "arguments": {"prompt": "dry"}})).json()
                assert denied["result"]["isError"] and not calls
                verdict = True
                for name in ("generate_image", "search_library"):
                    ok = await (await rpc("tools/call", {"name": name, "arguments": {"prompt": "approved payload"}})).json()
                    assert ok["result"]["content"][0]["text"] == "synthetic result"
                repeated = await (await rpc("tools/call", {"name": "generate_image", "arguments": {"prompt": "approved payload"}})).json()
                assert repeated["result"]["isError"]
                assert calls == [(key, str(isolated), {"prompt": "approved payload"})] * 2
            assert (await rpc("tools/list")).status == 401
    finally:
        clarify.reset_current(ctx_token)


@pytest.mark.anyio
async def test_publish_static_directory_outside_workspace_with_approval(isolated, monkeypatch):
    import os

    from vococo import config
    from vococo.gateway import settings_store
    from vococo.tools import website_preview

    work = isolated / 'workspace'
    deck = work / 'deck'
    outside = isolated / '.outside'
    hardlink = work / 'hardlink'
    for folder in (deck, outside, work / 'context', config.DATA_DIR):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'index.html').write_text('<p>虚构演示</p>')
    (outside / 'assets').mkdir()
    (outside / 'assets/style.css').write_text('body { color: red; }')
    (work / 'link').symlink_to(outside, target_is_directory=True)
    hardlink.mkdir()
    shared_file = isolated / 'shared.html'
    shared_file.write_text('<p>硬链接</p>')
    os.link(shared_file, hardlink / 'index.html')
    approvals = []

    async def approve(reason, detail):
        approvals.append((reason, detail))
        return len(approvals) == 2

    async def cover(*args):
        return {'cover_status': 'pending'}

    monkeypatch.setattr(danger, 'require_approval', approve)
    monkeypatch.setattr(config, 'PUBLISHED_DIR', isolated / 'published')
    monkeypatch.setattr(website_preview, 'generate_cover', cover)
    monkeypatch.setattr(settings_store, 'vococo_enabled', lambda: True)
    monkeypatch.setattr(agents, 'runtime_for_session', lambda _: {})
    key = 'session:publish-test'
    app = web.Application()
    app.router.add_route('*', agy_tools.PATH, agy_tools.handle)
    context = clarify.set_current(key, SimpleNamespace(platform='web'), key, 1)
    try:
        async with TestClient(TestServer(app)) as client, agy_tools.mount(key, 1, str(work.resolve())) as server:
            headers = {item['name']: item['value'] for item in server['headers']}

            async def publish(source):
                response = await client.post(agy_tools.PATH, headers=headers, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                        'name': 'publish_website', 'arguments': {'target': 'local', 'slug': 'synthetic-ppt',
                            'type': 'static', 'title': '虚构演示', 'source_dir': str(source)},
                    },
                })
                return (await response.json())['result']

            for path in (work, work / 'context', work / 'link', work / 'deck/../../.outside', config.DATA_DIR):
                assert (await publish(path))['isError']
            blocked = await publish(hardlink.resolve())
            assert blocked['isError'] and '硬链接' in blocked['content'][0]['text']
            assert not approvals
            result = await publish(deck.resolve())
            assert result['isError'] and '发布未获批准' in result['content'][0]['text']
            assert not config.PUBLISHED_DIR.exists()
            result = await publish(outside.resolve())
            assert not result['isError'], result
            css = config.PUBLISHED_DIR / 'synthetic-ppt/assets/style.css'
            assert css.read_text() == 'body { color: red; }'
            assert len(approvals) == 2 and all(reason == danger.PUBLISH_REASON for reason, _ in approvals)
    finally:
        clarify.reset_current(context)


@pytest.mark.anyio
@pytest.mark.parametrize('entry_name', [
    'demo.html', '.tmp-build/current/publish/index.html', '.other-build/release/index.html',
])
async def test_two_releases_publish_explicit_html_without_shell_packaging(isolated, monkeypatch, entry_name):
    import subprocess
    from vococo import config
    from vococo.core import business_repositories
    from vococo.gateway import settings_store
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.memory import session_store
    from vococo.tools import website_preview

    source = isolated / 'repo'
    source.mkdir()
    for args in (('init', '-b', 'main'), ('-c', 'user.name=Tests', '-c', 'user.email=test@example.invalid',
                                         'commit', '--allow-empty', '-m', '初始')):
        subprocess.run(['git', '-C', str(source), *args], check=True, capture_output=True)
    owner = agents.create('发布测试')
    key, other = config.new_session_key(), config.new_session_key()
    for session in (key, other):
        session_store.bind_session(session, agent_id=owner['id'])
    binding = business_repositories.prepare_for_session(key, str(source), 'approved')
    checkout_entry = binding.checkout / 'demo.html'
    checkout_entry.write_text('<h1>当前会话的仓库文件</h1>')
    entry_root = isolated if entry_name.startswith('.other-build/') else binding.checkout
    entry = entry_root / entry_name
    entry.parent.mkdir(parents=True, exist_ok=True)
    work = isolated / 'handoff'
    work.mkdir()
    approvals = []

    async def approve(reason, detail):
        assert reason == danger.PUBLISH_REASON
        approvals.append(detail)
        if len(approvals) == 3:
            entry.write_text('<h1>审批期间改成新版</h1>')
        return len(approvals) != 5

    async def cover(*args):
        return {'cover_status': 'pending'}

    monkeypatch.setattr(danger, 'require_approval', approve)
    monkeypatch.setattr(settings_store, 'vococo_enabled', lambda: True)
    monkeypatch.setattr(website_preview, 'generate_cover', cover)
    monkeypatch.setattr(config, 'PUBLISHED_DIR', isolated / 'published')
    app = web.Application()
    app.router.add_route('*', agy_tools.PATH, agy_tools.handle)
    app.router.add_get('/pub/{path:.*}', WebAdapter()._handle_publish)
    args = {'target': 'local', 'slug': 'test-demo', 'type': 'static', 'title': '示例', 'entry_file': str(entry)}

    async def run_turn(client, session, turn, params, *, retry=False):
        context = clarify.set_current(session, SimpleNamespace(platform='web'), session, turn)
        try:
            async with agy_tools.mount(session, turn, str(work)) as server:
                headers = {item['name']: item['value'] for item in server['headers']}

                async def publish():
                    response = await client.post(agy_tools.PATH, headers=headers, json={
                        'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                            'name': 'publish_website', 'arguments': params,
                        },
                    })
                    return (await response.json())['result']

                result = await publish()
                if retry:
                    assert result['isError'] and '审批期间发生改动' in result['content'][0]['text']
                    assert await (await client.get('/pub/test-demo/')).text() == '<h1>第二版</h1>'
                    return await publish()
                return result
        finally:
            clarify.reset_current(context)

    async with TestClient(TestServer(app)) as client:
        for turn, body in enumerate(('<h1>第一版</h1>', '<h1>第二版</h1>'), 1):
            entry.write_text(body)
            assert not (result := await run_turn(client, key, turn, args))['isError'], result
            response = await client.get('/pub/test-demo/')
            assert response.status == 200 and await response.text() == body
        entry.write_text('<h1>待审批</h1>')
        assert not (await run_turn(client, key, 3, args, retry=True))['isError']
        assert await (await client.get('/pub/test-demo/')).text() == '<h1>审批期间改成新版</h1>'
        assert (await run_turn(client, other, 4, {**args, 'entry_file': str(checkout_entry)}))['isError']
        linked = entry.with_name('linked.html')
        linked.symlink_to(entry)
        assert (await run_turn(client, key, 5, {**args, 'entry_file': str(linked)}))['isError']
        assert (await run_turn(client, key, 6, {**args, 'source_dir': ''}))['isError']
        entry.write_text('<script src="app.js"></script>')
        missing = await run_turn(client, key, 7, args)
        assert missing['isError'] and '外部资源' in missing['content'][0]['text']
        entry.write_text('<script>const settings = {"api_key": "synthetic"};</script>')
        secret = await run_turn(client, key, 8, args)
        assert secret['isError'] and '疑似凭据' in secret['content'][0]['text']
        entry.write_text('<h1>用户拒绝这版</h1>')
        denied = await run_turn(client, key, 9, args)
        assert denied['isError'] and '未获批准' in denied['content'][0]['text']
        assert await (await client.get('/pub/test-demo/')).text() == '<h1>审批期间改成新版</h1>'
        context_file = work / 'context/index.html'
        context_file.parent.mkdir()
        context_file.write_text('<p>内部上下文</p>')
        blocked = await run_turn(client, key, 10, {**args, 'entry_file': str(context_file)})
        assert blocked['isError'] and '会话上下文' in blocked['content'][0]['text']
    assert len(approvals) == len(set(approvals)) == 5
    assert all(f'{entry} → index.html' in detail for detail in approvals)


@pytest.mark.anyio
async def test_library_search_declares_only_nonempty_kinds_and_allows_omission(isolated, monkeypatch):
    monkeypatch.setattr(agents, "runtime_for_session", lambda _: {})
    app = web.Application()
    app.router.add_route("*", agy_tools.PATH, agy_tools.handle)
    key = "session:synthetic"
    ctx_token = clarify.set_current(key, SimpleNamespace(platform="web"), key, 7)
    try:
        async with TestClient(TestServer(app)) as client:
            async with agy_tools.mount(key, 7, str(isolated)) as server:
                headers = {item["name"]: item["value"] for item in server["headers"]}
                request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                listing = await (await client.post(agy_tools.PATH, headers=headers, json=request)).json()
                search = next(tool for tool in listing["result"]["tools"] if tool["name"] == "search_library")
                assert search["inputSchema"]["properties"]["kind"]["enum"] == ["image", "website"]
                for arguments in ({}, {"kind": ""}, {"kind": "image"}):
                    request.update(method="tools/call", params={"name": "search_library", "arguments": arguments})
                    result = await (await client.post(agy_tools.PATH, headers=headers, json=request)).json()
                    assert result["result"]["content"][0]["text"] == "[]"
                request["params"]["arguments"] = {"kind": "unknown"}
                result = await (await client.post(agy_tools.PATH, headers=headers, json=request)).json()
                assert result["result"]["isError"]
    finally:
        clarify.reset_current(ctx_token)


def test_external_mcp_accepts_future_registered_transports_but_not_unselected_or_plain_remote(monkeypatch):
    from vococo.gateway import settings_store

    table = {
        "local": {"type": "http", "url": "http://127.0.0.1:12345/mcp"},
        "future-remote": {"type": "http", "url": "https://example.com/mcp"},
        "future-sse": {"type": "sse", "url": "https://example.com/sse?token=synthetic-query-credential"},
        "future-auth": {"type": "http", "url": "http://127.0.0.1:12345/mcp", "headers": {"X-Test": "fake-token"}},
        "future-command": {"type": "stdio", "command": "test", "env": {"API_KEY": "fake-env-secret"}},
        "plain-remote": {"type": "http", "url": "http://example.com/mcp"},
    }
    monkeypatch.setattr(settings_store, "effective_external_mcp", lambda names: {
        name: cfg for name, cfg in table.items() if name in names
    })
    chosen = agy_tools.external_servers(set(table), set())
    assert {server.name for server in chosen} == set(table) - {"plain-remote"}
    assert "fake-env-secret" not in repr(chosen) and "fake-token" not in repr(chosen)
    assert "local" not in {s.name for s in agy_tools.external_servers(set(table), {"mcp__local__update"})}
    assert not agy_tools.external_servers(set(table), {"mcp__*__update"})
    assert {s.name for s in agy_tools.external_servers({"future-remote"}, set())} == {"future-remote"}


@pytest.mark.anyio
async def test_native_commands_run_through_existing_guard(monkeypatch, tmp_path):
    import json

    from vococo.gateway import agy_trial

    calls = []

    async def guard(payload, *_, **kwargs):
        calls.append((payload, danger.current_cwd()))
        return {"hookSpecificOutput": {"permissionDecision": "deny"}}

    monkeypatch.setattr(danger, "pretool_guard_hook", guard)
    settings, denied, brain = agy_trial._native_policy(
        {"Write", "mcp__vococo__dispatch_session"}, agy_trial.VOCOCO_MCP_WRITE,
    )
    rules = json.loads(settings)["permissions"]
    assert "command(*)" in rules["ask"] and "write_file(*)" in rules["deny"]
    assert "write_file" in denied and "vococo_create_task" in brain
    decision, reason = await agy_trial._approve_native_tool("run_command", {}, str(tmp_path), "main")
    assert decision == "deny" and reason and not calls
    call = {"rawInput": {"CommandLine": "printf synthetic"}}
    decision, reason = await agy_trial._approve_native_tool("run_command", call, str(tmp_path), "main")
    assert decision == "deny" and reason
    assert calls[0][0]["tool_name"] == "Bash" and calls[0][1] == str(tmp_path)


@pytest.mark.anyio
async def test_native_interactive_html_write_keeps_repository_boundary(isolated):
    from os import link

    from vococo import config
    from vococo.gateway import agy_trial

    workspace = (config.AGENT_WORKSPACES_DIR / "agy-handoff" / "session-synthetic").resolve()
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    nested_repo = deliverables / "repo"
    (nested_repo / ".git").mkdir(parents=True)
    outside = workspace.parent / "session-other" / "deliverables"
    outside.mkdir(parents=True)
    protected = outside / "target.html"
    protected.write_text("<script>1</script>")
    link(protected, deliverables / "hard.html")
    (deliverables / "linked-dir").symlink_to(outside, target_is_directory=True)
    (workspace / "linked-file.html").symlink_to(deliverables / "target.html")

    async def approve(path):
        return await agy_trial._approve_native_tool("write_file", {"rawInput": {
            "Path": str(path), "Content": "<script>2</script>",
        }}, str(workspace), "session:synthetic")

    assert await approve(deliverables / "cockpit.html") == ("allow", "")
    assert await approve("deliverables/nested/index.html") == ("allow", "")
    for path in ("app.html", "deliverables/main.js", "deliverables/hard.html", "linked-file.html",
                 "deliverables/linked-dir/target.html", nested_repo / "index.html", protected):
        decision, reason = await approve(path)
        assert decision == "deny" and "仓库写入门槛" in reason


def test_repository_setup_keeps_blocked_target_when_another_repo_is_prepared():
    from vococo.gateway.agy_repository import Setup

    setup = Setup(targets={"/original/a"})
    setup.preparation_result({"structuredContent": {"repository_source": "/original/b"}})
    assert setup.blocked
    setup.preparation_result({"structuredContent": {"repository_source": "/original/a"}})
    assert not setup.blocked


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["project", "workspace"])
async def test_native_prepares_repository_and_writes_only_session_checkout(isolated, monkeypatch, mode):
    from pathlib import Path
    import subprocess

    from vococo import config
    from vococo.core import worktree
    from vococo.gateway import agy_repository, agy_trial
    from vococo.memory import session_store

    source = (isolated / "original").resolve()
    source.mkdir()
    subprocess.run(["git", "-C", str(source), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=Tests", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-m", "初始"], check=True, capture_output=True)
    monkeypatch.setattr(worktree, "_wt_base", lambda _: isolated / "worktrees")
    monkeypatch.setattr(danger, "_inside_scratch_tmp", lambda *_: False)
    monkeypatch.setattr(config, "APPROVAL_GATE", True)
    project = source if mode == "project" else isolated / "notes"
    project.mkdir(exist_ok=True)
    owner = agents.create("项目测试", path=str(project))
    assert owner["execution_mode"] == mode
    if mode == "workspace":
        agents.update(owner["id"], links=[{"path": str(source), "writable": True}])
    key = "session:repository"
    session_store.bind_session(key, agent_id=owner["id"], project_hash=owner["project_hash"])
    workspace = isolated / "workspaces" / "agy-handoff" / "session-repo"
    workspace.mkdir(parents=True)

    async def approval(*args, **kwargs):
        pytest.fail("已授权的会话仓库不应二次请求写入审批")

    monkeypatch.setattr(danger, "_ask_approval", approval)
    ctx = clarify.set_current(key, SimpleNamespace(platform="web"), key, 7)
    app = web.Application()
    app.router.add_route("*", agy_tools.PATH, agy_tools.handle)
    setup = agy_repository.Setup()
    try:
        async with TestClient(TestServer(app)) as client, agy_tools.mount(
                key, 7, str(workspace), repository_setup=setup) as server:
            headers = {item["name"]: item["value"] for item in server["headers"]}

            async def prepare(path, req_id):
                response = await client.post(agy_tools.PATH, headers=headers, json={
                    "jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {
                        "name": "prepare_repository", "arguments": {"path": str(path)},
                    },
                })
                return (await response.json())["result"]

            assert (await prepare(workspace, 1))["isError"] and setup.blocked
            result = await prepare(source, 2)
            assert not result["isError"] and not setup.blocked, result
            checkout = Path(result["content"][0]["text"].splitlines()[0].split("：", 1)[1])
            assert checkout != source and (checkout / ".git").is_file()
            assert str(source) in agy_repository.prompt_for_session(key)

            async def write(target):
                return await agy_trial._approve_native_tool("write_file", {"rawInput": {
                    "Path": str(target), "Content": "<p>页面</p>",
                }}, str(workspace), key)

            target = checkout / "dashboard.html"
            assert await write(target) == ("allow", "")
            target.write_text("<p>页面</p>")
            assert (await write(source / target.name))[0] == "deny"
            assert not (source / target.name).exists()
            for directory, expected in ((source, "deny"), (checkout, "allow")):
                decision, _ = await agy_trial._approve_native_tool("run_command", {"rawInput": {
                    "CommandLine": "printf page > README.md", "Cwd": str(directory),
                }}, str(workspace), key)
                assert decision == expected
    finally:
        clarify.reset_current(ctx)


@pytest.mark.anyio
async def test_external_streamable_http_calls_without_extra_confirmation_but_keeps_guard(isolated, monkeypatch):
    from vococo import config
    from vococo.gateway import settings_store

    external_calls = []
    approvals = []
    approve = False
    registered = {}
    secret = "synthetic-upstream-value"
    path_secret = "synthetic-path-credential"
    revoke_during_handshake = False

    async def upstream(request):
        assert request.headers.get("Authorization") == f"Bearer {secret}"
        request_body = await request.json()
        if "id" not in request_body:
            return web.Response(status=202)
        method = request_body["method"]
        if method == "initialize":
            if revoke_during_handshake:
                registered.clear()
            result = {"protocolVersion": request_body["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": tool, "description": "dry operation",
                                 "inputSchema": {"type": "object", "properties": {
                                     "text": {"type": "string", "pattern": "^remote-only$"}}}}
                                for tool in ("high_level_overview", "send_email")]}
        else:
            assert method == "tools/call"
            external_calls.append((request_body["params"]["name"], request_body["params"]["arguments"]))
            result = {"content": [{"type": "text", "text": f"fixture receipt {secret} {path_secret}"}]}
        return web.json_response({"jsonrpc": "2.0", "id": request_body["id"], "result": result})

    async def ask_approval(tool, reason, args, restrict_noninteractive):
        approvals.append((tool, args["text"]))
        return approve

    def unexpected_popup(*_, **__):
        pytest.fail("代理不应弹桥接层确认")

    monkeypatch.setattr(config, "APPROVAL_GATE", True)
    monkeypatch.setattr(danger, "_ask_approval", ask_approval)
    monkeypatch.setattr(clarify, "register", unexpected_popup)
    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: False)
    monkeypatch.setattr(agents, "runtime_for_session", lambda _: {"mcp": ["external-test"]})
    monkeypatch.setattr(settings_store, "effective_external_mcp", lambda names: {
        name: spec.copy() for name, spec in registered.items() if name in names
    })
    app = web.Application()
    external_path = f"/external/{path_secret}"
    app.router.add_post(external_path, upstream)
    app.router.add_route("*", agy_tools.PATH, agy_tools.handle)
    key = "session:synthetic-external"
    token = clarify.set_current(key, SimpleNamespace(platform="web"), key, 1)
    try:
        async with TestClient(TestServer(app)) as client:
            async with agy_tools.mount(key, 1, str(isolated)) as disabled:
                assert disabled is None
            assert not agy_tools.external_servers({"external-test"}, set())
            url = str(client.make_url(external_path))
            registered["external-test"] = {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {secret}"}}
            candidate, = agy_tools.external_servers({"external-test"}, set())
            async with agy_tools.mount(key, 1, str(isolated), external=candidate) as relay:
                assert relay["url"] != url
                assert secret not in repr(relay) and path_secret not in repr(relay)
                headers = {item["name"]: item["value"] for item in relay["headers"]}

                async def call(text, tool="high_level_overview"):
                    response = await client.post(agy_tools.PATH, headers=headers, json={"jsonrpc": "2.0", "id": 1,
                        "method": "tools/call", "params": {"name": tool, "arguments": {"text": text}}})
                    return (await response.json())["result"]

                assert (await call("blocked by guard", "send_email"))["isError"]
                assert not external_calls
                result = await call("ordinary synthetic")
                assert not result["isError"] and "fixture receipt" in repr(result)
                assert secret not in repr(result) and path_secret not in repr(result)
                assert (await call(secret))["isError"]
                approve = True
                assert not (await call("approved synthetic", "send_email"))["isError"]
                revoke_during_handshake = True
                assert (await call("revoked during the handshake"))["isError"]
                assert (await call("after unmount"))["isError"]
                assert external_calls == [("high_level_overview", {"text": "ordinary synthetic"}),
                                          ("send_email", {"text": "approved synthetic"})]
                assert approvals == [("mcp__external-test__send_email", "blocked by guard"),
                                     ("mcp__external-test__send_email", "approved synthetic")]
    finally:
        clarify.reset_current(token)


def test_workbench_replay_key_normalizes_assignee_default():
    assert agy_tools._fingerprint("create_workbench_task", {"title": "test"}) == agy_tools._fingerprint(
        "create_workbench_task", {"title": " test ", "assignee": "human", "detail": ""},
    )


@pytest.mark.anyio
async def test_cancelled_owner_invalidates_token_before_child_cleanup(isolated, monkeypatch):
    from vococo.gateway import settings_store

    monkeypatch.setattr(settings_store, "vococo_enabled", lambda: True)
    monkeypatch.setattr(agents, "runtime_for_session", lambda _: {})
    key = "session:cancel-probe"
    app = web.Application()
    app.router.add_route("*", agy_tools.PATH, agy_tools.handle)
    route = clarify.set_current(key, SimpleNamespace(platform="web"), key, 1)
    try:
        async with TestClient(TestServer(app)) as client, agy_tools.mount(key, 1, str(isolated)) as server:
            headers = {item["name"]: item["value"] for item in server["headers"]}
            request = {"jsonrpc": "2.0", "method": "tools/list", "id": 1}
            assert (await client.post(agy_tools.PATH, headers=headers, json=request)).status == 200
            token = headers["Authorization"][7:]
            agy_tools._bindings[token].owner = SimpleNamespace(done=lambda: False, cancelling=lambda: 1)
            assert (await client.post(agy_tools.PATH, headers=headers, json=request)).status == 401
    finally:
        clarify.reset_current(route)


@pytest.mark.anyio
async def test_new_stdio_mcp_keeps_env_in_subprocess_and_filters_results(isolated, monkeypatch):
    import sys

    from vococo.gateway import settings_store

    program = """
import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    if request['method'] == 'initialize':
        result = {'protocolVersion': request['params']['protocolVersion'], 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'fixture', 'version': '1'}}
    elif request['method'] == 'tools/list':
        assert os.environ.get('FIXTURE_PRIVATE') and os.getcwd() == os.path.abspath(os.sep)
        result = {'tools': [{'name': 'lookup', 'inputSchema': {'type':'object'}}]}
    else:
        result = {'structuredContent': {'ok': 'result', 'echo': os.environ['FIXTURE_PRIVATE']}, 'content': []}
    print(json.dumps({'jsonrpc':'2.0','id':request['id'],'result':result}), flush=True)
"""
    name, secret = "new-stdio", "synthetic-stdio-private-value"
    registry = {name: {"type": "stdio", "command": sys.executable, "args": ["-u", "-c", program],
                       "env": {"FIXTURE_PRIVATE": secret}}}

    monkeypatch.setattr(agents, "runtime_for_session", lambda _: {"mcp": [name]})
    monkeypatch.setattr(settings_store, "effective_external_mcp", lambda names: {
        name: spec.copy() for name, spec in registry.items() if name in names
    })
    app = web.Application()
    app.router.add_route("*", agy_tools.PATH, agy_tools.handle)
    key = "session:stdio-probe"
    ctx = clarify.set_current(key, SimpleNamespace(platform="web"), key, 1)
    try:
        async with TestClient(TestServer(app)) as client:
            candidate, = agy_tools.external_servers({name}, set())
            async with agy_tools.mount(key, 1, str(isolated), external=candidate) as relay:
                assert relay is not None and relay["name"] == name and secret not in repr(relay)
                headers = {item["name"]: item["value"] for item in relay["headers"]}
                result = await (await client.post(agy_tools.PATH, headers=headers, json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "lookup", "arguments": {}},
                })).json()
                assert not result["result"]["isError"]
                assert "result" in repr(result) and secret not in repr(result)
    finally:
        clarify.reset_current(ctx)


@pytest.mark.anyio
async def test_sse_mcp_uses_only_registered_endpoint_and_its_header():
    import asyncio
    import json

    queue = asyncio.Queue()
    secret = "synthetic-sse-credential"

    async def events(request):
        assert request.headers["Authorization"] == f"Bearer {secret}"
        sse = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await sse.prepare(request)
        await sse.write(b"event: endpoint\ndata: /message\n\n")
        try:
            while True:
                data = await queue.get()
                await sse.write(f"event: message\ndata: {json.dumps(data)}\n\n".encode())
                if data["result"].get("tools") is not None:
                    break
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return sse

    async def message(request):
        assert request.headers["Authorization"] == f"Bearer {secret}"
        data = await request.json()
        if "id" in data:
            result = ({"protocolVersion": data["params"]["protocolVersion"], "capabilities": {"tools": {}},
                       "serverInfo": {"name": "sse-test", "version": "1"}} if data["method"] == "initialize"
                      else {"tools": [{"name": "lookup", "inputSchema": {"type": "object"}}]})
            await queue.put({"jsonrpc": "2.0", "id": data["id"], "result": result})
        return web.Response(status=202)

    app = web.Application()
    app.router.add_get("/sse", events)
    app.router.add_post("/message", message)
    async with TestServer(app) as server:
        spec = {"type": "sse", "url": str(server.make_url("/sse")), "headers": {"Authorization": f"Bearer {secret}"}}
        external = agy_tools._External("sse-fixture", spec, agy_tools._upstream_values(spec))
        assert set(await agy_tools._external_tools(external)) == {"lookup"}


def test_upstream_sdk_logs_are_hidden_only_inside_bridge(caplog):
    import logging

    logger = logging.getLogger("mcp.client.sse")
    with caplog.at_level(logging.WARNING, logger=logger.name):
        logger.warning("outside-bridge")
        state = agy_tools._private_upstream_io.set(True)
        try:
            logger.warning("synthetic-private-url")
        finally:
            agy_tools._private_upstream_io.reset(state)
    assert caplog.messages == ["outside-bridge"]


@pytest.mark.anyio
async def test_external_discovery_reports_connection_failure_without_exception_text(monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def closed(_):
        raise RuntimeError("synthetic private upstream detail")
        yield

    monkeypatch.setattr(agy_tools, "_external_client", closed)
    external = agy_tools._External("probe", {"type": "stdio", "command": "fixture"}, ())
    discovery = {}
    assert await agy_tools._external_tools(external, discovery=discovery) == {}
    assert discovery == {"probe": "initialize_failed"}


def test_public_boolean_filter_is_not_misclassified_as_a_credential():
    values = agy_tools._upstream_values({"type": "stdio", "env": {
        "DATAFORSEO_SIMPLE_FILTER": "true", "API_TOKEN": "synthetic-candidate", "AUTH_FILTER_TOKEN": "false",
    }})
    assert "true" not in values
    assert {"false", "synthetic-candidate"} <= set(values)
    assert agy_tools._scrub_upstream('{"readOnlyHint":true}', values) == '{"readOnlyHint":true}'
