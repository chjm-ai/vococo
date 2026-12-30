"use strict";
// 2026-08-14 从 index.html 拆出(前端模块化):发送 / 待发送队列 / 草稿 / 图片·音频·文件附件 / 大图查看器 / 语音输入。
// 与内联脚本同属全局作用域(无构建步骤),加载顺序见 index.html。

// ── 会话级待发送附件 ─────────────────────────────────────────────────────
// 图片 base64 和已上传附件都可能很大，不能放 localStorage；仅在当前页面内按会话保存。
function saveComposerAttachments(conv=S.conv){
  if(!conv) return;
  if(S.images.length || S.audios.length || S.files.length || S.libraryRefs.length){
    S.composerAttachments[conv]={images:S.images,audios:S.audios,files:S.files,libraryRefs:S.libraryRefs};
  }else delete S.composerAttachments[conv];
}
function restoreComposerAttachments(conv){
  const attachments=S.composerAttachments[conv]||{};
  S.images=attachments.images||[];
  S.audios=attachments.audios||[];
  S.files=attachments.files||[];
  S.libraryRefs=attachments.libraryRefs||[];
  renderThumbs();
}
function clearComposerAttachments(conv=S.conv){
  if(conv) delete S.composerAttachments[conv];
  if(conv===S.conv){ S.images=[]; S.audios=[]; S.files=[]; S.libraryRefs=[]; }
}
function clearComposerVisible(){
  S.images=[]; S.audios=[]; S.files=[]; S.libraryRefs=[];
  renderThumbs();
  $("#ta").value=""; autoGrow();
}
// 会话切换不只要保存附件,还要把当前输入框显式落成草稿。输入事件通常会
// 自动保存,但上传/切视图等异步链路不能依赖它刚好已经触发。
function saveComposerState(conv=S.conv){
  if(!conv) return;
  saveDraft(conv);
  saveComposerAttachments(conv);
}
function restoreComposerState(conv){
  restoreDraft(conv);
  restoreComposerAttachments(conv);
}

