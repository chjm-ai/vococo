"""统一对话入口的静态契约测试。"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


STATIC_INDEX = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/index.html"
STATIC_STYLES = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/styles.css"
STATIC_WORKBENCH = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/workbench.js"
STATIC_SW = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/sw.js"
STATIC_AGENTS = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/agents.js"
STATIC_SIDEBAR = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/sidebar.js"
STATIC_APP_CORE = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/app-core.js"
WORKTREE = Path(__file__).parents[1] / "vococo/core/worktree.py"
GATEWAY_RUN = Path(__file__).parents[1] / "vococo/gateway/run.py"


def _shell() -> str:
    """2026-08-14 前端模块化后,index.html 只是骨架(状态/顶栏/导航/启动),
    功能代码在按序加载的 7 个 JS 里;契约断言面向「页面实际加载的全部脚本」。"""
    parts = [STATIC_INDEX.read_text(encoding="utf-8")]
    for name in ("app-core", "markdown", "sidebar", "settings", "stream", "composer", "voice"):
        parts.append((STATIC_INDEX.parent / f"{name}.js").read_text(encoding="utf-8"))
    return "\n".join(parts)


def test_call_text_reuses_shared_composer_messages_and_gateway():
    html = _shell()

    assert 'const sharedComposer = $("#composer");' in html
    assert 'const sharedMessages = $("#messages");' in html
    assert 'mountSharedComposer(true);' in html
    assert 'await openConv(chat.conv, true, true);' in html
    assert 'window.sendCallText' not in html
    assert 'await api("/send",' in html
    assert 'fetch("/voice/send?conv=" + encodeURIComponent(S.conv)' in html


def test_sidebar_has_one_unified_conversation_entry():
    html = _shell()

    assert 'const mainConv=S.convs.find(c=>c.conv==="main");' not in html
    assert 'mainCt.textContent="聊天模式"' in html
    assert 'if(!S.voiceSidebarLoaded) return skelRow("voicemain");' not in html
    assert "if(!vs || !vs.main) return null;" not in html
    assert 'mainRow.onclick=()=>{ openCallView(); };' in html
    assert 'mainRow.onclick=()=>{ openCallView({fresh:true}); };' not in html
    assert '<span class="title" id="callChatTitle">新聊天</span>' in html
    assert '<div class="ct">新任务</div>' in html
    assert 'mainCt.textContent="主会话"' not in html


def test_call_view_uses_exclusive_voice_or_text_panels():
    html = _shell()
    styles = STATIC_STYLES.read_text(encoding="utf-8")

    assert 'id="voiceModeTab"' in html
    assert 'id="textModeTab"' in html
    assert 'setCallInputMode("voice")' in html
    assert 'setCallInputMode("text")' in html
    assert 'mountSharedComposer(true);\n    setCallInputMode("text");' in html
    assert html.index('mountSharedComposer(false);') < html.index('if($("#callView").hidden) return;')
    assert "#callModeTabs" in styles
    assert "#callVoicePanel[hidden],#callTextPanel[hidden]" in styles


def test_voice_turns_are_aborted_and_cancelled_when_call_ends():
    html = _shell()

    assert "let activeVoiceTurn = null;" in html
    assert "function cancelActiveVoiceTurn(reason){" in html
    assert '"X-Voice-Turn-Id": turn.id' in html
    assert "signal: turn.controller.signal" in html
    assert 'cancelActiveVoiceTurn("hangup");' in html
    assert 'cancelActiveVoiceTurn("manual");' in html
    assert "!isActiveVoiceTurn(turn)" in html


def test_closing_call_view_restores_previously_open_conversation():
    html = _shell()

    assert 'callReturnConv: "main"' in html
    assert 'S.callReturnConv = S.conv || "main";' in html
    assert "S.conv = S.callReturnConv;" in html


def test_switching_views_preserves_composer_draft_and_uploading_attachment():
    html = _shell()

    open_view = html[html.index("window.openCallView = async function(options={})") : html.index("window.closeCallView = function(switching=false)")]
    close_view = html[html.index("window.closeCallView = function(switching=false)") : html.index("// 任务状态条")]

    assert 'await openConv(chat.conv, true, true);' in open_view
    switch = html[html.index('async function openConv(conv,'):]
    assert 'saveComposerState(S.conv);' in switch
    assert 'restoreComposerState(conv);' in switch
    assert 'saveComposerState(S.conv);' in close_view
    assert 'restoreComposerState(S.conv);' in close_view


def test_switching_main_view_refreshes_draft_project_selector():
    html = _shell()

    call_view = html[html.index("window.openCallView = async function(options={})") : html.index("window.closeCallView = function(switching=false)")]
    close_view = html[html.index("window.closeCallView = function(switching=false)") : html.index("// 任务状态条")]

    assert 'await api("/chats/open"' in call_view
    assert 'agent_id:agentId,new:!!options.fresh,conv:options.conv' in call_view
    assert 'if(revision!==chatOpenRevision || voiceBusy()) return;' in call_view
    assert 'await openConv(chat.conv, true, true);' in call_view
    assert 'S.conv = "voice-chat:main";' not in call_view
    assert "S.conv = S.callReturnConv;" in close_view
    assert "renderProjSelChip();" in close_view


def test_task_status_map_is_shared_with_sidebar_helpers():
    html = _shell()

    assert html.index("const barTasks = new Map();") < html.index("// ── 通话视图:")
    assert "function scheduleDoneHide(){" in html
    assert "const soonest = [...barTasks.values()]" in html
    assert "window.refreshTaskBar = renderTaskBar;" in html
    assert "window.refreshTaskBar?.()" in html


def test_workbench_cancel_holds_before_hiding():
    js = STATIC_WORKBENCH.read_text(encoding="utf-8")

    assert "const WB_TERMINAL_HOLD = new Map();" in js
    cancel_fn = js[js.index("function workbenchBatchCancel(ids){") : js.index("function workbenchBatchSchedule(ids, schedule){")]
    assert "workbenchSwapTask(id)" in cancel_fn
    assert "workbenchHoldTerminalTask(id)" in cancel_fn


def test_service_worker_cache_version_changes_with_shell_contract():
    sw = STATIC_SW.read_text(encoding="utf-8")

    version = re.search(r'const SHELL_CACHE = "vococo-shell-v(\d+)";', sw)
    assert version and int(version.group(1)) >= 10


def _run_reset_label(tz: str, now: str, targets: list[str]) -> list[str]:
    """用 Node 执行页面里的真实函数，不在 Python 里复制一份日期算法。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行前端日期格式化函数")
    html = STATIC_INDEX.read_text(encoding="utf-8")
    source = html[
        html.index("function quotaRingLimit(data){") : html.index("function findRowEls(id){")
    ]
    script = f"""
eval({json.dumps(source)});
const now = new Date({json.dumps(now)}).getTime();
const targets = {json.dumps(targets)};
const labels = targets.map(value => resetLabel({{limits:{{five_hour:{{resets_at:value}}}}}}, now));
process.stdout.write(JSON.stringify(labels));
"""
    env = os.environ.copy()
    env["TZ"] = tz
    result = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True, env=env)
    return json.loads(result.stdout)


