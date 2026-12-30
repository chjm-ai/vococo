"use strict";
// 2026-08-14 从 index.html 拆出(前端模块化):消息气泡渲染 + SSE 流式接收(回合事件→气泡/工具卡片)。
// 与内联脚本同属全局作用域(无构建步骤),加载顺序见 index.html。

// ── 消息气泡 ─────────────────────────────────────────────────────────────
// 图片组渲染,气泡(buildBubble/finalizeStream/mid_turn 消息/历史 AI 发图)统一走这个,
// 别各处各写一份 —— 已经因为漏了一处(buildTurnBlock 没传 imgs)导致 AI 发的图刷新后
// 消失过一次。
// 历史图默认只拉缩略图(?thumb=1,见 web.py _handle_image),且要等图片真正进入
// 可视区域才发请求——一个会话历史一次拉 40 轮,图多的话不懒加载会把所有图片的
// 鉴权请求一次性全砸出去,详情页卡半天。点大图查看原图走 openImgViewer/loadFullImg
// (composer.js),不在这里处理。
//
// 切会话时 #wrap 整个重建,同一张图的 <img> 元素会被扔掉重新创建——单靠浏览器
// HTTP 缓存只能省下"重新下载字节"这一步,fetch()+blob()+createObjectURL 这套异步
// 链路每次切回来都要重走一遍,肉眼仍是"又转一下才出图",跟没缓存一样。这里按完整
// 请求 URL 缓存 blob URL,同一张图本次标签页只走一次这套流程,之后同步复用。
// 有上限防止长会话/多会话累积内存无限涨,超了按最旧淘汰并 revoke。两道闸一起看:
// 条数闸挡"很多小图",字节闸挡"少数几个大文件"——语音消息也走这里(loadAuthedAudio),
// 单条音频动辄几 MB,只数条数的话 200 条能顶到几百 MB。
const _imgBlobCache = new Map();   // url → {o:blobUrl, size:字节}
const _IMG_BLOB_CACHE_MAX = 200;
const _IMG_BLOB_BYTES_MAX = 64*1024*1024;
let _imgBlobBytes = 0;
function _blobCacheEvict(){
  // size>1:永远保留最后插入的那条,否则单个超大文件会把自己也淘汰掉,调用方拿到已 revoke 的 URL
  while(_imgBlobCache.size>1 && (_imgBlobCache.size>_IMG_BLOB_CACHE_MAX || _imgBlobBytes>_IMG_BLOB_BYTES_MAX)){
    const oldest=_imgBlobCache.keys().next().value;
    const ent=_imgBlobCache.get(oldest);
    URL.revokeObjectURL(ent.o); _imgBlobBytes-=ent.size;
    _imgBlobCache.delete(oldest);
  }
}
// 重连/切前后台时机常伴随网络本就不稳,鉴权图片请求偶发失败以前直接放弃且不重试,
// 图就永久空白只能靠手动刷新页面才能恢复——这里加 3 次退避重试兜住那次抖动。
async function fetchCachedBlobUrl(url){
  if(_imgBlobCache.has(url)) return _imgBlobCache.get(url).o;
  const MAX_RETRY=3;
  for(let i=0;i<MAX_RETRY;i++){
    try{
      const r=await api(url);
      if(!r.ok) throw new Error("http "+r.status);
      const b=await r.blob(); const o=URL.createObjectURL(b);
      _imgBlobCache.set(url, {o, size:b.size||0});
      _imgBlobBytes += b.size||0;
      _blobCacheEvict();
      return o;
    }catch(e){
      if(i===MAX_RETRY-1) return null;
      await new Promise(res=>setTimeout(res, 500*(i+1)));
    }
  }
  return null;
}
const _imgLazyObserver = new IntersectionObserver((entries)=>{
  for(const e of entries){
    if(!e.isIntersecting) continue;
    const im=e.target; _imgLazyObserver.unobserve(im);
    loadAuthedImg(im, im.dataset.full, true);
  }
}, {rootMargin:"300px"});
function appendImgs(container, imgs){
  if(!imgs || !imgs.length) return;
  const g=el("div","imgs");
  for(const u of imgs){ const im=el("img");
    // 历史图走 /image?name=(需鉴权头,浏览器 <img> 不带) → 懒加载缩略图;
    // 实时发的是 data:/blob: URL,已是最终分辨率,直接塞 src。
    if(typeof u==="string" && u.startsWith("/")){
      im.dataset.full=u;
      _imgLazyObserver.observe(im);
    } else {
      im.src=u;
    }
    im.onclick=()=>openImgViewer(im);
    g.append(im);
  }
  container.append(g);
}
// 音频组渲染:每条一个 <audio> 播放器 + 可展开的转写文字("AI 解读"靠的就是这段
// 文字,展开出来是让用户能核对转写准不准,不是可选的装饰)。历史音频走 /audio?name=
// (需鉴权头,跟历史图片同理);实时发的是 blob: URL,直接塞 src。
function appendAuds(container, auds){
  if(!auds || !auds.length) return;
  const g=el("div","auds");
  for(const a of auds){
    const row=el("div","audiorow");
    if(a.filename){
      const name=el("div","audioname"); name.textContent="🎵 "+a.filename; row.append(name);
    }
    const player=el("audio"); player.controls=true; player.preload="none";
    if(typeof a.url==="string" && a.url.startsWith("/")) loadAuthedAudio(player,a.url); else player.src=a.url;
    row.append(player);
    if(a.text){
      const det=el("details","atranscript");
      const sum=el("summary"); sum.textContent="转写文字"; det.append(sum);
      const p=el("div"); p.textContent=a.text; det.append(p);
      row.append(det);
    }
    g.append(row);
  }
  container.append(g);
}
// 走 fetchCachedBlobUrl 而不是自己 createObjectURL:后者建出来的 blob URL 从来没人
// revoke,而切会话时 #wrap 整个重建、同一条语音每切回来一次就再泄一份(音频动辄几 MB),
// 是长时间不刷新后内存暴涨的一个源头。复用图片那套缓存顺带拿到 LRU 上限 + revoke。
async function loadAuthedAudio(player, url){
  const o=await fetchCachedBlobUrl(url);
  if(o) player.src=o;
}
// 视频下载:iOS 独立 PWA 里 <a download>/直接打开视频 URL 都会被系统接管成一个没有返回
// 按钮的全屏预览页,人被卡死。唯一能正常回来的路是系统分享面板(navigator.share 分享文件,
// 里面有"存储视频"),但它要求调用时仍在点击手势有效期内,而视频要先整段拉进内存。
// 所以:点第一下开始下载并在按钮上实时显示进度(跨境隧道带宽很低,几十 MB 要好几分钟,
// 之前没进度 = 用户以为没反应);下完先试着直接弹分享面板,被系统以"手势过期"拒绝就
// 把按钮变成「点此保存」,用户再点一下(新的手势)就能弹出。失败一律在按钮上写明,
// 不再悄悄 window.open(异步里调会被拦,等于没反应)。
const _videoShareCache = new Map();  // url → File,只活在这次页面会话里
// 下载好的视频顺手给播放器用:整段数据已在内存,播放不必再走网络加载第二遍。
// 反向(先播后下)做不到:播放只按需取片段,凑不出完整文件,下载仍得拉全量。
const _videoBlobUrls = new Map();  // url → blob: URL,同 _videoShareCache 生命周期
// 播放优先级:已下载到内存的原片 > 低码率预览版 > 原片。预览版 URL 只在后端转好后才下发
// (历史里的 preview_url,或转好时的 video_preview 事件),同一个播放地址不会中途换文件。
// 下载按钮永远拉原片 url。
const _videoPreviewUrls = new Map();  // 视频文件名 → preview_url(来自 video_preview 事件)
function videoFileName(url){ return new URLSearchParams(url.split("?")[1]||"").get("name") || ""; }
function videoPlayUrl(url, previewUrl){
  return _videoBlobUrls.get(url) || previewUrl || _videoPreviewUrls.get(videoFileName(url)) || url;
}
// 后台转好预览版:还没开始播的同一视频就地换源;正在播/播过的不动,免得打断
function onVideoPreviewReady(e){
  _videoPreviewUrls.set(e.name, e.preview_url);
  for(const p of document.querySelectorAll("video[data-vname]")){
    if(p.dataset.vname!==e.name || !p.paused || p.currentTime>0 || p.src.startsWith("blob:")) continue;
    p.src=e.preview_url;
  }
}
function useLocalVideo(player, url){
  const local=_videoBlobUrls.get(url);
  // 正在播就不换源:换源会打断播放,而 iOS 不允许非手势里重新 play() 有声视频
  if(!player || !local || player.src===local || !player.paused) return;
  const t=player.currentTime;
  player.src=local;
  if(t) player.addEventListener("loadedmetadata", ()=>{ player.currentTime=t; }, {once:true});
}
function setVideoDlLabel(btn, text){
  let lab=btn.querySelector(".dllabel");
  if(!lab){ lab=el("span","dllabel"); btn.append(lab); }
  lab.textContent=text;
}
// 电脑端(Mac/Windows)的系统分享面板里没有"存储"项,只能投送/邮件,等于存不下来;
// 而桌面浏览器的 <a download> 本来就正常,直接走它。iPadOS 的 Safari 冒充 Mac UA,
// 靠多点触控区分,iPad 仍走分享面板(和 iPhone 同一个全屏预览卡死的坑)。
const IS_DESKTOP_SAVE = !IS_MOBILE_DEVICE && !(/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
function saveVideoByLink(file, filename, url, btn){
  const a=document.createElement("a");
  a.href=_videoBlobUrls.get(url) || URL.createObjectURL(file);
  a.download=filename;
  document.body.append(a); a.click(); a.remove();
  setVideoDlLabel(btn, "已保存到下载");
}
async function shareVideoFile(file, filename, btn, auto, url){
  if(IS_DESKTOP_SAVE){ saveVideoByLink(file, filename, url, btn); return; }
  if(!navigator.share || !navigator.canShare || !navigator.canShare({files:[file]})){
    setVideoDlLabel(btn, "当前浏览器不支持保存");
    return;
  }
  try{
    await navigator.share({files:[file], title:filename});
    setVideoDlLabel(btn, "点此保存");
  }catch(e){
    if(e && e.name==="AbortError") return;             // 用户自己在分享面板里点了取消
    if(auto && e && e.name==="NotAllowedError") return; // 手势已过期,等用户点「点此保存」
    setVideoDlLabel(btn, "保存失败:"+((e && e.name) || "未知错误"));
  }
}
async function onVideoDownloadClick(url, filename, btn, player){
  const cached=_videoShareCache.get(url);
  if(cached){ shareVideoFile(cached, filename, btn, false, url); return; }  // 同步发起,手势有效
  if(btn.classList.contains("busy")) return;
  btn.classList.add("busy"); setVideoDlLabel(btn, "下载中 0%");
  try{
    const resp=await api(url);
    if(!resp.ok) throw new Error("HTTP "+resp.status);
    const total=+resp.headers.get("Content-Length")||0;
    const reader=resp.body.getReader(), parts=[];
    let got=0;
    for(;;){
      const {done, value}=await reader.read();
      if(done) break;
      parts.push(value); got+=value.length;
      setVideoDlLabel(btn, "下载中 "+(total ? Math.floor(got*100/total)+"%" : (got/1048576).toFixed(1)+"MB"));
    }
    const file=new File(parts, filename, {type: resp.headers.get("Content-Type")||"video/mp4"});
    _videoShareCache.set(url, file);
    _videoBlobUrls.set(url, URL.createObjectURL(file));
    useLocalVideo(player, url);
    btn.classList.add("ready"); setVideoDlLabel(btn, "点此保存");
    await shareVideoFile(file, filename, btn, true, url);
  }catch(e){
    setVideoDlLabel(btn, "下载失败,点击重试");
  }finally{
    btn.classList.remove("busy");
  }
}
// 视频组渲染:直接给 <video controls>,用户点播放就播。
// 历史视频的 URL 自带限时票据(见后端 _video_url),所以能当普通 src 用,不必像
// 图片/音频那样 fetch 成 blob —— 那条路要整段下完才起播、还拖不动进度条。
// preload="metadata" 只拉头部:够浏览器渲染出首帧当封面(看得见画面,不是黑框),
// 又不会一进会话就把几十 MB 正片拖下来。
// 票据过期(页面开着超过 12 小时)时 <video> 会静默报 error,这里兜一句可点的提示,
// 否则用户只看到一个点不动的播放器,完全不知道发生了什么。
function appendVids(container, vids){
  if(!vids || !vids.length) return;
  const g=el("div","vids");
  for(const v of vids){
    const url=typeof v==="string" ? v : (v?.url||"");
    if(!url) continue;
    const row=el("div","videorow");
    const name=(typeof v==="object" && v.filename) || "";
    const head=el("div","videohead");
    if(name){ const cap=el("div","videoname"); cap.textContent="🎬 "+name; head.append(cap); }
    const dl=el("button","videodl"); dl.type="button"; dl.title="下载视频"; dl.innerHTML=ic("download");
    head.append(dl);
    row.append(head);
    const player=el("video"); player.controls=true; player.preload="metadata"; player.playsInline=true;
    player.src=videoPlayUrl(url, typeof v==="object" && v.preview_url);
    player.dataset.vname=videoFileName(url);
    player.addEventListener("pause", ()=>useLocalVideo(player, url));  // 边播边下完的,暂停时再切到本地
    dl.onclick=()=>onVideoDownloadClick(url, name||"video.mp4", dl, player);
    if(url.startsWith("/")){
      player.onerror=()=>{
        if(row.querySelector(".videoerr")) return;
        const tip=el("button","videoerr"); tip.type="button";
        tip.textContent="⚠️ 视频链接已过期,点此重新载入";
        tip.onclick=()=>reloadHistory(true);
        row.append(tip);
      };
    }
    row.append(player);
    g.append(row);
  }
  container.append(g);
}
function setUserBubbleText(bubble, text){
  const message=el("div","user-message-text user-message-collapsed");
  message.textContent=text; bubble.replaceChildren(message);
}
function buildBubble(who, text, imgs, auds, vids, ts){
  const row=el("div","row "+(who==="me"?"me":"ai"));
  const b=el("div","bubble");
  if(who==="me"){
    if(text) setUserBubbleText(b, text);
  } else { b.innerHTML = text?chatMdToHtml(text):""; }
  row.append(b);
  appendImgs(b, imgs);
  appendAuds(b, auds);
  appendVids(b, vids);
  if(who==="me" && (text || imgs?.length || auds?.length || vids?.length)){
    appendUserFoot(row, text, ts);
  }
  return {row, b};
}
// eph=true:这颗气泡的内容服务端也会落库,权威历史重绘后它就是多余的(见 tagConvNode)。
// 纯前端提示(上传失败/发送失败/超限)不传 eph,它们不在历史里,清掉就再也回不来了。
function addBubble(who, text, imgs, auds, eph, vids){
  const {row,b}=buildBubble(who, text, imgs, auds, vids);
  tagConvNode(row, null, eph);
  $("#wrap").append(row); updateEmpty(); scrollDown(true);
  return b;
}
// 给直接贴进 #wrap 的"裸节点"(乐观用户气泡、命令回执、报错提示、流式气泡)盖上会话戳。
// renderTurns 只按 data-tid 做轮次 diff,看不见这些没有 tid 的节点、也删不掉;不盖戳的话
// 它们会一直粘在消息区里,切到别的会话时露出来(跨会话显示),并且因为它们停在 #wrap 末尾,
// 后来重绘的权威轮次会插到它们【上面】,看着就是"上一条已发的消息跑到最下面"。
function tagConvNode(node, conv, eph){
  if(!node) return node;
  node.dataset.conv=String(conv!=null?conv:S.conv);
  if(eph) node.dataset.eph="1";
  return node;
}
// 新会话发出第一条后由 local-xxx 转正成真实 id:把已贴出去的裸节点上的旧戳改过来
function retagConvNodes(from, to){
  $("#wrap").querySelectorAll('[data-conv="'+String(from)+'"]').forEach(n=>{ n.dataset.conv=String(to); });
}
// 只有可重试的最新模型回复才显示重试按钮；重启中断也需要用户确认。
function buildTurnFoot(conv, turnId, text, ts, isLast, interrupted){
  const foot=el("div","turnfoot");
  const tm=el("span","tftime"); tm.textContent=ts?fmtTime(ts):"";
  foot.append(tm);
  const cp=el("button","tfbtn"); cp.type="button"; cp.title="复制"; cp.setAttribute("aria-label","复制");
  cp.innerHTML=ic("copy");
  cp.onclick=()=>copyMsgText(cp, text||"");
  foot.append(cp);
  if(isLast && turnId!=null){
    const rg=el("button","tfbtn tfregen"+(interrupted?" tfrgen-resume":""));
    rg.type="button";
    rg.title=interrupted?"服务重启中断了这条回复，请先核对操作结果":"重新生成（保留原回复）";
    rg.setAttribute("aria-label",rg.title);
    rg.innerHTML=interrupted?"🔄 重试原消息":ic("refresh");
    rg.onclick=()=>{
      if(interrupted && !confirm("如果原轮已执行写入、发布或外发，请先核对结果。是否重发原消息？")) return;
      regenerateTurn(conv, turnId, rg);
    };
    foot.append(rg);
  }
  return foot;
}
let _userMessageToggleFrame=0;
function updateUserMessageToggle(toggle){
  const message=toggle.closest(".row").querySelector(".user-message-text");
  const wasExpanded=!message.classList.contains("user-message-collapsed");
  if(wasExpanded) message.classList.add("user-message-collapsed");
  toggle.hidden=message.scrollHeight<=message.clientHeight+1;
  if(wasExpanded) message.classList.remove("user-message-collapsed");
}
function scheduleUserMessageToggleUpdate(){
  if(_userMessageToggleFrame) return;
  _userMessageToggleFrame=requestAnimationFrame(()=>{
    _userMessageToggleFrame=0;
    document.querySelectorAll("#wrap .row.me .user-message-toggle").forEach(updateUserMessageToggle);
  });
}
window.addEventListener("resize",scheduleUserMessageToggleUpdate);
const _userMessageLayoutObserver=new ResizeObserver(scheduleUserMessageToggleUpdate);
_userMessageLayoutObserver.observe($("#messages"));
function appendUserFoot(row, text, ts){
  const foot=buildTurnFoot(null, null, text, ts ?? Date.now()/1000, false);
  foot.classList.add("userfoot");
  if(text){
    const toggle=el("button","tfbtn user-message-toggle");
    toggle.type="button"; toggle.textContent="展开"; toggle.title="展开已发送消息";
    toggle.setAttribute("aria-label","展开已发送消息"); toggle.setAttribute("aria-expanded","false");
    toggle.onclick=()=>{
      const message=row.querySelector(".user-message-text");
      const isExpanded=message.classList.toggle("user-message-collapsed");
      toggle.textContent=isExpanded?"展开":"折叠";
      toggle.title=isExpanded?"展开已发送消息":"折叠已发送消息";
      toggle.setAttribute("aria-label",toggle.title);
      toggle.setAttribute("aria-expanded",String(!isExpanded));
    };
    foot.append(toggle);
  }
  row.append(foot);
  scheduleUserMessageToggleUpdate();
}
function copyMsgText(btn, text){
  if(!text || !navigator.clipboard) return;
  navigator.clipboard.writeText(text).then(()=>{
    const old=btn.innerHTML; btn.innerHTML=ic("save");
    setTimeout(()=>{ btn.innerHTML=old; }, 1200);
  }).catch(()=>{});
}
// 原记录保留；新一轮走普通消息的 SSE 渲染。
async function regenerateTurn(conv, turnId, btn){
  if(btn.disabled || isModelSwitching(conv)) return;
  btn.disabled=true;
  try{
    const r=await api("/turn/regenerate",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv,id:turnId})});
    const data=await r.json();
    if(!r.ok || !data.ok) throw new Error(data.error || "原消息未重试。");
    delete S.histCache[conv]; idbDel("hist:"+conv);
  }catch(e){
    if(S.conv===conv) addBubble("ai","⚠️ 重试未确认："+e.message);
  }finally{
    btn.disabled=false;
  }
}
// 带鉴权头拉图并显示;token 只在头里传,不进 URL(不泄露到日志/历史/Referer)。
// thumb=true 时追加 &thumb=1 拉缩略图(聊天气泡默认用这个);查看原图走 loadFullImg。
// 实际取数据走 fetchCachedBlobUrl,同一 URL 本次标签页只 fetch 一次。
async function loadAuthedImg(im, url, thumb){
  const full = thumb ? url+(url.includes("?")?"&":"?")+"thumb=1" : url;
  const o = await fetchCachedBlobUrl(full);
  if(o) im.src=o;
}
let scrollPending=0, scrollForce=false, scrollSmooth=false, messageScrollFrame=0;
let followMessageBottom=true, lastMessageScrollTop=0, positioningOpenedMessages=false;
function stopMessageScroll(){
  if(messageScrollFrame) cancelAnimationFrame(messageScrollFrame);
  messageScrollFrame=0;
  if(scrollPending) cancelAnimationFrame(scrollPending);
  scrollPending=0; scrollForce=false; scrollSmooth=false;
}
function resetMessageScroll(){
  stopMessageScroll();
  followMessageBottom=true;
  positioningOpenedMessages=true;
  messageLayoutObserver.observe($("#wrap"));
  messageLayoutObserver.observe($("#messages"));
}
function trackMessageScroll(){
  const m=$("#messages");
  // 清空旧会话产生的 scroll 可能等到新历史渲染后才派发，不能取消首次滚底。
  if(positioningOpenedMessages){
    lastMessageScrollTop=m.scrollTop;
    return false;
  }
  const maxTop=m.scrollHeight-m.clientHeight;
  const dist=maxTop-m.scrollTop;
  const movedUp=m.scrollTop<lastMessageScrollTop;
  // 键盘收起后，视口变高可能把阅读位置挤到新底部，不代表用户回到了最新消息。
  const clamped=movedUp && lastMessageScrollTop>maxTop && dist<=1;
  if(!clamped && movedUp && (dist>=80 || messageScrollFrame || scrollSmooth)){
    followMessageBottom=false; stopMessageScroll();
  }
  else if(!clamped && m.scrollTop!==lastMessageScrollTop && dist<80) followMessageBottom=true;
  lastMessageScrollTop=m.scrollTop;
  return movedUp && !clamped;
}
const messageLayoutObserver=new ResizeObserver(()=>{
  if(followMessageBottom && _wrapConv===S.conv) scrollDown();
});
function animateMessageBottom(m){
  const from=m.scrollTop, bottom=()=>m.scrollHeight-m.clientHeight;
  if(bottom()-from<1 || matchMedia("(prefers-reduced-motion: reduce)").matches) return false;
  const started=performance.now();
  function step(now){
    messageScrollFrame=0;
    if(!followMessageBottom || _chatAnchor?.conv===S.conv) return;
    const t=Math.min(1,(now-started)/220);
    // 用户已向下滚得比动画更远时，后续帧不能把画面拉回去。
    m.scrollTop=Math.max(m.scrollTop, from+(bottom()-from)*(1-(1-t)**3));
    lastMessageScrollTop=m.scrollTop;
    if(t<1) messageScrollFrame=requestAnimationFrame(step);
    else updateScrollBtn();
  }
  messageScrollFrame=requestAnimationFrame(step);
  return true;
}
function scrollDown(force, smooth=false){
  if(messageScrollFrame) return;  // 尺寸变化和流式跟滚不能把动画提前跳到终点。
  if(force){
    scrollForce=true;
    scrollSmooth=scrollSmooth || smooth;  // 同帧的流式重放不能覆盖已排队的动画。
  }
  if(scrollPending) return;
  const m=$("#messages");
  scrollPending=requestAnimationFrame(()=>{
    const force=scrollForce, smooth=scrollSmooth;
    scrollPending=0; scrollForce=false; scrollSmooth=false;
    if(positioningOpenedMessages){
      // 磁盘缓存还在读取时，视口变化可能要求滚动，此时消息区仍是旧会话。
      if(_wrapConv!==S.conv) return;
      positioningOpenedMessages=false;
      lastMessageScrollTop=m.scrollTop;
    }
    if(_chatAnchor?.conv===S.conv || (smooth && !followMessageBottom)) return;
    if(force) followMessageBottom=true;
    if(followMessageBottom){
      if(smooth && animateMessageBottom(m)) return;
      m.scrollTop=m.scrollHeight;
      lastMessageScrollTop=m.scrollTop;
    }
    updateScrollBtn();
  });
}
// 触屏等实际向上滚动再停；轻触、横向或向下滚不代表要翻看旧消息。
$("#messages").addEventListener("wheel",e=>{
  if(e.ctrlKey || e.shiftKey || e.deltaY>=-Math.abs(e.deltaX)) return;
  if(messageScrollFrame || scrollSmooth){ stopMessageScroll(); followMessageBottom=false; }
},{passive:true});
function updateScrollBtn(){
  const btn=$("#scrollDownBtn"); if(!btn) return;
  const m=$("#messages");
  const dist=m.scrollHeight - m.scrollTop - m.clientHeight;
  btn.classList.toggle("show", dist >= 80);
}
// 点↓按钮:平滑滚到底(流式跟滚仍用瞬时,否则追不上不断增长的内容)
function scrollDownSmooth(){
  historyOutline.cancel();
  stopMessageScroll();
  _chatAnchor=null;
  const m=$("#messages");
  m.scrollTo({top:m.scrollHeight, behavior:"smooth"});
}