// ── 发送 ────────────────────────────────────────────────────────────────
function postComposerTurn(payload, retryChat=false){
  const headers={"Content-Type":"application/json"};
  if(retryChat) headers["X-Vococo-Chat-Retry"]="1";
  return api(payload.persist_queue ? "/outbox/send" : "/send",{
    method:"POST",headers,body:JSON.stringify(payload)
  });
}
function showSidebarSendFeedback(conv, agentId, requestId, text){
  // 与后端 is_command 口径一致：/Users/... 等路径开头仍是普通消息。
  if(/^\/[^/\s]*(?:\s|$)/.test((text||"").trim()) || isChatConversation(findConv(conv)||{})) return;
  beginSidebarSend(conv,agentId,requestId);
}
// /send 已入队但 HTTP 回执在代理/网络层丢失时，服务端会先广播带同一 id 的 user SSE
// 事件。该事件是唯一可靠的"已接收"凭据，不能用同会话的任意 start/user 事件猜测。
function newClientRequestId(){
  if(globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID();
  return Date.now().toString(36)+"-"+Math.random().toString(36).slice(2);
}
function acknowledgeSend(clientRequestId){
  if(!clientRequestId || !(clientRequestId in S.sendAcks)) return;
  const ack=S.sendAcks[clientRequestId];
  if(typeof ack==="function") ack();
  else S.sendAcks[clientRequestId]=true;
}
function waitForSendAck(clientRequestId, timeout=4000){
  if(S.sendAcks[clientRequestId]===true){
    delete S.sendAcks[clientRequestId];
    return Promise.resolve(true);
  }
  return new Promise(resolve=>{
    const timer=setTimeout(()=>{
      if(S.sendAcks[clientRequestId]===finish) delete S.sendAcks[clientRequestId];
      resolve(false);
    },timeout);
    const finish=()=>{
      clearTimeout(timer);
      delete S.sendAcks[clientRequestId];
      resolve(true);
    };
    S.sendAcks[clientRequestId]=finish;
  });
}
function agyModelMarker(model){ return /^agy-(trial|native):/.test(model) ? model : ""; }
function modelRequestSnapshot(){
  const model=curModel();
  return model ? {expected_model:model, engine_segment:S.models.engine_segment ?? null} : {};
}
const localOutgoing=new Map(); // 请求编号 → 尚未与服务端队列或历史对上的发送快照。
const attachmentKeys=["images","audios","files","libraryRefs"];
function warnUnconfirmedSend(event){
  event.preventDefault(); event.returnValue=true;
}
function syncOutgoingUnload(){
  // 未持久化的附件只在当前页，避免用户刷新时无提示地丢掉本地快照。
  if([...localOutgoing.values()].some(item=>item.state!=="accepted")) window.addEventListener("beforeunload",warnUnconfirmedSend);
  else window.removeEventListener("beforeunload",warnUnconfirmedSend);
}
function outgoingMedia(snapshot){
  return [...snapshot.images,...snapshot.audios,...snapshot.files];
}
function outgoingBusy(conv){
  return !!(S.stream || S.live[conv] || S.recoveredLive?.has(conv) || S.pending[conv]?.length ||
    [...localOutgoing.values()].some(item=>item.conv===conv && item.state==="accepted" && !item.remote));
}
function outgoingLabel(item){
  if(item.state==="failed" || item.state==="uncertain") return item.error;
  return item.state==="uploading" ? "正在准备附件…" : "正在发送…";
}
function editOutgoing(item){
  if(S.conv!==item.conv || item.state!=="failed") return;
  const ta=$("#ta");
  // 不吞掉用户在等待期间写好的下一条草稿。
  ta.value=[item.snapshot.text,ta.value].filter(Boolean).join("\n");
  for(const key of attachmentKeys) S[key]=[...new Set([...item.snapshot[key],...S[key]])];
  forgetOutgoing(item); saveComposerState(); renderThumbs(); autoGrow(); ta.focus();
}
function outgoingActions(item, box, button){
  if(item.state!=="failed" && item.state!=="uncertain") return;
  const retry=()=>send(item.snapshot.text,item.display,{...item.opts,outgoing:item});
  box.append(button(item.state==="uncertain" ? "核对并重试" : "重试",retry));
  if(item.state==="failed") box.append(button("编辑",()=>editOutgoing(item)));
}
function renderOutgoing(conv=S.conv){
  if(conv!==S.conv) return;
  const wrap=$("#wrap");
  for(const item of localOutgoing.values()){
    if(item.conv!==conv || item.queued || item.remote) continue;
    if(item.row?.parentNode!==wrap){
      const {row,b}=buildOutgoingBubble(item);
      item.row=row; item.status=el("div","outgoing-status");
      b.append(item.status); wrap.append(row);
    }
    const label=outgoingLabel(item);
    if(item.status.dataset.label===label && item.status.dataset.state===item.state) continue;
    item.status.dataset.label=label; item.status.dataset.state=item.state;
    const note=el("span"); note.setAttribute("role","status"); note.textContent=label;
    item.status.replaceChildren(note);
    outgoingActions(item,item.status,(text,click)=>{
      const btn=el("button","bact"); btn.type="button"; btn.textContent=text; btn.onclick=click;
      return btn;
    });
  }
  updateEmpty();
}
function outgoingBubble({snapshot,display}){
  const images=snapshot.images.map(x=>x.url).filter(Boolean), audios=snapshot.audios;
  const videos=snapshot.files.filter(x=>x.kind==="video").map(x=>({...x,media_type:x.mediaType}));
  const files=snapshot.files.filter(x=>x.kind!=="video").map(x=>x.filename);
  const refs=snapshot.libraryRefs.map(x=>x.title||x.id);
  const text=[display??snapshot.text, files.length && "📎 "+files.join("、"),
    refs.length && "作品引用："+refs.join("、")].filter(Boolean).join("\n\n");
  return {text:text||(images.length ? "(图片)" : audios.length ? "(语音/音频)" : "(视频)"),images,audios,videos};
}
function buildOutgoingBubble(item){
  const {text,images,audios,videos}=outgoingBubble(item);
  const bubble=buildBubble("me",text,images,audios,videos);
  tagConvNode(bubble.row,item.conv);
  return bubble;
}
function drawOutgoing(item){
  if(item.conv!==S.conv || !localOutgoing.has(item.id)) return;
  if(item.queued) drawPending(); else renderOutgoing(item.conv);
}
function forgetOutgoing(item, keepRow=false){
  localOutgoing.delete(item.id); clearTimeout(item.timer); syncOutgoingUnload();
  if(!keepRow) item.row?.remove();
  if(item.conv===S.conv){ drawPending(); updateEmpty(); }
}
function takeOutgoing(event, keepRow){
  const item=localOutgoing.get(event.client_request_id);
  if(!item || item.conv!==event.conv) return null;
  const existing=item.row?.parentNode===$("#wrap") ? item.row : null;
  item.status?.remove();
  if(S.pending[event.conv]) S.pending[event.conv]=S.pending[event.conv].filter(entry=>entry.id!==item.id);
  forgetOutgoing(item,keepRow && !!existing);
  return keepRow ? existing || buildOutgoingBubble(item).row : null;
}
function failOutgoing(item, error, uncertain=false){
  item.state=uncertain ? "uncertain" : "failed";
  item.error=error; drawOutgoing(item);
}
function startOutgoing(item){
  item.state=outgoingMedia(item.snapshot).some(x=>x.status==="uploading") ? "uploading" : "sending";
  localOutgoing.set(item.id,item); syncOutgoingUnload();
  drawOutgoing(item);
  if(!item.queued) scrollDown(true);
}
async function checkPreviousAttachmentSend(conv, wireConv, previous){
  S.sending[conv]=true; updateSendBtn();
  let notice="暂时无法核对上一条发送，附件和草稿已保留。";
  try{
    const data=await readOutbox(wireConv,previous.id);
    if(data.accepted || !outboxAttempt(wireConv)){
      clearOutboxAttempt(wireConv,previous.id);
      notice="上一条消息已接收。本次草稿未发出，如要另发请再点发送。";
    }else if(data.in_flight===false){
      clearOutboxAttempt(wireConv,previous.id);
      notice="未找到上一条的入队记录。本次草稿未发出，请确认后再点发送。";
    }else if(data.in_flight){
      notice="上一条消息仍在确认，本次草稿未发出。";
    }
  }catch(e){ /* 无法确认时不换请求编号重发。 */ }
  finally{ delete S.sending[conv]; }
  if(S.conv===conv){ updateSendBtn(); addBubble("ai",notice); refreshPending(wireConv); }
}
async function send(text, display, opts){
  opts=opts||{};
  const retryOutgoing=opts.outgoing;
  if(retryOutgoing && (retryOutgoing.conv!==S.conv || !localOutgoing.has(retryOutgoing.id) || S.outboxSupported===false)) return;
  closeCmdMenu();
  if(isModelSwitching() || (opts.manualText && agyCopyActive())) return;
  if(S.surface==="call" && !window.callTextCanSend()) return;
  text=(text||"").trim();
  // 重试的是原聊天消息，不是当前弹出的发布或文本审批。
  const choice=retryOutgoing ? null : S.pendingChoice[S.conv];
  const barePublish=!retryOutgoing && opts.manualText && text==="发布" && !S.images.length && !S.audios.length && !S.files.length && !S.libraryRefs.length;
  const publishReply=barePublish && (choice?.publish_approval ? choiceId(choice) : !S.stream && !choice ? "expired" : "");
  if(choice?.chat_mode && (!choice.options.length || choice.awaitingText)){
    if(text && !retryOutgoing) await sendChatChoiceText(choice, text);
    return;
  }
  if(!retryOutgoing && !text && !S.images.length && !S.audios.length && !S.files.length && !S.libraryRefs.length) return;
  // 发送目标钉死在发起时的会话/附件快照:下面等上传的 await 期间用户可能已经切走,
  // S.conv/S.images 等全局状态会变成新会话的——不钉死就会把这条消息、气泡、回执错投过去。
  let sendConv=S.conv;
  const selectedModel=opts.manualText && typeof curModel==="function" ? curModel() : "";
  const agyTrialModel=agyModelMarker(selectedModel);
  const modelRoute=opts.manualText ? modelRequestSnapshot() : {};
  const isCurrent=()=>S.conv===sendConv;
  const ownership=convOwnership(sendConv);
  const {images:sendImages,audios:sendAudios,files:sendFiles,libraryRefs:sendLibraryRefs}=retryOutgoing?.snapshot || {
    images:S.images.slice(),audios:S.audios.slice(),files:S.files.slice(),libraryRefs:S.libraryRefs.slice(),
  };
  const wantsQueue=!!retryOutgoing || (!publishReply && !/^\/[^/\s]*(?:\s|$)/.test(text));
  // 静态文件先更新、进程尚未重启时，保留旧版空闲发送，不把忙会话误当成可排队。
  if(wantsQueue && S.outboxSupported===false && (S.stream || S.live[sendConv]
      || S.recoveredLive?.has(sendConv) || S.es?.readyState!==1 || outboxAttempt(sendConv))){
    addBubble("ai","服务更新中，暂不能保存待发送消息。草稿已保留，请稍后再发。");
    return;
  }
  const durable=wantsQueue && S.outboxSupported!==false;
  if(S.sending[sendConv]) return;
  const snapshot={text, images:sendImages, audios:sendAudios, files:sendFiles, libraryRefs:sendLibraryRefs};
  const uploads=outgoingMedia(snapshot);
  const wireConv=sendConv.replace(/^local-/,"");
  const previous=durable && outboxAttempt(wireConv);
  const hasAttachments=!!(uploads.length||sendLibraryRefs.length);
  const resuming=!retryOutgoing && previous?.text===text && !localOutgoing.has(previous.id);
  if(resuming && (previous.hasAttachments || hasAttachments)){
    await checkPreviousAttachmentSend(sendConv,wireConv,previous);
    return;
  }
  _chatAnchor=null;
  if(typeof historyOutline!=="undefined") historyOutline.cancel();
  S.sending[sendConv]=true;
  S.inflightComposer[sendConv]=snapshot;
  const resumeText=resuming;
  const checking=resumeText || retryOutgoing?.state==="uncertain";
  const clientRequestId=retryOutgoing?.id || (resumeText ? previous.id : newClientRequestId());
  const outgoing=durable && (retryOutgoing || {id:clientRequestId,conv:sendConv,snapshot,display,opts,queued:outgoingBusy(sendConv)});
  if(!retryOutgoing){
    delete S.composerAttachments[sendConv];
    clearDraft(sendConv);
    clearComposerVisible();
  }
  if(outgoing){
    if(retryOutgoing || !outgoing.payload){
      for(const item of uploads) if(item.status==="error") item.retry?.();
    }
    startOutgoing(outgoing); updateSendBtn();
  }
  // 命令/审批和旧版服务端仍走原入口。
  const imgs=sendImages.map(x=>x.url);
  const auds=sendAudios.map(x=>({url:x.url, filename:x.filename, text:x.text}));
  // 视频混在 sendFiles 里(见 addVideoFile 的说明):这里拆开——普通附件只在文本里
  // 报个文件名,视频要在气泡内直接给播放器(用本地 blob URL,不必等上传完)
  const files=sendFiles.filter(x=>x.kind!=="video").map(x=>x.filename);
  const vids=sendFiles.filter(x=>x.kind==="video")
    .map(x=>({url:x.url, filename:x.filename, media_type:x.mediaType}));
  const referenceLabel=sendLibraryRefs.length ? "\n\n作品引用："+sendLibraryRefs.map(reference=>reference.title||reference.id).join("、") : "";
  const shown=((display!=null)?display:text)+referenceLabel;
  const fileLabel=files.length ? `\n\n📎 附件：${files.join("、")}` : "";
  let meRow=null;
  if(!durable && !opts.reuseBubble && isCurrent() && (shown || imgs.length || auds.length || files.length || vids.length)){
    const fallback=auds.length ? "(语音/音频)" : vids.length ? "(视频)" : files.length ? "(文件附件)" : "(图片)";
    const b=addBubble("me", (shown||fallback)+fileLabel, imgs, auds, true, vids);
    meRow=b.closest(".row");
    if(uploads.some(item=>!item.id) || auds.some(a=>!a.text)){
      S.audioLoading = el("span","aspin");
      b.append(S.audioLoading);
    }
  }
  // 图片读取和上传都属于这条消息的快照，不让后台操作把附件送到下一条。
  if(uploads.some(item=>item.status==="uploading")) await Promise.all(uploads.map(item=>item.done));
  const failedAttachment=uploads.find(item=>item.status==="error");
  if(outgoing && failedAttachment){
    delete S.sending[sendConv]; delete S.inflightComposer[sendConv];
    failOutgoing(outgoing,`附件「${failedAttachment.filename}」准备失败${failedAttachment.error ? "："+failedAttachment.error : ""}`);
    if(isCurrent()) updateSendBtn();
    return;
  }
  if(outgoing){ outgoing.state="sending"; drawOutgoing(outgoing); }
  // 旧入口保留「忽略并发送」。
  if(failedAttachment){
    if(meRow) meRow.remove();
    if(S.audioLoading) S.audioLoading=null;
    const pending=S.inflightComposer[sendConv];
    delete S.sending[sendConv]; delete S.inflightComposer[sendConv];
    if(isCurrent()) updateSendBtn();
    if(pending && !durable){
      S.composerAttachments[sendConv]={images:pending.images,audios:pending.audios,files:pending.files,libraryRefs:pending.libraryRefs};
      saveDraft(sendConv,pending.text);
      if(isCurrent()){
        S.images=pending.images; S.audios=pending.audios; S.files=pending.files; S.libraryRefs=pending.libraryRefs||[];
        renderThumbs(); $("#ta").value=pending.text; autoGrow();
      }
    }
    if(!isCurrent()) return;
    const fail=uploads.find(item=>item.status==="error");
    const b=addBubble("ai","⚠️ 附件「"+(fail?.filename||"")+"」上传失败"+(fail?.error?("："+fail.error):"")+"，可移除后重试；或忽略附件直接发送文字。");
    const skip=el("button","bact skip"); skip.textContent="忽略并发送";
    skip.onclick=()=>{
      for(const key of ["images","audios","files"]) S[key]=S[key].filter(item=>item.status!=="error");
      b.remove(); send(text,display,opts);
    };
    b.append(skip);
    return;
  }
  if(!durable && !text.startsWith("/")) S.localSent[sendConv] = true;
  let optimisticStream=null;
  if(!durable && !text.startsWith("/") && !S.stream && isCurrent()){
    optimisticStream=ensureStream();
    if(auds.some(a=>!a.text)) S.stream.audioPending = true;
    if(meRow) S.stream.userRow=meRow;
  }
  const payload=(checking && outgoing?.payload) || {
    conv:sendConv, text, ...ownership, ...modelRoute,
    ...(durable ? {persist_queue:true} : {}),
    ...(publishReply ? {publish_reply:publishReply} : {}),
    ...(agyTrialModel ? {agy_trial_model:agyTrialModel} : {}),
    images:sendImages.map(x=>({data:x.data,media_type:x.media_type})),
    audios:sendAudios.map(x=>({id:x.id})),
    files:sendFiles.filter(x=>x.kind!=="video").map(x=>({id:x.id})),
    videos:sendFiles.filter(x=>x.kind==="video").map(x=>({id:x.id})),
    library_refs:sendLibraryRefs.map(reference=>reference.id),
    client_request_id:clientRequestId,
  };
  // 新会话:发出第一条后,把本地临时会话转正。转正不能依赖当前仍停在哪个会话,
  // 否则上传期间切走再回来会把消息发到前端专用的 local- id。
  const oldConv=sendConv;
  const wasLocal=String(sendConv).startsWith("local-");
  if(wasLocal){
    sendConv=sendConv.replace(/^local-/,""); payload.conv=sendConv;
    for(const item of localOutgoing.values()) if(item.conv===oldConv) item.conv=sendConv;
    S.inflightComposer[sendConv]=S.inflightComposer[oldConv];
    delete S.inflightComposer[oldConv];
    delete S.sending[oldConv]; S.sending[sendConv]=true;
    if(S.conv===oldConv) saveComposerState(oldConv);
    saveDraft(sendConv, readDraft(oldConv)); clearDraft(oldConv);
    if(S.composerAttachments[oldConv]){
      S.composerAttachments[sendConv]=S.composerAttachments[oldConv];
      delete S.composerAttachments[oldConv];
    }
    // localSent 上面是按发起时的 local- id 打的,而回显的 "user" 事件带的是转正后的真实
    // id —— 不迁移这把钥匙就对不上,新会话第一条消息会重复冒一个气泡。
    if(S.localSent[oldConv]){ delete S.localSent[oldConv]; S.localSent[sendConv]=true; }
    navRetag(oldConv, sendConv);
    // S.convs 里那条草稿行(conv=local-xxx)原地更新成真实 id,别留一条转正前的孤儿条目——
    // 否则"新对话"复用逻辑(newChatIn)会把它当成还没发消息的草稿误重新打开
    const entry=S.convs.find(x=>x.conv===oldConv);
    if(entry){
      entry.conv=sendConv; entry.turns=1;
      if(entry.wbTaskId && typeof linkWorkbenchTaskSession==="function"){ linkWorkbenchTaskSession(entry.wbTaskId, sendConv); delete entry.wbTaskId; }
    }
    if(S.conv===oldConv){
      S.conv=sendConv; renderProjSelChip(); refreshGit(S.conv); refreshPerm(S.conv);
      // 消息区里已经贴出去的裸节点(乐观用户气泡、流式气泡)盖的还是 local- 那个戳,
      // 一并改成转正后的真实 id,否则 renderTurns 会把它们当"别的会话的残留"清掉。
      if(typeof retagConvNodes==="function") retagConvNodes(oldConv, sendConv);
    }
  }
  if(outgoing){
    outgoing.payload=payload;
    outboxAttempt(sendConv,{id:clientRequestId,text,hasAttachments});
  }
  S.sendAcks[clientRequestId]=false;
  if(!durable && !choice && !publishReply) showSidebarSendFeedback(sendConv,ownership.agent_id,clientRequestId,text);
  let sendError=null, recovered=false;
  try{
    recovered=checking && await outboxAccepted(sendConv,clientRequestId);
    const r=recovered ? null : await postComposerTurn(payload,!!retryOutgoing || resumeText);
    if(checking && r?.status===409) recovered=await outboxAccepted(sendConv,clientRequestId);
    if(r && !r.ok && !recovered){
      let data={};
      try{ data=await r.json(); }catch(e){}
      const error=new Error(data.error||(r.status===413 ? "本次上传超过单条消息的传输上限，请分批发送附件。" : "HTTP "+r.status));
      error.httpStatus=r.status; error.code=data.code;
      throw error;
    }
  }catch(err){
    sendError=err;
    // 网络断开与网关 5xx 都可能发生在服务端已入队之后；4xx 才是明确拒绝，不能误判成功。
    if(!err.httpStatus || err.httpStatus>=500){
      if(await waitForSendAck(clientRequestId) || (durable && await outboxAccepted(sendConv,clientRequestId))) sendError=null;
      else if(durable) sendError=new Error("未收到发送回执");
    }
  }
  // GET 的否定结果可能早于已收到的 SSE，不能把已经确认的消息退回失败。
  if(outgoing?.state==="accepted") sendError=null;
  if(!sendError){
    if(outgoing){
      clearOutboxAttempt(sendConv,clientRequestId);
      acceptOutgoing(outgoing);
      refreshPending(sendConv);
    }
    delete S.sendAcks[clientRequestId];
    const entry=S.convs.find(x=>x.conv===sendConv);
    if(entry){
      entry.draft=false; entry.turns=Math.max(1,entry.turns||0);
      if(entry.wbTaskId && typeof linkWorkbenchTaskSession==="function"){
        linkWorkbenchTaskSession(entry.wbTaskId, sendConv); delete entry.wbTaskId;
      }
    }
    if(isCurrent()) renderProjSelChip();
    if(wasLocal && isCurrent()) taskTree.open(sendConv);
    // 只释放已发送的快照；回执可能在后台返回，不能清除发送之后新写的草稿。
    delete S.sending[oldConv]; delete S.sending[sendConv];
    delete S.inflightComposer[oldConv]; delete S.inflightComposer[sendConv];
    if(isCurrent()) updateSendBtn();
    return;
  }
  endSidebarSend(sendConv,clientRequestId);
  delete S.sending[oldConv]; delete S.sending[sendConv];
  delete S.localSent[oldConv]; delete S.localSent[sendConv];
  delete S.sendAcks[clientRequestId];
  if(isCurrent()) updateSendBtn();
  if(outgoing){
    const uncertain=!sendError.httpStatus || sendError.code==="request_conflict";
    if(!uncertain) clearOutboxAttempt(sendConv,clientRequestId);
    if(sendError.code==="upload_expired"){
      for(const item of [...sendAudios,...sendFiles]){
        if(!item.retry) continue;
        item.id=null; item.status="error"; item.error="上传已失效";
      }
    }
    delete S.inflightComposer[oldConv]; delete S.inflightComposer[sendConv];
    if(localOutgoing.has(outgoing.id)) failOutgoing(outgoing,sendError.message,uncertain);
    if(sendError.code==="queue_full" || uncertain) refreshPending(sendConv);
    if(isCurrent() && sendError.code==="model_mismatch") loadModels();
    return;
  }
  if(meRow) meRow.remove();
  if(optimisticStream){
    if(S.conv===sendConv && S.stream===optimisticStream) discardStream();
    if(S.streamSnap[sendConv]?.state===optimisticStream) delete S.streamSnap[sendConv];
  }
  // /send 失败时不能把附件和文字一起吞掉,否则用户只能重新选择文件,且误以为已发送。
  // 当前已切到别的会话时,也要把失败态写回原会话缓存,切回后才能重试。
  const newer=isCurrent() ? S : (S.composerAttachments[sendConv]||{});
  const merge=(sent, extra)=>[...new Set([...sent,...(extra||[])])];
  const attachments={images:merge(sendImages,newer.images), audios:merge(sendAudios,newer.audios),
    files:merge(sendFiles,newer.files), libraryRefs:merge(sendLibraryRefs,newer.libraryRefs)};
  const draft=[text,isCurrent() ? $("#ta").value : readDraft(sendConv)].filter(Boolean).join("\n");
  S.composerAttachments[sendConv]=attachments;
  saveDraft(sendConv,draft);
  delete S.inflightComposer[oldConv]; delete S.inflightComposer[sendConv];
  if(S.audioLoading){ S.audioLoading.remove(); S.audioLoading=null; }  // 发送失败,停掉 loading
  if(isCurrent()){
    restoreComposerAttachments(sendConv);
    $("#ta").value=draft; autoGrow();
    if(sendError.code==="model_mismatch") loadModels();
    addBubble("ai","⚠️ 发送失败："+sendError.message+" 草稿和附件已保留。" );
  }
}
function outboxAttempt(conv, value){
  // 刷新时记住未确认的请求编号，不在浏览器里保存或重发附件。
  const key="vococo_outbox_attempt:"+conv;
  try{
    if(value===undefined) return JSON.parse(sessionStorage.getItem(key)||"null");
    if(value===null) sessionStorage.removeItem(key);
    else sessionStorage.setItem(key,JSON.stringify(value));
  }catch(e){}
  return null;
}
function clearOutboxAttempt(conv,id){
  if(outboxAttempt(conv)?.id===id) outboxAttempt(conv,null);
}
function acceptOutgoing(item){
  if(!localOutgoing.has(item.id) || item.state==="accepted") return;
  item.state="accepted"; item.payload=null; syncOutgoingUnload();
  // 空闲时给实时回显一个短窗口，不把正常发送误画成「待发送」。
  item.timer=setTimeout(()=>{
    item.graceEnded=true;
    if(item.conv===S.conv) refreshPending(item.conv);
  },1000);
  drawOutgoing(item);
}
function acceptOutgoingReceipt(conv,id){
  const item=localOutgoing.get(id);
  if(item?.conv===conv) acceptOutgoing(item);
  if(id) clearOutboxAttempt(conv,id);
}
function reconcileOutgoing(conv,items){
  const byId=new Map(items.map(item=>[item.id,item]));
  for(const item of localOutgoing.values()){
    if(item.conv!==conv) continue;
    const remote=byId.get(item.id);
    if(remote){
      acceptOutgoingReceipt(conv,item.id);
      if(item.queued || item.graceEnded || remote.status==="failed"){
        item.remote=true; item.row?.remove(); updateEmpty();
      }
    }else if(item.queued && item.state==="accepted" && item.graceEnded && S.conv===conv && S.stream){
      // 已确认且已不在服务端队列（如合入正在恢复的消息），不等流式结束才撤掉排队占位。
      endSidebarSend(conv,item.id);
      forgetOutgoing(item);
      reloadHistory();
    }else if(item.state==="accepted" && item.graceEnded && S.conv===conv && S.histLoading!==conv && !item.checkingHistory){
      // 漏掉了实时回显（例如断线）：队列已消失，先拉到权威历史再移除占位。
      item.checkingHistory=true;
      reloadHistory().then(result=>{
        item.checkingHistory=false;
        if(result && localOutgoing.get(item.id)===item) forgetOutgoing(item);
      });
    }
  }
}
// 静默发命令(如 /model 切换):不渲染用户气泡,回执由服务端 message 事件带回
async function sendCmd(cmd, conv){
  conv = conv || S.conv;
  const isCurrent = conv===S.conv;
  const payload={conv:conv, text:cmd, images:[], ...convOwnership(conv)};
  const oldConv=conv;
  const wasLocal=String(conv).startsWith("local-");
  if(wasLocal){
    conv=conv.replace("local-",""); payload.conv=conv;
    navRetag(oldConv, conv);
    if(isCurrent){ S.conv=conv; renderProjSelChip(); }
    if(isCurrent) refreshGit(S.conv);
    const entry=S.convs.find(x=>x.conv===oldConv);
    if(entry){ entry.conv=conv; entry.turns=1; }
  }
  try{
    const response=await postComposerTurn(payload);
    if(!response.ok) throw new Error((await response.json()).error||"发送失败");
    const entry=S.convs.find(x=>x.conv===conv); if(entry) entry.draft=false;
    if(isCurrent) renderProjSelChip();
    if(wasLocal && isCurrent) taskTree.open(conv);
    loadConvsSoon();
    if(wasLocal) setTimeout(loadConvs, 400);
    return true;
  }catch(err){
    if(S.conv===conv) addBubble("ai","⚠️ 发送失败:"+err.message);
    return false;
  }
}
async function sendChatChoiceText(choice, text){
  const id=choiceId(choice), conv=choice.conv;
  if(!id || choice.sending) return;
  choice.sending=true;
  try{
    if(!await sendCmd(`/clarify ${id} text ${text}`, conv)) return;
    if(S.conv===conv){
      if($("#ta").value.trim()===text){ $("#ta").value=""; clearDraft(conv); autoGrow(); }
    }else if(readDraft(conv).trim()===text) clearDraft(conv);
  }finally{ choice.sending=false; }
}
// CLI 交接只走剪贴板；不创建聊天轮次，也不清空草稿。
function agyCopyActive(){ return !!S.agyHandoff && S.agyHandoff.conv===S.conv; }
function quoteAgyArg(value){
  if(value.includes("\0")) throw new Error("指令不支持空字符");
  return "$'"+value.replace(/[\\'\u0001-\u001f\u007f-\u009f\u2028\u2029]/g, ch=>
    ch==="\\" || ch==="'" ? "\\"+ch : Array.from(new TextEncoder().encode(ch),
      byte=>"\\x"+byte.toString(16).padStart(2,"0")).join(""))+"'";
}
function agyShellCommand(workspace, text){
  if(new TextEncoder().encode(text).length>16000) throw new Error("文字太长，请缩短后再复制");
  return "cd -- "+quoteAgyArg(workspace)+' && PATH="$HOME/.local/bin:$PATH" agy --mode accept-edits --sandbox --settings ./context/cli-settings.json'+
    (text.trim() ? " --prompt-interactive="+quoteAgyArg(text) : "");
}
async function copyAgyCommand(){
  const state=S.agyHandoff, btn=$("#sendBtn");
  if(!agyCopyActive() || !state.workspace) return;
  try{
    if(S.images.length || S.audios.length || S.files.length || S.libraryRefs.length){
      throw new Error("CLI 指令只包含文字，请先移除附件");
    }
    await navigator.clipboard.writeText(agyShellCommand(state.workspace,$("#ta").value));
    if(S.agyHandoff!==state) return;
    btn.textContent="已复制";
    setTimeout(()=>{ if(S.agyHandoff===state) updateSendBtn(); },1200);
  }catch(error){
    if(S.agyHandoff===state) window.alert(error.message || "无法访问剪贴板");
  }
}
function updateSendBtn(){
  const btn=$("#sendBtn"); if(!btn) return;
  const copy=agyCopyActive(), switching=isModelSwitching(), sending=!!S.sending[S.conv];
  const feedback=[...localOutgoing.values()].some(item=>item.conv===S.conv && (item.state==="uploading" || item.state==="sending" || item.state==="accepted"));
  btn.disabled=switching || sending;
  btn.textContent=switching || (sending && !feedback) ? "…" : copy ? (S.agyHandoff.workspace ? "复制指令" : "准备中…") : "↑";
  btn.setAttribute("aria-label",copy ? "复制 Antigravity 指令" : "发送");
  btn.title=copy ? "复制后在 Mac mini 的 SSH 终端粘贴运行，命令可能留在终端历史" : "发送";
  btn.classList.toggle("copy-mode",copy);
  btn.classList.remove("stop-mode");
}
async function stopReply(){
  if(!S.stream && !S.live[S.conv]) return;
  if(S.surface==="call" && !hasStartedChatReply()) return;
  const conv=S.conv;
  // 乐观更新:任务会话先本地把任务行置「已停止」,不等后端收尾落库——
  // 收尾含最多 5 秒 CLI interrupt + 写库,SSE 终态要晚几秒才到,干等会让
  // 用户以为没停住、反复点。SSE 终态到达后差量渲染覆盖成同一结果,无跳变。
  const optimistic = markTaskStopped(conv);
  // 收尾耗时不固定，按会话拦住旧帧，直到终态或下一条用户消息，不能只等两秒。
  S.stopping = S.stopping || {};
  S.stopping[conv] = true;
  S.recoveredLive?.delete(conv);
  // 顺手清掉该会话的进行中缓冲:done 到达时本来也会清,提前清掉更稳——
  // 避免切走再切回时 maybeReplayStream 把已停止回合的旧帧重放成新的流式气泡
  // (侧栏「正在回复」橙点也随之熄灭,由 markLive 重绘)。
  delete S.live[conv]; delete S.streamSnap[conv]; markLive();
  finalizeStream(); // 立即结束前端流式气泡,保留已有部分文字
  drawPending();
  try{
    const r = await api("/abort",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({conv})});
    if(!r.ok) throw new Error("HTTP "+r.status);
    const j = await r.json();
    if(!j.stopped){
      delete S.stopping[conv];
      if(optimistic) restoreTaskStopped(conv, optimistic);  // 停失败,恢复原状态
      // 停不住 = 流的源头(轮次/任务)其实已经结束,比如 SSE 缓冲重放的历史流。
      // 明说一句,免得用户以为按钮没反应、反复点。
      if(S.conv===conv) addBubble("ai", S.surface==="call" ? "回复尚未开始或已结束，未停止任何回复。" : "已停止(当前没有正在运行的回复或任务)");
    }
  }catch(e){
    delete S.stopping[conv];
    if(optimistic) restoreTaskStopped(conv, optimistic);
    if(S.conv===conv){ drawPending(); addBubble("ai", "⚠️ 停止请求失败，请重试"); reloadHistory(true); }
  }
}
// 乐观停止:任务会话(task:<id>)点停止,本地先把任务行置「已取消」给即时反馈。
// 返回原状态供停失败时恢复;非任务会话/任务已终态返回 null。
function markTaskStopped(conv){
  const c=findConv(conv);
  const t = barTasks.get(c && c.task_id) || [...barTasks.values()].find(x=>x.session_key===conv);
  if(!t || (t.status !== "queued" && t.status !== "running")) return null;
  const prev = {status: t.status, progress_note: t.progress_note};
  t.status = "cancelled"; t.progress_note = "已停止";
  renderTaskBar();
  return prev;
}
function restoreTaskStopped(conv, prev){
  const c=findConv(conv);
  const t = barTasks.get(c && c.task_id) || [...barTasks.values()].find(x=>x.session_key===conv);
  if(!t) return;
  t.status = prev.status; t.progress_note = prev.progress_note;
  renderTaskBar();
}
// ── 待发送队列 ────────────────────────────────────────────────────────────
const pendingReads=new Map(), pendingActions=new Set();
async function readOutbox(conv, requestId=""){
  const params=new URLSearchParams({conv});
  if(requestId) params.set("request_id",requestId);
  const r=await api("/outbox?"+params);
  if(!r.ok) throw new Error("无法读取待发送消息");
  return r.json();
}
async function outboxAccepted(conv,requestId){
  try{ return (await readOutbox(conv,requestId)).accepted; }catch(e){ return false; }
}
async function refreshPending(conv=S.conv){
  if(!conv || conv.startsWith("local-") || conv!==S.conv || S.outboxSupported===false) return;
  const marker={}; pendingReads.set(conv,marker);
  try{
    const attempt=!S.sending[conv] && outboxAttempt(conv);
    const data=await readOutbox(conv,attempt?.id);
    if(pendingReads.get(conv)!==marker) return;
    if(attempt && data.accepted && localOutgoing.has(attempt.id)) acceptOutgoingReceipt(conv,attempt.id);
    if(data.items.length) S.pending[conv]=data.items;
    else delete S.pending[conv];
    reconcileOutgoing(conv,data.items);
    if(S.conv===conv) drawPending();
  }catch(e){ /* 保留上次显示，连接恢复后重新读取。 */ }
  finally{ if(pendingReads.get(conv)===marker) pendingReads.delete(conv); }
}
function pendingButton(text,label,click){
  const btn=el("button","pdel"); btn.type="button"; btn.textContent=text;
  btn.title=label; btn.setAttribute("aria-label",label); btn.onclick=click;
  return btn;
}
function appendPendingThumb(row,item){
  const url=item?.snapshot.images[0]?.url;
  if(!url) return;
  const thumb=el("img","pending-thumb"); thumb.src=url; thumb.alt="图片附件"; row.append(thumb);
}
function drawLocalPending(item){
  const row=el("div","pi"), text=el("span","ptext");
  const {text:body}=outgoingBubble(item);
  appendPendingThumb(row,item);
  const media=[...item.snapshot.audios,...item.snapshot.files.filter(x=>x.kind==="video")].map(x=>x.filename);
  text.textContent=text.title=[body,...media].filter(Boolean).join(" · ");
  const status=el("span","pending-local-status"); status.textContent=status.title=outgoingLabel(item);
  status.setAttribute("role","status"); row.append(text,status);
  outgoingActions(item,row,(label,click)=>{
    const btn=pendingButton(label,label,click); btn.classList.add("pending-text-action"); return btn;
  });
  return row;
}
function drawPending(){
  const box=$("#pending"); if(!box) return;
  box.innerHTML="";
  const conv=S.conv, busy=pendingActions.has(conv);
  for(const item of S.pending[conv]||[]){
    const mirror=localOutgoing.get(item.id);
    if(mirror?.conv===conv && !mirror.remote) continue;
    const row=el("div","pi"), clk=el("span","clock"), text=el("span","ptext");
    clk.textContent=item.error ? "⚠️" : "⏳";
    const label=[item.text,...item.names].filter(Boolean).join(" · ");
    const recovering=item.recovery && item.status==="waiting";
    text.textContent=text.title=recovering ? "等待自动恢复 · "+label : item.error ? label+" · "+item.error : label;
    row.append(clk); appendPendingThumb(row,mirror); row.append(text);
    if(item.status==="waiting" && !recovering){
      const now=pendingButton("","停止当前回复并立即发送",()=>changePending(conv,item.id,"now"));
      now.classList.add("pnow"); now.innerHTML=ic("arrowUpToLine"); row.append(now);
    }else if(item.retryable){
      row.append(pendingButton("重试","重试发送",()=>changePending(conv,item.id,"retry")));
    }
    if(item.status!=="claimed") row.append(pendingButton("×","取消待发送消息",()=>changePending(conv,item.id,"cancel")));
    else text.textContent+=" · 正在准备发送";
    row.setAttribute("aria-busy",String(busy || item.status==="claimed"));
    for(const button of row.querySelectorAll("button")) button.disabled=busy;
    box.append(row);
  }
  for(const item of localOutgoing.values()){
    if(item.conv===conv && item.queued && !item.remote) box.append(drawLocalPending(item));
  }
}
async function changePending(conv,id,action){
  if(pendingActions.has(conv)) return;
  pendingActions.add(conv); drawPending();
  try{
    const r=await api("/outbox/action",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({conv,id,action})});
    if(!r.ok) throw new Error((await r.json()).error||"操作失败");
    if(action==="cancel"){
      if(S.pending[conv]) S.pending[conv]=S.pending[conv].filter(item=>item.id!==id);
      const mirror=localOutgoing.get(id);
      if(mirror?.conv===conv) forgetOutgoing(mirror);
    }
  }catch(e){
    if(S.conv===conv) addBubble("ai","⚠️ "+e.message);
  }finally{
    pendingActions.delete(conv);
    if(S.conv===conv){ drawPending(); refreshPending(conv); }
  }
}
$("#composer").onsubmit = e=>{
  e.preventDefault();
  if(agyCopyActive()){ copyAgyCommand(); return; }
  send($("#ta").value, null, {manualText:true});
};
$("#ta").addEventListener("keydown", e=>{
  // 输入法组合中(中文/日文等候选未上屏)的回车只上屏,不发送
  if(e.isComposing || e.keyCode===229 || agyCopyActive()) return;
  if(S.cmd.open){
    if(e.key==="ArrowDown"){ e.preventDefault(); if(S.cmd.items.length){ S.cmd.active=(S.cmd.active+1)%S.cmd.items.length; renderCmdPop(); } return; }
    if(e.key==="ArrowUp"){ e.preventDefault(); if(S.cmd.items.length){ S.cmd.active=(S.cmd.active-1+S.cmd.items.length)%S.cmd.items.length; renderCmdPop(); } return; }
    if((e.key==="Enter"||e.key==="Tab") && S.cmd.items.length){ e.preventDefault(); pickCmd(S.cmd.active); return; }
    if(e.key==="Escape"){ e.preventDefault(); closeCmdMenu(); return; }
  }
  if(e.key==="Enter" && !e.shiftKey && !IS_MOBILE_DEVICE){ e.preventDefault(); send($("#ta").value, null, {manualText:true}); }
});
// "工作中"状态行右侧的停止按钮(状态行每秒重绘,用事件委托一次绑定)
document.addEventListener("click", e=>{ if(e.target.closest(".statusstop")){ e.preventDefault(); stopReply(); } });
document.addEventListener("click", e=>{ if(S.cmd.open && !e.target.closest("#cmdPop") && e.target!==$("#ta")) closeCmdMenu(); });
function autoGrow(){ const t=$("#ta"); t.style.height="auto"; t.style.height=Math.min(t.scrollHeight,160)+"px"; }
$("#ta").addEventListener("input", autoGrow);
$("#ta").addEventListener("input", ()=>{ if(!agyCopyActive()) checkCmdMenu(); });
// ── 会话级输入草稿(纯本地缓存,按会话 id 分 key)────────────────────────
// 每个会话的输入框内容独立存 localStorage;切会话时恢复目标会话的草稿,
// 发送/清空时删除,避免 A 会话打的字串到 B 会话。local- 前缀的未转正新会话
// 同样按自己 id 存,互不干扰;发送转正时旧 key 一并清掉。
function draftKey(conv){ return "vococo_draft:"+conv; }
function saveDraft(conv=S.conv, value){
  try{
    if(!conv) return;
    const v=value===undefined ? $("#ta").value : value;
    if(v) localStorage.setItem(draftKey(conv), v);
    else localStorage.removeItem(draftKey(conv));  // 清空了就删 key,不留空草稿
  }catch(e){}
}
function readDraft(conv){
  try{ return localStorage.getItem(draftKey(conv))||""; }catch(e){ return ""; }
}
function restoreDraft(conv){
  closeComposerPrompts();
  $("#ta").value=readDraft(conv); autoGrow();
}
function clearDraft(conv){
  try{ localStorage.removeItem(draftKey(conv||S.conv)); }catch(e){}
}
$("#ta").addEventListener("input", ()=>saveDraft());
// 欢迎屏快捷入口:点击直接发送
document.querySelectorAll("#empty .sug[data-s]").forEach(b=>{ b.onclick=()=>send(b.dataset.s,null,{manualText:true}); });