def test_model_quota_reset_time_precedes_ring_and_includes_date():
    """模型面板标题先显示带日期的重置时间，再显示额度圆环。"""
    html = STATIC_INDEX.read_text(encoding="utf-8")
    meta = html[html.index('const meta = showMeta') : html.index('html += \'<div class="mgrouplabel"')]

    assert meta.index('class="mreset"') < meta.index('ringSvg(gkey)')
    assert "startQuotaResetClock();" in html


def test_model_quota_reset_label_formats_relative_and_calendar_dates():
    assert _run_reset_label(
        "Asia/Shanghai",
        "2026-09-18T12:00:00+08:00",
        [
            "2026-09-18T18:33:00+08:00",
            "2026-09-19T18:33:00+08:00",
            "2026-09-21T18:33:00+08:00",
        ],
    ) == ["今天 18:33 重置", "明天 18:33 重置", "09/21 18:33 重置"]


def test_model_quota_reset_clock_refreshes_visible_dom_from_cached_data():
    """共用时钟更新重置文案，并及时刷新跨过重置点的 AGY 窗口。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行模型面板计时器")
    html = STATIC_INDEX.read_text(encoding="utf-8")
    source = html[
        html.index("function quotaRingLimit(data){") : html.index("function fmtUSD(n){")
    ]
    script = f"""
