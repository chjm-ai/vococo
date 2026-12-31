"""有界侧栏读取、跨页信号、旧端与全局搜索。"""
import shutil
import subprocess
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config
from vococo.core import tasks
from vococo.gateway.adapters.web import WebAdapter
from vococo.memory import agents, chats, session_store


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def sidebar(isolated, monkeypatch):
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "")
    monkeypatch.setattr(config, "CRON_JOBS_PATH", config.DATA_DIR / "cron_jobs.json")
    monkeypatch.setattr(tasks, "_DB", None)
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([web.get("/conversations", adapter._handle_conversations),
                    web.get("/voice/sidebar", adapter._handle_voice_sidebar),
                    web.get("/conv/search", adapter._handle_conv_search)])
    yield adapter, TestServer(app)
    if tasks._DB:
        tasks._DB.close()
        tasks._DB = None


@pytest.mark.anyio
async def test_pages_have_stable_ties_and_do_not_enrich_all_history(sidebar, monkeypatch):
    adapter, server = sidebar
    keys = [f"web:c{i:02d}" for i in range(61)]
    for key in keys:
        session_store.append(key, "问", "答")
    db = session_store._conn()
    with db:
        db.execute("UPDATE turns SET ts=5")
    session_store.set_title(keys[0], "页外标题")
    session_store.set_pending_review(keys[0], True)
    adapter._track_live({"conv": "c01", "type": "start"}, 1)
    adapter._track_live({"conv": "c02", "type": "user"}, 2)
    calls = []
    summary = session_store.session_summary

    def counted(key):
        calls.append(key)
        return summary(key)

    monkeypatch.setattr(session_store, "session_summary", counted)
    async with TestClient(server) as client:
        # 未分页的旧客户端仍拿全量；新端不能先走老路径再切片。
        assert len((await (await client.get("/conversations")).json())["conversations"]) == 61
        calls.clear()
        def unexpected(*args, **kwargs):
            raise AssertionError("分页不能组装全量会话详情")
        monkeypatch.setattr(session_store, "list_sessions", unexpected)
        query = {"limit": 10}
        seen = []
        while True:
            r = await client.get("/conversations", params=query)
            assert r.status == 200, await r.text()
            page = await r.json()
            assert page["agent_summary"]["general"]["unread"] == 1
            assert [r["conv"] for r in page["agent_summary"]["general"]["working"]] == ["c01"]
            seen.extend(row["key"] for row in page["conversations"])
            assert len(calls) == len(page["conversations"]) + 1
            calls.clear()
            if not page["has_more"]:
                assert page["next_cursor"] is None
                break
            query["cursor"] = page["next_cursor"]
        assert seen == list(reversed(keys))
        search = await (await client.get("/conv/search", params={"q": "页外标题"})).json()
        assert [r["key"] for r in search["results"]] == keys[:1]
        assert search["results"][0]["pending_review"] is True