// ── 图片 ────────────────────────────────────────────────────────────────
// 原图 base64 并入待发送队列，前端压缩只用于缩略图，不覆盖原件。
// 缩略图只用于界面显示；发送字段始终保留原图。
const IMG_MAX_EDGE=1568, IMG_KEEP_BYTES=300*1024;
function addImageFile(f){
  if(!f || !(f.type||"").startsWith("image/")) return;
  const item={filename:f.name||"图片",url:URL.createObjectURL(f),status:"uploading"};
  S.images.push(item); saveComposerAttachments();
  item.retry=()=>readComposerImage(f,item);
  item.retry(); renderThumbs();
}
function readComposerImage(file,item){
  item.status="uploading";
  item.done=compressImage(file).then(image=>{
    const preview=item.url;
    Object.assign(item,image,{status:"done"});
    // 当前气泡可能持有上传前的本地预览，先换 src 再释放对象 URL。
    for(const node of document.images) if(node.src===preview) node.src=item.url;
    URL.revokeObjectURL(preview);
    delete item.retry;
  }).catch(error=>{ item.status="error"; item.error=error.message||"读取图片失败"; })
    .finally(renderThumbs);
}
async function compressImage(f){
  const raw=await new Promise((res,rej)=>{ const rd=new FileReader(); rd.onload=()=>res(rd.result); rd.onerror=rej; rd.readAsDataURL(f); });
  const orig={data:raw.split(",")[1], media_type:f.type||"image/png", url:raw};
  if(f.type==="image/gif") return orig;
  if(f.size<=IMG_KEEP_BYTES){
    // 小文件只在尺寸也不超时才免压(有些截图体积小但像素巨大)
    try{ const im=await loadImgEl(raw); if(Math.max(im.naturalWidth,im.naturalHeight)<=IMG_MAX_EDGE) return orig; }catch(e){ return orig; }
  }
  try{
    const im=await loadImgEl(raw);
    const long=Math.max(im.naturalWidth,im.naturalHeight)||1;
    const scale=Math.min(1, IMG_MAX_EDGE/long);
    const w=Math.max(1,Math.round(im.naturalWidth*scale)), h=Math.max(1,Math.round(im.naturalHeight*scale));
    const cv=document.createElement("canvas"); cv.width=w; cv.height=h;
    const ctx=cv.getContext("2d");
    ctx.fillStyle="#fff"; ctx.fillRect(0,0,w,h);   // JPEG 无透明通道,垫白底
    ctx.drawImage(im,0,0,w,h);
    const out=cv.toDataURL("image/jpeg",0.85);
    if(out.length>=raw.length) return orig;
    return {data:orig.data, media_type:orig.media_type, url:out};
  }catch(e){ return orig; }   // 解码失败(如 heic 某些浏览器不认)兜底发原图
}
function loadImgEl(src){ return new Promise((res,rej)=>{ const im=new Image(); im.onload=()=>res(im); im.onerror=rej; im.src=src; }); }
// ── 输入框「＋」与提示词 ───────────────────────────────────────────
const COMPOSER_PROMPTS=[
  {id:"thinking", label:"想清楚", items:[
    ["理顺逻辑","把刚才这段话按「观点 → 理由 → 证据」重排一遍，保留原意。哪一步接不上就标出来，别替我编理由。"],
    ["找逻辑漏洞","先别润色。挑出最影响结论的漏洞：哪里跳步了，哪里把猜测当事实？指出具体哪一句，以及缺什么证据。"],
    ["把方案做简单","目标不变，看看哪些步骤能删、能合并、能晚点做。给我最少步骤的可行方案，说清楚省掉了什么。"],
    ["先找真问题","先别答。看我表面在问什么，真正需要解决什么。如果两者不同，帮我把问题重写一遍；不确定就先问我。"],
    ["检查推理","把刚才的推理按顺序列出来，指出哪一步最站不住脚。是证据不够，还是即使证据成立，也推不出这个结论？"],
  ]},
  {id:"research", label:"研究调研", items:[
    ["研究框架",`我要研究［对象］，目的是［要支持的判断或决策］。
先设计研究框架，不要开始搜索。请给出：
1. 研究范围：该纳入什么、不纳入什么；
2. 最值得回答的 3–5 个问题，按重要性排序；
3. 每个问题优先找哪类一手资料，以及什么证据可能改变判断。
缺少会改变研究范围的信息时先问我，其余用明确标注的假设推进。`],
    ["横纵分析",`请研究［对象］。纵向梳理它如何走到今天，找出改变方向的关键转折；横向挑选真正可比的对象，说明为什么选它们，并用同一套维度比较。
最后解释今天的差异有哪些源自过去的选择，哪些仍是推测。关键事实附原始来源和日期；找不到可比数据就标明，不强行排名。`],
    ["核查证据",`请核查［结论或材料］。先拆出可验证的关键说法，再对照原始来源。数字重点核对单位、时间、样本和分母；正文、表格与附件不一致时，列出各自的原话和位置。
逐条标注「已证实／有冲突／证据不足」。能复算就给算式，只找到转述不能标为已证实。`],
  ]},
  {id:"paper", label:"论文写作", items:[
    ["文献对照",`围绕［研究问题］对照我提供的文献。用表格列出每篇的研究对象、方法、样本或条件、核心发现和局限，每项附文献编号及位置。
汇总共识、冲突与空白；指出哪些差异可能解释冲突，哪些暂不能判断。不要逐篇复述摘要，不补写材料中没有的信息。`],
    ["综述提纲",`请为［综述主题］拟一份提纲，目标读者是［读者］，已有材料是［文献或笔记］。
以研究问题而非发表顺序分节；每节写清要回答什么、用哪些证据、和下一节怎么衔接。明确区分已有共识、尚有争议和材料缺口。先给提纲，不写正文，也不编造参考文献。`],
    ["稿件审阅",`请审阅［论文段落或全文］，先不重写。按影响从高到低找出论证跳步、证据不足、引文与表述不符，以及超出数据能支持范围的结论。
每条给原句或段落位置、为什么是问题、建议怎么改。区分事实问题与写作偏好；缺原文或数据时标为待核实。`],
  ]},
  {id:"code", label:"代码开发", items:[
    ["需求对齐",`我想实现［需求］。先看现状，不要改代码。用用户操作路径说明这次要做什么、不做什么、哪些现有行为必须保留，并给可验证的验收条件。
优先问清会改变范围或实现方式的问题；其余细节标为假设。最后给最小实现方案和主要风险，等我确认后再动手。`],
    ["故障排查",`故障是［现象］，期望行为是［预期］，已有线索是［日志或操作步骤］。
先从现有代码和日志找证据，区分已知事实与猜测。列最可能的原因及区分它们的最小检查；确认根因后给最小修复和回归验证办法。不要只凭一个报错就断定原因或顺手重构。`],
    ["代码审查",`请审查［改动范围］，不直接修改代码。优先找会导致错误、数据丢失或现有功能退化的问题，并检查关键路径是否有测试。
每条写清严重程度、文件和行号、触发条件、实际后果及最小修法。只报告有依据的问题；没发现时说明覆盖范围和未验证项。`],
  ]},
  {id:"expression", label:"内容表达", items:[
    ["口述成稿",`这是我的口述：［口述稿］。受众是［读者］，我想传达［核心观点］。
先别写文章，只问会改变文章重点、但我没说清的问题。等我答完再按「提纲 → 正文」整理。保留我的表达习惯和真实例子，不补写我没说过的经历、数字或引语。`],
    ["拆解范例",`我想从［范例］学会［能力］。先说明它服务谁、解决什么问题，再拆解它的结构与关键选择，每个判断附原文或具体位置。
最后给三条可迁移的做法和一个小练习，注明哪些细节只适用于这一个案例。不要把单一范例的特点当成成功原因。`],
    ["发前检查",`这是对方的话：［原话］。这是我打算发的回复：［草稿］。我希望［目标］，不能让步的是［底线］。
先区分事实和我的推测，指出对方最可能误读哪一句，再给一个说得通的替代解释。最后改写一版保留诉求、不升级冲突的回复，不替我发送。`],
  ]},
  {id:"decision", label:"判断决策", items:[
    ["方案比较",`我的目标是［目标］，候选方案是［方案］，硬约束是［预算、时间或其他底线］。
先剔除不满足硬约束的方案，再用统一维度比较收益、代价、可逆性和未知项。给出当前建议，并说明什么条件变化会让推荐反转，以及最低成本的验证办法。`],
    ["找反证",`我目前的结论是［结论］，依据是［证据］。先站在最强反对者的角度，找能真正推翻结论的反例、边界和替代解释，不要只罗列泛泛缺点。
再说明哪些反对意见有现成证据、哪些还需验证。最后重新判断：维持、收窄还是推翻结论？说明理由和把握程度。`],
    ["失败预演",`假设［计划］在［时间范围］后失败了。倒推最可能的三条失败路径，不要把结果当成原因。
每条写清最早可观察的信号、达到什么程度要停或改，以及现在能做的最低成本验证或补救。最后指出哪一项应该先验证，为什么。`],
  ]},
];
let composerPromptView=null, composerPromptCache=null, composerPromptWrite=Promise.resolve();

