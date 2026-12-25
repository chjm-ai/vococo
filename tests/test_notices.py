"""铃铛:待处理的提问/审批(memory/notices.py + gateway/notice_actions.py + 相关接口)。"""
from __future__ import annotations

import asyncio
import datetime

import anyio
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.gateway import clarify, notice_actions
from vococo.memory import notices
from vococo.tools import danger


@pytest.fixture
def resumed(isolated, monkeypatch):
    """把「发回原会话」换成记录,不真的跑任务/注入网页。"""
    calls: list[tuple[str, str]] = []

    async def fake_resume(session_key, text):
        calls.append((session_key, text))
        return "ok"

    monkeypatch.setattr(notice_actions, "resume", fake_resume)
    danger._one_shot.clear()
    danger._next_round.clear()
    return calls


def _expired_ask(key="web:p1:c1", options=("A", "B")) -> str:
    return notices.add(session_key=key, kind="ask", prompt="选哪个?", options=list(options),
                       clarify_id="cid1", status="expired")


def _expired_approval(key="task:t9", rule=True) -> str:
    return notices.add(
        session_key=key, kind="approval", prompt="⚠️ 需要批准", status="expired",
        options=["允许一次", "本轮任务都允许"] + (["永远允许"] if rule else []) + ["拒绝"],
        reason="外部写", detail="send_email", tool="mcp__lemlist_lite__send_email",
        rule=("mcp_tool", "mcp__lemlist_lite__send_email", "以后调用 send_email 不再询问") if rule else None,
    )


# ── 生命周期 ────────────────────────────────────────────────────────────
def test_clarify_timeout_and_answer_update_notice(isolated):
    async def scenario():
        p = clarify.register("web:x", ["是", "否"], notice={"kind": "ask", "prompt": "要不要?"})
        assert notices.get(p.notice_id)["status"] == "pending"
        assert await clarify.wait(p.clarify_id, 0.01) is None
        assert notices.get(p.notice_id)["status"] == "expired"  # 超时 → 仍在铃铛里

        p2 = clarify.register("web:x", ["是", "否"], notice={"kind": "ask", "prompt": "再问"})
        clarify.resolve_button(p2.clarify_id, "0")
        assert await clarify.wait(p2.clarify_id, 1) == "是"
        n = notices.get(p2.notice_id)
        assert n["status"] == "answered" and n["answer"] == "是"

        p3 = clarify.register("web:x", ["是"], notice={"kind": "ask", "prompt": "发不出去"})
        clarify.abandon(p3.clarify_id)
        assert notices.get(p3.notice_id)["status"] == "expired"
        assert not clarify.has_pending("web:x")

    anyio.run(scenario)


def test_cancelled_wait_still_settles_notice(isolated):
    """等审批的那一轮被外层取消(任务被停)→ 通知也要转 expired,不能永远卡在 pending。"""
    async def scenario():
        p = clarify.register("task:t1", ["允许一次", "拒绝"], notice={"kind": "approval", "prompt": "批?"})
        with anyio.move_on_after(0.01):
            await clarify.wait(p.clarify_id, 60)
        assert notices.get(p.notice_id)["status"] == "expired"
        assert not clarify.is_waiting(p.clarify_id)

    anyio.run(scenario)


def test_expire_all_pending_and_close_asks(isolated):
    a = notices.add(session_key="web:c", kind="ask", prompt="q")
    b = _expired_approval("web:c")
    assert notices.expire_all_pending() == 1
    assert notices.get(a)["status"] == "expired"
    notices.close_asks_for_session("web:c")  # 你在会话里又发了消息
    assert notices.get(a)["status"] == "dismissed"
    assert notices.get(b)["status"] == "expired"  # 审批不受影响


