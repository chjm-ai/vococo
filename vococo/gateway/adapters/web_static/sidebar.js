"use strict";
// 2026-08-14 从 index.html 拆出(前端模块化):项目 Git 状态 / 会话列表 renderConvs / 历史预热 / 项目 / 语音任务与定时任务分组 / cron 弹窗。
// 与内联脚本同属全局作用域(无构建步骤),加载顺序见 index.html。

// ── 项目 Git 状态 ─────────────────────────────────────────────────────────
// 顶栏那颗 ⎇ 按钮:仅项目会话显示;点开弹层看改动明细
function gitDotClass(d){ return (d.dirty>0||d.remote_pending>0||d.main_status?.pending>0||d.unavailable>0) ? "gdot-warn" : "gdot-ok"; }
function gitTotalsLabel(d){
  let s='<span class="gdot '+gitDotClass(d)+'"></span>⎇ '+d.repo_count+' 仓库 · '+d.dirty+' 文件';
  if(d.added||d.removed) s+=' <span class="gadd">+'+d.added+'</span> <span class="gdel">-'+d.removed+'</span>';
  if(d.remote_pending) s+=' <span class="gahb">远端待合 '+d.remote_pending+'</span>';
  if(d.remote_unknown) s+=' <span class="gwarn">· '+d.remote_unknown+' 个远端待查</span>';
  if(d.unavailable) s+=' <span class="gwarn">· '+d.unavailable+' 待查</span>';
  return s;
}
function gitSingleRepoLabel(row){
  const ready=row.state==='ready';
  const branch=ready?'<span class="git-repo-branch">· '+esc(row.branch.replace(/^vococo\//, ''))+'</span>':'';
  const scope=row.scope==='shared'?'共享 · ':'';
  const state=ready ? (row.dirty ? row.dirty+' 文件' : '干净') : gitRepoState(row);
  const pending=row.main_status?.pending;
  const commits=!ready ? '' : pending>0 ? ' <span class="gahb">远端待合 '+pending+'</span>'
    : pending==null ? ' <span class="gwarn">远端待查</span>' : '';
  return '<span class="gdot '+(ready?gitDotClass(row):'gdot-warn')+'"></span><span class="git-repo-label">'+
    '<span class="git-repo-name">⎇ '+esc(row.name)+'</span>'+branch+'</span>'+
    '<span class="git-repo-state">'+scope+state+commits+'</span>';
}
function gitBtnLabel(d){
  if(d.repositories) return d.repositories.length===1 ? gitSingleRepoLabel(d.repositories[0]) : gitTotalsLabel(d);
  let s='<span class="gdot '+gitDotClass(d)+'"></span>⎇ '+esc(d.branch.replace(/^vococo\//, ""));
  if(d.unmerged) s+=' <span class="gahb">本地主分支之外 '+d.unmerged+'</span>';
  if(d.dirty) s+=' •'+d.dirty;
  if(d.added||d.removed){
    s+=' <span style="color:var(--ok-fg)">+'+d.added+'</span>'
      +' <span style="color:var(--err-fg)">-'+d.removed+'</span>';
  }
  return s;
}
// 定仓完成时会补查一次；较早的空响应不能覆盖仓库已就绪的结果。
let gitRequestSeq=0;
async function fetchGitStatus(conv){
  if(S.conv!==conv) return null;
  const seq=++gitRequestSeq;
  try{
    const r=await api("/conv/git?conv="+encodeURIComponent(conv));
    if(!r.ok) return null;
    const d=await r.json();
    if(S.conv!==conv || seq!==gitRequestSeq) return null;
    S.git=d; return d;
  }catch(e){ return null; }
}
function applyGitBtn(d){
  const btn=$("#convGit"), pbtn=$("#convProjName");
  if(!d || !d.is_project){ btn.hidden=true; pbtn.hidden=true; return; }
  if(d.isolated_git){
    pbtn.hidden=true;
    btn.classList.remove("single-repo", "multi-repo");
    btn.classList.toggle("dirty", d.state!=='ready'||d.dirty>0);
    btn.title="隔离 Git 状态，仅检查部分已追踪文件";
    btn.textContent=d.state!=='ready'?'⎇ 状态不可用':d.dirty?'⎇ '+d.dirty+' 个已追踪文件':'⎇ 未发现已追踪改动';
    btn.hidden=false;
    return;
  }
  pbtn.textContent=d.name; pbtn.hidden=!!d.repositories;
  const single=d.repositories?.length===1 ? d.repositories[0] : null;
  btn.classList.toggle("multi-repo", !!d.repositories);
  btn.classList.toggle("single-repo", !!single);
  btn.title=single ? [single.name, single.branch, gitRepoState(single),
    single.scope==='shared'?'共享目录，可能包含其他会话改动':'当前会话副本'].filter(Boolean).join(' · ')
    : d.repositories ? '代码变化：'+d.repo_count+' 个仓库，'+d.dirty+' 个文件，远端待合 '+(d.remote_pending||0)+(d.remote_unknown?'（另有 '+d.remote_unknown+' 个远端待查）':'')+(d.unavailable?'，'+d.unavailable+' 个仓库未计入汇总':'')+(d.repositories.some(row=>row.scope==='shared')?'；含共享目录，可能包含其他会话改动':'') : '项目 Git 状态';
  if(!d.repositories && (!d.is_repo||d.error)){ btn.hidden=false; btn.textContent=d.error?'⎇ 读取失败':'⎇ 非 git 仓库'; return; }
  btn.hidden=false; btn.innerHTML=gitBtnLabel(d); btn.classList.toggle("dirty", (d.dirty>0)||(d.unmerged>0)||(d.unavailable>0));
}
// 切会话先隐藏状态；无仓库的会话不用闪现加载按钮。
function resetGitBtn(){
  ++gitRequestSeq;
  S.git=null;
  $("#gitPop").replaceChildren();
  const btn=$("#convGit"), pbtn=$("#convProjName");
  $("#gitPop").hidden=true; $("#projPop").hidden=true;
  btn.hidden=true; btn.classList.remove("dirty", "single-repo", "multi-repo");
  btn.title="项目 Git 状态"; btn.textContent=""; pbtn.hidden=true;
}
async function refreshGit(conv){
  const d=await fetchGitStatus(conv);
  if(d) applyGitBtn(d);
}
// 切会话的辅助读取(见 openConv):停留 ms 毫秒后才跑,期间又切走就作废。
// 只作废前端触发的读取,不涉及任何写操作。
var _convAuxTimer=null, _convAuxSeq=0;
function scheduleConvAux(conv, ms, run){
  const seq=++_convAuxSeq;
  clearTimeout(_convAuxTimer);
  _convAuxTimer=setTimeout(()=>{ if(seq===_convAuxSeq && S.conv===conv) run(); }, ms);
}
// 悄悄刷新:不重置按钮文字、不关已开着的弹层——供"打开弹层"和"这一轮任务跑完"两处调用,
// 避免每次都用加载态闪一下,也避免打断用户正在看的弹层内容
async function refreshGitQuiet(conv){
  const d = await fetchGitStatus(conv);
  if(!d) return;
  applyGitBtn(d);
  if(!$("#gitPop").hidden) renderGitPop();
}
// 项目名 pill:点开看完整路径(project_path 是仓库根,不是本会话的 worktree cwd)
function renderProjPop(){
  const d=S.git, pop=$("#projPop");
  if(!d || !d.is_project){ pop.hidden=true; return; }
  pop.innerHTML='<div class="ppath">'+esc(d.project_path||d.path||"")+'</div>';
}
$("#convProjName").onclick=e=>{ e.stopPropagation(); const p=$("#projPop"), opening=p.hidden;
  closeHeaderPopovers(opening ? p : null);
  if(opening){ renderProjPop(); p.hidden=false; } };
document.addEventListener("click", e=>{ const b=$("#projBox"); if(b && !b.contains(e.target)) $("#projPop").hidden=true; });
// 改动文件按状态分组(M/A/D/未跟踪/其他),超过后端截断上限(60)时提示还有多少没显示
function renderGitFiles(d){
  if(!d.dirty) return '<div class="gclean">✓ 工作区干净</div>';
  const groups=[["未跟踪",[]],["新增",[]],["已修改",[]],["已删除",[]],["其他",[]]];
  for(const f of d.files){
    const x=(f.x||"").trim();
    let idx=4;
    if(x==="??") idx=0; else if(x.includes("A")) idx=1; else if(x.includes("M")) idx=2; else if(x.includes("D")) idx=3;
    groups[idx][1].push(f);
  }
  let html='<div class="gfiles">';
  for(const [label,list] of groups){
    if(!list.length) continue;
    html+='<div class="ggrp">'+label+'</div>'
      +list.map(f=>'<div class="gf"><span class="gx">'+esc((f.x||"").trim()||"?")+'</span><span class="gp">'+esc(f.path)+'</span></div>').join("");
  }
  html+='</div>';
  const hidden=d.dirty-d.files.length;
  if(hidden>0) html+='<div class="gmore">另有 '+hidden+' 个文件未显示</div>';
  return html;
}
function gitRepoState(d){
  if(d.state==='uninitialized') return '未初始化';
  if(d.state!=='ready') return '读取失败';
  const main=d.main_status;
  const pending=main?.pending;
  return (d.dirty?d.dirty+' 文件':'干净')+(pending>0?' · 远端待合 '+pending:pending==null?' · 远端待查':'')+
    (main?.behind?' · 原仓落后 '+main.behind:'');
}
function renderGitMain(d){
  const main=d.main_status;
  if(!main) return '<div class="gmore">没有可用的远端主分支快照</div>';
  const pending=main.pending==null?'未知':main.pending+' 个提交';
  const local=main.ahead||main.behind?[main.ahead?'领先 '+main.ahead:'',main.behind?'落后 '+main.behind:''].filter(Boolean).join('、'):'已对齐';
  const action=main.sync_command ? '<button type="button" class="git-sync-btn" data-git-sync>复制快进命令</button>' :
    main.behind && main.sync_blocker ? '<div class="gmore">'+esc(main.sync_blocker)+'</div>' : '';
  return '<div class="gmore">尚未进入 '+esc(main.ref)+'：'+pending+'</div>'+
    '<div class="gmore">原仓本地 '+esc(main.branch)+'：'+local+'（按最近获取的远端版本）</div>'+action;
}
function renderGitRepository(d, open){
  const ready=d.state==='ready';
  const scope=d.scope==='shared'?'共享目录':'当前会话副本';
  const branch='<span class="grepo-branch">'+scope+(ready?' · ⎇ '+esc(d.branch):'')+'</span>';
  const lines=ready&&(d.added||d.removed)?'<span class="gadd">+'+d.added+'</span> <span class="gdel">-'+d.removed+'</span>':'';
  const status=ready?'': ' gwarn';
  const detail=ready ? renderGitFiles(d) : '<div class="gempty gwarn">'+(d.state==='uninitialized'?scope+'尚未初始化，未计入汇总':'无法读取'+scope+'，未计入汇总')+'</div>';
  const main=ready?renderGitMain(d):'';
  const upstream=ready&&(d.ahead||d.behind)?'<div class="gmore">会话分支相对自身上游 ↑'+d.ahead+' ↓'+d.behind+'</div>':'';
  return '<details class="grepo" data-repo="'+esc(d.project_path)+'"'+(open?' open':'')+'><summary>'+
    '<span class="grepo-name">'+esc(d.name)+branch+'</span><span class="grepo-stat'+status+'">'+gitRepoState(d)+(lines?'<br>'+lines:'')+'</span></summary>'+
    '<div class="grepo-body"><div class="gsub">'+esc(d.project_path)+'</div>'+
    (d.path&&d.scope!=='shared'?'<div class="gsub">会话副本：'+esc(d.path)+'</div>':'')+detail+main+upstream+'</div></details>';
}
function renderGitRepositories(d, pop){
  const hadList=!!pop.querySelector('.grepos');
  const expanded=new Set(Array.from(pop.querySelectorAll('details[open]'), node=>node.dataset.repo));
  const changed=row=>row.dirty>0||row.main_status?.pending>0||row.main_status?.behind>0;
  const rows=[...d.repositories].sort((a,b)=>Number(changed(b))-Number(changed(a)));
  pop.innerHTML='<div class="gph"><span class="gbr">代码变化</span></div>'+
    (d.unavailable?'<div class="gmore gwarn">'+d.unavailable+' 个仓库未计入汇总</div>':'')+
    '<div class="grepos">'+rows.map((row,i)=>renderGitRepository(row,hadList?expanded.has(row.project_path):i===0&&changed(row))).join('')+'</div>';
}
function renderGitPop(){
  const d=S.git, pop=$("#gitPop");
  if(!d || !d.is_project){ pop.hidden=true; return; }
  pop.classList.toggle('multi-repo', !!d.repositories);
  if(d.isolated_git){
    const detail=d.state!=='ready'?'<div class="gempty gwarn">当前会话副本无法安全读取</div>'
      :d.dirty?renderGitFiles(d):'<div class="gempty">检查范围内未发现改动</div>';
    pop.innerHTML='<div class="gph"><span class="gbr">隔离 Git 状态</span></div>'+detail+
      '<div class="gmore">仅检查已追踪文件，不含私密路径、未跟踪文件和子模块；原仓和远端状态未检查。</div>';
    return;
  }
  if(d.repositories){ renderGitRepositories(d,pop); return; }
  if(d.error){ pop.innerHTML='<div class="gempty gwarn">Git 状态读取失败</div>'; return; }
  if(!d.is_repo){ pop.innerHTML='<div class="gph"><span class="gbr">'+esc(d.name)+'</span></div>'+
    '<div class="gempty">该项目目录不是 git 仓库</div>'; return; }
  const ah=[]; if(d.ahead) ah.push("↑"+d.ahead); if(d.behind) ah.push("↓"+d.behind);
  const summary = d.dirty
    ? '<div class="gsum">'+d.dirty+' 个文件有改动 · <span style="color:var(--ok-fg)">+'+d.added+'</span> <span style="color:var(--err-fg)">-'+d.removed+'</span></div>'
    : '';
  pop.innerHTML=
    '<div class="gph"><span class="gbr"><span class="gdot '+gitDotClass(d)+'"></span>⎇ '+esc(d.branch)+'</span>'+(ah.length?'<span class="gah">'+ah.join(" ")+'</span>':'')+'</div>'+
    '<div class="gsub">'+esc(d.path)+'</div>'+
    summary+
    renderGitFiles(d);
}
$("#convGit").onclick=e=>{ e.stopPropagation(); const p=$("#gitPop"), opening=p.hidden;
  closeHeaderPopovers(opening ? p : null);
  if(opening){ renderGitPop(); p.hidden=false; refreshGitQuiet(S.conv); } };
$("#gitPop").addEventListener("click", async e=>{
  const button=e.target.closest("[data-git-sync]");
  if(!button || button.disabled) return;
  e.stopPropagation();
  const source=button.closest("details").dataset.repo;
  const command=S.git?.repositories?.find(repo=>repo.project_path===source)?.main_status?.sync_command;
  if(!command) return;
  try{
    await navigator.clipboard.writeText(command);
    button.textContent="已复制，请在终端执行";
  }catch(err){
    prompt("复制命令后，在没有其他 Git 操作时到终端执行：", command);
  }
});
document.addEventListener("click", e=>{ const b=$("#gitBox"); if(b && !b.contains(e.target)) $("#gitPop").hidden=true; });

// ── 会话列表 ─────────────────────────────────────────────────────────────
function fmtTime(ts){ if(!ts) return ""; const d=new Date(ts*1000), n=new Date();
  const sameDay=d.toDateString()===n.toDateString();
  return sameDay ? d.toTimeString().slice(0,5) : (d.getMonth()+1)+"/"+d.getDate(); }
async function loadPrefs(){
  try{
    const r = await api("/prefs"); const p = await r.json();
    // 服务端有明确值才覆盖本地;null = 不动(本地 localStorage 是当前设备的主)
    if(p.theme && ["light","dark"].includes(p.theme) && p.theme !== localStorage.getItem("vococo_theme")){
      document.documentElement.setAttribute("data-theme", p.theme);
      try{ localStorage.setItem("vococo_theme", p.theme); }catch(e){}
      syncTheme();
    }
    if(p.conv_filter){
      // 首屏那次 /conversations 是在偏好加载出来前发的(见 tryEnter),用的是
      // localStorage 缓存的旧值或"all"兜底;这里服务端值一旦跟当下不一致,
      // 补拉一次按真实 filter 瘦身的数据,不能只是原地改 S.convFilter 不刷新。
      const changed = p.conv_filter !== S.convFilter;
      S.convFilter = p.conv_filter;
      try{ localStorage.setItem("vococo_conv_filter", p.conv_filter); }catch(e){}
      if(changed) await loadConvs();
    }
  }catch(e){}
}
// ── 当前会话的任务树：只用持久化快照，事件仅触发节流刷新 ────────────────
const taskTree = (()=>{
  let conv=null, generation=0, timer=null, busy=false, dirty=false, snapshot=null, rendered="";
  const expanded=new Map();
  const states={queued:"排队中",running:"运行中",waiting_children:"等待子任务",done:"已完成",failed:"失败",cancelled:"已取消"};
  const receipts={pending:"待回传",delivered:"已回传",processed:"已处理"};
  const panel=()=>$("#taskTree");
  function button(label, key, action){
    const node=el("button","task-tree-action"); node.type="button"; node.textContent=label;
    node.dataset.treeFocus=key; node.onclick=action; return node;
  }
  function disclosure(key, label){
    const node=el("details", "task-tree-branch"), summary=el("summary");
    node.dataset.treeKey=key; node.open=expanded.get(conv+":"+key)!==false;
    summary.textContent=label; summary.dataset.treeFocus=key; node.append(summary); return node;
  }
  function openTask(task, parent){
    if(!findConv(task.session_key)) S.searchConvs.push({conv:task.session_key,title:task.title,
      agent_id:task.agent_id,relation:"child",parent_session_key:parent});
    openConv(task.session_key);
  }
  function taskNode(task, parent){
    const item=el("li","task-tree-node"), row=el("div","task-tree-row"); item.dataset.taskId=task.id;
    const title=el("span","task-tree-title"); title.textContent=task.title||"未命名任务"; row.append(title);
    const status=el("span","task-tree-status"); status.dataset.status=task.status;
    status.textContent=states[task.status]||task.status||"未知状态"; row.append(status); item.append(row);
    const agent=(S.agents||[]).find(a=>a.id===task.agent_id);
    const meta=[agent?.name||task.agent_id,task.model,receipts[task.receipt_state]].filter(Boolean);
    if(meta.length){ const text=el("div","task-tree-meta"); text.textContent=meta.join(" · "); item.append(text); }
    if(task.progress_note){ const note=el("div","task-tree-note"); note.textContent=task.progress_note; item.append(note); }
    if(task.session_key) item.append(button("查看子会话", "open:"+task.id, ()=>openTask(task,parent)));
    if(task.children?.length){
      const branch=disclosure("node:"+task.id,"子任务（"+task.children.length+"）");
      branch.append(taskList(task.children,task.session_key)); item.append(branch);
    }
    return item;
  }
  function taskList(tasks, parent){
    const list=el("ul","task-tree-list");
    for(const task of tasks) list.append(taskNode(task,parent));
    return list;
  }
  function parentLink(key){
    return button("返回父任务", "parent", ()=>openConv(key.replace(/^web:/,"")));
  }
  async function stopTree(){
    const target=conv;
    try{
      const response=await api("/abort",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv:target})});
      if(!response.ok) throw new Error("abort failed");
      const result=await response.json();
      if(!result.stopped) throw new Error("not stopped");
      if(conv===target) schedule();
    }catch(e){ if(conv===target) render(snapshot,"任务树停止失败，请重试"); }
  }
  function render(data, error=""){
    const box=panel(), signature=JSON.stringify([data,error]);
    if(signature===rendered) return;
    rendered=signature;
    const focus=box.contains(document.activeElement) ? document.activeElement.dataset.treeFocus : null;
    for(const node of box.querySelectorAll("details")) expanded.set(conv+":"+node.dataset.treeKey,node.open);
    box.replaceChildren();
    const parent=data?.parent_session_key || findConv(conv)?.parent_session_key;
    if(parent) box.append(parentLink(parent));
    if(data?.children?.length){
      const root=disclosure("root","任务树（"+data.children.length+"）");
      root.append(taskList(data.children,data.session_key)); box.append(root);
      if(["active","waiting","claimed"].includes(data.state)) box.append(button("停止整个任务树", "stop", stopTree));
    }
    if(error){
      const note=el("span","task-tree-error"); note.setAttribute("role","status"); note.textContent=error; box.append(note);
      box.append(button("重试", "retry", ()=>schedule()));
    }
    box.hidden=!box.childNodes.length;
    if(focus) [...box.querySelectorAll("[data-tree-focus]")].find(n=>n.dataset.treeFocus===focus)?.focus({preventScroll:true});
  }
  async function refresh(){
    if(!conv || S.conv!==conv || isDraftConv(conv)) return;
    if(busy){ dirty=true; return; }
    const current=conv, version=generation; busy=true; dirty=false;
    try{
      const response=await api("/tasks/tree?conv="+encodeURIComponent(current));
      if(!response.ok) throw new Error("tree unavailable");
      const data=await response.json();
      if(!data || !Array.isArray(data.children) || typeof data.session_key!=="string") throw new Error("invalid tree");
      if(version!==generation || current!==S.conv) return;
      snapshot=data; render(data);
    }catch(e){
      if(version===generation && current===S.conv) render(snapshot,snapshot ? "任务树加载失败，显示上次快照" : "任务树加载失败");
    }finally{
      if(version===generation){ busy=false; if(dirty) schedule(); }
    }
  }
  function schedule(){
    if(timer || !conv) return;
    // 固定窗口节流，不因连续进度事件无限推迟，也不设轮询定时器。
    timer=setTimeout(()=>{ timer=null; refresh(); },400);
  }
  function open(next){
    for(const node of panel().querySelectorAll("details")) expanded.set(conv+":"+node.dataset.treeKey,node.open);
    conv=next; generation++; clearTimeout(timer); timer=null; busy=false; dirty=false; snapshot=null; rendered="";
    panel().replaceChildren(); panel().hidden=true;
    render(null); refresh();
  }
  function event(e){
    noteSidebarActivity(e);  // 同一推送也用于校正并行读取的列表快照。
    if(["task_update","task_done","agent_run","start","done","cancelled","hello"].includes(e.type)) schedule();
  }
  return {open,schedule,event};
})();

// 关系只认服务端显式字段，旧任务不根据来源或会话前缀猜测父子关系。
function isChildTask(item){ return item?.relation==="child"; }

// 首屏两份通用页复用给所有 Tab；只有某个分组实际展开且首屏不够才追它自己的游标。
// 同一登录、同一查询共享在途读取；在途时发生写入，读完再校准一次。
const sidebarReads=new Map();
function coalesceSidebarRead(key,read,dirty=false){
  const previous=sidebarReads.get(key);
  if(previous && previous.token===S.token){
    if(dirty) previous.dirty=true;
    return previous.promise;
  }
  const entry={token:S.token,dirty:false}; sidebarReads.set(key,entry);
  entry.promise=Promise.resolve().then(async()=>{
    try{
      let result;
      do{
        entry.dirty=false;
        try{ result=await read(); }catch(error){ if(!entry.dirty) throw error; }
      }while(entry.dirty && entry.token===S.token);
      return result;
    }finally{ if(sidebarReads.get(key)===entry) sidebarReads.delete(key); }
  });
  return entry.promise;
}
// 统一会话 id 不能区分普通聊天与任务。显式归属优先，缺少普通行只校准会话页。
function refreshEventSidebar(e){
  const row=findConv(e.conv);
  if(e.job_id || row?.job_id || S.cronJobs?.some(j=>j.conv===e.conv)) return loadCronSidebar(true);
  if(e.task_id || row?.task_id || String(e.conv).startsWith("task:")) return loadVoiceSidebar(true);
  return loadConvs(true);
}
function sidebarPageUrl(kind, scope="all", cursor=null, agent=""){
  const q=new URLSearchParams({limit:"20",filter:S.convFilter||"all"});
  if(scope!=="all") q.set("scope",scope);
  if(cursor){ q.set("cursor",cursor); q.set("summary","0"); }
  if(agent) q.set("agent_id",agent);
  if(scope==="recent" && S.recentShowMain) q.set("show_main","1");
  return (kind==="tasks"?"/voice/sidebar":"/conversations")+"?"+q;
}
// 请求记住发起时的序号；同一帧内的已读、完成也有严格先后，不靠时钟精度。
function nextSidebarRevision(){ return S.sidebarRevision=(S.sidebarRevision||0)+1; }
function sidebarListRow(conv){
  return S.convs.find(c=>c.conv===conv) || S.voiceSidebar?.tasks?.find(c=>c.conv===conv) || S.cronJobs?.find(c=>c.conv===conv);
}
function setSidebarReview(conv,value){
  const row=findConv(conv), changes=S.sidebarReviews||=new Map();
  const before=!!row?.pending_review;
  const change={at:nextSidebarRevision(),value};
  changes.set(conv,change);
  S.pendingReview[conv]=value;
  if(row){
    // 搜索结果没有快照计数字段；保留第一次点击前的基线供即时扣减。
    row.sidebarPending ??= before;
    row.badge_unread ??= before && !row.archived;
    row.pending_review=value;
  }
  return change;
}
function markOpenedSidebarRead(conv){
  // 先用打开前的行扣掉未读，页外搜索命中再按实际来源校准，不把它塞进可见分页。
  const row=findConv(conv), outside=!!row && !sidebarListRow(conv);
  const change=setSidebarReview(conv,false);
  change.awaitingRead=!!row?.job_id;
  api("/conv/read",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv})})
    .then(r=>{
      // 写成功前发出的定时快照可能还带旧角标，即使在写成功后才返回也不能覆盖。
      if(r.ok && change.awaitingRead) change.at=nextSidebarRevision();
      change.awaitingRead=false;
      if(outside) return refreshEventSidebar(row);
    }).catch(()=>{}).finally(()=>{ change.awaitingRead=false; });
}
function applySidebarReviews(rows,startedAt){
  for(const row of rows){
    const change=S.sidebarReviews?.get(row.conv);
    if(!change) continue;
    row.sidebarPending ??= !!row.pending_review;
    row.pending_review=change.awaitingRead || change.at>startedAt ? change.value : row.sidebarPending;
    S.pendingReview[row.conv]=row.pending_review;
  }
}
function noteSidebarActivity(e){
  if(!e.conv || e.mid_turn || !["start","cancelled","done","message"].includes(e.type)) return;
  const ends=S.sidebarEnds||=new Map(); ends.delete(e.conv);
  if(e.type!=="start") ends.set(e.conv,nextSidebarRevision());
  // 等相关来源取过更新快照后才能淘汰；不能因一次密集收尾复活迟到快照里的旧轮次。
  const cutoff=S.sidebarPages?.conversations?.startedAt ?? 0;
  while(ends.size>256){ const [conv,at]=ends.entries().next().value; if(at>cutoff) break; ends.delete(conv); }
}
function setSidebarHead(kind,d,startedAt=0){
  const pages=S.sidebarPages||(S.sidebarPages={});
  const old=pages[kind];
  if(!d.totals){ pages[kind]=null; return d[kind]; }
  for(const s of Object.values(d.agent_summary||{})){
    if(s.working_extra){
      for(const [conv,task_id,task_updated_at,task_status,archived,pending_review] of s.working_extra){
        s.working.push({conv,task_id,task_updated_at,task_status,archived,pending_review});
      }
      delete s.working_extra;
    }
    for(const row of s.working) row.snapshotAt=startedAt;
  }
  const parts=new Map(), head={...d,[kind]:d[kind].slice()};
  if(old && old.head.filter===d.filter && old.head.tail_versions && d.tail_versions){
    for(const [key,part] of old.parts){
      if(old.head.tail_versions[part.group]===d.tail_versions[part.group]) parts.set(key,part);
    }
  }
  pages[kind]={head,parts,startedAt};
  for(const c of S.searchConvs||[]){
    const source=c.task_id || c.conv.startsWith("task:") ? "tasks" : "conversations";
    const change=S.sidebarReviews?.get(c.conv);
    if(kind===source && change && change.at>(old?.startedAt ?? -1) && change.at<=startedAt) c.badge_unread=!c.archived && change.value;
  }
  const rows=mergeSidebarRows([...parts.values()].flatMap(p=>p.rows),d[kind]);
  applySidebarReviews(d.main ? [d.main,...rows] : rows,startedAt);
  return rows;
}
function keepCurrentSidebarRow(rows,next){
  if(!S.conv || S.conv==="main" || next.some(c=>c.conv===S.conv)) return;
  const current=rows?.find(c=>c.conv===S.conv);
  if(!current || current.draft) return;
  S.searchConvs=S.searchConvs.filter(c=>c.conv!==S.conv);
  S.searchConvs.push(current);
}
function mergeSidebarRows(list,rows){
  const merged=new Map(list.map(r=>[r.conv,r]));
  for(const row of rows) merged.set(row.conv,row);
  return [...merged.values()].sort((a,b)=>(b.last_ts||0)-(a.last_ts||0) || (a.key<b.key ? 1 : a.key>b.key ? -1 : 0));
}
// 返回该分组两份来源的总条数。失败不后台死循环，下一次点「更多」原游标重试。
function fillSidebarScope(scope,want,agent="",retry=false){
  let total=0;
  for(const kind of ["conversations","tasks"]){
    const state=S.sidebarPages?.[kind]; if(!state || state.head.filter!==S.convFilter) continue;
    const d=state.head, key=JSON.stringify([scope,agent,scope==="recent" && S.recentShowMain]);
    const count=scope==="agent" ? (d.agent_summary[agent]?.children||0) : d.totals[scope==="recent" && S.recentShowMain?"recent_main":scope];
    total+=count;
    let part=state.parts.get(key);
    if(!part){
      const group=scope==="agent" ? "agent:"+agent : scope==="recent" && S.recentShowMain ? "recent_main" : scope;
      part={group,rows:[],cursor:d.next_cursor}; state.parts.set(key,part);
    }
    const matches=r=>scope==="pinned" ? r.pinned : !r.pinned && (scope==="agent" ? r.agent_id===agent && !r.is_agent_main : S.recentShowMain || !r.is_agent_main);
    if(!part.cursor || part.busy || d[kind].filter(matches).length+part.rows.length>=Math.min(count,want) || (part.failed && !retry)) continue;
    part.busy=true; part.failed=false;
    const url=sidebarPageUrl(kind,scope,part.cursor,agent), startedAt=S.sidebarRevision||0;
    api(url).then(r=>{ if(!r.ok) throw Error(r.status); return r.json(); }).then(next=>{
      if(S.sidebarPages[kind]?.parts.get(key)!==part || d.filter!==S.convFilter) return;
      const rows=next[kind];
      applySidebarReviews(rows,startedAt);
      part.rows.push(...rows); part.cursor=next.next_cursor;
      if(kind==="tasks"){ reconcileTaskSignals(next); S.voiceSidebar.tasks=mergeSidebarRows(S.voiceSidebar.tasks,rows); }
      else { S.convs=mergeSidebarRows(S.convs,rows); patchAgentTitles(S.convs); }
    }).catch(()=>{ part.failed=true; }).finally(()=>{
      part.busy=false;
      if(S.sidebarPages[kind]?.parts.get(key)===part) scheduleConvsRender();
    });
  }
  return total;
}

