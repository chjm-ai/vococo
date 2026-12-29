"""真实页面点击 Agent 动态,验证分页、定位和失效锚点。"""
import asyncio
import json
import shutil
from pathlib import Path

import pytest

from vococo import config
from vococo.memory import agents, session_store
from test_library_integration import running_library, _browser_environment  # noqa: F401


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_history_outline_is_scoped_and_matches_page_cursors(running_library):
    from aiohttp import ClientSession

    _, origin, *_ = running_library
    key = config.resolve_session_key("web", "outline")
    session_store.append(key, "已清空的提问", "旧回复")
    session_store.new_session(key)
    session_store.append(key, "第一条\n\n提问", "不可出现在目录的回复")
    session_store.append("web:another", "其他会话", "其他回复")
    session_store.append_external(key, "后台结果", "outline-result")
    session_store.append(key, agents.SYS_MARKER + " 定时任务", "定时回复")
    for i in range(120):
        session_store.append(key, f"问题{i}：" + "长" * 200, "答复")
    auth = {"X-Auth-Token": config.WEB_AUTH_TOKEN}
    url = origin + "/history/outline?conv=outline&before="
    async with ClientSession() as client:
        async with client.get(url + "1") as r:
            assert r.status == 401
        for bad in ("0", "bad", str(2**63)):
            async with client.get(url + bad, headers=auth) as r:
                assert r.status == 400
        async with client.get(origin + "/history?conv=outline", headers=auth) as r:
            latest = (await r.json())["turns"]
        assert len(latest) == 40
        async with client.get(url + str(latest[0]["id"]), headers=auth) as r:
            pages = (await r.json())["pages"]
        items = [item for page in pages for item in page["items"]]
        assert len(items) == 81 and items[0]["label"] == "第一条 提问"
        assert all(set(item) == {"id", "ts", "label"} and len(item["label"]) <= 160 for item in items)
        assert [i["id"] for i in items] == sorted({i["id"] for i in items})
        assert all(i["label"].startswith("问题") for i in items[1:])
        for page in pages:
            async with client.get(origin + f'/history?conv=outline&before={page["before"]}', headers=auth) as r:
                turns = (await r.json())["turns"]
            assert turns[0]["id"] == page["first"]
            assert {(i["id"], i["ts"]) for i in page["items"]} <= {(t["id"], t["ts"]) for t in turns}


@pytest.mark.anyio
@pytest.mark.parametrize("width", [390, 1280])
async def test_agent_feed_chat_anchor_in_browser(running_library, width):
    if not shutil.which("node"):
        pytest.skip("浏览器冒烟需要 Node")
    probe = await asyncio.create_subprocess_exec(
        "node", "-e", "require.resolve('playwright')", env=_browser_environment(),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    if await probe.wait() != 0:
        pytest.skip("浏览器冒烟需要已安装的 Playwright")
    _, origin, *_ = running_library
    agent = agents.get(agents.GENERAL_ID)
    task_tid = session_store.start_turn("task:anchor-background", "后台执行")
    session_store.finish_turn(task_tid, "后台完整结果" * 100, session_key="task:anchor-background")
    agents.record_run(agent["id"], {"id": "anchor-background", "name": "后台长回复"}, "success",
                      "独立摘要", to_main=False, source_turn_id=task_tid)
    tid = agents.record_run(agent["id"], {"id": "old-cron", "name": "旧日报"}, "success", "锚点结果")
    for i in range(85):
        turn = session_store.start_turn(agents.main_session_key(agent), f"问题 {i}")
        reply = "普通回复\n\n" * 8
        if i == 84:
            reply += "```mermaid\nflowchart TD\nA[开始] --> B[读取] --> C[分析] --> D[完成]\n```"
        session_store.finish_turn(turn, reply, session_key=agents.main_session_key(agent))
    process = await asyncio.create_subprocess_exec(
        "node", str(Path(__file__).with_name("chat_anchors_browser.cjs")),
        origin, config.WEB_AUTH_TOKEN, str(tid), str(task_tid), str(width), env=_browser_environment(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=90)
    assert process.returncode == 0, stderr.decode() + stdout.decode()
    assert json.loads(stdout)["ok"]