def test_repository_choice_rebinds_same_card_after_automatic_close_not_manual_dismiss(isolated):
    key = "session:no-repo"
    reason = "需要确认代码仓库"
    nid = notices.add(session_key=key, kind="ask", prompt="指定仓库？", options=["指定已有仓库"],
                      status="expired", clarify_id="cid-repo", reason=reason, tool="prepare_repository",
                      source_turn_id=1, resume_model="agy-native:test")
    notices.close_asks_for_session(key)
    assert not notices.refresh_repository_choice(key, reason, 2, "agy-native:other")
    assert notices.refresh_repository_choice(key, reason, 2, "agy-native:test")
    [current] = notices.list_open()
    assert current["id"] != nid
    assert (current["clarify_id"], current["source_turn_id"]) == (None, 2)
    assert notices.by_clarify("cid-repo") is None
    assert not anyio.run(notice_actions.act, nid, "指定已有仓库")["ok"]
    notices.set_status(current["id"], "dismissed")
    assert not notices.refresh_repository_choice(key, reason, 3, "agy-native:test")
    assert notices.list_open() == []


# ── 事后处理 ────────────────────────────────────────────────────────────
def test_act_late_ask_resumes_session(resumed):
    nid = _expired_ask()
    res = anyio.run(notice_actions.act, nid, "B")
    assert res["ok"] and res["conv"] == "p1:c1"
    assert resumed[0][0] == "web:p1:c1" and "(补答)" in resumed[0][1] and "B" in resumed[0][1]
    assert notices.get(nid)["status"] == "answered"
    # 再点一次:已处理
    assert not anyio.run(notice_actions.act, nid, "A")["ok"]


def test_late_answer_is_not_resent_if_original_turn_is_missing(resumed):
    nid = notices.add(session_key="web:missing-turn", kind="ask", prompt="选哪个？", options=["A"],
                      status="expired", source_turn_id=123)
    result = anyio.run(notice_actions.act, nid, "A")
    assert not result["ok"] and "找不到提问的原轮" in result["error"] and not resumed


def test_act_late_approval_once_grants_and_resumes(resumed):
    nid = _expired_approval()
    assert anyio.run(notice_actions.act, nid, "允许一次")["ok"]
    assert danger._take_one_shot("task:t9", danger._category("外部写"))
    assert "已批准" in resumed[0][1]


@pytest.mark.parametrize("model", ["agy-native:test", "deepseek-flash"])
def test_expired_agy_approval_never_replays_summary_or_grants_permission(resumed, model):
    from vococo.gateway.agy_trial import WRITE_APPROVAL_REASON
    from vococo.memory import session_store

    key = "web:agy-expired"
    session_store.set_chosen_model(key, model, handoff="fresh")
    nid = notices.add(session_key=key, kind="approval", status="expired", prompt="审批摘要",
                      reason=WRITE_APPROVAL_REASON, tool="vococo_continue_task", options=["允许一次"])
    response = anyio.run(notice_actions.act, nid, "允许一次")
    assert response["recovery"] and "未执行也未发放授权" in response["message"]
    assert notices.get(nid)["status"] == "approved_unrun"
    assert not resumed and not danger._take_one_shot(key, danger._category(WRITE_APPROVAL_REASON))
    assert not anyio.run(notice_actions.act, nid, notice_actions.RERUN_LABEL)["ok"]


def test_late_cross_session_question_keeps_provenance_after_finish(resumed):
    from vococo.memory import session_store

    async def scenario():
        key = "web:scoped-question"
        turn = session_store.start_turn(key, "跨会话指令", source_access={"cross_session_delivery": True})
        ctx = clarify.set_current(key, object(), key)
        token = clarify.bind_turn(key, turn, model="fake")
        try:
            pending = clarify.register(key, ["继续"], notice={"kind": "ask", "prompt": "确认？"})
            assert await clarify.wait(pending.clarify_id, 0) is None
        finally:
            clarify.unbind_turn(key, turn, token)
            clarify.reset_current(ctx)
        session_store.finish_turn(turn, "等待选择")
        assert notices.get(pending.notice_id)["source_turn_id"] == turn
        result = await notice_actions.act(pending.notice_id, "继续")
        assert not result["ok"] and "无法带原权限" in result["error"]
        assert not resumed

    anyio.run(scenario)


