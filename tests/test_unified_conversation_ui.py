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
    assert 'api(payload.persist_queue ? "/outbox/send" : "/send",' in html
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


def test_archive_refreshes_only_own_sidebar_after_success():
    """两种归档方向和强制确认按实际来源标脏；取消、失败都不刷新。"""
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行归档与校准")
    html = _shell()
    archive = html[html.index("async function toggleArchive(conv){"):html.index("function dirtyBits(")]
    sidebar = STATIC_SIDEBAR.read_text()
    route = sidebar[sidebar.index("function refreshEventSidebar("):sidebar.index("function sidebarPageUrl(")]
    pin = sidebar[sidebar.index("async function pinConv("):sidebar.index("// 目录浏览器弹窗")]
    subprocess.run([node, "-e", archive + route + pin + """
const assert=require('node:assert/strict'), S={conv:'other',cronJobs:[]};
let row,confirm=false,choice='archive',failed=false,posts=[],reads=[];
const findConv=()=>row,renderConvs=()=>{},dirtyBits=()=>'',archConfirmChoice=async()=>choice;
const loadCronSidebar=d=>reads.push(['cron',d]),loadVoiceSidebar=d=>reads.push(['tasks',d]),loadConvs=d=>reads.push(['convs',d]);
const api=async (url,opts)=>{const body=JSON.parse(opts.body);posts.push([url,body]);
  return {ok:!failed,json:async()=>({ok:!failed,need_confirm:url==='/conv/archive' && confirm && !body.force})};};
(async()=>{
  for(const [meta,source] of [[{},'convs'],[{task_id:'run'},'tasks'],[{job_id:'job',task_id:'run'},'cron']]){
    row={conv:'session:21',archived:false,...meta}; reads=[];
    await toggleArchive(row.conv); assert.equal(row.archived,true);
    await toggleArchive(row.conv); assert.equal(row.archived,false);
    assert.deepEqual(reads,[[source,true],[source,true]]);
  }
  row={conv:'session:21',task_id:'run',archived:false,pinned:true};confirm=true;posts=[];reads=[];
  await toggleArchive(row.conv);assert.equal(posts[1][1].force,true);assert.equal(posts[2][0],'/conv/pin');
  assert.deepEqual(reads,[['tasks',true]]);assert.equal(row.archived,true);assert.equal(row.pinned,false);
  reads=[];row.archived=false;choice='cancel';await toggleArchive(row.conv);assert.equal(row.archived,false);
  confirm=false;failed=true;await toggleArchive(row.conv);assert.equal(row.archived,false);assert.deepEqual(reads,[]);
})().catch(e=>{console.error(e);process.exitCode=1});
"""], check=True)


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

    badge = _declarations(styles, ".projgrp:is(.agrow,.crongrp) .agbadge")
    assert "position:absolute" in badge and "background:var(--err)" in badge
    assert "animation" not in badge
    # 角标挂在不参与动效的外层上,否则会跟着头像一起跳
    assert "position:relative" in _declarations(styles, ":is(.projgrp.agrow,.conv) .agavwrap")

    # 圆点样式只服务 .conv 行——Agent 行本身不渲染圆点
    assert ".projgrp.agrow .livedot" not in styles
    assert ".projgrp.agrow .reviewdot" not in styles


def test_cron_tab_groups_all_jobs_by_agent_id_and_remembers_expansion():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行定时侧栏分组")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    assert '{key:"cron",label:"定时"}' in sidebar
    assert 'else if(S.sideTab==="cron") renderCronTab(' in sidebar
    assert 'cron:"agents"' not in STATIC_APP_CORE.read_text(encoding="utf-8")
    script = sidebar[sidebar.index("function cronJobUnread"):sidebar.index("let convRenderPending=")] + """
const assert=require('node:assert/strict');
const memo=new Map(), localStorage={getItem:key=>memo.get(key),setItem:(key,value)=>memo.set(key,value)};
const el=()=>({children:[],attrs:{},dataset:{},append(...items){this.children.push(...items)},
  setAttribute(key,value){this.attrs[key]=value},getAttribute(key){return this.attrs[key]}});
const S={agents:[{id:'a',name:'同名'},{id:'b',name:'同名'},{id:'empty',name:'空'}],agentListState:'ready',cronGroups:new Map(),cronListState:'ready',
  pendingReview:{a:true,b:false}, cronJobs:[{id:1,agent_id:'b',conv:'b',pending_review:true},
    {id:2,agent_id:'a',conv:'a',pinned:true,enabled:false},{id:3,conv:'orphan',pending_review:true},{id:4,agent_id:'gone',conv:'gone'}]};
const avatarSvg=()=>'', buildCronJobRow=(job,away,showSchedule)=>{assert.ok(away && showSchedule);return job;};
const sideTabEmpty=text=>({text});
let box; const renderConvs=()=>{box=el();renderCronTab(box,true)};
renderConvs();
assert.deepEqual(box.children.map(h=>h.dataset.cronGroup),['agent:a','agent:b','unassigned','unknown']);
assert.equal(box.children[0].getAttribute('aria-expanded'),'false');
assert.equal(box.children[0].getAttribute('aria-label'),'同名，1 项任务有未读结果');
assert.equal(box.children[0].children[0].children[0].textContent,'1');
assert.equal(box.children[1].getAttribute('aria-label'),'同名');
assert.equal(box.children[1].children[0].children.length,0);
assert.match(box.children[2].getAttribute('aria-label'),/有未读结果/);
S.cronJobs[1].reminders_enabled=false; renderConvs();
assert.equal(box.children[0].getAttribute('aria-label'),'同名');
assert.equal(box.children[0].children[0].children.length,0);
assert.equal(S.pendingReview.a,true);
S.cronJobs[1].reminders_enabled=true; renderConvs();
assert.equal(box.children[0].children[0].children[0].textContent,'1');
S.pendingReview.a=false; renderConvs();
assert.equal(box.children[0].children[0].children.length,0);
box.children[0].onclick();
assert.equal(box.children[1],S.cronJobs[1]);
assert.equal(box.children[2].getAttribute('aria-expanded'),'false');
S.cronGroups=new Map(); renderConvs();
assert.equal(box.children[1],S.cronJobs[1]);
box.children[0].onclick(); assert.equal(box.children.length,4);
assert.match(box.children[3].getAttribute('aria-label'),/找不到 Agent/);
S.agentListState='error'; renderConvs();
assert.match(box.children[3].getAttribute('aria-label'),/归属暂不可用/);
assert.match(box.children[4].text,/重试/);
S.cronJobs=[]; renderConvs(); assert.equal(box.children[0].text,'暂无定时任务');
S.cronListState='error'; renderConvs(); assert.match(box.children[0].text,/加载失败/);
"""
    subprocess.run([node, "-e", script], check=True)


