"use strict";
// 2026-08-14 从 index.html 拆出(前端模块化):设置面板(外观/通知/WebPush/MCP/模型/技能/记忆/人设)+ 会话菜单与滑动操作。
// 与内联脚本同属全局作用域(无构建步骤),加载顺序见 index.html。

// ── 设置(MCP / 技能 / 记忆 / 人设)────────────────────────────────────────
const SET = { data:{}, tab:"stats", skq:"", skScope:"general", mcpFormOpen:false };
const setSections = new Map();
const setSectionForTab = {skill:"skills", models:"model_visibility", mcp:"mcp", memory:"memory"};
let setPaneVersion = 0, modelVisibilityRevision = 0;

async function readSetSection(section){
  const tracksVisibility=section==="model_visibility"||section==="native_models";
  let revision, data;
  do{
    revision=modelVisibilityRevision;
    data=await settingsRequest("/settings?section="+section);
    // 重新打开时，在途的旧目录响应可能晚于写入；不要让它覆盖刚保存的状态。
  }while(tracksVisibility&&revision!==modelVisibilityRevision);
  return data;
}
function loadSetSection(section){
  // 同一次打开内复用在途请求和结果；只合并该分区，不把其他字段当空配置。
  if(setSections.has(section)) return setSections.get(section);
  const key=section==="memory" ? "files" : section;
  const request=readSetSection(section).then(data=>{
    if(data[key]==null) throw new Error("分区数据缺失");
    if(setSections.get(section)===request) SET.data[key]=data[key];
  }).catch(e=>{
    if(setSections.get(section)===request) setSections.delete(section);
    throw e;
  });
  setSections.set(section,request);
  return request;
}
function setTabActive(tab){ return !$("#setModal").hidden && SET.tab===tab; }
function refreshSetSection(tab){
  setSections.delete(setSectionForTab[tab]);
  if(setTabActive(tab)) return renderSetTab();
}
function openSettings(){
  if($("#setModal").hidden){ setSections.clear(); SET.modelVisibilityError=""; }
  $("#setModal").hidden=false;
  closeSidebar();
  return renderSetTab();
}
function closeSettings(){ ++setPaneVersion; $("#setModal").hidden=true; }
$("#setClose").onclick = closeSettings;
$("#setModal").onclick = e=>{ if(e.target===$("#setModal")) closeSettings(); };
$("#setTabs").onclick = e=>{
  const b=e.target.closest(".settab"); if(!b || SET.tab===b.dataset.tab) return;
  SET.tab=b.dataset.tab;
  document.querySelectorAll(".settab").forEach(t=>t.classList.toggle("active", t.dataset.tab===SET.tab));
  renderSetTab();
};
async function renderSetTab(){
  const version=++setPaneVersion, section=setSectionForTab[SET.tab];
  if(section){
    $("#setPane").innerHTML='<div class="setload">加载中…</div>';
    try{ await loadSetSection(section); }
    catch(e){
      if(version===setPaneVersion) $("#setPane").innerHTML=html`<div class="setempty">加载失败:${e.message}
        <button class="btn ghost sm" onclick="renderSetTab()">重试</button></div>`;
      return;
    }
    if(version!==setPaneVersion) return;
  }
  if(SET.tab==="stats") return renderStatsPane();   // 见 stats.js
  else if(SET.tab==="mcp") renderMcpPane();
  else if(SET.tab==="models"){ loadNativeModelSettings(); renderModelsPane(); }
  else if(SET.tab==="skill") renderSkillPane();
  else if(SET.tab==="memory") renderFileList("memory");
  else if(SET.tab==="agents") return openFileEditor("AGENTS.md", "agents");
  else if(SET.tab==="notify") renderNotifyPane();
  else if(SET.tab==="security") renderSecurityPane();
  else if(SET.tab==="appearance") renderAppearancePane();
}

// ── 外观分区(主题选择)──────────────────────────────────────────────────
function renderAppearancePane(){
  const mode = curThemeMode();
  const opts = [{v:"auto",label:"跟随系统"},{v:"light",label:"浅色"},{v:"dark",label:"深色"}];
  let h = '<h3>外观</h3><p class="shint">选择界面颜色模式。「跟随系统」会自动跟随操作系统的深色/浅色设置。</p>';
  h += '<div class="theme-seg">';
  opts.forEach(o=>{ h += `<button class="tsopt${mode===o.v?" active":""}" onclick="setTheme('${o.v}')">${o.label}</button>`; });
  h += '</div>';
  h += '<h3>键盘与遥控器</h3><p class="shint">Control＋Option＋↑ / ↓：上 / 下一个可见会话；BTT 鼠标可改用 Control＋Option＋K / J（上 / 下），避开模拟方向键的 Fn 标记；Control＋Option＋L：会话列表；Control＋Option＋M / Shift＋F10：焦点会话菜单；方向键选择，Enter 确认；Esc 先关闭浮层，否则停止回复。</p>';
  h += '<label class="sname" for="voiceFocusKey">语音键自动聚焦输入框</label><select id="voiceFocusKey">';
  const voiceKeys=[["off","关闭"],["MetaRight","右 Command"],["AltRight","右 Option"],["Fn","Fn（取决于浏览器）"]];
  const voiceKey=window.vococoKeyboard?.voiceFocusKey() || "off";
  for(const [value,label] of voiceKeys) h += `<option value="${value}"${value===voiceKey?" selected":""}>${label}</option>`;
  h += '</select><p class="shint">与遥控搭子和语音输入工具的触发键保持一致，仅保存在当前浏览器。仅在聊天页、没有弹窗时聚焦，不接管录音。系统若拦截该键，网页无法感知；Control＋Option＋I 可单独聚焦输入框。</p>';
  $("#setPane").innerHTML = h;
  $("#voiceFocusKey").onchange=e=>{
    try{ localStorage.setItem("vococo_voice_focus_key",e.target.value); }
    catch(error){ alert("无法保存，请检查浏览器本地存储权限"); }
  };
}