@pytest.mark.anyio
async def test_filtered_pages_and_global_agent_state(sidebar):
    adapter, server = sidebar
    a = agents.create("甲")
    db = session_store._conn()
    def populate(key, *, archived=False, pinned=False, unread=True, mode="task"):
        session_store.bind_session(key, agent_id=a["id"], project_hash=a["project_hash"])
        session_store.append(key, "问", "答")
        session_store.set_pending_review(key, unread)
        with db:
            db.execute("UPDATE session_meta SET archived=?,pinned=?,conversation_mode=? WHERE session_key=?",
                       (archived, pinned, mode, key))
    populate("session:pending")
    populate("session:archived", archived=True)
    populate("session:pinned", pinned=True)
    populate(chats.create(a["id"])["conv"], mode="chat")
    populate(a["main_conv"])
    p = tasks.create("先排队再开工", "执行", agent_id=a["id"])
    old = tasks.create("已归档", "执行", agent_id=a["id"])
    tasks.set_status(old["id"], "running")
    tasks.finish(old["id"], "done", "好了", "好了")
    populate(old["session_key"], archived=True)
    child = tasks.create("子任务", "执行", agent_id=a["id"])
    with tasks._conn() as bg:
        bg.execute("UPDATE tasks SET relation='child' WHERE id=?", (child["id"],))
    async with TestClient(server) as client:
        async def page(route, **params):
            r = await client.get(route, params={"limit": 1, **params})
            assert r.status == 200, await r.text()
            return await r.json()
        page1 = await page("/conversations", filter="archived", scope="agent", agent_id=a["id"])
        assert [r["key"] for r in page1["conversations"]] == ["session:archived"]
        assert page1["agent_summary"][a["id"]]["unread"] == 2
        assert page1["agent_summary"][a["id"]]["pinned_unread"] == 1
        assert page1["agent_summary"][a["id"]]["children"] == 1
        assert not page1["has_more"]
        main = page1["agent_summary"][a["id"]]["main"]
        assert main["conv"] == a["main_conv"]
        assert main["last_ts"] == session_store.session_summary(a["main_conv"])["last_ts"] > 0
        recent = await page("/conversations", filter="active", scope="recent", limit=20)
        assert [r["key"] for r in recent["conversations"]] == ["session:pending"]
        pinned = await page("/conversations", scope="pinned")
        assert [r["key"] for r in pinned["conversations"]] == ["session:pinned"]
        v = await page("/voice/sidebar", filter="archived")
        assert [r["task_id"] for r in v["tasks"]] == [old["id"]]
        assert v["agent_summary"][a["id"]]["working_count"] == 0
        assert v["agent_summary"][a["id"]]["working"] == []
        assert tasks.set_status(p["id"], "running")
        v = await page("/voice/sidebar", filter="archived")
        assert [r["task_id"] for r in v["agent_summary"][a["id"]]["working"]] == [p["id"]]
        assert v["agent_summary"][a["id"]]["unread"] == 0
        populate(p["session_key"], pinned=True, unread=False)
        v = await page("/voice/sidebar", filter="archived")
        summary = v["agent_summary"][a["id"]]
        assert summary["working_count"] == 0
        assert [(r["task_id"], r["pinned"]) for r in summary["working"]] == [(p["id"], True)]
        for bad in [{"cursor": "null"}, {"cursor": "bad"}, {"limit": "101"}, {"limit": "0"}]:
            assert (await client.get("/voice/sidebar", params=bad)).status == 400


@pytest.mark.anyio
async def test_task_cursor_preserves_legacy_ghosts_without_cron_or_inline_duplicates(sidebar):
    _, server = sidebar
    from vococo.cron import scheduler

    cron = scheduler.create_job(name="定时", prompt="执行", schedule={"kind": "cron", "expr": "1 9 * * *"})
    session_store.append(cron["conv"], "问", "答")
    session_store.append("task:ghost", "遗留", "对话")
    keys = {"task:ghost"}
    for i in range(25):
        task = tasks.create(f"后台 {i}", "执行", origin="chat")
        keys.add(task["session_key"])
        assert tasks.set_status(task["id"], "running")
    tasks.create("内联研究", "执行", kind="research", session_key="web:source", source_session_key="web:source")
    session_store.set_title("web:source", "普通来源")
    async with TestClient(server) as client:
        state = await (await client.get("/voice/sidebar", params={"limit": 1})).json()
        assert state["agent_summary"]["general"]["working_count"] == 25
        assert len(state["agent_summary"]["general"]["working"]) == 20
        assert len(state["agent_summary"]["general"]["working_extra"]) == 5
        seen = []
        params = {"limit": 7, "summary": "0"}
        while True:
            page = await (await client.get("/voice/sidebar", params=params)).json()
            seen.extend(r["key"] for r in page["tasks"])
            assert len(page["tasks"]) <= 7
            if not page["has_more"]:
                break
            params["cursor"] = page["next_cursor"]
        assert len(seen) == len(keys) and set(seen) == keys
        conv = await (await client.get("/conversations", params={"limit": 7})).json()
        assert [r["key"] for r in conv["conversations"]] == ["web:source"]


