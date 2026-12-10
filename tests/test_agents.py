"""Agent(memory/agents.py):项目升级版的存储、会话归属、提示词注入、定时结果复制、接口。"""
from __future__ import annotations

import anyio
import pytest
from instance_fixture import instance_preferences
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.memory import agents, projects, session_store


@pytest.fixture
def env(isolated, monkeypatch, tmp_path):
    from vococo.core import tasks as task_store

    monkeypatch.setattr(task_store, "_DB", None)
    monkeypatch.setattr(config, "CRON_JOBS_PATH", tmp_path / "data" / "cron_jobs.json")
    proj = tmp_path / "proj"
    proj.mkdir()
    projects.upsert_project(str(proj))
    yield proj
    if task_store._DB is not None:
        task_store._DB.close()
        task_store._DB = None


def test_list_has_general_and_one_per_project(env):
    items = agents.list_agents()
    assert items[0]["id"] == agents.GENERAL_ID and items[0]["main_conv"] == "main"
    h = projects.project_hash(str(env))
    # 2026-10-27 起:项目登记了但没有名字也没有 AGENT.md 的空壳不再出现在列表里
    assert [x["id"] for x in items] == [agents.GENERAL_ID]
    assert not agents.home(h).exists()
    agents.create("proj", str(env))  # 显式建 Agent(或写过 AGENT.md)才算
    a = agents.by_project_hash(h)
    assert a["name"] == "proj" and a["main_conv"].startswith("session:")
    assert session_store.session_binding(a["main_conv"]) == {"agent_id": a["id"], "project_hash": h}
    assert (agents.home(a["id"]) / "agent.json").exists() and (agents.home(a["id"]) / "AGENT.md").exists()
    assert a["avatar"]["shape"] in agents.AVATAR_SHAPES
    assert [x["id"] for x in agents.list_agents()] == [agents.GENERAL_ID, a["id"]]


def test_create_default_dir_and_bind_existing(env, tmp_path):
    a = agents.create("展会跟进")
    # 默认工作目录在 AGENT_WORKSPACES_DIR 下,不进 data/(那是 vococo 仓库,会被当 git 项目开 worktree)
    assert a["workdir"] == str((config.AGENT_WORKSPACES_DIR / a["id"]).resolve())
    assert str(config.DATA_DIR) not in a["workdir"]
    assert a["project_hash"] in {p["hash"] for p in projects.list_projects()}
    assert agents.read_doc(a["id"], "AGENT.md").startswith("# 展会跟进")
    ext = tmp_path / "ext"
    ext.mkdir()
    b = agents.create("外部", str(ext))
    assert b["workdir"] == str(ext.resolve())
    assert agents.create("外部改名", str(ext))["id"] == b["id"]  # 同一目录不重复建
    with pytest.raises(ValueError):
        agents.create("", None)
    with pytest.raises(ValueError):
        agents.create("x", str(tmp_path / "nope"))


def test_update_name_avatar_links(env):
    a = agents.create("旧名")
    a2 = agents.update(a["id"], name="新名", avatar={"shape": "cat", "color": "bad"},
                       links=[{"path": str(env), "note": "项目", "writable": True}, {"path": ""}])
    assert a2["name"] == "新名" and a2["avatar"]["shape"] == "cat"
    assert a2["avatar"]["color"] in agents.AVATAR_COLORS  # 非法值回落默认
    assert agents.read_doc(a["id"], "AGENT.md").startswith("# 新名")
    assert a2["links"] == [{"path": str(env.resolve()), "note": "项目", "writable": True}]
    assert agents.home(a["id"]).name == a["id"]  # 目录名不随名称变
    assert agents.update("nope", name="x") is None


def test_agent_for_session_and_prompt_extra(env):
    from vococo.cron import scheduler

    h = projects.project_hash(str(env))
    a = agents.by_project_hash(h)
    key = f"web:p{h}:c1"
    assert agents.agent_for_session(key)["id"] == a["id"]
    assert agents.agent_for_session("web:abc") is None
    # 只有模板(标题 + 空小节)→ 不注入
    agents.write_doc(a["id"], "AGENT.md", "# proj\n\n## 职责与人格\n\n## 目标\n")
    assert agents.prompt_extra_for_session(key) == ""
    agents.write_doc(a["id"], "AGENT.md", "# proj\n\n## 目标\n\n每月 20 个询盘")
    agents.write_doc(a["id"], "NOTES.md", "- 周一回复率高")
    extra = agents.prompt_extra_for_session(key)
    assert "当前 Agent:proj" in extra and "每月 20 个询盘" in extra and "周一回复率高" in extra
    # 定时任务会话按 job 的 agent_id 找 Agent
    job = scheduler.create_job(name="巡检", prompt="p", schedule={"kind": "cron", "expr": "0 9 * * *"}, agent_id=a["id"])
    assert agents.agent_for_session(job["conv"])["id"] == a["id"]
    assert scheduler.update_job(job["id"], name="巡检", prompt="p", schedule=job["schedule"], agent_id="")
    assert "agent_id" not in scheduler.load_jobs()[0]