// ── 安全分区(永久审批规则 / 审批记录;待处理的审批在铃铛里,见 notices.js)────────
// 数据来自 GET /security(memory/approvals.py)。审批记录可按结果筛选。
const SEC = { filter:"" };
const SEC_KIND = { write_dir:"写入目录", git_push:"git push", mcp_tool:"外部工具" };
const SEC_FILTERS = [["","全部"],["denied","你拒绝了"],["timeout","超时"],["noninteractive_deny","无人值守拒绝"],["blocked","直接拦截"],["rule","命中规则"]];
async function renderSecurityPane(){
  let h = '<h3>'+ic("lock")+'安全</h3>'+
    '<p class="shint">危险操作的审批规则和记录。点「永远允许」存下的规则列在这里,不需要了随时删掉。</p>';
  h += '<div id="secBody" class="setempty">加载中…</div>';
  $("#setPane").innerHTML = h;
  await loadSecurity();
}
function secConvLink(key){
  if(!key) return '<span class="dim">—</span>';
  return '<a href="#" data-secconv="'+esc(key)+'">'+esc(key)+'</a>';
}
async function loadSecurity(){
  const box=$("#secBody"); if(!box) return;
  let d;
  try{ d=await (await api("/security?decision="+encodeURIComponent(SEC.filter))).json(); }
  catch(e){ box.innerHTML='加载失败:'+esc(e&&e.message||e); return; }
  const dec=d.decisions||{};
  let h='';
  h+='<p class="shint">等审批超时、或夜里免打扰没推送的操作,都在右上角铃铛里,点选项就能补批并让任务接着跑。</p>';
  h+='<div class="sechd">永久规则</div>';
  if(!(d.rules||[]).length) h+='<div class="setempty">还没有规则。审批弹窗里点「永远允许」会存到这里。</div>';
  // 30 天没命中过的规则标出来(和后端每月的清理提醒同一口径,见 notice_actions.stale_rules)
  const staleCut=Date.now()/1000-30*86400;
  if((d.rules||[]).length) h+=d.rules.map(r=>settingsRow("", "", esc(SEC_KIND[r.kind]||r.kind)+' · '+esc(r.scope)+
      ((r.last_used_at||r.created_at)<staleCut?'<span class="mctag">30 天没用过</span>':''),
      esc(r.label)+'<br>'+esc(fmtTime(r.created_at))+' 创建 · 命中 '+r.hits+' 次'+
      (r.last_used_at?' · 最近 '+esc(fmtTime(r.last_used_at)):' · 从没用过'), false,
      '<button class="miniact danger" data-secdel="'+esc(r.id)+'">删除</button>')).join("");
  h+='<div class="sechd">审批记录</div><p class="shint">需要审批或被拦下的操作,保留 90 天。</p>';
  h+='<div class="secfilters">'+SEC_FILTERS.map(([v,l])=>
      '<button class="btn sm '+(SEC.filter===v?'primary':'ghost')+'" data-secf="'+v+'">'+l+'</button>').join("")+'</div>';
  if(!(d.audit||[]).length) h+='<div class="setempty">没有记录。</div>';
  else h+=d.audit.map(a=>settingsRow("", "", esc(dec[a.decision]||a.decision)+' · '+esc(a.reason||a.tier),
      esc(a.detail)+'<br>'+esc(fmtTime(a.ts))+' · '+esc(a.tool)+' · '+secConvLink(a.session_key), false, '')).join("");
  box.className=""; box.innerHTML=h;
  box.querySelectorAll("[data-secf]").forEach(b=>b.onclick=()=>{ SEC.filter=b.dataset.secf; loadSecurity(); });
  box.querySelectorAll("[data-secconv]").forEach(a=>a.onclick=e=>{ e.preventDefault(); closeSettings(); openConv(a.dataset.secconv); });
  box.querySelectorAll("[data-secdel]").forEach(b=>b.onclick=async()=>{
    if(!confirm("删除这条规则?之后同类操作会重新询问。")) return;
    b.disabled=true;
    const r=await api("/security/rule/delete",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:b.dataset.secdel})});
    if(!r.ok){ alert("删除失败"); b.disabled=false; return; }
    loadSecurity();
  });
}