function composerPromptAddCategory(prefs){
  return prefs && COMPOSER_PROMPTS.find(category=>readComposerPromptItems(category,prefs));
}

function closeComposerPrompts(restoreFocus=false){
  const dialog=$("#composerPrompts");
  if(!dialog?.open) return;
  composerPromptView=null;
  dialog.close();
  if(restoreFocus) $("#composerOpenPrompts").focus({preventScroll:true});
}
function composerPromptEditorOpen(){
  return $("#composerPrompts")?.open && !$("#composerPromptEditor").hidden;
}
function resetComposerPrompts(){
  closeComposerPrompts();
  composerPromptCache=null;
}
function insertComposerPrompt(body){
  const ta=$("#ta");
  closeComposerPrompts();
  const separator=ta.value ? "\n".repeat(Math.max(0,2-(ta.value.match(/\n*$/)?.[0].length||0))) : "";
  const start=ta.value.length+separator.length;
  ta.value+=separator+body;
  const placeholder=/［[^］]+］/.exec(body);
  const position=placeholder ? start+placeholder.index : ta.value.length;
  ta.dispatchEvent(new Event("input",{bubbles:true}));
  ta.focus({preventScroll:true});
  ta.setSelectionRange(position,position+(placeholder?.[0].length||0));
}
function composerPromptPrefKey(category){ return "composer_prompts_"+category.id; }
function readComposerPromptItems(category, prefs){
  const raw=prefs[composerPromptPrefKey(category)];
  if(raw===undefined) return category.items;
  try{
    const items=JSON.parse(raw);
    if(Array.isArray(items) && items.every(item=>Array.isArray(item) && item.length===2 &&
      item.every(text=>typeof text==="string" && text.trim()))) return items;
  }catch(e){}
  return null;
}
async function requestComposerPromptPrefs(options={}){
  return api("/prefs",{signal:AbortSignal.timeout?.(10000),...options});
}
function composerPromptStatus(message="", isError=false){
  const status=$("#composerPromptStatus");
  status.textContent=message;
  status.toggleAttribute("data-error",isError);
}
function composerPromptAction(icon, label, action){
  const button=el("button","composer-prompt-action composer-prompt-"+icon);
  button.type="button"; button.title=label; button.setAttribute("aria-label",label);
  setIcon(button,icon);
  button.onclick=action;
  return button;
}
function composerPromptRow([name,body], category, index, canEdit){
  const row=el("div","composer-prompt-entry"), use=el("button","composer-prompt-row");
  const title=el("strong"), hint=el("small");
  use.type="button"; use.title=body; title.textContent=name; hint.textContent=body;
  use.append(title,hint);
  use.onclick=()=>insertComposerPrompt(body);
  row.append(use);
  if(canEdit){
    const edit=composerPromptAction("edit","编辑「"+name+"」",()=>editComposerPrompt(category,index));
    const remove=composerPromptAction("trash","删除「"+name+"」",()=>deleteComposerPrompt(category,index));
    edit.dataset.promptKey=composerPromptRowKey(category,index);
    row.append(edit,remove);
  }
  return row;
}
function composerPromptRowKey(category, index){ return category.id+":"+index; }
function renderComposerPromptRows(){
  const view=composerPromptView, list=$("#composerPromptRows"), scrollTop=list.scrollTop;
  let hasFallback=false;
  const rows=COMPOSER_PROMPTS.flatMap(category=>{
    const items=view.prefs && readComposerPromptItems(category,view.prefs);
    const cached=composerPromptCache && readComposerPromptItems(category,composerPromptCache);
    if(!items) hasFallback=true;
    return (items ?? cached ?? category.items).map((item,index)=>composerPromptRow(item,category,index,!!items));
  });
  $("#composerPromptAdd").disabled=!composerPromptAddCategory(view.prefs);
  const empty=el("div","composer-prompt-empty"); empty.textContent="还没有提示词";
  list.replaceChildren(...(rows.length ? rows : [empty]));
  list.scrollTop=scrollTop;
  const status=view.loading ? "正在同步，暂时显示上次读取或内置的提示词。" :
    hasFallback ? "部分或全部提示词同步失败，未同步的条目仅可使用。关闭面板后重试。" : "";
  composerPromptStatus(status,!view.loading && hasFallback);
}
function showComposerPromptEditor(isEditing){
  $("#composerPromptRows").hidden=isEditing;
  $("#composerPromptAdd").hidden=isEditing;
  $("#composerPromptEditor").hidden=!isEditing;
  $("#composerPromptsClose").setAttribute("aria-label",isEditing ? "返回提示词列表" : "关闭提示词");
  $("#composerPromptsTitle").textContent=isEditing ?
    (composerPromptView.editIndex<0 ? "新增提示词" : "编辑提示词") : "提示词";
}
function editComposerPrompt(category, index){
  const view=composerPromptView, items=readComposerPromptItems(category,view.prefs);
  if(view.saving || !items) return;
  view.editCategory=category; view.editIndex=index; view.validationError=false;
  view.listScrollTop=$("#composerPromptRows").scrollTop;
  const [name,body]=items[index] || ["",""];
  $("#composerPromptName").value=name;
  $("#composerPromptBody").value=body;
  composerPromptStatus();
  showComposerPromptEditor(true);
  $("#composerPrompts").scrollTop=0;
  $("#composerPromptName").focus();
}
function focusComposerPrompt(category, index){
  const key=category && index>=0 ? composerPromptRowKey(category,index) : "";
  const edit=key && $("#composerPromptRows").querySelector(`[data-prompt-key="${key}"]`);
  (edit || $("#composerPromptAdd:enabled") || $("#composerPromptsClose")).focus();
}
function cancelComposerPromptEdit(){
  const view=composerPromptView;
  if(view.saving) return;
  showComposerPromptEditor(false);
  renderComposerPromptRows();
  $("#composerPromptRows").scrollTop=view.listScrollTop;
  focusComposerPrompt(view.editCategory,view.editIndex);
}
async function persistComposerPromptItems(key, expected, value){
  const response=await requestComposerPromptPrefs({method:"PATCH",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({key,expected:expected ?? null,value})});
  if(response.status===409) return response.json();
  if(!response.ok) throw new Error("prefs");
  return null;
}
function resolveComposerPromptConflict(category, latest){
  const view=composerPromptView, key=composerPromptPrefKey(category);
  const previous=readComposerPromptItems(category,view.prefs)[view.editIndex];
  if(latest===null) delete view.prefs[key];
  else view.prefs[key]=latest;
  const items=readComposerPromptItems(category,view.prefs);
  renderComposerPromptRows();
  if(!composerPromptEditorOpen()){
    focusComposerPrompt();
    composerPromptStatus("其他页面已更新提示词。列表已刷新，请重新选择。",true);
    return;
  }
  if(!items){ composerPromptStatus("无法读取新版列表，暂时无法保存。",true); return; }
  const matches=previous ? items.flatMap(([name,body],index)=>name===previous[0] && body===previous[1] ? [index] : []) : [];
  view.editIndex=matches.length===1 ? matches[0] : -1;
  showComposerPromptEditor(true);
  composerPromptStatus(previous && view.editIndex<0 ? "原提示词已更改或删除。再次保存会新增一条。" :
    "其他页面已更新提示词。编辑内容已保留，请核对后再保存。",true);
}
function setComposerPromptSaving(view, saving){
  view.saving=saving;
  $("#composerPromptSave").disabled=saving;
  $("#composerPromptName").readOnly=$("#composerPromptBody").readOnly=saving;
}
async function saveComposerPromptItems(category, items, focusIndex){
  const view=composerPromptView, key=composerPromptPrefKey(category), encoded=JSON.stringify(items);
  setComposerPromptSaving(view,true);
  composerPromptStatus("正在保存…");
  try{
    composerPromptWrite=persistComposerPromptItems(key,view.prefs[key],encoded);
    const conflict=await composerPromptWrite;
    if(view!==composerPromptView) return;
    if(conflict && conflict.current!==encoded){ resolveComposerPromptConflict(category,conflict.current); return; }
    view.prefs[key]=encoded;
    showComposerPromptEditor(false);
    renderComposerPromptRows();
    focusComposerPrompt(category,focusIndex);
  }catch(e){
    if(view===composerPromptView) composerPromptStatus("保存未确认，请检查网络后重试。",true);
  }finally{
    setComposerPromptSaving(view,false);
  }
}
function submitComposerPrompt(e){
  e.preventDefault();
  const view=composerPromptView;
  if(!view || view.saving || $("#composerPromptEditor").hidden) return;
  const name=$("#composerPromptName").value.trim(), body=$("#composerPromptBody").value;
  if(!name || !body.trim()){
    view.validationError=true;
    composerPromptStatus("名称和正文都不能为空。",true);
    $(name ? "#composerPromptBody" : "#composerPromptName").focus();
    return;
  }
  const category=view.editCategory, current=readComposerPromptItems(category,view.prefs);
  if(!current){ composerPromptStatus("无法读取新版列表，暂时无法保存。",true); return; }
  const items=[...current], index=view.editIndex<0 ? items.length : view.editIndex;
  items[index]=[name,body];
  void saveComposerPromptItems(category,items,index);
}
function deleteComposerPrompt(category, index){
  const view=composerPromptView;
  if(view.saving) return;
  const items=[...readComposerPromptItems(category,view.prefs)];
  const [name]=items[index];
  const hasDuplicate=COMPOSER_PROMPTS.some(other=>other!==category &&
    readComposerPromptItems(other,view.prefs)?.some(([title])=>title===name));
  const label=hasDuplicate ? category.label+" · "+name : name;
  if(!confirm("删除提示词「"+label+"」？")) return;
  items.splice(index,1);
  void saveComposerPromptItems(category,items,Math.min(index,items.length-1));
}
async function openComposerPrompts(){
  const dialog=$("#composerPrompts");
  if(dialog.open){ dismissComposerPromptPanel(); return; }
  closeComposerPopovers();
  const view=composerPromptView={loading:true,prefs:null,saving:false};
  showComposerPromptEditor(false);
  renderComposerPromptRows();
  if(IS_MOBILE_DEVICE) dialog.showModal(); else dialog.show();
  $("#composerPromptRows").scrollTop=0;
  $("#composerPromptsClose").focus({preventScroll:true});
  await composerPromptWrite.catch(()=>{});
  if(view!==composerPromptView) return;
  try{
    const response=await requestComposerPromptPrefs({cache:"no-store"});
    if(response.ok) view.prefs=await response.json();
  }catch(e){}
  if(view!==composerPromptView) return;
  if(view.prefs) composerPromptCache=view.prefs;
  view.loading=false;
  renderComposerPromptRows();
}
function dismissComposerPromptPanel(){
  if(composerPromptEditorOpen()) cancelComposerPromptEdit();
  else closeComposerPrompts(true);
}
function initComposerPrompts(){
  const trigger=$("#composerOpenPrompts"), dialog=$("#composerPrompts"), add=$("#composerPromptAdd");
  setIcon(trigger,"doc");
  setIcon($("#composerPromptsClose"),"close");
  $("#imgBtn").onclick=()=>{ closeComposerPopovers(); $("#file").click(); };
  trigger.onclick=openComposerPrompts;
  add.onclick=()=>{
    const category=composerPromptAddCategory(composerPromptView?.prefs);
    if(category) editComposerPrompt(category,-1);
  };
  $("#composerPromptForm").onsubmit=submitComposerPrompt;
  $("#composerPromptEditor").oninput=()=>{
    if(!composerPromptView?.validationError) return;
    composerPromptView.validationError=false;
    composerPromptStatus();
  };
  $("#composerPromptCancel").onclick=cancelComposerPromptEdit;
  $("#composerPromptsClose").onclick=dismissComposerPromptPanel;
  dialog.oncancel=e=>{ e.preventDefault(); dismissComposerPromptPanel(); };
  dialog.onclick=e=>{ if(e.target===dialog && IS_MOBILE_DEVICE && !composerPromptEditorOpen()) closeComposerPrompts(true); };
  document.addEventListener("click",e=>{
    if(!IS_MOBILE_DEVICE && !composerPromptEditorOpen() && !e.target.closest("#composerPrompts,#composerOpenPrompts")) closeComposerPrompts();
  });
}
initComposerPrompts();
function fileExtension(name){
  const value=String(name||"").toLowerCase();
  const dot=value.lastIndexOf(".");
  return dot>0 && dot<value.length-1 ? value.slice(dot+1) : "";
}
// 部分浏览器/系统给 m4a、wav 之类的 type 是空串,按扩展名兜底,
// 保证音频走 /upload_audio 的转写链路,而不是作为通用文件发送。
const AUDIO_EXTENSIONS = new Set(["m4a","mp3","wav","aac","flac","ogg","opus","webm","amr","aiff","aif","wma","caf"]);
function isAudioFile(f){
  const type=String(f?.type||"").toLowerCase();
  return type.startsWith("audio/") || AUDIO_EXTENSIONS.has(fileExtension(f?.name));
}
// 媒体保留专用处理,其余文件不按扩展名或 MIME 拦截,与服务端保持一致。
function handleAttachmentFiles(files){
  for(const f of Array.from(files||[])){
    const type=String(f.type||"").toLowerCase();
    if(type.startsWith("image/")) addImageFile(f);
    else if(isVideoFile(f)) addVideoFile(f);
    else if(isAudioFile(f)) addAudioFile(f);
    else addFile(f);
  }
}
$("#file").onchange = e=>{
  handleAttachmentFiles(e.target.files);
  e.target.value="";
};
// 拖到输入框时复用文件选择流程,阻止浏览器把文件直接打开/导航离开当前页面。
const dropTarget=document.querySelector(".inrow");
if(dropTarget){
  ["dragenter","dragover"].forEach(type=>dropTarget.addEventListener(type,e=>{
    e.preventDefault(); e.stopPropagation(); dropTarget.classList.add("dragover");
  }));
  dropTarget.addEventListener("dragleave",e=>{
    if(!e.relatedTarget || !dropTarget.contains(e.relatedTarget)) dropTarget.classList.remove("dragover");
  });
  dropTarget.addEventListener("drop",e=>{
    e.preventDefault(); e.stopPropagation(); dropTarget.classList.remove("dragover");
    handleAttachmentFiles(e.dataTransfer?.files);
  });
}
// 粘贴:聊天框内 Ctrl/⌘+V 粘贴剪贴板里的图片(可多张),并入队列;纯文本粘贴不受影响
$("#ta").addEventListener("paste", e=>{
  const items = e.clipboardData && e.clipboardData.items; if(!items) return;
  let got=false;
  for(const it of items){
    if(it.kind==="file" && (it.type||"").startsWith("image/")){ const f=it.getAsFile(); if(f){ addImageFile(f); got=true; } }
  }
  if(got) e.preventDefault();   // 有图才拦截,让纯文本粘贴走默认行为
});
function renderThumbs(){
  const box=$("#thumbs"); box.innerHTML="";
  S.libraryRefs.forEach((reference,idx)=>{
    const chip=el("div","t library-ref-chip"), label=el("span"), remove=el("button","x");
    label.textContent="作品引用 · "+(reference.title||reference.id);
    remove.type="button"; remove.textContent="×"; remove.setAttribute("aria-label","移除作品引用");
    remove.onclick=()=>{ S.libraryRefs.splice(idx,1); saveComposerAttachments(); renderThumbs(); };
    chip.append(label,remove); box.append(chip);
  });
  S.images.forEach((im,idx)=>{
    const w=el("div","t"), g=el("img"), x=el("button","x");
    g.src=im.url; g.alt=im.filename||"图片附件";
    if(im.status==="error") w.title=im.error||"读取图片失败";
    x.type="button"; x.textContent="×"; x.setAttribute("aria-label","移除图片附件");
    x.onclick=()=>{ S.images.splice(idx,1); saveComposerAttachments(); renderThumbs(); };
    w.append(g,x); box.append(w);
  });
  S.audios.forEach((au,idx)=>{
    const w=el("div","t audiochip "+(au.status||"done"));
    const label=el("span","alabel");
    label.textContent = au.status==="uploading" ? `🎵 ${au.filename} · 上传中…`
      : au.status==="error" ? `🎵 ${au.filename} · 上传失败`
      : au.text ? `🎵 ${au.filename}` : `🎵 ${au.filename} · 已上传`;
    if(au.status==="error" && au.error) label.title=au.error;
    const x=el("button","x"); x.type="button"; x.textContent="×";
    x.onclick=()=>{ S.audios.splice(idx,1); renderThumbs(); };
    w.append(label,x); box.append(w);
  });
  S.files.forEach((file,idx)=>{
    const w=el("div","t filechip "+(file.status||"done"));
    const label=el("span","flabel");
    const icon = file.kind==="video" ? "🎬" : "📎";
    label.textContent = file.status==="uploading" ? `${icon} ${file.filename} · 上传中…`
      : file.status==="error" ? `${icon} ${file.filename} · 上传失败`
      : `${icon} ${file.filename}`;
    if(file.status==="error" && file.error) label.title=file.error;
    const x=el("button","x"); x.type="button"; x.textContent="×";
    x.onclick=()=>{ S.files.splice(idx,1); renderThumbs(); };
    w.append(label,x); box.append(w);
  });
}

