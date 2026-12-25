"""对话工具的审批、能力校验和重复保护。"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from vococo.core import permissions
from vococo.gateway import settings_store
from vococo.memory import agents, projects
from vococo.tools import agent_management as tools, danger


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def capabilities(isolated, monkeypatch):
    monkeypatch.setattr(settings_store, "list_skills", lambda: [{"name": "design"}])
    monkeypatch.setattr(settings_store, "list_external", lambda: [
        {"name": "penpot", "enabled": True, "url": "secret"},
        {"name": "disabled", "enabled": False},
        {"name": "legacy"},
    ])


def text(result):
    return result["content"][0]["text"]


@pytest.mark.anyio
async def test_create_approval_and_capabilities(capabilities, monkeypatch):
    args = {"name": "UI 设计", "skills": ["design"], "mcp": ["penpot"]}
    assert "未批准" in text(await tools.create_agent.handler(args))
    assert len(agents.list_agents()) == 1
    notices = []

    async def approve(reason, detail):
        notices.append((reason, detail))
        return True

    monkeypatch.setattr(danger, "require_approval", approve)
    assert "已创建" in text(await tools.create_agent.handler(args))
    agent = agents.list_agents()[1]
    assert agent["skills"] == ["design"] and agent["mcp"] == ["penpot"]
    assert "secret" not in str(notices)
    assert "同名" in text(await tools.create_agent.handler(args))
    assert len(notices) == 1
    assert "创建或配置 Agent" in permissions.KEEP_ASKING


@pytest.mark.anyio
async def test_invalid_and_duplicate_paths_do_not_modify(capabilities, monkeypatch, tmp_path):
    async def approve(*args):
        return True

    monkeypatch.setattr(danger, "require_approval", approve)
    path = tmp_path / "project"
    path.mkdir()
    agent = agents.create("旧名", str(path))
    assert "已绑定" in text(await tools.create_agent.handler({"name": "新名", "path": str(path)}))
    assert agents.get(agent["id"])["name"] == "旧名"
    assert "未找到" in text(await tools.create_agent.handler({"name": "新名", "skills": ["不存在"]}))
    assert "未找到" in text(await tools.create_agent.handler({"name": "新名", "mcp": ["disabled"]}))
    assert len(agents.list_agents()) == 2


@pytest.mark.anyio
async def test_update_tristate_denial_and_concurrent_change(capabilities, monkeypatch):
    agent = agents.create("设计")
    agents.update(agent["id"], skills=["design"], mcp=["penpot"])
    assert "未批准" in text(await tools.update_agent.handler({"id": agent["id"], "mcp": []}))
    assert agents.get(agent["id"])["mcp"] == ["penpot"]

    async def approve(*args):
        return True

    monkeypatch.setattr(danger, "require_approval", approve)
    assert "已配置" in text(await tools.update_agent.handler({"id": agent["id"], "skills": None, "mcp": []}))
    assert agents.get(agent["id"])["skills"] is None
    assert agents.get(agent["id"])["mcp"] == []

    async def change_during_approval(*args):
        agents.update(agent["id"], mcp=["penpot"])
        return True

    monkeypatch.setattr(danger, "require_approval", change_during_approval)
    assert "发生变化" in text(await tools.update_agent.handler({"id": agent["id"], "mcp": None}))
    assert agents.get(agent["id"])["mcp"] == ["penpot"]


@pytest.mark.anyio
async def test_symlink_swap_and_legacy_agent(capabilities, monkeypatch, tmp_path):
    first, second, link = tmp_path / "first", tmp_path / "second", tmp_path / "link"
    first.mkdir()
    second.mkdir()
    link.symlink_to(first, target_is_directory=True)

    async def swap(*args):
        link.unlink()
        link.symlink_to(second, target_is_directory=True)
        return True

    monkeypatch.setattr(danger, "require_approval", swap)
    assert "发生变化" in text(await tools.create_agent.handler({"name": "新建", "path": str(link)}))
    assert len(agents.list_agents()) == 1

    projects.upsert_project(str(first))
    agent_id = projects.project_hash(str(first))
    agents.write_doc(agent_id, "AGENT.md", "# 旧项目\n")

    async def approve(*args):
        return True

    monkeypatch.setattr(danger, "require_approval", approve)
    assert "已配置" in text(await tools.update_agent.handler({"id": agent_id, "mcp": ["legacy"]}))
    assert agents.get(agent_id)["mcp"] == ["legacy"]


@pytest.mark.anyio
async def test_cosmetic_settings_without_approval_preserve_revoked_permissions(capabilities, monkeypatch):
    agent = agents.create("原名")
    agents.update(agent["id"], permission="full", mcp=["penpot"])
    original = tools._read_agent
    reads = 0

    def read_and_revoke(agent_id):
        nonlocal reads
        value = original(agent_id)
        reads += 1
        if reads == 1:
            agents.update(agent_id, permission="standard", mcp=[])
        return value

    async def unexpected_approval(*args):
        pytest.fail("普通设置不应弹审批")

    monkeypatch.setattr(tools, "_read_agent", read_and_revoke)
    monkeypatch.setattr(danger, "require_approval", unexpected_approval)
    result = await tools.update_agent.handler({"id": agent["id"], "name": "新名", "avatar": agent["avatar"]})
    assert "已配置" in text(result)
    current = agents.get(agent["id"])
    assert current["name"] == "新名"
    assert current["permission"] == "standard"
    assert current["mcp"] == []


@pytest.mark.anyio
@pytest.mark.parametrize("settings", [
    {"name": ""}, {"name": 1}, {"name": "x" * 41},
    {"avatar": "broken"}, {"avatar": {}}, {"avatar": {"color": []}},
    {"avatar": {"permission": "full"}},
])
async def test_invalid_cosmetic_settings_leave_agent_unchanged(capabilities, settings):
    agent = agents.create("原名")
    assert "未修改" in text(await tools.update_agent.handler({"id": agent["id"], **settings}))
    assert agents.get(agent["id"]) == agent


@pytest.mark.anyio
async def test_access_summary_is_readonly_and_selective(capabilities, monkeypatch, tmp_path):
    agent = agents.create("文档")
    meta = agents._read_meta(agent["id"])
    agents._write_meta(agent["id"], {**meta, "credential": "fixture-do-not-return",
                                     "lark_profiles": [{"profile": "yue", "access": "read", "identity": "f" * 64}]})
    other = tmp_path / "旧项目"
    other.mkdir()
    old = projects.upsert_project(str(other))["hash"]
    agents.write_doc(old, "AGENT.md", "# 旧项目")
    approve = AsyncMock()
    monkeypatch.setattr(danger, "require_approval", approve)
    monkeypatch.setattr(danger, "repository_session_key", lambda: agents.main_session_key(agent))
    rows = json.loads(text(await tools.inspect_agent_access.handler({})))['agents']
    assert [r for r in rows if r['id'] == agent['id']][0]['lark_profiles'] == [{"profile": "yue", "access": "read"}]
    assert any(r['id'] == old for r in rows)
    assert not (agents.home(old) / 'agent.json').exists()
    assert 'fixture-do-not-return' not in str(rows) and 'f' * 64 not in str(rows)
    approve.assert_not_awaited()


@pytest.mark.anyio
async def test_authorize_only_specific_folder_keeps_original_links(capabilities, monkeypatch, tmp_path):
    from vococo.gateway import clarify

    agent = agents.create("资料")
    home = tmp_path.resolve() / "home"
    first, target = home / "Documents" / "原资料", home / "Documents" / "新资料"
    first.mkdir(parents=True)
    target.mkdir()
    monkeypatch.setattr(tools.Path, "home", lambda: home)
    agents.update(agent["id"], links=[{"path": str(first)}])
    ctx = SimpleNamespace(session_key=agents.main_session_key(agent), adapter=SimpleNamespace(platform="web"))
    monkeypatch.setattr(clarify, "current", lambda: ctx)
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", approve)
    assert "请缩小" in text(await tools.authorize_agent_folder.handler({"path": str(home / 'Documents')}))
    assert "已关联" in text(await tools.authorize_agent_folder.handler({"path": str(target)}))
    assert "已经关联" in text(await tools.authorize_agent_folder.handler({"path": str(target)}))
    assert [x['path'] for x in agents.get(agent['id'])['links']] == [str(first), str(target)]
    assert danger._inside_agent_writable(str(target / 'notes.md'), str(agents.home(agent['id'])))
    assert not danger._inside_agent_writable(str(target.parent / 'outside.md'), str(agents.home(agent['id'])))
    approve.assert_awaited_once()
    assert approve.call_args.kwargs['once_only'] is True
    target.rename(target.with_name('已换位置'))
    target.symlink_to(first, target_is_directory=True)
    assert [x['path'] for x in agents.get(agent['id'])['links']] == [str(first)]
    target.unlink()
    target.mkdir()
    assert not danger._inside_agent_writable(str(target / 'notes.md'), str(agents.home(agent['id'])))


@pytest.mark.anyio
async def test_folder_swap_during_approval_is_rejected(capabilities, monkeypatch, tmp_path):
    from vococo.gateway import clarify

    agent = agents.create("资料")
    home = tmp_path.resolve() / "home"
    target = home / "Documents" / "项目"
    target.mkdir(parents=True)
    monkeypatch.setattr(tools.Path, "home", lambda: home)
    ctx = SimpleNamespace(session_key=agents.main_session_key(agent), adapter=SimpleNamespace(platform="web"))
    monkeypatch.setattr(clarify, "current", lambda: ctx)

    async def replace(*args, **kwargs):
        target.rename(target.with_name('原项目'))
        target.mkdir()
        return True

    monkeypatch.setattr(danger, 'require_approval', replace)
    assert "发生变化" in text(await tools.authorize_agent_folder.handler({"path": str(target)}))
    assert agents.get(agent['id'])['links'] == []


@pytest.mark.anyio
async def test_cosmetic_settings_with_capability_changes_still_ask(capabilities):
    agent = agents.create("原名")
    result = await tools.update_agent.handler({"id": agent["id"], "name": "新名", "mcp": []})
    assert "未批准" in text(result)
    assert agents.get(agent["id"]) == agent


@pytest.fixture
def migration_project(isolated, monkeypatch, tmp_path):
    from vococo.gateway import clarify

    home = tmp_path.resolve() / "home"
    old = home / "Documents" / "原项目"
    target = home / "Documents" / "玩具外贸"
    old.mkdir(parents=True)
    target.mkdir()
    monkeypatch.setattr(tools.Path, "home", lambda: home)
    agent = agents.create("玩具外贸", str(old))
    key = agents.main_session_key(agent)
    ctx = SimpleNamespace(session_key=key, adapter=SimpleNamespace(platform="web"))
    monkeypatch.setattr(clarify, "current", lambda: ctx)
    return agent, ctx, old, target


@pytest.mark.anyio
async def test_migrates_workdir_without_changing_history_or_deliverables(migration_project, monkeypatch):
    from vococo.core import execution
    from vococo.memory import deposit, session_store

    agent, ctx, old, target = migration_project
    aid = agent["id"]
    old_hash = agent["project_hash"]
    legacy_key = f"web:p{old_hash}:historical"
    session_store.set_title(legacy_key, "旧会话")
    (old / "原资料.md").write_text("保留原位")
    (target / "AGENTS.md").write_text("新工作目录")
    approve = AsyncMock(return_value=True)
    monkeypatch.setattr(danger, "require_approval", approve)
    assert "已迁移" in text(await tools.update_agent.handler({"id": aid, "workdir": str(target)}))
    current = agents.get(aid)
    assert current["workdir"] == str(target) and current["output_dir"] == str(old)
    assert agents.main_session_key(current) == ctx.session_key
    assert agents.agent_for_session(legacy_key) == agents.agent_for_session(ctx.session_key) == current
    assert session_store.get_title(legacy_key) == "旧会话"
    from vococo.gateway import brain_routes
    from vococo.gateway.adapters.web import _session_metadata

    assert brain_routes._agent_index()[0][old_hash]["id"] == aid
    assert _session_metadata({"key": legacy_key})["project_hash"] == current["project_hash"]
    with pytest.raises(ValueError, match="已迁移"):
        agents.delete(aid, expected_project_hash=old_hash)
    assert projects.path_for_hash(old_hash) == str(old)
    assert [a for a in agents.list_agents() if a["id"] == aid] == [current]
    assert deposit.agent_memory_dir(current) == deposit.agent_memory_dir(agent)
    policy = execution.policy_for_session(ctx.session_key)
    assert policy.source_dir == target and target in policy.writable_roots and policy.output_dir == old
    assert (old / "原资料.md").is_file() and (target / "AGENTS.md").is_file()
    assert "无需迁移" in text(await tools.update_agent.handler({"id": aid, "workdir": str(target)}))
    approve.assert_awaited_once()
    assert approve.call_args.kwargs == {"force_prompt": True, "once_only": True}
    target.rename(target.with_name("已移动"))
    target.mkdir()
    unavailable = execution.policy_for_session(ctx.session_key)
    assert unavailable.source_dir is None and target not in unavailable.writable_roots
    assert [a for a in agents.list_agents() if a["id"] == aid][0]["workdir_available"] is False


@pytest.mark.anyio
async def test_workdir_migration_rejects_other_projects_and_denied_approval(migration_project, monkeypatch):
    agent, ctx, old, target = migration_project
    approve = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "require_approval", approve)
    args = {"id": agent["id"], "workdir": str(target)}
    assert "未批准" in text(await tools.update_agent.handler(args))
    assert not projects.path_for_hash(projects.project_hash(str(target)))
    other = agents.create("其他项目", str(target))
    assert "其他项目" in text(await tools.update_agent.handler(args))
    ctx.session_key = agents.main_session_key(other)
    assert "只能迁移" in text(await tools.update_agent.handler(args))
    assert agents.get(agent["id"])["workdir"] == str(old)
    approve.assert_awaited_once()


@pytest.mark.anyio
async def test_workdir_migration_checks_directory_again_after_approval(migration_project, monkeypatch):
    agent, _, old, target = migration_project

    async def replace(*args, **kwargs):
        target.rename(target.with_name("被替换"))
        target.mkdir()
        return True

    monkeypatch.setattr(danger, "require_approval", replace)
    args = {"id": agent["id"], "workdir": str(target)}
    assert "目录身份在审批期间发生变化" in text(await tools.update_agent.handler(args))
    assert agents.get(agent["id"])["workdir"] == str(old)