def test_scoped_continuation_cannot_schedule_an_unscoped_restart_or_decision(resumed, monkeypatch):
    from vococo.memory import session_store
    from vococo.tools import builtin, selfops

    async def scenario():
        key = "web:scoped-later"
        session_store.start_turn(key, "跨会话指令", source_access={"cross_session_delivery": True})
        monkeypatch.setattr(danger, "current_session_key", lambda: key)
        monkeypatch.setattr(selfops, "request_restart", lambda **kw: pytest.fail("不应安排重启"))
        ctx = clarify.set_current(key, object(), key)
        try:
            choice = await builtin.request_decision.handler({"question": "选哪个", "options": ["一", "二"]})
            restart = await builtin.restart_self.handler({"reason": "测试", "verify_plan": "只读检查"})
        finally:
            clarify.reset_current(ctx)
        assert "不能创建" in choice["content"][0]["text"]
        assert "不能安排" in restart["content"][0]["text"]
        assert not resumed and not notices.list_open()

    anyio.run(scenario)


def test_live_cross_session_approval_requires_fresh_single_turn_answer(resumed):
    from vococo.memory import session_store

    async def scenario():
        key, reason = "web:scoped-live", "外部写"
        danger.grant_round(key, reason)
        danger.grant_once(key, reason)
        turn = session_store.start_turn(key, "跨会话指令", source_access={"cross_session_delivery": True})

        class Adapter:
            async def present_choice(self, chat_id, choice):
                assert len(choice.options) == 2 and "允许一次" in choice.options[0][1]
                _, cid, index = choice.options[1][0].split()
                assert clarify.resolve_button(cid, index) is not None

        ctx = clarify.set_current(key, Adapter(), key)
        token = clarify.bind_turn(key, turn, model="fake")
        try:
            assert not await danger.require_approval(reason, "单次操作")
            assert danger._take_one_shot(key, danger._category(reason))  # 旧许可未被消费
        finally:
            clarify.unbind_turn(key, turn, token)
            clarify.reset_current(ctx)

    anyio.run(scenario)


def test_late_cross_session_approval_does_not_start_unscoped_turn(resumed):
    from vococo.memory import session_store

    key = "web:scoped-approval"
    turn = session_store.start_turn(key, "跨会话指令", source_access={"cross_session_delivery": True})
    nid = notices.add(session_key=key, kind="approval", status="expired", prompt="审批", reason="外部写",
                      source_turn_id=turn, options=["允许一次"])
    session_store.finish_turn(turn, "未写入")
    result = anyio.run(notice_actions.act, nid, "允许一次")
    assert not result["ok"] and not resumed
    assert not danger._take_one_shot(key, danger._category("外部写"))


def test_late_approval_does_not_grant_while_codex_native_is_selected(resumed):
    from vococo.memory import approvals, session_store

    key = "web:codex-native"
    session_store.set_chosen_model(key, "codex-native:gpt-6-luna", handoff="fresh")
    nid = _expired_approval(key)
    assert not anyio.run(notice_actions.act, nid, "允许一次")["ok"]
    assert not anyio.run(notice_actions.act, nid, "永远允许")["ok"]
    assert not danger._take_one_shot(key, danger._category("外部写"))
    assert not approvals.list_rules()
    assert not resumed and notices.get(nid)["status"] == "expired"


def test_act_late_approval_forever_saves_rule(resumed):
    from vococo.memory import approvals

    nid = _expired_approval()
    assert anyio.run(notice_actions.act, nid, "永远允许")["ok"]
    assert [r["scope"] for r in approvals.list_rules()] == ["mcp__lemlist_lite__send_email"]