@pytest.mark.anyio
async def test_tail_versions_follow_hidden_sort_and_group_membership(sidebar):
    _, server = sidebar
    for n in range(24):
        session_store.append(f"web:c{n:02}", "问", "答")
    session_store.set_conv_pinned("web:c00", True)
    async with TestClient(server) as client:
        async def head():
            return await (await client.get("/conversations", params={"limit": 20})).json()
        base = await head()
        first = base["tail_versions"]
        assert (await head())["tail_versions"] == first
        session_store.set_title("web:c23", "首行新标题")
        assert (await head())["tail_versions"] == first
        # 总数、第一页和游标不变，第 22/23 行换序也必须使最近/Agent 游标链失效。
        db = session_store._conn()
        with db:
            db.execute("UPDATE turns SET ts=0 WHERE session_key='web:c02'")
        shifted = await head()
        assert shifted["next_cursor"] == base["next_cursor"] and shifted["totals"] == base["totals"]
        assert shifted["tail_versions"]["recent"] != first["recent"]
        assert shifted["tail_versions"]["agent:general"] != first["agent:general"]
        assert shifted["tail_versions"]["pinned"] == first["pinned"]
        session_store.set_conv_pinned("web:c02", True)
        assert (await head())["tail_versions"]["pinned"] != first["pinned"]


def _run_sidebar_state(case):
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行分页状态机")
    static = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static"
    sidebar = (static / "sidebar.js").read_text()
    js = (static / "agents.js").read_text()
    source = sidebar[sidebar.index("function sidebarPageUrl("):sidebar.index("// 用一份 /conversations")]
    source += sidebar[sidebar.index("function reconcileTaskSignals("):sidebar.index("// ── 定时任务:侧边栏固定分组")]
    source += js[js.index("function agentTasks("):js.index("function agentKey(")]
    source += js[js.index("function buildAgentMainRow("):js.index("function openAgentModal(")]
    html = (static / "index.html").read_text()
    source += html[html.index("async function openSearchResult("):html.index("function renderSearchResults(")]
    assert "if(!isDraftConv(conv) && !S.pendingScriptResults?.[conv]) markOpenedSidebarRead(conv);" in html
    subprocess.run([node, "-e", source + r'''
const assert=require('node:assert/strict'), a={id:'a',main_conv:'agent-main'};
const S={convFilter:'active',convs:[],voiceSidebar:{tasks:[]},pendingReview:{},live:{},sidebarPages:{}};
const isChatConversation=()=>false, isChildTask=()=>false, sidebarAgentById=()=>a, sidebarConvLive=c=>!!S.live[c]?.started;
const findConv=conv=>sidebarListRow(conv) || S.searchConvs?.find(c=>c.conv===conv);
const agentOwnsConv=(a,c)=>c!=='agent-main', patchAgentTitles=()=>{}, scheduleConvsRender=()=>{};
const fmtTime=()=>'', el=(_tag,cls)=>({cls,dataset:{},children:[],append(n){this.children.push(n);}});
let reads=[], reply; const api=url=>{reads.push(url);return new Promise(r=>reply=(d,ok=true)=>r({ok,json:async()=>d}));};
const base={filter:'active',next_cursor:'[3,"x"]',conversations:[{conv:'x',pinned:true}],totals:{pinned:1},agent_summary:{a:{unread:3,children:50,working:[]}}};
const wait=()=>new Promise(setImmediate), openConv=markOpenedSidebarRead;
(async()=>{
''' + case + "\n})().catch(e=>{console.error(e);process.exitCode=1;});"], check=True)


