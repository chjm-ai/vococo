"""定时任务管理界面的接口:/cron/sidebar、/cron/jobs/create|update|enable|delete。

只测新接口本身(数据模型见 vococo/cron/scheduler.py 的 job 结构注释:
每个任务一条专属会话 conv=session:<uuid>(独立于 job_id 和 task_id),创建/启停/删除都不经过 danger 审批——
这是用户在管理界面上的直接操作,不是 agent 代为执行,见与用户的设计讨论)。
"""
from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.gateway.adapters.web import WebAdapter
from vococo.memory import session_store


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def cron_web_app(isolated, monkeypatch):
    from vococo.core import tasks as task_store

    monkeypatch.setattr(task_store, "_DB", None)
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    data = isolated / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config, "CRON_JOBS_PATH", data / "cron_jobs.json")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes(
        [
            web.get("/cron/sidebar", adapter._handle_cron_sidebar),
            web.get("/cron/jobs/detail", adapter._handle_cron_job_detail),
            web.post("/conv/read", adapter._handle_conv_read),
            web.post("/conv/pin", adapter._handle_conv_pin),
            web.post("/cron/jobs/create", adapter._handle_cron_create),
            web.post("/cron/jobs/update", adapter._handle_cron_update),
            web.post("/cron/jobs/enable", adapter._handle_cron_set_enabled),
            web.post("/cron/jobs/reminders", adapter._handle_cron_reminders),
            web.post("/cron/jobs/delete", adapter._handle_cron_delete),
        ]
    )
    yield app
    if task_store._DB is not None:
        task_store._DB.close()
        task_store._DB = None


@pytest.mark.anyio
async def test_late_read_cannot_clear_newer_result(cron_web_app):
    key = config.resolve_session_key("web", "read-race")
    first = session_store.append_external(key, "先到的结果", "first")
    latest = session_store.append_external(key, "后来未看的结果", "second")
    session_store.set_pending_review(key, True)
    async with TestClient(TestServer(cron_web_app)) as client:
        response = await client.post("/conv/read", json={"conv": "read-race", "through_turn_id": first})
        assert (await response.json())["cleared"] is False
        assert next(r for r in session_store.list_sessions("web:") if r["key"] == key)["pending_review"]
        response = await client.post("/conv/read", json={"conv": "read-race", "through_turn_id": latest})
        assert (await response.json())["cleared"] is True
        assert not next(r for r in session_store.list_sessions("web:") if r["key"] == key)["pending_review"]


@pytest.mark.anyio
@pytest.mark.parametrize("turn_id", [-1, "1", True, None])
async def test_read_rejects_invalid_message_number(cron_web_app, turn_id):
    async with TestClient(TestServer(cron_web_app)) as client:
        response = await client.post("/conv/read", json={"conv": "main", "through_turn_id": turn_id})
        assert response.status == 400


@pytest.mark.anyio
async def test_read_without_message_number_remains_compatible(cron_web_app):
    key = config.resolve_session_key("web", "main")
    session_store.append(key, "问题", "回复")
    session_store.set_pending_review(key, True)
    async with TestClient(TestServer(cron_web_app)) as client:
        response = await client.post("/conv/read", json={"conv": "main"})
        assert (await response.json())["ok"]
    assert not next(r for r in session_store.list_sessions("") if r["key"] == key)["pending_review"]