// ── 上传结果确认 ──────────────────────────────────────────────────────────
// 移动端最常见的"假失败":息屏/切后台/4G-WiFi 切换会掐断连接,fetch 直接 throw,
// 但服务端其实已经把字节收全并存进 pending(见后端 _handle_upload_audio)。
// 原来只对 Cloudflare 524 做二次确认,其他失败一律判死,于是明明传上去了却报
// 「上传失败」。改成任何失败都先拿 client_id 问一次 /check_upload;服务端可能
// 还在收尾,所以隔几秒重试几轮再认输。
const UPLOAD_CHECK_DELAYS = [1500, 5000, 12000];
// 超时按文件大小算,不再一刀切 90 秒:弱网 4G 实测几十 KB/s,90 秒连 5MB 都传不完,
// abort 掐断后服务端只收到半截(不入 pending),就成了真失败。按 40KB/s 兜底估时,
// 再留 60 秒握手余量,上限 15 分钟防止永远挂着。
const UPLOAD_MIN_MS = 90*1000, UPLOAD_MAX_MS = 15*60*1000, UPLOAD_BYTES_PER_SEC = 40*1024;
function uploadTimeoutMs(bytes){
  const est = 60*1000 + (Number(bytes)||0)/UPLOAD_BYTES_PER_SEC*1000;
  return Math.min(UPLOAD_MAX_MS, Math.max(UPLOAD_MIN_MS, Math.round(est)));
}
async function confirmUpload(clientId){
  for(const wait of UPLOAD_CHECK_DELAYS){
    await new Promise(ok=>setTimeout(ok, wait));
    try{
      const r = await api("/check_upload?client_id="+clientId);
      if(r.ok) return await r.json();
    }catch(e){ /* 网络还没恢复,下一轮再试 */ }
  }
  return null;
}

