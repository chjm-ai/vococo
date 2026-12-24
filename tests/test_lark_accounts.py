"""飞书绑定通过真实设置 API 和受控 CLI 子进程验证，不连接真实飞书。"""
import json
import os
import sys
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import lark_accounts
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
                      f"    with Path({str(calls)!r}).open('a') as f: f.write(json.dumps(args)+'\\n')\n"
                      "    print(json.dumps({'ok': args[1] != 'other', 'data': {'profile': args[1]}}))\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", os.pathsep.join((str(tmp_path), os.environ["PATH"])))
    monkeypatch.setattr(config, "AGENT_WORKSPACES_DIR", isolated / "agents-workspaces")
    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", True)
    monkeypatch.setattr(lark_accounts, "MANAGED_WRITE_ENABLED", True)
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
    approve = AsyncMock()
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
    approve.assert_not_awaited()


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
async def test_pilot_withholds_result_after_profile_changes(setup_lark, monkeypatch):
    agent, profiles, _ = setup_lark
    monkeypatch.setattr(lark_accounts, "MANAGED_WRITE_ENABLED", False)
    with pytest.raises(ValueError, match="只开放只读"):
        change(agent, [binding("yue", "write")])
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


@pytest.mark.parametrize("data", [None, {"profile": "yue"}, [binding("--other")],
                                   [binding("yue"), binding("yue")], [binding("yue", "owner")]])
def test_binding_config_does_not_accept_freeform_accounts(data):
    with pytest.raises(ValueError):
        lark_accounts.prepare_update(data)
    assert lark_accounts.stored_profiles({"lark_profiles": data}) == []
    assert lark_accounts.stored_profiles({}) is None