// 用一份 /conversations 响应数据重建 S.convs(供 loadConvs() 与登录时的首次拉取共用,
// 登录那次不用再多打一次 /conversations)。
var _convsFetchedAt = 0, _convsSoonTimer = null;
function applyConvs(d, refreshUsage=false, startedAt=0){
  if(d.totals && d.filter!==S.convFilter) return;
  _convsFetchedAt = Date.now();
  let rows=d.conversations;
  if(d.totals || S.sidebarPages){ rows=setSidebarHead("conversations",d,startedAt); keepCurrentSidebarRow(S.convs,rows); }
  const main = d.main; main.conv="main"; main.title="历史聊天"; main.pinned=true;
  // 草稿和当前聊天不在任务列表响应中，保留详情元数据，避免刷新丢失 Agent 归属。
  const locals = S.convs.filter(c=>(isDraftConv(c.conv) || (isChatConversation(c) && c.conv===S.conv))
    && c.conv!==main.conv && !rows.some(x=>x.conv===c.conv));
  // 全部会话(含主会话)按最近活跃排序,最新的排最前面
  S.convs = [main, ...rows, ...locals].sort((a,b)=>(b.last_ts||0)-(a.last_ts||0));
  if(typeof patchAgentTitles==="function") patchAgentTitles(S.convs);   // Agent 主会话显示 Agent 名字
  // 当前会话可能只存在于欢迎屏全量列表；刷新侧栏前保留它，避免标题和操作丢失。
  const homeActive=(S.homeConvs||[]).find(c=>c.conv===S.conv);
  if(homeActive && !S.convs.some(c=>c.conv===S.conv)){
    S.searchConvs=S.searchConvs.filter(c=>c.conv!==S.conv);
    S.searchConvs.push(homeActive);
  }
  S.homeConvsVersion++;
  S.homeConvs = S.convFilter==="all" ? S.convs : null;
  renderConvs();   // 会话刷新后同步标题栏
  refillCurrentMeta(refreshUsage);
  if($("#empty").style.display==="flex") renderEmptyRecent();
}
async function loadConvs(dirty=false){
  const filter=S.convFilter, url=sidebarPageUrl("conversations");
  if(S.voicePageFilter!==undefined && S.voicePageFilter!==filter) loadVoiceSidebar();
  return coalesceSidebarRead(url,()=>readConvsPage(url,filter),dirty===true);
}
async function readConvsPage(url,filter){
  const conv=S.conv, meta=S.meta, startedAt=S.sidebarRevision||0;
  const r = await api(url); const d = await r.json();
  if(filter!==S.convFilter) return;
  // 请求发出后收到的实时快照更优先，不用侧栏旧回执覆盖。
  applyConvs(d, conv===S.conv && meta===S.meta,startedAt);
  idbSet("convs", d);
  prefetchHistories();
}
// 本地命令后的兜底校准；流式开工不依赖这个定时器。
function loadConvsSoon(){
  clearTimeout(_convsSoonTimer);
  _convsSoonTimer = setTimeout(()=>{ if(Date.now() - _convsFetchedAt > 3000) loadConvs(); }, 300);
}
// 不在首屏盲拉多份历史。只对桌面用户停留的行预取；离开、切会话或断网立即放弃。
let historyHoverTimer=null, historyHoverAbort=null, historyHoverBound=false;
function cancelHistoryPrefetch(){
  clearTimeout(historyHoverTimer); historyHoverAbort?.abort(); historyHoverAbort=null;
}
function prefetchHistories(){
  if(historyHoverBound) return;
  const box=$("#convBody"); if(!box) return;
  historyHoverBound=true;
  box.addEventListener("pointerover", e=>{
    const row=e.target.closest(".conv[data-conv]");
    if(e.pointerType!=="mouse" || !row || row.contains(e.relatedTarget)) return;
    cancelHistoryPrefetch();
    const conv=row.dataset.conv;
    historyHoverTimer=setTimeout(async()=>{
      const net=navigator.connection;
      if(document.hidden || !navigator.onLine || net?.saveData || /2g|3g/.test(net?.effectiveType||"") || net?.rtt>300
          || !row.matches(":hover") || S.histLoading || S.stream || sidebarReads.size || conv===S.conv || S.histCache[conv] || S.live[conv] || isDraftConv(conv)) return;
      const ctrl=historyHoverAbort=new AbortController();
      try{
        const r=await api("/history?conv="+encodeURIComponent(conv),{signal:ctrl.signal});
        if(!r.ok) return;
        const d=await r.json();
        if(!ctrl.signal.aborted && !S.live[conv]){ histCacheSet(conv,d.turns); idbSetHist(conv,d.turns); }
      }catch(e){}finally{ if(historyHoverAbort===ctrl) historyHoverAbort=null; }
    },450);
  });
  box.addEventListener("pointerout",e=>{const row=e.target.closest(".conv[data-conv]"); if(row && !row.contains(e.relatedTarget)) cancelHistoryPrefetch();});
}
// 新会话按显式元数据归属；旧项目 key 保留解析兼容。
function isDraftConv(conv){
  const c=(S.convs||[]).find(x=>x.conv===conv);
  return !!(c && c.draft) || String(conv||"").startsWith("local-");
}
function convOwnership(conv){
  const c=findConv(conv);
  if(c && c.agent_id) return {agent_id:c.agent_id, project_hash:c.project_hash||null};
  const a=(S.agents||[]).find(x=>x.main_conv===conv) || projAgent(convProject(conv));
  return {agent_id:a ? a.id : "general", project_hash:a ? a.project_hash||null : convProject(conv)};
}
function isTaskConv(conv){
  const c=findConv(conv);
  return !!(c && (c.task_id || c.job_id)) || String(conv||"").startsWith("task:");
}
function convProject(conv){
  const c=findConv(conv);
  if(c && Object.prototype.hasOwnProperty.call(c,"project_hash")) return c.project_hash||null;
  const a=(S.agents||[]).find(x=>x.main_conv===conv);
  if(a) return a.project_hash||null;
  const m = String(conv).replace(/^local-/,"").match(/^p([0-9a-f]+):/);
  return m ? m[1] : null;
}
// 取所有稍后处理行(含普通会话、语音和定时任务;不含主会话)。
// 返回 {ts,build} 而非会话对象本身,因为语音任务要用 buildVoiceTaskRow 渲染,跟
// 普通会话的 buildConvRow 不是同一个函数(2026-07-29:语音任务开放置顶后补上,
// 否则点了置顶按钮却不会真的挪进置顶区,是个死功能)。
function pinnedConvs(inCall){
  const convItems = S.convs.filter(c=>!isChatConversation(c) && !isChildTask(c) && c.pinned && c.conv!=="main").map(c=>({ts:c.last_ts||0, build:()=>buildConvRow(c, inCall)}));
  const taskItems = ((S.voiceSidebar&&S.voiceSidebar.tasks)||[]).filter(t=>!isChildTask(t) && t.pinned).map(t=>({ts:t.last_ts||0, build:()=>buildVoiceTaskRow(t, inCall)}));
  const cronItems = (S.cronJobs||[]).filter(j=>j.pinned).map(j=>({ts:j.last_ts||0, build:()=>buildCronJobRow(j, inCall)}));
  return [...convItems, ...taskItems, ...cronItems].sort((a,b)=>(b.ts||0)-(a.ts||0));
}
// 分组的存储键:默认项目用固定串,项目用其 hash
function grpKey(hash){ return hash===null ? "__default__" : hash; }
function saveExpanded(){ try{ localStorage.setItem("vococo_expanded", JSON.stringify([...S.expanded])); }catch(e){} }
function loadExpanded(){ try{ S.expanded=new Set(JSON.parse(localStorage.getItem("vococo_expanded")||"[]")); }catch(e){ S.expanded=new Set(); } }