def test_act_late_approval_round_applies_next_round(resumed):
    nid = _expired_approval()
    assert anyio.run(notice_actions.act, nid, "本轮任务都允许")["ok"]
    cat = danger._category("外部写")
    assert not danger._is_session_approved("task:t9", cat)
    tok = danger.set_task_session("task:t9")  # 续跑的那一轮开头
    danger.reset_task_session(tok)
    assert danger._is_session_approved("task:t9", cat)
    danger.clear_session_approvals("task:t9")


def test_act_deny_just_dismisses(resumed):
    nid = _expired_approval()
    assert anyio.run(notice_actions.act, nid, "拒绝")["ok"]
    assert resumed == [] and notices.get(nid)["status"] == "dismissed"


def test_act_pending_resolves_live_question(resumed):
    async def scenario():
        p = clarify.register("web:y", ["好", "不好"], notice={"kind": "ask", "prompt": "?"})
        res = await notice_actions.act(p.notice_id, "好")
        assert res["ok"]
        assert await clarify.wait(p.clarify_id, 1) == "好"

    anyio.run(scenario)
    assert resumed == []  # 按时回答,不走补发


def test_late_click_on_old_button(resumed):
    from vococo.gateway.run import GatewayRunner

    runner = GatewayRunner([])
    nid = _expired_ask()
    msg = anyio.run(runner._late_click, "cid1", "1")
    assert "已按你选的「B」" in msg and resumed
    assert "已经处理过" in anyio.run(runner._late_click, "cid1", "0")
    assert "已过期" in anyio.run(runner._late_click, "nope", "0") or "处理过" in anyio.run(
        runner._late_click, "nope", "0")
    _ = nid


def test_live_approval_button_cannot_be_answered_from_another_session(isolated):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from vococo.gateway.run import GatewayRunner, Incoming

    async def scenario():
        runner = GatewayRunner([])
        adapter = SimpleNamespace(send=AsyncMock())
        original = Incoming(platform="web", chat_id="original", text="")
        p = clarify.register(original.session_key, ["允许一次", "拒绝"],
                             notice={"kind": "approval", "prompt": "确认删除指定块"})
        command = f"/clarify {p.clarify_id} 0"
        other = Incoming(platform="web", chat_id="other", text=command)
        assert await runner._try_clarify(adapter, other)
        assert not p.event.is_set()
        assert "不属于当前会话" in adapter.send.call_args.args[1]
        original.text = command
        assert await runner._try_clarify(adapter, original)
        assert await clarify.wait(p.clarify_id, 1) == "允许一次"

    anyio.run(scenario)


def test_expired_block_confirmation_does_not_restart_task(resumed):
    reason = danger.LARK_BLOCK_PATCH_REASONS["block_delete"]
    nid = notices.add(session_key="web:main", kind="approval", prompt="删除指定块？", reason=reason,
                      options=["允许一次", "拒绝"], status="expired")
    result = anyio.run(notice_actions.act, nid, "允许一次")
    assert not result["ok"] and "重新发起" in result["error"] and not resumed


def test_other_button_after_dismiss_does_not_prompt_for_text(isolated):
    from vococo.gateway.run import GatewayRunner, Incoming

    class Adapter:
        platform = "web"

        async def send(self, chat_id, text):
            messages.append(text)

    async def scenario():
        inc = Incoming(platform="web", chat_id="dismissed-ask", text="")
        p = clarify.register(inc.session_key, ["是"], notice={"kind": "ask", "prompt": "问?"})
        assert clarify.dismiss_ask(p.clarify_id, p.notice_id)
        inc.text = f"/clarify {p.clarify_id} other"
        assert await GatewayRunner([])._try_clarify(Adapter(), inc)

    messages = []
    anyio.run(scenario)
    assert messages == ["(这个选择已经处理过了)"]


def test_conv_of():
    assert notice_actions.conv_of(config.SESSION_KEY) == "main"
    assert notice_actions.conv_of("web:p1:c2") == "p1:c2"
    assert notice_actions.conv_of("task:ab") == "task:ab"
    assert notice_actions.conv_of("tg:123") is None


