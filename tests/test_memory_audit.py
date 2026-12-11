"""记忆体检离线验收：真实临时记忆文件，仅替换模型边界。"""
from __future__ import annotations

import json
from unittest.mock import Mock

import anyio
import pytest

from vococo import config, providers
from vococo.core import agent
from vococo.cron import scheduler
from vococo.memory import audit, audit_cli, audit_fix, session_store


@pytest.fixture
def brain(isolated):
    root = config.AI_BRAIN_DIR
    (root / "memory" / "project").mkdir(parents=True)
    (root / "MEMORY.md").write_text("# 记忆索引\n→ memory/project/INDEX.md\n", encoding="utf-8")
    (root / "memory/project/INDEX.md").write_text("# 项目\n→ decision.md\n", encoding="utf-8")
    (root / "memory/project/decision.md").write_text("# 部署\n当前使用方案甲。\n", encoding="utf-8")
    return root


def test_structure_checks_links_size_duplicates_and_does_not_infer_external_state():
    documents = {"MEMORY.md": "# 目录\n→ memory/a.md\n→ memory/missing.md\n",
                 "memory/a.md": "# 正文\n方案甲\n", "memory/b.md": "# 正文\n方案甲\n",
                 "memory/project/INDEX.md": "# 项目\n[缺失](gone.md)\n" + "长" * 6001,
                 "memory/links.md": "[外部](https://example.com/a.md)\n"}
    issues = audit._structure(documents)
    assert len(issues) == 4
    assert sum(item["kind"] == "重复" for item in issues) == 1
    assert any("memory/missing.md" in item["summary"] for item in issues)
    assert any("memory/project/gone.md" in item["summary"] for item in issues)
    assert any("6000" in item["summary"] for item in issues)


def test_documents_accept_root_symlink_but_reject_internal_escape(brain, tmp_path):
    alias = tmp_path / "shared-brain"
    alias.symlink_to(brain, target_is_directory=True)
    assert "memory/project/decision.md" in audit._documents(alias)[0]
    (brain / "memory/escape.md").symlink_to(tmp_path / "private.md")
    with pytest.raises(ValueError, match="软链"):
        audit._documents(brain)[0]


@pytest.mark.parametrize("case", ["missing", "large", "encoding"])
def test_read_failure_never_becomes_clean_result(brain, monkeypatch, case):
    path = brain / "MEMORY.md"
    if case == "missing":
        path.unlink()
    elif case == "large":
        monkeypatch.setattr(audit, "_MAX_FILE_BYTES", 5)
    else:
        path.write_bytes(b"\xff")
    with pytest.raises((OSError, ValueError, UnicodeError)):
        audit._documents(brain)[0]


def test_chunks_preserve_all_lines_and_rotation_eventually_covers_every_chunk(monkeypatch):
    monkeypatch.setattr(audit, "_CHUNK_CHARS", 12)
    monkeypatch.setattr(audit, "_BODY_CHARS", 20)
    documents = {"a.md": "\n".join(f"行{i}文字" for i in range(10)), "z.md": "最后一行"}
    chunks = audit._chunks(documents)
    reconstructed = [line for chunk in chunks if chunk["path"] == "a.md" for line in chunk["lines"]]
    assert reconstructed == documents["a.md"].splitlines()
    seen, after = set(), []
    for _ in range(len(chunks)):
        selected = audit._batch(chunks, after)
        seen.update((item["path"], item["start"]) for item in selected)
        after = [selected[-1]["path"], selected[-1]["start"]]
    assert len(seen) == len(chunks)
    with pytest.raises(ValueError, match="单行过长"):
        audit._chunks({"huge.md": "x" * 13})


def _issue():
    return {"kind": "过时待核实", "summary": "当前方案缺少适用日期", "suggestion": "原：当前使用方案甲→确认现状后补适用日期。",
            "evidence": [{"path": "memory/project/decision.md", "line": 2, "quote": "当前使用方案甲。"}]}