// 项目对应的 Agent:默认项目归总助理(id=general),其他按项目哈希找
function projAgent(hash){
  return (S.agents||[]).find(a=>hash ? a.project_hash===hash : a.id==="general") || null;
}
function projName(hash){
  const ag=projAgent(hash);   // 项目已是 Agent → 用 Agent 名字(默认项目 = 总助理)
  if(ag) return ag.name;
  if(!hash) return "默认项目";
  const p=(S.projects||[]).find(x=>x.hash===hash);
  return p ? p.name : "默认项目";
}
// 只有未绑定的草稿可选项目，发送后归属固定。
function renderProjSelChip(){
  const box=$("#projSel"); if(!box) return;
  const show = isDraftConv(S.conv) && !S.sending[S.conv] && !S.live[S.conv];
  box.hidden = !show;
  if(show){ $("#projSelName").textContent = projName(S.project); $("#projSelIc").innerHTML = projIcon(S.project); }
}
// 项目图标:已是 Agent(含默认项目的总助理)→ 用它的像素头像;否则文件夹图标
function projIcon(hash){
  const ag=projAgent(hash);
  return ag ? avatarSvg(ag.avatar) : ic("folder");
}
function renderProjSelPop(){
  const pop=$("#projSelPop"), cur=S.project;
  const items=[null, ...(S.agents||[]).filter(a=>a.project_hash).map(a=>a.project_hash)];
  pop.innerHTML=items.map(h=>
    '<button type="button" class="mi'+(h===cur?" on":"")+'" data-h="'+esc(h||"")+'">'+
    '<span class="mic">'+projIcon(h)+'</span><span class="ml">'+esc(projName(h))+'</span>'+(h===cur?'<span class="mk">✓</span>':'')+'</button>'
  ).join("");
  pop.querySelectorAll(".mi").forEach(b=>{ b.onclick=()=>pickDraftProject(b.dataset.h||null); });
}
// 选项目只改归属，保留草稿 ID、输入和附件。
function pickDraftProject(hash){
  $("#projSelPop").hidden=true;
  if(!isDraftConv(S.conv) || S.sending[S.conv] || S.live[S.conv]) return;
  if(hash===S.project) return;
  const entry=S.convs.find(x=>x.conv===S.conv), owner=projAgent(hash);
  if(!entry || !owner) return;
  entry.project_hash=hash; entry.agent_id=owner.id;
  S.project=hash;
  S.expanded.add(grpKey(hash)); saveExpanded();
  renderConvs(); renderProjSelChip();
  if(typeof agyCopyActive==="function" && agyCopyActive()) selectAgyHandoff();
}
function fitProjSelPop(){
  const pop=$("#projSelPop"); if(pop.hidden) return;
  const top=window.visualViewport?.offsetTop||0;
  pop.style.setProperty("--proj-menu-space",Math.max(0,$("#projSel").getBoundingClientRect().top-top)+"px");
}
const scheduleProjSelFit=()=>requestAnimationFrame(fitProjSelPop);
window.addEventListener("resize",scheduleProjSelFit);
window.visualViewport?.addEventListener("resize",scheduleProjSelFit);
window.visualViewport?.addEventListener("scroll",scheduleProjSelFit);
new ResizeObserver(scheduleProjSelFit).observe($("#composer"));
$("#projSelBtn").onclick=e=>{ e.stopPropagation(); const p=$("#projSelPop");
  if(p.hidden){ closeComposerPopovers(p); renderProjSelPop(); p.hidden=false; fitProjSelPop(); } else p.hidden=true; };
document.addEventListener("click", e=>{ const b=$("#projSel"); if(b && !b.contains(e.target)) $("#projSelPop").hidden=true; });

