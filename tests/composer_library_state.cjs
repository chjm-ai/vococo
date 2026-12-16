// 执行真实 composer 函数；仅替换 DOM 和网络，验证附件状态而非代码文本。
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const assert=require('node:assert/strict');
const source=fs.readFileSync(path.join(__dirname,'../vococo/gateway/adapters/web_static/composer.js'),'utf8');
const input={value:'原草稿',focus(){}}, callView={hidden:true};
const S={conv:'one',images:[{data:'image',media_type:'image/png'}],audios:[{id:'audio',filename:'audio'}],
  files:[{id:'file',filename:'file'}],libraryRefs:[{id:'art',title:'作品'}],composerAttachments:{},
  pendingChoice:{},streamSnap:{},sending:{},inflightComposer:{},localSent:{},sendAcks:{},convs:[],stream:null,
  live:{},pending:{}};
const original=JSON.parse(JSON.stringify({images:S.images,audios:S.audios,files:S.files,libraryRefs:S.libraryRefs}));
const drafts={};
const ownership={agent_id:'general',project_hash:null};
const noop=()=>{};
let payload,headers,release,accepted=false;
const notices=[];
const storage=new Map();
const context=vm.createContext({S,console,setTimeout,clearTimeout,Promise,_chatAnchor:null,
  sessionStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)},
  window:{addEventListener:noop,removeEventListener:noop},
  scrollDown:noop,updateEmpty:noop,drawPending:noop,outboxAccepted:async()=>accepted,
  scheduleConvsRender:noop,isModelSwitching:()=>false,agyCopyActive:()=>false,curModel:()=>"",
  choiceId:()=>"do-not-approve",discardStream:()=>S.stream=null,
  updateSendBtn:noop,refreshPending:noop,endSidebarSend:noop,renderProjSelChip:noop,
  $:selector=>selector==='#ta'?input:callView,renderThumbs:noop,autoGrow:noop,closeCmdMenu:noop,
  saveDraft:(conv,text)=>drafts[conv]=text??input.value,restoreDraft:conv=>input.value=drafts[conv]||'',
  readDraft:conv=>drafts[conv]||'',clearDraft:conv=>delete drafts[conv],ensureStream:()=>S.stream={},
  convOwnership:conv=>{assert.equal(conv,'one');return ownership;},
  addBubble:(_,text)=>{notices.push(text);return {closest:()=>({remove:noop}),append:noop};},
  api:async(url,options)=>{headers=options.headers;payload=JSON.parse(options.body);return await new Promise(resolve=>release=resolve);}
});
vm.runInContext(source.slice(0,source.indexOf('// 静默发命令'))+'\nrenderOutgoing=()=>{}; this.outgoing=localOutgoing;',context);
const plain=value=>JSON.parse(JSON.stringify(value));
const attachments=()=>plain({images:S.images,audios:S.audios,files:S.files,libraryRefs:S.libraryRefs});
(async()=>{
  const scenario=process.argv[2];
  if(scenario==='resume_attachments'){
    context.outboxAttempt('one',{id:'old-id',text:'原草稿',hasAttachments:true});
    context.readOutbox=async(conv,id)=>{assert.equal(id,'old-id');return {accepted:false,in_flight:true};};
    await context.send('原草稿');
    assert.equal(payload,undefined); assert.match(notices.at(-1),/仍在确认/);
    context.readOutbox=async()=>({accepted:true,in_flight:false});
    await context.send('原草稿');
    assert.equal(payload,undefined); assert.match(notices.at(-1),/已接收/);
    assert.equal(input.value,'原草稿'); assert.deepEqual(attachments(),original);
  }else if(scenario==='isolation'){
    context.saveComposerState();
    S.conv='two';context.restoreComposerState('two');
    assert.deepEqual(plain({images:S.images,audios:S.audios,files:S.files,libraryRefs:S.libraryRefs}),
      {images:[],audios:[],files:[],libraryRefs:[]});
    S.libraryRefs=[{id:'two-art'}];context.saveComposerState();
    S.conv='one';context.restoreComposerState('one');
    assert.deepEqual(plain(S.composerAttachments.one),original);
    assert.deepEqual(plain(S.libraryRefs),original.libraryRefs);
    assert.deepEqual(plain(S.composerAttachments.two.libraryRefs),[{id:'two-art'}]);
  }else{
    if(scenario==='busy') S.live.one=[{type:'text'}];
    let ready;
    if(scenario==='upload'){
      S.files[0].status='uploading';
      S.files[0].done=new Promise(resolve=>ready=resolve);
      S.files[0].retry=()=>{S.files.length;};
    }
    const text=scenario==='publish_retry' ? '发布' : '原草稿';
    const pending=context.send(text,null,{reuseBubble:true,manualText:scenario==='publish_retry'});
    assert.deepEqual(attachments(),{images:[],audios:[],files:[],libraryRefs:[]});
    assert.equal(input.value,'');
    const item=[...context.outgoing.values()][0];
    assert.equal(item.queued,scenario==='busy');
    if(scenario==='upload'){
      assert.equal(item.state,'uploading');
      assert.equal(payload,undefined);
      item.snapshot.files[0].status='done'; ready();
      await new Promise(resolve=>setImmediate(resolve));
    }
    assert.equal(item.state,'sending');
    assert.equal(payload.client_request_id,item.id);
    assert.equal(payload.persist_queue,true);
    assert.equal(payload.conv,'one');
    assert.equal(payload.agent_id,ownership.agent_id);
    assert.equal(payload.project_hash,ownership.project_hash);
    assert.deepEqual(payload.files,[{id:'file'}]);
    assert.deepEqual(payload.library_refs,['art']);
    if(scenario==='background'){
      S.conv='two';S.libraryRefs=[{id:'new-art'}];input.value='第二会话草稿';
    }
    if(['accepted','busy','upload'].includes(scenario)){
      const newFile={id:'new-file'};
      S.files.push(newFile); input.value='原草稿'; // 文本相同也必须保留下一条。
      release({ok:true}); await pending;
      assert.equal(input.value,'原草稿');
      assert.deepEqual(plain(S.files),[newFile]);
      assert.equal(S.sending.one,undefined);
      assert.equal(item.state,'accepted');
      if(scenario==='accepted') assert.equal(context.outgoingBusy('one'),true);
      if(scenario==='busy'){
        context.reconcileOutgoing('one',[{id:item.id,status:'waiting'}]);
        assert.equal(item.remote,true);
      }
      context.takeOutgoing({conv:'one',client_request_id:item.id},false);
      assert.equal(context.outgoing.size,0);
      return;
    }
    if(scenario==='late_ack'){
      context.waitForSendAck=async()=>false;
      let checked;
      context.outboxAccepted=()=>new Promise(resolve=>checked=resolve);
      release({ok:false,status:502,json:async()=>({})});
      await new Promise(resolve=>setImmediate(resolve));
      context.acceptOutgoingReceipt('one',item.id);
      checked(false); await pending;
      assert.equal(item.state,'accepted');
      return;
    }
    if(scenario==='publish_retry' || scenario==='expired_upload'){
      const expired=scenario==='expired_upload';
      const file=item.snapshot.files[0];
      file.retry=()=>{file.id='uploaded-again';file.status='done';};
      release({ok:false,status:400,json:async()=>({code:expired ? 'upload_expired' : 'rejected'})});
      await pending;
      assert.equal(item.state,'failed');
      if(expired) assert.equal(file.id,null);
      else S.pendingChoice.one={publish_approval:true};
      const retry=context.send(text,null,{...item.opts,outgoing:item});
      assert.equal(headers['X-Vococo-Chat-Retry'],'1');
      assert.equal(payload.publish_reply,undefined);
      assert.equal(payload.persist_queue,true);
      assert.equal(payload.client_request_id,item.id);
      assert.deepEqual(payload.files,[{id:expired ? 'uploaded-again' : 'file'}]);
      release({ok:true}); await retry;
      return;
    }
    if(scenario==='uncertain'){
      const sent=payload;
      context.waitForSendAck=async()=>false;
      release({ok:false,status:502,json:async()=>({})}); await pending;
      assert.equal(item.state,'uncertain');
      const retry=context.send('原草稿',null,{outgoing:item});
      await new Promise(resolve=>setImmediate(resolve));
      assert.deepEqual(payload,sent);
      context.acknowledgeSend(item.id); context.waitForSendAck=async()=>true;
      release({ok:false,status:502,json:async()=>({})}); await retry;
      assert.equal(item.state,'accepted');
      return;
    }
    release({ok:false,status:400,json:async()=>({error:'拒绝'})}); await pending;
    assert.equal(item.state,'failed');
    assert.equal(S.sending.one,undefined);
    if(scenario==='background'){
      assert.equal(input.value,'第二会话草稿');
      assert.deepEqual(plain(S.libraryRefs),[{id:'new-art'}]);
      S.conv='one';context.restoreComposerState('one');
    }
    input.value='下一条'; context.editOutgoing(item);
    assert.equal(input.value,'原草稿\n下一条');
    assert.deepEqual(attachments(),original);
  }
  console.log('通过：'+scenario);
})().catch(error=>{console.error(error);process.exitCode=1;});