@pytest.mark.anyio
@pytest.mark.parametrize("setting,status,kind", [
    (None, "success", None), (True, "success", "done"),
    (None, "error", "error"), (False, "error", None),
])
async def test_cron_result_stays_in_task_even_when_notified(env, monkeypatch, setting, status, kind):
    from vococo.core import task_events
    from vococo.cron import scheduler
    from vococo.gateway.adapters.web_push import PUSH

    a = agents.by_project_hash(projects.project_hash(str(env)))
    key = agents.main_session_key(a)
    session_store.append(key, "历史", "保留原消息")
    before = session_store.load_history(key)
    job = scheduler.create_job(name="巡检", prompt="p", schedule={"kind": "cron", "expr": "0 9 * * *"}, agent_id=a["id"])
    if setting is not None:
        scheduler.set_job_reminders(job["id"], setting)
    pushes = []

    async def notify(**payload):
        pushes.append((payload["conv"], payload["kind"]))
        return 1

    monkeypatch.setattr(config, "PUSH_ON_DONE", True)
    monkeypatch.setattr(PUSH, "notify", notify)
    events = []
    monkeypatch.setattr(task_events, "_main_event_bridge", events.append)
    turn_id = session_store.start_turn(job["conv"], "巡检")
    session_store.finish_turn(turn_id, "执行结果", session_key=job["conv"])
    await scheduler._push_job_result(job["id"], status, "执行结果", None, turn_id=turn_id)

    assert pushes == ([(job["conv"], kind)] if kind else [])
    assert session_store.load_history(key) == before
    assert not session_store.list_sessions(key)[0]["pending_review"]
    assert events == [{"type": "agent_run", "conv": a["main_conv"], "history_changed": False}]
    assert session_store.list_sessions(job["conv"])[0]["pending_review"]
    runs = agents.recent_runs(a["id"], job_id=job["id"])
    assert runs[0]["target_conv"] == job["conv"] and runs[0]["target_turn_id"] == turn_id


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_slow_agent_brief_does_not_block_other_requests(env, monkeypatch):
    import asyncio
    from threading import Event
    from vococo.gateway.adapters.web import WebAdapter

    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), Event()
    brief = agents.brief

    def slow_brief(agent_id):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(2), "读取 Agent 文档时阻塞了其他 Web 请求"
        return brief(agent_id)

    monkeypatch.setattr(agents, "brief", slow_brief)
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "test-token")
    ad = WebAdapter()
    app = web.Application()
    app.add_routes([web.get("/agents", ad._handle_agents), web.get("/healthz", ad._handle_healthz)])
    async with TestClient(TestServer(app)) as c:
        assert (await c.get("/agents")).status == 401
        assert not started.is_set()
        listing = asyncio.create_task(c.get("/agents", headers={"X-Auth-Token": "test-token"}))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            health = await asyncio.wait_for(c.get("/healthz"), timeout=1)
            assert health.status == 200 and not listing.done()
        finally:
            release.set()
            response = await listing
        assert response.status == 200
        assert (await response.json())["agents"][0]["id"] == agents.GENERAL_ID