def test_scoped_more_and_cross_page_signals():
    _run_sidebar_state(r'''
 setSidebarHead('conversations',base); S.convs=base.conversations;
 assert.equal(agentUnread(a),3); assert.equal(agentWorking(a),false);
 fillSidebarScope('agent',4,'a');fillSidebarScope('agent',4,'a');
 assert.equal(reads.length,1);const q=new URL(reads[0],'http://test').searchParams;
 assert.equal(q.get('agent_id'),'a');assert.equal(q.get('cursor'),base.next_cursor);assert.equal(q.get('scope'),'agent');
 reply({conversations:[{conv:'one',pending_review:true,badge_unread:true}],next_cursor:'[2,"more"]'});await wait();
 assert.equal(agentUnread(a),3); setSidebarReview('one',false);assert.equal(agentUnread(a),2);
 fillSidebarScope('agent',24,'a');assert.equal(reads.length,2);assert.ok(reads[1].includes('more'));
 S.convFilter='archived';S.convs=setSidebarHead('conversations',{...base,filter:'archived'});
 reply({conversations:[{conv:'wrong-filter'}],next_cursor:null});await wait();assert.ok(!S.convs.some(c=>c.conv==='wrong-filter'));
 const task={conv:'off-page',task_id:'run',task_status:'running',task_updated_at:1};
 const v={tasks:[],totals:{pinned:0},filter:'archived',agent_summary:{a:{working:[task],unread:4,children:1}}};
 S.voiceSidebar=v;setSidebarHead('tasks',v);assert.equal(agentWorking(a),true);
 syncSidebarTaskStatus({id:'run',status:'done',updated_at:2},false);assert.equal(agentWorking(a),false);
 setSidebarReview('off-page',true);assert.equal(agentUnread(a),8);
 const stale={tasks:[{...task,task_status:'running',task_updated_at:1}]};reconcileTaskSignals(stale);
 assert.equal(stale.tasks[0].task_status,'done');
 const normal={...base,filter:'archived',agent_summary:{a:{unread:3,children:8,working:[{conv:'very-old'}]}}};
 S.es={readyState:1};setSidebarHead('conversations',normal,0);assert.equal(agentWorking(a),true);
 noteSidebarActivity({type:'done',conv:'very-old'});assert.equal(agentWorking(a),false);
 setSidebarHead('conversations',normal,0);assert.equal(agentWorking(a),false,'迟到的首屏不能覆盖页外完成事件');
''')


def test_search_open_outside_page_respects_local_revision():
    _run_sidebar_state(r'''
 // 搜索第 21 行：旧搜索缓存要被新命中替换；已读先扣一次，POST 完成仅校准所属页。
 const snapshot=()=>({...structuredClone(base),agent_summary:{a:{unread:1,working:[],children:21}}});
 S.convs=setSidebarHead('conversations',snapshot(),S.sidebarRevision);
 S.searchConvs=[{conv:'c21',pending_review:false,title:'旧标题'}];
 const before=S.sidebarRevision, dirty=[]; globalThis.refreshEventSidebar=r=>dirty.push(r.conv);
 await openSearchResult({conv:'c21',agent_id:'a',pending_review:true,title:'新标题'},'');
 assert.equal(S.searchConvs.length,1);assert.equal(S.searchConvs[0].title,'新标题');
 assert.equal(agentUnread(a),0);assert.equal(reads.at(-1),'/conv/read');
 reply({ok:true});await wait();assert.deepEqual(dirty,['c21']);
 S.convs=setSidebarHead('conversations',snapshot(),before);assert.equal(agentUnread(a),0,'在途旧快照不能撤销点击');
 S.live.c21={started:true};assert.equal(agentWorking(a),true);delete S.live.c21;
 S.convs=setSidebarHead('conversations',snapshot(),S.sidebarRevision);assert.equal(agentUnread(a),1,'新快照不能被旧的本地 false 压住');
 const onPage=snapshot();onPage.conversations=[{conv:'c21',agent_id:'a',pending_review:true,badge_unread:true}];
 S.convs=setSidebarHead('conversations',onPage,S.sidebarRevision);assert.equal(S.pendingReview.c21,true);assert.equal(agentUnread(a),1);
''')