// ── 通知分区(Web Push 系统通知)──────────────────────────────────────────
function isIOS(){
  return /iP(hone|ad|od)/.test(navigator.userAgent);
}
function isIOSNonStandalone(){
  return isIOS() && !isStandalone();
}
function permissionDeniedMessage(){
  return isIOS()
    ? "通知权限被拒。iOS 需删掉主屏图标 + 清掉网站数据后,重新加主屏再试。"
    : "通知权限被拒。请在浏览器或系统设置中允许 vococo 发送通知后再试。";
}
function renderNotifyPane(){
  let h = '<h3>'+ic("bell")+'系统通知</h3>'+
    '<p class="shint">开启后,回复完成 / 需要审批 / 主动推送(cron)/ 出错 会推送手机系统通知——页面关了、锁屏也能收到。</p>';
  if(!("serviceWorker" in navigator) || !("PushManager" in window)){
    h += '<div class="setempty">当前浏览器不支持 Web Push。</div>';
    $("#setPane").innerHTML=h; return;
  }
  if(!PUSH.enabled){
    h += '<div class="setempty">服务端还没配推送密钥。<br>跑 <code>python -m vococo.gateway.adapters.web_push --gen-keys</code> 生成 VAPID 填进 .env,重启后再来。</div>';
    $("#setPane").innerHTML=h; return;
  }
  h += settingsRow("", "", "本设备通知", '<span id="notifyDesc">检查中…</span>', false,
       '<label class="sw"><input type="checkbox" id="notifyToggle"><span class="track"></span></label>');
  h += settingsRow("", "", "发送测试通知", "开启后点这里,手机应立刻弹一条系统通知——验证链路是否真的通。", false,
       '<button class="btn ghost sm" id="notifyTest" disabled>测试</button>');
  h += '<div class="sechd">通知场景</div>'+
       '<p class="shint">回复完成 · 需要审批确认 · 主动推送(cron)· 出错异常——默认全开,可在 .env 用 <code>PUSH_ON_*=0</code> 单独关某类。</p>';
  h += '<div class="sechd">已订阅设备</div>'+
       '<p class="shint">列出服务端还记着要推送的设备;不用/删掉的旧会话点右边"移除"就不会再收到通知。</p>'+
       '<div id="notifyDevices" class="setempty">加载中…</div>';
  $("#setPane").innerHTML=h;
  bindNotifyPane();
  loadNotifyDevices();
}
function uaLabel(ua){
  if(!ua) return "未知设备";
  if(/iPhone/.test(ua)) return "iPhone";
  if(/iPad/.test(ua)) return "iPad";
  if(/Macintosh/.test(ua)) return "Mac";
  if(/Android/.test(ua)) return "Android";
  return "其他设备";
}
async function loadNotifyDevices(){
  const box=$("#notifyDevices"); if(!box) return;
  let subs;
  try{ subs=(await (await api("/push/subs")).json()).subs||[]; }
  catch(e){ box.innerHTML='<div class="setempty">加载失败:'+esc(e&&e.message||e)+'</div>'; return; }
  if(!subs.length){ box.innerHTML='<div class="setempty">还没有设备订阅。</div>'; return; }
  const mySub = await currentSub().catch(()=>null);
  box.innerHTML = subs.map(s=>{
    const mine = mySub && mySub.endpoint===s.endpoint;
    return settingsRow("", "", esc(uaLabel(s.ua))+(mine?' · 本设备':''), esc(fmtTime(s.subscribedAt))+' 订阅', false,
      '<button class="btn ghost sm" data-ep="'+esc(s.endpoint)+'">移除</button>');
  }).join("");
  box.querySelectorAll("button[data-ep]").forEach(btn=>{
    btn.onclick = async ()=>{
      btn.disabled=true;
      try{
        await api("/push/unsubscribe",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({endpoint:btn.dataset.ep})});
        const mySub = await currentSub().catch(()=>null);
        if(mySub && mySub.endpoint===btn.dataset.ep){ try{ await mySub.unsubscribe(); }catch(e){} }
        await loadNotifyDevices();
        bindNotifyPane();
      }catch(e){ alert("移除失败:"+(e&&e.message||e)); btn.disabled=false; }
    };
  });
}
async function bindNotifyPane(){
  const tgl=$("#notifyToggle"), desc=$("#notifyDesc"); if(!tgl) return;
  const denied = (typeof Notification!=="undefined" && Notification.permission==="denied");
  const sub = denied ? null : await currentSub();
  if(denied){ tgl.checked=false; tgl.disabled=false; desc.textContent="通知权限已被浏览器拒绝。点击右侧开关查看解除步骤"; }
  else {
    tgl.checked=!!sub; tgl.disabled=false;
    desc.textContent = sub ? "已开启,本设备会收到通知"
      : (isIOSNonStandalone() ? "iPhone 需先把网页「加到主屏」,从主屏图标打开才能开" : "点右侧开关开启");
  }
  const testBtn=$("#notifyTest");
  if(testBtn){
    testBtn.disabled = !sub;
    testBtn.onclick = async ()=>{
      testBtn.disabled=true; const t=testBtn.textContent; testBtn.textContent="发送中…";
      try{
        const j = await (await api("/push/test",{method:"POST"})).json();
        alert(j.sent>0
          ? "已发往 "+j.sent+" 台设备。看手机系统通知(锁屏/通知中心)。"
          : "服务端订阅列表为空(sent=0)——开关没真正订阅成功,请重开一次并留意报错。");
      }catch(e){ alert("测试失败:"+(e&&e.message||e)); }
      finally{ testBtn.textContent=t; testBtn.disabled=!sub; }
    };
  }
  tgl.onchange = async ()=>{
    tgl.disabled=true;
    try{ tgl.checked ? await enableNotify() : await disableNotify(); }
    catch(e){ alert("操作失败:"+(e&&e.message||e)); }
    finally{ bindNotifyPane(); }
  };
}