def test_cron_completion_marks_read_only_when_the_task_conversation_is_visible():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行定时实时消息逻辑")
    stream = STATIC_SIDEBAR.with_name("stream.js").read_text(encoding="utf-8")
    start = stream.index('if(e.type==="done"||e.type==="message"){\n    // 未读标记')
    end = stream.index('if(e.conv!==S.conv){ // 别的会话', start)
    script = """
const assert=require('node:assert/strict');
const S={conv:'job',surface:'automation',live:{},streamSnap:{}}, marks=[];
let renders=0,reads=0;
const findConv=()=>({job_id:'j'}),setSidebarReview=(conv,value)=>marks.push(value),
  markLive=()=>{},refreshEventSidebar=()=>{},scheduleConvsRender=()=>++renders,
  api=async ()=>{reads++};
function push(e){
""" + stream[start:end] + """}
push({type:'message',conv:'job'});
assert.deepEqual(marks,[true]); assert.equal(renders,1); assert.equal(reads,0);
S.surface='chat'; push({type:'message',conv:'job'});
assert.deepEqual(marks,[true,false]); assert.equal(renders,2); assert.equal(reads,1);
S.pendingScriptResults={job:9}; push({type:'done',conv:'job',turn_id:8});
assert.equal(marks.at(-1),true); assert.equal(reads,1,'人工回复结束不能代替脚本结果标已读');
"""
    subprocess.run([node, "-e", script], check=True)