@pytest.mark.anyio
async def test_sidebar_empty_then_create_shows_job(cron_web_app):
    async with TestClient(TestServer(cron_web_app)) as client:
        resp = await client.get("/cron/sidebar")
        assert (await resp.json())["jobs"] == []

        resp = await client.post(
            "/cron/jobs/create",
            json={
                "name": "晨间简报",
                "prompt": "汇总今天的安排",
                "schedule": {"kind": "cron", "expr": "0 8 * * *"},
            },
        )
        assert resp.status == 200
        job = (await resp.json())["job"]
        assert job["conv"].startswith("session:")
        assert session_store.session_binding(job["conv"]) == {"agent_id": "general", "project_hash": None}
        assert job["enabled"] is True

        resp = await client.get("/cron/sidebar")
        jobs = (await resp.json())["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["conv"] == job["conv"]
        assert jobs[0]["title"] == "晨间简报"
        assert jobs[0]["schedule_desc"] == "0 8 * * *"
        assert jobs[0]["enabled"] is True


@pytest.mark.anyio
@pytest.mark.parametrize("legacy", [False, True], ids=["session", "legacy-task"])
async def test_cron_can_be_pinned_before_first_run(cron_web_app, legacy):
    from vococo.cron import scheduler

    job = scheduler.create_job(name="稍后处理", prompt="汇总", schedule={"kind": "cron", "expr": "0 8 * * *"})
    if legacy:
        jobs = scheduler.load_jobs()
        jobs[0]["conv"] = f"task:{job['id']}"
        scheduler.save_jobs(jobs)
        job = jobs[0]
    async with TestClient(TestServer(cron_web_app)) as client:
        row = (await (await client.get("/cron/sidebar")).json())["jobs"][0]
        assert row["pinned"] is False
        assert row["turns"] == 0
        for pinned in (True, False):
            response = await client.post("/conv/pin", json={"conv": job["conv"], "pinned": pinned})
            assert response.status == 200
            row = (await (await client.get("/cron/sidebar")).json())["jobs"][0]
            assert row["pinned"] is pinned
            assert row["enabled"] is True
            assert row["turns"] == 0


@pytest.mark.anyio
async def test_create_accepts_and_normalizes_cwd(cron_web_app, tmp_path):
    async with TestClient(TestServer(cron_web_app)) as client:
        cwd = tmp_path / "obsidian-project"
        cwd.mkdir()
        resp = await client.post(
            "/cron/jobs/create",
            json={
                "name": "整理笔记", "prompt": "整理项目文档",
                "schedule": {"kind": "cron", "expr": "0 8 * * *"}, "cwd": str(cwd),
            },
        )
        assert resp.status == 200
        assert (await resp.json())["job"]["cwd"] == str(cwd.resolve())


@pytest.mark.anyio
async def test_create_rejects_bad_cron_and_empty_fields(cron_web_app):
    async with TestClient(TestServer(cron_web_app)) as client:
        resp = await client.post(
            "/cron/jobs/create",
            json={"name": "坏任务", "prompt": "x", "schedule": {"kind": "cron", "expr": "not a cron"}},
        )
        assert resp.status == 400

        resp = await client.post(
            "/cron/jobs/create", json={"name": "", "prompt": "", "schedule": {}}
        )
        assert resp.status == 400


@pytest.mark.anyio
async def test_enable_and_delete(cron_web_app):
    async with TestClient(TestServer(cron_web_app)) as client:
        resp = await client.post(
            "/cron/jobs/create",
            json={
                "name": "每周复盘",
                "prompt": "回顾这周",
                "schedule": {"kind": "cron", "expr": "0 21 * * 0"},
            },
        )
        job = (await resp.json())["job"]

        resp = await client.post("/cron/jobs/enable", json={"id": job["id"], "enabled": False})
        assert resp.status == 200
        assert (await resp.json())["job"]["enabled"] is False

        resp = await client.get("/cron/sidebar")
        assert (await resp.json())["jobs"][0]["enabled"] is False

        # 运行结果落进专属会话后,删除任务应该把会话历史一起清掉
        session_store.append(job["conv"], "回顾这周", "本周完成了 A/B")
        resp = await client.post("/cron/jobs/delete", json={"id": job["id"]})
        assert resp.status == 200

        resp = await client.get("/cron/sidebar")
        assert (await resp.json())["jobs"] == []
        assert session_store.load_recent(job["conv"]) == []


@pytest.mark.anyio
async def test_sidebar_reports_pending_review_after_run(cron_web_app):
    """跑完一次任务(落库 + 标未读)后,侧边栏得看得到那颗灰点——session_summary()本身
    不带这个字段,是靠 list_sessions() 单独查回来合并的,回归见 web.py 里的注释。"""
    async with TestClient(TestServer(cron_web_app)) as client:
        resp = await client.post(
            "/cron/jobs/create",
            json={"name": "晨间简报", "prompt": "汇总", "schedule": {"kind": "cron", "expr": "0 8 * * *"}},
        )
        job = (await resp.json())["job"]

        session_store.append(job["conv"], "汇总", "今天没什么特别的")
        session_store.set_pending_review(job["conv"], True)

        resp = await client.get("/cron/sidebar")
        row = (await resp.json())["jobs"][0]
        assert row["pending_review"] is True


@pytest.mark.anyio
async def test_summary_omits_edit_config_but_detail_and_legacy_keep_it(cron_web_app):
    payload = {"name": "巡检", "prompt": "任务说明" * 2000, "mode": "script",
               "command": "python3 check.py", "summarize_prompt": "异常时总结",
               "model": "test-model", "schedule": {"kind": "webhook"},
               "target": {"platform": "web", "chat_id": "test"}}
    async with TestClient(TestServer(cron_web_app)) as client:
        job = (await (await client.post("/cron/jobs/create", json=payload)).json())["job"]
        session_store.set_pending_review(job["conv"], True)
        legacy_resp = await client.get("/cron/sidebar")
        summary_resp = await client.get("/cron/sidebar?summary=1")
        legacy, summary = [(await resp.json())["jobs"][0] for resp in (legacy_resp, summary_resp)]
        edit_keys = {"prompt", "summarize_prompt", "command", "cwd", "target", "mode", "schedule"}
        assert edit_keys.isdisjoint(summary)
        assert summary == {k: v for k, v in legacy.items() if k not in edit_keys}
        assert summary["pending_review"] and summary["model"] == "test-model"
        assert summary["schedule_desc"] == "Webhook 触发"
        assert job["schedule"]["secret"] not in await summary_resp.text()
        assert len(await summary_resp.read()) < len(await legacy_resp.read()) // 5

        resp = await client.get("/cron/jobs/detail", params={"id": job["id"]})
        detail = (await resp.json())["job"]
        assert detail["job_id"] == job["id"] and detail["conv"] == job["conv"]
        assert {k: detail[k] for k in edit_keys} == {k: legacy[k] for k in edit_keys}
        assert detail["schedule"]["secret"] == job["schedule"]["secret"]


@pytest.mark.anyio
async def test_cron_reminders_updates_only_the_setting(cron_web_app, monkeypatch):
    from vococo.cron import scheduler

    async with TestClient(TestServer(cron_web_app)) as client:
        job = scheduler.create_job(name="工作简报", prompt="整理日报",
                                   schedule={"kind": "interval", "minutes": 60})
        job.update(next_run_at=123, fail_streak=3)
        scheduler.save_jobs([job])
        async def summary():
            return (await (await client.get("/cron/sidebar?summary=1")).json())["jobs"][0]

        assert (await summary())["reminders_enabled"] is None
        for option in ({"id": job["id"]}, {"id": job["id"], "reminders_enabled": "false"}, []):
            response = await client.post("/cron/jobs/reminders", json=option)
            assert response.status == 400
        missing = await client.post("/cron/jobs/reminders", json={"id": "missing", "reminders_enabled": False})
        assert missing.status == 404
        session_store.set_pending_review(job["conv"], True)
        for enabled in (False, True, None):
            response = await client.post("/cron/jobs/reminders", json={"id": job["id"], "reminders_enabled": enabled})
            assert response.status == 200
            expected = job if enabled is None else {**job, "reminders_enabled": enabled}
            assert scheduler.load_jobs(migrate=False) == [expected]
            row = await summary()
            assert row["reminders_enabled"] is enabled and row["pending_review"]
        monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "required")
        response = await client.post("/cron/jobs/reminders", json={"id": job["id"], "reminders_enabled": False})
        assert response.status == 401