@pytest.mark.anyio
async def test_agent_routes(env, monkeypatch):
    from vococo.gateway.adapters.web import WebAdapter

    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    ad = WebAdapter()
    app = web.Application()
    app.add_routes([
        web.get("/agents", ad._handle_agents), web.post("/agents/create", ad._handle_agent_create),
        web.post("/agents/update", ad._handle_agent_update), web.get("/agents/doc", ad._handle_agent_doc),
        web.post("/agents/doc", ad._handle_agent_doc_save), web.get("/agents/runs", ad._handle_agent_runs),
        web.get("/agents/files", ad._handle_agent_files), web.get("/agents/goal", ad._handle_agent_goal),
        web.post("/cron/jobs/run", ad._handle_cron_run),
        web.post("/agents/delete", ad._handle_agent_delete),
    ])
    async with TestClient(TestServer(app)) as c:
        # 测试项目是空壳(没名字没 AGENT.md),先建一个 Agent 验证列表第二项
        agents.create("proj", str(env))
        items = (await (await c.get("/agents")).json())["agents"]
        assert [x["id"] for x in items][0] == "general" and items[1]["task_count"] == 0
        r = await c.post("/agents/create", json={"name": "新 Agent"})
        aid = (await r.json())["agent"]["id"]
        assert (await c.post("/agents/create", json={"name": ""})).status == 400
        r = await c.post("/agents/update", json={"id": aid, "name": "改名", "avatar": {"shape": "drop"}})
        assert (await r.json())["agent"]["avatar"]["shape"] == "drop"
        r = await c.post("/agents/update", json={"id": aid, "skills": ["pdf"], "mcp": ["lemlist"]})
        assert (await r.json())["agent"]["skills"] == ["pdf"]
        r = await c.post("/agents/update", json={"id": aid, "skills": None})  # null = 跟随全局,mcp 不动
        got = (await r.json())["agent"]
        assert got["skills"] is None and got["mcp"] == ["lemlist"]
        assert (await c.post("/agents/update", json={"id": "general", "mcp": []})).status == 400
        import subprocess

        repository = env.parent / "website"
        subprocess.run(["git", "init", str(repository)], check=True, capture_output=True)
        r = await c.post("/agents/update", json={"id": aid, "repositories": [str(repository)]})
        assert r.status == 200
        assert (await r.json())["agent"]["repositories"] == [str(repository)]
        assert (await c.post("/agents/update", json={"id": aid, "repositories": [str(env)]})).status == 400
        assert agents.get(aid)["repositories"] == [str(repository)]
        r = await c.post("/agents/update", json={"id": aid, "repositories": []})
        assert (await r.json())["agent"]["repositories"] == []
        assert (await c.post("/agents/doc", json={"id": aid, "name": "NOTES.md", "text": "笔记"})).status == 200
        assert (await (await c.get(f"/agents/doc?id={aid}&name=NOTES.md")).json())["text"] == "笔记"
        assert (await c.get(f"/agents/doc?id={aid}&name=../x")).status == 400
        files = await (await c.get(f"/agents/files?id={aid}")).json()
        assert "AGENT.md" in files["files"] and "NOTES.md" in files["files"]
        assert (await (await c.get(f"/agents/runs?id={aid}")).json())["runs"] == []
        assert (await c.get("/agents/files?id=nope")).status == 404
        assert (await c.get("/agents/doc?id=../../etc&name=AGENT.md")).status == 404
        assert (await c.post("/agents/doc", json={"id": "..", "name": "NOTES.md", "text": "x"})).status == 404
        assert (await c.post("/agents/update", json={"id": "../x", "name": "y"})).status == 404
        g = await (await c.get(f"/agents/goal?id={aid}")).json()
        assert g["review"] is None and g["goal_template"].startswith("# 目标") and aid in g["plan_prompt"] or "PLAN.md" in g["plan_prompt"]
        r = await c.post("/agents/doc", json={"id": aid, "name": "GOAL.md", "text": "# 目标\n\n月入 1 万"})
        rid = (await r.json())["review_job"]
        assert rid and (await (await c.get(f"/agents/goal?id={aid}")).json())["review"]["id"] == rid
        assert (await c.post("/cron/jobs/run", json={"id": "nope"})).status == 404
        for invalid in ("general", "nope", "../x", ""):
            assert (await c.post("/agents/delete", json={"id": invalid})).status == 400
        r = await c.post("/agents/delete", json={"id": aid})
        deleted = await r.json()
        assert r.status == 200 and deleted["ok"] and deleted["id"] == aid
        assert "目标复盘" in deleted["disabled_jobs"]
        assert aid not in {a["id"] for a in (await (await c.get("/agents")).json())["agents"]}
        assert (await c.post("/agents/delete", json={"id": aid})).status == 400