def test_script_history_waits_for_new_reply_and_only_acknowledges_displayed_results():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行脚本回执补拉逻辑")
    stream = STATIC_SIDEBAR.with_name("stream.js").read_text(encoding="utf-8")
    index = STATIC_INDEX.read_text(encoding="utf-8")
    ack = stream[stream.index("async function acknowledgeScriptResult("):stream.index("function flushHistoryRefresh(")]
    reload = index[index.index("async function reloadHistory("):index.index("// ── 新会话 / 侧边栏")]
    script = ack + reload + """
const assert=require('node:assert/strict');
const S={conv:'job',surface:'chat',live:{job:[]},streamSnap:{},pendingChoice:{},pendingScriptResults:{job:7}};
let _convOpenSeq=1, ok=true, renders=0, reads=[];
const api=async (path,opts)=>{
  if(path==='/conv/read') reads.push(JSON.parse(opts.body));
  return {ok,json:async()=>({turns:[{id:7}],cleared:true})};
};
const isDraftConv=()=>false,cacheLatestHistory=(_,d)=>d.turns,renderTurns=()=>renders++,
  streamText=()=>'正在回复', $=()=>({dataset:{}}),setLatestHistoryStatus=()=>{},
  setSidebarReview=()=>{},scheduleConvsRender=()=>{};
(async()=>{
  const old=reloadHistory(); S.stream={tools:[]}; await old;
  assert.ok(S.live.job); assert.equal(S.historyRefreshPending.job,true); assert.equal(renders,0);
  S.stream=null; ok=false; await reloadHistory(); assert.deepEqual(reads,[]);
  ok=true; await reloadHistory(); await new Promise(setImmediate);
  assert.equal(renders,1); assert.deepEqual(reads,[{conv:'job',through_turn_id:7}]);
  assert.equal(S.pendingScriptResults.job,undefined);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run([node, "-e", script], check=True)


def test_cron_read_acknowledgement_protects_against_inflight_unread_snapshots():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行快捷已读逻辑")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    script = sidebar[sidebar.index("function nextSidebarRevision("):sidebar.index("function noteSidebarActivity(")] + """
const assert=require('node:assert/strict');
const S={convs:[],cronJobs:[{conv:'job',job_id:'j',pending_review:true}],pendingReview:{}};
const findConv=conv=>sidebarListRow(conv);
let acknowledge;
const api=()=>new Promise(resolve=>{acknowledge=resolve;});
const oldRows=()=>[{conv:'job',job_id:'j',pending_review:true}];
(async()=>{
  markOpenedSidebarRead('job');
  const startedAt=S.sidebarRevision;
  assert.equal(S.pendingReview.job,false);
  applySidebarReviews(oldRows(),startedAt); assert.equal(S.pendingReview.job,false);
  acknowledge({ok:true}); await Promise.resolve();
  applySidebarReviews(oldRows(),startedAt); assert.equal(S.pendingReview.job,false);
  applySidebarReviews(oldRows(),S.sidebarRevision); assert.equal(S.pendingReview.job,true);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run([node, "-e", script], check=True)


def test_cron_row_shows_muted_bell_before_title_instead_of_status_dots():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行定时任务行渲染")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    live = sidebar[sidebar.index("function sidebarConvLive("):sidebar.index("function buildVoiceTaskRow(")]
    script = live + sidebar[sidebar.index("function buildCronJobRow("):sidebar.index("function bindCronDrag(")] + """
const assert=require('node:assert/strict');
let unread=true;
const S={live:{job:[{type:'start'}]},runningScripts:new Set(['job'])}, ic=key=>key, cronJobUnread=()=>unread, compactCronSchedule=()=>'';
const el=(_tag,cls)=>({cls,dataset:{},style:{},children:[],append(n){this.children.push(n);},setAttribute(k,v){this[k]=v;}});
const render=(reminders_enabled)=>buildCronJobRow({conv:'job',title:'巡检',enabled:true,reminders_enabled},true,true).children[0].children;
const muted=render(false);
assert.deepEqual(muted.map(n=>n.cls),['cron-muted-icon','ct','more']);
assert.equal(muted[0].innerHTML,'bellOff');
assert.equal(muted[0]['aria-label'],'已关闭提醒');
assert.equal(render(true)[0].cls,'livedot');
assert.equal(render(true)[0].title,'AI 正在回复中');
S.live={};
assert.equal(render(true)[0].cls,'reviewdot','后台扫描不应盖住未读点');
unread=false;
assert.deepEqual(render(true).map(n=>n.cls),['ct','more'],'仅脚本运行时不应闪点');
assert.equal(render(true)[0].title,'巡检 · 后台脚本运行中');
S.runningScripts.clear();
assert.equal(render(undefined)[0].title,'巡检');
unread=true;
assert.equal(render(undefined)[0].cls,'reviewdot');
"""
    subprocess.run([node, "-e", script], check=True)


def test_cron_tab_compact_schedule_keeps_weekdays_and_special_plans():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行定时频率格式化")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    script = sidebar[sidebar.index("function compactCronSchedule"):sidebar.index("function buildCronJobRow")] + """
const assert=require('node:assert/strict');
const scheduleText=desc=>desc==='0 * * * *'?'每小时':desc;
assert.equal(compactCronSchedule('0 8 * * *'),'每日 08:00');
assert.equal(compactCronSchedule('35 21 * * 5'),'周五 21:35');
assert.equal(compactCronSchedule('0 9 * * 7'),'周日 09:00');
assert.equal(compactCronSchedule('0 * * * *'),'每小时');
assert.equal(compactCronSchedule('每15分钟'),'每15分钟');
assert.equal(compactCronSchedule('0 9 * * 1-5'),'0 9 * * 1-5');
assert.equal(compactCronSchedule('0 25 * * *'),'0 25 * * *');
"""
    subprocess.run([node, "-e", script], check=True)


def test_recent_rows_carry_agent_avatar():
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    recent = sidebar[sidebar.index("function renderRecentTab"):sidebar.index("function buildCronGroupHeader")]
    assert "buildVoiceTaskRow(t, inCall, true)" in recent and "buildConvRow(c, inCall, true)" in recent
    assert "function convAgentAvatar" in STATIC_AGENTS.read_text(encoding="utf-8")


@pytest.mark.parametrize(("tab", "label", "field", "key"), [
    ("agents", "agentAllFilter", "agentShowAll", "vococo_agent_show_all"),
])
def test_sidebar_filter_is_persistent_and_only_visible_on_own_tab(tab, label, field, key):
    core = STATIC_APP_CORE.read_text(encoding="utf-8")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    html = STATIC_INDEX.read_text(encoding="utf-8")
    styles = STATIC_STYLES.read_text(encoding="utf-8")

    assert f'{field}: localStorage.getItem("{key}")==="1"' in core
    assert f'id="{label}" class="side-tab-filter" hidden' in html
    assert f'id="{field}" type="checkbox"' in html
    assert '.side-tab-filter[hidden]{display:none}' in styles
    assert f'$("#{label}").hidden=S.sideTab!=="{tab}";' in sidebar
    assert f'$("#{field}").checked=S.{field};' in sidebar
    assert f'localStorage.setItem("{key}", S.{field}?"1":"0")' in sidebar


def test_recent_shows_active_agent_mains_once_by_name_before_pagination():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行侧栏筛选函数")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    agents = STATIC_AGENTS.read_text(encoding="utf-8")
    source = "\n".join([
        sidebar[sidebar.index("function buildConvRow("):sidebar.index("const CONV_SHOW_MAX")],
        sidebar[sidebar.index("function isChatConversation("):sidebar.index("function buildCronGroupHeader")],
        agents[agents.index("function agentTasks("):agents.index("function agentKey(")],
        agents[agents.index("function agentHasActivity("):agents.index("function renderAgentsTab(")],
    ])
    script = source + r"""
const assert=require('node:assert/strict');
const general={id:'general',main_conv:'main',name:'总助理'};
const alpha={id:'alpha',main_conv:'alpha-main',name:'活跃助理'};
const beta={id:'beta',main_conv:'beta-main',name:'空闲助理'};
const alphaMain={conv:alpha.main_conv,last_ts:999,pending_review:true,archived:false};
const S={convFilter:'active',agentShowAll:true,tabShown:{recent:20},live:{},pendingReview:{},
  voiceSidebar:{tasks:[{conv:'task:1',title:'主会话',last_ts:500}]},
  convs:[{conv:'main',title:'历史聊天',pinned:true,last_ts:1000},
    {conv:'beta-main',title:'旧标题',last_ts:998},
    {conv:'same-name',title:'活跃助理',last_ts:997},
    {conv:'later',pinned:true,last_ts:2000},
    {conv:'archived',archived:true,last_ts:996},
    ...Array.from({length:20},(_,i)=>({conv:'child-'+i,last_ts:100-i}))],
  sidebarPages:{conversations:{head:{agent_summary:{alpha:{main:alphaMain,unread:1,working:[]}}}}}};
const TAB_PAGE_SIZE=20, withConvLookupIndex=fn=>fn(), sidebarAgents=()=>[general,alpha,beta];
const sidebarAgentById=id=>sidebarAgents().find(a=>a.id===id), agentById=sidebarAgentById;
const agentOwnsConv=(a,conv)=>a.id==='general' && !['main','alpha-main','beta-main'].includes(conv);
const isChildTask=()=>false, sidebarConvLive=conv=>!!S.live[conv], fmtTime=()=>'';
const el=(_,cls)=>({cls,dataset:{},children:[],classList:{contains:()=>false},append(n){this.children.push(n);}});
const buildVoiceTaskRow=t=>({dataset:{conv:t.conv}}), convAgentAvatar=()=>el('span','avatar');
const fillSidebarScope=()=>22, bindRowSwipeActions=()=>{}, sideTabEmpty=text=>({text});
let rows, opened;
const openConv=conv=>{opened=conv;};
function renderConvs(){rows=[];renderRecentTab({append:r=>rows.push(r)},false);}
const ids=()=>rows.map(r=>r.dataset?.conv).filter(Boolean);
renderConvs();
assert.deepEqual(ids().slice(0,3),['alpha-main','same-name','task:1']);
assert.equal(ids().length,20);
assert.equal(rows[0].children[0].children.find(n=>n.cls==='ct').textContent,alpha.name);
assert.ok(!rows[0].children[0].children.some(n=>n.cls==='more'));
rows[0].onclick();assert.equal(opened,alpha.main_conv);
rows.at(-1).onclick();assert.equal(ids().length,23);
assert.ok(!ids().some(id=>['main','beta-main','later','archived'].includes(id)));
S.convs.push({...alphaMain});renderConvs();
assert.equal(ids().filter(id=>id==='alpha-main').length,1);
S.convs.pop();alphaMain.pinned=true;renderConvs();assert.ok(!ids().includes('alpha-main'));
alphaMain.pinned=false;S.live.main=true;renderConvs();assert.equal(ids()[0],'main');
S.convFilter='archived';renderConvs();assert.deepEqual(ids(),['archived']);
S.convFilter='active';S.sidebarPages=null;S.voiceSidebar.tasks.push({conv:'task:2',agent_id:'alpha',task_status:'running'});
renderConvs();assert.ok(!ids().includes('alpha-main'),'旧接口未返回的主会话不能假定未归档');
"""
    subprocess.run([node, "-e", script], check=True)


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
    chat_filter = sidebar[sidebar.index("function isChatConversation(") : sidebar.index("function renderRecentTab(")]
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
        js[js.index("function agentHasActivity("):js.index("function renderAgentGroup(")],
        sidebar[sidebar.index("function convProject("):sidebar.index("function pinnedConvs(")],
        sidebar[sidebar.index("function convLookupLists("):sidebar.index("async function delConv(")],
        """
const assert=require('node:assert/strict');
const a={id:'a',project_hash:'abc',main_conv:'a-main'}, b={id:'general',main_conv:'main'};
const S={agents:[a,b],convs:[{conv:'session:1',agent_id:'a'}, {conv:'pabc:legacy'},
  {conv:'other',agent_id:'missing',project_hash:null},{conv:'local-draft'}],live:{},pendingReview:{},
  homeConvs:[{conv:'session:1',agent_id:'general'},{conv:'draft',project_hash:'abc'}]};
const isChatConversation=()=>false, isChildTask=()=>false, el=()=>({}), openAgentModal=()=>{};
const sideTabEmpty=text=>({textContent:text});
function renderAgentGroup(box, agent, inCall, cached, working, unread){
  assert.deepEqual(agentConvs(agent).map(c=>c.conv), agent===a ? ['session:1','pabc:legacy','local-draft'] : ['other']);
  box.append([agent.id,working,unread]);
}
function draw(){
  const rows=[];
  renderAgentsTab({append:row=>rows.push(row),get childElementCount(){return rows.length;}},false);
  assert.equal(rows.pop().onclick,openAgentModal);
  return rows;
}
let scans=0; S.convs.find=function(fn){scans++;return Array.prototype.find.call(this,fn);};
S.live['local-draft']=[{type:'user'}]; assert.equal(sidebarConvLive('local-draft'),false);
S.live['local-draft'].push({type:'start'}); assert.deepEqual(draw(),[['a',true,0]]);
delete S.live['local-draft']; S.pendingReview['local-draft']=true; assert.deepEqual(draw(),[['a',false,1]]);
assert.ok(scans<=8); // 每次绘制每个 Agent 只有工作中、未读各一次查主会话，不逐行回查。
delete S.pendingReview['local-draft'];
assert.deepEqual(draw(),[{textContent:'暂无活跃或未读会话'}]);
S.agentShowAll=true;
assert.deepEqual(draw(),[['a',false,0],['general',false,0]]);
S.agentShowAll=false;
const summary={unread:0,pinned_unread:1,working:[]};
S.sidebarPages={conversations:{head:{agent_summary:{a:summary}}}};
assert.deepEqual(draw(),[['a',false,0]],'页外稍后会话的未读只影响 Agent 可见性');
summary.pinned_unread=0;
summary.working.push({conv:'off-page',pinned:true,snapshotAt:1});
assert.deepEqual(draw(),[['a',false,0]],'页外稍后会话的活跃只影响 Agent 可见性');
S.sidebarEnds=new Map([['off-page',2]]);
assert.deepEqual(draw(),[{textContent:'暂无活跃或未读会话'}]);
assert.throws(()=>withConvLookupIndex(()=>{throw Error('模拟绘制异常');}));
S.convs=[]; assert.equal(findConv('session:1').agent_id,'general');
S.convs=[{conv:'active'}]; S.homeConvs[Symbol.iterator]=()=>{throw Error('命中活跃列表不应扫描全部历史');};
withConvLookupIndex(()=>assert.equal(findConv('active'),S.convs[0]));
""",
    ])
    subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)


def test_cron_sidebar_requests_summary_and_keeps_last_good_rows():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行定时侧栏读取")
    js = STATIC_SIDEBAR.read_text(encoding="utf-8")
    script = js[js.index("const sidebarReads="):js.index("function refreshEventSidebar(")]
    script += js[js.index("function applySidebarReviews("):js.index("function noteSidebarActivity(")]
    script += js[js.index("let cronDirtyRead="):js.index("async function loadSystemTasks(")] + """
const assert=require('node:assert/strict');
const S={token:'a',pendingReview:{},sidebarReviews:new Map()},calls=[],rows=[{job_id:'x',conv:'c'}];
const api=url=>{assert.equal(url,'/cron/sidebar?summary=1');return new Promise(r=>calls.push(r));};
const renderConvs=()=>{},syncCronHeader=()=>{},syncMoreHeader=()=>{},refillCurrentMeta=()=>{};
let refreshes=0; const refreshAutomationWorkbench=()=>++refreshes;
const flush=()=>new Promise(r=>setImmediate(r)), good={ok:true,json:async()=>({jobs:rows})};
(async()=>{
  const first=loadCronSidebar(), shared=loadCronSidebar(); await flush(); assert.equal(calls.length,1);
  calls[0](good); await Promise.all([first,shared]); assert.equal(refreshes,0); assert.equal(S.cronJobs,rows);
  const plain=loadCronSidebar(); await flush(); const dirty=loadCronSidebar(true), again=loadCronSidebar(true);
  calls[1](good); await flush(); assert.equal(calls.length,3); assert.equal(refreshes,0);
  calls[2]({ok:false,json:async()=>({error:'error'})}); await Promise.all([plain,dirty,again]);
  assert.equal(S.cronJobs,rows); assert.equal(refreshes,1); // 已知发生变更，即使侧栏读取失败也要校准工作台
  const stale=loadCronSidebar(true); await flush(); S.token='b'; S.cronJobs=[];
  calls[3](good); await stale; assert.deepEqual(S.cronJobs,[]); assert.equal(refreshes,1);
  const write=loadCronSidebar(true), also=loadCronSidebar(); await flush(); calls[4](good);
  await Promise.all([write,also]); assert.equal(calls.length,5); assert.equal(refreshes,2);
  const racing=loadCronSidebar(); await flush();
  S.sidebarRevision=1; S.sidebarReviews.set('c',{at:1,value:false});
  calls[5]({ok:true,json:async()=>({jobs:[{job_id:'x',conv:'c',pending_review:true}]})}); await racing;
  assert.equal(S.cronJobs[0].pending_review,false); assert.equal(S.pendingReview.c,false);
  const current=loadCronSidebar(); await flush();
  calls[6]({ok:true,json:async()=>({jobs:[{job_id:'x',conv:'c',pending_review:true}]})}); await current;
  assert.equal(S.cronJobs[0].pending_review,true); assert.equal(S.pendingReview.c,true);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run([node, "-e", script], check=True)


def test_cron_actions_use_detail_or_abort_without_writing():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行定时任务操作")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    agents = STATIC_AGENTS.read_text(encoding="utf-8")
    script = sidebar[sidebar.index("async function fetchCronJobDetail("):sidebar.index("function syncCronMode(")]
    script += agents[agents.index("function jobBody("):agents.index("// 目标:GOAL.md")]
    script += """
const assert=require('node:assert/strict');
const S={}, modal={}, forms=[], posts=[], errors=[], dirty=[];
const $=()=>modal, showCronForm=j=>forms.push(j), alert=m=>errors.push(m);
const agentPost=(url,data)=>posts.push([url,data]), agentById=()=>({workdir:'/old'});
const loadCronSidebar=flag=>dirty.push(flag), loadAgents=()=>{}, renderAgentPanel=()=>{};
const row={job_id:'x/y'}, dest={id:'b',workdir:'/new'};
const full={...row,title:'任务',mode:'script',command:'run',prompt:'完整',summarize_prompt:'总结',
  target:{platform:'web',chat_id:'test'},cwd:'/old',model:'m',agent_id:'a',schedule:{kind:'webhook',secret:'s'}};
let detail,list; const reads=[];
let api=async (url,opts)=>{reads.push(url);assert.equal(opts.cache,'no-store');
  if(url==='/cron/jobs/detail?id=x%2Fy') return detail(); assert.equal(url,'/cron/sidebar');return list();};
const json=(data,status=200)=>Response.json(data,{status}), ok=job=>json({job});
const unsupported=()=>new Response('404: Not Found',{status:404});
const actions=async()=>{await openCronModal(row); await copyJobTo(row,dest); await moveJobTo(row,dest);};
(async()=>{
  for(detail of [()=>json({error:'已删除'},404),()=>json({},401),()=>json({},403),()=>json({},500),
      ()=>new Response('无详情'),()=>{throw Error('断网')},()=>ok({...full,job_id:'wrong'}),()=>ok(row)]){
    await actions();
  }
  assert.ok(reads.every(u=>u.includes('/detail?'))); assert.equal(forms.length,0); assert.equal(posts.length,0);
  detail=unsupported;
  for(list of [()=>json({jobs:[{...full,job_id:'other',title:row.job_id}]}),()=>json({jobs:[row]}),
      ()=>json({jobs:[full]},403),()=>json({jobs:[full],error:'禁止'}),()=>json({}),()=>{throw Error('断网')}]){
    await actions();
  }
  assert.equal(forms.length,0); assert.equal(posts.length,0); assert.equal(modal.hidden,true); assert.equal(errors.length,42);
  for(const legacy of [false,true]){
    reads.length=posts.length=dirty.length=0;
    detail=legacy?unsupported:()=>ok(full); list=()=>json({jobs:[{...full,job_id:'other'},full]});
    await actions(); assert.deepEqual(forms.at(-1),full); assert.deepEqual(S.cronEditTarget,full.target);
    assert.equal(reads.filter(u=>u==='/cron/sidebar').length,legacy?3:0);
    assert.equal(posts[0][0],'/cron/jobs/create'); assert.deepEqual(posts[0][1].schedule,{kind:'webhook'});
    assert.equal(posts[0][1].command,'run'); assert.equal(posts[0][1].cwd,'/new');
    assert.equal(posts[1][0],'/cron/jobs/update'); assert.deepEqual(posts[1][1].target,full.target);
    assert.equal(posts[1][1].summarize_prompt,'总结'); assert.deepEqual(dirty,[true,true]);
  }
  const written=posts.length;
  detail=()=>{S.token='b';return unsupported()}; S.token='a'; reads.length=0;
  await copyJobTo(row,dest); assert.equal(reads.length,1); assert.equal(posts.length,written);
  detail=unsupported; list=()=>{S.token='c';return json({jobs:[full]})};
  await moveJobTo(row,dest); assert.equal(posts.length,written);
  detail=()=>{S.token='d';return ok(full)}; const shown=forms.length;
  await openCronModal(row); assert.equal(forms.length,shown);
  let finish; api=()=>new Promise(resolve=>finish=resolve);
  const pending=openCronModal(row); openCronModal(null); assert.equal(forms.at(-1),null);
  finish(ok(full)); await pending; assert.equal(forms.at(-1),null);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run([node, "-e", script], check=True)


def test_cron_sidebars_no_longer_offer_later():
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    agents = STATIC_AGENTS.read_text(encoding="utf-8")
    cron_menu, conv_menu = sidebar.split("if(cronJob){\n    const job=cronJob;", 1)[1].split(
        "}else{\n    const convObj=findConv(conv);", 1
    )
    assert "pinConv(" not in cron_menu
    assert "pinConv(" in conv_menu
    assert "pinConv(" not in agents.split("function openApTaskMenu(", 1)[1].split("function pickAgentMenu(", 1)[0]
    assert "S.cronJobs" not in sidebar.split("function pinnedConvs(", 1)[1].split("\n}", 1)[0]
    assert "j.pinned" not in agents.split("function renderApTasks(", 1)[1].split("\n}", 1)[0]


def test_cron_reminder_menu_directly_saves_and_keeps_menu_open_on_failure():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行菜单切换")
    js = STATIC_SIDEBAR.read_text(encoding="utf-8")
    script = js[js.index("const cronReminderSaves="):js.index("let cronModalSeq=")] + """
const assert=require('node:assert/strict');
const job={job_id:'a',reminders_enabled:true};
const S={token:'login',cronJobs:[job]}, calls=[];
let finish, closes=0, refresh=0;
const CSS={escape:String}, matching={querySelector:s=>s==='[data-cron-reminder-id="a"]'};
let convMenuEl=matching, apMenuEl=null;
const closeConvMenu=()=>{closes++;convMenuEl=null;}, closeApMenu=()=>{closes++;apMenuEl=null;};
const agentPost=(url,body)=>{calls.push({url,body});return new Promise(r=>{finish=r;});};
const summary={job_id:'a',reminders_enabled:false};
const syncAutomationJobReminders=(id,on)=>{assert.equal(id,'a');summary.reminders_enabled=on;};
const renderConvs=()=>{},loadCronSidebar=async dirty=>{assert.equal(dirty,true); refresh++;};
const menu=()=>cronReminderMenuItems(job)[0];
(async()=>{
  const b={isConnected:true};
  assert.deepEqual(cronReminderMenuItems({job_id:'old'}),[]);
  assert.deepEqual(cronReminderMenuItems(job).map(item=>item.label),['关闭主动提醒']);
  assert.deepEqual(cronReminderMenuItems(summary).map(item=>item.label),['打开主动提醒']);
  const first=menu().run(b); void menu().run(b);
  assert.equal(calls.length,1); assert.equal(b.disabled,true);
  finish({}); await first;
  assert.equal(b.textContent,'未保存，点击重试'); assert.equal(closes,0); assert.equal(job.reminders_enabled,true);
  const off=menu().run(b);
  convMenuEl=null; apMenuEl=matching; b.isConnected=false;
  finish({reminders_enabled:false}); await off;
  assert.equal(calls[1].body.reminders_enabled,false); assert.equal(menu().label,'打开主动提醒');
  assert.equal(apMenuEl,null); assert.equal(closes,1);
  convMenuEl=matching;
  const on=menu().run(b); finish({reminders_enabled:null}); await on;
  assert.equal(calls[2].body.reminders_enabled,null);
  assert.equal(summary.reminders_enabled,null); assert.equal(refresh,2); assert.equal(closes,2);
  assert.deepEqual(cronReminderMenuItems(job).map(item=>item.label),['关闭主动提醒']);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run([node, "-e", script], check=True)


def test_automation_cron_menu_only_reads_config_for_old_editors():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行定时任务菜单")
    js = STATIC_WORKBENCH.with_name("automation-workbench.js").read_text(encoding="utf-8")
    script = js[js.index("async function awbOpenRun("):js.index("async function awbClick(")] + """
const assert=require('node:assert/strict');
const id='x', btn={isConnected:true,setAttribute(){},removeAttribute(){}}, S={agents:[{id:'b'}]},
  AWB={data:{jobs:[{id,name:'测试',enabled:true}]},sourceRequest:0}, _convOpenSeq=0,
  apMenuEl=null, awbVisible=()=>true, pickAgentMenu=(b,agents,fn)=>fn(agents[0]);
let menu, fetchCronJobDetail=()=>{}, confirmRun=false, refreshes=0, legacyRow, finishRun, finishSidebar, deferSidebar=false;
const apMenuAt=(b,items)=>menu=items, confirm=()=>confirmRun, alert=e=>{throw Error(e)};
const ops=[],reads=[], openConv=conv=>ops.push(['conversation',conv]), openConvAtTurn=conv=>ops.push(['run-conversation',conv]),
  openCronModal=j=>ops.push(['edit',j]), copyJobTo=j=>ops.push(['copy',j]),
  moveJobTo=j=>ops.push(['move',j]), deleteCronJob=(...args)=>ops.push(['delete',...args]),
  toggleCronJob=(...args)=>ops.push(['toggle',...args]), agentPost=(...args)=>ops.push(['run',...args]),
  refreshAutomationWorkbench=()=>++refreshes;
const full={job_id:id,title:'测试',prompt:'完整',mode:'agent',command:null,summarize_prompt:null,
  cwd:null,target:null,model:null,agent_id:null,schedule:{kind:'once',run_at:123},conv:'session:exact'};
async function awbJson(url){reads.push(url);
  if(url==='/workbench/automation/run?view=target&id=42') return new Promise(r=>{finishRun=r;});
  if(url==='/cron/sidebar?summary=1') return deferSidebar ? new Promise(r=>{finishSidebar=r;}) : {jobs:[legacyRow]};
  assert.equal(url,'/cron/jobs/detail?id=x'); return {job:full};}
(async()=>{
  await awbManage(btn,id); assert.equal(menu.length,7); assert.equal(reads.length,0);
  S.cronJobs=[full]; for(const item of menu) await item.run();
  assert.equal(reads.length,0); assert.equal(refreshes,0); // 写操作由共用入口校准，取消试跑不刷新
  assert.deepEqual(ops[0],['conversation','session:exact']);
  assert.deepEqual(ops.map(o=>o[0]),['conversation','edit','toggle','copy','move','delete']);
  assert.deepEqual(ops.at(-1),['delete',id,'测试','session:exact']);
  confirmRun=true; await menu.find(i=>i.label==='试跑').run(); assert.equal(refreshes,1); assert.deepEqual(ops.at(-1),['run','/cron/jobs/run',{id}]);
  fetchCronJobDetail=undefined;
  for(legacyRow of [full,{job_id:id}]){
    reads.length=0; await awbManage(btn,id); await menu.find(i=>i.label==='编辑 / 重命名').run(); assert.equal(ops.at(-1)[1],full);
    assert.deepEqual(reads,legacyRow===full?['/cron/sidebar?summary=1']:['/cron/sidebar?summary=1','/cron/jobs/detail?id=x']);
  }
  S.cronJobs=[]; deferSidebar=true;
  const oldRun=awbOpenRun(42,btn);
  const task=menu.find(i=>i.label==='打开任务会话').run();
  finishRun({target:{conv:'session:old',turn_id:1}}); await oldRun;
  assert.ok(!ops.some(o=>o[0]==='run-conversation'));
  finishSidebar({jobs:[full]}); await task;
  assert.deepEqual(ops.at(-1),['conversation','session:exact']);
})().catch(e=>{console.error(e);process.exitCode=1});
"""
    subprocess.run([node, "-e", script], check=True)


def test_task_completion_beats_inflight_sidebar_snapshot():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行状态推送")
    js = STATIC_SIDEBAR.read_text(encoding="utf-8")
    functions = js[js.index("function nextSidebarRevision("):js.index("function sidebarListRow(")]
    functions += js[js.index("async function readVoicePage("):js.index("// ── 定时任务:侧边栏固定分组")]
    script = functions + """
const assert=require('node:assert/strict');
const row={conv:'parent',task_id:'t',task_status:'running',task_updated_at:1};
const S={voiceSidebar:{tasks:[{...row}]}};
let resolve, renders=0;
const api=()=>new Promise(r=>resolve=r),scheduleConvsRender=()=>renders++,renderConvs=()=>{},
  $=()=>({style:{}}),refillCurrentMeta=()=>{};
(async()=>{
  const stale=readVoicePage('/voice/sidebar?limit=20',S.convFilter);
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
    assert "S.voiceSidebar" in items and "agentTasks(a, pinnedOnly)" in items
    assert "t.agent_id===a.id" in items   # 后台任务按 agent_id 归属,无主才归总助理

    busy = js[js.index("const agentItemBusy=") : js.index("function agentWorking(")]
    assert "sidebarConvLive(c.conv)" in busy and '"running"' in busy
    working = js[js.index("function agentWorking(") : js.index("function agentUnread(")]
    assert "agentOwnItems(a, pinnedOnly)" in working and "agentItemBusy" in working
    unread = js[js.index("function agentUnread(") : js.index("function agentKey(")]
    assert "agentOwnItems(a, pinnedOnly)" in unread and ".length" in unread
    assert "!agentItemBusy(c)" in unread   # 还在跑的那行显示闪点,不算未读
    assert "pending_review" in unread and "S.pendingReview[c.conv]" in unread
    assert "!c.archived" in unread   # 归档的不算,否则数字对不上列表

    row = js[js.index("function renderAgentGroup(") : js.index("function buildAgentMainRow(")]
    assert 'h.dataset.state=working ? "working" : "sending"' in row
    assert 'el("span","agbadge")' in row and '"9+"' in row
    assert 'el("span","livedot")' not in row and 'el("span","reviewdot")' not in row


def test_sidebar_send_feedback_precedes_request_without_claiming_work_started():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 验证发送反馈")
    sidebar = STATIC_SIDEBAR.read_text(encoding="utf-8")
    agents = STATIC_AGENTS.read_text(encoding="utf-8")
    composer = STATIC_SIDEBAR.with_name("composer.js").read_text(encoding="utf-8")
    send = composer[composer.index("async function send("):composer.index("async function sendCmd(")]
    assert send.index("showSidebarSendFeedback(sendConv,") < send.index("await postComposerTurn(payload,")
    assert send.index("endSidebarSend(sendConv,clientRequestId)") > send.index("if(!sendError)")
    queued = composer[composer.index("async function refreshPending("):composer.index('$("#composer").onsubmit')]
    assert "postComposerTurn" not in queued
    assert "readOutbox(conv" in queued
    script = sidebar[sidebar.index("const sidebarPendingSends="):sidebar.index("function buildVoiceTaskRow(")]
    script += agents[agents.index("function convAgentAvatar("):agents.index("function buildAgentMainRow(")]
    script += r'''
const assert=require('node:assert/strict');
const S={live:{}}, agentForConv=()=>({name:'Agent'}), avatarSvg=()=>'', el=()=>({});
let renders=0;
const scheduleConvsRender=()=>renders++;
const timers=new Map(); let next=0;
const setTimeout=fn=>{timers.set(++next,fn);return next;}, clearTimeout=id=>timers.delete(id);
const row={dataset:{}};
beginSidebarSend('c','owner','first');
assert.equal(renders,1);
const initial=convAgentAvatar(row,'c',sidebarConvLive('c'));
assert.equal(row.dataset.state,'sending'); assert.match(initial.title,/发送消息/);
assert.doesNotMatch(initial.innerHTML,/agbub/);
S.live.c=[{type:'user'}];
assert.equal(sidebarConvLive('c'),false); assert.ok(sidebarPendingSends.has('c'));
S.live.c.push({type:'start'});
assert.match(convAgentAvatar(row,'c',sidebarConvLive('c')).innerHTML,/agbub/);
assert.equal(row.dataset.state,'working');
beginSidebarSend('x','owner','old'); const expiry=timers.get(next);
beginSidebarSend('x','owner','new'); expiry(); endSidebarSend('x','old');
assert.equal(sidebarPendingSends.get('x').requestId,'new');
endSidebarSend('x','new'); assert.equal(sidebarPendingSends.has('x'),false);
beginSidebarSend('y','owner','pending'); timers.get(next)();
assert.equal(sidebarPendingSends.has('y'),false);
'''
    subprocess.run([node, "-e", script], check=True)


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
    assert "||AGENT_CONV_SHOW_MAX" in row and "rows.slice(0,want)" in row


def test_sidebar_search_aborts_stale_queries_and_does_not_redraw_on_arrow():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 验证搜索输入")
    html = _shell()
    script = html[html.index("const SM ="):html.index("function smHl(")]
    script += html[html.index("async function runConvSearch("):html.index('$("#searchModal").onclick')]
    shortcuts = html.index('document.addEventListener("keydown", e=>{\n  // ⌘F/Ctrl+F')
    script += html[shortcuts:html.index("\n});", shortcuts) + len("\n});")]
    setup = r'''
const assert=require('node:assert/strict');
const cls=()=>new Set();
const row=()=>{const c=cls(); c.remove=c.delete.bind(c); c.contains=c.has.bind(c);return {classList:c,scrollIntoView(){}};};
const input={value:'',focus(){},addEventListener(name,fn){this[name]=fn;}};
const list={children:[],replaceChildren(){this.children=[];},get firstElementChild(){return this.children[0];}};
const modal={hidden:true};
const document={addEventListener(name,fn){this[name]=fn;}};
const $=id=>({'#smInput':input,'#smList':list,'#searchModal':modal}[id]);
const requests=[]; let nextRun=null,renders=0;
const setTimeout=fn=>{nextRun=fn;},clearTimeout=()=>{nextRun=null;};
const api=(url,{signal})=>new Promise(resolve=>requests.push({url,signal,resolve}));
function renderSearchResults(){renders++; list.children=SM.results.map(row);}
'''
    checks = r'''
(async()=>{
  openSearchModal(); assert.equal(requests.length,1);
  input.value='ren'; input.oninput({isComposing:true});
  assert.equal(nextRun,null); assert.equal(requests[0].signal.aborted,true);
  input.value='任务'; input.compositionend({});
  const latest=nextRun(); assert.match(requests[1].url,/%E4%BB%BB/);
  requests[1].resolve({ok:true,json:async()=>({results:[{conv:'new'},{conv:'next'}]})}); await latest;
  requests[0].resolve({ok:true,json:async()=>({results:[{conv:'old'}]})});
  await new Promise(setImmediate);
  assert.equal(SM.results[0].conv,'new');
  const before=list.children[1];
  input.onkeydown({key:'ArrowDown',preventDefault(){}});
  assert.equal(renders,1); assert.equal(list.children[1],before); assert.ok(before.classList.has('sel'));
  const closing=runConvSearch();
  document.keydown({key:'Escape',isComposing:true}); assert.equal(modal.hidden,false);
  document.keydown({key:'Escape'}); assert.equal(modal.hidden,true);
  assert.equal(requests[2].signal.aborted,true);
  input.compositionend({}); assert.equal(nextRun,null);
  requests[2].resolve({ok:false}); await closing;
  assert.equal(renders,1);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    subprocess.run([node, "-e", setup + script + checks], check=True)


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