// ── 音频 ────────────────────────────────────────────────────────────────
// 选完音频立刻上传(只存文件秒回,不等转写):AI"解读"音频靠的是转写文字,不是
// 原生多模态——协议层没有 audio 这种 content block(见后端 core/agent.py 的
// 说明),转写在发送后由服务端做(send() 里会冒"转写中"占位气泡),失败文本
// 由服务端拼进消息,模型回复里自然说明,不会卡住发送。
const AUDIO_MAX_BYTES = 100*1024*1024;
function addAudioFile(f){
  if(!f || !isAudioFile(f)) return;   // type 可能为空,按扩展名兜底,见 isAudioFile
  if(f.size > AUDIO_MAX_BYTES){ addBubble("ai", `⚠️ 音频"${f.name}"超过 100MB 上限,没有上传。`); return; }
  const item = {id:null, filename:f.name||"audio", text:"", mediaType:f.type||"audio/mpeg", url:URL.createObjectURL(f), status:"uploading"};
  S.audios.push(item); renderThumbs();
  uploadAudio(f, item);
}
function uploadAudio(f, item){
  item.status="uploading"; item.retry=()=>uploadAudio(f,item);
  const clientId = crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2)+Date.now().toString(36);
  item.done = (async()=>{
    try{
      const form = new FormData(); form.append("audio", f, item.filename);
      const ac = new AbortController();
      const timer = setTimeout(()=>ac.abort(), uploadTimeoutMs(f.size));
      let r = await api("/upload_audio?client_id="+clientId, {method:"POST", body:form, signal:ac.signal});
      clearTimeout(timer);
      let d;
      if(r.ok){
        try{ d=await r.json(); }catch(e){ d=null; }
      }
      // 4xx 是服务端明确拒绝(超限/格式不对),没必要再去确认,直接把原因抛出来。
      if(!d || d.error){
        if(r.status>=400 && r.status<500 && r.status!==408){
          let msg; try{ msg=(await r.json()).error; }catch(e){}
          const err=new Error(msg || ("HTTP "+r.status)); err.fatal=true; throw err;
        }
        d = await confirmUpload(clientId);
        if(!d || d.error){ const err=new Error("HTTP "+r.status); err.fatal=true; throw err; }
      }
      item.id=d.id; item.text=d.text||""; item.status="done";
    }catch(e){
      const d = e.fatal ? null : await confirmUpload(clientId);
      if(d && !d.error){ item.id=d.id; item.text=d.text||""; item.status="done"; }
      else { item.status="error"; item.error = e.name==="AbortError" ? "上传超时,请重试" : e.message; }
    }
    renderThumbs();
  })();
}

// ── 通用文件 ──────────────────────────────────────────────────────────────
const FILE_MAX_BYTES = 32*1024*1024;
function addFile(f){
  if(!f) return;
  if(f.size > FILE_MAX_BYTES){ addBubble("ai", `⚠️ 文件"${f.name}"超过 32MB 上限，没有上传。`); return; }
  const item={id:null,filename:f.name||"附件",mediaType:f.type||"application/octet-stream",status:"uploading"};
  S.files.push(item); renderThumbs();
  uploadFile(f,item);
}
function uploadFile(f,item){
  item.status="uploading"; item.retry=()=>uploadFile(f,item);
  const clientId = crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2)+Date.now().toString(36);
  item.done=(async()=>{
    try{
      const form=new FormData(); form.append("file",f,item.filename);
      const ac=new AbortController();
      const timer=setTimeout(()=>ac.abort(),uploadTimeoutMs(f.size));
      let r=await api("/upload_file?client_id="+clientId,{method:"POST",body:form,signal:ac.signal});
      clearTimeout(timer);
      let d;
      if(r.ok){
        try{ d=await r.json(); }catch(e){ d=null; }
      }
      if(!d || d.error){
        if(r.status>=400 && r.status<500 && r.status!==408){
          let msg; try{ msg=(await r.json()).error; }catch(e){}
          const err=new Error(msg || ("HTTP "+r.status)); err.fatal=true; throw err;
        }
        d = await confirmUpload(clientId);
        if(!d || d.error){ const err=new Error("HTTP "+r.status); err.fatal=true; throw err; }
      }
      item.id=d.id; item.status="done";
    }catch(e){
      const d = e.fatal ? null : await confirmUpload(clientId);
      if(d && !d.error){ item.id=d.id; item.status="done"; }
      else { item.status="error"; item.error=e.name==="AbortError" ? "上传超时，请重试" : e.message; }
    }
    renderThumbs();
  })();
}

// ── 视频 ──────────────────────────────────────────────────────────────────
// 视频复用 S.files 这条队列(上传/失败重试/切会话保存/排队 全套逻辑已经在那儿了),
// 只用 kind:"video" 打个标:上传走 /upload_video、发送时拆进 payload.videos、
// 气泡里渲染成播放器而不是 📎 文字。单开一个 S.videos 数组要把十几处状态迁移
// 全抄一遍,徒增走样的机会。
const VIDEO_MAX_BYTES = 100*1024*1024;
const VIDEO_EXTENSIONS = new Set(["mp4","mov","m4v","webm","ogv"]);
function isVideoFile(f){
  const type=String(f?.type||"").toLowerCase();
  if(type.startsWith("audio/")) return false;  // audio/webm 别被下面的扩展名兜底抢走
  // 浏览器给 mov/m4v 的 type 常常为空,按扩展名兜底(同 isAudioFile 的道理)
  return type.startsWith("video/") || VIDEO_EXTENSIONS.has(fileExtension(f?.name));
}
function addVideoFile(f){
  if(!f) return;
  if(f.size > VIDEO_MAX_BYTES){ addBubble("ai", `⚠️ 视频"${f.name}"超过 100MB 上限，没有上传。`); return; }
  const item={
    id:null, kind:"video", filename:f.name||"视频",
    mediaType:f.type||"video/mp4", url:URL.createObjectURL(f), status:"uploading",
  };
  S.files.push(item); renderThumbs();
  uploadVideo(f,item);
}
function uploadVideo(f,item){
  item.status="uploading"; item.retry=()=>uploadVideo(f,item);
  const clientId = crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2)+Date.now().toString(36);
  item.done=(async()=>{
    try{
      const form=new FormData(); form.append("video",f,item.filename);
      const ac=new AbortController();
      const timer=setTimeout(()=>ac.abort(),uploadTimeoutMs(f.size));
      let r=await api("/upload_video?client_id="+clientId,{method:"POST",body:form,signal:ac.signal});
      clearTimeout(timer);
      let d;
      if(r.ok){
        try{ d=await r.json(); }catch(e){ d=null; }
      }
      if(!d || d.error){
        if(r.status>=400 && r.status<500 && r.status!==408){
          let msg; try{ msg=(await r.json()).error; }catch(e){}
          const err=new Error(msg || ("HTTP "+r.status)); err.fatal=true; throw err;
        }
        d = await confirmUpload(clientId);
        if(!d || d.error){ const err=new Error("HTTP "+r.status); err.fatal=true; throw err; }
      }
      item.id=d.id; item.status="done";
    }catch(e){
      const d = e.fatal ? null : await confirmUpload(clientId);
      if(d && !d.error){ item.id=d.id; item.status="done"; }
      else { item.status="error"; item.error=e.name==="AbortError" ? "上传超时，请重试" : e.message; }
    }
    renderThumbs();
  })();
}

// ── 图片大图查看器:点聊天里的图放大,←/→ 或按钮切换,Esc/✕/点背景关闭 ─────
const IV={list:[], idx:0};
// 历史图的 blob: URL 在 loadAuthedImg 显示后已被 revoke,不能直接复制 src;
// 从仍持有解码数据的 <img> 经 canvas 重新导出,并缓存在元素上避免重复导出。
function ivSrc(im){
  if(!im.src.startsWith("blob:")) return im.src;
  if(im._ivurl) return im._ivurl;
  try{
    const cv=document.createElement("canvas"); cv.width=im.naturalWidth; cv.height=im.naturalHeight;
    cv.getContext("2d").drawImage(im,0,0);
    im._ivurl=cv.toDataURL("image/png"); return im._ivurl;
  }catch(e){ return im.src; }
}
function openImgViewer(img, list){
  // 聊天气泡里的图默认是缩略图(懒加载,可能还没触发),按 dataset.full 认«有效图片»,
  // 不能只按 naturalWidth 判断,否则还没滚到可视区的图会被漏掉,←/→ 切换时跳过。
  // list 可选:传了就用这份(比如工作台备注区的图片),不传按聊天气泡的默认取法。
  IV.list=(list || Array.from(document.querySelectorAll("#wrap .imgs img"))).filter(g=>g.src||g.dataset.full);
  if(!IV.list.length) return;
  IV.idx=Math.max(0, IV.list.indexOf(img));
  renderImgViewer();
  $("#imgViewer").hidden=false;
}
function renderImgViewer(){
  const n=IV.list.length;
  IV.idx=(IV.idx+n)%n;
  const im=IV.list[IV.idx];
  // 先用当前已有的(缩略图或空)占位秒开,原图在 loadFullImg 里异步拉回来再换上;
  // 原图若已经缓存过(fetchCachedBlobUrl 命中),这里能同步拿到,直接显示不用等
  const ent = im.dataset.full && _imgBlobCache.get(im.dataset.full);
  const cached = ent && ent.o;   // 缓存项是 {o,size},取 blob URL(见 stream.js 的字节闸)
  $("#ivImg").src = cached || (im.naturalWidth ? ivSrc(im) : "");
  $("#ivCount").textContent=(IV.idx+1)+" / "+n;
  $("#ivPrev").style.display=$("#ivNext").style.display=$("#ivCount").style.display = n>1?"":"none";
  if(!cached) loadFullImg(im);
}
// 查看器里点开的是聊天气泡缩略图,这里单独拉一次不带 thumb 的原图换上去;换的是
// #ivImg,不动聊天气泡本身的 <img src>(那份省流量的缩略图不受影响)。走
// fetchCachedBlobUrl(stream.js)的全局缓存,而不是缓存在 img 元素上——切会话会
// 把 DOM 全部重建,元素级缓存跟着失效,同一张图切回来还得重拉一次原图。
async function loadFullImg(im){
  if(!im.dataset.full) return;  // 实时发送的 blob:/data: 图本来就是原图,ivSrc 已经够用
  const o = await fetchCachedBlobUrl(im.dataset.full);
  if(o && IV.list[IV.idx]===im) $("#ivImg").src=o;  // 拉的过程中用户可能已经切走了,别覆盖
}
function closeImgViewer(){ $("#imgViewer").hidden=true; $("#ivImg").removeAttribute("src"); IV.list=[]; }
$("#ivClose").onclick=closeImgViewer;
$("#ivPrev").onclick=e=>{ e.stopPropagation(); IV.idx--; renderImgViewer(); };
$("#ivNext").onclick=e=>{ e.stopPropagation(); IV.idx++; renderImgViewer(); };
$("#imgViewer").onclick=e=>{ if(e.target.id==="imgViewer") closeImgViewer(); };  // 点图片本身不关
document.addEventListener("keydown", e=>{
  if($("#imgViewer").hidden) return;
  if(e.key==="Escape") closeImgViewer();
  else if(e.key==="ArrowLeft"){ IV.idx--; renderImgViewer(); }
  else if(e.key==="ArrowRight"){ IV.idx++; renderImgViewer(); }
});