# ── 早间汇总 ────────────────────────────────────────────────────────────
def test_morning_digest_once_per_day_and_skips_muted_cron_notices(isolated, monkeypatch):
    from vococo.cron import scheduler
    from vococo.gateway.adapters import web_push

    monkeypatch.setattr(config, "CRON_JOBS_PATH", isolated / "cron_jobs.json")
    sent = []

    async def fake_notify(**kw):
        sent.append(kw)
        return 1

    monkeypatch.setattr(web_push.PUSH, "notify", fake_notify)
    monkeypatch.setattr(config, "BG_APPROVAL_QUIET", "23-8")
    _expired_approval()
    _expired_ask()
    job = scheduler.create_job(name="巡检", prompt="检查", schedule={"kind": "interval", "minutes": 60})
    scheduler.set_job_reminders(job["id"], False)
    notices.add(session_key=job["conv"], kind="approval", prompt="静音审批", status="expired")
    notices.put_decision(config.SESSION_KEY, "cron-test", "静音任务转到主会话的待决事项", ["接受", "拒绝"],
                         source_session_key=job["conv"])
    assert len(notices.list_open()) == 4  # 铃铛里仍可手动查看。
    at7 = datetime.datetime.now().replace(hour=7, minute=59)
    at8 = datetime.datetime.now().replace(hour=8, minute=1)
    assert anyio.run(notice_actions.maybe_digest, at7) == 0
    assert anyio.run(notice_actions.maybe_digest, at8) == 2
    assert "2 件事" in sent[0]["body"] and sent[0]["url"] == "/?notices=1"
    assert anyio.run(notice_actions.maybe_digest, at8.replace(minute=30)) == 0  # 同一天不重复
    assert len(sent) == 1


# ── 接口 ───────────────────────────────────────────────────────────────
@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def ntc_app(resumed, monkeypatch):
    from vococo.gateway.adapters.web import WebAdapter

    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([
        web.get("/notices", adapter._handle_notices),
        web.post("/notices/act", adapter._handle_notice_act),
        web.post("/notices/dismiss", adapter._handle_notice_dismiss),
    ])
    return app


@pytest.mark.anyio
async def test_notice_routes(ntc_app, resumed):
    a = _expired_ask()
    b = _expired_approval()
    c = _expired_approval("task:other")
    async with TestClient(TestServer(ntc_app)) as client:
        items = (await (await client.get("/notices")).json())["items"]
        assert {i["id"] for i in items} == {a, b, c}
        assert next(i for i in items if i["id"] == a)["conv"] == "p1:c1"
        r = await client.post("/notices/act", json={"id": a, "label": "A"})
        assert r.status == 200 and (await r.json())["conv"] == "p1:c1"
        assert (await client.post("/notices/act", json={"id": b, "label": "瞎选"})).status == 400
        assert (await client.post("/notices/dismiss", json={"id": b})).status == 200
        assert (await client.post("/notices/dismiss", json={"all": True})).status == 200
        items = (await (await client.get("/notices")).json())["items"]
    assert items == []
    assert resumed and resumed[0][0] == "web:p1:c1"


@pytest.mark.anyio
async def test_notice_titles_distinguish_decisions_with_same_reply_target(ntc_app, resumed, monkeypatch):
    from vococo.memory import agents, session_store

    monkeypatch.setattr(agents, "agent_for_session", lambda key: {"name": "开发助手"})
    target = "web:p1:main"
    sources = {"web:p1:c1": "铃铛改版", "web:p1:c2": "工作台"}
    ids = {}
    for key, title in sources.items():
        session_store.set_title(key, title)
        ids[key] = notices.add(session_key=target, kind="decision", prompt=title, status="expired",
                               options=["A", "B"], detail=title, source_session_key=key)
    legacy = notices.add(session_key=target, kind="decision", prompt="旧卡", status="expired", detail="旧卡")
    async with TestClient(TestServer(ntc_app)) as client:
        rows = (await (await client.get("/notices")).json())["items"]
        response = await client.post("/notices/act", json={"id": ids["web:p1:c1"], "label": "A"})
        assert response.status == 200 and resumed[0][0] == target
    items = {item["id"]: item for item in rows}
    for key, nid in ids.items():
        assert items[nid]["title"] == sources[key]
        assert items[nid]["source"]["conv"] == notice_actions.conv_of(key)
        assert items[nid]["conv"] == notice_actions.conv_of(target)
    assert items[legacy]["title"] == "开发助手" and items[legacy]["source"] is None