def test_open_off_page_agent_main_clears_dot_and_badge():
    _run_sidebar_state(r'''
 const snapshot=(pending,at=S.sidebarRevision)=>{
   const d=structuredClone(base);
   d.agent_summary.a={unread:Number(pending),children:21,working:[],
     main:{conv:a.main_conv,pending_review:pending,badge_unread:pending}};
   S.convs=setSidebarHead('conversations',d,at);
 };
 const hasDot=()=>buildAgentMainRow(a,false).children[0].children.some(n=>n.cls==='reviewdot');
 const refreshes=[]; globalThis.refreshEventSidebar=row=>refreshes.push(row.conv);
 snapshot(true);
 assert.equal(findConv(a.main_conv),undefined);
 assert.equal(hasDot(),true); assert.equal(agentUnread(a),1);
 buildAgentMainRow(a,false).onclick();
 assert.equal(reads.at(-1),'/conv/read');
 assert.equal(hasDot(),false); assert.equal(agentUnread(a),0);
 const inflight=S.sidebarRevision;
 snapshot(true,inflight);
 assert.equal(hasDot(),false); assert.equal(agentUnread(a),0);
 reply({}); await wait();
 assert.deepEqual(refreshes,[a.main_conv]);
 snapshot(true,inflight);
 assert.equal(hasDot(),false); assert.equal(agentUnread(a),0);
 snapshot(false);
 assert.equal(hasDot(),false); assert.equal(agentUnread(a),0);
 snapshot(true); // 更新的未读消息不能被旧的已读确认压住。
 assert.equal(hasDot(),true); assert.equal(agentUnread(a),1);
 buildAgentMainRow(a,false).onclick(); const first=reply;
 buildAgentMainRow(a,false).onclick();
 first({},false); await wait(); snapshot(true);
 assert.equal(hasDot(),false); assert.equal(agentUnread(a),0);
 reply({},false); await wait();
 assert.deepEqual(refreshes,[a.main_conv,a.main_conv,a.main_conv],'重复打开时最后失败的请求也要校准');
 snapshot(true);
 assert.equal(hasDot(),true); assert.equal(agentUnread(a),1);
''')


def test_unchanged_scoped_pages_stay_loaded_across_head_reads():
    _run_sidebar_state(r'''
 // 100 行展开后，首屏元数据改变但尾部相同，不重新发 4 次分组读取。
 const row=n=>({conv:'r'+n,key:'r'+n,last_ts:101-n,agent_id:'a'});
 const head={...base,next_cursor:'20',conversations:Array.from({length:20},(_,i)=>row(i)),tail_versions:{'agent:a':'v1'},agent_summary:{a:{unread:0,working:[],children:100}}};
 S.convs=setSidebarHead('conversations',head,S.sidebarRevision);
 for(let n=20;n<100;n+=20){
   fillSidebarScope('agent',100,'a');assert.equal(new URL(reads.at(-1),'http://test').searchParams.get('cursor'),String(n));
   // 首屏复读发生在「更多」在途期间，也不能丢掉该请求。
   S.convs=setSidebarHead('conversations',structuredClone(head),S.sidebarRevision);
   reply({conversations:Array.from({length:20},(_,i)=>row(n+i)),next_cursor:n===80?null:String(n+20)});await wait();
 }
 assert.equal(S.convs.length,100);assert.equal(reads.length,4);
 for(let k=0;k<3;k++){
   const next=structuredClone(head);next.conversations[0].title='首行改名'+k;
   S.convs=setSidebarHead('conversations',next,S.sidebarRevision);fillSidebarScope('agent',100,'a');
   assert.equal(S.convs.length,100);assert.equal(S.convs[0].title,'首行改名'+k);
 }
 assert.equal(reads.length,4,'未变更的分组页不能重拉');
 S.convs=setSidebarHead('conversations',{...head,tail_versions:{'agent:a':'v2'}},S.sidebarRevision);
 assert.equal(S.convs.length,20);fillSidebarScope('agent',100,'a');assert.equal(reads.length,5);
 reply({conversations:[row(99),row(55)],next_cursor:null});await wait();assert.deepEqual(S.convs.slice(-2).map(r=>r.conv),['r55','r99']);
''')