// ── 语音输入(录音 → 后端 SenseVoice 转写 → 填进输入框)────────────────────
// Claude 不吃音频,故先在后端转成文字。点一下开录(实时声波动效)、再点结束,转好的文字并入输入框可编辑再发。
const REC = { state:"idle", mr:null, chunks:[], stream:null, mime:"", t0:0, timer:null, cancel:false,
  actx:null, analyser:null, dataArr:null, raf:null, levels:[], waveColor:"#ef4444", _lastPush:0 };
function setRecUI(){
  // 只在"录音中"显示录音条;点发送后立即收起录音条、恢复输入框,转写状态改由聊天区占位气泡承载
  const rec=REC.state==="recording";
  const row=$("#recRow"), inrow=document.querySelector(".inrow");
  row.classList.toggle("show", rec);
  if(inrow) inrow.style.display = rec ? "none" : "";
}
function recTick(){ const s=Math.max(0,Math.floor((Date.now()-REC.t0)/1000)); $("#recTime").textContent=(s/60|0)+":"+String(s%60).padStart(2,"0"); }
// 滚动声波:采样(取音量)节流到约每 75ms 一次,但渲染每帧都画——用采样间隔内的时间差
// 算出平滑偏移量,让柱子连续向左滑而不是每 75ms 才跳一格(避免低帧率卡顿感)
function drawWave(){
  if(REC.state!=="recording" || !REC.analyser){ return; }
  REC.raf=requestAnimationFrame(drawWave);
  const now=Date.now();
  const PUSH_MS=75;
  if(now - REC._lastPush >= PUSH_MS){   // 节流:只控制"多久取一次样",不影响绘制帧率
    REC._lastPush=now;
    REC.analyser.getByteTimeDomainData(REC.dataArr);
    let sum=0; for(let i=0;i<REC.dataArr.length;i++){ const x=(REC.dataArr[i]-128)/128; sum+=x*x; }
    REC.levels.push(Math.min(1, Math.sqrt(sum/REC.dataArr.length)*3.4));
  }
  const cv=$("#recWave"); if(!cv) return;
  const dpr=window.devicePixelRatio||1, W=cv.clientWidth||1, H=cv.clientHeight||1;
  if(cv.width!==Math.round(W*dpr)||cv.height!==Math.round(H*dpr)){ cv.width=Math.round(W*dpr); cv.height=Math.round(H*dpr); }
  const ctx=cv.getContext("2d"); ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,W,H);
  const barW=3, step=5, maxBars=Math.floor(W/step)+2;
  if(REC.levels.length>maxBars) REC.levels.splice(0, REC.levels.length-maxBars);
  const offset=step*Math.min(1, (now-REC._lastPush)/PUSH_MS);   // 采样间隔内的连续滚动偏移
  ctx.fillStyle=REC.waveColor;
  const n=REC.levels.length;
  for(let i=0;i<n;i++){
    const h=Math.max(3, REC.levels[i]*(H-4)), x=W-(n-i)*step-offset, y=(H-h)/2;
    if(x+barW<0) continue;
    if(ctx.roundRect){ ctx.beginPath(); ctx.roundRect(x,y,barW,h,barW/2); ctx.fill(); }
    else ctx.fillRect(x,y,barW,h);
  }
}
function cleanupAudio(){
  if(REC.raf){ cancelAnimationFrame(REC.raf); REC.raf=null; }
  try{ if(REC.actx && REC.actx.state!=="closed") REC.actx.close(); }catch(e){}
  REC.actx=null; REC.analyser=null; REC.levels=[];
  const cv=$("#recWave"); if(cv){ const c=cv.getContext("2d"); if(c) c.clearRect(0,0,cv.width,cv.height); }
}
// 每次录音结束即释放麦克风流(见 onRecStop),这里负责按需重新获取;权限按站点记住,不会反复弹框
async function getMic(){
  if(REC.stream && REC.stream.getAudioTracks().some(t=>t.readyState==="live")) return REC.stream;
  REC.stream = await navigator.mediaDevices.getUserMedia({audio:true});
  return REC.stream;
}
function releaseMic(){ if(REC.stream){ REC.stream.getTracks().forEach(t=>t.stop()); REC.stream=null; } }
async function startRec(){
  if(REC.state!=="idle") return;
  if(!navigator.mediaDevices || !window.MediaRecorder){ alert("此浏览器不支持录音"); return; }
  try{ await getMic(); }
  catch(e){ alert("麦克风权限被拒绝或不可用"); return; }
  // 限码率:识别不需要高音质,压低码率能大幅缩短手机上传耗时(实测上传经常比转写本身还慢)
  REC.chunks=[]; REC.cancel=false; REC._lastPush=0; REC.mr=new MediaRecorder(REC.stream,{audioBitsPerSecond:24000});
  REC.mime = REC.mr.mimeType || "audio/webm";
  REC.mr.ondataavailable=e=>{ if(e.data && e.data.size) REC.chunks.push(e.data); };
  REC.mr.onstop=onRecStop;
  try{   // 实时声波(失败不影响录音本身)
    const AC=window.AudioContext||window.webkitAudioContext;
    REC.actx=new AC(); if(REC.actx.state==="suspended") await REC.actx.resume();
    REC.analyser=REC.actx.createAnalyser(); REC.analyser.fftSize=512;
    REC.actx.createMediaStreamSource(REC.stream).connect(REC.analyser);
    REC.dataArr=new Uint8Array(REC.analyser.fftSize); REC.levels=[];
    REC.waveColor=(getComputedStyle(document.documentElement).getPropertyValue("--err").trim())||"#ef4444";
  }catch(e){ REC.analyser=null; }
  REC.mr.start(); REC.state="recording"; REC.t0=Date.now(); recTick();
  REC.timer=setInterval(recTick,500); setRecUI();
  if(REC.analyser) drawWave();
}
function stopRec(cancel){
  if(REC.state!=="recording") return;
  REC.cancel=!!cancel; clearInterval(REC.timer); REC.timer=null;
  try{ REC.mr.stop(); }catch(e){}
}
// 转写中占位气泡:按"录音发起时所属会话"存进 S.voiceRec,切走再切回能补出来(否则像是丢了)
function renderVoicePending(conv){
  const st=S.voiceRec[conv]; if(!st) return;
  const b=addBubble("me","",null,null,true);
  b.classList.add("voicebub");
  b.innerHTML='<span class="vwait"><span class="sp"></span>转写中…</span>';
  st.bubble=b;
}
async function onRecStop(){
  cleanupAudio();   // 停声波分析
  releaseMic();     // 立刻停掉麦克风流,灭掉 iOS 状态栏录音指示灯(权限已按站点记住,下次不再弹框)
  const blob=new Blob(REC.chunks,{type:REC.mime}); const mime=REC.mime;
  REC.mr=null;
  if(REC.cancel || blob.size<1200){ REC.state="idle"; setRecUI(); return; }
  // 记住录音发起时所在的会话:转写这段时间用户可能已切到别的会话,完成后要发到这个会话而非当前会话
  const conv=S.conv;
  const ext = mime.includes("mp4")||mime.includes("mpeg")?"mp4":mime.includes("ogg")?"ogg":mime.includes("wav")?"wav":"webm";
  // 点发送:立即收起录音条,在聊天区冒一个"我"的占位气泡(转写中…),不等结果
  REC.state="transcribing"; setRecUI();
  S.voiceRec[conv]={};
  renderVoicePending(conv);
  await sendVoice(blob, ext, conv);
  REC.state="idle"; setRecUI();
}
// 把一份录音 blob 发去转写;单独抽出来是因为失败后"重试"要能重发同一份 blob,
// 不用再走一遍 startRec() 让用户重新开口(blob 本身没问题时,失败大多是网络/服务抖动)
function retainUnsentText(conv, text, error){
  const current=conv===S.conv, draft=current ? $("#ta").value : readDraft(conv);
  const value=[draft,text].filter(Boolean).join("\n");
  saveDraft(conv,value);
  if(!current) return;
  $("#ta").value=value; autoGrow();
  addBubble("ai","⚠️ "+error+" 文字已保留在草稿。");
}
async function sendVoice(blob, ext, conv){
  const route=conv===S.conv ? modelRequestSnapshot() : (S.voiceRec[conv]?.route || {});
  const marker=agyModelMarker(route.expected_model || "");
  if(S.voiceRec[conv]) S.voiceRec[conv].route=route;
  try{
    const fd=new FormData(); fd.append("audio", blob, "voice."+ext);
    const r=await api("/transcribe",{method:"POST",body:fd});
    const d=await r.json().catch(()=>({}));
    const st=S.voiceRec[conv]; delete S.voiceRec[conv];
    const here=S.conv===conv;   // 转写完成时是否还停留在发起录音的那个会话
    if(r.ok && d.text){
      if(here) st?.bubble?.closest(".row")?.remove();
      if(isModelSwitching(conv) || !route.expected_model || (here && agyCopyActive())){
        retainUnsentText(conv,d.text,"模型尚未确认，消息未发送。"); return;
      }
      // 转写直发不消费键盘里的草稿与附件。
      await sendVoiceText(conv,d.text,route,marker);
    } else if(here && st && st.bubble){ voiceFail(st.bubble, d.error, blob, ext, conv); }
  }catch(e){
    const st=S.voiceRec[conv]; delete S.voiceRec[conv];
    if(S.conv===conv && st && st.bubble) voiceFail(st.bubble, "转写失败:"+e.message, blob, ext, conv);
  }
}
async function sendVoiceText(conv,text,route,marker){
  const here=conv===S.conv;
  const current=here ? modelRequestSnapshot() : route;
  if(current.expected_model!==route.expected_model || current.engine_segment!==route.engine_segment){
    retainUnsentText(conv,text,"模型已变化，消息未发送。"); return;
  }
  const realConv=permConvId(conv), requestId=newClientRequestId();
  const payload={conv:realConv,text,...convOwnership(conv),...route,client_request_id:requestId,
    ...(marker ? {agy_trial_model:marker} : {})};
  S.sendAcks[requestId]=false;
  try{
    const response=await postComposerTurn(payload);
    if(!response.ok){
      const detail=await response.json().catch(()=>({}));
      if(response.status<500 || !await waitForSendAck(requestId)){
        retainUnsentText(conv,text,detail.error || "消息未发送。"); return;
      }
    }
  }catch(error){
    if(!await waitForSendAck(requestId)){
      retainUnsentText(conv,text,"无法确认消息是否送达，请先核对聊天记录。"); return;
    }
  }finally{ delete S.sendAcks[requestId]; }
  if(realConv!==conv){
    if(conv===S.conv) saveComposerAttachments(conv);
    saveDraft(realConv,readDraft(conv));
    S.composerAttachments[realConv]=S.composerAttachments[conv];
    navRetag(conv,realConv);
    const c=S.convs.find(x=>x.conv===conv); if(c){ c.conv=realConv; c.draft=false; }
    if(conv===S.conv) await openConv(realConv);
  }
  loadConvs();
}
// 转写没识别到内容/失败:占位气泡改成提示+按钮,绝不把空内容误发给 Claude。
// 保留这次录到的 blob——"重试"直接重发同一份音频(网络/服务抖动场景不用再开口);
// "重录"才是真正重新说一遍(比如确实啥也没录到)
function voiceFail(b, msg, blob, ext, conv){
  b.classList.remove("voicebub"); b.innerHTML="";
  const t=el("span","vfailtxt"); t.textContent="🎤 "+(msg||"没识别到内容,再说一次");
  const retryBtn=el("button"); retryBtn.type="button"; retryBtn.className="vretry"; retryBtn.textContent="重试";
  retryBtn.onclick=()=>{
    b.classList.add("voicebub"); b.innerHTML='<span class="vwait"><span class="sp"></span>转写中…</span>';
    S.voiceRec[conv]={bubble:b};
    sendVoice(blob, ext, conv);
  };
  const rb=el("button"); rb.type="button"; rb.className="vretry"; rb.textContent="重录";
  rb.onclick=()=>{ const row=b.closest(".row"); if(row) row.remove(); startRec(); };
  b.append(t, retryBtn, rb);
}
$("#micBtn").onclick = ()=>{ if(REC.state==="idle") startRec(); };          // 麦克风:开录
$("#recSend").onclick = e=>{ e.stopPropagation(); if(REC.state==="recording") stopRec(false); }; // 右侧 ↑:完成并发送
$("#recCancel").onclick = e=>{ e.stopPropagation(); stopRec(true); };        // 左侧 ✕:取消
// 兜底:关页/切后台也释放一次,防止极端情况下(录音中直接切走)残留占用
window.addEventListener("pagehide", releaseMic);