// ── Web Push 底座:注册 SW + 订阅 VAPID ────────────────────────────────────
// 装了 Service Worker + 订阅公钥后,页面关了/锁屏也能收到系统通知。
// 服务端未配 VAPID 时 /push/config 返回 enabled:false,通知 tab 显示未配置提示。
function openSettingsTab(tab){
  SET.tab=tab;
  document.querySelectorAll(".settab").forEach(t=>t.classList.toggle("active", t.dataset.tab===tab));
  openSettings();
}
async function currentSub(){
  if(!("serviceWorker" in navigator) || !("PushManager" in window)) return null;
  const reg=await navigator.serviceWorker.ready;
  return reg.pushManager.getSubscription();
}
async function enableNotify(){
  // 每一步失败都抛带原因的错误,交给 onchange 的 catch 弹出来——别再静默失败让人盲猜。
  if(isIOSNonStandalone())
    throw new Error("现在不是主屏模式。iPhone 需先把本页「添加到主屏幕」,再从主屏图标打开才能开启。");
  if(typeof Notification==="undefined")
    throw new Error("此浏览器不支持通知 API(Notification 未定义)。");
  let perm = Notification.permission;
  if(perm==="default") perm=await Notification.requestPermission();
  if(perm==="denied")
    throw new Error(permissionDeniedMessage());
  if(perm!=="granted")
    throw new Error("未获得通知权限(perm="+perm+")。");
  if(!PUSH.pubKey)
    throw new Error("服务端没返回 VAPID 公钥,推送未配置。");
  const reg=await navigator.serviceWorker.ready;
  let sub;
  try{
    sub=await reg.pushManager.subscribe({ userVisibleOnly:true, applicationServerKey:b64ToU8(PUSH.pubKey) });
  }catch(e){
    throw new Error("订阅失败(pushManager.subscribe):"+(e&&e.message||e));
  }
  const payload=Object.assign(sub.toJSON?sub.toJSON():JSON.parse(JSON.stringify(sub)), {ua:navigator.userAgent, deviceId:getDeviceId()});
  const r=await api("/push/subscribe",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload)});
  if(!r.ok)
    throw new Error("订阅已建立但保存到服务端失败(HTTP "+r.status+")。");
}
async function disableNotify(){
  const sub=await currentSub();
  if(sub){
    try{ await api("/push/unsubscribe",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({endpoint:sub.endpoint})}); }catch(e){}
    try{ await sub.unsubscribe(); }catch(e){}
  }
}

