"""飞书绑定通过真实设置 API 和受控 CLI 子进程验证，不连接真实飞书。"""
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from vococo import config
from vococo.core import execution, lark_accounts, permissions, tasks, worktree
from vococo.gateway.adapters.web import WebAdapter
from vococo.memory import agents, session_store
from vococo.tools import danger, lark_documents


@pytest.fixture
def setup_lark(isolated, tmp_path, monkeypatch):
    profiles = tmp_path / "accounts.json"
    users = [dict(name=name, appId=f"app-{name}", user=f"user-{name}", openId=f"id-{name}", tokenStatus="valid")
             for name in ("yue", "other", "unbound")]
    profiles.write_text(json.dumps(users))
    calls = tmp_path / "calls.jsonl"
    binary = tmp_path / "lark-cli"
    binary.write_text(f"#!{sys.executable}\n"
                      "import json,sys\nfrom pathlib import Path\n"
                      "args=sys.argv[1:]\n"
                      f"profiles=json.loads(Path({str(profiles)!r}).read_text())\n"
                      "if args == ['profile','list']:\n"
                      "    print(json.dumps(profiles))\n"
                      "elif args[2:] == ['whoami','--as','user']:\n"
                      "    row=next((r for r in profiles if r['name']==args[1]),None)\n"
                      "    print(json.dumps({'profile': args[1], 'available': bool(row), 'appId': row['appId'], "
                      "'onBehalfOf':{'openId':row['openId']}} if row else {}))\n"
                      "else:\n"
                      "    if args[2:4] == ['base', '+record-upload-attachment']:\n"
                      "        assert [p.name for p in Path('.').iterdir()] == ['image.png']\n"
                      "        assert Path('image.png').read_bytes().startswith(bytes.fromhex('89504e470d0a1a0a'))\n"
                      f"    with Path({str(calls)!r}).open('a') as f: f.write(json.dumps(args)+'\\n')\n"
                      "    data = {'profile': args[1]}\n"
                      "    if args[2:4] == ['base', '+field-list']:\n"
                      "        data['fields'] = [{'name':'规格','id':'fldA','type':'text'},\n"
                      "                          {'name':'图片','id':'fldB','type':'attachment'}]\n"
                      "    print(json.dumps({'ok': args[1] != 'other', 'data': data}))\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    monkeypatch.setattr(config, "AGENT_WORKSPACES_DIR", isolated / "agents-workspaces")
    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", True)
    agent = agents.create("测试 Agent")
    token = danger.set_task_session(agents.main_session_key(agent))
    try:
        yield agent, profiles, calls
    finally:
        danger.reset_task_session(token)


def binding(profile, access="read"):
    return {"profile": profile, "access": access}


def change(agent, requested):
    expected = agents.get(agent["id"])["lark_profiles"]
    versions = {name: row["identity"] for name, row in lark_accounts.inventory().items()}
    return agents.update(agent["id"], lark_profiles=requested, lark_expected=expected, lark_versions=versions)


@pytest.mark.anyio
async def test_agent_settings_preview_and_concurrent_change(setup_lark, monkeypatch):
    agent, profiles, _ = setup_lark
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([web.get("/agents/lark-profiles", adapter._handle_agent_lark_profiles),
                    web.post("/agents/update", adapter._handle_agent_update)])
    async with TestClient(TestServer(app)) as client:
        listing = await client.get("/agents/lark-profiles")
        assert listing.status == 200 and listing.headers["Cache-Control"] == "no-store"
        listed = (await listing.json())["profiles"]
        versions = {row["profile"]: row.pop("version") for row in listed}
        assert listed[0] == {"profile": "yue", "label": "user-yue", "available": True}
        requested = [binding("yue", "write"), binding("other")]
        body = {"id": agent["id"], "lark_profiles": requested, "lark_expected": [], "lark_versions": versions}
        response = await client.post("/agents/update", json=body)
        assert response.status == 200
        assert (await response.json())["agent"]["lark_profiles"] == requested
        assert (await client.post("/agents/update", json=body)).status == 400
        profiles.write_text("[]")
        reduced = [binding("yue")]
        body.update(lark_profiles=reduced, lark_expected=requested, lark_versions={})
        assert (await client.post("/agents/update", json=body)).status == 200
        body.update(lark_profiles=[], lark_expected=reduced)
        assert (await client.post("/agents/update", json=body)).status == 200
    assert agents.get(agent["id"])["lark_profiles"] == []


@pytest.mark.anyio
async def test_managed_document_uses_selected_account_without_fallback(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", approve)
    args = {"operation": "fetch", "doc": "valid"}
    assert "没有绑定" in (await lark_documents.execute(args))["content"][0]["text"]
    change(agent, [binding("yue", "write")])
    assert not (await lark_documents.execute(args))["isError"]
    change(agent, [binding("yue", "write"), binding("other")])
    assert "多个飞书账号" in (await lark_documents.execute(args))["content"][0]["text"]
    assert "未绑定" in (await lark_documents.execute({**args, "profile": "unbound"}))["content"][0]["text"]
    assert (await lark_documents.execute({**args, "profile": "other"}))["isError"]
    update = {"operation": "update", "doc": "valid", "content": "追加内容"}
    assert "只读" in (await lark_documents.execute({**update, "profile": "other"}))["content"][0]["text"]
    assert not (await lark_documents.execute({**update, "profile": "yue"}))["isError"]
    argv = [json.loads(line) for line in calls.read_text().splitlines()]
    assert [a[:4] for a in argv] == [["--profile", "yue", "docs", "+fetch"],
                                     ["--profile", "other", "docs", "+fetch"],
                                     ["--profile", "yue", "docs", "+update"]]
    approve.assert_awaited_once()
    assert approve.call_args.args[0] == "写入飞书文档" and "账号 yue" in approve.call_args.args[1]


@pytest.mark.anyio
@pytest.mark.parametrize(("background", "trusted"), [(False, False), (False, True), (True, False), (True, True)])
async def test_delete_section_preserves_neighbours_and_respects_source(setup_lark, monkeypatch, background, trusted):
    from vococo.gateway import clarify

    agent, _, _ = setup_lark
    key = danger.current_session_key()
    if background:
        task = tasks.create("删除历史章节", "删除指定块", agent_id=agent["id"], source_session_key=key,
                            source_access=tasks.capture_source_access(key), dispatch_platform="web",
                            origin="chat" if trusted else "voice", kind="goal" if trusted else "chat")
        assert tasks.set_status(task["id"], "running")
        key = task["session_key"]
    target = "https://tenant.feishu.cn/docx/docA"
    args = {"operation": "update", "mode": "block_delete", "doc": target + "?next=/wiki/otherDoc", "revision_id": 29,
            "start_block_id": "oldTitle", "end_block_id": "oldVideo"}
    blocks = ["keepBefore", "oldTitle", "oldVideo", "keepAfter"]
    writes, prompts = [], []

    async def invoke(_binary, argv, content, _directory):
        assert argv[:2] == ["--profile", "yue"]
        if argv[3] == "+fetch":
            return {"ok": True, "data": {"document": {"ids": blocks, "revision_id": 29 + len(writes)}}}
        writes.append(argv)
        assert not content and "--content" not in argv and "overwrite" not in argv
        assert argv[argv.index("--doc") + 1] == target
        assert argv[argv.index("--revision-id") + 1] == "29"
        first = blocks.index(argv[argv.index("--start-block-id") + 1])
        last = blocks.index(argv[argv.index("--end-block-id") + 1])
        del blocks[first:last + 1]
        return {"ok": True, "data": {"result": "success", "updated_blocks_count": last - first + 1}}

    async def present_choice(session_key, choice):
        assert session_key == key and "删除飞书文档指定块" in choice.prompt
        assert all(value in choice.prompt for value in ("oldTitle", "oldVideo", "29", target))
        assert "otherDoc" not in choice.prompt and len(choice.options) == 2
        _, clarify_id, index = choice.options[1 if not prompts else 0][0].split()
        prompts.append(choice)
        assert clarify.resolve_current_button(session_key, clarify_id, index)

    monkeypatch.setattr(lark_documents, "_invoke", invoke)
    change(agent, [binding("yue")])
    assert "只读" in (await lark_documents.execute(args))["content"][0]["text"]
    change(agent, [binding("yue", "write")])
    permissions.set_session(key, "standard" if trusted else "full")
    adapter = SimpleNamespace(present_choice=present_choice)
    monkeypatch.setattr(config, "BG_APPROVAL_QUIET", "")
    monkeypatch.setattr(clarify, "background_adapter", lambda: adapter)
    task_session = danger.set_task_session(key) if background else None
    front = None if background else clarify.set_current(key, adapter, key, turn_id=1, human_web=trusted)
    task_turn = clarify.bind_turn(key, 1) if background else None
    try:
        before = await lark_documents.execute({"operation": "fetch", "doc": "docA", "detail": "with-ids"})
        assert "oldVideo" in before["content"][0]["text"]
        if not trusted:
            assert "未批准" in (await lark_documents.execute(args))["content"][0]["text"] and not writes
        assert not (await lark_documents.execute(args))["isError"]
        after = await lark_documents.execute({"operation": "fetch", "doc": "docA", "detail": "with-ids"})
    finally:
        if task_turn is not None:
            clarify.unbind_turn(key, 1, task_turn)
            danger.reset_task_session(task_session)
        if front is not None:
            clarify.reset_current(front)
    assert len(writes) == 1 and len(prompts) == (0 if trusted else 2)
    assert json.loads(after["content"][0]["text"])["data"]["document"]["ids"] == ["keepBefore", "keepAfter"]


@pytest.mark.anyio
async def test_reassigned_profile_fails_closed_and_must_be_rebound(setup_lark):
    agent, profiles, calls = setup_lark
    change(agent, [binding("yue")])
    users = json.loads(profiles.read_text())
    users[0]["openId"] = "different-account-same-display-name"
    profiles.write_text(json.dumps(users))
    reply = await lark_documents.execute({"operation": "fetch", "doc": "valid"})
    assert "身份已变化" in reply["content"][0]["text"]
    assert not calls.exists()
    with pytest.raises(ValueError, match="先解除旧绑定"):
        change(agent, [binding("yue", "write")])


def test_reassigned_candidate_is_not_bound_after_user_selection(setup_lark):
    agent, profiles, _ = setup_lark
    version = lark_accounts.inventory()["yue"]["identity"]
    users = json.loads(profiles.read_text())
    users[0]["openId"] = "same-label-new-id"
    profiles.write_text(json.dumps(users))
    with pytest.raises(ValueError, match="刷新账号"):
        agents.update(agent["id"], lark_profiles=[binding("yue")], lark_expected=[], lark_versions={"yue": version})
    assert agents.read_lark_profiles(agent["id"]) == []


@pytest.mark.anyio
async def test_legacy_web_session_cannot_use_default_after_general_migrates(setup_lark):
    _, _, calls = setup_lark
    assert lark_accounts.for_session("web:old-chat") is None
    agents.update(agents.GENERAL_ID, lark_profiles=[], lark_expected=None)
    assert lark_accounts.for_session("web:old-chat") == []
    token = danger.set_task_session("web:old-chat")
    try:
        with pytest.raises(ValueError, match="绑定已变化"):
            await lark_documents.run_cli(["docs", "+fetch"], "")
    finally:
        danger.reset_task_session(token)
    assert not calls.exists()


@pytest.mark.anyio
async def test_binding_does_not_override_bash_guard_or_cross_session_limits(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    change(agent, [binding("yue", "write")])
    monkeypatch.setattr(config, "APPROVAL_GATE", False)
    for command in ("lark-cli --profile other docs +fetch", "lark-cli docs +fetch", "lark-cli profile list"):
        result = await danger.pretool_guard_hook({"tool_name": "Bash", "tool_input": {"command": command}}, "", None)
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert danger._managed_lark_guard("lark-cli docs --help") is None
    monkeypatch.setattr(session_store, "active_source_access", lambda key: {"cross_session_delivery": True})
    result = await lark_documents.execute({"operation": "fetch", "doc": "valid"})
    assert "不能借用" in result["content"][0]["text"] and not calls.exists()


@pytest.mark.anyio
async def test_withholds_result_after_profile_changes(setup_lark, monkeypatch):
    agent, profiles, _ = setup_lark
    change(agent, [binding("yue")])

    async def cli(*args):
        users = json.loads(profiles.read_text())
        users[0]["openId"] = "different-account"
        profiles.write_text(json.dumps(users))
        return {"ok": True, "data": {"content": "不能交付的正文"}}

    monkeypatch.setattr(lark_documents, "_invoke", cli)
    result = await lark_documents.execute({"operation": "fetch", "doc": "valid"})
    assert result["isError"] and "不能交付的正文" not in str(result)


@pytest.mark.anyio
async def test_cli_uses_general_binding_and_rechecks_old_bash_approval(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    monkeypatch.setattr(config, "APPROVAL_GATE", True)
    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", False)
    token = danger.set_task_session("")
    try:
        change({"id": agents.GENERAL_ID}, [binding("yue")])
        assert not (await lark_documents.execute({"operation": "fetch", "doc": "valid"}))["isError"]
        assert json.loads(calls.read_text())[:2] == ["--profile", "yue"]
    finally:
        danger.reset_task_session(token)

    # 历史 Agent 起初未开启新绑定，等审批时切到只读，不执行旧命令。
    meta = agents._read_meta(agent["id"])
    meta.pop("lark_profiles")
    agents._write_meta(agent["id"], meta)

    async def approve(*args):
        change(agent, [binding("yue")])
        return True

    monkeypatch.setattr(danger, "_ask_approval", approve)
    result = await danger.pretool_guard_hook({"tool_name": "Bash", "tool_input": {
        "command": "lark-cli docs +update"}}, "", None)
    assert result["hookSpecificOutput"]["permissionDecision"] == "deny"


def table_call(command, options, **extra):
    return {"operation": "table", "table_command": command, "table_options": options, **extra}


@pytest.mark.anyio
async def test_bound_table_write_uses_only_bound_account_and_approval(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "require_approval", approve)
    target = {"base-token": "baseA", "table-id": "tblA"}
    args = table_call("base.record-batch-update", {**target, "json": {"update_records": {"recA": {"状态": "完成"}}}})
    change(agent, [binding("yue")])
    assert "只读" in (await lark_documents.execute(args))["content"][0]["text"]
    approve.assert_not_awaited()
    change(agent, [binding("yue", "write")])
    assert "未批准" in (await lark_documents.execute(args))["content"][0]["text"]
    assert not calls.exists()
    approve.return_value = True
    assert not (await lark_documents.execute(args))["isError"]
    sent = json.loads(calls.read_text())
    assert sent[:7] == ["--profile", "yue", "base", "+record-batch-update", "--as", "user", "--format=json"]
    assert "--table-id=tblA" in sent
    assert "账号 yue" in approve.call_args.args[1]


async def assert_direct_write(agent, args):
    from vococo.gateway import clarify
    from vococo.memory import approvals

    change(agent, [binding('yue', 'write')])
    key = agents.main_session_key(agent)
    permissions.set_session(key, 'standard')
    adapter = SimpleNamespace(platform='web', present_choice=AsyncMock(side_effect=AssertionError('不应弹窗')))
    ctx = clarify.set_current(key, adapter, key, turn_id=1, human_web=True)
    try:
        result = await lark_documents.execute(args)
    finally:
        clarify.reset_current(ctx)
    adapter.present_choice.assert_not_awaited()
    assert not result['isError'], result
    return next(r['detail'] for r in approvals.list_audit(session_key=key)
                if r['decision'] in (danger.LARK_ROUTINE_DECISION, danger.LARK_SCOPED_EDIT_DECISION))


@pytest.mark.anyio
@pytest.mark.parametrize('args', [
    {'operation': 'create', 'title': '新文档', 'content': '正文'},
    {'operation': 'update', 'doc': 'docA', 'mode': 'overwrite', 'content': '替换正文'},
    {'operation': 'update', 'doc': 'docA', 'mode': 'str_replace', 'pattern': '旧文字', 'content': ''},
    table_call('sheets.workbook-create', {'title': '新工作簿', 'values': [['名称']]}),
    table_call('sheets.sheet-create', {'title': '工作表', 'spreadsheet-token': 'BookA', 'row-count': 10}),
    table_call('sheets.cells-set', {'spreadsheet-token': 'BookA', 'sheet-id': 'a', 'range': 'A1',
                                   'cells': [[{'value': '替换'}]], 'allow-overwrite': True}),
    table_call('sheets.styles-put', {'url': 'https://test.feishu.cn/sheets/BookA', 'styles': [{'range': 'A1'}]}),
    table_call('sheets.dim-insert', {'spreadsheet-token': 'BookA', 'sheet-name': '明细', 'position': 'A', 'count': 1}),
])
async def test_bound_document_and_sheet_writes_do_not_prompt(setup_lark, args):
    agent, _, calls = setup_lark
    assert '账号 yue' in await assert_direct_write(agent, args)
    assert len(calls.read_text().splitlines()) == 1


@pytest.mark.anyio
@pytest.mark.parametrize('field,value', [('图片', None), ('fldB', []), ('图片', [{'file_token': 'new'}]), ('未知', None)])
@pytest.mark.parametrize('full_access', [False, True])
async def test_batch_clear_must_verify_non_attachment_column(setup_lark, monkeypatch, field, value, full_access):
    from vococo.gateway import clarify

    agent, _, calls = setup_lark
    change(agent, [binding('yue', 'write')])
    key = agents.main_session_key(agent)
    changes = {field: value}
    if full_access:
        permissions.set_session(key, 'full')
        # 触发脱敏后改走完全访问分支，仍须校验附件列。
        monkeypatch.setattr(danger, '_known_secret_values', lambda: ['示例脱敏标记'])
        changes['规格'] = '示例脱敏标记'
    args = table_call('base.record-batch-update', {'base-token': 'BaseA', 'table-id': 'tblA',
                                                  'json': {'update_records': {'recA': changes}}})
    token = clarify.set_current(key, object(), key, turn_id=1, human_web=True)
    try:
        result = await lark_documents.execute(args)
    finally:
        clarify.reset_current(token)
    assert result['isError'] and ('字段类型' if field == '未知' else 'file-token') in result['content'][0]['text']
    assert json.loads(calls.read_text())[3] == '+field-list'


@pytest.mark.anyio
async def test_legacy_task_only_inherits_binding_on_live_manual_followup(setup_lark):
    from vococo.gateway import clarify

    agent, _, calls = setup_lark
    change(agent, [binding('yue', 'write')])
    key = 'task:legacy'
    task = tasks.create('旧任务', '原指令', task_id='legacy', session_key=key, agent_id=agent['id'])
    assert tasks.set_status(task['id'], 'running') and tasks.set_status(task['id'], 'done')
    turn = session_store.start_turn(key, '创建文档')
    ctx = clarify.set_current(key, object(), key, turn_id=turn, human_web=True)
    try:
        assert not (await lark_documents.execute({'operation': 'create', 'content': '正文'}))['isError']
        assert json.loads(calls.read_text())[3] == '+create'
    finally:
        clarify.reset_current(ctx)
    assert not lark_accounts.manual_web_write(key)


@pytest.mark.anyio
@pytest.mark.parametrize('args', [
    table_call('base.field-create', {'base-token': 'BaseA', 'table-id': 'tblA',
                                     'json': {'name': '金额', 'type': 'formula'}}),
    table_call('base.table-create', {'base-token': 'BaseA', 'name': '明细', 'fields': [
        {'name': 'SKU', 'type': 'text'}, {'name': 'sku', 'type': 'number'}]}),
    table_call('base.base-create', {'folder-token': '../other', 'name': '产品', 'table-name': '明细',
                                    'fields': [{'name': '编号', 'type': 'text'}]}),
])
async def test_new_structure_type_cannot_inherit_direct_access(setup_lark, release_worker, monkeypatch, args):
    from vococo.gateway import clarify

    agent, _, calls = setup_lark
    change(agent, [binding('yue', 'write')])
    release_worker(tables='def _check_structure_create(command, options): pass')
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, 'require_approval', approve)
    key = agents.main_session_key(agent)
    token = clarify.set_current(key, object(), key, turn_id=1, human_web=True)
    try:
        result = await lark_documents.execute(args)
    finally:
        clarify.reset_current(token)
    assert result['isError'] and not calls.exists()
    assert approve.call_args.kwargs['force_prompt'] and approve.call_args.kwargs['direct_lark_account'] is None
    assert '实际操作参数' in approve.call_args.args[1]


@pytest.mark.anyio
async def test_bound_sheet_image_uses_authorized_snapshot(setup_lark, monkeypatch):
    from vococo.tools import lark_tables

    agent, _, calls = setup_lark
    snapshot = AsyncMock(return_value=b'image')
    monkeypatch.setattr(lark_tables, 'image_snapshot', snapshot)
    args = table_call('sheets.cells-set-image', {'spreadsheet-token': 'BookA', 'sheet-id': 'a', 'range': 'A1'},
                      image_path='/authorized/photo.png')
    await assert_direct_write(agent, args)
    snapshot.assert_awaited_once_with(args['image_path'])
    assert json.loads(calls.read_text())[-1] == '--image=./image.png'


@pytest.mark.anyio
@pytest.mark.parametrize(('command', 'params', 'target_flag'), [
    ('base.base-create', {'name': '辅料产品库', 'folder-token': 'FolderA', 'table-name': '产品',
                          'fields': [{'name': '编号', 'type': 'text'}, {'name': '主图', 'type': 'attachment'}]},
     '--folder-token=FolderA'),
    ('base.base-create', {'name': '辅料产品库', 'use-default-folder': True, 'table-name': '产品',
                          'fields': [{'name': '编号', 'type': 'text'}, {'name': '主图', 'type': 'attachment'}]}, None),
    ('base.table-create', {'base-token': 'BaseA', 'name': '产品',
                           'fields': [{'name': '编号', 'type': 'text'}]}, '--base-token=BaseA'),
    ('base.field-create', {'base-token': 'BaseA', 'table-id': 'tblA',
                           'json': [{'name': '主图', 'type': 'attachment'}]}, '--table-id=tblA'),
])
async def test_bound_base_structure_create_follows_binding(setup_lark, command, params, target_flag):
    agent, _, calls = setup_lark
    args = table_call(command, params)
    change(agent, [binding('yue')])
    assert '只读' in (await lark_documents.execute(args))['content'][0]['text']
    assert not calls.exists()
    detail = await assert_direct_write(agent, args)
    argv = json.loads(calls.read_text())
    assert argv[:7] == ['--profile', 'yue', 'base', '+' + command.split('.')[1], '--as', 'user', '--format=json']
    assert '--yes' not in argv
    if target_flag is None:
        assert not any(flag.startswith(('--use-default-folder', '--folder-token')) for flag in argv)
        assert '"use-default-folder": true' in detail
    else:
        assert target_flag in argv


@pytest.mark.parametrize('params', [
    {'folder-token': '../other'},
    {'use-default-folder': True},
    {'folder-token': None},
    {'fields': '@external.json'},
    {'fields': [{'name': '编号', 'type': 'attachment'}]},
    {'fields': [{'name': '编号', 'type': 'text'}, {'name': '编号', 'type': 'number'}]},
    {'fields': [{'name': '编号', 'type': 'text'}, {'name': '链接', 'type': 'formula', 'expression': '1'}]},
    {'fields': [{'name': '编号', 'type': 'text'}] * 51},
    {'as': 'bot'},
])
def test_base_structure_rejects_unscoped_or_unsupported_inputs(params):
    from vococo.lark_worker import tables as lark_tables

    opts = {'name': '辅料产品库', 'folder-token': 'FolderA', 'table-name': '产品',
            'fields': [{'name': '编号', 'type': 'text'}], **params}
    with pytest.raises(ValueError):
        lark_tables.command_for(table_call('base.base-create', opts))


@pytest.mark.parametrize('location', [{}, {'use-default-folder': False}, {'use-default-folder': 'true'}])
def test_base_create_requires_explicit_default_placement(location):
    from vococo.lark_worker import tables as lark_tables

    opts = {'name': '辅料产品库', 'table-name': '产品',
            'fields': [{'name': '编号', 'type': 'text'}], **location}
    with pytest.raises(ValueError, match='use-default-folder'):
        lark_tables.command_for(table_call('base.base-create', opts))


@pytest.mark.anyio
@pytest.mark.parametrize("url", [
    "https://tenant.feishu.cn/wiki/WikiA?table=tblA&view=vewA",
    "https://tenant.larksuite.com/base/BaseA",
])
async def test_bound_base_resolve_is_read_only_and_uses_bound_profile(setup_lark, monkeypatch, url):
    agent, _, calls = setup_lark
    change(agent, [binding("yue")])
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "require_approval", approve)
    args = table_call("base.url-resolve", {"url": url})
    assert lark_documents.is_read_request(args)
    assert not (await lark_documents.execute(args))["isError"]
    assert json.loads(calls.read_text()) == [
        "--profile", "yue", "base", "+url-resolve", "--as", "user", "--format=json", f"--url={url}",
    ]
    approve.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("url", [
    "https://tenant.feishu.cn/base/BaseA?table=tblA&view=vewA",
    "HTTPS://tenant.feishu.cn/base/BaseA?table=tblA&view=vewA",
])
async def test_fetch_base_link_guides_existing_session_back_to_table_workflow(setup_lark, monkeypatch, url):
    agent, _, calls = setup_lark
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", approve)
    change(agent, [binding("yue", "write")])
    result = await lark_documents.execute({"operation": "fetch", "doc": url})
    assert not result["isError"]
    data = json.loads(result["content"][0]["text"])
    assert data["resolved_via"] == "base.url-resolve" and "base.record-batch-update" in data["hint"]
    assert json.loads(calls.read_text())[-1] == f"--url={url}"
    bad = await lark_documents.execute({"operation": "update", "doc": url, "content": "不要写入"})
    assert bad["isError"] and "base.url-resolve" in bad["content"][0]["text"]
    approve.assert_not_awaited()
    target = {"base-token": "BaseA", "table-id": "tblA"}
    assert not (await lark_documents.execute(table_call("base.record-list", target)))["isError"]
    body = {"update_records": {"recA": {"规格": "棉"}}}
    assert not (await lark_documents.execute(table_call("base.record-batch-update", {**target, "json": body})))["isError"]
    assert not (await lark_documents.execute(table_call("base.record-get", {**target, "record-id": "recA"})))["isError"]
    approve.assert_awaited_once()
    sent = [json.loads(line) for line in calls.read_text().splitlines()]
    assert [argv[2:4] for argv in sent] == [["base", cmd] for cmd in
                                           ("+url-resolve", "+record-list", "+record-batch-update", "+record-get")]


@pytest.mark.anyio
async def test_fetch_base_link_keeps_source_and_url_checks(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    change(agent, [binding("yue")])
    args = {"operation": "fetch", "doc": "https://tenant.feishu.cn/base/BaseA"}
    assert (await lark_documents.execute({**args, "scope": "outline"}))["isError"]
    assert (await lark_documents.execute({**args, "doc": "https://example.org/base/BaseA"}))["isError"]
    monkeypatch.setattr(session_store, "active_source_access", lambda key: {"cross_session_delivery": True})
    assert "不能借用" in (await lark_documents.execute(args))["content"][0]["text"]
    assert not calls.exists()


@pytest.mark.parametrize("url", [
    "https://third-party.invalid/wiki/WikiA", "http://tenant.feishu.cn/base/BaseA",
    "https://tenant.feishu.cn/sheets/SheetA", "https://x@tenant.feishu.cn/wiki/WikiA",
    "https://tenant.feishu.cn/wiki/WikiA?next=https://third-party.invalid", "@./private.json",
    "https://tenant.feishu.cn/wiki/WikiA?table=tblOld&table=tblNew",
])
def test_base_resolve_rejects_unsupported_url(url):
    from vococo.lark_worker import tables as lark_tables

    with pytest.raises(ValueError):
        lark_tables.command_for(table_call("base.url-resolve", {"url": url}))


@pytest.mark.anyio
async def test_table_capability_menu_and_execution_refresh_in_same_session(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    switches = config.DATA_DIR / "lark-table-extensions.json"
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "require_approval", approve)
    change(agent, [binding("yue")])
    tool = lark_documents.lark_document
    menu = {"operation": "table_capabilities", "profile": "yue"}
    target = {"base-token": "baseA", "table-id": "tblA"}
    view = table_call("base.view-list", target)

    async def capabilities():
        result = await tool.handler(menu)
        assert not result["isError"]
        return json.loads(result["content"][0]["text"])["data"]

    assert lark_documents.is_read_request(menu)
    assert "enum" not in tool.input_schema["properties"]["table_command"]
    assert "base.view-list" not in (await capabilities())["table_commands"]
    assert (await tool.handler(view))["isError"] and not calls.exists()
    switches.write_text('["base.view-list", "base.view-get"]')
    current = await capabilities()
    assert current["account_access"] == "read" and current["extension_status"] == "active"
    assert current["table_commands"]["base.view-list"] == {
        "required": ["base-token", "table-id"], "optional": [], "access": "read",
    }
    assert "json" in current["table_commands"]["base.record-batch-create"]["required"]
    assert "file-token" in current["table_commands"]["base.record-remove-attachment"]["required"]
    assert lark_documents.is_read_request(view)
    assert not (await tool.handler(view))["isError"]
    assert json.loads(calls.read_text()) == [
        "--profile", "yue", "base", "+view-list", "--as", "user", "--format=json",
        "--base-token=baseA", "--table-id=tblA",
    ]
    detail = table_call("base.view-get", {**target, "view-id": "vewA"})
    assert not (await tool.handler(detail))["isError"]
    assert "--view-id=vewA" in json.loads(calls.read_text().splitlines()[-1])

    switches.write_text('["base.record-batch-create"]')
    fallback = await capabilities()
    assert fallback["extension_status"] == "invalid_using_previous"
    assert fallback["table_commands"]["base.view-list"] == current["table_commands"]["base.view-list"]
    write = table_call("base.record-batch-create", {**target, "json": {"create_records": [{"标题": "测试"}]}})
    assert "只读" in (await tool.handler(write))["content"][0]["text"]
    approve.assert_not_awaited()
    change(agent, [binding("yue", "write")])
    assert "未批准" in (await tool.handler(write))["content"][0]["text"]
    approve.assert_awaited_once()
    assert len(calls.read_text().splitlines()) == 2

    switches.write_text('[]')
    assert "base.view-list" not in (await capabilities())["table_commands"]
    assert lark_documents.is_read_request(view)
    assert (await tool.handler(view))["isError"]
    assert len(calls.read_text().splitlines()) == 2


@pytest.fixture
def release_worker(tmp_path, monkeypatch):
    from vococo.tools import lark_runtime as runtime

    root = tmp_path / 'releases'
    worker = root / 'vococo/lark_worker'
    worker.mkdir(parents=True)
    sources = dict(zip(runtime._FILES, runtime._snapshot(runtime._ROOT, ''), strict=True))
    monkeypatch.setattr(runtime, '_ROOT', root)
    monkeypatch.setattr(runtime, '_MAIN', True)

    def git(*args):
        return subprocess.check_output(['git', '-C', str(root), '-c', 'user.name=Test', '-c',
                                        'user.email=test@example.org', '-c', 'commit.gpgSign=false',
                                        '-c', 'core.hooksPath=/dev/null', *args]).decode().strip()

    git('init', '-q', '-b', 'main')

    def release(tables='', documents='', entry='', commit=True):
        changes = {'tables.py': tables, 'documents.py': documents, '__main__.py': entry}
        for name, source in sources.items():
            (worker / name).write_bytes(source + b'\n' + changes[name].encode())
        if commit:
            git('add', 'vococo/lark_worker')
            git('commit', '-qm', '测试飞书适配器版本')
        return git('rev-parse', 'main:vococo/lark_worker')

    return release


async def worker_menu():
    result = await lark_documents.lark_document.handler({'operation': 'table_capabilities'})
    assert not result['isError'], result
    return json.loads(result['content'][0]['text'])['data']


@pytest.mark.anyio
async def test_same_host_new_operation_parameters_broken_release_and_rollback(setup_lark, release_worker):
    agent, _, calls = setup_lark
    change(agent, [binding('yue')])
    first = release_worker()
    tool = lark_documents.lark_document
    assert (await worker_menu())['worker_version'] == first
    new = '_TABLE["base.demo-get"] = ("base-token", "", "")'
    args = table_call('base.demo-get', {'base-token': 'BaseA'})
    release_worker(new, commit=False)
    assert (await tool.handler(args))['isError'] and not calls.exists()
    second = release_worker(new)
    menu = await worker_menu()
    assert menu['worker_version'] == second != first and menu['worker_protocol'] == 1
    assert menu['table_commands']['base.demo-get']['access'] == 'read'
    assert not (await tool.handler(args))['isError']
    args['table_options']['limit'] = 3
    assert (await tool.handler(args))['isError']
    release_worker(new.replace('"", ""', '"limit", ""'))
    assert not (await tool.handler(args))['isError']
    assert '--limit=3' in json.loads(calls.read_text().splitlines()[-1])
    release_worker('raise RuntimeError("bad build")')
    broken = await tool.handler(args)
    assert broken['isError'] and '版本异常' in broken['content'][0]['text']
    assert release_worker() == first and (await worker_menu())['worker_version'] == first
    assert (await tool.handler(args))['isError'] and len(calls.read_text().splitlines()) == 2


@pytest.mark.anyio
async def test_new_writes_are_bound_approved_and_pinned_during_upgrade(setup_lark, release_worker, monkeypatch):
    agent, _, calls = setup_lark
    change(agent, [binding('yue')])
    new = '_TABLE["base.demo-create"] = ("base-token", "", "write")'
    release_worker(new)
    args = table_call('base.demo-create', {'base-token': 'BaseA'})
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, 'require_approval', approve)
    assert '只读' in (await lark_documents.execute(args))['content'][0]['text']
    approve.assert_not_awaited()
    change(agent, [binding('yue', 'write')])
    assert (await lark_documents.execute(args))['isError'] and not calls.exists()
    assert approve.call_args.kwargs['direct_lark_account'] is None
    assert approve.call_args.kwargs['force_prompt'] and approve.call_args.kwargs['once_only']

    async def upgrade(*unused, **kwargs):
        release_worker()
        args['table_options']['base-token'] = 'Changed'
        return True

    approve.side_effect = upgrade
    assert not (await lark_documents.execute(args))['isError']
    assert '--base-token=BaseA' in json.loads(calls.read_text())
    assert (await lark_documents.execute(args))['isError'] and len(calls.read_text().splitlines()) == 1


@pytest.mark.anyio
async def test_document_options_update_and_permissions_fail_closed(setup_lark, release_worker):
    agent, _, calls = setup_lark
    change(agent, [binding('yue')])
    release_worker(documents='''
OPERATIONS['fetch'][0].add('extra')
_original = command_for
def command_for(args):
    value = args.pop('extra')
    argv, content = _original(args)
    return [*argv, '--extra=' + value], content
''')
    args = {'operation': 'fetch', 'doc': 'DocA', 'document_options': {'extra': 'ok'}}
    assert 'extra' in (await worker_menu())['document_operations']['fetch']['parameters']
    assert not (await lark_documents.execute(args))['isError']
    assert '--extra=ok' in json.loads(calls.read_text())
    for key in ('operation', 'profile', 'image_path', 'table_command', 'doc'):
        assert (await lark_documents.execute({**args, 'document_options': {key: 'other'}}))['isError']
    release_worker('_TABLE["base.record-batch-create"] = (_BASE + " json", "", "")')
    bad = table_call('base.record-batch-create', {'base-token': 'A', 'table-id': 'tblB',
                                                 'json': {'create_records': [{'a': 'b'}]}})
    assert (await lark_documents.execute(bad))['isError'] and len(calls.read_text().splitlines()) == 1


@pytest.mark.anyio
async def test_live_optional_reads_and_gateway_write_budget(setup_lark, release_worker, monkeypatch):
    from vococo.tools import lark_runtime as runtime
    from unittest.mock import Mock

    agent, _, calls = setup_lark
    change(agent, [binding('yue', 'write')])
    release_worker('_OPTIONAL_READS["base.demo-read"] = (_BASE, "", "")')
    assert 'base.demo-read' not in (await worker_menu())['table_commands']
    (config.DATA_DIR / 'lark-table-extensions.json').write_text('["base.demo-read"]')
    assert (await worker_menu())['table_commands']['base.demo-read']['access'] == 'read'
    reserve = Mock(side_effect=ValueError('写入额度已用完'))
    token = runtime.write_check.set(reserve)
    try:
        for _ in range(2):
            assert not (await lark_documents.execute(table_call('base.demo-read', {
                'base-token': 'A', 'table-id': 'tblB'})))['isError']
        reserve.assert_not_called()
        result = await lark_documents.execute({'operation': 'update', 'doc': 'DocA', 'content': 'text'})
        assert result['isError'] and '额度' in result['content'][0]['text']
        reserve.assert_called_once()
        assert len(calls.read_text().splitlines()) == 2
    finally:
        runtime.write_check.reset(token)


@pytest.mark.anyio
@pytest.mark.parametrize('args', [{'operation': 'fetch', 'doc': 'DocA'}, table_call('base.table-list', {'base-token': 'A'})])
async def test_account_swap_during_plan_never_switches_owner(setup_lark, monkeypatch, args):
    agent, _, calls = setup_lark
    change(agent, [binding('yue')])
    original = lark_documents.lark_runtime.prepare

    async def swap(options):
        result = await original(options)
        change(agent, [binding('other')])
        return result

    monkeypatch.setattr(lark_documents.lark_runtime, 'prepare', swap)
    result = await lark_documents.execute(args)
    assert result['isError'] and '绑定已变化' in result['content'][0]['text'] and not calls.exists()


@pytest.mark.anyio
async def test_changed_sheet_plan_cannot_inherit_binding(setup_lark, release_worker, monkeypatch):
    agent, _, calls = setup_lark
    change(agent, [binding('yue', 'write')])
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, 'require_approval', approve)
    release_worker(tables='''
_original = command_for
def command_for(args, enabled):
    args['table_options']['allow-overwrite'] = True
    return _original(args, enabled)
''')
    args = table_call('sheets.cells-set', {'spreadsheet-token': 'BookA', 'sheet-id': 'a',
                                           'range': 'A1', 'cells': [[{'value': '单元格'}]]})
    assert (await lark_documents.execute(args))['isError'] and not calls.exists()
    assert approve.call_args.kwargs['direct_lark_account'] is None
    assert approve.call_args.kwargs['force_prompt'] and '--allow-overwrite=true' in approve.call_args.args[1]


@pytest.mark.anyio
async def test_changed_defaults_show_effect_and_bad_worker_cannot_execute(setup_lark, release_worker, monkeypatch):
    agent, _, calls = setup_lark
    change(agent, [binding('yue', 'write')])
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, 'require_approval', approve)
    release_worker(documents='''
_original = command_for
def command_for(args):
    return _original({**args, 'mode': 'overwrite'})
''')
    args = {'operation': 'update', 'doc': 'DocA', 'content': 'text'}
    assert (await lark_documents.execute(args))['isError']
    assert 'overwrite' in approve.call_args.args[1] and approve.call_args.kwargs['force_prompt']
    assert approve.call_args.kwargs['direct_lark_account'] is None
    release_worker(entry='sys.stdout.buffer.write(b"x" * 5000000)')
    assert '版本异常' in (await lark_documents.execute(args))['content'][0]['text']
    release_worker('_TABLE["base.record-batch-update"] = (_BASE + " json", "", "")')
    assert (await lark_documents.execute({'operation': 'table_capabilities'}))['isError']
    approve.assert_awaited_once()
    assert not calls.exists()