// 语音通话主行(通话入口),与主会话一起置顶在根目录最前(不属于任何分组,数据来自 /voice/sidebar)。
// 通话视图开着时不看 S.conv(那还停在离开前的聊天会话上没变),由调用方传进来的 inCall
// (= #callView 是否显示)决定「语音通话」这一行是否高亮成"你现在就在这儿"。
function buildVoiceMainRow(inCall){
  // 主会话是固定入口,不能依赖 /voice/sidebar 请求成功才显示。该请求只负责
  // 后台任务元数据;网络失败时仍必须保留入口,让用户至少能继续发消息。
  const mainRow=el("div","conv"+(inCall?" active":""));
  const mainBody=el("div","cvbody");
  mainBody.innerHTML=ic("mic");
  const mainCt=el("div","ct"); mainCt.textContent="聊天模式"; mainBody.append(mainCt);
  const state=window.chatSidebarState?.();
  if(state){ const dot=el("span",state.cls); dot.title=state.label; dot.setAttribute("aria-label",state.label); mainBody.append(dot); }
  mainRow.append(mainBody);
  mainRow.onclick=()=>{ openCallView(); };
  return mainRow;
}
function buildLibraryRow(){
  const row=el("div","conv"+(S.surface==="library" ? " active" : ""));
  const body=el("div","cvbody"); body.innerHTML=ic("book");
  const title=el("div","ct"); title.textContent="作品库"; body.append(title);
  row.append(body); row.onclick=()=>{
    if(typeof openLibrary==="function") openLibrary();
    else vococoLazy.run("library", ()=>openLibrary());
  };
  return row;
}
function buildWorkbenchRow(){
  const row=el("div","conv"+(S.surface==="workbench"?" active":""));
  const body=el("div","cvbody"); body.innerHTML=ic("grid");
  const title=el("div","ct"); title.textContent="工作台"; body.append(title);
  row.append(body); row.onclick=()=>vococoLazy.run("workbench", ()=>openWorkbench());
  return row;
}
function buildCronOverviewRow(){
  const row=el("div","conv"+(S.surface==="automation"?" active":""));
  row.dataset.sidebarKey="cron-overview";
  const body=el("div","cvbody"); body.innerHTML=ic("grid");
  const title=el("div","ct"); title.textContent="定时总览"; body.append(title);
  row.append(body); row.onclick=()=>openAutomationWorkbench();
  return row;
}
// 语音后台任务的单条行(与普通会话行同构);archived 筛选不通过时返回 null。
// 拆成单条构建是为了跟普通会话按时间混排(见 renderConvs 里默认项目分组的合并排序)。
// 归档/删除按钮 + 左滑手势:普通会话行(非置顶)与语音任务行共用的一段
// (2026-07-23 从 buildConvRow/buildVoiceTaskRow 里近乎逐行重复的代码收口)
function bindRowSwipeActions(row, body, conv, archived){
  const act=el("div","cvact");
  const archBtn=el("button","cvarch"); archBtn.innerHTML=ic("folder"); archBtn.title=archived?"取消归档":"归档";
  archBtn.onclick=ev=>{ ev.stopPropagation(); closeSwipe(row); toggleArchive(conv); };
  const del=el("button","cvdel"); del.innerHTML=ic("trash"); del.title="删除";
  del.onclick=ev=>{ ev.stopPropagation(); closeSwipe(row); delConv(conv); };
  // 置顶按钮:语音任务改名 task: 前缀后不再靠字符串猜类型排除——2026-07-29 起语音任务
  // 也支持置顶(后端 pinned 字段本就通用,之前只是前端没开放入口)
  const convObj=findConv(conv);
  const isPinned=!!(convObj&&convObj.pinned);
  const pinBtn=el("button","cvpin"); pinBtn.innerHTML=ic("pin"); pinBtn.title=isPinned?"取消稍后处理":"稍后处理";
  pinBtn.onclick=ev=>{ ev.stopPropagation(); closeSwipe(row); pinConv(conv, !isPinned); };
  act.append(archBtn,pinBtn,del);
  row.append(act);
  bindSwipe(row, body, act);
}
// 短动画只确认本页的发送动作，不冒充排队/工作状态，也不依赖其他轮次的 SSE。
const sidebarPendingSends=new Map();
function beginSidebarSend(conv, agentId, requestId){
  endSidebarSend(conv);
  const timer=setTimeout(()=>endSidebarSend(conv,requestId),1200);
  sidebarPendingSends.set(conv,{agentId,requestId,timer});
  scheduleConvsRender();
}
function endSidebarSend(conv, requestId){
  const pending=sidebarPendingSends.get(conv);
  if(!pending || (requestId && pending.requestId!==requestId)) return;
  clearTimeout(pending.timer);
  sidebarPendingSends.delete(conv);
  scheduleConvsRender();
}
function sidebarConvLive(conv){
  // user 是入队回显，不是开工；重连从正文/工具快照开始也是真实执行。
  const frames=S.live[conv];
  return !!S.recoveredLive?.has(conv) || (!!frames && !frames.avatarFinished && frames.some(e=>e.type!=="user"));
}
function buildVoiceTaskRow(t, inCall, withAvatar){
  const arch=!!t.archived;
  if(S.convFilter==="archived"&&!arch) return null;
  if(S.convFilter==="active"&&arch) return null;
  const row=el("div","conv ingroup"+(!inCall && t.conv===S.conv?" active":""));
  row.dataset.conv=t.conv;
  const body=el("div","cvbody");
  const busy=sidebarConvLive(t.conv) || t.task_status==="queued" || t.task_status==="running";
  if(withAvatar) body.append(convAgentAvatar(row, t.conv, sidebarConvLive(t.conv) || t.task_status==="running"));
  // 任务还在跑(queued/running)→ 复用普通会话行的闪烁圆点(带头像时由头像动效代替);终态未读 → 灰点,跟
  // 普通会话/定时任务行同一套 pending_review 语义(2026-07-29:推翻 ab77594 当时
  // "终态不挂点"的简化决定,统一三类侧栏行的完成态标记)。
  if(busy){
    if(!withAvatar){ const dot=el("span","livedot"); dot.title=sidebarConvLive(t.conv)?"AI 正在回复中":t.task_status==="running"?"任务进行中":"排队中"; body.append(dot); }
  } else if(t.pending_review || S.pendingReview[t.conv]){
    const dot=el("span","reviewdot"); dot.title="有新内容"; body.append(dot);
  }
  const ct=el("div","ct"); ct.textContent=t.title||"新任务"; body.append(ct);
  const tm=fmtTime(t.last_ts); if(tm){ const tmEl=el("span","ctime"); tmEl.textContent=tm; body.append(tmEl); }
  const more=el("button","more"); more.textContent="⋯"; more.title="更多";
  more.onclick=ev=>{ev.stopPropagation();openConvMenu(more,t.conv);}; body.append(more);
  row.append(body);
  bindRowSwipeActions(row, body, t.conv, arch);
  if(t.conv===S.swipedConv) row.classList.add("swiped");
  row.onclick=()=>{
    if(row._justSwiped){ row._justSwiped=false; return; }
    if(row.classList.contains("swiped")){ closeSwipe(row); return; }
    openConv(t.conv);
  };
  return row;
}
// 单条会话行(主会话与普通会话/置顶会话通用)。主会话混在「最近」列表里时长相跟别的会话一样,
// 标题显示总助理的名字(同其他 Agent 主会话显示 Agent 名),只是不能归档/删除,所以不给菜单/滑动手势。
function buildConvRow(c, inCall, withAvatar){
  const isMain=c.conv==="main";
  const e=el("div","conv ingroup"+(!inCall && c.conv===S.conv?" active":""));
  e.dataset.conv=c.conv;
  const body=el("div","cvbody");
  const busy=sidebarConvLive(c.conv);
  if(withAvatar) body.append(convAgentAvatar(e, c.conv, busy));
  if(busy){ if(!withAvatar){ const dot=el("span","livedot"); dot.title="AI 正在回复中"; body.append(dot); } }   // 带头像时由头像动效代替
  else if(c.pending_review || S.pendingReview[c.conv]){ const dot=el("span","reviewdot"); dot.title="有新内容"; body.append(dot); }   // 完成未读:灰色圆点
  const ct=el("div","ct"); ct.textContent=(isMain && agentById("general")?.name) || c.title || "新任务"; body.append(ct);
  const tm=fmtTime(c.last_ts); if(tm){ const tmEl=el("span","ctime"); tmEl.textContent=tm; body.append(tmEl); }   // 会话时刻:名称右侧
  if(!isMain){ const more=el("button","more"); more.textContent="⋯"; more.title="更多"; more.onclick=ev=>{ev.stopPropagation();openConvMenu(more,c.conv);}; body.append(more); }
  e.append(body);
  if(!isMain){
    bindRowSwipeActions(e, body, c.conv, c.archived);   // 触屏:左滑露出归档/删除,不用长按(iOS 用户少用长按)
    if(c.conv===S.swipedConv) e.classList.add("swiped");   // 重建 DOM 后补回展开状态,别被后台事件触发的重渲染冲掉
  }
  e.onclick=()=>{
    if(e._justSwiped){ e._justSwiped=false; return; }   // 刚滑动完的这次 click 不触发切换
    if(e.classList.contains("swiped")){ closeSwipe(e); return; }   // 已展开:点一下先收起
    openConv(c.conv);
  };
  return e;
}
const CONV_SHOW_MAX = 7;   // 每个项目分组默认最多展示的会话数,超出折进「展开更多」
                          // (2026-08-04 主人确认 5→7:并发上限放开到 7 后列表也该能展示 7 条;
                          //  终态任务只在语音界面顶部状态条满 10 分钟自动隐藏(见 taskBarDoneHidden),
                          //  侧边栏/最近列表全量可见;老任务时间久了自然沉底,不霸占首屏)
const TAB_PAGE_SIZE = 20;   // 「置顶」「最近」Tab 分页粒度:默认 20 条,点「更多」每次再加 20 条
const SIDE_TABS = [{key:"agents",label:"Agent"},{key:"cron",label:"定时"},{key:"pinned",label:"稍后"},{key:"recent",label:"最近"}];
// SSE 已经在有数据变更时主动 push 刷新(见 stream.js loadConvs/loadCronSidebar 调用点),
// 这里的点击刷新只是断线/后台挂起期间(移动端切后台网络被系统冻结)的兜底,不需要很灵敏,
// 30s 内重复点击/来回切 Tab 不重新拉取,避免抖动请求。
const SIDE_TAB_REFRESH_MS = 30000;
// 「稍后」「最近」还混了语音任务；「定时」只同步任务列表和 Agent 归属。
const SIDE_TAB_REFRESHERS = {
  pinned: () => Promise.all([loadConvs(), loadVoiceSidebar(), loadCronSidebar()]),
  recent: () => Promise.all([loadConvs(), loadVoiceSidebar()]),
  cron: () => Promise.all([loadCronSidebar(), loadAgents()]),
  agents: () => Promise.all([loadConvs(), loadAgents(), loadCronSidebar(), loadVoiceSidebar()]),
};
function refreshSideTabIfStale(key){
  const now=Date.now();
  const last=S.tabLastFetch[key]||0;
  const retryCron=key==="cron" && (S.cronListState==="error" || S.agentListState==="error");
  if(!retryCron && now-last < SIDE_TAB_REFRESH_MS) return;
  S.tabLastFetch[key]=now;
  SIDE_TAB_REFRESHERS[key]?.();
}
// 侧栏第二层 Tab:Agent/定时/置顶/最近,切 Tab 记住选择,不影响下方各分组自己的展开态
function renderSideTabs(box){
  const bar=el("div","sidetabs");
  for(const t of SIDE_TABS){
    const b=el("div","sidetab"+(S.sideTab===t.key?" active":"")); b.textContent=t.label;
    b.onclick=()=>{
      if(S.sideTab!==t.key){
        S.sideTab=t.key; try{ localStorage.setItem("vococo_sidetab", t.key); }catch(e){}
        renderConvs();
      }
      refreshSideTabIfStale(t.key);
    };
    bar.append(b);
  }
  box.append(bar);
}
function sideTabEmpty(text){ const e=el("div","tabempty"); e.textContent=text; return e; }
// 「置顶」Tab:扁平列表(不再是可折叠分组,Tab 本身就是入口),默认 20 条,点「更多」每次 +20
function renderPinnedTab(box, inCall){
  const pc=pinnedConvs(inCall);
  const total=S.sidebarPages ? fillSidebarScope("pinned",S.tabShown.pinned)+(S.cronJobs||[]).filter(j=>j.pinned).length : pc.length;
  if(!pc.length && !total){ box.append(sideTabEmpty("暂无稍后处理的会话")); return; }
  const shownN=Math.min(S.tabShown.pinned, pc.length);
  for(const it of pc.slice(0, shownN)){ const r=it.build(); if(r) box.append(r); }
  if(Math.max(pc.length,total) > shownN){
    const more=el("div","conv ingroup convmore");
    const mct=el("div","ct"); mct.textContent="更多"; more.append(mct);
    more.onclick=()=>{ S.tabShown.pinned += TAB_PAGE_SIZE; if(S.sidebarPages) fillSidebarScope("pinned",S.tabShown.pinned,"",true); renderConvs(); };
    box.append(more);
  }
}
// 「最近」Tab:汇总所有项目(含语音任务)的会话,按最后活跃时间混排,不看归属项目、数量不封顶,
// 默认 20 条,点「更多」每次 +20;已加入「稍后处理」的会话不在这里重复显示。
// 每行最前面挂所属 Agent 的头像(withAvatar),在跑时头像蹦跳 + 「···」气泡,替代橙色闪点(2026-10-03)
// 默认隐藏总助理与各 Agent 主会话,仍可从 Agent Tab 进入。
$("#recentShowMain").onchange=e=>{
  S.recentShowMain=e.target.checked;
  try{ localStorage.setItem("vococo_recent_show_main", S.recentShowMain?"1":"0"); }catch(e){}
  S.tabShown.recent=TAB_PAGE_SIZE;
  renderConvs();
};
// 聊天元数据仍供当前详情使用，但记录只在聊天历史浮层展示。
function isChatConversation(c){
  return c.conversation_mode==="chat";
}
function isRecentMainConv(c){
  return c.conv==="main" || !!agentByMainConv(c.conv);
}
function renderRecentTab(box, inCall){
  const passesArchFilter = arch => !(S.convFilter==="archived"&&!arch) && !(S.convFilter==="active"&&arch);
  const taskItems = ((S.voiceSidebar&&S.voiceSidebar.tasks)||[]).filter(t=>!isChildTask(t) && !t.pinned).map(t=>({ts:t.last_ts||0, build:()=>buildVoiceTaskRow(t, inCall, true)}));
  const convItems = S.convs.filter(c=>!isChatConversation(c) && !isChildTask(c) && (c.conv==="main" || !c.pinned) && passesArchFilter(!!c.archived) && (S.recentShowMain || !isRecentMainConv(c))).map(c=>({ts:c.last_ts||0, build:()=>buildConvRow(c, inCall, true)}));
  const rows = [...taskItems, ...convItems].sort((a,b)=>(b.ts||0)-(a.ts||0));
  const total=S.sidebarPages ? fillSidebarScope("recent",S.tabShown.recent) : rows.length;
  if(!rows.length && !total){ box.append(sideTabEmpty("暂无最近会话")); return; }
  const shownN=Math.min(S.tabShown.recent, rows.length);
  for(const it of rows.slice(0, shownN)){ const r=it.build(); if(r) box.append(r); }
  if(Math.max(rows.length,total) > shownN){
    const more=el("div","conv ingroup convmore");
    const mct=el("div","ct"); mct.textContent="更多"; more.append(mct);
    more.onclick=()=>{ S.tabShown.recent += TAB_PAGE_SIZE; if(S.sidebarPages) fillSidebarScope("recent",S.tabShown.recent,"",true); renderConvs(); };
    box.append(more);
  }
}
function cronJobUnread(job){ return S.pendingReview[job.conv] ?? !!job.pending_review; }
function buildCronGroupHeader(key, title, unread, agent){
  const storageKey=`vococo_cron_group_${key}`;
  const open=S.cronGroups.get(key) ?? (localStorage.getItem(storageKey)==="1");
  const h=el("div","projgrp crongrp");
  h.dataset.cronGroup=key;
  h.setAttribute("aria-expanded",String(open));
  h.setAttribute("aria-label",unread ? `${title}，${unread} 项任务有未读结果` : title);
  const av=el("span","cron-avatar");
  if(agent) av.innerHTML=avatarSvg(agent.avatar);
  if(unread){
    const badge=el("span","agbadge"); badge.textContent=unread>9 ? "9+" : String(unread);
    badge.title=`${unread} 项任务有未读结果`; badge.setAttribute("aria-hidden","true"); av.append(badge);
  }
  h.append(av);
  const nm=el("span","pgname"); nm.textContent=title; nm.title=title; h.append(nm);
  h.append(el("span","pgcaret chev"+(open?" down":"")));
  h.onclick=()=>{
    S.cronGroups.set(key,!open);
    try{ localStorage.setItem(storageKey,open?"0":"1"); }catch(e){}
    renderConvs();
  };
  h.onkeydown=ev=>{ if(ev.key===" " && !ev.repeat){ ev.preventDefault(); h.click(); } };
  return h;
}
function renderCronGroup(box, key, title, jobs, agent, awayFromChat){
  if(!jobs?.length) return;
  const unread=jobs.filter(job=>job.reminders_enabled!==false && cronJobUnread(job)).length;
  const header=buildCronGroupHeader(key,title,unread,agent);
  box.append(header);
  if(header.getAttribute("aria-expanded")==="true"){
    for(const job of jobs) box.append(buildCronJobRow(job,awayFromChat,true));
  }
}
function renderCronTab(box, awayFromChat){
  if(S.cronListState==="error") box.append(sideTabEmpty("定时任务加载失败，再点「定时」重试"));
  if(!S.cronJobs.length){
    if(S.cronListState!=="error") box.append(sideTabEmpty(S.cronListState==="ready"?"暂无定时任务":"加载中…"));
    return;
  }
  const byOwner=new Map(S.agents.map(a=>[a.id,[]])), unassigned=[], unknown=[];
  for(const job of S.cronJobs){
    const group=job.agent_id ? byOwner.get(job.agent_id) || unknown : unassigned;
    group.push(job);
  }
  for(const a of S.agents) renderCronGroup(box,`agent:${a.id}`,a.name,byOwner.get(a.id),a,awayFromChat);
  renderCronGroup(box,"unassigned","未归属 Agent",unassigned,null,awayFromChat);
  const unknownTitle={ready:"找不到 Agent",error:"归属暂不可用",loading:"归属加载中…"}[S.agentListState];
  renderCronGroup(box,"unknown",unknownTitle,unknown,null,awayFromChat);
  if(S.agentListState==="error") box.append(sideTabEmpty("Agent 加载失败，再点「定时」重试"));
}
// 状态数据立即写入，只将同一帧内的重复列表重绘合并；点击与加载仍可同步渲染。
let convRenderPending=false;
function scheduleConvsRender(){
  if(convRenderPending) return;
  convRenderPending=true;
  requestAnimationFrame(()=>{ convRenderPending=false; renderConvs(); });
}
// 「项目」Tab:手风琴——默认项目 + 每个项目一个可折叠分组,展开后列出其会话;末尾一行「新建项目」
function renderConvs(){
  const keyboardFocus=window.vococoKeyboard?.captureSidebar();
  const inCall = !$("#callView").hidden;  // 统一对话视图打开时,侧栏只高亮「对话」入口
  // 工作台/通话打开期间 S.conv 还停在离开前那个会话上没变,普通会话/任务/定时行不能再按
  // c.conv===S.conv 高亮——否则会跟工作台/通话入口的高亮同时出现(2026-08-21 反馈的双重高亮)。
  const awayFromChat = inCall || S.surface!=="chat";
  // 顶部固定区只保留新任务按钮和统一对话入口,不再显示重复的主会话行。
  const isDraft = !awayFromChat && isDraftConv(S.conv);   // 当前正停在一个还没发出第一条消息的新任务草稿上
  $("#newBtn").innerHTML = '<div class="cvbody">'+ic("edit")+'<div class="ct">新任务</div></div>';
  $("#newBtn").classList.toggle("active", isDraft);
  const top=$("#convTopRows"); top.innerHTML="";
  const vm=buildVoiceMainRow(inCall); if(vm) top.append(vm);
  const workbench=buildWorkbenchRow(); if(workbench) top.append(workbench);
  top.append(buildLibraryRow());
  // 列表区:Tab 栏固定(#sideTabs),只有分组内容(#convBody)滚动;首次渲染会清掉骨架行
  const tabs=$("#sideTabs"); tabs.innerHTML=""; renderSideTabs(tabs);
  $("#recentMainFilter").hidden=S.sideTab!=="recent";
  $("#recentShowMain").checked=S.recentShowMain;
  const box=$("#convBody"); box.innerHTML="";
  box.classList.toggle("flat-list",S.sideTab==="pinned" || S.sideTab==="recent");
  if(S.sideTab==="cron") box.append(buildCronOverviewRow());
  if(S.sideTab==="pinned") renderPinnedTab(box, awayFromChat);
  else if(S.sideTab==="recent") renderRecentTab(box, awayFromChat);
  else if(S.sideTab==="cron") renderCronTab(box, awayFromChat);
  else renderAgentsTab(box, awayFromChat);   // 「项目」Tab 2026-09-30 下架,项目都成了 Agent
  window.vococoKeyboard?.restoreSidebar(keyboardFocus);
  // 同步标题栏:loadConvs/loadVoiceSidebar/loadCronSidebar 刷新各自列表后都会调 renderConvs,
  // 标题(含改名)可能已更新。语音任务/定时任务会话不在 S.convs 里(那是 /conversations 拉的),
  // 查找逻辑跟 openConv 保持一致——否则在任务自己的会话里改名,顶部标题栏不会跟着刷新
  // (侧栏那行没事,因为它是整个重建的;标题栏是这里单独同步的,漏了这几个来源就会显示旧名字)。
  const activeConv=findConv(S.conv);
  if(activeConv) $("#convTitle").textContent=activeConv.title||"新任务";
  if(typeof syncAgentHeader==="function") syncAgentHeader();   // Agent 按钮/面板跟着当前会话走(agents.js)
}