@pytest.mark.anyio
async def test_job_detail_readonly_exact_id_and_auth(cron_web_app, monkeypatch):
    raw = '[{"id":"old","name":"旧任务","prompt":"原文","schedule":{"kind":"once"}}]'
    config.CRON_JOBS_PATH.write_text(raw, encoding="utf8")
    async with TestClient(TestServer(cron_web_app)) as client:
        assert (await client.get("/cron/jobs/detail")).status == 400
        assert (await client.get("/cron/jobs/detail", params={"id": "旧任务"})).status == 404
        detail = (await (await client.get("/cron/jobs/detail?id=old")).json())["job"]
        assert detail["conv"] == "task:old" and detail["prompt"] == "原文"
        assert config.CRON_JOBS_PATH.read_text(encoding="utf8") == raw
        monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "test-token")
        assert (await client.get("/cron/jobs/detail?id=old")).status == 401


@pytest.mark.anyio
async def test_enable_unknown_id_404(cron_web_app):
    async with TestClient(TestServer(cron_web_app)) as client:
        resp = await client.post("/cron/jobs/enable", json={"id": "ghost", "enabled": True})
        assert resp.status == 404
        resp = await client.post("/cron/jobs/delete", json={"id": "ghost"})
        assert resp.status == 404


@pytest.mark.anyio
async def test_update_edits_fields_and_sidebar_reflects_it(cron_web_app):
    async with TestClient(TestServer(cron_web_app)) as client:
        resp = await client.post(
            "/cron/jobs/create",
            json={
                "name": "晨间简报",
                "prompt": "汇总今天的安排",
                "schedule": {"kind": "cron", "expr": "0 8 * * *"},
            },
        )
        job = (await resp.json())["job"]

        resp = await client.post(
            "/cron/jobs/update",
            json={
                "id": job["id"],
                "name": "晚间简报",
                "prompt": "汇总今天完成了什么",
                "schedule": {"kind": "cron", "expr": "0 21 * * *"},
                "target": {"platform": "web", "chat_id": "conv1"},
            },
        )
        assert resp.status == 200
        updated = (await resp.json())["job"]
        assert updated["name"] == "晚间简报"
        assert updated["prompt"] == "汇总今天完成了什么"
        assert updated["schedule"] == {"kind": "cron", "expr": "0 21 * * *"}
        assert updated["target"] == {"platform": "web", "chat_id": "conv1"}
        assert updated["cwd"] is None
        assert updated["id"] == job["id"]
        assert updated["conv"] == job["conv"]  # 编辑不改 id/conv

        resp = await client.get("/cron/sidebar")
        row = (await resp.json())["jobs"][0]
        assert row["title"] == "晚间简报"
        assert row["schedule_desc"] == "0 21 * * *"
        assert row["prompt"] == "汇总今天完成了什么"


