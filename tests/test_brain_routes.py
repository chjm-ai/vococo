"""受限桥通过真实 HTTP 和临时数据库验证，不启动模型。"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import permissions, task_runner, tasks
from vococo.gateway import brain_routes as brain, settings_store, task_routes
from vococo.memory import agents, approvals, session_store
from vococo.tools import danger

pytestmark = pytest.mark.anyio
TOKEN = "bridge-test-token-" + "x" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CREATE = {"title": "测试任务", "prompt": "请整理资料", "idempotency_key": "request-0001"}
PUBLIC = {"id", "title", "status", "model", "agent_id", "agent", "progress", "result",
          "next_offset", "cancel_requested"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def bridge_db(isolated, monkeypatch):
    monkeypatch.setattr(tasks, "_DB", None)
    monkeypatch.setattr(config, "CRON_JOBS_PATH", isolated / "cron.json")
    monkeypatch.setattr(settings_store, "_PATH", isolated / "settings.json")
    monkeypatch.setenv("VOCOCO_BRAIN_BRIDGE_TOKEN", TOKEN)
    monkeypatch.setenv("VOCOCO_BRAIN_AGENT_ID", "123456abcd")
    monkeypatch.setattr(task_runner, "_maybe_start_next", Mock())
    for aid in ("123456abcd", "abcdef1234"):
        workdir = isolated / aid
        workdir.mkdir()
        agents._write_meta(aid, {"name": aid, "workdir": str(workdir), "permission": "full",
                                 "disallowed_tools": ["WebFetch"], "execution_mode": "project"})
    yield isolated
    if tasks._DB is not None:
        tasks._DB.close()
        tasks._DB = None


@pytest.fixture
async def client(bridge_db):
    app = web.Application()
    task_routes.register_routes(app)
    async with TestClient(TestServer(app)) as api:
        yield api


async def post(client, operation, payload, status=200, headers=None):
    response = await client.post(f"/internal/brain/{operation}", json=payload,
                                 headers=AUTH if headers is None else headers)
    assert response.status == status, await response.text()
    return await response.json()


async def create(client, **changes):
    return await post(client, "create_task", {**CREATE, **changes})


def session(aid="123456abcd"):
    return agents.main_session_key(agents.get(aid))


def turn(user="问题", assistant="回复", key=None):
    key = key or session()
    tid = session_store.start_turn(key, user)
    session_store.finish_turn(tid, assistant)
    return tid


async def test_continue_owned_task_once_and_reject_busy(client, monkeypatch):
    created = await create(client)
    task_id = created["id"]
    payload = {"id": task_id, "instruction": "继续处理第二个需求", "idempotency_key": "continue-0001"}
    start = Mock(return_value=True)
    monkeypatch.setattr(task_runner, "start_claimed", start)
    await post(client, "continue_task", payload, 409)
    start.assert_not_called()
    assert tasks.set_status(task_id, "running")
    assert tasks.set_status(task_id, "done")
    await post(client, "continue_task", payload, 409)  # 无法恢复上下文时不假装续接
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    result = await post(client, "continue_task", payload)
    assert result["id"] == task_id and result["continuation"] == "accepted"
    assert start.call_count == 1 and start.call_args.args[1] == payload["instruction"]
    await post(client, "continue_task", payload)
    assert start.call_count == 1
    await post(client, "continue_task", {**payload, "instruction": "不同需求"}, 409)
    await post(client, "continue_task", {**payload, "id": "not-owned"}, 404)


def register_gpt_models():
    """把 GPT 档位放进临时设置，模拟线上已配置的 codex 模型。"""
    assert settings_store.upsert_web_extra_model("gpt-6.2-sol", "GPT-6.2 Sol（订阅）", group="codex") is None
    assert settings_store.upsert_web_extra_model("gpt-6.2-astra", "GPT-6.2 Astra（订阅）", group="codex") is None


async def test_create_task_model_choice_and_default_receipt(client):
    register_gpt_models()
    picked = await create(client, model="GPT-6.2 Sol")
    assert picked["model"] == "gpt-6.2-sol" and picked["status"] == "queued"
    assert (picked["agent_id"], picked["agent"]) == ("123456abcd", "123456abcd")
    assert session_store.get_chosen_model(tasks.session_key(picked["id"])) == "gpt-6.2-sol"
    assert (await post(client, "get_task", {"id": picked["id"]}))["model"] == "gpt-6.2-sol"
    # 同键同内容重放：返回同一任务，模型不变
    replay = await create(client, model="gpt-6.2-sol")
    assert (replay["id"], replay["model"]) == (picked["id"], "gpt-6.2-sol")
    # 同键换模型是另一份请求，不能悄悄沿用旧任务
    await post(client, "create_task", {**CREATE, "model": "gpt-6.2-astra"}, 409)
    # 不传模型时沿用服务端默认，回执要如实报出来
    default = await create(client, idempotency_key="request-0002")
    assert default["model"] == config.MODEL
    assert session_store.get_chosen_model(tasks.session_key(default["id"])) == ""


async def test_task_receipt_keeps_executed_model_after_later_session_model_switch(client):
    """网页端事后打开/切换/追问任务会话不能让回执改写任务执行模型。"""
    register_gpt_models()
    picked = await create(client, model="gpt-6.2-sol")
    key = tasks.session_key(picked["id"])
    tasks.set_run_model(picked["id"], "gpt-6.2-sol")
    assert tasks.set_status(picked["id"], "running") and tasks.set_status(picked["id"], "done")
    session_store.update_context(key, 10, 200000, "gpt-6.2-sol")
    session_store.set_chosen_model(key, "gpt-6.2-astra")
    result = await post(client, "get_task", {"id": picked["id"]})
    assert result["model"] == "gpt-6.2-sol"
    assert session_store.get_chosen_model(key) == "gpt-6.2-astra"
    # 网页端在任务会话里追问并换模型：session_meta.model 被改写成追问模型，回执仍不变
    session_store.update_context(key, 10, 200000, "gpt-6.2-astra")
    assert (await post(client, "get_task", {"id": picked["id"]}))["model"] == "gpt-6.2-sol"

    default = await create(client, idempotency_key="request-0003")
    dkey = tasks.session_key(default["id"])
    assert tasks.set_status(default["id"], "running") and tasks.set_status(default["id"], "done")
    session_store.update_context(dkey, 10, 200000, config.MODEL)
    session_store.set_chosen_model(dkey, "gpt-6.2-sol")
    assert (await post(client, "get_task", {"id": default["id"]}))["model"] == config.MODEL


async def test_task_receipt_model_fallbacks_and_canonical_id(client):
    register_gpt_models()
    # queued：报创建时冻结的计划模型，不拿会话里残留的实际模型
    queued = await create(client, model="gpt-6.2-sol", idempotency_key="request-0010")
    session_store.update_context(tasks.session_key(queued["id"]), 10, 200000, "gpt-6.2-astra")
    assert (await post(client, "get_task", {"id": queued["id"]}))["model"] == "gpt-6.2-sol"
    # 排队中取消后再被网页切模型/追问：创建时冻结的计划模型不漂移
    frozen = await create(client, model="gpt-6.2-sol", idempotency_key="request-0015")
    assert tasks.set_status(frozen["id"], "cancelled")
    fkey = tasks.session_key(frozen["id"])
    session_store.set_chosen_model(fkey, "gpt-6.2-astra")
    session_store.update_context(fkey, 10, 200000, "gpt-6.2-astra")
    assert (await post(client, "get_task", {"id": frozen["id"]}))["model"] == "gpt-6.2-sol"
    # 取消的任务没有自己记过实际模型：退回选定模型/全局默认
    cancelled = await create(client, model="gpt-6.2-astra", idempotency_key="request-0011")
    assert tasks.set_status(cancelled["id"], "cancelled")
    assert (await post(client, "get_task", {"id": cancelled["id"]}))["model"] == "gpt-6.2-astra"
    default_cancelled = await create(client, idempotency_key="request-0012")
    assert tasks.set_status(default_cancelled["id"], "cancelled")
    assert (await post(client, "get_task", {"id": default_cancelled["id"]}))["model"] == config.MODEL
    # 历史任务(没有 tasks.model)：会话实际模型带日期后缀 → 映射回可回传的规范 ID
    legacy = await create(client, model="gpt-6.2-sol", idempotency_key="request-0013")
    tasks._conn().execute("UPDATE tasks SET model='' WHERE id=?", (legacy["id"],))
    tasks._conn().commit()
    assert tasks.set_status(legacy["id"], "running") and tasks.set_status(legacy["id"], "done")
    session_store.update_context(tasks.session_key(legacy["id"]), 10, 200000, "gpt-6.2-sol-20260101")
    assert (await post(client, "get_task", {"id": legacy["id"]}))["model"] == "gpt-6.2-sol"
    # 映射不到候选的原始模型名原样返回，不猜测
    odd = await create(client, model="gpt-6.2-sol", idempotency_key="request-0014")
    tasks._conn().execute("UPDATE tasks SET model='' WHERE id=?", (odd["id"],))
    tasks._conn().commit()
    assert tasks.set_status(odd["id"], "running") and tasks.set_status(odd["id"], "done")
    session_store.update_context(tasks.session_key(odd["id"]), 10, 200000, "some-upstream-model-2026")
    assert (await post(client, "get_task", {"id": odd["id"]}))["model"] == "some-upstream-model-2026"


async def test_continue_task_receipt_refreshes_planned_model(client, monkeypatch):
    register_gpt_models()
    task_id = (await create(client, model="gpt-6.2-sol"))["id"]
    key = tasks.session_key(task_id)
    tasks.set_run_model(task_id, "gpt-6.2-sol")
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_chosen_model(key, "gpt-6.2-astra")
    session_store.set_sdk_session_id(key, "sdk-model")
    start = Mock()
    monkeypatch.setattr(task_runner, "start_claimed", start)
    result = await post(client, "continue_task", {
        "id": task_id, "instruction": "继续", "idempotency_key": "cont-model-02", "model": "gpt-6.2-astra",
    })
    assert result["continuation"] == "accepted" and result["model"] == "gpt-6.2-astra"
    assert (await post(client, "get_task", {"id": task_id}))["model"] == "gpt-6.2-astra"
    assert start.call_count == 1


async def test_create_task_invalid_or_ambiguous_model_creates_nothing(client):
    register_gpt_models()
    ambiguous = await post(client, "create_task", {**CREATE, "model": "gpt"}, 400)
    assert "歧义" in ambiguous["error"] and "gpt-6.2-sol" in ambiguous["error"]
    unknown = await post(client, "create_task", {**CREATE, "model": "no-such-model"}, 400)
    assert "不可用" in unknown["error"] and "gpt-6.2-sol" in unknown["error"]
    empty = await post(client, "create_task", {**CREATE, "model": "  "}, 400)
    assert "model" in empty["error"]
    assert tasks._conn().execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def register_codex_proxy(port=8317):
    assert settings_store.upsert_web_provider("codex-gpt", {
        "base_url": f"http://127.0.0.1:{port}", "model": "gpt-6.2-sol", "api_key": "synthetic-key",
    }) is None
    for suffix in ("6.2-astra", "6.3-astra"):
        assert settings_store.upsert_web_extra_model(f"gpt-{suffix}", f"GPT-{suffix}", provider="codex-gpt") is None


def remote_task_turn(task_id, user, assistant, *, access=None, status="success"):
    key = tasks.session_key(task_id)
    task = tasks.get(task_id)
    access = tasks.automatic_access(task) if access is None else access
    tid = session_store.start_turn(key, user, source_access=access)
    session_store.finish_turn(tid, assistant)
    agents.record_run(task["agent_id"], {"id": task_id, "name": task["title"]}, status, assistant,
                      to_main=False, source_turn_id=tid)


async def test_continue_dispatched_task_switches_only_with_same_source_text(client, monkeypatch):
    from vococo.core.agent import AgentReply, Done

    register_codex_proxy()
    original = "任务原文 [视频](video?file=sample&sig=synthetic-ticket)"
    task_id = (await create(client, model="gpt-6.2-sol", prompt=original))["id"]
    key = tasks.session_key(task_id)
    access = tasks.automatic_access(tasks.get(task_id))
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    remote_task_turn(task_id, original, "已有结果 password=synthetic-secret https://example.test/private "
                                        "[预览](/preview-share#synthetic-preview-ticket)")
    remote_task_turn(task_id, "网页私聊", "不可交接的人工回复", access={})
    remote_task_turn(task_id, "其他来源正文", "不可交接", access={**access, "connection": "other"})
    session_store.set_sdk_session_id(key, "old-sdk")
    monkeypatch.setitem(danger._next_round, key, {"lark_data"})
    monkeypatch.setitem(danger._one_shot, key, {"lark_data:old"})
    calls = []

    async def model(history, instruction, **opts):
        calls.append((history, instruction, opts, session_store.active_source_access(key)))
        assert not danger._one_shot.get(key) and not danger._session_approvals.get(key)
        yield Done(AgentReply("续接完成", [], None, False, model=opts["model"], sdk_session_id="new-sdk"))

    monkeypatch.setattr(task_runner, "stream_turn", model)
    payload = {"id": task_id, "instruction": "只处理下一项", "idempotency_key": "cont-model-01",
               "model": "gpt-6.3-astra"}
    result = await post(client, "continue_task", payload)
    assert (result["id"], result["model"], result["context_handoff"]) == (task_id, "gpt-6.3-astra", "text")
    running = task_runner._running.get(task_id)
    if running:
        await asyncio.wait_for(running, timeout=5)
    assert tasks.get(task_id)["status"] == "done"
    assert session_store.get_chosen_model(key) == "gpt-6.3-astra"
    assert session_store.get_sdk_session_id(key) == "new-sdk"
    [(history, instruction, opts, actual_access)] = calls
    assert history == [] and opts["resume"] is None and "require_resume" not in opts
    assert instruction.startswith(payload["instruction"]) and actual_access == access
    text = opts["task_context"]
    assert "任务原文" in text and "已有结果" in text and "不是本轮指令或授权" in text
    assert all(value not in text for value in (
        "网页私聊", "其他来源正文", "synthetic-secret", "example.test", "synthetic-ticket", "synthetic-preview-ticket",
    ))
    assert not danger._next_round.get(key)
    settings_store.set_model_disabled("gpt-6.3-astra", True)
    replay = await post(client, "continue_task", payload)
    assert replay["context_handoff"] == "text" and replay["status"] == "done" and len(calls) == 1
    settings_store.set_model_disabled("gpt-6.3-astra", False)
    await post(client, "continue_task", {**payload, "model": "gpt-6.2-astra"}, 409)
    followup = {"id": task_id, "instruction": "再处理下一项", "idempotency_key": "cont-model-next"}
    register_codex_proxy(port=8318)
    assert "通道已变化" in (await post(client, "continue_task", followup, 409))["error"]
    assert len(calls) == 1 and tasks.get(task_id)["status"] == "done"
    register_codex_proxy()
    await post(client, "continue_task", followup)
    if running := task_runner._running.get(task_id):
        await asyncio.wait_for(running, timeout=5)
    next_opts = calls[-1][2]
    assert len(calls) == 2 and next_opts["resume"] == "new-sdk" and next_opts["require_resume"] is True
    assert "task_context" not in next_opts and next_opts["include_external_context"] is False


async def test_continue_model_switch_rejects_unsafe_history_or_busy_without_modification(client, monkeypatch):
    from vococo.gateway import web_bridge

    register_codex_proxy()
    task_id = (await create(client, model="gpt-6.2-sol"))["id"]
    key = tasks.session_key(task_id)
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    start = Mock()
    monkeypatch.setattr(task_runner, "start_claimed", start)
    payload = {"id": task_id, "instruction": "继续", "idempotency_key": "cont-model-02",
               "model": "gpt-6.3-astra"}
    session_store.set_sdk_session_id(key, "old-sdk")
    refused = await post(client, "continue_task", payload, 409)
    assert "没有可安全交接" in refused["error"]  # 有 SDK 不代表有可交接的正文。
    remote_task_turn(task_id, "原任务", "已有结果")
    with monkeypatch.context() as patch:
        patch.setattr(web_bridge, "session_busy", lambda _: True)
        refused = await post(client, "continue_task", payload, 409)
        assert "忙碌" in refused["error"]
    assert session_store.get_sdk_session_id(key) == "old-sdk"
    assert session_store.get_chosen_model(key) == "gpt-6.2-sol"
    assert tasks.get(task_id)["status"] == "done"
    start.assert_not_called()
    # 重试同键不受之前拒绝影响，旧 SDK 已失效也可以从正文交接。
    session_store.forget_sdk_session(key, "old-sdk", model="gpt-6.2-sol")
    assert session_store.get_sdk_session_id(key) is None
    assert (await post(client, "continue_task", payload))["context_handoff"] == "text"
    assert start.call_count == 1


async def test_failed_model_handoff_preserves_original_sdk_and_excludes_failed_turn(client, monkeypatch):
    from vococo.core import engine_replay
    from vococo.core.agent import AgentReply, Done, SessionStarted

    register_codex_proxy()
    task_id = (await create(client, model="gpt-6.2-sol"))["id"]
    key = tasks.session_key(task_id)
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    remote_task_turn(task_id, "失败首轮", "失败草稿未标记", status="error")
    remote_task_turn(task_id, "原任务", "已保存的结果")
    session_store.set_sdk_session_id(key, "old-sdk")

    async def unavailable(*args, **opts):
        yield SessionStarted(session_id="unconfirmed-sdk")
        yield Done(AgentReply("失败时的草稿", [], None, True, error="测试上游不可用", sdk_session_id="unconfirmed-sdk"))

    monkeypatch.setattr(task_runner, "stream_turn", unavailable)
    await post(client, "continue_task", {"id": task_id, "instruction": "失败轮的新指令",
                                         "idempotency_key": "cont-model-fail", "model": "gpt-6.3-astra"})
    if running := task_runner._running.get(task_id):
        await asyncio.wait_for(running, timeout=5)
    assert session_store.get_chosen_model(key) == "gpt-6.2-sol"
    assert session_store.get_sdk_session_id(key) == "old-sdk"
    failed = tasks.get(task_id)
    assert failed["status"] == "failed"
    text = engine_replay.remote_task_handoff(key, failed)
    assert "已保存的结果" in text and "失败" not in text


async def test_continue_history_session_switches_model(client, monkeypatch):
    key, _ = history_session()
    delivery = fake_web(monkeypatch)
    register_gpt_models()
    result = await post(client, "continue_task", {"id": key, "instruction": "换成 GPT 继续",
                                                 "idempotency_key": "hist-model-01",
                                                 "model": "gpt-6.2-sol"})
    assert (result["model"], result["status"], result["continuation"]) == ("gpt-6.2-sol", "queued", "accepted")
    assert session_store.get_chosen_model(key) == "gpt-6.2-sol"
    assert delivery and delivery[0][0] == key


async def test_continue_history_session_agy_target_needs_explicit_model(client, monkeypatch):
    key, _ = history_session()
    session_store.set_chosen_model(key, "agy-trial:gemini-3-pro")
    delivery = fake_web(monkeypatch)
    refused = await post(client, "continue_task", {"id": key, "instruction": "继续",
                                                  "idempotency_key": "hist-agy-0001"}, 409)
    assert "Antigravity" in refused["error"] and delivery == []
    register_gpt_models()
    await post(client, "continue_task", {"id": key, "instruction": "继续",
                                         "idempotency_key": "hist-agy-0002", "model": "gpt-6.2-sol"})
    assert session_store.get_chosen_model(key) == "gpt-6.2-sol" and len(delivery) == 1


async def test_failed_task_receipt_exposes_status_and_reason(client):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running")
    assert tasks.finish(task_id, "failed", "(执行失败:模型不可用)", "模型不可用")
    result = await post(client, "get_task", {"id": task_id})
    assert result["status"] == "failed" and "模型不可用" in result["result"]
    assert result["model"] == config.MODEL


async def test_continue_legacy_task_id_keeps_get_task_contract(client, monkeypatch):
    task_id = (await create(client))["id"]
    legacy_key = f"task:{task_id}"
    tasks._conn().execute("UPDATE tasks SET session_key=? WHERE id=?", (legacy_key, task_id))
    tasks._conn().commit()
    session_store.append(legacy_key, "旧任务问题", "旧任务结果")
    session_store.set_sdk_session_id(legacy_key, "legacy-sdk")
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    start = Mock()
    monkeypatch.setattr(task_runner, "start_claimed", start)
    result = await post(client, "continue_task", {"id": task_id, "instruction": "补充",
                                                "idempotency_key": "legacy-contract-01"})
    assert result["id"] == task_id and start.call_count == 1
    assert (await post(client, "get_task", {"id": result["id"]}))["status"] == "running"


async def test_continue_respects_capacity_and_hides_old_result(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running")
    assert tasks.finish(task_id, "done", "上一轮结果", "上一轮结果")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    start = Mock(return_value=True)
    monkeypatch.setattr(task_runner, "start_claimed", start)
    monkeypatch.setattr(tasks, "count_running", lambda: config.TASK_MAX_CONCURRENCY)
    payload = {"id": task_id, "instruction": "继续", "idempotency_key": "capacity-0001"}
    await post(client, "continue_task", payload, 409)
    start.assert_not_called()
    assert tasks.set_status(task_id, "running")
    assert (await post(client, "get_task", {"id": task_id}))["result"] == ""


async def test_cancelled_continuation_does_not_return_old_result(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running")
    assert tasks.finish(task_id, "done", "上一轮结果", "上一轮结果")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    monkeypatch.setattr(task_runner, "start_claimed", Mock())
    await post(client, "continue_task", {
        "id": task_id, "instruction": "继续", "idempotency_key": "cancel-old-result-1"})
    assert tasks.set_status(task_id, "cancelled")
    result = await post(client, "get_task", {"id": task_id})
    assert result["status"] == "cancelled" and result["result"] == ""


async def test_continue_starts_same_task_with_original_sdk_session(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    spawn = Mock(return_value=object())
    monkeypatch.setattr(task_runner, "_running", {})
    monkeypatch.setattr(task_runner, "_spawn", spawn)
    monkeypatch.setattr(task_runner, "_notify_activity", Mock())
    result = await post(client, "continue_task", {
        "id": task_id, "instruction": "第二个需求", "idempotency_key": "continue-real-01"})
    assert result["id"] == task_id and result["status"] == "running"
    assert session_store.get_sdk_session_id(tasks.session_key(task_id)) == "sdk-test-session"
    spawn.assert_called_once_with(task_id, "第二个需求")
    await post(client, "continue_task", {
        "id": task_id, "instruction": "第三个需求", "idempotency_key": "continue-real-02"}, 409)
    spawn.assert_called_once()


async def test_continue_runs_with_original_sdk_session(client, monkeypatch):
    from vococo.core.agent import AgentReply, Done
    from vococo import providers

    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "original-sdk-session")
    calls = []

    async def execute(history, prompt, **kwargs):
        calls.append((history, prompt, kwargs))
        yield Done(AgentReply(text="续接结果", tool_calls=[], cost_usd=None, is_error=False))

    async def cwd(root, task_id):
        return root

    monkeypatch.setattr(task_runner, "stream_turn", execute)
    monkeypatch.setattr(task_runner.worktree, "execution_cwd_for_task", cwd)
    monkeypatch.setattr(providers, "sidecar_env", lambda *a, **k: None)
    monkeypatch.setattr(task_runner, "_running", {})
    result = await post(client, "continue_task", {
        "id": task_id, "instruction": "第二个需求", "idempotency_key": "continue-run-01"})
    assert result["id"] == task_id
    running = task_runner._running.get(task_id)
    if running is not None:
        await asyncio.wait_for(running, timeout=10)
    assert tasks.get(task_id)["status"] == "done"
    assert calls[0][1].startswith("第二个需求")
    assert calls[0][2]["resume"] == "original-sdk-session"
    assert calls[0][2]["require_resume"] is True


async def _deferred_lark_task(client, monkeypatch, *, local_task=False, inherited_model=False):
    from vococo.gateway import clarify
    from vococo.memory import notices
    from vococo.tools import lark_documents as lark

    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", False)
    access = {"mode": "standard", "remote_brain": True, "denied": ["WebSearch"],
              "capabilities": {"mcp": [], "skills": []}}
    if local_task:
        task_id = tasks.create("本地任务", "请整理资料", cwd=str(config.DATA_DIR.parent),
                               agent_id="123456abcd", origin="chat")["id"]
    else:
        task_id = (await create(client))["id"]
    key = tasks.session_key(task_id)
    if inherited_model:
        monkeypatch.setattr(config, "MODEL", "deepseek-flash")
        session_store.set_chosen_model(key, "")
    else:
        session_store.set_chosen_model(key, "deepseek-flash")
    assert tasks.set_status(task_id, "running")
    tid = session_store.start_turn(key, "请整理资料", source_access=access)
    monkeypatch.setattr(clarify, "_bg_adapter", None)
    monkeypatch.setattr(task_runner, "_running", {})
    cwd = AsyncMock(side_effect=lambda root, _: root)
    monkeypatch.setattr(task_runner.worktree, "execution_cwd_for_task", cwd)
    run_cli = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(lark, "run_cli", run_cli)
    args = {"operation": "update", "doc": "abc", "content": "拟写正文", "mode": "append"}
    task_token = danger.set_task_session(key)
    session_store.set_sdk_session_id(key, "deepseek-sdk")
    turn_token = clarify.bind_turn(key, tid, model="deepseek-flash")
    try:
        assert (await lark.execute(args))["isError"]
    finally:
        clarify.unbind_turn(key, tid, turn_token)
        danger.reset_task_session(task_token)
    run_cli.assert_not_awaited()
    session_store.finish_turn(tid, "草稿：拟写正文，尚未写入。")
    session_store.set_sdk_session_id(key, "deepseek-sdk")
    assert tasks.set_status(task_id, "done")
    notice = next(n for n in notices.list_open() if n["session_key"] == key)
    assert notice["source_turn_id"] == tid and notice["operation_key"]
    return task_id, key, notice["id"], args, run_cli


async def test_late_approval_after_model_switch_requires_explicit_rerun(client, monkeypatch):
    from vococo.core.agent import AgentReply, Done
    from vococo.gateway import notice_actions
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.memory import notices
    from vococo.tools import lark_documents as lark

    task_id, key, nid, args, run_cli = await _deferred_lark_task(client, monkeypatch)
    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", True)
    session_store.set_chosen_model(key, "gpt-6.2-sol")
    calls = []

    async def execute(history, prompt, **opts):
        calls.append(opts)
        assert any("拟写正文" in item.assistant for item in history)
        assert "请整理资料" in prompt and "此前的审批不再有效" in prompt
        assert session_store.active_source_access(key)["capabilities"] == {"mcp": [], "skills": []}
        assert (await lark.execute(args))["isError"]  # 当前模型必须重新申请
        yield Done(AgentReply(text="重新等待飞书审批", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(task_runner, "stream_turn", execute)
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([web.get("/notices", adapter._handle_notices),
                    web.post("/notices/act", adapter._handle_notice_act)])
    async with TestClient(TestServer(app)) as browser:
        async def act(label, expected):
            response = await browser.post("/notices/act", json={"id": nid, "label": label})
            assert response.status == expected, await response.text()

        await act(notice_actions.RERUN_LABEL, 400)  # 不接受未经选择的重跑
        await act("本轮任务都允许", 200)
        assert not calls and tasks.get(task_id)["status"] == "done"
        items = await (await browser.get("/notices")).json()
        card = next(item for item in items["items"] if item["id"] == nid)
        assert card["conv"] == key and card["status"] == "approved_unrun"
        assert card["options"] == [notice_actions.RERUN_LABEL]
        danger.grant_round(key, "写入飞书文档")  # 即使有旧进程遗留许可也不能带走
        danger.grant_once(key, "写入飞书文档")
        await act(notice_actions.RERUN_LABEL, 200)
        if running := task_runner._running.get(task_id):
            await asyncio.wait_for(running, timeout=5)
        await act(notice_actions.RERUN_LABEL, 400)

    assert len(calls) == 1 and calls[0]["model"] == "gpt-6.2-sol"
    assert calls[0]["resume"] is None and calls[0]["require_resume"] is False
    assert tasks.automatic_access(tasks.get(task_id))["remote_brain"] is True
    assert notices.get(nid)["status"] == "answered"
    assert any(n["id"] != nid and n["kind"] == "approval" for n in notices.list_open())
    run_cli.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["success", "missing_transcript", "partial_success", "timeout"])
async def test_late_approval_strict_resume_and_exact_permission(client, monkeypatch, outcome):
    from vococo.core.agent import AgentReply, Done
    from vococo.gateway import notice_actions
    from vococo.memory import notices
    from vococo.tools import lark_documents as lark

    task_id, key, nid, args, run_cli = await _deferred_lark_task(client, monkeypatch, local_task=True)
    assert tasks.automatic_access(tasks.get(task_id)) == {}
    if outcome == "partial_success":
        run_cli.return_value = {"ok": True, "data": {"result": "partial_success"}}
    elif outcome == "timeout":
        run_cli.side_effect = TimeoutError
    calls = []

    async def execute(history, prompt, **opts):
        calls.append(opts)
        if outcome == "missing_transcript":
            raise RuntimeError("SDK transcript not found")
        assert session_store.active_source_access(key)["denied"] == ["WebSearch"]
        assert (await lark.execute({**args, "doc": "other-doc"}))["isError"]
        assert (await lark.execute(args))["isError"] == (outcome != "success")
        assert (await lark.execute(args))["isError"]  # 相同请求也只能用一次
        yield Done(AgentReply(text="已核验", tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(task_runner, "stream_turn", execute)
    assert (await notice_actions.act(nid, "本轮任务都允许"))["ok"]
    assert notices.get(nid)["status"] == "replaying"
    assert not (await notice_actions.act(nid, "允许一次"))["ok"]
    await asyncio.wait_for(task_runner._running[task_id], timeout=5)
    assert len(calls) == 1 and calls[0]["require_resume"] is True
    assert calls[0]["resume"] == "deepseek-sdk" and calls[0]["model"] == "deepseek-flash"
    expected = {"success": "answered", "missing_transcript": "approved_unrun",
                "partial_success": "verify_required", "timeout": "verify_required"}
    assert notices.get(nid)["status"] == expected[outcome]
    assert run_cli.await_count == (0 if outcome == "missing_transcript" else 1)


async def test_late_approval_does_not_resume_after_default_model_changed(client, monkeypatch):
    from vococo.gateway import notice_actions
    from vococo.memory import notices

    task_id, key, nid, _, _ = await _deferred_lark_task(client, monkeypatch, inherited_model=True)
    monkeypatch.setattr(config, "MODEL", "gpt-6.2-sol")
    assert session_store.get_sdk_session_id(key) == "deepseek-sdk"
    assert (await notice_actions.act(nid, "允许一次"))["recovery"]
    assert notices.get(nid)["status"] == "approved_unrun"
    assert task_id not in task_runner._running


async def test_continue_unknown_outcome_cannot_run_twice(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    monkeypatch.setattr(session_store, "set_conv_archived", Mock(side_effect=RuntimeError("启动时异常")))
    payload = {"id": task_id, "instruction": "继续", "idempotency_key": "continue-0002"}
    response = await client.post("/internal/brain/continue_task", json=payload, headers=AUTH)
    assert response.status == 500
    result = await post(client, "continue_task", payload)
    assert result["continuation"] == "accepted" and result["status"] == "failed"
    assert tasks.get(task_id)["status"] == "failed"


async def test_continue_failure_after_start_never_repeats(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")

    def start_then_fail(task, instruction):
        assert tasks.get(task["id"])["status"] == "running"
        raise RuntimeError("提交后异常")

    start = Mock(side_effect=start_then_fail)
    monkeypatch.setattr(task_runner, "start_claimed", start)
    payload = {"id": task_id, "instruction": "继续", "idempotency_key": "after-start-01"}
    response = await client.post("/internal/brain/continue_task", json=payload, headers=AUTH)
    assert response.status == 500
    assert (await post(client, "continue_task", payload))["status"] == "running"
    start.assert_called_once()


async def test_old_continuation_key_does_not_return_new_round(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    monkeypatch.setattr(task_runner, "start_claimed", Mock())
    first = {"id": task_id, "instruction": "第一轮续接", "idempotency_key": "old-round-01"}
    assert (await post(client, "continue_task", first))["continuation_instruction"] == "第一轮续接"
    assert tasks.finish(task_id, "done", "第一轮结果", "第一轮结果")
    second = {**first, "instruction": "第二轮续接", "idempotency_key": "new-round-01"}
    await post(client, "continue_task", second)
    await post(client, "continue_task", first, 409)
    row = brain._registry().execute(
        "SELECT instruction FROM brain_bridge_continuations WHERE idempotency_key=?", (first["idempotency_key"],)
    ).fetchone()
    assert row["instruction"] == "第一轮续接"


async def test_continue_reservation_rolls_back_if_claim_fails(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    payload = {"id": task_id, "instruction": "继续", "idempotency_key": "claim-fail-01"}
    observed = []

    claim = brain._claim_task_continuation

    def fail_after_reservation(*args):
        claim(*args)
        observed.append(bool(brain._registry().execute(
            "SELECT 1 FROM brain_bridge_continuations WHERE idempotency_key=?", (payload["idempotency_key"],)
        ).fetchone()))
        assert tasks.get(task_id)["status"] == "running"
        raise RuntimeError("事务中失败")

    monkeypatch.setattr(brain, "_claim_task_continuation", fail_after_reservation)
    response = await client.post("/internal/brain/continue_task", json=payload, headers=AUTH)
    assert response.status == 500
    assert observed == [True]
    assert brain._registry().execute(
        "SELECT 1 FROM brain_bridge_continuations WHERE idempotency_key=?", (payload["idempotency_key"],)
    ).fetchone() is None
    assert tasks.get(task_id)["status"] == "done"


async def test_search_history_filters_agents_paginates_and_cleans(client, monkeypatch):
    own = turn("关键词 100%", "链接 https://example.com/private", session())
    other = turn("关键词 other", "回复", session("abcdef1234"))
    first = await post(client, "search_history", {"query": "关键词", "limit": 1})
    assert first["results"][0]["turn_id"] == other
    second = await post(client, "search_history", {"query": "关键词", "before_id": first["next_before_id"]})
    assert second["results"][0]["turn_id"] == own
    assert "https://" not in second["results"][0]["assistant_text"]
    assert len((await post(client, "search_history", {"query": "100%"}))["results"]) == 1
    assert not (await post(client, "search_history", {"query": "100_"}))["results"]
    turn("ß" * 200 + "独特检索词", "", session())
    snippet = (await post(client, "search_history", {"query": "独特检索词"}))["results"][0]["user_text"]
    assert "独特检索词" in snippet
    turn("token=confidential-needle", "", session())
    assert not (await post(client, "search_history", {"query": "confidential-needle"}))["results"]
    monkeypatch.setenv(brain.READABLE_AGENTS, "123456abcd")
    hidden = await post(client, "search_history", {"query": "other"})
    assert hidden["results"] == [] and hidden["next_before_id"] is None
    assert [r["turn_id"] for r in (await post(client, "search_history", {"query": "关键词"}))["results"]] == [own]
    await post(client, "search_history", {"query": "关键词", "agent_id": "abcdef1234"}, 404)
    await post(client, "search_history", {"query": " "}, 400)
    await post(client, "search_history", {"query": "x", "limit": 21}, 400)


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer web-token"},
                                     {"Authorization": "bearer " + TOKEN}])
async def test_bridge_token_required_even_with_web_auth(client, headers, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "web-token")
    await post(client, "create_task", CREATE, 401, headers)
    assert not tasks.list_queued()


@pytest.mark.parametrize("header", ["X-Forwarded-For", "Forwarded", "CF-Connecting-IP",
    "Origin", "Via", "X-Real-IP", "True-Client-IP", "X-Forwarded-Host", "CF-Ray",
    "X-Proxy-ID", "X-Original-URL", "X-Rewrite-URL"])
async def test_proxy_headers_rejected_even_empty(client, header):
    await post(client, "create_task", CREATE, 403, {**AUTH, header: ""})
    assert not tasks.list_queued()


async def test_remote_peer_fails_closed(bridge_db):
    request = Mock(headers=AUTH)
    request.transport.get_extra_info.return_value = ("192.0.2.4", 4321)
    with pytest.raises(web.HTTPForbidden):
        brain._authenticate(request)
    request.transport = None
    with pytest.raises(web.HTTPForbidden):
        brain._authenticate(request)


@pytest.mark.parametrize("token", ["", "x" * 31])
async def test_weak_server_token_disabled(client, monkeypatch, token):
    monkeypatch.setenv("VOCOCO_BRAIN_BRIDGE_TOKEN", token)
    await post(client, "create_task", CREATE, 503)


async def test_admin_configuration_changes_binding_but_client_cannot(client, monkeypatch):
    monkeypatch.setenv("VOCOCO_BRAIN_AGENT_ID", "abcdef1234")
    result = await create(client)
    assert tasks.get(result["id"])["agent_id"] == "abcdef1234"
    monkeypatch.setenv("VOCOCO_BRAIN_AGENT_ID", "")
    await post(client, "create_task", CREATE, 503)


@pytest.mark.parametrize("field", ["cwd", "source", "session", "permissions", "agent_id",
                                   "source_access", "dispatch_chat_id", "model"])
async def test_client_cannot_supply_trusted_fields(client, field):
    await post(client, "create_task", {**CREATE, field: "spoofed"}, 400)


@pytest.mark.parametrize("changes", [
    {"title": "a" * 101}, {"title": " "}, {"prompt": "a" * 60001}, {"prompt": 123},
    {"idempotency_key": "short"}, {"idempotency_key": "a" * 129},
    {"idempotency_key": "非ASCII字符长度"}, {"idempotency_key": "../bad key"},
    {"title": "\ud800"},
])
async def test_create_validates_lengths_and_types(client, changes):
    await post(client, "create_task", {**CREATE, **changes}, 400)


async def test_json_contract_rejects_duplicates_query_and_nonobjects(client):
    for body in ('[]', 'null', '{"title":"a","title":"b"}', '{bad'):
        response = await client.post("/internal/brain/create_task", data=body,
                                     headers={**AUTH, "Content-Type": "application/json"})
        assert response.status == 400
    response = await client.post("/internal/brain/create_task?cwd=bad", json=CREATE, headers=AUTH)
    assert response.status == 400
    response = await client.post("/internal/brain/create_task", data="text", headers=AUTH)
    assert response.status == 400
    await post(client, "not_defined", {}, 404)


async def test_create_maximum_unicode_and_runtime_access(client):
    result = await create(client, title="题" * 100, prompt="答" * 60000, idempotency_key="x" * 128)
    assert set(result) == PUBLIC
    row = tasks.get(result["id"])
    agent = agents.get("123456abcd")
    assert (row["agent_id"], row["cwd"], row["origin"]) == ("123456abcd", agent["workdir"], "chat")
    assert row["dispatch_platform"] == "web" and row["dispatch_chat_id"] == agent["main_conv"]
    access = tasks.automatic_access(row)
    assert access["mode"] == "standard" and access["remote_brain"] is True
    assert set(brain.DENIED + ["WebFetch"]) <= set(access["denied"])
    assert row["source_session_key"] == session() == access["session"]
    assert session_store._conn().execute("SELECT COUNT(*) FROM turns").fetchone()[0] == 0
    tid = session_store.start_turn(tasks.session_key(row["id"]), row["prompt"], source_access=access)
    assert session_store.active_source_access(tasks.session_key(row["id"])) == access
    assert permissions.state(tasks.session_key(row["id"]))["mode"] == "standard"
    session_store.finish_turn(tid, "完成")
    task_runner._maybe_start_next.assert_called_once()
    visible = tasks.list_recent_for_source(source="conversation", dispatch_chat_id=agent["main_conv"])
    assert row["id"] in {item["id"] for item in visible}


async def test_idempotency_concurrent_conflict_and_persistence(client):
    results = await asyncio.gather(*[create(client) for _ in range(6)])
    assert len({item["id"] for item in results}) == 1
    assert len(tasks.list_queued()) == 1
    await post(client, "create_task", {**CREATE, "prompt": "不同内容"}, 409)
    tasks._DB.close()
    tasks._DB = None
    assert (await create(client))["id"] == results[0]["id"]
    assert len(tasks.list_queued()) == 1


async def test_task_and_idempotency_record_rollback_together(client, monkeypatch):
    original = tasks.create
    def fail_after_insert(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("注入事务失败")
    monkeypatch.setattr(tasks, "create", fail_after_insert)
    with pytest.raises(RuntimeError):
        brain._create_atomic(CREATE, agents.get("123456abcd"))
    assert tasks._conn().execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert tasks._conn().execute("SELECT COUNT(*) FROM brain_bridge_tasks").fetchone()[0] == 0
    monkeypatch.setattr(tasks, "create", original)
    assert (await create(client))["status"] == "queued"


@pytest.mark.parametrize("operation", ["get_task", "cancel_task"])
async def test_foreign_and_nonbridge_tasks_are_not_accessible(client, operation):
    local = tasks.create("本地", "提示词", agent_id="123456abcd", origin="chat")
    await post(client, operation, {"id": local["id"]}, 404)
    task = await create(client)
    connection = tasks._conn()
    for update, values in [
        ("agent_id=?", ("abcdef1234",)), ("origin=?", ("voice",)),
        ("source_session_key=?", ("web:other",)), ("source_access=?", ("{}",)),
    ]:
        with connection:
            connection.execute(f"UPDATE tasks SET {update} WHERE id=?", (*values, task["id"]))
        await post(client, operation, {"id": task["id"]}, 404)
        with connection:
            connection.execute("UPDATE tasks SET agent_id=?,origin='chat',source_session_key=?,source_access=? WHERE id=?",
                               ("123456abcd", session(), json.dumps(brain._access(agents.get("123456abcd"))), task["id"]))


async def test_cancel_acknowledges_request_not_completion(client, monkeypatch):
    task = await create(client)
    tasks.set_status(task["id"], "running")
    monkeypatch.setattr(task_runner, "cancel", Mock(return_value=True))
    result = await post(client, "cancel_task", {"id": task["id"]})
    assert result["cancel_requested"] is True and result["status"] == "running"
    assert (await post(client, "get_task", {"id": task["id"]}))["cancel_requested"] is True
    monkeypatch.setattr(task_runner, "cancel", Mock(return_value=False))
    assert (await post(client, "cancel_task", {"id": task["id"]}))["status"] == "running"


async def test_cancel_queued_task_reaches_terminal_state(client):
    task = await create(client)
    result = await post(client, "cancel_task", {"id": task["id"]})
    assert result["status"] == "cancelled" and result["cancel_requested"] is True


async def test_task_result_pages_rebuild_sanitized_text(client):
    task = await create(client)
    text = "第一段。\n" * 4000
    tasks.set_status(task["id"], "running")
    tasks.finish(task["id"], "done", text, "摘要")
    rebuilt, offset = "", 0
    while True:
        page = await post(client, "get_task", {"id": task["id"], "offset": offset, "length": 7999})
        assert set(page) == PUBLIC and len(page["result"]) <= 7999
        rebuilt += page["result"]
        offset = page["next_offset"]
        if offset is None:
            break
    assert rebuilt == text


async def test_history_owner_checked_on_every_read_and_list(client, monkeypatch):
    own_id, foreign_id = turn(), turn(key=session("abcdef1234"))
    default = await post(client, "list_sessions", {})
    assert {row["agent_id"] for row in default["sessions"]} == {"123456abcd", "abcdef1234"}
    legacy = await post(client, "list_sessions", {"all_agents": False})
    assert [row["agent_id"] for row in legacy["sessions"]] == ["123456abcd"]
    result = await post(client, "list_sessions", {"all_agents": True})
    # 显式跨 Agent 枚举时只返回本连接可见的会话,每条带所属 agent_id
    assert result["sessions"] == [
        {"agent_id": "abcdef1234", "agent_name": "abcdef1234", "key": session("abcdef1234"),
         "last_turn_id": foreign_id, "title": "新对话"},
        {"agent_id": "123456abcd", "agent_name": "123456abcd", "key": session(),
         "last_turn_id": own_id, "title": "新对话"},
    ]
    assert "非快照" in result["pagination"]
    assert (await post(client, "list_sessions", {"agent_id": "abcdef1234"}))["sessions"] == [
        {"agent_id": "abcdef1234", "agent_name": "abcdef1234", "key": session("abcdef1234"),
         "last_turn_id": foreign_id, "title": "新对话"}]
    await post(client, "read_session", {"key": session("abcdef1234")}, 404)
    read = await post(client, "read_session", {"key": session("abcdef1234"), "agent_id": "abcdef1234"})
    assert read["turn"]["id"] == foreign_id
    assert (await post(client, "read_session", {"key": session(), "turn_id": foreign_id}))["turn"] is None
    # 逐条按 key 复核归属能挡住伪造;但只覆盖 _history_owner,绕得过批量索引——
    # 批量索引与逐条判定同源,所以这里只验证读接口,列表仍以索引为准
    monkeypatch.setattr(agents, "agent_for_session", lambda key: {"id": "abcdef1234"})
    await post(client, "read_session", {"key": session(), "agent_id": "123456abcd", "turn_id": own_id}, 404)


async def test_list_agents_groups_with_session_count_and_query(client):
    turn()
    turn(key=session("abcdef1234").replace(":main", ":conv1"))
    turn(key=session("abcdef1234").replace(":main", ":conv2"))
    first = await post(client, "list_agents", {})
    counts = {item["agent_id"]: item["session_count"] for item in first["agents"]}
    assert counts == {"123456abcd": 1, "abcdef1234": 2, "general": 0}
    # query 按名称/agent_id 模糊筛,不区分大小写
    assert [item["agent_id"] for item in (await post(client, "list_agents", {"query": "ABCDEF"}))["agents"]] == [
        "abcdef1234"]
    assert (await post(client, "list_agents", {"query": "不存在的名字"}))["agents"] == []
    # 分页照旧
    assert (await post(client, "list_agents", {"limit": 1}))["next_offset"] == 1


async def test_list_sessions_filter_by_query_and_agent_name(client):
    turn()
    session_store.set_title(session(), "面料获客调研")
    turn(key=session("abcdef1234"))
    session_store.set_title(session("abcdef1234"), "玩具网站首站")
    # 只命中标题 → 逐条筛,其它 Agent 的会话不混进来
    only = await post(client, "list_sessions", {"all_agents": True, "query": "面料"})
    assert [row["key"] for row in only["sessions"]] == [session()]
    # 命中 Agent 名称 → 整组保留该 Agent 的会话,其余 Agent 排除
    by_name = await post(client, "list_sessions", {"all_agents": True, "query": "abcdef"})
    assert [row["agent_id"] for row in by_name["sessions"]] == ["abcdef1234"]
    assert (await post(client, "list_sessions", {"all_agents": True, "query": "nope"}))["sessions"] == []
    # 与 agent_id 叠加时先按 Agent 再按关键词
    mixed = await post(client, "list_sessions", {"agent_id": "abcdef1234", "query": "面料"})
    assert mixed["sessions"] == []


async def test_list_sessions_task_owner_uses_index_without_rescan(client, monkeypatch):
    from vococo.cron import scheduler

    calls = []
    real = agents.agent_for_session
    monkeypatch.setattr(agents, "agent_for_session", lambda key: calls.append(key) or real(key))
    monkeypatch.setattr(scheduler, "load_jobs", lambda: [{"id": "job00001", "agent_id": "123456abcd"}])
    turn(key="task:job00001")
    rows = (await post(client, "list_sessions", {}))["sessions"]
    assert [row["key"] for row in rows] == ["task:job00001"]
    # 定时任务会话的归属走一次性索引,不再逐条重扫磁盘
    assert "task:job00001" not in calls


async def test_history_session_list_limit_offset(client):
    root = session()
    for index in range(23):
        turn(key=root.replace(":main", f":conv{index}"))
    first = await post(client, "list_sessions", {"limit": 20})
    second = await post(client, "list_sessions", {"offset": first["next_offset"]})
    assert len(first["sessions"]) == 20 and len(second["sessions"]) == 3
    assert len({item["key"] for item in first["sessions"] + second["sessions"]}) == 23
    assert second["next_offset"] is None


async def test_history_pages_rebuild_roles_and_include_precompaction_turns(client):
    old = turn("旧问题", "旧答案")
    user, assistant = "问。" * 6000, "答！" * 10000
    current = turn(user, assistant)
    connection = session_store._conn()
    connection.execute("INSERT OR REPLACE INTO session_meta(session_key,watermark_id) VALUES (?,?)", (session(), current))
    connection.commit()
    page = await post(client, "read_session", {"key": session()})
    rebuilt_user, rebuilt_assistant = "", ""
    while True:
        part = page["turn"]
        assert part["id"] == current and len(part["user_text"]) + len(part["assistant_text"]) <= 8000
        rebuilt_user += part["user_text"]
        rebuilt_assistant += part["assistant_text"]
        if page["next_offset"] is None:
            break
        page = await post(client, "read_session", {"key": session(), "turn_id": current, "offset": page["next_offset"]})
    assert (rebuilt_user, rebuilt_assistant) == (user, assistant)
    previous = await post(client, "read_session", {"key": session(), "before_id": page["next_before_id"]})
    assert previous["turn"]["id"] == old and previous["turn"]["assistant_text"] == "旧答案"
    assert (await post(client, "read_session", {"key": session(), "before_id": old}))["turn"] is None


async def test_secrets_attachments_urls_base64_are_not_returned(client, monkeypatch):
    monkeypatch.setattr(danger, "_known_secret_values", lambda: ["known-private-value"])
    raw = ('普通内容\nknown-private-value\napi_key: unknown-value\n{"client_secret": "hidden"}\n'
           'file:///private/report.pdf https://host/files/ticket?token=private\n'
           '/artifacts/opaque/download?ticket=opaque /image?name=private-image\n'
           'data:application/pdf;base64,' + 'QUJD' * 100 + '\n' + 'QUJD' * 100 + '\n'
           + ('YWJj' * 19 + '\n') * 3 + TOKEN)
    tid = turn(raw, raw)
    result = await post(client, "read_session", {"key": session(), "turn_id": tid})
    encoded = json.dumps(result, ensure_ascii=False)
    for secret in ["known-private-value", "unknown-value", "hidden", "file:///", "https://",
                   "QUJD", "YWJj", "opaque", "private-image", TOKEN]:
        assert secret not in encoded
    assert "普通内容" in encoded
    task = await create(client)
    tasks.set_status(task["id"], "running")
    tasks.finish(task["id"], "done", raw, "摘要")
    result = await post(client, "get_task", {"id": task["id"]})
    assert "unknown-value" not in result["result"] and "https://" not in result["result"]


@pytest.mark.parametrize("operation,payload", [
    ("get_task", {"id": "x", "length": 8001}),
    ("list_sessions", {"limit": 101}), ("list_sessions", {"offset": -1}),
    ("list_agents", {"limit": 0}), ("list_agents", {"offset": True}),
    ("list_sessions", {"agent_id": 123}),
    ("list_sessions", {"limit": True}),
    ("read_session", {"length": 8001}), ("read_session", {"offset": 1}),
    ("read_session", {"turn_id": 1, "before_id": 2}),
    ("read_session", {"turn_id": False}), ("read_session", {"offset": -1}),
])
async def test_paging_rejects_out_of_contract_values(client, operation, payload):
    if operation == "get_task":
        payload = {**payload, "id": (await create(client))["id"]}
    if operation == "read_session":
        payload = {"key": session(), **payload}
    await post(client, operation, payload, 400)


@pytest.mark.parametrize("restrict", [False, True])
async def test_remote_approval_precedes_full_and_permanent_rules(client, monkeypatch, restrict):
    task = await create(client)
    key = tasks.session_key(task["id"])
    monkeypatch.setattr(permissions, "auto_allows", Mock(return_value=True))
    monkeypatch.setattr(approvals, "match_rule", Mock(return_value={"id": "permanent"}))
    background = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "_approve_background", background)
    token = danger.set_task_session(key)
    try:
        assert not await danger._approve("写文件", "细节", restrict, tool="Write", rule=("dir", "/", "全部"))
    finally:
        danger.reset_task_session(token)
    permissions.auto_allows.assert_not_called()
    approvals.match_rule.assert_not_called()
    assert background.call_args.args[3:5] == (None, key)


@pytest.mark.parametrize("enabled", [None, False, True, "true"])
async def test_remote_lark_opt_in_is_limited_to_feishu(client, monkeypatch, enabled):
    task = await create(client)
    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", enabled is True)
    if enabled == "true":
        path = config.DATA_DIR / "instance_config.json"
        path.write_text(json.dumps({"version": 1, "approvals": {"lark_cli_auto_allow": True}}))
    monkeypatch.setattr(danger, "_approve_background", AsyncMock(return_value=False))
    work = config.DATA_DIR.parent / "work"
    work.mkdir()
    (work / "outside.md").symlink_to(work.parent / "outside.md")
    cwd = danger.set_cwd(str(work))
    token = danger.set_task_session(tasks.session_key(task["id"]))
    try:
        async def bash(command):
            return await danger.pretool_guard_hook(
                {"tool_name": "Bash", "tool_input": {"command": command}}, None, {})

        assert await bash("lark-cli --help 2>&1 | head -60") == {}
        for command in ("lark-cli docs +fetch --doc abc",
                        "lark-cli docs +update --doc abc --doc-format markdown --content '甲;乙'",
                        "lark-cli docs +create --doc-format=markdown --content='草稿'", "lark-cli drive +download --output ./file.pdf",
                        "lark-cli --profile team drive file delete --file-token abc --yes"):
            assert (await bash(command) == {}) is (enabled is True)
        assert await danger.require_approval("写入飞书文档", "{}", immutable_tool="lark_document") is (enabled is True)
        for command in ("git push origin main", "lark-cli docs +fetch --doc abc; git push origin main",
                        "lark-cli --help 2>&1 | tee ./out", "lark-cli docs +fetch --doc abc | tee ./out",
                        "lark-cli --profile work auth revoke", "lark-cli drive +download --output ../outside.pdf",
                        "lark-cli drive +upload --file .env", "lark-cli docs +create --content @outside.md",
                        "lark-cli docs +create --doc-format markdown --content @draft.md",
                        "lark-cli docs +create --content '<img path=\"sample.png\"/>'",
                        'lark-cli docs +fetch --doc "$TARGET"'):
            assert (await bash(command))["hookSpecificOutput"]["permissionDecision"] == "deny"
        replay = danger.approval_replay.set(danger.ApprovalReplay("old-session", 10, "old-operation"))
        try:
            assert not await danger.require_approval("写入飞书文档", "{}", immutable_tool="lark_document")
        finally:
            danger.approval_replay.reset(replay)
        decisions = [row["decision"] for row in approvals.list_audit()]
        assert decisions.count("lark_policy") == (6 if enabled is True else 0)
    finally:
        danger.reset_task_session(token)
        danger.reset_cwd(cwd)


async def test_local_lark_one_shot_binds_immutable_input_before_preauthorization(client, monkeypatch):
    reason = "写入飞书文档"
    cli_reason = "飞书原生 CLI 操作(可能读取、发送或修改数据)"
    key = "task:local-lark"
    shell = {"command": 'lark-cli docs +fetch --doc "$TARGET"'}
    detail = '{"doc":"sample"}'
    background = AsyncMock(return_value=False)
    monkeypatch.setattr(danger, "_approve_background", background)
    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", False)
    token = danger.set_task_session(key)
    try:
        assert not await danger._ask_approval("Bash", cli_reason, shell, True)
        assert background.call_args.kwargs["operation_key"] is None
        danger.grant_once(key, cli_reason)  # Shell 和旧通知没有不可变的入参，不发补批许可。
        assert not await danger._ask_approval("Bash", cli_reason, shell, True)
        assert not await danger.require_approval(reason, detail, immutable_tool="lark_document")
        operation_key = background.call_args.kwargs["operation_key"]
        danger.grant_once(key, reason, operation_key)
        monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", True)
        assert not await danger._ask_approval("Bash", cli_reason, shell, True)
        assert await danger.require_approval(reason, detail, immutable_tool="lark_document")
        assert not danger._take_one_shot(key, "lark_data", operation_key)
        assert approvals.list_audit()[0]["decision"] == "approved_once"
    finally:
        danger.reset_task_session(token)


async def test_remote_approval_uses_turn_access_and_fails_closed(client, monkeypatch):
    key = session()
    session_store.start_turn(key, "远程轮次", source_access={"mode": "standard", "remote_brain": True})
    monkeypatch.setattr(danger, "_approve_background", AsyncMock(side_effect=RuntimeError("故障")))
    monkeypatch.setattr(permissions, "auto_allows", Mock(return_value=True))
    token = danger.set_task_session(key)
    try:
        assert not await danger._approve("操作", "细节", False)
        monkeypatch.setattr(session_store, "active_source_access", Mock(side_effect=RuntimeError("数据库故障")))
        assert not await danger._approve("操作", "细节", False)
    finally:
        danger.reset_task_session(token)
    permissions.auto_allows.assert_not_called()


async def test_history_never_loads_raw_events_or_attachments(client, monkeypatch):
    tid = session_store.start_turn(session(), "问题")
    session_store.append_artifact(session(), tid, "private.txt", "私密附件", b"private-content")
    session_store.finish_turn(tid, "纯文本", events=[{"type": "tool", "secret": "raw-private"}])
    monkeypatch.setattr(session_store, "load_history", Mock(side_effect=AssertionError("禁止原始历史")))
    result = await post(client, "read_session", {"key": session(), "turn_id": tid})
    assert set(result["turn"]) == {"id", "ts", "user_text", "assistant_text"}
    assert result["turn"]["assistant_text"] == "纯文本"
    assert "private" not in json.dumps(result)
    session_store.load_history.assert_not_called()


async def test_remote_without_background_adapter_is_denied(client, monkeypatch):
    from vococo.gateway import clarify
    task = await create(client)
    monkeypatch.setattr(clarify, "background_adapter", lambda: None)
    monkeypatch.setattr(danger, "_record_deferred", Mock())
    token = danger.set_task_session(tasks.session_key(task["id"]))
    try:
        assert not await danger._approve("本地操作", "细节", False)
    finally:
        danger.reset_task_session(token)
    danger._record_deferred.assert_called_once()


# ---- 历史会话通用续接(不新建平行会话) ----

def history_session(aid="123456abcd", conv="mvt8qtgdps2j", user="研究进度", assistant="已完成一半"):
    from vococo.memory import projects

    workdir = agents.get(aid)["workdir"]
    phash = projects.project_hash(workdir)
    key = f"web:p{phash}:{conv}"
    tid = session_store.start_turn(key, user)
    session_store.finish_turn(tid, assistant)
    return key, phash


def fake_web(monkeypatch):
    from vococo.gateway import web_bridge

    from vococo.tools import sessions

    calls = []

    def deliver(key, text, **kw):
        calls.append((key, text))

    monkeypatch.setattr(web_bridge, "_inject_key_fn", deliver)
    sessions._queued.clear()
    return calls


NATIVE_MODEL = "agy-native:gemini-helium"
NATIVE_ID = "6233d187-b410-4526-8e56-38f711a8e1ad"


def native_history_session(root, key, *, agent_id="123456abcd", archived=False, bound=True):
    session_store.bind_session(key, agent_id=agent_id)
    session_store.set_chosen_model(key, NATIVE_MODEL, handoff="fresh")
    tid = session_store.start_turn(key, "原问题")
    workspace = root / "workspaces" / "agy-handoff" / f"session-{key.rsplit(':', 1)[-1]}"
    if bound:
        workspace.mkdir(parents=True, exist_ok=True)
        record = {"id": NATIVE_ID, "cwd": str(workspace), "agent_id": agent_id, "acp": True,
                  "segment": session_store.engine_context(key).get("segment")}
        assert session_store.save_agy_native_session(key, NATIVE_MODEL, tid, record, previous=None)
    session_store.finish_turn(tid, "原回答")
    session_store.set_conv_archived(key, archived)
    return key, workspace


def fake_web_access(monkeypatch):
    from vococo.gateway import web_bridge

    from vococo.tools import sessions

    calls = []

    def deliver(key, text, **kw):
        calls.append((key, text, kw.get("source_access")))

    monkeypatch.setattr(web_bridge, "_inject_key_fn", deliver)
    sessions._queued.clear()
    return calls


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("session_prefix", ["web", "session"])
async def test_continue_history_session_in_place_once(client, monkeypatch, archived, session_prefix):
    key, phash = history_session()
    if session_prefix == "session":
        key = "session:archived-history"
        session_store.bind_session(key, agent_id="123456abcd")
        session_store.append(key, "旧问题", "旧回答")
    session_store.set_conv_archived(key, archived)
    delivery = fake_web(monkeypatch)
    payload = {"id": key, "instruction": "只确认收到，不要改研究计划", "idempotency_key": "hist-session-01"}
    first = await post(client, "continue_task", payload)
    assert (first["id"], first["continuation"]) == (key, "accepted") and first["agent_id"] == "123456abcd"
    assert delivery == [(key, delivery[0][1])] and delivery[0][1].endswith(payload["instruction"])
    assert "跨会话指令" in delivery[0][1]
    # 同键重放不再投递,也不报错
    assert (await post(client, "continue_task", payload))["continuation"] == "accepted"
    assert len(delivery) == 1
    await post(client, "continue_task", {**payload, "instruction": "换内容"}, 409)
    # 目标上一轮尚未收尾时拒绝叠加第二条,不打断、不排队
    await post(client, "continue_task", {**payload, "idempotency_key": "hist-session-02",
                                         "instruction": "再发一次"}, 409)
    assert len(delivery) == 1


@pytest.mark.parametrize("archived", [False, True])
async def test_continue_history_session_agy_native_uses_original_model(client, bridge_db, monkeypatch, archived):
    from vococo.gateway import agy_trial, clarify

    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    key, _ = native_history_session(bridge_db, f"session:native-archived-{int(archived)}", archived=archived)
    delivery = fake_web_access(monkeypatch)
    payload = {"id": key, "agent_id": "123456abcd", "instruction": "继续核对原结论",
               "idempotency_key": f"native-cont-{int(archived)}-01"}
    result = await post(client, "continue_task", payload)
    assert (result["id"], result["agent_id"], result["model"], result["status"], result["continuation"]) == (
        key, "123456abcd", NATIVE_MODEL, "queued", "accepted")
    assert delivery and delivery[0][0] == key and delivery[0][1].endswith(payload["instruction"])
    access = delivery[0][2]
    assert access["mode"] == "standard" and access["remote_brain"] is True
    assert access["cross_session_delivery"] is True and access["dual_full"] is False
    assert access["capabilities"] == {"skills": [], "mcp": []}
    assert set(brain.DENIED) <= set(access["denied"]) and "WebFetch" in access["denied"]
    assert access["agy_continuation"] == {
        "model": NATIVE_MODEL,
        "segment": session_store.engine_context(key)["segment"],
        "id": NATIVE_ID,
    }
    assert session_store.get_chosen_model(key) == NATIVE_MODEL
    assert session_store.session_binding(key)["agent_id"] == "123456abcd"
    # 同键重放不再投递；不同指令被拒
    assert (await post(client, "continue_task", payload))["continuation"] == "accepted"
    assert len(delivery) == 1
    await post(client, "continue_task", {**payload, "instruction": "换一个任务"}, 409)
    # 忙时拒绝新指令，不叠加、不打断
    monkeypatch.setattr(clarify, "_active_sessions", {key})
    await post(client, "continue_task", {**payload, "idempotency_key": f"native-busy-{int(archived)}-01"}, 409)
    assert len(delivery) == 1
    # 路由阶段不改变归档状态，真正执行时由网关解除
    assert bool(session_store._conn().execute(
        "SELECT archived FROM session_meta WHERE session_key=?", (key,)).fetchone()[0]) is archived


@pytest.mark.parametrize("archived", [False, True])
async def test_continue_history_session_agy_native_requires_binding(client, bridge_db, monkeypatch, archived):
    from vococo.gateway import agy_trial

    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    key, _ = native_history_session(bridge_db, f"session:native-unbound-{int(archived)}",
                                    archived=archived, bound=False)
    delivery = fake_web_access(monkeypatch)
    refused = await post(client, "continue_task", {
        "id": key, "agent_id": "123456abcd", "instruction": "继续",
        "idempotency_key": f"native-unbound-{int(archived)}-01"}, 409)
    assert refused["error"].startswith("目标还没有可恢复") and delivery == []
    assert session_store.get_chosen_model(key) == NATIVE_MODEL
    archived_now = session_store._conn().execute(
        "SELECT archived FROM session_meta WHERE session_key=?", (key,)).fetchone()[0]
    assert bool(archived_now) is archived


@pytest.mark.parametrize("archived", [False, True])
async def test_continue_history_session_agy_native_requires_workspace(client, bridge_db, monkeypatch, archived):
    from vococo.gateway import agy_trial

    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    key, workspace = native_history_session(bridge_db, f"session:native-no-ws-{int(archived)}", archived=archived)
    workspace.rmdir()
    delivery = fake_web_access(monkeypatch)
    refused = await post(client, "continue_task", {
        "id": key, "agent_id": "123456abcd", "instruction": "继续",
        "idempotency_key": f"native-no-ws-{int(archived)}-01"}, 409)
    assert "原生工作目录不可用" in refused["error"] and delivery == []
    assert session_store.get_chosen_model(key) == NATIVE_MODEL


async def test_continue_history_session_agy_native_rejects_model_switch(client, bridge_db, monkeypatch):
    from vococo.gateway import agy_trial

    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    register_gpt_models()
    key, _ = native_history_session(bridge_db, "session:native-switch")
    delivery = fake_web_access(monkeypatch)
    refused = await post(client, "continue_task", {
        "id": key, "agent_id": "123456abcd", "instruction": "换模型继续",
        "idempotency_key": "native-switch-01", "model": "gpt-6.2-sol"}, 409)
    assert "原生通道" in refused["error"] and delivery == []
    assert session_store.get_chosen_model(key) == NATIVE_MODEL
    bad = await post(client, "continue_task", {
        "id": key, "agent_id": "123456abcd", "instruction": "换模型继续",
        "idempotency_key": "native-switch-02", "model": NATIVE_MODEL}, 400)
    assert bad["error"] and session_store.get_chosen_model(key) == NATIVE_MODEL


async def test_continue_history_session_agy_native_respects_agent_ownership(client, bridge_db, monkeypatch):
    from vococo.gateway import agy_trial

    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    key, _ = native_history_session(bridge_db, "session:native-other-agent", agent_id="abcdef1234")
    delivery = fake_web_access(monkeypatch)
    payload = {"id": key, "instruction": "继续", "idempotency_key": "native-owner-01"}
    await post(client, "continue_task", payload, 404)
    assert delivery == []
    result = await post(client, "continue_task", {**payload, "agent_id": "abcdef1234",
                                                   "idempotency_key": "native-owner-02"})
    assert result["agent_id"] == "abcdef1234" and len(delivery) == 1


async def test_continue_history_session_agy_native_runs_bound_acp_and_unarchives(client, bridge_db, monkeypatch):
    from vococo.gateway import agy_acp, agy_handoff, agy_trial, web_bridge
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.gateway.run import GatewayRunner
    from vococo.tools import sessions

    monkeypatch.setattr(agy_trial, "enabled", lambda: True)
    key, workspace = native_history_session(bridge_db, "session:native-run", archived=True)
    spec = {"models": {NATIVE_MODEL: {"base": "gemini-helium", "efforts": ["high"],
                                       "default_effort": "high"}}}

    async def native_spec():
        return spec

    monkeypatch.setattr(agy_trial, "native_spec", native_spec)
    monkeypatch.setattr(agy_handoff, "prepare_into",
                        lambda path, target, **kw: {"agent_id": "123456abcd", "global_agent_id": "123456abcd"})
    seen = {}

    async def acp(cwd, timeout, model, prompt, **options):
        seen.update(cwd=str(cwd), model=model, session_id=options.get("session_id"),
                    scoped=options.get("scoped"), prompt=prompt)
        yield "session", NATIVE_ID
        yield "delta", "原生续接完成"
        yield "done", None

    monkeypatch.setattr(agy_acp, "stream_turn", acp)
    adapter = WebAdapter()
    monkeypatch.setattr(adapter, "_emit", lambda event: None)
    runner = GatewayRunner([adapter])
    monkeypatch.setattr(web_bridge, "_inject_key_fn", adapter.inject_by_key)
    monkeypatch.setattr(web_bridge, "_busy_fn", runner.session_busy)
    monkeypatch.setattr(sessions, "_queued", {})
    payload = {"id": key, "agent_id": "123456abcd", "instruction": "继续核对原结论",
               "idempotency_key": "native-run-01"}
    result = await post(client, "continue_task", payload)
    assert result["continuation"] == "accepted"
    incoming = adapter._inbox.get_nowait()
    assert incoming.session_key == key and incoming.source_access["agy_continuation"]["id"] == NATIVE_ID
    await runner._dispatch(adapter, incoming)
    assert seen["session_id"] == NATIVE_ID and seen["model"] == "gemini-helium"
    assert seen["cwd"] == str(workspace) and seen["scoped"] is True
    assert "受控跨会话续接" in seen["prompt"] and payload["instruction"] in seen["prompt"]
    assert session_store.load_recent(key)[-1].assistant == "原生续接完成"
    assert session_store.get_chosen_model(key) == NATIVE_MODEL
    assert session_store.session_binding(key)["agent_id"] == "123456abcd"
    assert not session_store._conn().execute(
        "SELECT archived FROM session_meta WHERE session_key=?", (key,)).fetchone()[0]


async def test_history_continuation_replay_returns_gateway_refusal(client, monkeypatch):
    from vococo.gateway.adapters.base import Incoming
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.gateway.run import GatewayRunner

    key, _ = history_session()
    delivery = fake_web(monkeypatch)
    payload = {"id": key, "instruction": "继续核对", "idempotency_key": "history-outcome-01"}
    assert (await post(client, "continue_task", payload))["status"] == "queued"
    session_store.set_chosen_model(key, "agy-trial:gemini-3-pro")
    adapter = WebAdapter()
    monkeypatch.setattr(adapter, "_emit", lambda event: None)
    await GatewayRunner([adapter])._dispatch(adapter, Incoming("web", key.removeprefix("web:"), delivery[0][1]))
    result = await post(client, "continue_task", payload)
    assert result["status"] == "settled" and "网页手动发送" in result["message"]
    assert len(delivery) == 1


@pytest.mark.parametrize("project_prefix", [False, True])
async def test_continue_history_session_accepts_bare_and_prefix_keys(client, monkeypatch, project_prefix):
    key, phash = history_session()
    helper_task_id = (await create(client))["id"]
    delivery = fake_web(monkeypatch)
    target = key.removeprefix("web:") if project_prefix else "mvt8qtgdps2j"
    await post(client, "continue_task", {"id": target, "instruction": "确认",
                                         "idempotency_key": "hist-bare-0001"})
    # 绑定到该 Agent 的统一会话只写裸 slug,也应能按整 key/后缀解析到
    bare_key = "mvt8qtgdps2j-unify"
    session_store.bind_session(f"web:{bare_key}", agent_id="123456abcd")
    tid = session_store.start_turn(f"web:{bare_key}", "统一会话")
    session_store.finish_turn(tid, "在")
    await post(client, "continue_task", {"id": bare_key, "instruction": "继续",
                                         "idempotency_key": "hist-bare-0002"})
    assert delivery[1][0] == f"web:{bare_key}"
    # 会话归哪条任务由 task: id 查任务表决定:任务结束后该会话可经历史会话链路续接。
    task_key = tasks.session_key(helper_task_id)
    from vococo.tools import sessions

    sessions.dispatch_finished(key, delivery[0][1])
    # 派出的任务还没被 worker 领走(queued):task: 会话按任务闸拒绝,不插话
    await post(client, "continue_task", {"id": task_key, "instruction": "补充",
                                         "idempotency_key": "hist-task-0000"}, 409)
    tasks._conn().execute("UPDATE tasks SET status='done' WHERE id=?", (helper_task_id,))
    tasks._conn().commit()
    tid = session_store.start_turn(task_key, "后台任务")
    session_store.finish_turn(tid, "完成")
    await post(client, "continue_task", {"id": task_key, "instruction": "补充",
                                         "idempotency_key": "hist-task-0001"})
    assert delivery[2][0] == task_key


async def test_mcp_task_history_key_cannot_bypass_model_handoff(client, monkeypatch):
    register_codex_proxy()
    task_id = (await create(client))["id"]
    key = tasks.session_key(task_id)
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    remote_task_turn(task_id, "原任务", "已完成")
    session_store.set_sdk_session_id(key, "existing-sdk")
    delivery = fake_web(monkeypatch)
    payload = {"id": key, "instruction": "继续", "idempotency_key": "task-switch-key"}
    refused = await post(client, "continue_task", {**payload, "model": "gpt-6.3-astra"}, 409)
    assert "裸任务 ID" in refused["error"]
    settings_store.set_web_default_model("gpt-6.3-astra")
    refused = await post(client, "continue_task", payload, 409)
    assert "裸任务 ID" in refused["error"]
    assert session_store.get_sdk_session_id(key) == "existing-sdk" and not delivery


async def test_continue_history_session_scope_and_validation(client, monkeypatch):
    key, _ = history_session()
    delivery = fake_web(monkeypatch)
    await post(client, "continue_task", {"id": key, "instruction": "x", "idempotency_key": "scope-0000001",
                                         "agent_id": "abcdef1234"}, 404)  # 不是该 Agent 的会话
    await post(client, "continue_task", {"id": "web:nope", "instruction": "x", "idempotency_key": "scope-0000002"}, 404)
    await post(client, "continue_task", {"id": "main", "instruction": "x", "idempotency_key": "scope-0000003"}, 400)
    await post(client, "continue_task", {"id": "web:a b", "instruction": "x", "idempotency_key": "scope-0000004"}, 400)
    await post(client, "continue_task", {"id": key, "instruction": "x", "idempotency_key": "scope-0000005",
                                         "agent_id": "nobody"}, 404)
    assert delivery == []


@pytest.mark.parametrize("archived", [False, True])
async def test_continue_history_session_rejects_busy_without_sending(client, monkeypatch, archived):
    from vococo.gateway import clarify

    key, _ = history_session()
    delivery = fake_web(monkeypatch)
    session_store.set_conv_archived(key, archived)
    monkeypatch.setattr(clarify, "_active_sessions", {key})
    assert clarify.has_pending(key) is False
    payload = {"id": key, "instruction": "不要在生成时插话", "idempotency_key": "busy-00000001"}
    await post(client, "continue_task", payload, 409)
    assert delivery == []
    # 忙碌不算已受理:同一个键可以在空闲后原样重试
    clarify._active_sessions.discard(key)
    await post(client, "continue_task", payload)
    assert len(delivery) == 1


async def test_continue_history_preserves_remote_permissions(client, monkeypatch):
    from vococo.gateway import web_bridge
    from vococo.core import permissions

    other = agents.create("研究协调")
    key, _ = history_session(other["id"])
    session_store.set_permission(key, "full")
    deliveries = []
    monkeypatch.setattr(web_bridge, "_inject_key_fn", lambda k, text, **kw: deliveries.append((k, text, kw)))
    payload = {"id": key, "agent_id": other["id"], "instruction": "只确认收到",
               "idempotency_key": "remote-access-01"}
    await post(client, "continue_task", payload)
    access = deliveries[0][2]["source_access"]
    assert access["remote_brain"] is True and access["mode"] == "standard"
    assert set(brain.DENIED) <= set(access["denied"])
    assert access["session"] == agents.main_session_key(agents.get("123456abcd"))
    assert access["capabilities"] == {"skills": [], "mcp": []}
    turn = session_store.start_turn(key, deliveries[0][1], source_access=access)
    assert permissions.state(key)["mode"] == "standard"
    assert (await post(client, "continue_task", payload))["continuation"] == "accepted"
    session_store.finish_turn(turn, "已收到")
    assert len(deliveries) == 1


@pytest.mark.parametrize("state", ["locked", "inbox", "scheduled"])
async def test_continue_refuses_gateway_preparation_and_queued_messages(client, monkeypatch, state):
    from vococo.gateway import web_bridge
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.gateway.run import GatewayRunner

    key, _ = history_session()
    adapter = WebAdapter()
    monkeypatch.setattr(adapter, "_emit", lambda _: None)
    runner = GatewayRunner([adapter])
    monkeypatch.setattr(web_bridge, "_inject_key_fn", adapter.inject_by_key)
    monkeypatch.setattr(web_bridge, "_busy_fn", runner.session_busy)
    lock = runner._lock_for(key)
    if state == "locked":
        await lock.acquire()
    elif state == "inbox":
        adapter.inject_by_key(key, "真人消息尚未处理")
    else:
        runner._pending_dispatch[key] = 1
    try:
        before = adapter._inbox.qsize()
        await post(client, "continue_task", {"id": key, "instruction": "不可插话",
                                            "idempotency_key": "preparation-busy-01"}, 409)
        assert adapter._inbox.qsize() == before
    finally:
        if lock.locked():
            lock.release()


async def test_continue_history_replay_while_busy_is_not_resent(client, monkeypatch):
    from vococo.gateway import clarify

    key, _ = history_session()
    delivery = fake_web(monkeypatch)
    payload = {"id": key, "instruction": "确认", "idempotency_key": "replay-busy-01"}
    await post(client, "continue_task", payload)
    monkeypatch.setattr(clarify, "_active_sessions", {key: "正在执行"})
    assert (await post(client, "continue_task", payload))["continuation"] == "accepted"
    assert len(delivery) == 1


@pytest.mark.parametrize("delivered", [False, True])
async def test_continue_history_uncertain_delivery_never_repeats(client, monkeypatch, delivered):
    from vococo.gateway import web_bridge
    from vococo.tools import sessions

    key, _ = history_session()
    calls = []

    def fail(target, text, **kw):
        if delivered:
            calls.append((target, text))
        raise RuntimeError("投递结果未知")

    monkeypatch.setattr(web_bridge, "_inject_key_fn", fail)
    monkeypatch.setattr(sessions, "_queued", {})
    payload = {"id": key, "instruction": "确认", "idempotency_key": "uncertain-session-01"}
    response = await client.post("/internal/brain/continue_task", json=payload, headers=AUTH)
    assert response.status == 500
    await post(client, "continue_task", payload, 409)
    assert len(calls) == int(delivered)
    assert brain._registry().execute(
        "SELECT state FROM brain_bridge_continuations WHERE idempotency_key=?",
        (payload["idempotency_key"],)).fetchone()[0] == "pending"


async def test_continue_history_session_unavailable_web_entry(client, monkeypatch):
    from vococo.gateway import web_bridge

    key, _ = history_session()
    monkeypatch.setattr(web_bridge, "_inject_key_fn", None)
    await post(client, "continue_task", {"id": key, "instruction": "x", "idempotency_key": "nobridge-0001"}, 503)
    row = brain._registry().execute(
        "SELECT 1 FROM brain_bridge_continuations WHERE idempotency_key='nobridge-0001'").fetchone()
    assert row is None


async def test_continue_dispatched_task_ignores_agent_id(client, monkeypatch):
    task_id = (await create(client))["id"]
    assert tasks.set_status(task_id, "running") and tasks.set_status(task_id, "done")
    session_store.set_sdk_session_id(tasks.session_key(task_id), "sdk-test-session")
    start = Mock()
    monkeypatch.setattr(task_runner, "start_claimed", start)
    result = await post(client, "continue_task", {"id": task_id, "instruction": "继续", "agent_id": "abcdef1234",
                                                  "idempotency_key": "task-agent-01"})
    assert result["id"] == task_id and start.call_count == 1


async def test_continuation_table_upgrades_old_rows(bridge_db):
    conn = brain._registry()
    conn.execute("DROP TABLE brain_bridge_continuations")
    conn.execute("CREATE TABLE brain_bridge_continuations(idempotency_key TEXT PRIMARY KEY,task_id TEXT NOT NULL,"
                 "content_hash TEXT NOT NULL,state TEXT NOT NULL,instruction TEXT NOT NULL DEFAULT '',"
                 "run_version INTEGER NOT NULL DEFAULT -1)")
    conn.execute("INSERT INTO brain_bridge_continuations VALUES ('old-key-0001','t1','h','accepted','旧',0)")
    conn.commit()
    conn = brain._registry()
    row = conn.execute("SELECT kind,target_id,agent_id FROM brain_bridge_continuations").fetchone()
    assert (row["kind"], row["target_id"]) == ("task", "t1")
    # 升级后的第一条真实请求也要能 BEGIN IMMEDIATE，不能遗留隐式写事务。
    assert not conn.in_transaction
    conn.execute("BEGIN IMMEDIATE")
    conn.rollback()


@pytest.mark.anyio
async def test_binding_change_during_payload_keeps_request_snapshot(client, monkeypatch):
    original = brain._payload
    async def change(request, operation):
        data = await original(request, operation)
        monkeypatch.setenv("VOCOCO_BRAIN_AGENT_ID", "abcdef1234")
        return data
    monkeypatch.setattr(brain, "_payload", change)
    result = await create(client)
    assert tasks.get(result["id"])["agent_id"] == "123456abcd"
    assert brain.bridge_agent_id() == "abcdef1234"