// ── 项目 ─────────────────────────────────────────────────────────────────
async function loadProjects(){
  try{ const r=await api("/projects"); S.projects=(await r.json()).projects||[]; }
  catch(e){}  // 保留最后一次成功数据，离线状态由同步标记明确提示
}

// ── 语音任务:侧边栏固定分组(主语音会话 + 各后台任务会话)────────────────────
// 「终态任务满 10 分钟自动隐藏」只作用于语音界面顶部的任务状态条(renderTaskBar):
// 顶部常驻横幅最多 7 条,终态(done/failed/cancelled)任务挂满 10 分钟自动消失、
// 不再占位置——隐藏≠删除,数据还在,任务抽屉/侧边栏/最近列表照常全量可见。
const DONE_HIDE_SEC = 600;
// 活跃(未终态)状态集合,任务状态条与侧边栏共用(2026-08-08 引入):后台任务
// (queued/running)与 SDK 待办(pending/in_progress/paused)两套状态一份定义,
// isTaskDone/taskBarDoneHidden/scheduleDoneHide 都按它判断。
// 必须放顶层:taskBarDoneHidden/scheduleDoneHide 是顶层函数,引用 IIFE 内常量会
// ReferenceError(2026-08-10 事故:任务栏整体渲染不出来、pageerror 刷屏)。
const TASK_ACTIVE_STATUSES = ["queued","pending","running","in_progress","paused"];
// 终态判定与状态条一致:非「排队中/进行中」即终态。updated_at 是任务终态落库时间
// (秒级时间戳),缺时间戳(幽灵数据)不隐藏。
function taskBarDoneHidden(t){
  if(TASK_ACTIVE_STATUSES.includes(t.status)) return false;  // 活跃任务(含 SDK in_progress/paused)永不隐藏
  const ts = t.updated_at ?? t.created_at;
  if(!ts) return false;
  return (Date.now()/1000 - ts) > DONE_HIDE_SEC;
}
// 「满 10 分钟自动隐藏」的到点调度:算状态条里最近一个还没到期的终态任务还剩多久,
// 到点触发 renderTaskBar 让 taskBarDoneHidden 真正把它滤掉(渲染过滤是主机制,
// 定时器只是保证"到点真的消失",页面挂后台也会在到点那刻触发)。
let _doneHideTimer = null;
function scheduleDoneHide(){
  if(_doneHideTimer){ clearTimeout(_doneHideTimer); _doneHideTimer=null; }
  const now=Date.now()/1000;
  const soonest = [...barTasks.values()]
    .map(t=>{
      if(TASK_ACTIVE_STATUSES.includes(t.status)) return null;
      const ts = t.updated_at ?? t.created_at;
      if(!ts) return null;
      const remain = DONE_HIDE_SEC - (now - ts);
      return remain > 0 ? remain : null;
    })
    .filter(v=>v!==null)
    .sort((a,b)=>a-b)[0];
  if(soonest!==undefined){
    _doneHideTimer=setTimeout(()=>{ window.refreshTaskBar?.(); }, Math.max(1000, soonest*1000));
  }
}
async function loadVoiceSidebar(dirty=false){
  const filter=S.convFilter, url=sidebarPageUrl("tasks");
  S.voicePageFilter=filter;
  return coalesceSidebarRead(url,()=>readVoicePage(url,filter),dirty===true);
}
async function readVoicePage(url,filter){
  const startedAt=S.sidebarRevision||0;
  try{
    const r=await api(url), d=await r.json();
    if(filter!==S.convFilter) return;
    // 在途旧快照还可更新标题和未读，但不能把已经完成的任务改回运行中。
    if(d.totals || S.sidebarPages){ d.tasks=setSidebarHead("tasks",d,startedAt); keepCurrentSidebarRow(S.voiceSidebar.tasks,d.tasks); }
    reconcileTaskSignals(d);
    S.voiceSidebar=d;
  }
  catch(e){ if(filter!==S.convFilter) return; }  // 不能把旧数据清空伪装成“服务端没有任务”
  S.voiceSidebarLoaded=true;   // 拉完(成功/失败)都算到位,「语音通话」骨架行退场
  renderConvs();
  if($("#empty").style.display==="flex") renderEmptyRecent();  // 欢迎屏正开着 → 语音任务到位后补一次最近对话
  refillCurrentMeta();   // 打开中的会话可能是语音主会话/任务:数据到位后补一次模型回填
}
function reconcileTaskSignals(d){
  for(const row of [...d.tasks||[], ...Object.values(d.agent_summary||{}).flatMap(s=>s.working)]){
    const live=S.sidebarTaskSignals?.get(row.task_id);
    if(live && live.task_updated_at>row.task_updated_at){
      row.task_status=live.task_status; row.task_updated_at=live.task_updated_at;
    }
  }
}
// 页外任务同样有推送，只缓存近期状态转换，纯进度不重绘/反复拉第一页。
function syncSidebarTaskStatus(t, refreshMissing=true){
  const signals=S.sidebarTaskSignals||=new Map(), previous=signals.get(t.id);
  if(previous && t.updated_at && previous.task_updated_at>t.updated_at) return;
  const signal={task_status:t.status,task_updated_at:t.updated_at||previous?.task_updated_at||0,at:nextSidebarRevision()};
  signals.delete(t.id); signals.set(t.id,signal);
  const cutoff=S.sidebarPages?.tasks?.startedAt ?? 0;
  while(signals.size>256){ const [id,v]=signals.entries().next().value; if(v.at>cutoff) break; signals.delete(id); }
  const summaries=Object.values(S.voiceSidebar.agent_summary||{});
  const rows=[...(S.voiceSidebar.tasks||[]),...summaries.flatMap(s=>s.working)]
    .filter(row=>row.task_id===t.id);
  if(!rows.length){ if(refreshMissing && previous?.task_status!==t.status) loadVoiceSidebar(true); return; }
  let changed=false;
  for(const row of rows){
    if(t.updated_at && row.task_updated_at>t.updated_at) continue;
    if(t.updated_at) row.task_updated_at=t.updated_at;
    if(row.task_status!==t.status){ row.task_status=t.status; changed=true; }
  }
  if(changed) scheduleConvsRender();
}
// ── 定时任务:侧边栏固定分组(每个任务一条专属会话)────────────────────────────
let cronDirtyRead=null;
async function loadCronSidebar(dirty=false){
  const token=S.token, read=coalesceSidebarRead("cron", readCronSidebar, dirty===true);
  // 写后刷新可能加入普通读取；同一批在途读取校准完，只让工作台失效一次。
  if(dirty===true && cronDirtyRead!==read){
    cronDirtyRead=read;
    await read;
    if(token===S.token && typeof refreshAutomationWorkbench==="function") refreshAutomationWorkbench();
  }
  return read;
}
async function readCronSidebar(){
  const token=S.token, startedAt=S.sidebarRevision||0;
  try{
    const r=await api("/cron/sidebar?summary=1"), d=await r.json();
    if(token!==S.token) return;
    if(!r.ok || !Array.isArray(d.jobs)) throw new Error("定时任务列表读取失败");
    applySidebarReviews(d.jobs,startedAt);
    S.cronJobs=d.jobs;
    S.cronListState="ready";
  }catch(e){
    if(token!==S.token) return;
    S.cronListState="error";  // 保留上次列表，下次点 Tab 可立即重试
    if(S.tabLastFetch) delete S.tabLastFetch.cron;
  }
  renderConvs();
  syncCronHeader();   // 正开着某条任务会话时,启停开关的状态要跟上最新数据
  syncMoreHeader();   // 搜索先打开任务、列表后到时,收起普通会话的旧菜单
  refillCurrentMeta();   // 同 loadVoiceSidebar:数据到位后补一次模型回填
  if(typeof syncModelLock==="function") syncModelLock();   // job 列表刚到位/编辑后刷新 → 重新锁定模型显示
  if(typeof refreshAgentPanelIf==="function") refreshAgentPanelIf(["tasks"]);
}
// 「定时」Tab 里的「本机系统任务」区块:本机 launchd/crontab 里真正带调度周期的任务
// (只读,见 web.py /system/tasks、cron/system_tasks.py 模块头的识别标准),跟上面
// vococo 自己管的 cron 任务是两回事——这里纯展示"我以为在跑的脚本是不是真的还在跑"。
async function loadSystemTasks(){
  try{
    const r=await api("/system/tasks"); const d=await r.json();
    S.systemHostname=d.hostname||""; S.systemTasks=d.tasks||[];
  }catch(e){}  // 同上,失败保留上次成功列表
  renderConvs();
}
// 标题栏右侧的任务操作区(启停开关/编辑/「⋯」):只在 cron-task 会话显示,开关状态取自 S.cronJobs
function syncCronHeader(){
  // 直接按 conv 精确匹配 S.cronJobs(不再靠前缀字符串猜——2026-07-29 起 cron 任务
  // 跟语音/chat 后台任务共用同一个 task: 前缀,前缀本身分不出是不是 cron 任务了)。
  const job=(S.cronJobs||[]).find(x=>x.conv===S.conv) || null;
  const hide=!job;
  $("#convCronToggle").hidden=$("#convCronEditBtn").hidden=$("#convCronMore").hidden=hide;
  if(job){
    $("#convCronToggle").classList.toggle("on", !!job.enabled);
    $("#convCronToggle").title=job.enabled?"已启用 · 点击停用":"已停用 · 点击启用";
  }
}
// 标题栏最右侧的「⋯」:普通会话(非主会话、非定时任务——那个已有专属按钮)才显示,
// 点开跟侧栏列表同一套 openConvMenu(置顶/归档/删除)。直接按 conv 精确匹配 S.cronJobs
// (不再靠前缀字符串猜,理由同 syncCronHeader——task: 前缀统一后猜不出类型了)。
function syncMoreHeader(){
  const conv=String(S.conv||"");
  const isCron=(S.cronJobs||[]).some(x=>x.conv===conv);
  $("#convMoreBtn").hidden = !conv || conv==="main" || isCron;
}
// 单条定时任务行:点进去看该任务的历次运行记录(它就是一条普通会话);「⋯」跟普通
// 会话行同一套 openConvMenu,点开是编辑/启停/删除(见 openConvMenu 里的 isCron 分支)
function compactCronSchedule(desc){
  const raw=(desc||"").trim();
  const parts=raw.match(/^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+(\*|[0-7])$/);
  if(!parts || Number(parts[1])>59 || Number(parts[2])>23) return scheduleText(raw);
  const [,minute,hour,day]=parts;
  const frequency=day==="*" ? "每日" : "周"+"日一二三四五六日"[day];
  return `${frequency} ${hour.padStart(2,"0")}:${minute.padStart(2,"0")}`;
}
function buildCronJobRow(j, awayFromChat, showSchedule=false){
  const row=el("div","conv ingroup"+(showSchedule?" cron-row":"")+(!awayFromChat && j.conv===S.conv?" active":""));
  row.dataset.conv=j.conv;
  const body=el("div","cvbody");
  // 跟普通会话/语音任务行同一套判断:S.live 有值(SSE 收到 start~done 之间的事件)
  // 才闪烁,没有则退回未读灰点——之前这里漏了这个分支,定时任务运行中永远不闪。
  if(j.reminders_enabled!==false){
    if(S.live[j.conv]){ const dot=el("span","livedot"); dot.title="AI 正在回复中"; body.append(dot); }
    else if(cronJobUnread(j)) { const dot=el("span","reviewdot"); dot.title="有新内容"; body.append(dot); }
  }else{
    const muted=el("span","cron-muted-icon"); muted.innerHTML=ic("bellOff"); muted.title="已关闭提醒";
    muted.setAttribute("role","img"); muted.setAttribute("aria-label",muted.title); body.append(muted);
  }
  const ct=el("div","ct"); ct.textContent=j.title||"定时任务";
  if(!j.enabled) ct.style.opacity="0.5";
  body.append(ct);
  if(showSchedule){
    ct.title=ct.textContent;
    if(!j.enabled){ const paused=el("span","cron-paused"); paused.textContent="停用"; body.append(paused); }
    const plan=el("span","cron-schedule"); plan.textContent=compactCronSchedule(j.schedule_desc);
    plan.title=plan.textContent; if(plan.textContent) body.append(plan);
  }else{
    const tm=fmtTime(j.last_ts); if(tm){ const tmEl=el("span","ctime"); tmEl.textContent=tm; body.append(tmEl); }
    bindCronDrag(row,j.job_id);
  }
  const more=el("button","more"); more.textContent="⋯"; more.title="更多";
  more.onclick=ev=>{ev.stopPropagation();openConvMenu(more,j.conv);}; body.append(more);
  row.append(body);
  row.onclick=()=>openConv(j.conv);
  return row;
}
// 定时任务拖拽排序(复用项目拖拽模式:HTML5 DnD,拖起半透明,落地蓝线提示)
function bindCronDrag(row, jobId){
  row.draggable=true;
  row.ondragstart=ev=>{
    if(ev.target.closest(".more")){ev.preventDefault();return;}
    ev.dataTransfer.effectAllowed="move";
    ev.dataTransfer.setData("text/plain",jobId);
    S._cronDragSrc=jobId;
    setTimeout(()=>row.classList.add("dragging"),0);
  };
  row.ondragend=()=>{row.classList.remove("dragging");S._cronDragSrc=null;};
  row.ondragover=ev=>{if(!S._cronDragSrc||S._cronDragSrc===jobId)return;ev.preventDefault();ev.dataTransfer.dropEffect="move";row.classList.add("dragover");};
  row.ondragleave=()=>row.classList.remove("dragover");
  row.ondrop=ev=>{
    ev.preventDefault();row.classList.remove("dragover");
    const src=ev.dataTransfer.getData("text/plain");
    if(src&&src!==jobId) reorderCronJob(src,jobId);
  };
}
function reorderCronJob(srcId,targetId){
  const arr=S.cronJobs;
  const si=arr.findIndex(j=>j.job_id===srcId), ti=arr.findIndex(j=>j.job_id===targetId);
  if(si<0||ti<0)return;
  const [item]=arr.splice(si,1); arr.splice(ti,0,item);
  renderConvs();
  api("/cron/jobs/reorder",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({order:arr.map(j=>j.job_id)})}).catch(()=>{});
}
// 单条本机系统任务行(launchd/crontab,只读):点进去看脚本内容 + 日志尾部(openSystemTaskModal)。
// 没有专属会话,不走 openConv;没有「⋯」菜单——增删改去改 plist/crontab 本身,这里只读。
function buildSystemTaskRow(t){
  const row=el("div","conv ingroup systask");
  const body=el("div","cvbody");
  const ct=el("div","ct"); ct.textContent=t.name||"系统任务";
  body.append(ct);
  // resident(常驻守护进程):没在跑才是异常——launchctl 里查不到 PID 意味着该常驻的
  // 进程挂了。scheduled(定时触发):没在跑是常态(等下次触发),只在"未加载"或
  // "上次退出码非 0"时才提示,不对 running 状态本身做判断(触发间隙必然是 false)。
  if(t.enabled===false){
    const b=el("span","stbadge sterr"); b.textContent="未加载"; body.append(b);
  }else if(t.task_type==="resident"){
    const ok=t.running===true;
    const b=el("span","stbadge "+(ok?"stok":"sterr")); b.textContent=ok?"运行中":"已停止"; body.append(b);
  }else if(t.last_exit_code){
    const b=el("span","stbadge sterr"); b.textContent="上次失败"; body.append(b);
  }
  const tm=el("span","ctime"); tm.textContent=t.schedule_desc||""; body.append(tm);
  row.append(body);
  row.onclick=()=>openSystemTaskModal(t);
  return row;
}
// 项目分组拖拽排序(原生 HTML5 DnD:桌面拖起手感好,鼠标移动量够才触发,不影响原有点击展开)
function bindProjDrag(h, hash){
  h.draggable = true;
  h.ondragstart = ev=>{
    if(ev.target.closest(".pgadd,.pgmore")){ ev.preventDefault(); return; }   // 加号/更多按钮不触发拖拽
    ev.dataTransfer.effectAllowed = "move";
    ev.dataTransfer.setData("text/plain", hash);
    S.dragSrc = hash;
    setTimeout(()=>h.classList.add("dragging"), 0);   // 下一 tick 加,免得拖拽预览图也变半透明
  };
  h.ondragend = ()=>{ h.classList.remove("dragging"); S.dragSrc=null; };
  h.ondragover = ev=>{ if(!S.dragSrc || S.dragSrc===hash) return; ev.preventDefault(); ev.dataTransfer.dropEffect="move"; h.classList.add("dragover"); };
  h.ondragleave = ()=> h.classList.remove("dragover");
  h.ondrop = ev=>{
    ev.preventDefault(); h.classList.remove("dragover");
    const src = ev.dataTransfer.getData("text/plain");
    S.dragMoved = true;   // 拖拽落地这一下,别顺带触发 h.onclick 里的展开/收起
    if(src && src!==hash) reorderProject(src, hash);
  };
}
function reorderProject(srcHash, targetHash){
  // 拖的是 Agent 行,顺序存回项目表(Agent 列表按项目顺序排)
  const arr=S.agents;
  const si=arr.findIndex(a=>a.project_hash===srcHash), ti=arr.findIndex(a=>a.project_hash===targetHash);
  if(si<0 || ti<0) return;
  const [item]=arr.splice(si,1); arr.splice(ti,0,item);
  renderConvs();
  api("/projects/reorder",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({order:arr.filter(a=>a.project_hash).map(a=>a.project_hash)})}).catch(()=>{});
}
// 在指定项目下开新会话(顶部 ＋新任务 用当前活跃项目;分组 ＋ 用该分组)。
// focus=false 用于 APP 启动时静默落地到一个新任务——不弹键盘打扰用户。
// expand=false 同样只用于 APP 启动时的静默落地:别把用户上次手动折叠的分组重新展开。
function newChatIn(hash, focus, expand){
  S.project=hash;
  if(expand!==false){ S.expanded.add(grpKey(hash)); saveExpanded(); }
  // 同项目下若已有一个还没发出第一条消息的草稿会话(draft=true,turns=0),直接复用它
  // (连同它在 localStorage 里存的输入框草稿一起带回来),不再另起一个空会话——
  // 否则"新任务→打几个字→切走→再点新任务"每次都会把刚才的草稿会话晾在一边。
  const existing = S.convs.find(c=>isDraftConv(c.conv) && c.turns===0 && convProject(c.conv)===hash);
  if(existing){ openConv(existing.conv, expand===false); if(focus!==false) $("#ta").focus(); return; }
  const conv="session:"+crypto.randomUUID().replaceAll("-", "");
  const owner=projAgent(hash);
  S.convs.unshift({conv,title:"新任务",turns:0,last_ts:null,draft:true,
    project_hash:hash||null,agent_id:owner ? owner.id : (hash ? null : "general")});
  openConv(conv, expand===false);
  if(focus!==false) $("#ta").focus();
}
function newChat(){ newChatIn(S.project); }