@pytest.mark.anyio
async def test_update_rejects_bad_cron_and_unknown_id(cron_web_app):
    async with TestClient(TestServer(cron_web_app)) as client:
        resp = await client.post(
            "/cron/jobs/create",
            json={"name": "任务", "prompt": "x", "schedule": {"kind": "cron", "expr": "0 8 * * *"}},
        )
        job = (await resp.json())["job"]

        resp = await client.post(
            "/cron/jobs/update",
            json={"id": job["id"], "name": "任务", "prompt": "x", "schedule": {"kind": "cron", "expr": "bad"}},
        )
        assert resp.status == 400

        resp = await client.post(
            "/cron/jobs/update",
            json={"id": "ghost", "name": "a", "prompt": "b", "schedule": {"kind": "cron", "expr": "0 8 * * *"}},
        )
        assert resp.status == 404


@pytest.mark.anyio
async def test_create_script_job_and_expose_fields_in_sidebar(cron_web_app):
    """管理界面可完整创建脚本任务,侧栏回填编辑需要的执行字段。"""
    async with TestClient(TestServer(cron_web_app)) as client:
        payload = {
            "name": "固定巡检", "prompt": "检查状态", "mode": "script",
            "command": "python3 ~/scripts/check.py", "summarize_prompt": "有异常才说明",
            "schedule": {"kind": "cron", "expr": "0 8 * * *"},
        }
        resp = await client.post("/cron/jobs/create", json=payload)
        assert resp.status == 200
        job = (await resp.json())["job"]
        assert job["mode"] == "script"
        assert job["command"] == payload["command"]

        resp = await client.get("/cron/sidebar")
        row = (await resp.json())["jobs"][0]
        assert row["mode"] == "script"
        assert row["command"] == payload["command"]
        assert row["summarize_prompt"] == payload["summarize_prompt"]

        payload["command"] = ""
        resp = await client.post("/cron/jobs/create", json=payload)
        assert resp.status == 400
        assert "需要非空 command" in (await resp.json())["error"]