// ── SSE 流式接收 ─────────────────────────────────────────────────────────
// 用 fetch 流式读 SSE,替代原生 EventSource。原因:iOS Safari 只要有活跃的 EventSource
// 长连接,地址栏就【一直转圈】(把没结束的长连接当成"页面还在加载")。fetch 读流不占这个
// "页面加载"语义,转圈消失;且重连完全握在自己手里(回前台立即重连、断线退避重连)。
// 服务端仍是标准 SSE,无需改动。对外暴露与 EventSource 兼容的接口:readyState / close()。
class FetchSSE {
  constructor(url, token){
    this.url=url; this.token=token;
    this.readyState=0;        // 0=连接中 1=已连 2=已关闭
    this.lastId=null;         // 最后收到的 SSE id,重连时带 Last-Event-ID 让服务端补发漏掉的
    this.lastBeat=Date.now(); // 最后收到任何数据(含心跳)的时刻,看门狗据此判断假死
    this.onopen=null; this.onmessage=null;
    this._closed=false; this._ctrl=null; this._wake=null;
    this._loop();
  }
  async _loop(){
    let firstOpen=true;
    while(!this._closed){
      this.readyState=0; this._ctrl=new AbortController();
      try{
        const headers={"X-Auth-Token":this.token};
        if(this.lastId!=null) headers["Last-Event-ID"]=String(this.lastId);
        const resp=await fetch(this.url,{headers, signal:this._ctrl.signal, cache:"no-store"});
        if(resp.status===401){ this.close(); showLogin(); return; }
        if(!resp.ok || !resp.body) throw new Error("http "+resp.status);
        this.readyState=1; this.lastBeat=Date.now();
        if(this.onopen) this.onopen(firstOpen);   // 传首连标志:首连不补历史(openConv 已拉),重连才补
        firstOpen=false;
        const reader=resp.body.getReader(); const dec=new TextDecoder(); let buf="";
        while(!this._closed){
          const {value,done}=await reader.read();
          if(done) break;                          // 服务端关流 → 跳出去重连
          buf+=dec.decode(value,{stream:true});
          let sep;
          while((sep=buf.indexOf("\n\n"))>=0){ const block=buf.slice(0,sep); buf=buf.slice(sep+2); this._emit(block); }
        }
      }catch(e){ /* abort / 网络断,落到下面退避重连 */ }
      if(this._closed) break;
      this.readyState=0; await this._sleep(3000);  // 退避 3s(reconnectNow 可提前唤醒)
    }
    this.readyState=2;
  }
  _emit(block){
    this.lastBeat=Date.now();                      // 收到任何块(含 ": ping")= 连接活着
    let id=null,data=null;
    for(const line of block.split("\n")){
      if(line.startsWith(":")) continue;           // ": ping" / ": connected" 注释行,忽略
      if(line.startsWith("id:")) id=line.slice(3).trim();
      else if(line.startsWith("data:")) data=line.slice(5).trim();
    }
    if(id!=null) this.lastId=id;
    if(data!=null && this.onmessage) this.onmessage({data});
  }
  _sleep(ms){ return new Promise(res=>{ const t=setTimeout(res,ms); this._wake=()=>{ clearTimeout(t); this._wake=null; res(); }; }); }
  reconnectNow(){ if(this._closed) return; if(this._ctrl) try{this._ctrl.abort();}catch(e){} if(this._wake) this._wake(); } // 立刻断开重连(跳过退避)
  close(){ this._closed=true; this.readyState=2; if(this._ctrl) try{this._ctrl.abort();}catch(e){} if(this._wake) this._wake(); }
}
// 页面开着时后端重启/部署了新前端:SW 的「界面已更新」只在重新打开页面时才比对(见 sw.js),
// 一直开着的页面靠 SSE 无感重连,会继续跑旧 JS(2026-10-01 侧栏归属修复后主人仍看到旧逻辑)。
// 每次重连拉一次 / ,比对里面 ?v= 内容哈希和当前页面加载的是否一致,不一致就弹同一个提示条。
// 回前台/聚焦都会重连,所以限 10s 一次(只挡连续触发;限太久会把「刚聚焦完就重启」那次漏掉);
// / 带 no-cache+ETag,没变时只回 304 空包,不重传整页。
let _shellCheckAt=0;
async function checkShellVersion(){
  if(Date.now()-_shellCheckAt<10000) return;
  _shellCheckAt=Date.now();
  const mine=[...document.querySelectorAll("script[src*='?v='],link[href*='?v=']")].map(e=>e.getAttribute("src")||e.getAttribute("href"));
  if(!mine.length) return;
  try{
    const r=await fetch("/");
    if(!r.ok){ _shellCheckAt=0; return; }   // 隧道 502 / SW 离线 503 的错误页里没有 ?v=,别误判成新版
    const html=await r.text();
    if(mine.some(u=>!html.includes(u)) && typeof showShellUpdated==="function") showShellUpdated();
  }catch(e){ _shellCheckAt=0; }   // 拉不到就下次重连再比,不打扰
}
function connect(){
  if(S.es) S.es.close();
  const es = S.es = new FetchSSE("/events", S.token);
  es.onopen = (firstOpen)=>{
    refreshPending();
    // 首次落地的 openConv 已负责历史和权限；断线重连才全量核对。
    if(!firstOpen || S.historyBeforeSSE===S.conv){
      if(S.histLoading===S.conv) (S.historyRefreshPending||={})[S.conv]=true;
      else reloadHistory(true);
    }
    S.historyBeforeSSE=null;
    if(!firstOpen){
      window.refreshPerm?.(S.conv); taskTree.schedule();
      loadConvs(); loadVoiceSidebar(); loadCronSidebar(); checkShellVersion();
    }
    if(typeof loadNotices==="function") loadNotices(true);
  };
  es.onmessage = ev=>{ try{
    const d=JSON.parse(ev.data);
    // 重连先补内容快照,再补较早的通知;审批收尾幂等,不能被内容游标吞掉。
    if(d.type==="notices"){ handleEvent(d); S.lastId=Math.max(S.lastId || 0,d.id || 0); return; }
    if(d.id){ if(d.id<=S.lastId) return; S.lastId=d.id; }  // 补发/重复的老事件直接丢弃
    handleEvent(d);
  }catch(e){} };
}
// 手机救命稻草:iOS 切后台/锁屏会挂起连接,回前台后连接多半已【假死】(既不报错也不来数据)。
// 页面重新可见 / 重新联网 / 窗口聚焦时,主动 reconnectNow() 强制重连,并直接走 HTTP 拉一次历史
// (不等 SSE 恢复)。8s 看门狗兜底:超过 20s 没收到任何数据(含心跳)就判定假死并强制重连。
let lastRevive=0;
function reviveSSE(){
  if(document.hidden || !S.es || Date.now()-lastRevive<1000) return;
  lastRevive=Date.now(); S.es.reconnectNow(); // onopen 统一核对，避免 focus 与 visibilitychange 重复请求
}
document.addEventListener("visibilitychange", ()=>{ if(!document.hidden) reviveSSE(); });
window.addEventListener("online", reviveSSE);
window.addEventListener("focus", reviveSSE);
setInterval(()=>{
  if(document.hidden || !S.es) return;
  if(S.es.readyState===2) connect();                                   // 被关掉了 → 重建
  else if(Date.now()-(S.es.lastBeat||0) > 20000) S.es.reconnectNow();  // 20s 无心跳=假死 → 强制重连
  // 连接活着,但当前会话的流式气泡超过 25s 没收到任何新事件 → 疑似卡住(如反复切换多个
  // 正在streaming的会话期间发生过短暂重连,漏接了这条的某帧),强制核对一次历史自愈
  else if(S.stream && Date.now()-(S.stream.lastEvt||S.stream.t0||0) > 25000) reloadHistory(true);
}, 8000);
// /history 可能已经用 draft 字段铺出一个"草稿气泡"(pending 轮、data-tid 挂在 turn-block 上)。
// 建真正的流式气泡前先把它摘掉,否则同一轮回复会同时挂着草稿气泡和流式气泡,看着像重复了两遍。
// 摘的判据是"带 .status 的 .row.ai"——正常已完成的历史气泡不带这个状态行。
function removeStalePendingBubble(){
  const rows=$("#wrap").querySelectorAll(".row.ai");
  for(let i=rows.length-1;i>=0;i--){
    if(rows[i].querySelector(".status")){ rows[i].remove(); break; }
  }
}
function ensureStream(t0){
  // 为当前会话准备一个流式 assistant 气泡(含状态行/思考/过程区)
  if(S.stream) return S.stream;
  removeStalePendingBubble();
  // 新一轮开始 = 上一轮不再是"最新一轮",之前挂的重新生成按钮跟着失效——
  // 摘掉它,不留一个点了只会收到 409 的过期按钮(正常 diff 重绘也会摘,这里
  // 是让画面立刻反映,不用等下次 /history 重拉)。
  $("#wrap").querySelectorAll(".tfregen").forEach(b=>b.remove());
  const row=el("div","row ai");
  const bubble=el("div","bubble");
  const status=el("div","status");
  const thinktog=el("div","thinktog"); const tcv=el("span","chev");
  thinktog.append(tcv, document.createTextNode("思考过程"));
  const think=el("div","think");
  // flow:文字段与工具卡按到达顺序交错追加(复刻 Claude Code 的边说边干)
  const flow=el("div","flow");
  bubble.append(thinktog,think,flow,status);  // 状态行(工作中…)放气泡底部,像 TG 的打字指示
  row.append(bubble); tagConvNode(row, null, true); $("#wrap").append(row); updateEmpty();
  thinktog.onclick=()=>{ const on=think.classList.toggle("show"); tcv.classList.toggle("down", on); };
  S.stream={row,bubble,status,think,thinktog,flow,segs:{},tools:[],cards:{},subs:{},activeCard:null,tgroup:null,toolCount:0,t0:t0||Date.now(),lastEvt:Date.now(),retry:null,lastContentSeq:0};
  resumeStreamTimer(S.stream);  // 状态行的耗时计数每秒走字;流被任何路径丢弃(完成/切会话)都会自行停表,不泄漏
  renderStatus();  // 初始即显示"💭 思考中…"动画
  updateSendBtn();
  // 发送、打开会话时已安排滚底；从缓冲重建气泡不能覆盖用户刚选的阅读位置。
  scrollDown(); return S.stream;
}
// 给流式状态对象挂一个走字计时器(新建/从快照接回来都用这个),旧表已在挂之前 clearInterval 过
function resumeStreamTimer(s){
  const tm=setInterval(()=>{ if(!S.stream||S.stream.timer!==tm){ clearInterval(tm); return; } renderStatus(); }, 1000);
  s.timer=tm;
}
// 取/建某文字段的 div(按首次出现顺序挂进 flow,与工具卡自然交错)
function segDiv(s, seg){
  seg=seg||0;
  let d=s.segs[seg];
  if(!d){ d=el("div","seg"); d.dataset.raw=""; s.segs[seg]=d; s.flow.append(d); }
  return d;
}
// 历史草稿没有 seg 边界，只能暂显尾部，不能伪造一个会与后续全文重叠的段。
function syncDraftTail(s, draft){
  if(draft!==undefined) s.draftText=draft;
  if(!s.draftText) return;
  const text=streamText(s);
  const tail=s.draftText.startsWith(text)?s.draftText.slice(text.length):"";
  if(!tail){
    if(s.draftTail) s.draftTail.remove();
    s.draftTail=null; s.draftText=null;
    return;
  }
  if(!s.draftTail){ s.draftTail=el("div","seg"); s.flow.append(s.draftTail); }
  const last=Object.values(s.segs).at(-1);
  // 只有新的真实文字段越过暂显尾部时才挪动；收尾不能把它挪到后来到达的工具后。
  if(last && (s.draftTail.compareDocumentPosition(last)&Node.DOCUMENT_POSITION_FOLLOWING)) last.after(s.draftTail);
  s.draftTail.dataset.raw=tail;
  renderPreviewMarkdown(s.draftTail,tail,true);
}
// 全部文字段拼起来(判断"这轮有没有正文"用)
function streamText(s){
  return Object.keys(s.segs).sort((a,b)=>a-b).map(k=>s.segs[k].dataset.raw).join("");
}
let renderPending=false; const dirtySegs=new Set();
function userSelecting(){
  const s=window.getSelection();
  return s && s.rangeCount>0 && !s.isCollapsed;
}
// 用户松手时触发:清理卡住的 renderPending,让积压的 dirtySegs 能渲出来
document.addEventListener("selectionchange", ()=>{
  if(!userSelecting() && renderPending && dirtySegs.size){
    renderPending=false;
    const first=dirtySegs.values().next().value;
    if(first) renderSeg(first);
  }
});
function renderSeg(d){
  dirtySegs.add(d);
  if(renderPending) return; renderPending=true;
  requestAnimationFrame(()=>{ renderPending=false;
    // 用户在选文字时不替换 innerHTML(会销毁选中 DOM,使 iOS 选择菜单闪退),
    // dirtySegs 不清,下次收到 text 事件会继续尝试。
    if(userSelecting()){ renderPending=true; return; }
    for(const x of dirtySegs) renderPreviewMarkdown(x,x.dataset.raw,!!x.closest(".row")?.querySelector(".status"));
    dirtySegs.clear(); scrollDown(); });
}
const DOTS='<span class="dots"><i></i><i></i><i></i></span>';
// 上游报错重试中的文案:「上游 503 · 重试 3/10 · 18s 后重试」。倒计时不另设定时器,
// 由 renderStatus 每秒重算(流式状态行本来就每秒走字),退避等多久用户看得见。
// 字段可能缺(CLI 换过字段名,见 core/agent.py:_upstream_retry),缺哪段就不显示哪段。
function retryLabel(rt){
  const parts=[];
  if(rt.status) parts.push("上游 "+rt.status);
  parts.push(rt.attempt?(rt.max?("重试 "+rt.attempt+"/"+rt.max):("重试 "+rt.attempt)):"重试中");
  if(rt.delay){
    const left=Math.max(0, Math.round(((rt.at||0)+rt.delay-Date.now())/1000));
    parts.push(left>0?(left+"s 后重试"):"请求中");
  }
  return parts.join(" · ");
}
// 有真实进展(正文/思考/工具)进来 = 那次重试已经过去,清掉重试状态回归常规文案
function clearUpstreamRetry(s){ if(s && s.retry) s.retry=null; }
function hasStartedChatReply(){
  return (S.live[S.conv]||[]).some(e=>e.type==="start");
}
function renderStatus(){
  if(!S.stream) return;
  const t=S.stream.tools, hasBody=Object.values(S.stream.segs).some(segment=>!!segment.dataset.raw);
  // 工具 chip 已下放到 flow 卡片,这里不再重复;只留一条持续的"工作中/思考中"指示
  const secs=Math.max(0, Math.round((Date.now()-(S.stream.t0||Date.now()))/1000));
  const tick=secs>=1?(" · "+(secs>=60?Math.floor(secs/60)+"m"+(secs%60)+"s":secs+"s")):"";
  // 有正文 或 有工具在跑 → 工作中;纯思考(啥都没出)→ 思考中(始终带动画,像 TG)
  const working = hasBody || t.some(x=>!x.done);
  // 上游在退避重试(CLI 内部行为,这期间一条正文/工具事件都没有)→ 优先说明为什么
  // 没动静。没有这层,连续重试几分钟就是干转的「思考中」,用户以为卡死了(2026-10-15)。
  const rt=S.stream.retry, rl=rt?retryLabel(rt):"";
  const label = S.stream.audioPending ? "音频转写中" : (rl || (working ? "工作中" : "思考中"));
  const stop=S.surface!=="call" || hasStartedChatReply();
  const status=S.stream.status, signature=JSON.stringify([label,tick,!!rl,stop]);
  if(status._renderSignature===signature) return;
  status._renderSignature=signature;
  status.innerHTML = '<span class="chip live'+(rl?' warn':'')+'">'+esc(label)+DOTS+esc(tick)+'</span>'
    + (stop ? '<button type="button" class="statusstop" title="停止回复" aria-label="停止回复"><span class="sq"></span></button>' : "");
}
function discardStream(){
  const stream=S.stream;
  if(!stream) return;
  clearInterval(stream.timer);
  for(const segment of Object.values(stream.segs)) dirtySegs.delete(segment);
  if(stream.draftTail) dirtySegs.delete(stream.draftTail);
  stream.row.querySelectorAll('video,audio').forEach(player=>player.pause());
  stream.row.querySelectorAll('img').forEach(image=>_imgLazyObserver.unobserve(image));
  stream.row.remove(); S.stream=null;
  updateSendBtn(); updateEmpty();
}
function finalizeStream(finalText, imgs, turnId, vids, htmls, artifacts, canRegenerate){
  if(!S.stream) return;
  if(S.stream.checklistItems) upsertChecklist(S.stream,S.stream.checklistItems,false);
  // 末尾那条普通命令以前等不到下一段正文/命令,会永久散落在过程区;收工时也要归组。
  if(S.stream.activeCard){ foldToGroup(S.stream, S.stream.activeCard); S.stream.activeCard=null; }
  if(S.stream.timer) clearInterval(S.stream.timer);
  S.stream.status.remove(); S.stream.thinktog.remove(); S.stream.think.remove();
  if(S.stream.draftText){
    syncDraftTail(S.stream, finalText!==undefined ? finalText : S.stream.draftText);
    if(S.stream.draftTail){
      const next=Math.max(-1,...Object.keys(S.stream.segs).map(Number))+1;
      S.stream.segs[next]=S.stream.draftTail;
      S.stream.draftTail=null; S.stream.draftText=null;
    }
  }
  // 回合结束时没点的审批/提问按钮保持可点:超时后再点 = 补批/补答,原会话接着做(gateway/run.py _late_click)。
  // 2026-10-01 前这里会把按钮全禁掉,错过的审批在对话里点不动,看着像「超时作废」
  // 交错排布保持原样;只有整轮没渲出任何正文时才用 done 的全文兜底(防丢帧空泡)
  if(finalText!==undefined && !streamText(S.stream)){
    const d=segDiv(S.stream, 0); d.dataset.raw=finalText; renderPreviewMarkdown(d,finalText);
  }else{
    for(const k in S.stream.segs){ const d=S.stream.segs[k]; dirtySegs.delete(d); renderPreviewMarkdown(d,d.dataset.raw); }
  }
  appendImgs(S.stream.bubble, imgs);
  appendVids(S.stream.bubble, vids);
  appendHtmlPreviews(S.stream.bubble, htmls);
  appendArtifacts(S.stream.bubble, artifacts);
  // 刚说完就地挂时间/复制/重新生成——不用等用户切走再切回、走 /history 重绘才补出来。
  // turnId 只有 done 事件(常规对话轮)才带,命令回复/cron 推送(message 事件)没有,
  // 此时不挂重新生成按钮(见 buildTurnFoot)。ts 用本地时间近似,跟服务端落库时刻
  // 只差一次网络往返,消息级"几点几分"的粒度感知不出来。
  S.stream.bubble.append(buildTurnFoot(S.conv, turnId, streamText(S.stream), Date.now()/1000, canRegenerate!==false));
  // 补上 data-tid:这颗气泡是原地转正的,renderTurns 靠 tid 去重——不补的话,回合结束后
  // 只要该会话不切换直接又触发一次 renderTurns(如切后台再切回来 reviveSSE→reloadHistory),
  // 就会认不出这是同一轮,把它当"新的一轮"再建一个节点,同一段回复看着重复了两遍。
  // 同一轮的用户气泡(userRow,composer.js 乐观渲染时挂的)是另一颗独立的裸节点,
  // 真正的历史轮次却是"user+ai 合并成一个 turn-block"——两颗裸节点都打上同一个 tid,
  // 靠 renderTurns 里"同 tid 多节点一并清掉"的逻辑收尾,否则发出的这句话也会重复一遍。
  if(turnId!=null){
    S.stream.row.dataset.tid=String(turnId);
    if(S.stream.userRow) S.stream.userRow.dataset.tid=String(turnId);
  }
  S.stream=null; updateSendBtn(); scrollDown();
}
// 构成一个"进行中回合"的流式事件类型(可重放以重建气泡)。done/message/choice 不在此列。
const STREAMY = ["user","start","thinking","text","tool_start","tool_input","tool_end","checklist","compact","upstream_retry"];
// 每会话缓冲进行中回合的事件;text/thinking 是全量快照:thinking 全局只留最后一条,
// text 按段(seg)各留最后一条 —— 段的先后顺序就是与工具卡交错的顺序,不能压掉。
function bufPush(conv, e){
  const b = S.live[conv] || (S.live[conv]=[]);
  if(e.reply_finished && !b.avatarFinished){ b.avatarFinished=true; scheduleConvsRender(); }  // 回放可能从最后的全文快照开始
  else if(b.avatarFinished && (e.type==="start" || e.type==="user")){ delete b.avatarFinished; scheduleConvsRender(); }
  if(e.type==="start" && !e._t0) e._t0=Date.now(); // 记录真实开始时刻,切回重放时恢复计时
  if(e.type==="text"||e.type==="thinking"){
    for(let i=b.length-1;i>=0;i--){
      if(b[i].type!==e.type) continue;
      if(e.type==="text" && (b[i].seg||0)!==(e.seg||0)) continue;
      b[i]=e; return;
    }
  }
  b.push(e);
}
// 仅当"正在回复的会话集合"变化时才重绘列表(圆点靠 CSS 动画常闪,不需逐帧 JS)。
let _liveSig="";
function markLive(){
  const sig=Object.keys(S.live).sort().map(c=>c+":"+Number(sidebarConvLive(c))).join(",");
  if(sig===_liveSig) return;
  _liveSig=sig; scheduleConvsRender();
  window.refreshChatHistoryBadges?.();
}
async function acknowledgeScriptResult(conv, turns){
  const pending=S.pendingScriptResults?.[conv];
  if(!pending || conv!==S.conv || S.surface!=="chat" || !turns.some(t=>t.id===pending)) return;
  const result=await api("/conv/read",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({conv,through_turn_id:turns.at(-1).id})})
    .then(r=>r.ok?r.json():null).catch(()=>null);
  if(result?.cleared && S.pendingScriptResults[conv]===pending){
    delete S.pendingScriptResults[conv];
    setSidebarReview(conv,false);
    scheduleConvsRender();
  }
}
function flushHistoryRefresh(conv, required=false){
  if(conv!==S.conv || S.stream) return;
  if(required || S.historyRefreshPending?.[conv] || S.pendingScriptResults?.[conv]) reloadHistory();
}
function deferCallTerminal(e){
  if(S.surface!=="call" || S.conv!==e.conv || S.histLoading!==e.conv) return false;
  // 历史请求可能在终态落库前已发出；加载结束后再核对，避免只剩旧草稿。
  (S.historyRefreshPending||(S.historyRefreshPending={}))[e.conv]=true;
  return true;
}
function handleEvent(e){
  if(e.conv===S.conv && (["start","done","cancelled","message"].includes(e.type) ||
      (e.type==="script_activity" && e.turn_id!=null))) S.historyRevision=(S.historyRevision||0)+1;
  if(e.type==="chat_engine_changed"){
    if(permConvId(S.conv)===permConvId(e.conv)){
      $("#wrap").querySelectorAll(".tfregen").forEach(btn=>btn.remove());
      resetGitBtn(); refreshGit(S.conv);
    }
    reloadSavedModels(permConvId(e.conv));
    return;
  }
  if(e.type==="outbox_changed"){
    acknowledgeSend(e.accepted_request_id);
    if(e.accepted_request_id) acceptOutgoingReceipt(e.conv,e.accepted_request_id);
    if(e.conv===S.conv) refreshPending();
    else delete S.pending[e.conv];
    return;
  }
  if(e.type==="script_activity"){
    const running=S.runningScripts||=new Set();
    if(e.running) running.add(e.conv); else running.delete(e.conv);
    scheduleConvsRender();
    // 静默扫描不动历史、未读或正在生成的回复。
    if(e.turn_id==null) return;
    (S.pendingScriptResults||={})[e.conv]=e.turn_id;
    delete S.histCache[e.conv]; idbDel("hist:"+e.conv);
    setSidebarReview(e.conv,true);
    if(e.conv===S.conv && S.surface==="chat") reloadHistory();
    refreshEventSidebar(e);
    return;
  }
  if(e.type==="hello"){
    S.runningScripts=new Set(e.running_scripts||[]);
    S.recoveredLive=new Set(e.active_convs||[]);
    // 断线期间或服务重启后，done 可能已不在环形缓冲。不要用断线前的回放判断忙闲。
    for(const [conv,frames] of Object.entries(S.live)){
      if(S.recoveredLive.has(conv) || !frames.some(f=>f.type!=="user")) continue;
      frames.avatarFinished=true;
      noteSidebarActivity({type:"done",conv});
      if(Array.isArray(e.active_convs)){ delete S.live[conv]; delete S.streamSnap[conv]; }
    }
    scheduleConvsRender();
  }else if(e.type==="live_status"){
    if(!S.stopping?.[e.conv]){ (S.recoveredLive||=new Set()).add(e.conv); scheduleConvsRender(); }
    return;
  }else if(!e.mid_turn && ["reply_finished","done","cancelled","message","start"].includes(e.type)){
    if(S.recoveredLive?.delete(e.conv)) scheduleConvsRender();
  }
  if(e.type==="reply_finished"){
    const live=S.live[e.conv];
    if(live){ live.avatarFinished=true; scheduleConvsRender(); }
    return;
  }
  taskTree.event(e);
  if(e.conv===S.conv && !("elapsed" in e) && ["start","done","cancelled"].includes(e.type)){
    window.refreshPerm?.(e.conv);
  }
  // 必须先拦再写 S.live，否则即使 DOM 不重建，侧栏黄点仍会重新亮起。
  if(S.stopping?.[e.conv]){
    if(["user","done","cancelled"].includes(e.type) || (e.type==="message" && !e.mid_turn)) delete S.stopping[e.conv];
    else if(STREAMY.includes(e.type) || (e.type==="message" && e.mid_turn)) return;
  }
  if(e.type==="cancelled"){
    delete S.live[e.conv]; delete S.streamSnap[e.conv]; markLive();
    delete S.histCache[e.conv]; idbDel("hist:"+e.conv);
    delete S.pendingChoice[e.conv];
    if(deferCallTerminal(e)) return;
    if(e.conv===S.conv) finalizeStream();
    flushHistoryRefresh(e.conv);
    return;
  }
  if(e.type==="notices"){
    if(e.clarify_id && ["answered","dismissed","expired"].includes(e.status)) settleChoice(e.clarify_id);
    if(typeof loadNotices==="function") loadNotices(true);
    return;
  }
  if(e.type==="choice" && _settledChoices.has(choiceId(e))) return;
  if(e.type==="agent_run"){ if(typeof onAgentRun==="function") onAgentRun(e); return; }
  // 服务端进程重启标识:变了说明断线期间进程重启过,环形缓冲/_live 全清空了,
  // 靠事件补发这条路救不回来 —— 主动整体核对一次(侧栏 + 当前会话历史),别等用户自己发现内容旧了。
  // 关键:重启后服务端事件编号从 0 重新数,而 S.lastId 还停在旧进程的最大编号上,
  // 不重置的话新事件 id 全 ≤ 旧游标,被 onmessage 的去重判断当"补发的旧事件"丢弃,
  // 页面就此静默断流 —— 这就是"重启后必须手动刷新才能继续对话"的根因。
  if(e.type==="hello"){
    const prev=S.bootId, hadOutbox=S.outboxSupported;
    S.bootId=e.boot_id; S.outboxSupported=e.persistent_outbox===true;
    if(S.outboxSupported && hadOutbox===false) refreshPending();
    if(prev && prev!==e.boot_id){
      if(typeof e.seq==="number") S.lastId=e.seq; else S.lastId=0;  // 去重游标对齐新进程编号空间
      if(S.es) S.es.lastId=null;                                    // Last-Event-ID 补发游标同样作废
      loadConvs(); reloadHistory(true);
    }
    return;
  }
  // /send 的 HTTP 回执可能在代理/网络层丢失；带同一 client_request_id 的 user 事件
  // 说明服务端已完成 _ingest 并入队，可作为这条 POST 的可靠成功确认。
  if(e.type==="user" && e.client_request_id){
    acknowledgeSend(e.client_request_id);
    if(e.from_outbox){
      acceptOutgoingReceipt(e.conv,e.client_request_id);
      if(e.conv!==S.conv) takeOutgoing(e,false);
    }
  }
  if(e.type==="title"){
    const modal=$("#choiceModal");
    if(modal && !modal.hidden && modal.dataset.conv===e.conv && e.title) $("#choiceModalTitle").textContent=e.title;
    window.updateCallChatTitle?.(e);
    const row=findConv(e.conv);
    if(row && e.title){ row.title=agentByMainConv(e.conv)?.name || e.title; scheduleConvsRender(); }
    else refreshEventSidebar(e);
    return;
  }
  if(e.type==="video_preview"){ onVideoPreviewReady(e); return; }
  if(typeof window.onChatGatewayEvent==="function" && window.onChatGatewayEvent(e)) return;
  // 非 web 入口(cron/语音任务等)驱动的会话有新动静,见 core/task_events.py 主事件桥:
  // 那边没有 start/thinking 流式过程可镜像,直接拼气泡容易出现"回复凭空冒出来,
  // 缺前面那句提问"的错位画面——干脆让浏览器去核对真实数据最省心。
  if(e.type==="research_update" || e.type==="research_result"){
    // 研究不参与聊天的 start/done 状态机，不能结束或替换 S.stream。
    researchProgress.event(e);
    if(e.type==="research_update") return;
    if(e.type==="research_result"){
      delete S.histCache[e.conv]; idbDel("hist:"+e.conv); loadConvs();
    }
    if(e.conv!==S.conv) return;
    const deliveryKey=JSON.stringify([e.task_id,e.turn_id ?? e.id ?? e.text]);
    if(S.histLoading===e.conv){
      S.researchPending=S.researchPending||{};
      S.researchPending[deliveryKey]=e;
      return;
    }
    if(e.turn_id!=null && $("#wrap").querySelector('[data-tid="'+e.turn_id+'"]')) return;
    const previous=Array.from($("#wrap").querySelectorAll("[data-research-id]"))
      .find(node=>node.dataset.researchDelivery===deliveryKey);
    if(previous) return;
    const bubble=addBubble("ai", e.text, null, null, true);
    const row=bubble.closest(".row");
    row.dataset.researchId=e.task_id;
    row.dataset.researchDelivery=deliveryKey;
    if(e.turn_id!=null) row.dataset.tid=String(e.turn_id);
    return;
  }
  if(e.type==="usage"){ updateUsageMeta(e); return; }
  if(e.type==="done" && "ctx_tokens" in e) updateUsageMeta(e);
  if(e.type==="sidebar_refresh"){
    // 已知行的 start 已更新忙闲；这里只校准刚创建或由归档恢复的行。
    const row=sidebarListRow(e.conv);
    if(!row || row.draft || row.archived) refreshEventSidebar(e);
    return;
  }
  if(e.type==="sync"){
    loadConvs();
    if(e.history_changed){
      if(e.conv===S.conv && S.histLoading===e.conv){
        (S.historyRefreshPending||(S.historyRefreshPending={}))[e.conv]=true;
      }else if(e.conv===S.conv){
        reloadHistory();  // 有正在回复的轮次时，由 done 后补拉，不覆盖流式气泡。
      }else{
        delete S.histCache[e.conv]; idbDel("hist:"+e.conv);
      }
    }else if(e.conv===S.conv) reloadHistory(true);
    return;
  }
  if(e.type==="message" && e.preserve_reply){
    if(e.conv===S.conv){
      if(S.histLoading!==e.conv) addBubble("ai", e.text, undefined, undefined, true);
      (S.historyRefreshPending||={})[e.conv]=true;
      if(!S.live[e.conv]) flushHistoryRefresh(e.conv);
    }else{
      delete S.histCache[e.conv]; idbDel("hist:"+e.conv);
    }
    return; // 普通命令气泡；不结束回复、不收起审批。
  }
  // send_image 工具中途发的图(mid_turn):这一轮还没结束,后面还会有正文/工具事件。
  // 按 STREAMY 事件一样只挂进气泡/回放缓冲,不能走下面"回合结束"那一套(未读标记/
  // 清空回放缓冲/刷新侧栏),否则会把还没说完的这一轮拦腰截断成两条气泡。
  if(e.type==="message" && e.mid_turn){
    bufPush(e.conv, e); markLive();
    // histLoading 窗口内(openConv 正在拉 /history)不直接建气泡,已缓冲,等 maybeReplayStream 统一重放
    if(e.conv===S.conv && S.histLoading!==e.conv){ applyStreamEvent(e); if(S.stream) S.stream.lastEvt=Date.now(); }
    return;
  }
  // 模型刚通过定时任务工具完成增删改时，立刻同步列表；不必等整轮回复结束。
  if(e.type==="tool_end" && e.ok && ["add_cron_job","delete_cron_job","set_cron_job_enabled","update_cron_job"].includes(e.name)){
    loadCronSidebar(true);
  }
  if(e.conv===S.conv && e.type==="tool_end" && e.ok &&
     /^(?:(?:mcp__vococo__|mcp_vococo[-_]web_))?prepare_repository$/.test(e.name)){
    refreshGitQuiet(e.conv);
  }
  // 已落库的普通回复保留旧快照供切回时先显示；命令消息可能清空历史，仍立即作废。
  if(e.type==="done" && e.turn_id!=null){
    if(e.conv===S.histLoading && S.histAbort) S.histAbort.historyChanged=true;
  }else if(e.type==="done" || e.type==="message"){
    delete S.histCache[e.conv]; idbDel("hist:"+e.conv);
  }
  // 维护每会话"进行中"缓冲:无论前台/后台都记录,切回该会话时可完整重建流式气泡
  if(STREAMY.indexOf(e.type)>=0){ bufPush(e.conv, e); markLive();
    if(e.type==="start" && !("elapsed" in e)){
      const row=sidebarListRow(e.conv);
      if(!row || row.archived) refreshEventSidebar(e);
    }
  }
  const refreshOutbox=e.type==="done" && S.live[e.conv]?.some(frame=>
    frame.from_outbox && (frame.refresh_media || S.histLoading===e.conv));
  if(e.type==="done"||e.type==="message"){
    // 未读标记要在 delete S.live 触发的这次重绘【之前】就位,否则会先渲一帧"没有点"
    // 再渲一帧"灰点冒出来",看着像跳动;这里把橙点摘掉和灰点挂上做成同一次渲染。
    const cronJobId=e.job_id || findConv(e.conv)?.job_id;
    // 定时总览保留上一条 S.conv，但没有显示它的消息，不能自动标为已读。
    if(e.conv===S.conv && (S.surface==="chat" || !cronJobId) && !S.pendingScriptResults?.[e.conv]){
      setSidebarReview(e.conv,false);
      delete S.live[e.conv]; delete S.streamSnap[e.conv]; markLive();
      // 这一轮可能改了代码:顶栏 Git 状态原先只在切会话时拉一次,任务跑完不会自动
      // 更新,顶栏就会一直停留在"工作区干净"——这里补一次悄悄刷新(不重置按钮/不关弹层)
      if(e.type==="done" && typeof refreshGitQuiet==="function") refreshGitQuiet(e.conv);
      // 后端不知道"用户正盯着这个会话看",完成时统一先标为未读;这里既然正在看,
      // 主动清一次服务端标记再拉 loadConvs——顺序不能反,否则 loadConvs 抢先拉到
      // 服务端还没清的"未读",又把本地清零覆盖回去。
      api("/conv/read",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv:e.conv})})
        .catch(()=>{}).then(()=>refreshEventSidebar(e));
    } else {
      setSidebarReview(e.conv,true);
      delete S.live[e.conv]; delete S.streamSnap[e.conv]; markLive();
      // 后台任务行来自 /voice/sidebar(非 /conversations),done 后刷新 task_status
      refreshEventSidebar(e);
    }
    // 脚本只推送结果时没有 start，实时运行状态没变也要更新角标。
    if(cronJobId) scheduleConvsRender();
  }

  if(e.conv!==S.conv){ // 别的会话在后台的事件 → 不打断当前视图(已缓冲,圆点已更新)
    if(e.type==="choice"){
      S.pendingChoice[e.conv]=e;
      if(e.chat_mode) window.refreshChatHistoryBadges?.();
      else openChoiceModal(e.conv, e);
      return;
    }
    // 该会话这一轮结束了 → 之前暂存的审批已作废,清掉
    if(e.type==="done"||e.type==="message"){ delete S.pendingChoice[e.conv]; }
    return;
  }
  // 当前会话本轮结束 → 清掉可能残留的暂存审批
  if(e.type==="done"||e.type==="message") delete S.pendingChoice[e.conv];
  if(e.type==="done" && deferCallTerminal(e)) return;
  if(STREAMY.indexOf(e.type)>=0){
    // histLoading 窗口内:上面已 bufPush 缓冲过,这里不直接建气泡——避免跟 openConv 里
    // /history 铺出来的草稿气泡各建一个,等 maybeReplayStream 统一从缓冲重放一次收尾。
    if(S.histLoading!==e.conv){ applyStreamEvent(e); if(S.stream) S.stream.lastEvt=Date.now(); }
    return;
  }
  switch(e.type){
    case "done": {
      // /history 可能比 SSE 的完成帧先到；也可能重复收到同一 done，不能再造一个回合。
      const completed=e.turn_id==null?null:[...$("#wrap").querySelectorAll('.turn-block[data-pending="false"],.row.ai[data-tid]')]
        .find(n=>n.dataset.tid===String(e.turn_id));
      const errBubble=completed?(completed.querySelector('.row.ai .bubble')||completed.querySelector('.bubble')):S.stream?.bubble;
      if(completed){
        // 迟到的任意媒体帧也可能重新建了流式气泡；历史已完成时整颗丢弃，不能只去重 HTML。
        discardStream();
        appendHtmlPreviews(errBubble,e.html_previews);
        appendArtifacts(errBubble,e.artifacts);
      }else{
        if(!S.stream && (e.html_previews?.length || e.artifacts?.length)) ensureStream();
        finalizeStream(e.text, undefined, e.turn_id, undefined, e.html_previews, e.artifacts, e.can_regenerate);
      }
      if(e.is_error){
        if(errBubble) errBubble.classList.add("err");
        // 有 api_error_status(429/529/5xx等)= 后端已确认是模型服务商那边的错,
        // 直接按状态码分类;没有才退回关键词猜测(网络/进程异常等)
        const st=e.api_error_status;
        const up=e.error_upstream||"Claude 官方服务";
        if(st===429) setRateStatus("warn", "最近遇到限额/过载", e.error);
        else if(st===529) setRateStatus("warn", `${up}过载`, e.error);
        else if(st) setRateStatus("err", `${up}出错(${st})`, e.error);
        else {
          const el=(e.error||"").toLowerCase();
          if(/rate|429|quota|limit|overloaded/i.test(el)) setRateStatus("warn", "最近遇到限额/过载", e.error);
          else setRateStatus("err", "", e.error);
        }
      }else{ setRateStatus("ok","",""); }
      setMeta(e);
      if(refreshOutbox && S.histLoading===e.conv) (S.historyRefreshPending||={})[e.conv]=true;
      else flushHistoryRefresh(e.conv, isTaskConv(e.conv) || refreshOutbox);
      break; }
    case "message": // 命令回复 / 报错 / cron 推送(AI 主动发图走 mid_turn 分支,不会到这里)
      if(S.stream && !streamText(S.stream)){ finalizeStream(e.text, e.images, undefined, e.videos); }
      else { S.stream=null; addBubble("ai", e.text, e.images, null, true, e.videos); }
      // 后端推送的报错也更新侧栏状态
      if(e.text&&e.text.includes("⚠️")){
        const el2=e.text.toLowerCase();
        if(/rate|429|quota|limit|overloaded/i.test(el2)) setRateStatus("warn", "最近遇到限额/过载", e.text);
        else setRateStatus("err", "", e.text);
      }
      flushHistoryRefresh(e.conv); break;
    case "choice":
      if(e.chat_mode || e.publish_approval) S.pendingChoice[e.conv]=e;
      else delete S.pendingChoice[e.conv];
      if(S.histLoading!==e.conv || !e.chat_mode) renderChoice(e);
      window.refreshChatHistoryBadges?.();
      break;
  }
}
// 创建一个"已执行 N 条命令"可展开折叠组,内放 toolCards
function makeToolGroup(cards, count){
  const grp=el("div","tgroup");
  const head=el("div","tg-head");
  const chev=el("span","chev");
  const label=el("span","tg-label");
  label.textContent="已执行 "+(count||cards.length)+" 条命令";
  head.append(chev, label);
  const body=el("div","tg-body collapsed");
  for(const c of cards) body.append(c);
  grp.append(head, body);
  head.onclick=()=>{ const c=body.classList.toggle("collapsed"); chev.classList.toggle("down", !c); };
  grp._head=head; grp._body=body; grp._label=label; grp._chev=chev;
  return grp;
}
// 把已完成的指令卡片折叠进"已执行 N 条命令"可展开组
function foldToGroup(s, card){
  let grp = s.tgroup;
  if(!grp){
    // 记下卡在 flow 里的位置再移动,保证折叠组替换原位而非扔到末尾
    const anchor = card ? card.nextSibling : null;
    grp = makeToolGroup([], 0);
    s.tgroup = grp;
    if(card){
      card.classList.remove("tc-active");
      grp._body.append(card);
      s.toolCount = 1;
      grp._label.textContent = "已执行 1 条命令";
      if(!grp.parentNode){
        if(anchor && anchor.parentNode === s.flow){
          s.flow.insertBefore(grp, anchor);
        } else {
          s.flow.append(grp);
        }
      }
    }
  } else if(card){
    card.classList.remove("tc-active");
    grp._body.append(card);
    s.toolCount = (s.toolCount || 0) + 1;
    grp._label.textContent = "已执行 " + s.toolCount + " 条命令";
  }
}
// 有真实进展的帧(模型出了思考/正文,或工具动了)。它们同时干两件事:
// ①记下服务端编号 —— 重放(切回会话/断线补发)时帧序会被 bufPush 的同型原位替换打乱,
//   一条比重试帧更新的内容帧可能排在它后面被先应用;靠编号大小认出过期重试帧(见下);
// ②清掉重试状态 —— 有内容产出就说明那次重试已经过去了,状态行回归常规文案。
const CONTENT_EVENTS = new Set(["thinking","text","tool_start","tool_input","tool_end","checklist","message","compact"]);
function noteContent(s, e){
  if(e.id) s.lastContentSeq=e.id;
  clearUpstreamRetry(s);
}
// 把单个流式事件落到 DOM(供前台实时渲染 + 切回会话时按缓冲重放两用)
function applyStreamEvent(e){
  if(S.stream && e.id && CONTENT_EVENTS.has(e.type)) noteContent(S.stream, e);
  switch(e.type){
    case "user": {
      if(!e.from_outbox && S.localSent[e.conv]){ delete S.localSent[e.conv]; break; }
      if(!e.from_outbox && !S.stream) break;
      const known=e.turn_id!=null && [...$("#wrap").querySelectorAll('.row.me[data-tid],.turn-block[data-tid]')]
        .some(row=>row.dataset.tid===String(e.turn_id));
      const localRow=e.from_outbox ? takeOutgoing(e,!known) : null;
      if(known) break;
      // 大附件只广播文件名。已有本地气泡时先保留原播放器，权威历史之后补齐。
      const names=(e.attachment_names||[]).length ? "\n\n📎 "+e.attachment_names.join("、") : "";
      const vids=(e.video_names||[]).length ? "\n\n🎬 "+e.video_names.join("、") : "";
      const row=localRow || addBubble("me",e.text+names+vids,e.images,null,true).closest(".row");
      if(e.from_outbox){
        if(e.turn_id!=null) row.dataset.tid=String(e.turn_id);
        const stream=ensureStream(); stream.userRow=row;
        // 快照已恢复 AI 气泡时，仍把补上的用户气泡放在这轮回复前。
        stream.row.before(row);
      }
      break;
    }
    case "start":
      if(S.audioLoading){ S.audioLoading.remove(); S.audioLoading=null; }
      if(S.stream) S.stream.audioPending = false;  // 转写完成,状态行恢复正常文案
      ensureStream(e._t0); renderStatus(); break;
    case "thinking": { const s=ensureStream(); s.thinktog.style.display="flex"; s.think.textContent=e.text; renderStatus(); break; }
    case "text": { const s=ensureStream(); const d=segDiv(s, e.seg); d.dataset.raw=e.text; renderSeg(d); syncDraftTail(s); if(s.activeCard){ foldToGroup(s, s.activeCard); s.activeCard=null; s.tgroup=null; s.toolCount=0; } renderStatus(); break; }
    case "tool_start": { const s=ensureStream();
      // 工具事件同步显示，正文却按帧合并；切段时先补齐尾字，不能让工具越过尚未绘制的正文。
      if(!e.parent && !userSelecting()){
        for(const d of Object.values(s.segs)){
          if(!dirtySegs.delete(d)) continue;
          renderPreviewMarkdown(d,d.dataset.raw);
        }
      }
      if(e.parent){ subUpsert(s, e.parent, {name:e.name, id:e.tool_id, done:false, ok:true}); }
      else s.tools.push({name:e.name, id:e.tool_id, done:false, ok:true, subN:0});
      renderStatus(); break; }
    case "tool_input": { const s=ensureStream();
      if(e.parent) break;   // 子代理内部工具的入参不展大卡片(动态在子代理卡里),避免刷屏
      const card=renderToolCard(e.name, e.input||{});
      if(card){
        if(e.tool_id) s.cards[e.tool_id]=card;
        // 上一条活跃指令折叠进组,新指令置为活跃(呼吸灯)
        if(s.activeCard && s.activeCard!==card){ foldToGroup(s, s.activeCard); }
        s.activeCard=card; card.classList.add("tc-active");
        s.flow.append(card); scrollDown();
        // 子代理卡片刚建好:若它的内部工具事件已先到(存在 s.subs),补渲染一次动态区
        if(card._sub && e.tool_id && s.subs[e.tool_id]) renderSub(s, e.tool_id);
      } break; }
    case "tool_end": { const s=ensureStream();
      if(e.parent){ subUpsert(s, e.parent, {name:e.name, id:e.tool_id, done:true, ok:e.ok}); renderStatus(); break; }
      // 优先按 tool_id 配对(并行同名工具不会错标),回退按名字
      const it=(e.tool_id&&s.tools.find(x=>x.id===e.tool_id&&!x.done))
        ||s.tools.find(x=>x.name===e.name&&!x.done)||s.tools[s.tools.length-1];
      if(it){it.done=true;it.ok=e.ok;}
      attachResult(s, e);
      // 呼吸灯不因工具结束而停——持续到下条指令或正文出现才移除
      renderStatus(); break; }
    case "checklist": { const s=ensureStream(); upsertChecklist(s,e.items||[]); scrollDown(); break; }
    case "compact": { const s=ensureStream();
      const d=el("div","compactline"); d.textContent=e.trigger==="manual"?"已手动压缩上下文,对话继续":"上下文已自动压缩,对话继续";
      s.flow.append(d); scrollDown(); break; }
    case "upstream_retry": { const s=ensureStream();
      // 上游报错、CLI 正在退避重试:只换状态行文案(见 retryLabel),不进 flow——
      // 它是瞬时状态不是对话内容,重试成功后会被下一条正文/工具事件清掉。
      // 重放路径要防过期帧:bufPush 对 thinking/text 是原位替换,数组顺序不等于时间顺序,
      // 一条比重试更新的内容帧可能排在它后面 —— 那说明这次重试早就过去了,不能把状态行
      // 改回「重试中」(编号兜住,见 noteContent)。
      if(e.id && s.lastContentSeq && e.id < s.lastContentSeq) break;
      s.retry={status:e.status||0, attempt:e.attempt||0, max:e.max_retries||0,
               delay:e.delay_ms||0, at:Date.now()};
      renderStatus(); break; }
    case "message": { // mid_turn 图片/视频消息(send_image / send_video),本轮回复过程中途出现
      const s=ensureStream();
      if(e.text){ const d=el("div","seg"); d.innerHTML=chatMdToHtml(e.text); s.flow.append(d); }
      appendImgs(s.flow, e.images);
      appendVids(s.flow, e.videos);
      appendHtmlPreviews(s.flow, e.html_previews);
      appendArtifacts(s.flow, e.artifacts);
      renderStatus(); scrollDown(); break; }
  }
}
// 切回某会话:若它有进行中的缓冲,重建流式气泡。命中快照(离开前摘下的 DOM)就直接接回来,
// 只补上离开期间新增的那几条事件;没有快照(如页面刚刷新)才从头重放整段缓冲。
function maybeReplayStream(conv){
  if(S.conv!==conv) return;
  const buf=S.live[conv]; if(!buf||!buf.length) return;
  // renderTurns 可能已用 draft 渲染了部分内容;不管接下来走哪条重建路径,都先清掉,
  // 避免出现两个 AI 气泡(草稿+流式)。restore-from-snap 分支下面是直接 append 现成的
  // S.stream.row、不经过 ensureStream(),所以这里仍需单独摘一次。
  removeStalePendingBubble();
  const snap=S.streamSnap[conv];
  delete S.streamSnap[conv];
  if(snap && snap.asOf<=buf.length){
    S.stream=snap.state;
    if(S.stream.checklistItems) upsertChecklist(S.stream,S.stream.checklistItems);
    // 离开期间若对旧槽位(thinking / 同一段 text)做了原位替换,它不在下面的增量里,
    // 但编号更大 —— 先把水位垫到整段缓冲里最新的内容帧,重试帧的过期判定才准。
    for(let i=0;i<buf.length;i++){
      const e=buf[i];
      if(e.id && CONTENT_EVENTS.has(e.type)) S.stream.lastContentSeq=Math.max(S.stream.lastContentSeq||0, e.id);
    }
    $("#wrap").append(S.stream.row);
    resumeStreamTimer(S.stream);
    // text/thinking 在缓冲中原位替换，长度水位看不到这些更新；只同步正文，不重放工具副作用。
    for(const e of buf.slice(0,snap.asOf)){
      if(e.type==="text"){
        const d=segDiv(S.stream,e.seg); d.dataset.raw=e.text; renderSeg(d);
      }else if(e.type==="thinking") S.stream.think.textContent=e.text;
    }
    syncDraftTail(S.stream);
    for(let i=snap.asOf;i<buf.length;i++){         // 只补离开期间新增的事件,已建好的工具卡不重建
      const e=buf[i]; if(e.type==="user" && !e.from_outbox) continue;
      applyStreamEvent(e);
    }
    scrollDown();  // 仍在看底部才跟随；别把已向上翻历史的用户拉回去。
  }else{
    S.stream=null;
    for(const e of buf){
      if(e.type==="user" && !e.from_outbox) continue;  // 持久队列有 turn_id，可安全补画缺失气泡
      applyStreamEvent(e);
    }
  }
  if(S.stream) S.stream.lastEvt=Date.now();  // 按当前时刻起算卡住检测,不用缓冲里事件的旧时间
}
// 提示音:Web Audio 现生成两声轻响,不依赖外部音频文件;页面从没交互过(无 AudioContext
// 授权)时 resume 会静默失败,吞掉即可——反正这类场景系统推送那条通知本身也会响。
function playChime(){
  try{
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if(!Ctx) return;
    const ctx = new Ctx();
    const beep = (t, freq) => {
      const osc = ctx.createOscillator(), gain = ctx.createGain();
      osc.type = "sine"; osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, t);
      gain.gain.exponentialRampToValueAtTime(0.18, t + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, t + 0.22);
      osc.connect(gain); gain.connect(ctx.destination);
      osc.start(t); osc.stop(t + 0.24);
    };
    const t0 = ctx.currentTime;
    beep(t0, 880); beep(t0 + 0.14, 1175);
    setTimeout(()=>ctx.close(), 500);
  }catch(e){}
}
// 按审批编号同步,不能按会话关闭:同一会话可能已经弹出了下一条审批。
const _settledChoices = new Set();
function choiceId(e){
  if(e.clarify_id) return e.clarify_id;
  const cmd=(e.options || []).find(([cmd])=>/^\/clarify\s+/.test(cmd));
  return cmd ? cmd[0].split(/\s+/)[1] : "";
}
function settleChoice(id){
  _settledChoices.add(id);
  for(const [conv,e] of Object.entries(S.pendingChoice)){
    if(choiceId(e)===id) delete S.pendingChoice[conv];
  }
  window.refreshChatHistoryBadges?.();
  const modal=$("#choiceModal");
  if(modal && modal.dataset.clarifyId===id) modal.hidden=true;
  const roots=[document, ...Object.values(S.streamSnap||{}).map(snap=>snap.state.row)];
  for(const root of roots){
    root.querySelectorAll(".choice[data-clarify-id]").forEach(box=>{
      if(box.dataset.clarifyId===id) box.querySelectorAll("button").forEach(btn=>btn.disabled=true);
    });
  }
}
// 跨会话审批/确认:弹出全屏 modal,显示会话标题、问题内容和可点选项
function openChoiceModal(conv, e){
  if(_settledChoices.has(choiceId(e))) return;
  // 工作台独立窗口只处理任务,不能被其他会话的确认选项盖住。
  if(S.standaloneWorkbench) return;
  const modal=$("#choiceModal"); if(!modal) return;
  modal.dataset.clarifyId=choiceId(e);
  modal.dataset.conv=conv;
  const titleEl=$("#choiceModalTitle"); const promptEl=$("#choiceModalPrompt"); const optsEl=$("#choiceModalOpts");
  const cachedTitle = S.convs.find(x=>x.conv===conv)?.title;
  titleEl.textContent = (cachedTitle!=="新对话" && cachedTitle) || e.title || (conv==="main" ? "主会话" : "新对话");
  promptEl.innerHTML = mdToHtml(e.prompt || "");
  optsEl.innerHTML = "";
  playChime();
  const btns=[];
  (e.options || []).forEach(([cmd,label],i)=>{
    const btn=el("button");
    btn.innerHTML = '<span class="arw">❯</span> <span class="num">'+(i+1)+".</span> <span class=\"lbl\">"+esc(label)+"</span>";
    btn.onclick=()=>{
      btns.forEach(b=>{ b.disabled=true; if(b!==btn) b.classList.add("dimmed"); });
      btn.classList.add("selected");
      sendCmd(cmd, conv);
      modal.hidden=true;
      // 用户已响应,切回该会话时不再补出旧审批
      delete S.pendingChoice[conv];
    };
    optsEl.append(btn); btns.push(btn);
  });
  // 自由回答类提问没有选项:给个入口跳进会话里用输入框回答,否则弹窗无事可做
  if(!btns.length){
    const go=el("button");
    go.innerHTML='<span class="arw">❯</span> <span class="lbl">去会话里回答</span>';
    go.onclick=()=>{ modal.hidden=true; openConv(conv); };
    optsEl.append(go);
  }
  // 关闭只收起弹窗,不清 pendingChoice:切回该会话时仍会内联补出
  const close=()=>{ modal.hidden=true; };
  $("#choiceModalClose").onclick=close;
  modal.onclick=ev=>{ if(ev.target===modal) close(); };
  modal.hidden=false;
}
document.addEventListener("keydown", ev=>{
  const m=$("#choiceModal");
  if(ev.key==="Escape" && m && !m.hidden) m.hidden=true;
});
function renderChoice(e){
  const id=choiceId(e), conv=e.conv;
  if(_settledChoices.has(id)) return;
  if(id && Array.from($("#wrap").querySelectorAll(".choice[data-clarify-id]")).some(box=>box.dataset.clarifyId===id)) return;
  const box=el("div","choice");
  box.dataset.clarifyId=id;
  const opts=el("div","opts"); box.append(opts);
  const btns=[];
  e.options.forEach(([cmd,label],i)=>{
    const btn=el("button");
    const arw=el("span","arw"); arw.textContent="❯";
    const num=el("span","num"); num.textContent=(i+1)+".";
    const lbl=el("span","lbl"); lbl.textContent=label;
    btn.append(arw,num,lbl);
    btn.onclick=async ()=>{
      btns.forEach(b=>{ b.disabled=true; if(b!==btn) b.classList.add("dimmed"); });
      btn.classList.add("selected");
      if(await sendCmd(cmd, conv) && e.chat_mode && cmd.endsWith(" other")){
        e.awaitingText=true;
        if(S.conv===conv) $("#ta").focus();
      }
    };
    opts.append(btn); btns.push(btn);
  });
  if(S.stream){
    // 回合进行中(审批闸/追问):嵌进当前流式气泡的过程区,绝不能删掉正在渲染的工具卡
    const card=el("div","toolcard");
    const head=el("div","tc-head tc-warn"); head.innerHTML=ic("lock")+" 需要你的确认";
    const bodyw=el("div","tc-body");
    const p=el("div"); p.innerHTML=mdToHtml(e.prompt);
    bodyw.append(p, box);
    card.append(head, bodyw);
    S.stream.flow.append(card); scrollDown();
    return;
  }
  // 无进行中的回合(如 /model 选择):独立气泡
  const b=addBubble("ai", e.prompt);
  b.append(box); scrollDown();
}
