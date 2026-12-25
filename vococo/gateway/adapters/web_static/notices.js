"use strict";
// 2026-09-28 铃铛:所有「等你回答的提问 / 等你批的操作」汇总在标题栏右上角(后端见 memory/notices.py)。
// 2026-10-10 加「拍板」:各 Agent 用 request_decision 放进来的待决事项,点选项 = 发回该 Agent 主会话执行。
// 等待中的选项直接点 = 按时回答;已超时的点了 = 把选择补回原会话让它接着干(gateway/notice_actions.py)。
// 与内联脚本同属全局作用域(无构建步骤),依赖 app-core / markdown / stream 里的 api、esc、mdToHtml、openConv 等。

const NTC = { items:[], seen:new Set(), loading:null, refreshPending:false };
const NTC_ICON = { "允许一次":"✅", "本次会话都允许":"♾️", "本轮任务都允许":"♾️", "永远允许":"📌", "拒绝":"🛑" };

// 铃铛在侧栏底部「筛选」按钮旁(#noticeBtn),有待处理时显示红底数字。手机上侧栏默认收起,
// 所以同时给 body 挂 has-notices,各视图「打开侧栏」的按钮上出一个小红点(见 styles.css)。
$("#noticeBtn").innerHTML = ic("bell") + '<span class="ntbadge" hidden></span>';

function loadNotices(invalidate=false){
  if(!NTC.loading || invalidate) NTC.refreshPending = true;
  return NTC.loading ||= refreshNotices();
}

async function refreshNotices(){
  try{
    while(NTC.refreshPending){
      NTC.refreshPending = false;
      const knownIds = knownNoticeChoices();
      let data;
      try{
        const r = await api("/notices", {cache:"no-store"});
        if(!r.ok) continue;
        data = await r.json();
      }catch(e){ continue; }
      // 请求途中来了变更事件，旧快照不再渲染，再拉一遍最新状态。
      if(NTC.refreshPending) continue;
      if(Array.isArray(data.waiting_clarify_ids)){
        const waiting = new Set(data.waiting_clarify_ids);
        for(const id of knownIds) if(!waiting.has(id) && !_settledChoices.has(id)) settleChoice(id);
      }
      NTC.items = data.items || [];
      renderNotices();
      autoPopupNewPending();
    }
  }finally{ NTC.loading = null; }
}

function knownNoticeChoices(){
  // 断线漏过收尾事件时，用服务端快照清掉旧提问，别把下一条消息投给已失效的编号。
  const modal = $("#choiceModal");
  return new Set([
    ...NTC.items.map(it=>it.clarify_id),
    ...Object.values(S.pendingChoice).map(choiceId),
    modal && !modal.hidden ? modal.dataset.clarifyId : null,
  ].filter(Boolean));
}

function renderNotices(){
  renderNoticeBadge();
  if(!$("#noticePop").hidden) renderNoticePop();
}

function renderNoticeBadge(){
  const n = NTC.items.length;
  document.body.classList.toggle("has-notices", n > 0);
  document.querySelectorAll("[data-notice-bell]").forEach(btn=>{
    const b = btn.querySelector(".ntbadge");
    if(b){ b.hidden = !n; b.textContent = n > 99 ? "99+" : String(n); }
    btn.title = n ? `${n} 件事等你处理` : "没有待处理的事";
  });
}

// 后台任务新弹出的审批/提问,当前不在那个会话时自动弹确认窗(每条只弹一次,重连不重复弹)
function autoPopupNewPending(){
  for(const it of NTC.items){
    if(it.status!=="pending" || !it.clarify_id || !it.conv || NTC.seen.has(it.id) || _settledChoices.has(it.clarify_id)) continue;
    NTC.seen.add(it.id);
    if(S.pendingChoice[it.conv] || (it.conv===S.conv && !it.chat_mode)) continue;  // 当前会话里已内联显示 / 已弹过
    const e = { conv:it.conv, type:"choice", chat_mode:it.chat_mode, clarify_id:it.clarify_id, prompt:it.prompt,
      title: it.title,
      options: it.options.map((lab,i)=>["/clarify "+it.clarify_id+" "+i, (NTC_ICON[lab]?NTC_ICON[lab]+" ":"")+lab]) };
    S.pendingChoice[it.conv] = e;
    if(!it.chat_mode) openChoiceModal(it.conv, e);
    else if(it.conv===S.conv && S.histLoading!==it.conv) renderChoice(e);
  }
  window.refreshChatHistoryBadges?.();
}

function openNoticeConversation(it){
  if(it.chat_mode && it.agent_id) openCallView({agentId:it.agent_id, conv:it.conv});
  else openConv(it.conv);
}

function noticeItemHtml(it){
  const state = it.kind==="review" ? '<span class="ntstate late">每月提醒</span>'
    : it.kind==="decision" ? '<span class="ntstate wait">等你拍板 · 选了它接着做</span>'
    : it.manual ? '<span class="ntstate late">未执行 · 需手动继续</span>'
    : it.status==="approved_unrun" ? '<span class="ntstate late">已批准，未执行</span>'
    : it.status==="verify_required" ? '<span class="ntstate late">执行结果未知，请先核对</span>'
    : it.status==="pending" ? '<span class="ntstate wait">等你回答</span>' : '<span class="ntstate late">错过了 · 点选项接着做</span>';
  const kind = {approval:"审批", ask:"提问", review:"规则清理", decision:"拍板"}[it.kind] || "通知";
  const opts = it.options.length
    ? it.options.map(lab=>`<button class="btn sm ghost" data-ntact="${esc(it.id)}" data-label="${esc(lab)}">${NTC_ICON[lab]?NTC_ICON[lab]+" ":""}${esc(lab)}</button>`).join("")
    : `<button class="btn sm ghost" data-ntgo="${esc(it.id)}">去会话里回答</button>`;
  const title = esc(it.title || "会话");
  return `<div class="ntrow">
    ${it.conv?`<a href="#" class="nttitle" title="${title}" data-ntgo="${esc(it.id)}">${title}</a>`:""}
    <div class="ntmeta">${kind} · ${state} · ${esc(fmtTime(it.ts))}</div>
    <div class="ntprompt">${mdToHtml(it.prompt||"")}</div>
    <div class="ntopts">${opts}${it.status!=="pending" || it.kind==="ask" ? `<button class="miniact" data-ntdismiss="${esc(it.id)}">忽略</button>` : ""}</div>
  </div>`;
}