@pytest.mark.anyio
async def test_dismiss_live_question_releases_tool_without_answer(ntc_app, resumed):
    from vococo.tools import builtin

    shown = asyncio.Event()

    class Adapter:
        platform = "web"

        async def present_choice(self, chat_id, choice):
            shown.set()

    token = clarify.set_current("web:p1:c1", Adapter(), "p1:c1")
    try:
        async with TestClient(TestServer(ntc_app)) as client, anyio.create_task_group() as tg:
            result = asyncio.get_running_loop().create_future()

            async def ask():
                result.set_result(await builtin.ask_user.handler({"question": "发公开链接？", "options": ["发", "不发"]}))

            tg.start_soon(ask)
            with anyio.fail_after(2):
                await shown.wait()
                data = await (await client.get("/notices")).json()
                [item] = data["items"]
                assert item["status"] == "pending"
                assert item["clarify_id"] in data["waiting_clarify_ids"]
                assert (await client.post("/notices/dismiss", json={"id": item["id"]})).status == 200
                text = (await result)["content"][0]["text"]
            notice = notices.get(item["id"])
            assert notice["status"] == "dismissed" and notice["answer"] is None
            assert not clarify.is_waiting(item["clarify_id"])
            assert "已忽略" in text and "不代表同意" in text
            data = await (await client.get("/notices")).json()
            assert data["items"] == [] and item["clarify_id"] not in data["waiting_clarify_ids"]
            assert (await client.post("/notices/act", json={"id": item["id"], "label": "发"})).status == 400
            assert resumed == []
    finally:
        clarify.reset_current(token)


@pytest.mark.anyio
async def test_dismiss_keeps_live_approval_and_answer_already_submitted(ntc_app):
    approval = clarify.register("web:x", ["允许一次", "拒绝"], notice={"kind": "approval", "prompt": "批?"})
    question = clarify.register("web:y", ["是"], notice={"kind": "ask", "prompt": "问?"})
    try:
        async with TestClient(TestServer(ntc_app)) as client:
            assert (await client.post("/notices/dismiss", json={"all": True})).status == 200
            assert notices.get(question.notice_id)["status"] == "pending"
            assert (await client.post("/notices/dismiss", json={"id": approval.notice_id})).status == 400
            assert not approval.event.is_set()
            assert clarify.resolve(question.clarify_id, "是")
            assert (await client.post("/notices/dismiss", json={"id": question.notice_id})).status == 409
            assert await clarify.wait(question.clarify_id, 1) == "是"
            assert notices.get(question.notice_id)["status"] == "answered"
    finally:
        clarify.abandon(approval.clarify_id)
        if clarify.is_waiting(question.clarify_id):
            clarify.abandon(question.clarify_id)


@pytest.mark.anyio
@pytest.mark.parametrize("will_send", [True, False])
async def test_dismiss_cannot_override_late_answer_in_flight(ntc_app, monkeypatch, will_send):
    nid = _expired_ask()
    started, finish = asyncio.Event(), asyncio.Event()

    async def resume(key, text):
        started.set()
        await finish.wait()
        if not will_send:
            raise RuntimeError("原会话暂不可用")
        return "已补答"

    monkeypatch.setattr(notice_actions, "resume", resume)
    async with TestClient(TestServer(ntc_app)) as client:
        answering = asyncio.create_task(client.post("/notices/act", json={"id": nid, "label": "A"}))
        try:
            with anyio.fail_after(2):
                await started.wait()
                assert (await client.post("/notices/dismiss", json={"id": nid})).status == 404
                assert (await (await client.post("/notices/dismiss", json={"all": True})).json())["count"] == 0
        finally:
            finish.set()
            r = await answering
        assert r.status == (200 if will_send else 400)
        notice = notices.get(nid)
        assert (notice["status"], notice["answer"]) == (("answered", "A") if will_send else ("expired", None))