// ── MCP 分区 ──────────────────────────────────────────────────────────────
function renderMcpPane(){
  const m = SET.data.mcp;
  let h = '<h3>'+ic("plug")+'MCP 工具服务</h3>'+
    '<p class="shint">MCP(Model Context Protocol)给 vococo 接入额外工具。开关改动下一条消息即生效,无需新建会话、历史不丢。外部工具 schema 很占上下文(如 lemlist 120 个工具 ≈11 万 token/轮),不用时建议关;也可以直接对 vococo 说「开外贸工具 / 关掉 lemlist」。</p>';
  h += '<div class="sechd">内置</div>';
  h += mcpRow("vococo", "vococo 内置工具", "记忆检索 / 保存、定时任务、发消息、自我重启等——关掉后这些能力会消失,谨慎。", m.vococo_enabled, "vococo");
  h += '<div class="sechd">外部 Server</div>';
  if(!m.external.length){
    h += '<p class="shint" style="margin:2px 0 6px">还没有外部 MCP。可添加如 filesystem、fetch 等社区 server。</p>';
  } else {
    m.external.forEach(x=>{
      const sub = x.type==="stdio" ? esc((x.command||"")+" "+((x.args||[]).join(" "))) : esc(x.url||"");
      h += mcpRow(x.name, esc(x.name)+'<span class="mctag">'+esc(x.type||"stdio")+'</span>', sub, x.enabled!==false, "ext:"+x.name, true);
    });
  }
  h += '<div class="setrowbtns"><button class="btn ghost sm" id="mcpAddBtn">'+ic("plus")+' 添加外部 MCP</button></div>';
  if(SET.mcpFormOpen) h += mcpFormHtml();
  $("#setPane").innerHTML = h;
  bindMcpPane();
}
// 通用「设置行」外壳:.srow > .sinfo(.sname/.sdesc) + .sacts(调用方自己拼具体内容)。
// 2026-07-23:mcpRow 曾是唯一命名了这套外壳的函数,renderSkillPane/renderNotifyPane(×2)/
// loadNotifyDevices 各自手写复刻了一遍,收口成这一处共享骨架——.sacts 里装什么(开关/
// 按钮/两者都有/都没有)每处差异真实存在,不强行统一,交给调用方自己拼 actsHtml。
function settingsRow(rowAttr, rowKey, nameHtml, descHtml, off, actsHtml){
  return html`<div class="srow${html.raw(off?" off":"")}"${html.raw(rowAttr?' '+rowAttr+'="'+esc(rowKey)+'"':'')}>
    <div class="sinfo"><div class="sname">${html.raw(nameHtml)}</div>
    ${html.raw(descHtml?'<div class="sdesc">'+descHtml+'</div>':'')}</div>
    <div class="sacts">${html.raw(actsHtml)}</div></div>`;
}
function mcpRow(id, nameHtml, descHtml, on, key, canDelete){
  const acts=html`${html.raw(canDelete?'<button class="miniact danger" data-mdel="'+esc(id)+'">删除</button>':'')}
    <label class="sw"><input type="checkbox" data-mtgl="${key}"${html.raw(on?" checked":"")}><span class="track"></span></label>`;
  return settingsRow("data-mrow", key, nameHtml, descHtml, !on, acts);
}
function mcpFormHtml(){
  return '<div class="mcpform" id="mcpForm">'+
    '<div class="fld"><label>名称(唯一标识)</label><input id="mfName" placeholder="filesystem"></div>'+
    '<div class="fld"><label>类型</label><select id="mfType"><option value="stdio">stdio(本地命令)</option><option value="sse">sse(远程)</option><option value="http">http(远程)</option></select></div>'+
    '<div id="mfStdio">'+
      '<div class="fld"><label>命令 command</label><input id="mfCmd" placeholder="npx"></div>'+
      '<div class="fld"><label>参数 args(空格分隔)</label><input id="mfArgs" placeholder="-y @modelcontextprotocol/server-filesystem /path/to/dir"></div>'+
      '<div class="fld"><label>环境变量 env(每行 KEY=VALUE,可空)</label><textarea id="mfEnv" placeholder="API_KEY=xxx"></textarea></div>'+
    '</div>'+
    '<div id="mfRemote" hidden>'+
      '<div class="fld"><label>URL</label><input id="mfUrl" placeholder="https://example.com/mcp"></div>'+
      '<div class="fld"><label>请求头 headers(每行 KEY=VALUE,可空)</label><textarea id="mfHeaders" placeholder="Authorization=Bearer xxx"></textarea></div>'+
    '</div>'+
    '<div class="mcperr" id="mfErr"></div>'+
    '<div class="setrowbtns"><button class="btn primary sm" id="mfSave">保存</button><button class="btn ghost sm" id="mfCancel">取消</button></div>'+
  '</div>';
}
function bindMcpPane(){
  $("#setPane").querySelectorAll("[data-mtgl]").forEach(inp=>{
    inp.onchange = async()=>{
      const key=inp.dataset.mtgl, on=inp.checked;
      inp.closest(".srow").classList.toggle("off", !on);
      if(key==="vococo"){ await api("/settings/mcp/vococo",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:on})}); SET.data.mcp.vococo_enabled=on; }
      else if(key.startsWith("ext:")){ const name=key.slice(4); await api("/settings/mcp/external",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action:"toggle",name,enabled:on})}); const x=SET.data.mcp.external.find(e=>e.name===name); if(x)x.enabled=on; }
    };
  });
  $("#setPane").querySelectorAll("[data-mdel]").forEach(b=>{
    b.onclick = async()=>{
      const name=b.dataset.mdel;
      if(!confirm("删除外部 MCP「"+name+"」?")) return;
      await api("/settings/mcp/external",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action:"remove",name})});
      SET.data.mcp.external = SET.data.mcp.external.filter(e=>e.name!==name);
      if(setTabActive("mcp")) renderMcpPane();
    };
  });
  const addBtn=$("#mcpAddBtn"); if(addBtn) addBtn.onclick=()=>{ SET.mcpFormOpen=true; renderMcpPane(); };
  const typeSel=$("#mfType");
  if(typeSel){
    const sync=()=>{ const t=typeSel.value; $("#mfStdio").hidden=(t!=="stdio"); $("#mfRemote").hidden=(t==="stdio"); };
    typeSel.onchange=sync; sync();
    $("#mfCancel").onclick=()=>{ SET.mcpFormOpen=false; renderMcpPane(); };
    $("#mfSave").onclick=saveMcpForm;
  }
}
function parseKV(text){ const o={}; (text||"").split("\n").forEach(l=>{ l=l.trim(); if(!l) return; const i=l.indexOf("="); if(i>0) o[l.slice(0,i).trim()]=l.slice(i+1).trim(); }); return o; }
async function saveMcpForm(){
  const err=$("#mfErr"); err.textContent="";
  const name=$("#mfName").value.trim();
  if(!name){ err.textContent="请填名称"; return; }
  const type=$("#mfType").value;
  const body={action:"add", name, type, enabled:true};
  if(type==="stdio"){
    if(!$("#mfCmd").value.trim()){ err.textContent="stdio 需要 command"; return; }
    body.command=$("#mfCmd").value.trim();
    body.args=$("#mfArgs").value.trim().split(/\s+/).filter(Boolean);
    body.env=parseKV($("#mfEnv").value);
  } else {
    if(!$("#mfUrl").value.trim()){ err.textContent=type+" 需要 URL"; return; }
    body.url=$("#mfUrl").value.trim();
    body.headers=parseKV($("#mfHeaders").value);
  }
  const r=await api("/settings/mcp/external",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const d=await r.json();
  if(d.error){ err.textContent=d.error; return; }
  SET.mcpFormOpen=false;
  await refreshSetSection("mcp");
}

// ── 聊天模型(只管显示/隐藏，不管理接入，也不切换当前会话)───────────────
async function settingsRequest(url, body){
  const response=await api(url, body ? {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)} : undefined);
  const result=await response.json().catch(()=>{ throw new Error("服务器返回无效数据(HTTP "+response.status+")"); });
  if(!response.ok || result.error) throw new Error(result.error||"请求失败(HTTP "+response.status+")");
  return result;
}
async function refreshChatModelList(){
  const previous=S.models;
  await loadModels();
  // loadModels 自己吞掉网络异常，在这里补回设置面板的失败提示。
  if(S.models===previous || !Array.isArray(S.models&&S.models.choices))
    throw new Error("配置已保存，但聊天页模型列表刷新失败，请重试");
}
const MODEL_GROUP_NAMES = {anthropic:"Claude 订阅",codex:"GPT 订阅",kimi:"Kimi 订阅",api:"按量 API","agy-native":"Antigravity"};
const modelTogglesPending = new Set();
let nativeModelLoad;
function loadNativeModelSettings(){
  const section="native_models";
  if(setSections.has(section)) return;
  delete SET.data[section]; SET.nativeModelError=false;
  const request=nativeModelLoad=loadSetSection(section);
  const refresh=failed=>{
    if(nativeModelLoad!==request) return;
    SET.nativeModelError=failed;
    if(setTabActive("models")&&$("#modelsErr")) renderModelsPane();
  };
  request.then(()=>refresh(false),()=>refresh(true));
}
function nativeModelStatus(){
  if(SET.nativeModelError) return "Antigravity 目录暂不可用，重新打开设置可重试。";
  return setSections.has("native_models")&&!SET.data.native_models ? "正在加载 Antigravity 目录…" : "";
}
function modelPickerRows(){
  return [...(SET.data.model_visibility||[]), ...(SET.data.native_models||[])];
}
function modelRowHtml(model){
  const {id,label,group,source,disabled}=model;
  const name=(label||id).replace(/[(（](?:订阅|API)[)）]\s*$/,"").trim();
  const action=disabled?"显示":"隐藏";
  const toggle=`<button class="btn ghost sm" type="button" aria-label="${action} ${esc(name)}"
    data-modeltgl="${esc(id)}"${modelTogglesPending.has(id)?' disabled':''}>${action}</button>`;
  return settingsRow("data-modelrow",id,esc(name),esc(source||MODEL_GROUP_NAMES[group]||""),false,toggle);
}
function modelListHtml(open){
  const models=modelPickerRows();
  const shown=models.filter(m=>!m.disabled), hidden=models.filter(m=>m.disabled);
  const rows=shown.map(modelRowHtml).join("")||'<div class="setempty">聊天列表里还没有模型。</div>';
  return '<div id="mdShown">'+rows+'</div>'+(hidden.length?`<details id="mdHidden"${open?' open':''}>
    <summary class="sechd">已隐藏 · ${hidden.length}</summary>${hidden.map(modelRowHtml).join("")}</details>`:"");
}
function renderModelsPane(focusId){
  const pane=$("#setPane"), oldHidden=pane.querySelector("#mdHidden"), open=oldHidden?.open;
  const active=document.activeElement;
  const restoreId=focusId||active?.dataset.modeltgl;
  const restoreSummary=active===oldHidden?.querySelector("summary");
  pane.innerHTML='<h3>'+ic("bot")+'聊天模型</h3>'+
    '<p class="shint">隐藏只会从聊天选择器移除，不影响已有会话。</p>'+
    '<div class="mcperr" id="modelsErr" role="status">'+esc(SET.modelVisibilityError||"")+'</div>'+modelListHtml(open)+
    '<div class="shint" role="status">'+esc(nativeModelStatus())+'</div>';
  const buttons=[...pane.querySelectorAll("[data-modeltgl]")];
  buttons.forEach(btn=>{ btn.onclick=()=>toggleModelVisibility(btn); });
  if(restoreId||restoreSummary){
    const btn=buttons.find(x=>x.dataset.modeltgl===restoreId);
    if(btn&&(!btn.closest("details")||open)) btn.focus();
    else pane.querySelector("#mdHidden > summary")?.focus();
  }
}
async function toggleModelVisibility(button){
  const id=button.dataset.modeltgl;
  const model=modelPickerRows().find(m=>m.id===id);
  if(!model||modelTogglesPending.has(id)) return;
  const disabled=!model.disabled, focused=document.activeElement===button;
  modelTogglesPending.add(id); button.disabled=true;
  showModelVisibilityError("");
  let saved=false;
  try{
    await settingsRequest("/settings/model",{action:"toggle",id,disabled});
    modelVisibilityRevision++;
    const current=modelPickerRows().find(m=>m.id===id);
    if(current) current.disabled=disabled;
    saved=true;
  }catch(e){ showModelVisibilityError(e.message||"保存失败"); }
  finally{
    modelTogglesPending.delete(id); button.disabled=false;
    if(setTabActive("models")&&$("#modelsErr")){
      const restore=focused&&(document.activeElement===button||document.activeElement===document.body);
      renderModelsPane(restore?id:"");
    }
  }
  if(saved){
    try{ await refreshChatModelList(); }
    catch(e){ showModelVisibilityError(e.message); }
  }
}
function showModelVisibilityError(message){
  SET.modelVisibilityError=message;
  const err=setTabActive("models")&&$("#modelsErr");
  if(err) err.textContent=message;
}