def test_goal_loop_review_job_and_run_log(env):
    from vococo.cron import scheduler

    a = agents.create("外贸")
    assert agents.read_doc(a["id"], "AGENT.md").count("## 目标") == 0  # 目标挪到 GOAL.md
    assert agents.ensure_goal_review(a["id"]) is None  # 没写目标不挂复盘
    agents.write_doc(a["id"], "GOAL.md", agents.GOAL_TEMPLATE)
    assert agents.ensure_goal_review(a["id"]) is None  # 只有模板也不算
    agents.write_doc(a["id"], "GOAL.md", "# 目标\n\n每月 20 个询盘\n\n## 不做\n\n周末不发\n\n## 复盘记录\n\n- 09-01 旧记录\n")
    job = agents.ensure_goal_review(a["id"])
    assert job and agents.ensure_goal_review(a["id"])["id"] == job["id"]  # 只挂一条
    saved = scheduler.load_jobs()[0]
    assert saved["role"] == agents.REVIEW_ROLE and saved["agent_id"] == a["id"]
    assert a["home"] in saved["prompt"] and saved["schedule"]["expr"] == agents.REVIEW_CRON
    extra = agents.prompt_extra(agents.get(a["id"]))
    assert "每月 20 个询盘" in extra and "周末不发" in extra and "还没拆" in extra
    assert "旧记录" not in extra  # 复盘记录不常驻提示词
    agents.record_run(a["id"], {"id": "j1", "name": "发信"}, "success", "发了 60 封")
    logs = list((agents.home(a["id"]) / "runs").glob("*.md"))
    assert len(logs) == 1 and "发了 60 封" in logs[0].read_text(encoding="utf-8")


def test_writes_in_agent_home_auto_allowed(env, monkeypatch):
    from vococo.tools import danger

    h = projects.project_hash(str(env))
    a = agents.by_project_hash(h)
    # 测试目录在系统临时目录下,classify 会按草稿目录放行,这里直接测判定函数
    monkeypatch.setattr(danger, "_current_session_key", lambda: f"web:p{h}:c1")
    cwd = str(env)
    assert danger._inside_agent_writable(str(agents.home(a["id"]) / "PLAN.md"), cwd)
    assert not danger._inside_agent_writable(str(agents.root_dir() / "zzz" / "x.md"), cwd)
    ext = env.parent / "ext2"
    ext.mkdir()
    agents.update(a["id"], links=[{"path": str(ext), "writable": True}])
    assert danger._inside_agent_writable(str(ext / "a.txt"), cwd)
    monkeypatch.setattr(danger, "_current_session_key", lambda: "web:abc")
    assert not danger._inside_agent_writable(str(agents.home(a["id"]) / "PLAN.md"), cwd)


def test_brief_for_welcome_screen(env):
    a = agents.create("展会")
    assert agents.brief(a["id"]) == {"summary": "", "goal": "", "has_plan": False}
    agents.write_doc(a["id"], "AGENT.md", "# 展会\n\n## 职责与人格\n\n跟进展会客户,说话直接。\n\n## 常用资源\n\nemail")
    agents.write_doc(a["id"], "GOAL.md", "# 目标\n\n10 月拿 30 张名片\n\n## 成功标准\n\n- x\n")
    agents.write_doc(a["id"], "PLAN.md", "# 计划\n\n- [ ] 做名片\n")
    assert agents.brief(a["id"]) == {"summary": "跟进展会客户,说话直接。", "goal": "10 月拿 30 张名片", "has_plan": True}


def test_skills_and_mcp_lists(env):
    h = projects.project_hash(str(env))
    a = agents.by_project_hash(h)
    key = f"web:p{h}:c1"
    assert a["skills"] is None and a["mcp"] is None  # 默认跟随全局
    from vococo.memory import deposit

    default_rt = {**dict.fromkeys(agents.RUNTIME_KEYS), "memory_sections": agents.default_memory_sections(),
                  "memory_dir": str(deposit.agent_memory_dir(a))}
    assert agents.runtime_for_session(key) == default_rt  # 项目 Agent 默认只带通用记忆分节
    a2 = agents.update(a["id"], skills=["pdf", " pdf ", ""], mcp=[])
    assert a2["skills"] == ["pdf"] and a2["mcp"] == []  # 去重去空;空列表 = 一个都不用
    assert agents.runtime_for_session(key) == {**default_rt, "skills": ["pdf"], "mcp": []}
    a3 = agents.update(a["id"], name="改名")  # 不传 = 不动
    assert a3["skills"] == ["pdf"]
    assert agents.update(a["id"], skills=None)["skills"] is None  # None = 改回跟随全局
    assert "skills" not in agents._read_meta(a["id"])
    with pytest.raises(ValueError):
        agents.update(agents.GENERAL_ID, mcp=["lemlist"])  # 总助理就是全局配置
    with pytest.raises(ValueError):
        agents.update(a["id"], skills="pdf")
    assert agents.runtime_for_session("web:abc") == dict.fromkeys(agents.RUNTIME_KEYS)
    assert agents.runtime_for_session(None) == dict.fromkeys(agents.RUNTIME_KEYS)