@pytest.mark.parametrize("bad", ["filename", "line", "quote", "one_conflict", "empty", "shape", "kind_type"])
def test_model_findings_must_match_visible_evidence(brain, bad):
    item = _issue()
    if bad == "filename":
        item["evidence"][0]["path"] = "../outside.md"
    elif bad == "line":
        item["evidence"][0]["line"] = 20
    elif bad == "quote":
        item["evidence"][0]["quote"] = "编造的原文"
    elif bad == "one_conflict":
        item["kind"] = "冲突"
    elif bad == "empty":
        item["evidence"][0]["quote"] = " "
    elif bad == "kind_type":
        item["kind"] = []
    else:
        item = "不是对象"
    accepted, rejected = audit._parse(json.dumps({"findings": [item]}, ensure_ascii=False),
                                      audit._chunks(audit._documents(brain)[0]))
    assert accepted == []
    assert len(rejected) == 1 and rejected[0]["finding"] == item and rejected[0]["reason"]


@pytest.mark.anyio
async def test_review_only_uses_memory_keeps_sources_unchanged_and_deduplicates(brain, monkeypatch):
    before = {str(p): p.read_bytes() for p in brain.rglob("*.md")}
    monkeypatch.setattr(session_store, "load_recent", Mock(side_effect=AssertionError("禁止读取聊天")))

    calls = []

    async def analyze(chunks):
        calls.append(chunks)
        assert any(chunk["path"] == "MEMORY.md" for chunk in chunks)
        assert all(chunk["path"].endswith(".md") for chunk in chunks)
        return json.dumps({"findings": [_issue()]}, ensure_ascii=False)

    monkeypatch.setattr(audit, "_analyze", analyze)
    first = await audit.review()
    assert "待确认 1 项" in first.text
    assert "未修改任何记忆" in first.text
    assert first.state["covered"] == first.state["segments"]
    audit.save_result(first)
    second = await audit.review()
    assert second.text == ""
    assert len(calls) == 1 and second.state["findings"] == first.state["findings"]
    assert {str(p): p.read_bytes() for p in brain.rglob("*.md")} == before
    assert json.loads((config.DATA_DIR / "memory-audit.json").read_text())["version"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("repair", [False, True])
async def test_analyze_isolates_history_settings_and_denies_every_tool(brain, monkeypatch, repair):
    calls = []

    async def fake_stream(history, prompt, **kwargs):
        calls.append(kwargs)
        assert history == []
        assert "session_key" not in kwargs and "resume" not in kwargs
        assert kwargs["disallowed_tools"] == ["WebSearch", "WebFetch"]
        assert kwargs["max_turns"] == 1
        assert "不回顾聊天" in kwargs["system_prompt_extra"]
        assert ("待补证候选" in prompt) == repair
        assert ("不得改问题类型" in kwargs["system_prompt_extra"]) == repair
        for name in ["Bash", "Read", "Write", "WebFetch", "mcp__vococo__recall_past"]:
            decision = await kwargs["tool_guard"]({"tool_name": name}, None, None)
            assert decision["hookSpecificOutput"]["permissionDecision"] == "deny"
        yield agent.Done(agent.AgentReply(text='{"findings": []}', tool_calls=[], cost_usd=None, is_error=False))

    monkeypatch.setattr(agent, "stream_turn", fake_stream)
    rejected = [{"index": 1, "finding": _issue(), "reason": "测试补证"}] if repair else None
    assert await audit._analyze(audit._chunks(audit._documents(brain)[0]), rejected=rejected) == '{"findings": []}'
    assert len(calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("response_status,finish", [(200, "stop"), (200, "length"), (200, None),
                                                    (200, "missing"), (429, "stop")])
async def test_deepseek_audit_uses_configured_account_without_agent_or_thinking(brain, monkeypatch,
                                                                           response_status, finish):
    import aiohttp

    monkeypatch.setattr(providers, "resolve", lambda *_: ("deepseek-flash", {
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic/", "ANTHROPIC_API_KEY": "test-key"}))
    monkeypatch.setattr(audit, "_analyze_isolated", Mock(side_effect=AssertionError("不应切换请求路径")))
    request = {}

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        @property
        def status(self):
            return response_status

        def post(self, url, **kwargs):
            request.update(url=url, **kwargs)
            return self

        async def json(self):
            choice = {"message": {"content": '{"findings": []}'}}
            if finish != "missing":
                choice["finish_reason"] = finish
            return {"choices": [choice]}

    monkeypatch.setattr(aiohttp, "ClientSession", lambda **_: Session())
    chunks = [{"path": "memory/project/decision.md", "start": 2, "lines": ["当前使用方案甲。"]}]
    accepted, failures = await audit._semantic_review(chunks)
    assert accepted == []
    assert bool(failures) == (response_status != 200 or finish != "stop")
    assert request["url"] == "https://api.deepseek.com/chat/completions" and not request["allow_redirects"]
    assert request["headers"] == {"Authorization": "Bearer test-key"}
    payload = request["json"]
    assert payload["model"] == "deepseek-flash" and payload["thinking"] == {"type": "disabled"}
    assert payload["response_format"] == {"type": "json_object"} and "tools" not in payload
    assert [message["role"] for message in payload["messages"]] == ["system", "user"]
    assert "当前使用方案甲。" in payload["messages"][1]["content"]


@pytest.mark.parametrize("model,url,key", [
    ("deepseek-flash", "https://other.example/anthropic", "key"),
    ("deepseek-flash", "https://api.deepseek.com/anthropic", ""),
    ("other-model", "https://api.deepseek.com/anthropic", "key"),
])
def test_deepseek_audit_never_redirects_other_configured_accounts(monkeypatch, model, url, key):
    monkeypatch.setattr(providers, "resolve", lambda *_: (model, {
        "ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": key}))
    assert audit._deepseek_route() is None


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [TimeoutError(), ValueError("模型没有有效原文依据")])
async def test_failed_audit_notifies_without_advancing_or_reading_history(brain, monkeypatch, failure):
    monkeypatch.setattr(config, "REFLECT_TARGET", "web:main")
    monkeypatch.setattr(session_store, "load_recent", Mock(side_effect=AssertionError("禁止读取聊天")))
    notices = []

    async def analyze(_chunks):
        raise failure

    async def push(platform, target, text):
        notices.append(text)

    monkeypatch.setattr(audit, "_analyze", analyze)
    await scheduler._reflect(push)
    assert len(notices) == 1 and "部分完成" in notices[0]
    state = json.loads((config.DATA_DIR / "memory-audit.json").read_text())
    assert state["covered"] == 0 and state["after"] == [] and state["incomplete"]


@pytest.mark.anyio
async def test_clean_audit_is_silent_but_records_coverage(brain, monkeypatch):
    monkeypatch.setattr(config, "REFLECT_TARGET", "web:main")

    async def analyze(_chunks):
        return '{"findings": []}'

    async def push(*_args):
        raise AssertionError("无问题不应打扰")

    monkeypatch.setattr(audit, "_analyze", analyze)
    await scheduler._reflect(push)
    assert json.loads((config.DATA_DIR / "memory-audit.json").read_text())["covered"] == 3


def test_invalid_state_fails_explicitly(brain):
    config.DATA_DIR.mkdir()
    (config.DATA_DIR / "memory-audit.json").write_text('{"version": 1, "after": "bad"}')
    with pytest.raises(ValueError, match="游标"):
        audit._load_state()


def test_reading_redacts_known_secret_shapes(brain):
    secret = "sk-ant-api03-" + "a" * 60
    (brain / "memory/project/decision.md").write_text(secret)
    assert secret not in audit._documents(brain)[0]["memory/project/decision.md"]


def test_rotation_does_not_lose_prefix_sibling_files(monkeypatch):
    monkeypatch.setattr(audit, "_BODY_CHARS", 12)
    chunks = [{"path": "memory/a/x.md", "start": n, "lines": ["123456"]} for n in range(1, 5)]
    chunks += [{"path": "memory/a.md", "start": 1, "lines": ["尾部"]}]
    after, visited = [], set()
    for _ in range(12):
        selected = audit._batch(chunks, after)
        visited.update((item["path"], item["start"]) for item in selected)
        after = [selected[-1]["path"], selected[-1]["start"]]
    assert visited == {(item["path"], item["start"]) for item in chunks}


@pytest.mark.anyio
async def test_overflow_findings_stay_pending_until_actually_shown(brain, monkeypatch):
    (brain / "MEMORY.md").write_text("# 索引\n" + "\n".join(f"→ memory/absent{i}.md" for i in range(8)))
    runs = []

    async def analyze(_chunks):
        runs.append(1)
        return json.dumps({"findings": [_issue()] if len(runs) == 1 else []}, ensure_ascii=False)

    monkeypatch.setattr(audit, "_analyze", analyze)
    first = await audit.review()
    assert "另 1 项" in first.text
    assert len(first.state["reported"]) == 8
    assert len(first.state["pending"]) == 1
    audit.save_result(first)
    second = await audit.review()
    assert "当前方案缺少适用日期" in second.text
    assert second.state["pending"] == {}
    assert len(second.state["reported"]) == 9


def test_link_fingerprints_include_target_and_normalize_evidence_order():
    index = "[A](memory/a.md) [B](memory/b.md)"
    first = audit._structure({"MEMORY.md": index, "memory/b.md": "B"})[0]
    second = audit._structure({"MEMORY.md": index, "memory/a.md": "A"})[0]
    assert audit._issue_key(first) != audit._issue_key(second)
    item = _issue()
    item["evidence"].append({"path": "memory/other.md", "line": 1, "quote": "另一原文"})
    original = audit._issue_key(item)
    item["evidence"].reverse()
    assert audit._issue_key(item) == original


def test_redaction_preserves_original_line_numbers_and_raw_duplicate_check(brain):
    first = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n结论在原文第四行。\n"
    second = first.replace("AAAA", "BBBB")
    (brain / "memory/project/decision.md").write_text(first)
    (brain / "memory/project/other.md").write_text(second)
    documents, fingerprints = audit._documents(brain)
    assert documents["memory/project/decision.md"].splitlines()[3] == "结论在原文第四行。"
    assert "AAAA" not in documents["memory/project/decision.md"]
    assert documents["memory/project/decision.md"] == documents["memory/project/other.md"]
    assert not any(item["kind"] == "重复" for item in audit._structure(documents, fingerprints))


def test_encoded_markdown_links_are_valid():
    documents = {"MEMORY.md": "[空格](memory/my%20note.md)\n[中文](memory/%E4%B8%AD%E6%96%87.md)",
                 "memory/my note.md": "正文甲", "memory/中文.md": "正文乙"}
    assert audit._structure(documents) == []


@pytest.mark.anyio
async def test_state_save_failure_is_reported_even_when_review_is_clean(brain, monkeypatch):
    monkeypatch.setattr(config, "REFLECT_TARGET", "web:main")
    notices = []

    async def analyze(_chunks):
        return '{"findings": []}'

    async def push(_platform, _target, text):
        notices.append(text)

    monkeypatch.setattr(audit, "_analyze", analyze)
    monkeypatch.setattr(audit, "save_result", Mock(side_effect=OSError("磁盘已满")))
    await scheduler._reflect(push)
    assert len(notices) == 1 and "状态保存失败" in notices[0]
    assert not (config.DATA_DIR / "memory-audit.json").exists()


def test_resolved_link_does_not_survive_in_pending_queue():
    issue = audit._structure({"MEMORY.md": "[A](memory/a.md)"})[0]
    key = audit._issue_key(issue)
    state = {"pending": {key: {"issue": issue, "sources": {"MEMORY.md": "same"}}}}
    assert audit._pending_issues([], state, {"MEMORY.md": "same", "memory/a.md": "new"}) == {}


@pytest.mark.anyio
async def test_bad_candidate_keeps_valid_results_and_retries_only_evidence(brain, monkeypatch):
    (brain / "MEMORY.md").write_text("# 索引\n→ memory/absent.md\n")
    before = {str(path): path.read_bytes() for path in brain.rglob("*.md")}
    bad = {**_issue(), "kind": "冲突", "summary": "未经证实的冲突"}
    calls = []

    async def analyze(chunks, *, rejected=None):
        calls.append(rejected)
        if rejected is not None:
            assert [item["finding"] for item in rejected] == [bad]
            return '{"repairs": {}}'
        return json.dumps({"findings": [_issue(), bad]}, ensure_ascii=False)

    monkeypatch.setattr(audit, "_analyze", analyze)
    first = await audit.review()
    assert len(calls) == 2
    assert "部分完成" in first.text and "两处依据" in first.text
    assert "当前方案缺少适用日期" in first.text and "memory/absent.md" in first.text
    assert "未经证实的冲突" not in first.text
    assert first.state["covered"] == 0 and first.state["after"] == []
    assert first.state["incomplete"] and len(first.state["reported"]) == 2
    audit.save_result(first)
    second = await audit.review()
    assert second.text == "" and second.state["incomplete"]
    assert {str(path): path.read_bytes() for path in brain.rglob("*.md")} == before


@pytest.mark.anyio
async def test_repaired_conflict_completes_batch_and_keeps_original_claim(brain, monkeypatch):
    (brain / "memory/project/other.md").write_text("当前使用方案乙。\n")
    bad = {**_issue(), "kind": "冲突"}
    evidence = bad["evidence"] + [{"path": "memory/project/other.md", "line": 1, "quote": "当前使用方案乙。"}]
    calls = []

    async def analyze(_chunks, *, rejected=None):
        calls.append(rejected)
        if rejected is None:
            return json.dumps({"findings": [_issue(), bad]}, ensure_ascii=False)
        return json.dumps({"repairs": {"2": evidence}}, ensure_ascii=False)

    monkeypatch.setattr(audit, "_analyze", analyze)
    result = await audit.review()
    assert len(calls) == 2 and calls[1][0]["index"] == 2
    assert result.state["incomplete"] == []
    assert result.state["covered"] == result.state["segments"] and result.state["after"]
    assert "部分完成" not in result.text
    conflict = next(item for item in result.state["findings"] if item["kind"] == "冲突")
    assert conflict == {**bad, "evidence": evidence}


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("供应商不可用"), "不是JSON", '{"findings": []}'])
async def test_repair_failure_preserves_first_pass_results(brain, monkeypatch, failure):
    calls = []

    async def analyze(_chunks, *, rejected=None):
        calls.append(rejected)
        if rejected is None:
            return json.dumps({"findings": [_issue(), {**_issue(), "kind": "重复"}]}, ensure_ascii=False)
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(audit, "_analyze", analyze)
    result = await audit.review()
    assert len(calls) == 2 and result.state["incomplete"]
    assert result.state["findings"] == [_issue()]
    assert "补证重试失败" in result.text and "当前方案缺少适用日期" in result.text
    assert result.state["covered"] == 0 and result.state["after"] == []


@pytest.mark.parametrize("case", ["missing", "same_position", "wrong_quote", "downgrade", "unknown_index"])
def test_bad_repairs_cannot_bypass_evidence_rules(brain, case):
    chunks = audit._chunks(audit._documents(brain)[0])
    bad = {**_issue(), "kind": "冲突"}
    _, rejected = audit._parse(json.dumps({"findings": [bad]}, ensure_ascii=False), chunks)
    repairs = {"1": bad["evidence"]}
    if case == "missing":
        repairs = {}
    elif case == "same_position":
        repairs["1"] = bad["evidence"] * 2
    elif case == "wrong_quote":
        repairs["1"] += [{"path": "memory/project/decision.md", "line": 1, "quote": "编造的原文"}]
    elif case == "downgrade":
        repairs["1"] = {**bad, "kind": "过时待核实"}
    else:
        repairs = {"999": bad["evidence"]}
    accepted, remaining = audit._parse_repairs(json.dumps({"repairs": repairs}, ensure_ascii=False), rejected, chunks)
    assert accepted == [] and len(remaining) == 1
    assert remaining[0]["finding"]["kind"] == "冲突"


@pytest.mark.anyio
async def test_partial_repairs_keep_fixed_items_and_report_remaining_indices(brain, monkeypatch):
    (brain / "memory/project/other.md").write_text("当前使用方案乙。\n")
    bad = {**_issue(), "kind": "冲突"}
    evidence = bad["evidence"] + [{"path": "memory/project/other.md", "line": 1, "quote": "当前使用方案乙。"}]

    async def analyze(_chunks, *, rejected=None):
        if rejected is None:
            return json.dumps({"findings": [bad, {**_issue(), "kind": "重复"}]}, ensure_ascii=False)
        assert len(rejected) == 2
        return json.dumps({"repairs": {"1": evidence}}, ensure_ascii=False)

    monkeypatch.setattr(audit, "_analyze", analyze)
    result = await audit.review()
    assert len(result.state["findings"]) == 1 and result.state["findings"][0]["kind"] == "冲突"
    assert len(result.state["incomplete"]) == 1 and "第 2 项" in result.text
    assert result.state["covered"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("response", ["不是JSON", "[]", "{}", '{"findings": null}'])
async def test_malformed_first_response_preserves_structure_checks(brain, monkeypatch, response):
    (brain / "MEMORY.md").write_text("# 索引\n→ memory/absent.md\n")

    async def analyze(_chunks):
        return response

    monkeypatch.setattr(audit, "_analyze", analyze)
    result = await audit.review()
    assert "memory/absent.md" in result.text and "语义审计失败" in result.text
    assert result.state["covered"] == 0 and result.state["after"] == []


@pytest.mark.anyio
async def test_partial_audit_keeps_existing_cursor_and_can_recover(brain, monkeypatch):
    monkeypatch.setattr(audit, "_BODY_CHARS", 1)
    runs = []

    async def analyze(chunks, *, rejected=None):
        if rejected is not None:
            return '{"repairs": {}}'
        runs.append(chunks)
        if len(runs) == 2:
            return json.dumps({"findings": [{**_issue(), "kind": "冲突"}]}, ensure_ascii=False)
        return '{"findings": []}'

    monkeypatch.setattr(audit, "_analyze", analyze)
    first = await audit.review()
    audit.save_result(first)
    partial = await audit.review()
    assert partial.state["after"] == first.state["after"]
    assert partial.state["reviewed"] == first.state["reviewed"] and partial.state["covered"] == 1
    audit.save_result(partial)
    recovered = await audit.review()
    assert runs[1] == runs[2]
    assert recovered.state["incomplete"] == [] and recovered.state["covered"] == 2
    assert recovered.state["after"] != partial.state["after"]


@pytest.mark.anyio
async def test_scheduler_saves_partial_results_without_history_input(brain, monkeypatch):
    monkeypatch.setattr(config, "REFLECT_TARGET", "web:main")
    monkeypatch.setattr(session_store, "load_recent", Mock(side_effect=AssertionError("禁止读取聊天")))
    notices = []

    async def analyze(_chunks, *, rejected=None):
        if rejected is None:
            return json.dumps({"findings": [_issue(), {**_issue(), "kind": "冲突"}]}, ensure_ascii=False)
        return '{"repairs": {}}'

    async def push(_platform, _target, text):
        notices.append(text)

    monkeypatch.setattr(audit, "_analyze", analyze)
    await scheduler._reflect(push)
    state = json.loads((config.DATA_DIR / "memory-audit.json").read_text())
    assert len(notices) == 1 and "部分完成" in notices[0] and "当前方案缺少适用日期" in notices[0]
    assert state["incomplete"] and state["findings"] == [_issue()] and state["covered"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("changed", [False, True])
async def test_repeat_failure_keeps_unchanged_successful_coverage(brain, monkeypatch, changed):
    responses = iter(['{"findings": []}', '不是JSON'])

    async def analyze(_chunks):
        return next(responses)

    monkeypatch.setattr(audit, "_analyze", analyze)
    first = await audit.review()
    audit.save_result(first)
    if changed:
        (brain / "memory/project/decision.md").write_text("当前使用方案乙。\n")
    partial = await audit.review()
    assert bool(partial.state["incomplete"]) is changed
    assert partial.state["after"] == first.state["after"]
    assert partial.state["covered"] == first.state["covered"] - int(changed)
    if not changed:
        assert partial.state["reviewed"] == first.state["reviewed"]
        assert next(responses) == '不是JSON'


@pytest.mark.anyio
async def test_repair_timeout_waits_for_cleanup_and_keeps_valid_results(brain, monkeypatch):
    fail_after = anyio.fail_after
    limits, cleaned = [], []

    def short_deadline(seconds, *args, **kwargs):
        limits.append(seconds)
        return fail_after(0.01 if seconds == 90 else seconds, *args, **kwargs)

    async def analyze(_chunks, *, rejected=None):
        if rejected is None:
            return json.dumps({"findings": [_issue(), {**_issue(), "kind": "冲突"}]}, ensure_ascii=False)
        try:
            await anyio.sleep_forever()
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.sleep(0.02)
                cleaned.append(True)

    monkeypatch.setattr(anyio, "fail_after", short_deadline)
    monkeypatch.setattr(audit, "_analyze", analyze)
    result = await audit.review()
    assert limits == [30, 180, 90] and cleaned == [True]
    assert result.state["findings"] == [_issue()] and result.state["incomplete"]
    assert "TimeoutError" in result.text and result.state["covered"] == 0


@pytest.mark.anyio
async def test_source_read_failure_still_notifies_without_saving_progress(brain, monkeypatch):
    (brain / "MEMORY.md").unlink()
    monkeypatch.setattr(config, "REFLECT_TARGET", "web:main")
    monkeypatch.setattr(audit, "_analyze", Mock(side_effect=AssertionError("读失败不能调用模型")))
    notices = []

    async def push(_platform, _target, text):
        notices.append(text)

    await scheduler._reflect(push)
    assert len(notices) == 1 and "未完成" in notices[0]
    assert not (config.DATA_DIR / "memory-audit.json").exists()


@pytest.mark.anyio
async def test_safe_link_repair_writes_backup_preserves_bytes_and_reports_once(brain, monkeypatch):
    archive = brain / "memory/project/archive"
    archive.mkdir()
    (archive / "story.md").write_text("# 历史\n")
    index = archive / "INDEX.md"
    before = "# 归档\r\n→ archive/story.md — 保留中文摘要\r\n".encode()
    after = before.replace(b"archive/story.md", b"story.md")
    index.write_bytes(before)
    index.chmod(0o640)

    async def analyze(_chunks):
        assert index.read_bytes() == after
        return '{"findings": []}'

    monkeypatch.setattr(audit, "_analyze", analyze)
    report = await audit.review()
    backup = config.DATA_DIR / "memory-audit-backups" / report.state["repairs"][0]["backup"]
    assert backup.read_bytes() == before
    assert backup.stat().st_mode & 0o777 == 0o600
    assert index.stat().st_mode & 0o777 == 0o640
    assert "自动修复 1 处" in report.text and "待确认 0 项" in report.text
    audit.save_result(report)
    again = await audit.review()
    assert again.text == "" and again.state["repairs"] == []


@pytest.mark.parametrize("case", ["duplicate-name", "valid", "concurrent", "code", "comment", "hardlink"])
def test_link_repair_refuses_ambiguous_or_unsafe_source(brain, case):
    project = brain / "memory/project"
    index = project / "INDEX.md"
    source = "→ project/decision.md — 摘要\n"
    if case == "duplicate-name":
        (brain / "memory/decision.md").write_text("重复名字")
    if case == "valid":
        (project / "project").mkdir()
        (project / "project/decision.md").write_text("已存在的合法目标")
    if case in {"code", "comment"}:
        start, end = ("```md", "```") if case == "code" else ("<!--", "-->")
        source = start + "\n" + source + end + "\n"
    index.write_text(source)
    if case == "hardlink":
        (project / "copy.md").hardlink_to(index)
    docs, hashes = audit._documents(brain)
    if case == "concurrent":
        source += "# 用户刚写的内容\n"
        index.write_text(source)
    fixes, errors = audit_fix.repair_indexes(brain, docs, hashes, config.DATA_DIR / "memory-audit-backups")
    assert not fixes and index.read_text() == source
    assert bool(errors) == (case in {"concurrent", "hardlink"})


@pytest.mark.anyio
async def test_retry_does_not_block_later_body_and_recovers_in_single_report(brain, monkeypatch):
    monkeypatch.setattr(audit, "_BODY_CHARS", 1)
    attempts = []

    async def analyze(context):
        attempts.append(context[0]["path"])
        if attempts[-1] == "MEMORY.md" and attempts.count("MEMORY.md") < 3:
            raise TimeoutError
        return '{"findings": []}'

    monkeypatch.setattr(audit, "_analyze", analyze)
    reports = []
    for _ in range(5):
        result = await audit.review()
        reports.append(result.text)
        audit.save_result(result)
    assert attempts[:3] == ["MEMORY.md", "MEMORY.md", "memory/project/INDEX.md"]
    assert "TimeoutError" in reports[0] and reports[1] == ""
    assert all("恢复" not in report for report in reports[1:3])
    assert "恢复" in reports[3] and "待重试 0 段" in reports[3]
    assert result.state["covered"] == result.state["segments"] and not result.state["failed_chunks"]


def test_new_script_task_replaces_builtin_even_if_paused_or_deleted(isolated, monkeypatch):
    monkeypatch.setattr(scheduler, "load_jobs", lambda **_: [{"enabled": False, "mode": "script",
                       "command": "/path/python -m vococo.memory.audit_cli"}])
    config.DATA_DIR.mkdir(exist_ok=True)
    assert scheduler._reflect_migrated()
    monkeypatch.setattr(scheduler, "load_jobs", lambda **_: [])
    assert scheduler._reflect_migrated()


def test_audit_cli_keeps_title_and_is_silent_when_clean(brain, monkeypatch, capsys):
    async def analyze(_chunks):
        print("内部模型诊断")
        return '{"findings": []}'

    monkeypatch.setattr(audit, "_analyze", analyze)
    assert audit_cli.main() == 0
    assert capsys.readouterr().out == "##CRON_SIGNAL:0##\n"
    (brain / "MEMORY.md").write_text("→ memory/missing.md\n")
    assert audit_cli.main() == 0
    out = capsys.readouterr().out
    assert out.count(audit.REPORT_TITLE) == 1 and "待确认 1 项" in out


def test_repair_clock_prioritizes_changed_and_new_chunks(monkeypatch):
    monkeypatch.setattr(audit, "_BODY_CHARS", 1)
    chunks = audit._chunks({"a.md": "未检查", "z.md": "最新文件"})
    old = {"known_chunks": {"a.md:1": audit._digest(chunks[0])}}
    assert audit._select(chunks, old) == [chunks[1]]
    assert audit._select(chunks, {**old, "round": 1}) == [chunks[0]]


def test_archive_duplicates_are_not_reported_as_active_conflicts():
    paths = {"memory/archive/a.md": "归档", "memory/archive/b.md": "归档"}
    assert audit._structure(paths) == []
    assert len(audit._structure({**paths, "memory/x.md": "归档"})) == 1


def test_atomic_repair_preserves_an_edit_just_before_swap(brain, monkeypatch):
    index = brain / "memory/project/INDEX.md"
    before = "→ project/decision.md\n"
    concurrent = before + "# 新内容\n"
    index.write_text(before)
    docs, hashes = audit._documents(brain)
    swap = audit_fix._swap
    swaps = []

    def interleave(left, right):
        if not swaps:
            other = index.with_name("incoming")
            other.write_text(concurrent)
            other.replace(index)
        swaps.append(right)
        swap(left, right)

    monkeypatch.setattr(audit_fix, "_swap", interleave)
    backup_dir = config.DATA_DIR / "memory-audit-backups"
    repairs, errors = audit_fix.repair_indexes(brain, docs, hashes, backup_dir)
    assert not repairs and "并发保存" in errors[0] and len(swaps) == 2
    assert index.read_text() == concurrent
    assert any(file.read_text() == concurrent for file in backup_dir.iterdir())


@pytest.mark.anyio
async def test_unacknowledged_report_is_replayed_without_rescanning(brain, monkeypatch):
    (brain / "MEMORY.md").write_text("→ memory/no.md\n")
    scans = []

    async def analyze(context):
        scans.append(context)
        return '{"findings": []}'

    monkeypatch.setattr(audit, "_analyze", analyze)
    first = await audit.stage_report()
    assert await audit.stage_report() == first and len(scans) == 1
    job = {"mode": "script", "command": "/python -m vococo.memory.audit_cli"}
    text = f"{audit.REPORT_TITLE}\n\n{first['text']}"
    assert scheduler._memory_audit_report_id(job, text) == first["id"]
    audit.acknowledge_report(first["id"])
    assert await audit.stage_report() == {} and len(scans) == 1


def test_retry_queue_supports_periodic_unchanged_recheck(monkeypatch):
    monkeypatch.setattr(audit, "_BODY_CHARS", 1)
    chunks = audit._chunks({"a.md": "时效性结论", "b.md": "另一条"})
    state = {"round": 8, "reviewed": {audit._chunk_key(chunk): audit._digest(chunk) for chunk in chunks}}
    selected = audit._select(chunks, state)
    assert selected == [chunks[0]]
    updated = audit._progress(chunks, selected, state, [])
    assert audit._select(chunks, {**updated, "round": 16}) == [chunks[1]]


def test_memory_root_link_is_not_rewritten_as_a_relative_path():
    raw = b"\xe2\x86\x92 project/memory/note.md\n"
    source = "memory/project/INDEX.md"
    assert audit_fix._rewrite(raw, source, {source, "memory/project/memory/note.md"}) == (raw, [])