@pytest.mark.anyio
async def test_orphan_pending_turns_expired(ntc_app):
    """库里 pending 但本进程没人在等(旧 bug 遗留)→ 列表时自愈成 expired,可以忽略。"""
    nid = notices.add(session_key="task:gone", kind="approval", prompt="批?",
                      options=["允许一次", "拒绝"], clarify_id="deadbeef")
    async with TestClient(TestServer(ntc_app)) as client:
        items = (await (await client.get("/notices")).json())["items"]
        assert next(i for i in items if i["id"] == nid)["status"] == "expired"
        assert (await client.post("/notices/dismiss", json={"id": nid})).status == 200


# ── 系统通知上的快捷按钮 ─────────────────────────────────────────────────
def test_quick_labels():
    assert notice_actions.quick_labels(
        {"kind": "approval", "options": ["允许一次", "本轮任务都允许", "永远允许", "拒绝"]}
    ) == ["允许一次", "拒绝"]
    assert notice_actions.quick_labels({"kind": "ask", "options": ["A", "B", "C"]}) == ["A", "B"]
    assert notice_actions.quick_labels({"kind": "review", "options": ["去清理"]}) == []


@pytest.mark.anyio
async def test_quick_route_needs_valid_sig(resumed, monkeypatch):
    from vococo.gateway.adapters.web import WebAdapter

    monkeypatch.setattr(config, "VAPID_PRIVATE_KEY", "k")
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "secret")  # 快捷按钮不走登录口令,只认签名
    app = web.Application()
    app.add_routes([web.post("/notices/quick", WebAdapter()._handle_notice_quick)])
    nid = _expired_approval()
    sig = notice_actions.quick_sig(nid)
    async with TestClient(TestServer(app)) as client:
        bad = await client.post("/notices/quick", json={"id": nid, "label": "允许一次", "sig": "x" * 24})
        assert bad.status == 400
        # 通知上没有的选项(永远允许)不能靠签名点
        r = await client.post("/notices/quick", json={"id": nid, "label": "永远允许", "sig": sig})
        assert r.status == 400
        r = await client.post("/notices/quick", json={"id": nid, "label": "允许一次", "sig": sig})
        assert r.status == 200 and (await r.json())["ok"]
        again = await client.post("/notices/quick", json={"id": nid, "label": "允许一次", "sig": sig})
        assert again.status == 400  # 已处理过
    assert notices.get(nid)["status"] == "answered"
    assert resumed and resumed[0][0] == "task:t9"
    # 另一条通知的签名不通用
    assert notice_actions.quick_sig(nid) != notice_actions.quick_sig(_expired_ask())


def test_present_choice_carries_session_title_and_push_actions(isolated, monkeypatch):
    from vococo.gateway.adapters import web as web_mod
    from vococo.gateway.adapters.web import WebAdapter
    from vococo.memory import session_store

    sent, events = [], []
    session_store.set_title("task:t1", "飞书正文改版")
    monkeypatch.setattr(config, "VAPID_PRIVATE_KEY", "k")
    monkeypatch.setattr(config, "PUSH_ON_APPROVAL", True)
    monkeypatch.setattr(web_mod.PUSH, "is_configured", staticmethod(lambda: True))
    adapter = WebAdapter()
    monkeypatch.setattr(adapter, "_push_notify", lambda **kw: sent.append(kw))
    monkeypatch.setattr(adapter, "_emit", events.append)
    nid = notices.add(session_key="task:t1", kind="approval", prompt="批吗", clarify_id="cq1",
                      options=["允许一次", "本轮任务都允许", "拒绝"])
    from vococo.gateway.core import Choice

    choice = Choice(prompt="批吗", options=[("/clarify cq1 0", "允许一次"), ("/clarify cq1 2", "拒绝")])
    anyio.run(adapter.present_choice, "task:t1", choice)
    assert events[0]["title"] == "飞书正文改版"
    extra = sent[0]["extra"]
    assert sent[0]["url"] == "/?notices=1" and extra["notice"] == nid
    assert [a["title"] for a in extra["actions"]] == ["允许一次", "拒绝"]
    assert extra["sig"] == notice_actions.quick_sig(nid)