// ── 技能分区 ──────────────────────────────────────────────────────────────
function renderSkillPane(){
  const sk=SET.data.skills, scope=SET.skScope;
  const q=SET.skq.toLowerCase();
  let items=sk.items.slice();
  if(q) items=items.filter(x=>x.name.toLowerCase().includes(q)||(x.description||"").toLowerCase().includes(q));
  // 未隐藏在前,隐藏的沉底
  items.sort((a,b)=>(a.hidden?1:0)-(b.hidden?1:0));
  const enabledKey=scope==="coding"?"coding_enabled":"enabled";
  const onCount=sk.items.filter(x=>x[enabledKey]).length;
  const coding=scope==="coding";
  const mode=coding?sk.coding_mode:sk.mode;
  const title=coding?"Git 编程项目":"通用会话";
  const desc=coding
    ? "只在用户明确选择 Git 仓库时加载。与通用会话名单独立，避免无关 Skill 占用上下文。"
    : "用于普通聊天和非 Git 目录。关闭 = 不挂给 AI(省 token、不会被调用);隐藏 = 仅在此列表折叠。";
  let h='<h3>'+ic("zap")+'技能 Skills</h3>'+
    '<div class="skScope"><button class="'+(!coding?"active":"")+'" data-skscope="general">通用会话</button>'+
    '<button class="'+(coding?"active":"")+'" data-skscope="coding">Git 编程项目</button></div>'+
    '<p class="shint">'+desc+' 共 '+sk.items.length+' 个，已开启 '+onCount+' 个。'+
    (mode==="custom"?'<b>(独立名单)</b>':'<b>(继承通用名单)</b>')+'</p>';
  h+='<div class="skbar"><div class="sksearch">'+ic("search")+'<input id="skSearch" placeholder="搜索技能…" value="'+esc(SET.skq)+'"></div>'+
     '<button class="btn ghost sm" id="skReset">'+(coding?"改为继承通用":"恢复默认名单")+'</button></div>';
  if(!items.length){ h+='<div class="setempty">没有匹配的技能</div>'; }
  items.forEach(x=>{
    const enabled=!!x[enabledKey];
    const acts='<button class="miniact'+(x.hidden?" on":"")+'" data-skhide="'+esc(x.name)+'">'+(x.hidden?"显示":"隐藏")+'</button>'+
      '<label class="sw"><input type="checkbox" data-sken="'+esc(x.name)+'"'+(enabled?" checked":"")+'><span class="track"></span></label>';
    h += settingsRow("data-sk", x.name, esc(x.name), x.description?esc(x.description):"", !enabled||x.hidden, acts);
  });
  $("#setPane").innerHTML=h;
  bindSkillPane();
}
function bindSkillPane(){
  const s=$("#skSearch");
  if(s){ s.oninput=()=>{ SET.skq=s.value; const pos=s.selectionStart; renderSkillPane(); const n=$("#skSearch"); if(n){ n.focus(); n.setSelectionRange(pos,pos); } }; }
  $("#setPane").querySelectorAll("[data-skscope]").forEach(b=>{
    b.onclick=()=>{ SET.skScope=b.dataset.skscope; renderSkillPane(); };
  });
  $("#skReset").onclick=async()=>{
    const path=SET.skScope==="coding"?"/settings/skills/coding/reset":"/settings/skills/reset";
    await api(path,{method:"POST"});
    await refreshSetSection("skill");
  };
  $("#setPane").querySelectorAll("[data-sken]").forEach(inp=>{
    inp.onchange=async()=>{
      const name=inp.dataset.sken, on=inp.checked, scope=SET.skScope;
      const r=await api("/settings/skill",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name,enabled:on,scope})});
      const d=await r.json();
      SET.data.skills.mode=d.mode||SET.data.skills.mode;
      SET.data.skills.coding_mode=d.coding_mode||SET.data.skills.coding_mode;
      const it=SET.data.skills.items.find(x=>x.name===name); if(it)it[scope==="coding"?"coding_enabled":"enabled"]=on;
      if(setTabActive("skill")) renderSkillPane();
    };
  });
  $("#setPane").querySelectorAll("[data-skhide]").forEach(b=>{
    b.onclick=async()=>{
      const name=b.dataset.skhide;
      const it=SET.data.skills.items.find(x=>x.name===name); const nv=!(it&&it.hidden);
      await api("/settings/skill",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({name,hidden:nv})});
      if(it)it.hidden=nv; if(setTabActive("skill")) renderSkillPane();
    };
  });
}