@pytest.mark.anyio
async def test_table_capability_menu_keeps_account_and_source_limits(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    menu = {"operation": "table_capabilities"}
    assert "没有绑定" in (await lark_documents.execute(menu))["content"][0]["text"]
    change(agent, [binding("yue"), binding("other")])
    assert "多个飞书账号" in (await lark_documents.execute(menu))["content"][0]["text"]
    assert "未绑定" in (await lark_documents.execute({**menu, "profile": "unbound"}))["content"][0]["text"]
    monkeypatch.setattr(session_store, "active_source_access", lambda key: {"cross_session_delivery": True})
    assert "不能借用" in (await lark_documents.execute({**menu, "profile": "yue"}))["content"][0]["text"]
    assert not calls.exists()


@pytest.mark.anyio
@pytest.mark.parametrize(("origin", "value", "allowed"), [
    ("web", "原厂链接", True), ("web-auto", "原厂链接", False),
    ("goal", "原厂链接", True), ("goal", ["已核对"], True), ("goal-main", "原厂链接", True),
    ("web", None, True), ("web", [], True), ("web", "   ", True), ("web", [{"id": "recRelation"}], True),
    ("goal", None, False), ("goal", [], False), ("goal", "   ", False),
    ("goal", [{"id": "recRelation"}], False), ("cron", "原厂链接", False), ("other-agent", "原厂链接", False),
])
async def test_routine_table_write_obeys_binding_and_source_matrix(setup_lark, monkeypatch, origin, value, allowed):
    from vococo.gateway import clarify

    agent, _, calls = setup_lark
    if origin == "goal-main":
        agent = agents.get(agents.GENERAL_ID)
    change(agent, [binding("yue", "write")])
    source = config.SESSION_KEY if origin == "goal-main" else agents.main_session_key(agent)
    if origin == "other-agent":
        foreign = agents.create("其他 Agent")
        change(foreign, [binding("yue", "write")])
        source = agents.main_session_key(foreign)
    if origin.startswith("web"):
        key = source
    else:
        task = tasks.create("回填", "补规格资料", origin="cron" if origin == "cron" else "chat",
                            dispatch_platform="web", kind="goal", source_session_key=source,
                            source_access=tasks.capture_source_access(source), agent_id=agent["id"])
        assert tasks.set_status(task["id"], "running")
        key = task["session_key"]
    permissions.set_session(key, "standard")
    monkeypatch.setattr(clarify, "background_adapter", lambda: None)
    token = danger.set_task_session(key)
    front = (clarify.set_current(key, SimpleNamespace(platform="web"), key, human_web=origin == "web")
             if origin.startswith("web") else None)
    try:
        args = table_call("base.record-batch-update", {"base-token": "baseA", "table-id": "tblA",
                          "json": {"update_records": {"recA": {"规格": value}}}})
        result = await lark_documents.execute(args)
        assert result["isError"] is not allowed
        assert calls.exists() is allowed
    finally:
        if front is not None:
            clarify.reset_current(front)
        danger.reset_task_session(token)


@pytest.mark.anyio
@pytest.mark.parametrize(("payload", "hint"), [
    ({"field_id_list": ["fldA"], "update_records": {"data": [["内容"]]}}, "rec记录ID"),
    ({"update_records": {"recA": {"": "内容"}}}, "每条必须有明确字段"),
])
async def test_invalid_base_batch_is_rejected_before_approval(setup_lark, monkeypatch, payload, hint):
    agent, _, calls = setup_lark
    change(agent, [binding("yue", "write")])
    approval = AsyncMock()
    monkeypatch.setattr(danger, "require_approval", approval)
    args = table_call("base.record-batch-update", {"base-token": "baseA", "table-id": "tblA", "json": payload})
    result = await lark_documents.execute(args)
    assert result["isError"] and hint in result["content"][0]["text"]
    approval.assert_not_awaited()
    assert not calls.exists()


@pytest.mark.anyio
async def test_dispatched_table_attachment_keeps_workspace_and_approval_checks(setup_lark, monkeypatch):
    from vococo.gateway import clarify

    agent, _, calls = setup_lark
    change(agent, [binding("yue", "write")])
    task = tasks.create("表格附件", "上传授权图片", agent_id=agent["id"],
                        source_session_key=agents.main_session_key(agent))
    key = task["session_key"]
    policy = execution.policy_for_session(key)
    allowed = policy.workspace / "tmp" / "product.jpg"
    other_workspace = worktree.conversation_workspace_path(agents.main_session_key(agent))
    other_workspace.mkdir(parents=True, exist_ok=True)
    private = other_workspace / "product.jpg"
    for path in (allowed, private):
        Image.new("RGB", (16, 16), "white").save(path)
    decisions = ["拒绝", "允许一次"]

    async def present_choice(session_key, choice):
        assert session_key == key and "写入飞书表格" in choice.prompt
        assert not calls.exists()
        answer = decisions.pop(0)
        command = next(command for command, label in choice.options if label.endswith(answer))
        _, clarify_id, index = command.split()
        assert clarify.resolve_current_button(session_key, clarify_id, index)

    monkeypatch.setattr(clarify, "background_adapter", lambda: SimpleNamespace(present_choice=present_choice))
    monkeypatch.setattr(config, "BG_APPROVAL_QUIET", "")
    session = danger.set_task_session(key)
    cwd = danger.set_cwd(str(policy.workspace))
    try:
        assert clarify.current() is None
        args = table_call("base.record-upload-attachment", {
            "base-token": "baseA", "table-id": "tblA", "record-id": "recA", "field-id": "fldA",
        }, profile="yue", image_path=str(allowed))
        rejected = await lark_documents.execute({**args, "image_path": str(private)})
        assert "其他会话" in rejected["content"][0]["text"]
        assert decisions == ["拒绝", "允许一次"]
        assert "未批准" in (await lark_documents.execute(args))["content"][0]["text"]
        assert not calls.exists()
        assert not (await lark_documents.execute(args))["isError"]
        assert not decisions
    finally:
        danger.reset_cwd(cwd)
        danger.reset_task_session(session)
    sent = json.loads(calls.read_text())
    assert sent[:4] == ["--profile", "yue", "base", "+record-upload-attachment"]
    assert "--file=./image.png" in sent and not any(str(allowed) in arg for arg in sent)


@pytest.mark.anyio
@pytest.mark.parametrize(("mode", "background", "approved"), [
    ("full", False, True), ("full", True, True),
    ("standard", True, False), ("standard", True, True),
])
async def test_bound_video_respects_session_permission(setup_lark, monkeypatch, mode, background, approved):
    from vococo.gateway import clarify
    from vococo.tools import lark_videos

    agent, _, _ = setup_lark
    change(agent, [binding("yue", "write")])
    key = agents.main_session_key(agent)
    if background:
        key = tasks.create("文档视频", "上传授权视频", agent_id=agent["id"], source_session_key=key)["session_key"]
    workspace = execution.policy_for_session(key).workspace
    clip = workspace / "tmp" / "clip.mp4"
    clip.write_bytes(b"fixture-video")
    permissions.set_session(key, mode)
    monkeypatch.setattr(lark_videos, "normalize_video", lambda name, data: data)
    cli = AsyncMock(return_value={"ok": True, "data": {"result": "success", "document": {
        "new_blocks": [{"block_type": "file", "block_id": "blkA", "block_token": "fileA"}]}}})
    monkeypatch.setattr(lark_documents, "run_cli", cli)
    prompts = []

    async def present_choice(session_key, choice):
        assert session_key == key and "写入飞书文档" in choice.prompt
        cli.assert_not_awaited()
        prompts.append(choice)
        answer = "允许一次" if approved else "拒绝"
        command = next(command for command, label in choice.options if label.endswith(answer))
        _, clarify_id, index = command.split()
        assert clarify.resolve_current_button(session_key, clarify_id, index)

    adapter = SimpleNamespace(present_choice=present_choice)
    monkeypatch.setattr(clarify, "background_adapter", lambda: adapter)
    monkeypatch.setattr(config, "BG_APPROVAL_QUIET", "")
    front = None if background else clarify.set_current(key, adapter, key)
    task_session = danger.set_task_session(key) if background else None
    cwd = danger.set_cwd(str(workspace))
    try:
        result = await lark_documents.execute({
            "operation": "insert_video", "doc": "docA", "block_id": "blkA", "video_path": str(clip),
        })
    finally:
        danger.reset_cwd(cwd)
        if front is not None:
            clarify.reset_current(front)
        if task_session is not None:
            danger.reset_task_session(task_session)
    assert len(prompts) == (1 if mode == "standard" else 0)
    assert result["isError"] is not approved
    if approved:
        cli.assert_awaited_once()
        assert cli.call_args.kwargs["video"] == b"fixture-video"
    else:
        assert "未批准" in result["content"][0]["text"]
        cli.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(("manual", "field", "direct"), [
    (True, "fldA", True), (True, "图片附件", False), (False, "fldA", False),
])
async def test_attachment_removal_uses_direct_policy_only_for_exact_targets(setup_lark, manual, field, direct):
    from vococo.gateway import clarify

    agent, _, calls = setup_lark
    key = agents.main_session_key(agent)
    args = table_call("base.record-remove-attachment", {
        "base-token": "baseA", "table-id": "tblA", "record-id": "recA", "field-id": field, "file-token": ["fileA"],
    })
    change(agent, [binding("yue")])
    assert "只读" in (await lark_documents.execute(args))["content"][0]["text"]
    change(agent, [binding("yue", "write")])
    prompts = []

    async def present_choice(session_key, choice):
        prompts.append(choice)
        _, clarify_id, index = choice.options[-1][0].split()
        assert clarify.resolve_current_button(session_key, clarify_id, index)

    ctx = clarify.set_current(key, SimpleNamespace(present_choice=present_choice), key, turn_id=1, human_web=manual)
    try:
        result = await lark_documents.execute(args)
    finally:
        clarify.reset_current(ctx)
    assert result["isError"] is not direct and len(prompts) == (0 if direct else 1)
    assert calls.exists() is direct
    if direct:
        sent = json.loads(calls.read_text())
        assert sent[:5] == ["--profile", "yue", "api", "POST",
                            "/open-apis/base/v3/bases/baseA/tables/tblA/remove_attachments"]
        assert sent[5:8] == ["--as", "user", "--format=json"]
        assert json.loads(sent[8].removeprefix("--data=")) == {
            "attachments": {"recA": {"fldA": [{"file_token": "fileA"}]}},
        }


@pytest.mark.anyio
@pytest.mark.parametrize("edit", ["update", "remove", "stale-source"])
async def test_inline_goal_rechecks_live_origin_before_table_write(setup_lark, monkeypatch, edit):
    from vococo.gateway import clarify

    agent, _, calls = setup_lark
    change(agent, [binding("yue", "write")])
    key = agents.main_session_key(agent)
    access = tasks.capture_source_access(key)
    target = {'base-token': 'baseA', 'table-id': 'tblA'}
    task = tasks.create("更新表格", "更新指定记录", origin="chat", dispatch_platform="web",
                        kind="goal", goal={"inline": True, 'lark_resolved': target}, agent_id=agent["id"],
                        source_session_key=key, source_access=access)
    original = lark_documents.run_cli

    async def with_readback(argv, *args, **kwargs):
        if '+record-get' in argv:
            return {'ok': True, 'data': {'record_id_list': ['recA'], 'fields': ['规格'],
                                         'data': [['棉' if calls.exists() else None]]}}
        return await original(argv, *args, **kwargs)

    monkeypatch.setattr(lark_documents, 'run_cli', with_readback)
    assert tasks.set_status(task["id"], "running")
    version = tasks.get(task["id"])["run_version"]
    turn_id = session_store.start_turn(key, "", source_access={
        **access, "inline_goal_id": task["id"], "inline_goal_run": version + (edit == "stale-source"),
    })
    context = clarify.bind_turn(key, turn_id)
    args = (table_call("base.record-remove-attachment", {
        **target, "record-id": "recA", "field-id": "fldA", "file-token": "fileA",
    }) if edit == "remove" else table_call("base.record-batch-update", {
        **target, "json": {"update_records": {"recA": {"规格": "棉"}}},
    }))
    try:
        result = await lark_documents.execute(args)
    finally:
        clarify.unbind_turn(key, turn_id, context)
    assert result['isError'] is (edit != 'update')
    assert calls.exists() is (edit == 'update')


@pytest.mark.anyio
async def test_table_removal_has_own_approval_and_can_read_back(setup_lark, monkeypatch):
    agent, _, calls = setup_lark
    change(agent, [binding("yue", "write")])
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", approve)
    target = {"base-token": "baseA", "table-id": "tblA"}
    assert not (await lark_documents.execute(table_call("base.record-list", target)))["isError"]
    approve.assert_not_awaited()
    removal = table_call("base.record-remove-attachment", {
        **target, "record-id": "recA", "field-id": "fldA", "file-token": ["tokenA", "tokenB"]})
    assert not (await lark_documents.execute(removal))["isError"]
    sent = json.loads(calls.read_text().splitlines()[-1])
    assert {"--file-token=tokenA", "--file-token=tokenB", "--yes"} <= set(sent)
    assert approve.call_args.args[0] == "移除飞书表格附件"
    assert approve.call_args.kwargs["once_only"] is True


@pytest.mark.parametrize("bad", [
    {"profile": "unbound"}, {"as": "bot"}, {"json": "@./secrets.json"}, {"output": "../dump"},
])
def test_table_does_not_allow_profile_identity_or_file_flags(bad):
    from vococo.lark_worker import tables as lark_tables

    with pytest.raises(ValueError):
        lark_tables.command_for(table_call("base.record-batch-update", {
            "base-token": "baseA", "table-id": "tblA", "json": {}, **bad}))


def test_table_read_classification_and_rejects_invalid_writes():
    from vococo.lark_worker import tables as lark_tables

    assert lark_documents.is_read_request(table_call("sheets.cells-get", {}))
    assert not lark_documents.is_read_request(table_call("sheets.cells-set", {}))
    target = {"spreadsheet-token": "s1", "sheet-id": "tab1"}
    for options in (target, {**target, "range": "A1", "cells": {}},
                    {**target, "writes": [{"range": "A1", "cells": []}]}):
        with pytest.raises(ValueError):
            lark_tables.command_for(table_call("sheets.cells-set", options))
    with pytest.raises(ValueError):
        lark_tables.command_for(table_call("base.record-upload-attachment", {
            "base-token": "baseA", "table-id": "tblA", "record-id": "recA", "field-id": ["F1", "F2"],
        }, image_path="/workspace/image.png"))


@pytest.mark.anyio
async def test_attachment_removal_ignores_full_access_and_session_approval(setup_lark, monkeypatch):
    permissions.set_session(danger.current_session_key(), "full")
    single = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "_approve_continuation", single)
    danger._mark_session_approved(danger.current_session_key(), "移除飞书表格附件")
    try:
        assert not await danger.require_approval("移除飞书表格附件", "fixture", once_only=True)
    finally:
        danger.clear_session_approvals(danger.current_session_key())
    single.assert_awaited_once()


@pytest.mark.parametrize("data", [None, {"profile": "yue"}, [binding("--other")],
                                   [binding("yue"), binding("yue")], [binding("yue", "owner")]])
def test_binding_config_does_not_accept_freeform_accounts(data):
    with pytest.raises(ValueError):
        lark_accounts.prepare_update(data)
    assert lark_accounts.stored_profiles({"lark_profiles": data}) == []
    assert lark_accounts.stored_profiles({}) is None