def test_last_off_page_worker_turns_avatar_off():
    _run_sidebar_state(r'''
 // 25 个页外 running，全程不依赖再次请求：剩最后一个仍亮，最后终态到达才灭；迟到快照不能点亮。
 const many={tasks:[],filter:'active',totals:{},agent_summary:{a:{unread:0,children:25,working_count:25,
   working:Array.from({length:20},(_,i)=>({conv:'t'+i,task_id:'t'+i,task_status:'running',task_updated_at:1})),
   working_extra:Array.from({length:5},(_,i)=>['t'+(i+20),'t'+(i+20),1,'running',0,0])}}};
 const install=()=>{const d=structuredClone(many);d.tasks=setSidebarHead('tasks',d,S.sidebarRevision);reconcileTaskSignals(d);S.voiceSidebar=d;};
 install();for(let n=0;n<25;n++){assert.equal(agentWorking(a),true);syncSidebarTaskStatus({id:'t'+n,status:'done',updated_at:2},false);}
 assert.equal(agentWorking(a),false);install();assert.equal(agentWorking(a),false);
''')


def test_reads_share_inflight_and_refresh_once_after_change():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 验证共享在途读取")
    source = (Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/sidebar.js").read_text()
    js = source[source.index("const sidebarReads="):source.index("function sidebarPageUrl(")]
    script = js + r'''
const assert=require("node:assert/strict"), S={token:"fixture",cronJobs:[{conv:"cron"}]};
const calls=[], loadCronSidebar=()=>calls.push("cron"), loadVoiceSidebar=()=>calls.push("task"), loadConvs=()=>calls.push("conv");
const findConv=conv=>conv==="task-row"?{task_id:"t"}:null;
(async()=>{
  let gate, runs=0;const read=async()=>{runs++;if(runs===1) await new Promise(r=>gate=r);};
  const a=coalesceSidebarRead("active",read);await Promise.resolve();
  assert.equal(coalesceSidebarRead("active",read),a);
  coalesceSidebarRead("active",read,true);coalesceSidebarRead("active",read,true);
  await coalesceSidebarRead("archived",async()=>42);gate();await a;assert.equal(runs,2);
  await assert.rejects(coalesceSidebarRead("error",async()=>{throw Error("失败")}));
  assert.equal(await coalesceSidebarRead("error",async()=>42),42);
  for(const e of [{conv:"session:ordinary"},{conv:"cron"},{conv:"task-row"},{conv:"session:x",job_id:"job"}]) refreshEventSidebar(e);
  assert.deepEqual(calls,["conv","cron","task","cron"]);
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    subprocess.run([node, "-e", script], check=True)


@pytest.mark.parametrize("status", [200, 401, 503])
def test_sidebar_boot_parallel_reads_respect_auth_and_ignore_cached_activity(status):
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行侧栏启动逻辑")
    static = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static"
    core = (static / "app-core.js").read_text()
    source = core[core.index("async function api("):core.index("function setServiceState(")]
    source += core[core.index("let sidebarBoot;"):core.index('$("#loginBtn").onclick')]
    script = source + r'''
const assert=require('node:assert/strict'), status=Number(process.argv[1]);
const S={token:'test',convFilter:'all',agents:[]}, elements={}, $=k=>k==='#bootSkip'?null:elements[k]??={style:{},classList:{add(){}}};
let cachedPage, streamOpened=false, agentLoads=0;
const localStorage={getItem:k=>k==='vococo_token'?'test':null,setItem(){}};
const document={readyState:'interactive'}, location={search:''};
const page={filter:'all',totals:{recent:1},main:{},conversations:[{conv:'a'}],agent_summary:{general:{working:[{conv:'a'}]}}};
const sidebarPageUrl=k=>k==='tasks'?'/voice/sidebar':'/conversations';
const idbGet=async k=>k==='convs'?page:[{id:'general',name:'总助理'}];
const applyConvs=d=>{if(d!==page) cachedPage=d;};
const setServiceState=s=>S.serviceState=s, clearWrap=()=>{}, idbSet=()=>{}, renderConvs=()=>{};
const loadExpanded=()=>S.expanded=new Set(), prefetchHistories=()=>{}, initPush=()=>{}, connectTaskStreamOnce=()=>{};
const openCallView=()=>Promise.resolve(), updateFilterBtn=()=>{}, initVoiceSelect=()=>{};
const loadPrefs=()=>{}, loadProjects=()=>{}, loadCommands=()=>{}, loadVoiceOmniConfig=()=>{}, loadCronSidebar=()=>{};
const prefetchAgentList=request=>request('/agents');
const loadAgents=async r=>{assert.equal((await r).status,200); agentLoads++;};
const loadVoiceSidebar=()=>{};
S.tabLastFetch={};
const pending=new Map();
const fetch=(url,opts)=>new Promise(resolve=>pending.set(url,{resolve,opts}));
const connect=()=>{streamOpened=true;};
(async()=>{
  const previous=api('/old').catch(error=>error.name);
  const boot=tryEnter();
  assert.deepEqual([...pending.keys()],['/old','/conversations','/agents']);
  const agents=pending.get('/agents'); agents.resolve({ok:true,status:200});
  pending.get('/old').resolve({status:401});
  assert.equal(await previous,'AbortError');
  await new Promise(setImmediate);
  assert.equal(streamOpened,false); assert.equal(agentLoads,0);
  assert.equal(cachedPage.totals,null); assert.equal(S.serviceState,'cached');
  pending.get('/conversations').resolve({ok:status===200,status,json:async()=>page});
  await boot; await new Promise(setImmediate);
  assert.equal(streamOpened,status===200);
  assert.equal(agentLoads,Number(status===200));
  if(status!==200) assert.equal(agents.opts.signal.aborted,true);
  if(status===401){assert.equal($('#app').hidden,true);assert.equal(S.sidebarAgentCache.length,0);}
  if(status===503) assert.equal(S.serviceState,'offline');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    subprocess.run([node, "-e", script, str(status)], check=True, timeout=10)


def test_agent_boot_prefetch_falls_back_and_cannot_overwrite_new_read():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行 Agent 列表预取")
    static = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static/agents.js"
    source = static.read_text()
    script = source[source.index("let agentListRequest="):source.index("function agentById(")] + r'''
const assert=require('node:assert/strict'), S={token:'test'};
const patchAgentTitles=()=>{}, renderConvs=()=>{}, syncAgentHeader=()=>{}, renderProjSelChip=()=>{};
const writes=[], idbSet=(k,data)=>writes.push(data);
const response=name=>({ok:true,json:async()=>({agents:[{id:'a',name,permission:'full'}]})});
let apiReads=0;
const api=async()=>{apiReads++;return response('新身份');};
(async()=>{
  let deliverOld;
  const old=prefetchAgentList(()=>new Promise(resolve=>deliverOld=resolve));
  const loading=loadAgents(old);
  await loadAgents();
  deliverOld(response('旧身份')); await loading;
  assert.equal(S.agents[0].name,'新身份'); assert.equal(writes.length,1);
  assert.equal('permission' in writes[0][0],false);
  await loadAgents(prefetchAgentList(()=>Promise.reject(Error('网络断开'))));
  assert.equal(S.agentListState,'ready'); assert.equal(apiReads,2);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    subprocess.run([node, "-e", script], check=True, timeout=10)