// 遥控器只发送键盘事件；不接管蓝牙、录音或系统级快捷键。
window.vococoKeyboard = (()=>{
  const visible=node=>!!node && !node.closest("[hidden]") && node.getClientRects().length>0 && getComputedStyle(node).visibility!=="hidden";
  const editable=node=>!!node?.closest?.('input,textarea,select,[contenteditable="true"],[contenteditable=""]');
  const modalSelector='#app > [id$="Modal"],#imgViewer,dialog[open]';
  const modalCancelSelector='#delCancel,#archCancel,#choiceModalClose,#setClose,#ivClose,#pmCancel,#agCancel,#cfCancel,#stClose,#composerPromptsClose,.pmcancel';
  const popSelector='#projSelPop,#permPop,#effortPop,#modelPop,#cmdPop,#projPop,#gitPop,#ctxPop,#convDocsPop,#noticePop,#convFilterPop,.convmenu';
  const modal=()=>[...document.querySelectorAll(modalSelector)].filter(visible)
    .sort((a,b)=>(parseInt(getComputedStyle(a).zIndex)||0)-(parseInt(getComputedStyle(b).zIndex)||0)).at(-1);
  const chat=()=>!$("#app").hidden && visible($("#chatMain")) && S.surface==="chat";
  const rowSelector='.sidetab,.agrow,.crongrp,.conv,.projadd';
  const conversationSteps={ArrowUp:-1,ArrowDown:1,KeyK:-1,KeyJ:1};
  let sidebarKey=null, focusRevision=0, voiceHeld=false;

  function sidebarItems(){
    return [...$("#sidebar").querySelectorAll(rowSelector)].filter(visible);
  }
  function prepareSidebar(){
    $("#sidebar").querySelectorAll(rowSelector).forEach((node,index)=>{
      node.dataset.keyboardKey=node.dataset.conv || node.dataset.sidebarKey || (node.dataset.cronGroup ? "cron:"+node.dataset.cronGroup :
        node.classList.contains("agrow") ? "agent:"+node.querySelector(".pgname")?.textContent : "item:"+index);
      node.tabIndex=-1;
      if(!node.hasAttribute("role")) node.setAttribute("role","button");
    });
    const rows=sidebarItems();
    const entry=rows.find(node=>node.dataset.keyboardKey===sidebarKey) || rows.find(node=>node.dataset.conv===S.conv) || rows[0];
    if(entry) entry.tabIndex=0;
  }
  function focusItem(node){
    if(!node) return;
    sidebarItems().forEach(row=>row.tabIndex=row===node?0:-1);
    sidebarKey=node.dataset.keyboardKey;
    node.focus({preventScroll:true}); node.scrollIntoView({block:"nearest"});
  }
  function captureSidebar(){
    const active=document.activeElement;
    if(!active.closest?.("#sidebar")) return null;
    const actionRow=active.matches(".cron-row .more") ? active.closest(".cron-row") : null;
    return {key:(actionRow||active).dataset.keyboardKey,more:!!actionRow};
  }
  function restoreSidebar(focus){
    prepareSidebar();
    if(!focus?.key) return;
    const row=sidebarItems().find(node=>node.dataset.keyboardKey===focus.key);
    focusItem(row);
    const more=focus.more && row?.querySelector(".more");
    if(visible(more)) more.focus({preventScroll:true});
  }
  function focusList(){
    expandSidebarResponsive();
    prepareSidebar();
    const rows=sidebarItems();
    focusItem(rows.find(node=>node.dataset.conv===S.conv) || rows.find(node=>node.dataset.keyboardKey===sidebarKey) || rows.find(node=>node.closest("#convBody")) || rows[0]);
  }
  function focusComposer(){
    if(!chat() || modal() || !visible($("#ta")) || $("#ta").disabled) return;
    closeSidebar(); $("#ta").focus({preventScroll:true});
  }
  async function openConversation(conv){
    const opening=openConv(conv), revision=focusRevision;
    await opening;
    if(S.conv!==conv || focusRevision!==revision || modal()) return;
    focusComposer();
  }
  function switchConversation(step){
    // 与当前侧栏展示顺序一致，不把隐藏、折叠或筛掉的会话混进导航。
    const rows=[...$("#convBody").querySelectorAll("[data-conv]")].filter(visible);
    const keys=[...new Set(rows.map(node=>node.dataset.conv))];
    if(!keys.length) return;
    const current=keys.indexOf(S.conv), index=current<0 ? (step>0?0:keys.length-1) : current+step;
    if(index>=0 && index<keys.length) void openConversation(keys[index]);
  }
  function navigateSidebar(e){
    const active=document.activeElement;
    if(!active.closest?.("#sidebar") || editable(active)) return false;
    const rows=sidebarItems(), index=rows.indexOf(active);
    if(index<0) return false;
    if(e.key==="ArrowUp" || e.key==="ArrowDown"){
      focusItem(rows[Math.max(0,Math.min(rows.length-1,index+(e.key==="ArrowDown"?1:-1)))]); return true;
    }
    if((e.key==="ArrowLeft" || e.key==="ArrowRight") && active.classList.contains("agrow")){
      const caret=active.querySelector(".pgcaret:not(.agnone)");
      const expanded=!!caret?.querySelector(".down");
      if(caret && expanded===(e.key==="ArrowLeft")) caret.click();
      return true;
    }
    if(e.key!=="Enter" || e.repeat) return e.key==="Enter";
    if(active.dataset.conv) void openConversation(active.dataset.conv);
    else active.click();
    return true;
  }
  function openFocusedMenu(){
    const row=document.activeElement.closest?.('#sidebar .conv[data-conv]');
    const button=row?.querySelector('.more');
    if(!button) return false;
    openConvMenu(button,row.dataset.conv);
    convMenuEl?.querySelector('button:not(:disabled)')?.focus({preventScroll:true});
    return true;
  }
  function navigateMenu(e){
    const menu=document.activeElement.closest?.('.convmenu');
    if(!menu || !['ArrowUp','ArrowDown','Home','End'].includes(e.key)) return false;
    const items=[...menu.querySelectorAll('button:not(:disabled)')].filter(visible);
    if(!items.length) return false;
    const index=items.indexOf(document.activeElement);
    const next=e.key==='Home' ? 0 : e.key==='End' ? items.length-1 : (index+(e.key==='ArrowUp'?-1:1)+items.length)%items.length;
    items[next].focus({preventScroll:true}); return true;
  }
  function navigateChoices(e){
    const active=document.activeElement;
    const root=active.closest?.(".choice") || (visible($("#choiceModal")) ? $("#choiceModalOpts") : null);
    if(!root || !["ArrowLeft","ArrowRight","ArrowUp","ArrowDown"].includes(e.key)) return false;
    const buttons=[...root.querySelectorAll("button:not(:disabled)")].filter(visible);
    if(!buttons.length) return false;
    const index=buttons.indexOf(active), step=["ArrowLeft","ArrowUp"].includes(e.key)?-1:1;
    const next=index<0 ? (step>0?0:buttons.length-1) : (index+step+buttons.length)%buttons.length;
    buttons[next].focus(); return true;
  }
  function focusChoice(root){
    // 未知选项不猜同意/拒绝，落在容器上，先用方向键选择才能确认。
    root.tabIndex=-1;
    root.focus({preventScroll:true}); root.scrollIntoView({block:"nearest"});
  }
  function choiceAppeared(records){
    const active=document.activeElement;
    const writing=editable(active) && (active!==$("#ta") || active.value.trim());
    if(!chat() || writing || voiceHeld || REC.state!=="idle" || active.closest?.("#sidebar")) return;
    const roots=records.flatMap(record=>[...record.addedNodes]).filter(node=>node.nodeType===1)
      .flatMap(node=>[...(node.matches(".choice")?[node]:[]),...node.querySelectorAll(".choice")]);
    const root=roots.filter(visible).at(-1);
    if(root && !modal()) focusChoice(root);
  }
  function focusModal(){
    const layer=modal(), active=document.activeElement;
    if(!layer || (layer.contains(active) && visible(active) && !active.matches(':disabled') && (editable(active) || active.matches(modalCancelSelector)))) return;
    // 优先落在取消/关闭；没有安全入口就聚焦容器，不默认批准或提交。
    layer.tabIndex=-1;
    const cancel=layer.querySelector(modalCancelSelector);
    (cancel && visible(cancel) && !cancel.disabled ? cancel : layer).focus({preventScroll:true});
  }
  function tabModal(e){
    const layer=modal();
    if(e.key!=='Tab' || e.ctrlKey || e.altKey || e.metaKey || !layer) return false;
    const items=[...layer.querySelectorAll('button,input,select,textarea,a[href],[tabindex]')]
      .filter(node=>node.tabIndex>=0 && !node.matches(':disabled') && !node.closest('[inert]') && visible(node));
    const index=items.indexOf(document.activeElement);
    const next=index<0 ? (e.shiftKey?items.length-1:0) : (index+(e.shiftKey?-1:1)+items.length)%items.length;
    layer.tabIndex=-1;
    (items[next] || layer).focus({preventScroll:true});
    e.preventDefault(); e.stopImmediatePropagation(); return true;
  }
  function escapeLayer(){
    const layer=modal();
    if(layer){
      const cancel=layer.querySelector(modalCancelSelector);
      if(cancel) cancel.click();
      else if(layer.id==="searchModal") closeSearchModal();
      else if(layer.tagName==="DIALOG") layer.close();
      // 没有安全关闭入口的弹窗不穿透到停止操作。
      return true;
    }
    if(visible(convMenuEl)){ closeConvMenu(); return true; }
    const pops=[...document.querySelectorAll(popSelector)].filter(visible);
    if(pops.length){ closeComposerPopovers(); closeHeaderPopovers(); pops.forEach(node=>node.hidden=true); return true; }
    if([...document.querySelectorAll('.artifact-menu-panel:not([hidden])')].some(visible)){
      closeArtifactMenus({type:"keydown",key:"Escape"}); return true;
    }
    if(typeof turnNav!=="undefined" && turnNav.close()) return true;
    if(typeof FIND!=="undefined" && FIND.open){ closeFind(); return true; }
    if(visible($("#docPreview"))){ closeDocPreview(); return true; }
    if($("#sidebar").classList.contains("open")){ closeSidebar(); $("#messages").focus({preventScroll:true}); return true; }
    return false;
  }
  function voiceFocusKey(){
    try{ return localStorage.getItem("vococo_voice_focus_key") || "off"; }catch(e){ return "off"; }
  }
  function handleShortcut(e){
    if(!e.ctrlKey || !e.altKey || e.metaKey || e.shiftKey) return false;
    if(!Object.hasOwn(conversationSteps,e.code) && !['KeyL','KeyI'].includes(e.code)) return false;
    if(modal()) return false;
    e.preventDefault(); e.stopImmediatePropagation();
    if(e.repeat) return true;
    if(e.code==="KeyL") focusList();
    else if(e.code==="KeyI") focusComposer();
    else switchConversation(conversationSteps[e.code]);
    return true;
  }
  function handleMenuShortcut(e){
    const menuKey=(e.ctrlKey && e.altKey && !e.metaKey && !e.shiftKey && e.code==='KeyM') ||
      (!e.ctrlKey && !e.altKey && !e.metaKey && (e.key==='ContextMenu' || (e.shiftKey && e.key==='F10')));
    if(!menuKey || modal() || (!e.repeat && !openFocusedMenu())) return false;
    e.preventDefault(); e.stopImmediatePropagation(); return true;
  }
  function handleKey(e){
    if($("#app").hidden) return;
    // Safari 会把 BTT 的明确会话组合键标为组字；只让会话切换先行，普通选字仍受保护。
    if(Object.hasOwn(conversationSteps,e.code) && handleShortcut(e)) return;
    if(e.isComposing || e.keyCode===229) return;
    if(tabModal(e) || handleMenuShortcut(e) || handleShortcut(e)) return;
    // 不吞语音工具的修饰键；网页只能处理 Safari 实际交付的事件。
    if(e.code===voiceFocusKey() && !e.repeat && !e.ctrlKey && !e.shiftKey){ voiceHeld=true; focusComposer(); return; }
    if(e.key==="Escape"){
      if(!modal() && !visible(convMenuEl) && ((!chat() && !$("#sidebar").classList.contains("open")) || (editable(e.target) && e.target!==$("#ta") && !(typeof FIND!=="undefined" && FIND.open)))) return;
      if(e.repeat){ e.preventDefault(); e.stopImmediatePropagation(); return; }
      const closed=escapeLayer();
      if(!closed && (chat() || (S.surface==="call" && visible($("#messages")))) && !S.stopping?.[S.conv]) void stopReply();
      e.preventDefault(); e.stopImmediatePropagation(); return;
    }
    if(e.key==="Enter" && e.repeat){ e.preventDefault(); e.stopImmediatePropagation(); return; }
    if(e.ctrlKey || e.altKey || e.metaKey || e.shiftKey) return;
    if(navigateChoices(e) || (!modal() && (navigateMenu(e) || navigateSidebar(e)))){ e.preventDefault(); e.stopImmediatePropagation(); return; }
    if(modal() || !chat()) return;
    const active=document.activeElement;
    if(!editable(active) && (active===$("#messages") || active===document.body) && ["ArrowUp","ArrowDown"].includes(e.key)){
      e.preventDefault(); $("#messages").scrollBy({top:(e.key==="ArrowUp"?-1:1)*Math.max(40,$("#messages").clientHeight/5)});
    }
  }
  $("#messages").tabIndex=-1;
  $("#messages").setAttribute("aria-label","对话正文");
  document.addEventListener("focusin",()=>{ focusRevision++; });
  document.addEventListener("keydown",handleKey,true);
  document.addEventListener("keyup",e=>{ if(e.code===voiceFocusKey()) voiceHeld=false; },true);
  window.addEventListener("blur",()=>{ voiceHeld=false; });
  new MutationObserver(choiceAppeared).observe($("#wrap"),{childList:true,subtree:true});
  const modalObserver=new MutationObserver(focusModal);
  document.querySelectorAll(modalSelector.replace('dialog[open]','dialog')).forEach(layer=>{
    modalObserver.observe(layer,{attributes:true,attributeFilter:['hidden','open']});
  });
  focusModal();
  prepareSidebar();
  return {captureSidebar,restoreSidebar,focusComposer,voiceFocusKey};
})();
