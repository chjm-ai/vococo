import json

import pytest

from vococo.core.agent import Done
from vococo.gateway import codex_native, codex_tools
from vococo.memory import session_store


class FixtureClient:
    def __init__(self, events):
        self.events = iter(events)
        self.turn = "fixture"

    async def next_event(self):
        return next(self.events)


def _notice(method, item):
    return method, {"item": item}, None


def _probe(tool, field):
    return {"type": "mcpToolCall", "server": "codex", "tool": tool, "arguments": {},
            "result": {"content": [{"type": "text", "text": json.dumps({field: []})}], "isError": False}}


@pytest.mark.anyio
async def test_empty_builtin_resource_discovery_does_not_abort_the_turn():
    events = []
    for tool, field in (("list_mcp_resources", "resources"), ("list_mcp_resource_templates", "resourceTemplates")):
        item = _probe(tool, field)
        events.append(_notice("item/started", {**item, "result": None}))
        events.append(_notice("item/completed", item))
    events += [_notice("item/completed", {"type": "agentMessage", "text": "继续回答"}),
               ("turn/completed", {"turn": {"status": "completed"}}, None)]
    observed = [event async for event in codex_native._events(FixtureClient(events), None, codex_native.PREFIX + "gpt-6-luna")]
    assert isinstance(observed[-1], Done) and observed[-1].reply.text == "继续回答"
    assert observed[-1].reply.tool_calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("overrides", [
    {"server": "external"}, {"tool": "read_mcp_resource"}, {"arguments": {"server": "external"}},
    {"result": {"content": [{"type": "text", "text": '{"resources":[{}]}' }], "isError": False}},
    {"result": {"content": [{"type": "text", "text": '{"resources":[]}' }],
                "structuredContent": {"resources": [{"uri": "fixture"}]}, "isError": False}},
    {"type": "commandExecution"},
])
async def test_nonempty_or_unmanaged_tool_notices_are_still_blocked(overrides):
    event = _notice("item/completed", {**_probe("list_mcp_resources", "resources"), **overrides})
    with pytest.raises(codex_native.CodexError, match="未由 vococo 控制"):
        [result async for result in codex_native._events(FixtureClient([event]), None, codex_native.PREFIX + "gpt-6-luna")]


@pytest.mark.anyio
async def test_session_read_requires_explicit_current_user_reference(isolated):
    source, target = "session:" + "a" * 32, "session:" + "b" * 32
    session_store.bind_session(source, agent_id="general")
    session_store.bind_session(target, agent_id="general")
    session_store.append(source, "旧轮引用 " + target, "旧回复")
    session_store.append(target, "合成产品", "合成选品清单")
    tools = codex_tools.CodeTools(source, isolated, session_refs=codex_tools.explicit_session_refs("不要猜别的会话"))
    with pytest.raises(codex_tools.ToolDenied, match="本轮用户明确"):
        await tools.run("query_session", {"session_id": target})
    assert not codex_tools.explicit_session_refs(f"作品链接 https://example.invalid/?ref={target}")
    refs = codex_tools.explicit_session_refs(f"请看{target}的选品清单。")
    tools = codex_tools.CodeTools(source, isolated, session_refs=refs)
    ok, text = await tools.run("query_session", {"session_id": target})
    assert ok and "合成选品清单" in text and "仅供参考" in text
    assert (await tools.run("query_session", {"session_id": target.removeprefix("session:")}))[0]
    with pytest.raises(codex_tools.ToolDenied, match="本轮用户明确"):
        await tools.run("query_session", {"session_id": "session:" + "c" * 32})