// ── 前进 / 后退:在「看过的视图」之间来回切(会话 / 工作台 / 语音通话)────────────
// 浏览器历史不参与(PWA 没有地址栏,也不想污染系统返回手势),自己维护一条栈。
// 入口在 openConv / openWorkbench / openCallView 里各调一次 navRecord;
// 前进后退本身也会走这些入口,靠 NAV.replaying 挡住,不重复入栈。
const NAV = {stack:[], idx:-1, replaying:false};
const NAV_MAX = 50;
function navSame(a, b){ return !!a && !!b && a.kind===b.kind && a.conv===b.conv && a.jobId===b.jobId; }
function navRecord(entry){
  vococoLazy.cancel();  // 加载期间已切到别处,旧入口到货后不能抢回页面。
  if(NAV.replaying || navSame(NAV.stack[NAV.idx], entry)) return;
  NAV.stack.splice(NAV.idx+1);          // 后退之后再开新视图 → 丢掉原来的「前进」分支
  NAV.stack.push(entry);
  if(NAV.stack.length>NAV_MAX) NAV.stack.shift();
  NAV.idx=NAV.stack.length-1;
  navSync();
}
// 草稿会话发出第一条后 local-xxx 转正成真实 id,栈里的旧 id 跟着改,否则退回去是个空草稿
function navRetag(oldConv, newConv){
  NAV.stack.forEach(e=>{ if(e.conv===oldConv) e.conv=newConv; });
}
// 会话被删:从栈里摘掉,并把相邻的重复项合并,免得退回一个已不存在的会话。
// 指针按原位置换算:当前项被删/被合并时,落到它前面最近一个留下来的项上
function navForget(conv){
  const kept=[]; let idx=-1;
  NAV.stack.forEach((e,i)=>{
    if(e.conv!==conv && !navSame(e, kept[kept.length-1])) kept.push(e);
    if(i===NAV.idx) idx=kept.length-1;
  });
  NAV.stack=kept; NAV.idx=kept.length ? Math.max(idx,0) : -1;
  navSync();
}
function navGo(delta){
  const next=NAV.idx+delta;
  if(next<0 || next>=NAV.stack.length) return;
  NAV.idx=next; navSync();
  const e=NAV.stack[next];
  NAV.replaying=true;
  try{
    if(e.kind==="library") openLibrary();
    else if(e.kind==="workbench") openWorkbench();
    else if(e.kind==="automation") openAutomationWorkbench(e.jobId);
    else if(e.kind==="call") openCallView({conv:e.conv,agentId:e.agentId,replay:true});
    else openConv(e.conv);
  }finally{ NAV.replaying=false; }   // 三个入口的入栈都在同步段里,await 之前就已跳过
}
function navSync(){
  const b=$("#navBack"), f=$("#navFwd"); if(!b||!f) return;
  b.disabled = NAV.idx<=0;
  f.disabled = NAV.idx>=NAV.stack.length-1;
}

async function removeProject(hash){
  try{ await api("/projects/remove",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({hash})}); }
  catch(e){ alert("移除失败"); return; }
  S.expanded.delete(hash); saveExpanded();
  const activeGone = convProject(S.conv)===hash;   // 当前会话属于被移除项目 → 回落主会话
  if(S.project===hash) S.project=null;
  await loadProjects();
  if(activeGone){ openConv("main"); } else { renderConvs(); }
}

async function pinConv(conv, pinned, archiveRow=null){
  const c=archiveRow || findConv(conv), wasPinned=!!c?.pinned;
  if(c) c.pinned=pinned;  // 乐观更新,立即重渲
  renderConvs();
  try{
    const r=await api("/conv/pin",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv,pinned})});
    if(!r.ok) throw new Error("HTTP "+r.status);
  }
  catch(e){ if(c) c.pinned=wasPinned; renderConvs(); alert("稍后处理设置失败"); }
  if(archiveRow) await refreshEventSidebar(archiveRow);
  else await Promise.all([loadConvs(true), loadVoiceSidebar(true), loadCronSidebar(true)]);
  renderConvs();
}

// 目录浏览器弹窗
// 只给 Agent 选目录用(openDirPicker):「确定」把路径交给 S.dirPick
async function openDirPicker(title, okText, onPick){
  S.dirPick=onPick;
  $("#pmTitle").textContent=title; $("#pmCreate").textContent=okText;
  $("#projModal").hidden=false; await browseTo("");
}
function closeProjModal(){ $("#projModal").hidden=true; S.dirPick=null; }
async function browseTo(dir){
  let d;
  try{ const r=await api("/browse"+(dir?("?dir="+encodeURIComponent(dir)):"")); d=await r.json(); }
  catch(e){ return; }
  S.browseDir=d.dir; $("#pmPath").value=d.dir;
  const box=$("#pmList"); box.innerHTML="";
  if(d.parent){ const up=el("div","pmrow pmup"); up.textContent="⬆ 上一级"; up.onclick=()=>browseTo(d.parent); box.append(up); }
  for(const e of d.entries){ const row=el("div","pmrow"); row.innerHTML=ic("folder")+" "+esc(e.name); row.onclick=()=>browseTo(e.path); box.append(row); }
  if(!d.entries.length){ const empty=el("div","pmrow pmup"); empty.textContent="(无子文件夹)"; box.append(empty); }
}
$("#pmGo").onclick = ()=>browseTo($("#pmPath").value.trim());
$("#pmPath").onkeydown = e=>{ if(e.key==="Enter") browseTo($("#pmPath").value.trim()); };
$("#pmCancel").onclick = closeProjModal;
$("#pmCreate").onclick = ()=>{
  const path=$("#pmPath").value.trim();
  if(!S.dirPick){ closeProjModal(); return; }
  if(!path){ alert("请先选或输入一个目录"); return; }
  const fn=S.dirPick; closeProjModal(); fn(path);
};
$("#projModal").onclick = e=>{ if(e.target===$("#projModal")) closeProjModal(); };