function renderNoticePop(){
  const pop = $("#noticePop"), items = NTC.items;
  const anyExpired = items.some(it=>it.status==="expired");
  // 没有任何设备订阅推送 = 超时的事只能来这里看,提醒去开
  const noPush = typeof PUSH!=="undefined" && PUSH.enabled && PUSH.count===0;
  pop.innerHTML = `<div class="nthead">待处理 <span>${items.length}</span>
      ${anyExpired?'<button class="miniact" id="ntDismissAll">全部忽略</button>':""}</div>
    ${noPush?'<div class="ntwarn">手机通知没开(没有设备订阅推送),要批的事不会提醒你。<a href="#" id="ntPushGo">去开启</a></div>':""}
    <div class="ntlist">${items.length ? items.map(noticeItemHtml).join("")
      : '<div class="ntempty">没有待处理的事。提问或审批没来得及点,会留在这里,点选项就能让会话接着做。</div>'}</div>`;
  pop.querySelectorAll("[data-ntgo]").forEach(a=>a.onclick=e=>{
    e.preventDefault(); const it=items.find(item=>item.id===a.dataset.ntgo); if(!it?.conv) return;
    pop.hidden=true; openNoticeConversation(it.source || it);
  });
  pop.querySelectorAll("[data-ntact]").forEach(b=>b.onclick=()=>actNotice(b.dataset.ntact, b.dataset.label, b));
  pop.querySelectorAll("[data-ntdismiss]").forEach(b=>b.onclick=()=>dismissNotice(b.dataset.ntdismiss, b));
  const go=$("#ntPushGo");
  if(go) go.onclick=e=>{ e.preventDefault(); pop.hidden=true; vococoLazy.run("settings", ()=>openSettingsTab("notify")); };
  const all=$("#ntDismissAll");
  if(all) all.onclick=async()=>{
    const nDec = NTC.items.filter(it=>it.status==="expired" && it.kind==="decision").length;
    if(!confirm("忽略所有已超时的待处理项?"+(nDec?`\n其中 ${nDec} 件待拍板事项也会一起清掉。`:""))) return;
    await api("/notices/dismiss",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({all:true})}).catch(()=>{});
    loadNotices(true);
  };
}

async function dismissNotice(id, btn){
  const buttons = btn.closest(".ntrow").querySelectorAll("button");
  const item = NTC.items.find(it=>it.id===id);
  buttons.forEach(b=>b.disabled=true);
  try{
    const r = await api("/notices/dismiss",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})});
    if(!r.ok){
      const d = await r.json().catch(()=>({}));
      throw new Error(d.error||("HTTP "+r.status));
    }
    if(item?.clarify_id) settleChoice(item.clarify_id);
    NTC.items = NTC.items.filter(it=>it.id!==id);
    renderNotices();
  }catch(e){
    alert("没忽略成:"+(e&&e.message||e));
    buttons.forEach(b=>b.disabled=false);
  }
  await loadNotices(true);
}

async function actNotice(id, label, btn){
  if(label==="用当前模型重新执行" && !confirm("先核对先前的执行结果，避免重复操作。确认在原任务用当前模型重跑？旧审批不会沿用。")) return;
  const row = btn.closest(".ntrow");
  row.querySelectorAll("button").forEach(x=>x.disabled=true);
  const it = NTC.items.find(x=>x.id===id);
  let d = {};
  try{
    const r = await api("/notices/act",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id,label})});
    d = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(d.error||("HTTP "+r.status));
  }catch(e){
    alert("没处理成:"+(e&&e.message||e));
    row.querySelectorAll("button").forEach(x=>x.disabled=false);
    return;
  }
  if(it && it.conv) delete S.pendingChoice[it.conv];
  if(!d.recovery) $("#noticePop").hidden = true;
  loadNotices(true);
  if(d.recovery) return;
  if(d.open){ vococoLazy.run("settings", ()=>openSettingsTab(d.open)); return; }  // 规则清理提醒 → 设置页「安全」
  const conv = d.conv || (it && it.conv);
  if(conv && label!=="拒绝") openNoticeConversation({...it, conv});  // 去看它接着干
}

function openNoticePop(){
  closeHeaderPopovers($("#noticePop"));
  $("#noticePop").hidden = false;
  renderNoticePop();
  loadNotices();
}
document.addEventListener("click", e=>{
  const pop=$("#noticePop");
  if(e.target.closest("[data-notice-bell]")){
    e.stopPropagation();
    if(pop.hidden) openNoticePop(); else pop.hidden = true;
    return;
  }
  if(!pop.hidden && !pop.contains(e.target)) pop.hidden=true;
}, true);
// 早间汇总推送的链接带 ?notices=1:打开页面后直接展开铃铛
if(new URLSearchParams(location.search).get("notices")) setTimeout(()=>{ if(S.token) openNoticePop(); }, 1500);
