"""执行真实 workbench.js；用可控的响应顺序和时钟验证快照，而不依赖后端或浏览器。"""
import shutil
import subprocess
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "vococo/gateway/adapters/web_static/workbench.js"
HARNESS = """
const assert = require('node:assert/strict');
const noop = () => {}, vococoLazy = {ready: noop};
const localStorage = {getItem: noop}, sessionStorage = {getItem: noop, setItem: noop};
const document = {addEventListener: noop, getElementById: () => null};
const window = {addEventListener: noop};
const view = {addEventListener: noop}, overview = {hidden:true, addEventListener: noop}, chat = {}, S = {};
const $ = sel => ({'#workbenchView': view, '#automationView': overview, '#chatMain': chat})[sel];
const closeApMenu = noop;
const closeCallView = noop, navRecord = noop, closeSidebar = noop, renderConvs = noop;
let now = 0, paints = 0;
Date.now = () => now;
const calls = [];
function api(path, options){
  return new Promise((resolve, reject) => calls.push({path, options, reject,
    reply: (data, ok = true) => resolve({ok, json: async () => data})}));
}
const flush = () => new Promise(resolve => setImmediate(resolve));
const snapshot = title => ({projects: [], tasks: [{id:'t', title}]});
"""


def run_js(scenario, extra_script=''):
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node 执行工作台前端逻辑")
    script = HARNESS + SCRIPT.read_text(encoding="utf-8") + extra_script + """
renderWorkbench = () => {paints++};
const timer = setTimeout(() => {throw Error('等待中的请求未完成')}, 3000);
(async () => {
""" + scenario + "\n})().finally(() => clearTimeout(timer));"
    result = subprocess.run([node, "-"], input=script, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_separate_automation_view_reuses_snapshot_and_does_not_reopen_after_switch():
    run_js("""
renderAutomationWorkbench = noop; document.querySelectorAll = () => []; document.querySelector = () => null;
window.closeAutomationWorkbench=closeAutomationWorkbench;
const data={jobs:[{id:'x',agent_id:'a'}], agents:[{id:'a'}]};
let located=[]; awbLocateJob=id=>located.push(id);
const first=openAutomationWorkbench(), next=openAutomationWorkbench();
assert.deepEqual(calls.map(x=>x.path), ['/workbench/automation?view=compact']);
calls[0].reply(data); await Promise.all([first,next]);
assert.equal(view.hidden,true); assert.equal(overview.hidden,false); assert.equal(S.sideTab,'cron');
closeAutomationWorkbench(); now=29999;
await openAutomationWorkbench('x'); assert.equal(calls.length,1); assert.deepEqual(located,['x']);
now=30000; const stale=openAutomationWorkbench('x'); const tasks=openWorkbench(); refreshAutomationWorkbench();
calls[1].reply(data); calls[2].reply(snapshot('原工作台任务')); await Promise.all([stale,tasks]);
assert.equal(overview.hidden,true); assert.equal(view.hidden,false); assert.deepEqual(located,['x']);
const fresh=openAutomationWorkbench('x'); assert.equal(calls.length,4);
calls[3].reply(data); await fresh; assert.deepEqual(located,['x','x']);
const missingFromCache=openAutomationWorkbench('new');
const refreshed=refreshAutomationWorkbench();
calls[4].reply(data); await missingFromCache; assert.deepEqual(located,['x','x']);
calls[5].reply({...data,jobs:[...data.jobs,{id:'new',agent_id:'a'}]});
await refreshed; assert.deepEqual(located,['x','x','new']);
""", SCRIPT.with_name('automation-workbench.js').read_text(encoding='utf-8'))


def test_reopen_shares_reads_and_empty_snapshot_expires():
    run_js("""
const first = openWorkbench(), again = openWorkbench();
assert.deepEqual(calls.map(x => x.path), ['/workbench']);
calls[0].reply({projects: [], tasks: []}); await Promise.all([first, again]);
assert.equal(paints, 1);
closeWorkbench(); now = 29999; await openWorkbench(); assert.equal(calls.length, 1);
now = 30000; const retry = openWorkbench(), tab = refreshWorkbenchDataIfStale();
assert.equal(calls.length, 2); closeWorkbench();
const lastPaint = paints; calls[1].reply(snapshot('外部更新')); await Promise.all([retry, tab]);
assert.equal(workbenchTask('t').title, '外部更新'); assert.equal(paints, lastPaint);
await openWorkbench(); assert.equal(calls.length, 2); assert.equal(view.hidden, false);
""")


def test_failed_or_malformed_refresh_preserves_snapshot_and_retries():
    run_js("""
const first = openWorkbench(); calls[0].reply(snapshot('有效')); await first;
now = 30000;
for(const fail of [c => c.reply(snapshot('错误'), false), c => c.reply({tasks:[]}), c => c.reject(Error())]){
  const count = calls.length, retry = openWorkbench(); assert.equal(calls.length, count+1);
  fail(calls.at(-1)); await retry; assert.equal(workbenchTask('t').title, '有效');
}
const ok = openWorkbench(); calls.at(-1).reply(snapshot('已恢复')); await ok;
assert.equal(workbenchTask('t').title, '已恢复');
""")


def test_delete_invalidates_both_snapshots_and_obsolete_get_cannot_resurrect_task():
    run_js("""
WB.view = 'trash'; const first = openWorkbench();
calls[0].reply(snapshot('待删除')); calls[1].reply({tasks:[]}); await first;
now = 30000; const old = openWorkbench();
const deletion = deleteWorkbenchTask('t');
const current = openWorkbench(), concurrent = openWorkbench();
assert.deepEqual(calls.map(x => x.path), ['/workbench','/workbench/trash','/workbench','/workbench/trash','/workbench/tasks/delete']);
assert.equal(WB_DATA.tasks.length, 0);
calls[4].reply({ok:true}); await deletion; await flush(); assert.equal(calls.length, 7);
calls[5].reply({tasks:[], projects:[]}); calls[6].reply({tasks:[{id:'t'}]});
await Promise.all([current, concurrent]);
calls[2].reply(snapshot('旧任务')); calls[3].reply({tasks:[]}); await old;
assert.equal(WB_DATA.tasks.length, 0); assert.equal(WB_TRASH.tasks[0].id, 't');
await openWorkbench(); assert.equal(calls.length, 7);
""")


def test_refresh_preserves_edit_in_debounce_window():
    run_js("""
const first = openWorkbench(); calls[0].reply(snapshot('原文')); await first;
now = 30000; const reading = openWorkbench();
workbenchTask('t').title = '输入中'; workbenchScheduleFieldFlush({dataset:{editTitle:'t'}});
calls[1].reply({projects:[], tasks:[{id:'t', title:'原文', detail:'服务端新备注'}]}); await reading;
assert.equal(workbenchTask('t').title, '输入中'); assert.equal(workbenchTask('t').detail, '服务端新备注');
workbenchCancelFieldFlush('t', 'title');
""")


def test_project_write_only_expires_main_snapshot_and_waits_for_all_writes():
    run_js("""
WB.view = 'trash'; const first = openWorkbench();
calls[0].reply({projects:[{id:'p', name:'旧名'}], tasks:[]}); calls[1].reply({tasks:[]}); await first;
const rename = renameWorkbenchProject('p', '新名'), refresh = openWorkbench();
const save = persistWorkbenchTask('t', {title:'修改'}, null), again = openWorkbench();
assert.equal(calls[3].options.keepalive, true);
calls[2].reply({project:{id:'p', name:'新名'}}); await rename; await flush(); assert.equal(calls.length, 4);
calls[3].reply({task:{id:'t'}}); await save; await flush();
assert.deepEqual(calls.slice(4).map(c => c.path), ['/workbench']);
calls[4].reply(snapshot('已校准')); await Promise.all([refresh, again]);
assert.equal(workbenchTask('t').title, '已校准');
""")