// ── 定时任务详情/编辑弹窗(点即生效,不走审批——见 cron/scheduler.py 注释)───────
// job 不传 = 新建模式;传了 = 编辑模式(表单回填该任务的字段,保存时打 update 接口)。
// 列表在侧栏「定时任务」分组里看,启停/删除在该任务的「⋯」菜单里操作,这个弹窗只管
// 「新建一条」或「编辑一条」的详情表单。
function autoResizeTA(ta){ta.style.height="auto";ta.style.height=ta.scrollHeight+"px";}
for(const ta of document.querySelectorAll("#cronForm textarea")) ta.addEventListener("input",()=>autoResizeTA(ta));
let _cronModelCache=null;
async function populateCronModelSelect(selected){
  const sel=$("#cfModel");
  if(!_cronModelCache){
    try{
      const r=await api("/models"); const d=await r.json();
      _cronModelCache=d.choices||[];
    }catch(e){ _cronModelCache=[]; }
  }
  sel.innerHTML="";
  for(const [v,label] of _cronModelCache){
    const o=document.createElement("option"); o.value=v; o.textContent=label; sel.appendChild(o);
  }
  // 不再留"默认模型"空选项——任务必须锁定一个具体模型(见 index.html curModel()
  // 的任务专属分支)。新建任务默认选 DeepSeek(周期任务偏好便宜稳定、不占官方订阅
  // 额度);编辑已有任务或找不到 DeepSeek 时退回原值/列表第一项。
  const deepseek=_cronModelCache.find(function(c){ return (c[0]||"").toLowerCase().indexOf("deepseek")>=0; });
  sel.value=selected || (deepseek && deepseek[0]) || (_cronModelCache[0] && _cronModelCache[0][0]) || "";
}
async function fetchCronJobDetail(id){
  const token=S.token, opts={cache:"no-store"};
  const checkLogin=()=>{ if(token!==S.token) throw new Error("登录已变更，请重新打开任务"); };
  const r=await api("/cron/jobs/detail?id="+encodeURIComponent(id),opts);
  let j;
  // 旧 aiohttp 未注册 GET 路由时返回纯文本；新后端的任务不存在是业务 JSON 404，不能降级。
  if((r.status===404 || r.status===405) && r.headers.get("content-type")?.startsWith("text/plain") &&
     (await r.text()).trim()===(r.status===404?"404: Not Found":"405: Method Not Allowed")){
    checkLogin();
    const list=await api("/cron/sidebar",opts), d=await list.json();
    if(!list.ok || d?.error || !Array.isArray(d?.jobs)) throw new Error(d?.error||"定时任务列表读取失败");
    j=d.jobs.find(row=>row?.job_id===id);
  }else{
    const d=await r.json();
    if(!r.ok || d?.error) throw new Error(d?.error||"定时任务详情读取失败");
    j=d?.job;
  }
  checkLogin();
  if(!id || !j || j.job_id!==id || typeof j.prompt!=="string" || !j.schedule?.kind ||
     !["title","mode","command","summarize_prompt","target","cwd","model","agent_id"].every(k=>Object.hasOwn(j,k)))
    throw new Error("定时任务详情不完整，请刷新后重试");
  return j;
}
const cronReminderSaves=new Set();
function cronReminderMenuItems(job){
  const {job_id:id,reminders_enabled:current}=job;
  if(![null,true,false].includes(current)) return [];
  const option=(value,label)=>({icon:"bell",label,keepOpen:true,cronReminderId:id,
    run:button=>saveCronReminders(id,value,button)});
  return [
    ...(current!==true ? [option(true,"设为完成也提醒")] : []),
    ...(current!==false ? [option(false,"关闭主动提醒")] : []),
    ...(current!==null ? [option(null,"恢复默认提醒")] : []),
  ];
}
function closeCronReminderMenus(id){
  const item=`[data-cron-reminder-id="${CSS.escape(id)}"]`;
  if(convMenuEl?.querySelector(item)) closeConvMenu();
  if(typeof apMenuEl!=="undefined" && apMenuEl?.querySelector(item)) closeApMenu();
}
async function saveCronReminders(id, enabled, button){
  if(cronReminderSaves.has(id)) return;
  const token=S.token;
  cronReminderSaves.add(id);
  if(button){ button.disabled=true; button.textContent="保存中…"; button.title=""; }
  try{
    const result=await agentPost("/cron/jobs/reminders",{id,reminders_enabled:enabled});
    if(result.reminders_enabled!==enabled) throw new Error("服务未确认提醒状态");
    if(token!==S.token) return;
    const job=S.cronJobs.find(j=>j.job_id===id);
    if(job) job.reminders_enabled=enabled;
    if(typeof syncAutomationJobReminders==="function") syncAutomationJobReminders(id,enabled);
    closeCronReminderMenus(id);
    renderConvs();
    await loadCronSidebar(true);
  }catch(e){
    if(token===S.token && button){ button.textContent="未保存，点击重试"; button.title=e.message; }
  }finally{ cronReminderSaves.delete(id); if(button) button.disabled=false; }
}

let cronModalSeq=0;
async function openCronModal(job){
  closeCronModal();
  const seq=cronModalSeq;
  if(job){
    try{ job=await fetchCronJobDetail(job.job_id); }
    catch(e){ if(seq===cronModalSeq) alert(e.message); return; }
    if(seq!==cronModalSeq) return;   // 后点的任务或新建表单优先
  }
  S.cronAgentId=null;   // 从 Agent 面板新建时由 agents.js 随后填上,任务挂到该 Agent 名下
  S.cronEditToken=S.token; S.cronEditTarget=job?.target??null;
  $("#cronModal").hidden=false;
  showCronForm(job);
}
function closeCronModal(){ ++cronModalSeq; $("#cronModal").hidden=true; S.cronEditId=null; }
function syncCronMode(){
  const script=$("#cfMode").value==="script";
  $("#cfScriptFields").hidden=!script;
  $("#cfPrompt").placeholder=script
    ? "脚本用途说明,如「检查外贸邮件和退信情况」"
    : "到点时要执行的指令,如「查一下今天的日历和待办,简短汇总」";
}
function syncCronTrigger(){
  const t=$("#cfTrigger").value;
  $("#cfCronFields").hidden = t!=="cron";
  $("#cfWebhookFields").hidden = t!=="webhook";
  $("#cfWatchFields").hidden = t!=="watch";
}
function cronHookUrl(job){
  const sch=job && job.schedule;
  if(!sch || sch.kind!=="webhook" || !sch.secret) return "";
  return location.origin+"/hook/"+encodeURIComponent(job.job_id)+"?key="+encodeURIComponent(sch.secret);
}
function showCronForm(job){
  S.cronEditId = job ? job.job_id : null;
  $("#cronModalTitle").textContent = job ? "编辑定时任务" : "＋ 新建定时任务";
  $("#cfSave").textContent = job ? "✓ 保存" : "✓ 创建";
  $("#cfName").value = job ? (job.name || job.title || "") : "";
  $("#cfMode").value = job && job.mode==="script" ? "script" : "agent";
  $("#cfPrompt").value = job ? (job.prompt || "") : "";
  $("#cfCommand").value = job ? (job.command || "") : "";
  $("#cfSummarizePrompt").value = job ? (job.summarize_prompt || "") : "";
  syncCronMode();
  // 一次性/间隔任务可保留原计划编辑名称，不因保存表单改变调度类型。
  S.cronOriginalSchedule=job?.schedule && ["once","interval"].includes(job.schedule.kind) ? {...job.schedule} : null;
  $("#cfTrigger").querySelector('option[value="preserve"]')?.remove();
  if(S.cronOriginalSchedule){
    const option=document.createElement("option"); option.value="preserve";
    option.textContent="保留原计划（"+(job.schedule_desc||job.schedule.kind)+"）"; $("#cfTrigger").append(option);
  }
  const expr = (job && job.schedule && job.schedule.kind==="cron") ? (job.schedule.expr||"") : "";
  const presetOpts=[...$("#cfPreset").options].map(o=>o.value);
  $("#cfPreset").value = expr && presetOpts.includes(expr) ? expr : "custom";
  $("#cfCron").value = expr;
  const kind = job && job.schedule ? job.schedule.kind : "cron";
  $("#cfTrigger").value = S.cronOriginalSchedule ? "preserve" : (kind==="webhook"||kind==="watch") ? kind : "cron";
  $("#cfHookUrl").value = cronHookUrl(job);
  $("#cfWatchPath").value = kind==="watch" ? (job.schedule.path||"") : "";
  $("#cfWatchGlob").value = kind==="watch" ? (job.schedule.glob||"") : "";
  syncCronTrigger();
  $("#cfCwd").value = job ? (job.cwd || "") : "";
  populateCronModelSelect(job ? (job.model || "") : "");
  requestAnimationFrame(()=>{for(const ta of document.querySelectorAll("#cronForm textarea")) autoResizeTA(ta);});
  if(!job) $("#cfName").focus();
}
function cronFormLoginCurrent(){
  if(S.cronEditToken===S.token) return true;
  closeCronModal(); alert("登录已变更，请重新打开任务"); return false;
}
async function saveCronJob(){
  if(!cronFormLoginCurrent()) return;
  const name=$("#cfName").value.trim(), prompt=$("#cfPrompt").value.trim();
  const cron=$("#cfCron").value.trim(), cwd=$("#cfCwd").value.trim();
  const mode=$("#cfMode").value, command=$("#cfCommand").value.trim();
  const summarize_prompt=$("#cfSummarizePrompt").value.trim();
  if(!name || !prompt){ alert("任务名称和执行说明不能为空"); return; }
  if(mode==="script" && !command){ alert("脚本任务需要填写要执行的命令"); return; }
  const trigger=$("#cfTrigger").value;
  let schedule;
  if(trigger==="preserve" && S.cronOriginalSchedule){
    schedule={...S.cronOriginalSchedule};
  }else if(trigger==="webhook"){
    schedule={kind:"webhook"};   // secret 由服务端生成/沿用
  }else if(trigger==="watch"){
    const path=$("#cfWatchPath").value.trim();
    if(!path){ alert("请填写要监听的目录"); return; }
    schedule={kind:"watch", path, glob:$("#cfWatchGlob").value.trim()||"*"};
  }else{
    if(!cron){ alert("请选一个预设频率,或填自定义 cron 表达式"); return; }
    schedule={kind:"cron", expr:cron};
  }
  const editId=S.cronEditId;
  const model=$("#cfModel").value;
  const body={name, prompt, schedule, cwd, model, mode, command, summarize_prompt};
  if(editId){ body.id=editId; body.target=S.cronEditTarget; }
  else if(S.cronAgentId) body.agent_id=S.cronAgentId;
  let d;
  try{
    const r=await api(editId?"/cron/jobs/update":"/cron/jobs/create",
      {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
    d=await r.json();
  }catch(e){ alert(editId?"保存失败":"创建失败"); return; }
  if(d.error){ alert(d.error); return; }
  // 新建的 Webhook 任务:保存后才有链接,留在弹窗里给用户复制
  if(!editId && d.job && d.job.schedule && d.job.schedule.kind==="webhook"){
    S.cronEditId=d.job.id;
    $("#cronModalTitle").textContent="编辑定时任务"; $("#cfSave").textContent="✓ 保存";
    $("#cfHookUrl").value=cronHookUrl({job_id:d.job.id, schedule:d.job.schedule});
    await loadCronSidebar(true);
    return;
  }
  closeCronModal(); await loadCronSidebar(true);
}
async function toggleCronJob(id, enabled){
  try{
    const r=await api("/cron/jobs/enable",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id,enabled})});
    const d=await r.json(); if(!r.ok || d.error) throw new Error(d.error||"操作失败");
  }catch(e){ alert(e.message||"操作失败"); return; }
  await loadCronSidebar(true);
}
async function deleteCronJob(id, title, conv){
  if(!confirm(`删除定时任务「${title||""}」?这条任务的历史记录也会一起删掉,不可恢复。`)) return;
  const wasActive = conv && S.conv===conv;
  const previous=S.cronJobs;
  S.cronJobs=S.cronJobs.filter(j=>j.job_id!==id);  // 乐观删除：点击后立刻从侧栏消失
  renderConvs(); syncCronHeader(); syncMoreHeader();
  if(wasActive) openConv("main");   // 删的是当前正开着的任务会话 → 切回主会话
  try{
    const r=await api("/cron/jobs/delete",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})});
    const d=await r.json();
    if(!r.ok || d.error) throw new Error(d.error||"删除失败");
  }catch(e){
    S.cronJobs=previous;  // 服务端拒绝/网络失败：原样回滚
    renderConvs(); syncCronHeader(); syncMoreHeader();
    alert(e.message||"删除失败"); return;
  }
  await loadCronSidebar(true);  // 成功后以服务端数据最终校准
}
$("#cfPreset").onchange = ()=>{ const v=$("#cfPreset").value; if(v!=="custom") $("#cfCron").value=v; };
$("#cfMode").onchange = syncCronMode;
$("#cfTrigger").onchange = syncCronTrigger;
$("#cfHookRotate").onclick = async ()=>{
  if(!cronFormLoginCurrent()) return;
  const id=S.cronEditId; if(!id || !$("#cfHookUrl").value){ alert("保存后才会生成链接"); return; }
  if(!confirm("重新生成密钥后,旧链接(包括快捷指令里存的)立刻失效,需要换成新链接。继续?")) return;
  let d;
  try{ d=await (await api("/cron/jobs/rotate-secret",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})})).json(); }
  catch(e){ alert("重新生成失败"); return; }
  if(d.error){ alert(d.error); return; }
  $("#cfHookUrl").value=cronHookUrl({job_id:id, schedule:d.job.schedule});
  await loadCronSidebar(true);
};
$("#cfHookCopy").onclick = async ()=>{
  if(!cronFormLoginCurrent()) return;
  const v=$("#cfHookUrl").value; if(!v){ alert("保存后才会生成链接"); return; }
  try{ await navigator.clipboard.writeText(v); $("#cfHookCopy").textContent="已复制"; setTimeout(()=>$("#cfHookCopy").textContent="复制",1500); }
  catch(e){ $("#cfHookUrl").select(); }
};
$("#cfCancel").onclick = closeCronModal;
$("#cfSave").onclick = saveCronJob;
$("#cronModal").onclick = e=>{ if(e.target===$("#cronModal")) closeCronModal(); };
// 任务会话标题栏右侧的操作区(打开这条 cron-task 会话时才显示,见 syncCronHeader):
// 启停开关和编辑图标直出;「⋯」里只剩删除(slim 模式),编辑/启停不用多点一层
$("#convCronEditBtn").innerHTML = ic("edit");
$("#convCronToggle").onclick = ()=>{ const j=S.cronJobs.find(x=>x.conv===S.conv); if(j) toggleCronJob(j.job_id, !j.enabled); };
$("#convCronEditBtn").onclick = ()=>{ const j=S.cronJobs.find(x=>x.conv===S.conv); if(j) openCronModal(j); };
$("#convCronMore").onclick = ev=>{ ev.stopPropagation(); openConvMenu($("#convCronMore"), S.conv, true); };
$("#convMoreBtn").onclick = ev=>{ ev.stopPropagation(); openConvMenu($("#convMoreBtn"), S.conv, false); };

// ── 本机系统任务详情弹窗(只读)────────────────────────────────────────────
// 点开一行,按需拉 /system/tasks/detail(脚本内容+日志尾部不放列表接口里,见 web.py 注释)。
async function openSystemTaskModal(t){
  $("#sysTaskModal").hidden=false;
  $("#stModalTitle").textContent=t.name||"系统任务";
  let statusLabel = "";
  if(t.source==="launchd"){
    if(t.enabled===false) statusLabel="未加载";
    else if(t.task_type==="resident") statusLabel=t.running?"运行中":"已停止";
    else statusLabel=t.running?"运行中":"待触发";
    // resident 类型当前健康(running)时,历史退出码只是噪音(可能是很久前一次正常重载
    // 留下的);只有"已停止"或 scheduled 类型才值得带出来当诊断线索
    const showExitCode = t.last_exit_code && !(t.task_type==="resident" && t.running);
    if(showExitCode) statusLabel+=` · 上次退出码 ${t.last_exit_code}`;
  }
  $("#stMeta").textContent=`来源:${t.source==="launchd"?"launchd":"crontab"} · 调度:${t.schedule_desc||"?"}`
    +(statusLabel ? ` · ${statusLabel}` : "");
  $("#stCommand").textContent=t.command||"";
  $("#stScript").textContent="加载中…";
  $("#stLogs").innerHTML="";
  try{
    const r=await api("/system/tasks/detail?id="+encodeURIComponent(t.id));
    const d=(await r.json()).task;
    $("#stScript").textContent=d.script_content || d.script_error || "(无脚本内容)";
    const logEntries=Object.entries(d.logs||{});
    if(!logEntries.length){
      const empty=el("div","stlogempty"); empty.textContent="(无日志文件)"; $("#stLogs").append(empty);
    }
    for(const [path,tail] of logEntries){
      const h=el("div","stlogpath"); h.textContent=path; $("#stLogs").append(h);
      const pre=el("pre","stpre"); pre.textContent=tail||"(空)"; $("#stLogs").append(pre);
    }
  }catch(e){ $("#stScript").textContent="加载失败"; }
}
function closeSystemTaskModal(){ $("#sysTaskModal").hidden=true; }
$("#stClose").onclick = closeSystemTaskModal;
$("#sysTaskModal").onclick = e=>{ if(e.target===$("#sysTaskModal")) closeSystemTaskModal(); };