const assert = require('node:assert/strict');
let resetNode = {{dataset:{{m:'codex'}}, textContent:''}};
let agyRing, renderedAt, timer;
let pop = {{hidden:false, querySelector:()=>agyRing, querySelectorAll(selector){{
  return selector === '.mreset' ? [resetNode] : [];
}}}};
function $(selector){{ if(selector === '#modelPop') return pop; throw new Error(selector); }}
function applyUsageRow(id){{ assert.equal(id, 'agy-native'); renderedAt=Date.now(); }}
var quotaResetClock = 0;
var quotaGroupData = {{codex:{{limits:{{five_hour:{{resets_at:'2026-09-19T18:33:00+08:00'}}}}}}}};
let now = new Date('2026-09-18T12:00:00+08:00').getTime();
Date.now = () => now;
global.clearTimeout = () => {{}};
global.setTimeout = (callback, delay) => {{ timer={{callback, delay}}; return 7; }};
eval({json.dumps(source)});
startQuotaResetClock();
assert.equal(timer.delay,60000);
timer.callback();
assert.equal(resetNode.textContent,'明天 18:33 重置');
agyRing = {{}};
quotaGroupData['agy-native'] = {{groups:[{{limits:[{{resets_at:now/1000+1}}]}}]}};
startQuotaResetClock();
assert.equal(timer.delay,1000);
now+=1000;
timer.callback();
assert.equal(renderedAt,now);
assert.equal(timer.delay,60000);
process.stdout.write(resetNode.textContent);
"""
    env = os.environ.copy()
    env["TZ"] = "Asia/Shanghai"
    result = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True, env=env)

    assert result.stdout == "明天 18:33 重置"


def test_model_quota_reset_label_handles_dst_midnight_boundaries():
    # 2026-03-08 凌晨进入夏令时：当天午夜到次日午夜只有 23 小时。
    assert _run_reset_label(
        "America/New_York",
        "2026-03-08T12:00:00-04:00",
        ["2026-03-09T18:33:00-04:00"],
    ) == ["明天 18:33 重置"]
    # 2026-11-01 凌晨退出夏令时：当天午夜到次日午夜共有 25 小时。
    assert _run_reset_label(
        "America/New_York",
        "2026-11-01T12:00:00-05:00",
        ["2026-11-02T18:33:00-05:00"],
    ) == ["明天 18:33 重置"]


def test_startup_worktree_cleanup_is_bounded():
    assert "_GIT_TIMEOUT_SEC = 8" in WORKTREE.read_text(encoding="utf-8")
    assert "await asyncio.wait_for(worktree.prune_orphans(), timeout=15)" in GATEWAY_RUN.read_text(
        encoding="utf-8"
    )


def test_search_opened_archived_conversation_keeps_title_and_menu_state():
    """搜索结果不在当前侧栏筛选内时，仍要给详情标题和菜单提供会话对象。"""
    html = _shell()

    assert "searchConvs: []" in html
    assert "async function openSearchResult(r, q){" in html
    assert "S.searchConvs.push({" in html
    assert "openSearchResult(r, q);" in html
    assert "S.searchConvs" in html.split("function convLookupLists(){", 1)[1].split("}", 1)[0]
    assert "? S.searchConvs" in html
    assert "const activeConv=findConv(S.conv);" in html
    assert "syncMoreHeader();   // 搜索先打开任务、列表后到时,收起普通会话的旧菜单" in html


def test_unarchive_search_result_refreshes_active_sidebar():
    """历史搜索打开的归档会话取消归档后，应重拉当前筛选的侧栏列表。"""
    html = _shell()
    archive_fn = html[html.index("async function toggleArchive(conv){") : html.index("function dirtyBits(")]

    assert "if(!next) await loadConvs();" in archive_fn


def _declarations(styles: str, selector: str) -> str:
    """选择器列表里含 selector 的所有规则,把声明拼到一起(只做包含判断,不管层叠)。"""
    pattern = r"[^{}]*" + re.escape(selector) + r"[^{}]*\{([^}]*)\}"
    return ";".join(m.group(1) for m in re.finditer(pattern, styles))


def test_agent_row_working_is_avatar_bounce_and_unread_is_static_badge():
    """Agent 行(2026-09-30 主人定案):工作中 = 头像弹跳;未读 = 头像右上角红色数字角标。
    未读不能再用动效——动的东西扫一眼分不清哪行有未读。"""
    styles = STATIC_STYLES.read_text(encoding="utf-8")

    live = _declarations(styles, ':is(.projgrp.agrow,.conv)[data-state="working"] .agav')
    assert "animation:agsquash" in live and "infinite" in live
    done = _declarations(styles, ':is(.projgrp.agrow,.conv)[data-state="done"] .agav')
    assert "animation" not in done and "@keyframes agdone" not in styles

    badge = _declarations(styles, ".projgrp.agrow .agbadge")
    assert "position:absolute" in badge and "background:var(--err)" in badge
    assert "animation" not in badge
    # 角标挂在不参与动效的外层上,否则会跟着头像一起跳
    assert "position:relative" in _declarations(styles, ":is(.projgrp.agrow,.conv) .agavwrap")

    # 圆点样式只服务 .conv 行——Agent 行本身不渲染圆点
    assert ".projgrp.agrow .livedot" not in styles
    assert ".projgrp.agrow .reviewdot" not in styles


def test_cron_tab_hidden_and_recent_rows_carry_agent_avatar():
    """2026-10-03:侧栏不再出「定时」Tab(存过的选择回落 Agent);「最近」每行挂所属 Agent 头像,
    在跑时头像动效代替橙色闪点。"""
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    tabs = re.search(r"const SIDE_TABS = \[(.*?)\];", sidebar).group(1)
    assert '"cron"' not in tabs
    assert 'cron:"agents"' in STATIC_APP_CORE.read_text(encoding="utf-8")

    recent = sidebar[sidebar.index("function renderRecentTab"):sidebar.index("function buildCronGroupHeader")]
    assert "buildVoiceTaskRow(t, inCall, true)" in recent and "buildConvRow(c, inCall, true)" in recent
    assert "function convAgentAvatar" in STATIC_AGENTS.read_text(encoding="utf-8")


def test_recent_main_filter_is_persistent_and_only_visible_in_recent_tab():
    core = STATIC_APP_CORE.read_text(encoding="utf-8")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    html = STATIC_INDEX.read_text(encoding="utf-8")
    styles = STATIC_STYLES.read_text(encoding="utf-8")

    assert 'recentShowMain: localStorage.getItem("vococo_recent_show_main")==="1"' in core
    assert 'id="recentMainFilter" class="recent-main-filter" hidden' in html
    assert 'id="recentShowMain" type="checkbox"' in html
    assert '.recent-main-filter[hidden]{display:none}' in styles
    assert '$("#recentMainFilter").hidden=S.sideTab!=="recent";' in sidebar
    assert '$("#recentShowMain").checked=S.recentShowMain;' in sidebar


def test_recent_main_filter_uses_ids_before_pagination_and_toggle_restores_rows():
    """执行真实筛选/分页函数，主会话同名的子会话和语音任务不得被过滤。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行侧栏筛选函数")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    agents = STATIC_AGENTS.read_text(encoding="utf-8")
    lookup = re.search(r"function agentByMainConv\(conv\)\{[^\n]+", agents).group(0)
    source = sidebar[sidebar.index('$("#recentShowMain").onchange=') : sidebar.index("function buildCronGroupHeader")]
    script = f"""
const assert = require('node:assert/strict');
const checkbox = {{}};
const isChildTask=item=>item?.relation==='child';
const stored = {{}};
const localStorage = {{setItem:(key, value)=>stored[key]=value}};
const TAB_PAGE_SIZE = 20;
const S = {{recentShowMain:false, convFilter:'active', tabShown:{{recent:20}},
  agents:[{{main_conv:'agent:alpha'}}, {{main_conv:'agent:beta'}}],
  voiceSidebar:{{tasks:[{{conv:'task:1', title:'主会话', last_ts:500}},
    {{conv:'task:later', pinned:true, last_ts:2000}}]}},
  convs:[{{conv:'later', pinned:true, last_ts:2001}},
    {{conv:'main', title:'主会话', pinned:true, last_ts:1000}},
    {{conv:'agent:alpha', title:'Alpha', last_ts:999}},
    {{conv:'agent:beta', title:'Beta', last_ts:998}},
    {{conv:'child', title:'主会话', last_ts:997}},
    {{conv:'same-name', title:'Alpha', last_ts:996}},
    {{conv:'archived', archived:true, last_ts:995}},
    ...Array.from({{length:20}}, (_,i)=>({{conv:'child-'+i, last_ts:100-i}}))]}};
const $ = ()=>checkbox;
const el = (tag, cls)=>({{cls, append(){{}}}});
const buildConvRow = c=>({{conv:c.conv}});
const buildVoiceTaskRow = buildConvRow;
const sideTabEmpty = text=>({{text}});
let rows;
function renderConvs(){{ rows=[]; renderRecentTab({{append:r=>rows.push(r)}}, false); }}
{lookup}
{source}
renderConvs();
const ids = ()=>rows.filter(r=>r.conv).map(r=>r.conv);
assert.equal(ids().length, 20);
assert.deepEqual(ids().slice(0,3), ['child','same-name','task:1']);
assert.ok(!ids().some(id=>['main','agent:alpha','agent:beta','archived'].includes(id)));
assert.equal(ids().at(-1), 'child-16');
assert.ok(rows.at(-1).cls.includes('convmore'));
rows.at(-1).onclick();
assert.equal(ids().length, 23);
assert.ok(!ids().includes('later') && !ids().includes('task:later'));
S.convs.find(c=>c.conv==='later').pinned=false;
S.voiceSidebar.tasks.find(t=>t.conv==='task:later').pinned=false;
renderConvs();
assert.deepEqual(ids().slice(0,2), ['later','task:later']);
S.convs.find(c=>c.conv==='later').pinned=true;
S.voiceSidebar.tasks.find(t=>t.conv==='task:later').pinned=true;
checkbox.onchange({{target:{{checked:true}}}});
assert.equal(stored.vococo_recent_show_main, '1');
assert.equal(S.tabShown.recent, 20);
assert.deepEqual(ids().slice(0,5), ['main','agent:alpha','agent:beta','child','same-name']);
checkbox.onchange({{target:{{checked:false}}}});
assert.equal(stored.vococo_recent_show_main, '0');
S.convFilter='archived'; renderConvs();
assert.deepEqual(ids(), ['archived','task:1']);
S.convs=[]; S.voiceSidebar=null; renderConvs();
assert.equal(rows[0].text, '暂无最近会话');
"""
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_sidebar_task_rows_never_show_stop_button():
    """真实任务行构建函数：各状态均不显示停止入口，保留状态点、菜单与跳转。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行侧栏任务行函数")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    source = sidebar[sidebar.index("function sidebarConvLive(") : sidebar.index("function buildConvRow(")]
    script = f"""