// ── 记忆 / 人设 文件 ───────────────────────────────────────────────────────
function renderFileList(group){
  const files=(SET.data.files||[]).filter(f=>f.group===group);
  let h;
  if(group==="memory"){
    h='<h3>'+ic("book")+'长期记忆</h3>'+
      '<p class="shint">这些文件会注入 AI 的系统提示(索引 + 画像),点开可查看/编辑。改完保存,下一轮生效。</p>';
    h+='<div class="setrowbtns" style="margin:0 0 6px"><button class="btn ghost sm" id="memNew">'+ic("plus")+' 新建记忆</button></div>';
  } else {
    h='<h3>'+ic("person")+'人设 AGENTS.md</h3>';
  }
  files.forEach(f=>{
    h+='<div class="frow" data-frel="'+esc(f.rel)+'">'+ic("doc")+
       '<span class="fname">'+esc(f.rel)+'</span>'+
       (f.exists?'':'<span class="fmiss">未创建</span>')+
       '<span class="fchev">›</span></div>';
  });
  $("#setPane").innerHTML=h;
  $("#setPane").querySelectorAll("[data-frel]").forEach(row=>{
    row.onclick=()=>openFileEditor(row.dataset.frel, group);
  });
  const mn=$("#memNew");
  if(mn) mn.onclick=()=>{
    let name=prompt("新记忆文件名(会存到 memory/ 下,自动加 .md):");
    if(!name) return;
    name=name.trim().replace(/\.md$/i,"").replace(/[^\w一-龥-]/g,"-");
    if(!name) return;
    openFileEditor("memory/"+name+".md", "memory", true);
  };
}
async function openFileEditor(rel, group, isNew){
  $("#setPane").innerHTML='<div class="setload">加载中…</div>';
  const version=++setPaneVersion;
  let content="";
  if(!isNew){
    try{ content=(await settingsRequest("/file/read?rel="+encodeURIComponent(rel))).content; }
    catch(e){
      if(version===setPaneVersion) $("#setPane").innerHTML='<div class="setempty">读取失败</div>';
      return;
    }
    if(version!==setPaneVersion) return;
  }
  const backable = group==="memory";
  $("#setPane").innerHTML=
    '<div class="feditor">'+
      '<div class="fetop">'+
        (backable?'<button class="feback" id="feBack">‹ 返回</button>':'')+
        '<span class="fepath">'+esc(rel)+'</span>'+
      '</div>'+
      '<textarea id="feText" spellcheck="false"></textarea>'+
      '<div class="fesave"><span class="festat" id="feStat"></span>'+
        '<button class="btn primary sm" id="feSave">'+ic("save")+' 保存</button></div>'+
    '</div>';
  $("#feText").value=content;
  const back=$("#feBack"); if(back) back.onclick=()=>renderSetTab();
  $("#feSave").onclick=async()=>{
    const stat=$("#feStat"); stat.className="festat"; stat.textContent="保存中…";
    const r=await api("/file/save",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({rel, content:$("#feText").value})});
    const d=await r.json();
    if(d.error){ stat.textContent="失败:"+d.error; return; }
    stat.className="festat ok"; stat.textContent="已保存 ✓";
    // 返回列表时才重读，新文件不会丢，也不打断当前编辑器。
    if(group==="memory") setSections.delete("memory");
  };
}

vococoLazy.ready("settings");