// 会话操作属于首页,不能随设置面板一起延迟。
// 会话「更多」浮层菜单(单例):点 ⋯ 弹出,重命名/置顶/归档/复制/删除,点即执行(不再二次确认)
let convMenuEl=null, convMenuBtn=null;
function closeConvMenu(){
  const keyboardFocus=convMenuEl?.contains(document.activeElement) ? convMenuBtn?.closest("[data-keyboard-key]")?.dataset.keyboardKey : null;
  if(convMenuBtn){ convMenuBtn.classList.remove("on"); convMenuBtn=null; }
  if(convMenuEl){ convMenuEl.remove(); convMenuEl=null; }
  if(keyboardFocus) window.vococoKeyboard?.restoreSidebar({key:keyboardFocus});
}
// 触屏左滑会话行露出归档/删除(iOS 邮件同款手势,比长按更符合触屏习惯)
const SWIPE_W=108;   // 需与 CSS .cvact 宽度一致(归档+置顶+删除,3个按钮)
function closeSwipe(row){ row.classList.remove("swiped"); if(S.swipedConv===row.dataset.conv) S.swipedConv=null; }
function closeAllSwipes(except){
  $("#convBody").querySelectorAll(".conv.swiped").forEach(r=>{ if(r!==except) closeSwipe(r); });
}
function bindSwipe(row, body, act){
  let startX=0, startY=0, dx=0, lock=null, dragging=false;
  row.addEventListener("touchstart", ev=>{
    if(ev.touches.length!==1) return;
    startX=ev.touches[0].clientX; startY=ev.touches[0].clientY;
    dx=0; lock=null; dragging=false;
    row.classList.add("swiping");
  }, {passive:true});
  row.addEventListener("touchmove", ev=>{
    if(ev.touches.length!==1) return;
    const x=ev.touches[0].clientX, y=ev.touches[0].clientY, ddx=x-startX, ddy=y-startY;
    if(lock===null) lock = Math.abs(ddx)>Math.abs(ddy)+4 ? "x" : (Math.abs(ddy)>Math.abs(ddx)+4 ? "y" : null);
    if(lock!=="x") return;   // 竖向滑动交给列表滚动,不拦截
    dragging=true;
    const base = row.classList.contains("swiped") ? -SWIPE_W : 0;
    dx = Math.max(-SWIPE_W, Math.min(0, base+ddx));
    body.style.transform="translateX("+dx+"px)"; act.style.transform="translateX("+(SWIPE_W+dx)+"px)";
  }, {passive:true});
  const end=()=>{
    row.classList.remove("swiping");
    body.style.transform=""; act.style.transform="";
    if(dragging){
      row._justSwiped=true;
      if(dx<=-SWIPE_W/2){ closeAllSwipes(row); row.classList.add("swiped"); S.swipedConv=row.dataset.conv; } else closeSwipe(row);
    }
    dragging=false;
  };
  row.addEventListener("touchend", end);
  row.addEventListener("touchcancel", end);
}
$("#convBody").addEventListener("scroll", ()=>closeAllSwipes());
function openConvMenu(btn, conv, slim){
  if(convMenuBtn===btn){ closeConvMenu(); return; }   // 再点一次同一个 → 收起
  closeHeaderPopovers();
  convMenuBtn=btn; btn.classList.add("on");
  const m=el("div","convmenu"); m.style.visibility="hidden";
  // 定时任务会话:菜单换成编辑/启停/删除(归档对定时任务没意义,见 buildCronJobRow)。
  // slim=true（标题栏「⋯」）：只省略标题栏已有的启停、编辑操作。
  // 直接按 conv 精确匹配 S.cronJobs(不再靠前缀字符串猜,理由同 syncCronHeader)。
  const cronJob=(S.cronJobs||[]).find(x=>x.conv===conv);
  if(cronJob){
    const job=cronJob;
    const overview=el("button","cmitem"); overview.innerHTML=ic("grid")+" 在总览中查看";
    overview.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); openAutomationWorkbench(job.job_id); };
    m.append(overview);
    for(const item of cronReminderMenuItems(job)){
      const reminders=el("button","cmitem"); reminders.innerHTML=ic(item.icon)+" "+item.label;
      reminders.dataset.cronReminderId=item.cronReminderId;
      reminders.onclick=ev=>{ ev.stopPropagation(); item.run(reminders); };
      m.append(reminders);
    }
    const pin=el("button","cmitem"); pin.innerHTML=ic("pin")+(job.pinned?" 取消稍后处理":" 稍后处理");
    pin.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); pinConv(conv, !job.pinned); };
    m.append(pin);
    if(!slim){
      const edit=el("button","cmitem"); edit.innerHTML=ic("edit")+" 编辑";
      edit.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); if(job) openCronModal(job); };
      m.append(edit);
      const enabled=job?!!job.enabled:true;
      const tg=el("button","cmitem"); tg.innerHTML=ic(enabled?"stop":"zap")+" "+(enabled?"停用":"启用");
      tg.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); if(job) toggleCronJob(job.job_id, !job.enabled); };
      m.append(tg);
    }
    const del=el("button","cmitem danger"); del.innerHTML=ic("trash")+" 删除";
    del.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); if(job) deleteCronJob(job.job_id, job.title, job.conv); };
    m.append(del);
  }else{
    const convObj=findConv(conv);
    const isMain=conv==="main";
    const isPinned=!!(convObj&&convObj.pinned);
    const ren=el("button","cmitem"); ren.innerHTML=ic("edit")+" 重命名";
    ren.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); renameConv(conv); };
    m.append(ren);
    if(!isMain){
      const pin=el("button","cmitem"); pin.innerHTML=ic("pin")+(isPinned?" 取消稍后处理":" 稍后处理");
      pin.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); pinConv(conv, !isPinned); };
      m.append(pin);
    }
    const isArch=!!(convObj&&convObj.archived);
    const arch=el("button","cmitem"); arch.innerHTML=ic("folder")+" "+(isArch?"取消归档":"归档");
    arch.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); toggleArchive(conv); };
    m.append(arch);
    const cpy=el("button","cmitem"); cpy.innerHTML=ic("copy")+" 复制";
    cpy.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); duplicateConv(conv); };
    m.append(cpy);
    const del=el("button","cmitem danger"); del.innerHTML=ic("trash")+" 删除";
    del.onclick=ev=>{ ev.stopPropagation(); closeConvMenu(); delConv(conv); };
    m.append(del);
  }
  document.body.append(m); convMenuEl=m;
  // 右对齐按钮,默认显示在其下方;贴到视口底部时自动上翻
  const r=btn.getBoundingClientRect();
  let top=r.bottom+4, left=r.right-m.offsetWidth;
  if(top+m.offsetHeight>window.innerHeight) top=r.top-4-m.offsetHeight;
  m.style.top=Math.max(6,top)+"px"; m.style.left=Math.max(6,left)+"px"; m.style.visibility="visible";
}
document.addEventListener("click", closeConvMenu);       // 点空白处关闭
$("#convBody").addEventListener("scroll", closeConvMenu); // 列表滚动时关闭,避免菜单错位
document.addEventListener("click", e=>{ if(!e.target.closest(".conv")) closeAllSwipes(); });  // 点空白处收起滑开的行

$("#messages").addEventListener("scroll", ()=>{
  const movedUp=trackMessageScroll();
  updateScrollBtn();
  // 换会话清空 DOM 也会触发 scroll，不能把它当成用户上翻。
  if(movedUp && $("#messages").scrollTop<100 && S.histLoading!==S.conv && typeof loadEarlierHistory === "function") loadEarlierHistory();
}, {passive:true}); // 流式时用户上翻→显示↓按钮

// 按 conv id 找会话对象:普通会话在 S.convs,后台任务(语音/cron)行分别在 S.voiceSidebar.tasks / S.cronJobs
// (2026-07-29:定时任务漏查这里,导致打开定时任务会话时顶部上下文占用图标读不到数据而隐藏)
function convLookupLists(){ return [S.convs, S.voiceSidebar?.tasks, S.cronJobs, S.searchConvs, S.homeConvs]; }
// Agent 状态汇总会反复按 id 查会话。索引仅在本次同步渲染内有效，下一帧不会拿到旧行。
let renderConvLookup=null;
function withConvLookupIndex(draw){
  if(renderConvLookup) return draw();
  const lists=[...new Set(convLookupLists())].filter(Boolean), index=new Map();
  let next=0;
  renderConvLookup=conv=>{
    // 前面的来源命中就不碰后面的搜索结果和全量历史；同 id 始终保留第一条。
    while(!index.has(conv) && next<lists.length){
      for(const row of lists[next++]){ if(!index.has(row.conv)) index.set(row.conv,row); }
    }
    return index.get(conv);
  };
  try{ return draw(); }finally{ renderConvLookup=null; }
}
function findConv(conv){
  if(renderConvLookup) return renderConvLookup(conv);
  for(const list of convLookupLists()){
    const row=list?.find(x=>x.conv===conv); if(row) return row;
  }
}
async function delConv(conv){
  // 语音/定时任务行不在 S.convs 里,从各自所在的列表里乐观移除(定时任务目前走 openConvMenu 的
  // deleteCronJob 专用分支,不会真的调到这里,这里补上纯防御,免得以后加了滑动删除入口却漏改)
  const list = S.convs.some(x=>x.conv===conv) ? S.convs
    : (S.voiceSidebar.tasks||[]).some(x=>x.conv===conv) ? S.voiceSidebar.tasks
    : (S.cronJobs||[]).some(x=>x.conv===conv) ? S.cronJobs
    : (S.searchConvs||[]).some(x=>x.conv===conv) ? S.searchConvs
    : (S.homeConvs||[]).some(x=>x.conv===conv) ? S.homeConvs
    : null;
  if(!list) return;
  const idx=list.findIndex(x=>x.conv===conv);
  const removed=list[idx], wasActive=(S.conv===conv);
  // 乐观假删:先从列表移除并立即重绘,不等服务器
  list.splice(idx,1); delete S.histCache[conv]; idbDel("hist:"+conv); delete S.live[conv]; delete S.streamSnap[conv]; markLive(); renderConvs();
  navForget(conv);
  if(wasActive) openConv(S.convs[0]?S.convs[0].conv:"main");   // 删的是当前会话→切到最近一个
  // 纯本地会话(从未发过消息)服务端没有记录,删完即止
  if(removed.draft || String(conv).startsWith("local-")) return;
  try{
    const r=await api("/conv/delete",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv})});
    const j=await r.json().catch(()=>({}));
    if(!r.ok || !j.ok && !j.need_confirm) throw new Error(j.error||"删除失败");
    if(j.need_confirm){
      // 会话 worktree 里有未提交改动/未合并提交:先回滚乐观假删,弹三选——
      // 归档保留(只提醒不丢内容)/ 仍然删除(force,worktree 内容一起丢) / 取消
      list.splice(idx,0,removed); renderConvs();
      const choice=await delConfirmChoice(dirtyBits(j.dirty||{}));
      if(choice==="archive"){ toggleArchive(conv); return; }  // 归档保留:代码留 worktree,只提醒不回收
      if(choice!=="delete") return;                            // 取消:列表已恢复
      const forceResp=await api("/conv/delete",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv,force:true})});
      const forceData=await forceResp.json().catch(()=>({}));
      if(!forceResp.ok || !forceData.ok) throw new Error(forceData.error||"删除失败");
      // force 删除成功后行已被回滚恢复,需再移除一次(否则残留到刷新还看得到)
      const f=list.findIndex(x=>x.conv===conv);
      if(f>=0){
        list.splice(f,1); delete S.histCache[conv]; idbDel("hist:"+conv); delete S.live[conv]; delete S.streamSnap[conv]; markLive(); renderConvs();
      }
    }
    if(Array.isArray(j.cleanup) && j.cleanup.length){
      alert("聊天已删除，以下副本暂时保留：\n"+j.cleanup.map(x=>x.path+"："+x.reason).join("\n"));
    }
    // 独立首页缓存/搜索缓存可能还有副本，只在服务端确认删除后清理。
    S.homeConvsVersion++;
    if(S.homeConvs) S.homeConvs=S.homeConvs.filter(c=>c.conv!==conv);
    S.searchConvs=S.searchConvs.filter(c=>c.conv!==conv);
    if(S.sidebarPages){
      const refresh=removed.task_id || conv.startsWith("task:") ? loadVoiceSidebar : loadConvs;
      refresh(true).catch(()=>{});  // 服务端已删；重算分组数量并补回被挤到下一页的行。
    }
    if($("#empty").style.display==="flex") renderEmptyRecent();
  }catch(err){
    // 删除失败:回滚列表并提示(行可能已恢复,先确认不在再插,避免重复行)
    if(!list.some(x=>x.conv===conv)) list.splice(idx,0,removed);
    renderConvs();
    alert((err&&err.message)||"删除失败,已恢复该会话");
  }
}
// 删除会话三选确认(worktree 有未提交改动时):归档保留 / 仍然删除 / 取消。
// 返回 "archive" | "delete" | "cancel"。
function delConfirmChoice(bits){
  return new Promise(res=>{
    const m=$("#delModal");
    $("#delDirty").textContent="该会话的代码还有 "+bits+",直接删除会全部丢失。";
    const done=v=>{ m.hidden=true; m.onclick=null; res(v); };
    $("#delArchive").onclick=()=>done("archive");
    $("#delForce").onclick=()=>done("delete");
    $("#delCancel").onclick=()=>done("cancel");
    m.onclick=e=>{ if(e.target===m) done("cancel"); };  // 点遮罩 = 取消
    m.hidden=false;
  });
}
async function renameConv(conv){
  const c=findConv(conv); if(!c) return;
  const title=(prompt("重命名会话", c.title||"")||"").trim();
  if(!title || title===c.title) return;
  const prev=c.title;
  c.title=title; renderConvs();   // 乐观更新,立即重绘
  // 纯本地会话(从未发过消息)服务端没有记录,改名只停在本地——发出第一条消息后
  // conv 会转正成新 key(见 composer.js sendMsg 的 wasLocal 分支),这里存了也白存
  if(isDraftConv(conv)) return;
  try{
    const r=await api("/conv/rename",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv,title})});
    const j=await r.json().catch(()=>({}));
    if(!j.ok) throw new Error();
  }catch(e){
    c.title=prev; renderConvs(); alert("重命名失败");
  }
}
async function duplicateConv(conv){
  try{
    const r=await api("/conv/duplicate",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv})});
    const j=await r.json().catch(()=>({}));
    if(!j.conv){ alert("复制失败"); return; }
    await loadConvs();  // 列表刷新出新副本(ts 已刷新,顶到最前)
    openConv(j.conv);   // 直接打开副本,标题「原标题副本」立即可见
  }catch(err){ alert("复制失败"); }
}