const assert = require('node:assert/strict');
const S = {{convFilter:'active', conv:'task:1', live:{{}}, pendingReview:{{}}}};
const el = (tag, cls)=>({{tag, cls, dataset:{{}}, children:[],
  append(...items){{this.children.push(...items)}}, classList:{{add(){{}}, contains(){{return false}}}}}});
const ic = name=>name;
const fmtTime = ()=> '14:26';
const convAgentAvatar = ()=>el('span','avatar');
const bindRowSwipeActions = ()=>{{}};
let opened, menus=0;
const openConv = conv=>opened=conv;
const openConvMenu = ()=>menus++;
{source}
for(const status of ['queued','running','done','failed','cancelled',undefined]){{
  for(const withAvatar of [false,true]){{
    const row=buildVoiceTaskRow({{conv:'task:1', title:'任务', task_status:status}}, false, withAvatar);
    const children=row.children[0].children;
    assert.ok(!children.some(c=>c.cls==='cvstop'), '侧栏不应显示停止按钮：'+status);
    assert.equal(children.some(c=>c.cls==='livedot'), !withAvatar && ['queued','running'].includes(status));
    children.find(c=>c.cls==='more').onclick({{stopPropagation(){{}}}});
    row.onclick();
    assert.equal(opened,'task:1');
  }}
}}
assert.equal(menus,12);
S.convFilter='archived';
assert.equal(buildVoiceTaskRow({{conv:'task:1'}},false),null);
"""
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_agent_tab_hides_pinned_children_and_their_unread_badges():
    """稍后会话从 Agent 子列表及角标统计移除，取消后恢复。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行 Agent 筛选函数")
    source = STATIC_AGENTS.read_text(encoding="utf-8")
    convs = source[source.index("function agentConvs(") : source.index("// Agent 行的两种状态提示")]
    items = source[source.index("function agentTasks(") : source.index("function agentKey(")]
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    live = sidebar[sidebar.index("function sidebarConvLive("):sidebar.index("function buildVoiceTaskRow(")]
    chat_filter = sidebar[sidebar.index("function isChatConversation(") : sidebar.index("function isRecentMainConv(")]
    script = f"""
const assert=require('node:assert/strict');
const a={{id:'general',main_conv:'main'}};
const S={{convs:[{{conv:'main',pinned:true}},{{conv:'later',pinned:true,pending_review:true}},
  {{conv:'normal'}},{{conv:'archived',archived:true}},
  {{conv:'chat',conversation_mode:'chat',pending_review:true}},
  {{conv:'archived-chat',conversation_mode:'chat',archived:true}}],
  voiceSidebar:{{tasks:[{{conv:'task:later',pinned:true,pending_review:true}}]}},
  live:{{}},pendingReview:{{}},convFilter:'active'}};
const isChildTask=item=>item?.relation==='child';
const agentOwnsConv=(a,conv)=>conv!=='main';
const agentById=()=>a;
{chat_filter}
{live}
{convs}
{items}
assert.deepEqual(agentConvs(a).map(c=>c.conv),['normal']);
assert.deepEqual(agentOwnItems(a).map(c=>c.conv),['main','normal','archived']);
assert.equal(agentUnread(a),0);
S.convs[1].pinned=false; S.voiceSidebar.tasks[0].pinned=false;
assert.deepEqual(agentConvs(a).map(c=>c.conv),['later','normal']);
assert.equal(agentUnread(a),2);
S.convFilter='archived';
assert.deepEqual(agentConvs(a).map(c=>c.conv),['archived']);
S.convs=[]; S.voiceSidebar=null;
assert.deepEqual(agentConvs(a),[]);
assert.equal(agentUnread(a),0);
"""
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_agent_status_uses_known_rows_without_searching_the_sidebar_again():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行 Agent 状态判断")
    js = STATIC_AGENTS.read_text(encoding="utf-8")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    script = "\n".join([
        sidebar[sidebar.index("function sidebarConvLive("):sidebar.index("function buildVoiceTaskRow(")],
        js[js.index("function agentById("):js.index("// Agent 主会话在")],
        js[js.index("function agentOwnsConv("):js.index("function agentKey(")],
        js[js.index("function renderAgentsTab("):js.index("function renderAgentGroup(")],
        sidebar[sidebar.index("function convProject("):sidebar.index("// 取所有稍后处理行")],
        sidebar[sidebar.index("function convLookupLists("):sidebar.index("async function delConv(")],
        """
const assert=require('node:assert/strict');
const a={id:'a',project_hash:'abc',main_conv:'a-main'}, b={id:'general',main_conv:'main'};
const S={agents:[a,b],convs:[{conv:'session:1',agent_id:'a'}, {conv:'pabc:legacy'},
  {conv:'other',agent_id:'missing',project_hash:null},{conv:'local-draft'}],live:{},pendingReview:{},
  homeConvs:[{conv:'session:1',agent_id:'general'},{conv:'draft',project_hash:'abc'}]};
const isChatConversation=()=>false, isChildTask=()=>false, el=()=>({}), openAgentModal=()=>{};
function renderAgentGroup(box, agent){
  assert.deepEqual(agentConvs(agent).map(c=>c.conv), agent===a ? ['session:1','pabc:legacy','local-draft'] : ['other']);
  assert.equal(agentWorking(agent),agent===a && !!S.live['local-draft']);
  assert.equal(agentUnread(agent),agent===a && S.pendingReview['local-draft'] ? 1 : 0);
}
let scans=0; S.convs.find=function(fn){scans++;return Array.prototype.find.call(this,fn);};
S.live['local-draft']=[]; renderAgentsTab({append(){}},false);
delete S.live['local-draft']; S.pendingReview['local-draft']=true; renderAgentsTab({append(){}},false);
assert.ok(scans<=8); // 每次绘制每个 Agent 只有工作中、未读各一次查主会话，不逐行回查。
assert.throws(()=>withConvLookupIndex(()=>{throw Error('模拟绘制异常');}));
S.convs=[]; assert.equal(findConv('session:1').agent_id,'general');
S.convs=[{conv:'active'}]; S.homeConvs[Symbol.iterator]=()=>{throw Error('命中活跃列表不应扫描全部历史');};
withConvLookupIndex(()=>assert.equal(findConv('active'),S.convs[0]));
""",
    ])
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_task_completion_beats_inflight_sidebar_snapshot():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行状态推送")
    js = STATIC_SIDEBAR.read_text(encoding="utf-8")
    functions = js[js.index("var _voiceSidebarRequestId"):js.index("async function loadCronSidebar(")]
    script = functions + """
const assert=require('node:assert/strict');
const row={conv:'parent',task_id:'t',task_status:'running',task_updated_at:1};
const S={voiceSidebar:{tasks:[{...row}]}};
let resolve, renders=0;
const api=()=>new Promise(r=>resolve=r),scheduleConvsRender=()=>renders++,renderConvs=()=>{},
  $=()=>({style:{}}),refillCurrentMeta=()=>{};
(async()=>{
  const stale=loadVoiceSidebar();
  syncSidebarTaskStatus({id:'research',conversation_id:'parent',status:'failed',updated_at:4},false);
  assert.equal(S.voiceSidebar.tasks[0].task_status,'running');
  syncSidebarTaskStatus({id:'t',status:'done',updated_at:3},false);
  assert.equal(S.voiceSidebar.tasks[0].task_status,'done'); assert.equal(renders,1);
  resolve({json:async()=>({tasks:[{...row,title:'更新标题'}]})}); await stale;
  assert.equal(S.voiceSidebar.tasks[0].task_status,'done'); assert.equal(S.voiceSidebar.tasks[0].title,'更新标题');
  syncSidebarTaskStatus({id:'t',status:'running',updated_at:5});
  syncSidebarTaskStatus({id:'t',status:'done',updated_at:3},false);
  assert.equal(S.voiceSidebar.tasks[0].task_status,'running');
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run([node, "-e", script], check=True)


def test_agent_row_state_covers_main_children_and_tasks():
    """工作中/未读都要算上主会话 + 名下子会话(+ 归它的后台任务),同一份清单判断。"""
    js = STATIC_AGENTS.read_text(encoding="utf-8")
    items = js[js.index("function agentTasks(") : js.index("function agentWorking(")]
    assert "a.main_conv" in items and "agentOwnsConv(a, c.conv)" in items
    assert "S.voiceSidebar" in items and "agentTasks(a)" in items
    assert "t.agent_id===a.id" in items   # 后台任务按 agent_id 归属,无主才归总助理

    busy = js[js.index("const agentItemBusy=") : js.index("function agentWorking(")]
    assert "sidebarConvLive(c.conv)" in busy and '"running"' in busy
    working = js[js.index("function agentWorking(") : js.index("function agentUnread(")]
    assert "agentOwnItems(a)" in working and "agentItemBusy" in working
    assert "!t.pinned" in items   # 置顶语音任务不在展开列表里,也不能算进数字
    unread = js[js.index("function agentUnread(") : js.index("function agentKey(")]
    assert "agentOwnItems(a)" in unread and ".length" in unread
    assert "!agentItemBusy(c)" in unread   # 还在跑的那行显示闪点,不算未读
    assert "pending_review" in unread and "S.pendingReview[c.conv]" in unread
    assert "!c.archived" in unread   # 归档的不算,否则数字对不上列表

    row = js[js.index("function renderAgentGroup(") : js.index("function buildAgentMainRow(")]
    assert 'h.dataset.state="working"' in row
    assert 'el("span","agbadge")' in row and '"9+"' in row
    assert 'el("span","livedot")' not in row and 'el("span","reviewdot")' not in row


def test_agent_expanded_lists_main_conversation_first():
    """展开 Agent 后第一行保留「主会话」，点 Agent 本身也恢复同一主会话。"""
    js = STATIC_AGENTS.read_text(encoding="utf-8")
    row = js[js.index("function renderAgentGroup(") : js.index("function buildAgentMainRow(")]
    after_open = row[row.index("if(!open) return;") :]
    assert after_open.index("buildAgentMainRow(a, inCall)") < after_open.index("buildConvRow(")
    assert "h.onclick" in row and "openAgentMain(a)" in row
    assert "open=hasChildren && S.expanded.has(k)" in row
    assert '" agnone"' in row and "if(!hasChildren) return;" in row
    styles = STATIC_STYLES.read_text(encoding="utf-8")
    assert "visibility:hidden" in _declarations(styles, ".projgrp.agrow .pgcaret.agnone")

    main_row = js[js.index("function buildAgentMainRow(") : js.index("function openAgentMain(")]
    assert '"主会话"' in main_row and '"新聊天"' not in main_row and "openAgentMain(a)" in main_row
    open_main = js[js.index("function openAgentMain(") : js.index("function openAgentMain(") + 100]
    assert 'openConv(a.main_conv)' in open_main
    assert 'openCallView' not in open_main
    assert "openConvMenu" not in main_row   # 固定主会话不给归档/删除菜单
    assert 'ic("star")' not in main_row     # 主人定案:和子会话同款,不加星标

    # 默认露 5 行 = 主会话 + 4 个子会话,其余折进「展开更多」
    assert "const AGENT_CONV_SHOW_MAX = 4;" in js
    assert "rows.slice(0, AGENT_CONV_SHOW_MAX)" in row


def test_conversation_find_bar_is_wired():
    """会话内查找:标题栏按钮 + 查找条 + find.js 注册进版本化资源/路由/SW 外壳缓存。"""
    html = _shell()
    assert 'id="convFindBtn"' in html and 'id="findBar"' in html
    assert '<script src="/find.js"></script>' in html
    # 全局搜索正文命中点进来时预填同一个词定位
    assert 'openFind(q, {jump:"last", autoLoad:true})' in html
    web_py = (Path(__file__).parents[1] / "vococo/gateway/adapters/web.py").read_text(encoding="utf-8")
    assert '"find.js"' in web_py and "|find|" in web_py
    sw = STATIC_SW.read_text(encoding="utf-8")
    assert '"/find.js"' in sw