# ── 永久规则的定期清理提醒 ──────────────────────────────────────────────
def test_rule_review_monthly(isolated, monkeypatch):
    import time as _time

    from vococo.memory import approvals, _db

    monkeypatch.setattr(config, "BG_APPROVAL_QUIET", "23-8")
    old = approvals.add_rule("mcp_tool", "mcp__x__send", "发邮件")
    fresh = approvals.add_rule("mcp_tool", "mcp__x__post", "发帖")
    c = _db.conn()
    c.execute("UPDATE approval_rules SET created_at=? WHERE id=?", (_time.time() - 40 * 86400, old["id"]))
    c.execute("UPDATE approval_rules SET created_at=? WHERE id=?", (_time.time() - 40 * 86400, fresh["id"]))
    c.commit()
    approvals.match_rule("mcp_tool", "mcp__x__post")  # 刚用过,不算久未使用

    at8 = datetime.datetime.now().replace(hour=8, minute=1)
    assert notice_actions.maybe_rule_review(at8.replace(hour=9)) == 0  # 不到点
    assert notice_actions.maybe_rule_review(at8) == 1
    open_ = notices.list_open()
    assert len(open_) == 1 and open_[0]["kind"] == "review" and "mcp__x__send" in open_[0]["prompt"]
    assert notice_actions.maybe_rule_review(at8) == 0  # 30 天内不再查

    res = anyio.run(notice_actions.act, open_[0]["id"], "都保留")
    assert res["ok"] and res["open"] is None
    assert notice_actions.stale_rules() == []  # 点了保留:90 天内不再提


def test_rule_review_go_clean_opens_security(isolated):
    nid = notices.add(session_key="", kind="review", prompt="清理", status="expired",
                      options=["去清理", "都保留"], reason="rule_review", detail="")
    res = anyio.run(notice_actions.act, nid, "去清理")
    assert res == {"ok": True, "message": "去清理", "conv": None, "open": "security"}
    assert notices.get(nid)["status"] == "answered"


@pytest.mark.parametrize("later_turn", [False, True])
def test_startup_recovers_only_legacy_approval_stopped_before_execution(isolated, later_turn):
    from vococo.memory import session_store

    nid = _expired_approval("task:legacy")
    notices.set_status(nid, "answered", "允许一次")
    n = notices.get(nid)
    user = (f"刚才等批准的操作,主人已批准(允许一次):{n['reason']}\n{n['detail']}\n"
            "请重新执行这一步,并把之前因此没做完的部分补完。")
    session_store.append("task:legacy", user, "(执行失败:执行出错:原模型会话不可恢复，已停止续接)")
    if later_turn:
        session_store.append("task:legacy", "之后另问了一句", "之后的一轮")
    other = _expired_approval("task:other")
    notices.set_status(other, "answered", "允许一次")
    session_store.append("task:other", user, "外部操作已完成")
    notice_actions.startup()
    assert notices.get(nid)["status"] == ("verify_required" if later_turn else "approved_unrun")
    assert notices.get(other)["status"] == "answered"
    notices.set_status(nid, "answered", notice_actions.RERUN_LABEL)
    notice_actions.startup()
    assert notices.get(nid)["status"] == "answered"