def test_dispatch_agent_defaults_to_source_and_resolves_explicit_target(env):
    from vococo.core import task_runner

    src = agents.create("开发", str(env))
    other = agents.create("外贸")
    src_key = f"web:p{src['project_hash']}:c1"
    assert task_runner._task_agent_id(None, src_key) == src["id"]
    assert task_runner._task_agent_id(other["name"], src_key) == other["id"]
    assert task_runner._task_agent_id(other["id"], src_key) == other["id"]
    assert task_runner._task_agent_id(None, config.SESSION_KEY) == agents.GENERAL_ID
    with pytest.raises(ValueError, match="不存在"):
        task_runner._task_agent_id("不存在的 Agent", src_key)


def test_delete_agent_archives_and_hides(env):
    """删除 = 软删:名下定时任务停用、项目隐藏、家目录归档进 .deleted/,
    list_agents / list_delegate_agents 都查不到,其他 Agent 不受影响。"""
    from vococo.core import delegation
    from vococo.cron import scheduler

    keep = agents.create("留着")
    gone = agents.create("要删的")
    job = scheduler.create_job(name="巡检", prompt="p", schedule={"kind": "cron", "expr": "0 9 * * *"},
                               agent_id=gone["id"])
    home = agents.home(gone["id"])
    assert home.is_dir()
    workfile = config.AGENT_WORKSPACES_DIR / gone["id"] / "keep.txt"
    workfile.write_text("工作数据不动", encoding="utf-8")

    out = agents.delete(gone["id"])
    assert out["id"] == gone["id"] and "巡检" in out["disabled_jobs"]

    assert agents.get(gone["id"]) is None
    assert gone["id"] not in {a["id"] for a in agents.list_agents()}
    assert gone["id"] not in {a["id"] for a in delegation.discover()}
    assert keep["id"] in {a["id"] for a in agents.list_agents()}
    # 家目录归档,不真删
    assert not home.exists()
    assert workfile.read_text(encoding="utf-8") == "工作数据不动"
    archived = list((agents.root_dir() / agents.DELETED_DIR).glob(f"{gone['id']}-*"))
    assert len(archived) == 1 and (archived[0] / "agent.json").exists() and (archived[0] / "AGENT.md").exists()
    # 项目记录隐藏,原工作目录不会被自动补回列表
    assert gone["project_hash"] not in {p["hash"] for p in projects.list_projects()}
    assert gone["id"] not in {a["id"] for a in agents.list_agents()}
    # 定时任务停用但保留
    saved = next(j for j in scheduler.load_jobs() if j["id"] == job["id"])
    assert saved["enabled"] is False and saved["agent_id"] == gone["id"]


def test_delete_accepts_project_hash_id(env):
    """项目哈希型 Agent(id = 项目哈希)也能删:隐藏项目 + 归档目录。"""
    h = projects.project_hash(str(env))
    a = agents.by_project_hash(h)
    assert a["id"] == h and agents.home(h).is_dir()
    agents.delete(h)
    assert h not in {p["hash"] for p in projects.list_projects()}
    assert h not in {x["id"] for x in agents.list_agents()}
    assert not agents.home(h).exists()
    assert list((agents.root_dir() / agents.DELETED_DIR).glob(f"{h}-*"))
    assert agents.get(h) is None
    assert agents.by_project_hash(h) is None
    assert not agents.home(h).exists()


def test_delete_rejects_general_and_unknown(env):
    with pytest.raises(ValueError):
        agents.delete(agents.GENERAL_ID)
    with pytest.raises(ValueError):
        agents.delete("nope")
    with pytest.raises(ValueError):
        agents.delete("../x")


def test_list_skips_orphan_project_without_name_or_doc(env, tmp_path):
    """项目没有任何 agent.json 也没有 AGENT.md 时,list_agents 不再自动补建空壳。"""
    orphan = tmp_path / "orphan"
    orphan.mkdir()
    p = projects.upsert_project(str(orphan))
    ids = {a["id"] for a in agents.list_agents()}
    assert p["hash"] not in ids
    assert not agents.home(p["hash"]).exists()
