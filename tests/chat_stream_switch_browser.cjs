const {chromium}=require('playwright');
const assert=require('node:assert/strict');

async function cachedHistoryScenario(){
  const conv='switch-cached-history', draft='local-switch-cached-history', originalFetch=window.fetch;
  const old={id:701,user:'旧问题',assistant:'旧回复'};
  const pending={id:702,user:'新问题',pending:true,draft:'旧草稿'};
  const latest={id:702,user:'新问题',assistant:'最新完成的回复'};
  const status=$('#latestHistoryStatus');
  const check=(value,message)=>{if(!value) throw new Error(message);};
  const displayed=()=>$('#wrap').textContent;
  const requests=[];
  const nextRequest=async()=>{
    const until=performance.now()+4000;
    while(!requests.length && performance.now()<until) await new Promise(resolve=>setTimeout(resolve,10));
    check(requests.length,'未请求最新历史');
    return requests.shift();
  };
  window.fetch=(path,options)=>{
    if(path==='/history?conv='+conv+'&before=663'){
      return Promise.resolve(new Response(JSON.stringify({turns:[{id:662,user:'更早的问题',assistant:'更早的回复'}]})));
    }
    if(path!=='/history?conv='+conv) return originalFetch(path,options);
    return new Promise((resolve,reject)=>{
      options.signal?.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
      requests.push((turns,status=200)=>resolve(new Response(JSON.stringify({turns,has_more:false}),{status})));
    });
  };
  try{
    await openConv(draft);
    delete S.histCache[conv]; delete S.histPaging[conv];
    await idbSet('hist:'+conv,[old,pending]); // 覆盖刷新后仅磁盘有历史的切回。
    handleEvent({type:'done',conv,turn_id:702,text:latest.assistant});
    const opened=openConv(conv);
    const first=await nextRequest();
    check(displayed().includes(old.assistant) && !displayed().includes(pending.draft),'同步前应显示旧回复，不应复活旧草稿');
    check(status.dataset.state==='loading' && !status.hidden && getComputedStyle(status).display==='flex','旧回复下方缺少加载反馈');
    check($('#wrap').nextElementSibling===status && !$('#convLoading').classList.contains('on'),'加载提示应位于消息尾部，不覆盖缓存');
    await reloadHistory(true);
    check(!requests.length,'打开中的重载应该延后，不能并行落入旧快照');
    handleEvent({type:'done',conv,turn_id:702,text:latest.assistant});
    first([old,pending]);
    const refreshed=await nextRequest();
    check(!status.hidden && !displayed().includes(pending.draft),'终态撞上旧请求时不要闪回草稿');
    refreshed([old,latest]);
    await opened;
    check(displayed().includes(latest.assistant) && status.hidden,'更新成功后应补齐最新回复并收起提示');
    (await nextRequest())([old,latest]);
    const until=performance.now()+4000;
    while(S.historyRefreshPending?.[conv] && performance.now()<until) await new Promise(resolve=>setTimeout(resolve,10));
    check(!S.historyRefreshPending?.[conv],'延后的刷新应正常完成');

    const failed=openConv(conv);
    (await nextRequest())(null,500);
    await failed;
    check(displayed().includes(latest.assistant) && status.dataset.state==='error','失败时应保留内容并退出加载状态');

    const abandoned=openConv(conv);
    await nextRequest();
    await openConv(draft);
    await abandoned;
    check(status.hidden && !displayed().includes(latest.assistant),'切走后旧请求不得污染新会话');

    const olderCached=Array.from({length:38},(_,i)=>({...old,id:663+i}));
    histCacheSet(conv,[...olderCached,old,pending]);
    const failedSnapshot=openConv(conv);
    (await nextRequest())(null,500);
    await failedSnapshot;
    await loadEarlierHistory();
    check(displayed().includes('更早的回复') && !displayed().includes(pending.draft),'上翻旧历史不能复活草稿');

    histCacheSet(conv,[pending]);
    const failedWithoutMessages=openConv(conv);
    (await nextRequest())(null,500);
    await failedWithoutMessages;
    check(!status.hidden && status.dataset.state==='unavailable','没有可用缓存时也要提示加载失败');

    const tallOld={...old,assistant:'旧段落\n\n'.repeat(50)};
    const tallLatest={...latest,assistant:'新段落\n\n'.repeat(35)};
    const frame=()=>new Promise(requestAnimationFrame);
    const paint=async()=>{await frame(); await frame();};
    const messages=$('#messages'), distance=()=>messages.scrollHeight-messages.clientHeight-messages.scrollTop;
    const settledAtBottom=async()=>{
      const until=performance.now()+1000;
      do{ await paint(); }while(distance()>1 && followMessageBottom && performance.now()<until);
      return distance()<=1;
    };
    const reduced=matchMedia('(prefers-reduced-motion: reduce)').matches;
    await openConv(draft);
    renderTurns([tallOld],draft);
    await paint();
    const beforeSwitch=messages.scrollTop;
    check(beforeSwitch>100,'旧会话应已停在长历史底部');
    histCacheSet(conv,[]);
    const coldOpen=openConv(conv);
    // 在最新历史返回前让浏览器布局空消息区，产生一个尚未派发的 scroll 事件。
    check(messages.scrollTop<beforeSwitch,'清空旧会话后浏览器应收回滚动位置');
    (await nextRequest())([tallOld,tallLatest]);
    await coldOpen;
    check(await settledAtBottom(),'切会话时旧内容触发的 scroll 事件不能取消初次定位');

    await openConv(draft);
    renderTurns([tallOld],draft);
    check(await settledAtBottom(),'切换前长历史应在底部');
    delete S.histCache[conv];
    let finishCacheRead;
    const originalIdbGet=idbGet, originalOverflowAnchor=messages.style.overflowAnchor;
    idbGet=key=>key==='hist:'+conv ? new Promise(resolve=>{ finishCacheRead=resolve; }) : originalIdbGet(key);
    // 模拟未恢复旧滚动锚点的浏览器布局，不能依赖浏览器碰巧补偿滚动位置。
    messages.style.overflowAnchor='none';
    try{
      const pendingSwitch=openConv(conv);
      // 模拟磁盘缓存未读完时，键盘/视口变化排队请求一次跟滚。
      window.visualViewport.dispatchEvent(new Event('resize'));
      await paint();
      const oldTop=messages.scrollTop;
      finishCacheRead(null);
      // 只等 openConv 的缓存续跑，不等下一帧派发清空旧内容产生的 scroll。
      await Promise.resolve();
      const respond=requests.shift();
      check(respond,'缓存读取结束后应已请求最新历史');
      check(messages.scrollTop<oldTop,'新历史出来前旧滚动位置应被收回');
      respond([tallOld,tallLatest]);
      await pendingSwitch;
      check(await settledAtBottom(),'视口变化不能提前结束新会话的首次定位');
    }finally{
      idbGet=originalIdbGet;
      messages.style.overflowAnchor=originalOverflowAnchor;
    }

    const startReading=async()=>{
      await new Promise(resolve=>requestAnimationFrame(()=>setTimeout(resolve,0)));
      messages.scrollTop=300;
      await paint();
      check(!followMessageBottom,'主动上翻后应停止跟随');
      return messages.scrollTop;
    };
    for(const mode of ['append','reading','unchanged','append-layout','retry-layout','retry-reading-layout']){
      histCacheSet(conv,[tallOld]);
      const opened=openConv(conv), respond=await nextRequest();
      check(await settledAtBottom(),'先定位到缓存末尾');
      let previous=mode==='reading' ? await startReading() : messages.scrollTop;
      const flushStatusLayout=mode.endsWith('-layout');
      const originalSetStatus=setLatestHistoryStatus;
      if(flushStatusLayout) setLatestHistoryStatus=state=>{
        originalSetStatus(state);
        if(!state) void messages.scrollTop;  // 提示收起时浏览器可能立即重算布局和滚动范围。
      };
      try{
        if(mode.startsWith('retry-')){
          respond(null,500);
          await opened;
          check(status.dataset.state==='error' && await settledAtBottom(),'刷新失败后应保留提示并停在缓存末尾');
          if(mode==='retry-reading-layout') previous=await startReading();
          const retry=reloadHistory(true);
          (await nextRequest())([tallOld,tallLatest]);
          await retry;
        }else{
          respond(mode==='unchanged'?[tallOld]:[tallOld,tallLatest]);
          await opened;
        }
      }finally{ setLatestHistoryStatus=originalSetStatus; }
      if(flushStatusLayout){
        check(status.hidden && $('#wrap [data-tid="'+latest.id+'"]'),'应补齐最新回复并收起加载提示');
        if(mode==='retry-reading-layout'){
          await paint();
          check(Math.abs(messages.scrollTop-previous)<=1,'重试成功不能拉走正在读旧消息的用户');
        }else check(await settledAtBottom(),'加载提示收起不应把会话留在倒数第二条回复');
        continue;
      }
      if(mode==='append') scrollDown(true);  // 同帧流式重放也会请求跟随底部。
      await frame();
      if(mode==='append' && !reduced){
        check(messageScrollFrame && distance()>1,'补齐消息后应有可见的滚动过程');
        messages.dispatchEvent(new Event('touchstart'));
        messages.dispatchEvent(new WheelEvent('wheel',{deltaY:40}));
        messages.dispatchEvent(new WheelEvent('wheel',{deltaX:40,deltaY:-1}));
        check(messageScrollFrame,'轻触、向下或横向滚动不应取消滚底');
        messages.scrollTop+=distance()-20;
        const scrolledDown=messages.scrollTop;
        await frame();
        check(messages.scrollTop>=scrolledDown-1,'动画不能拉回已向下滚到的位置');
        const until=performance.now()+2000;
        while(messageScrollFrame && performance.now()<until) await frame();
      }else{
        check(!messageScrollFrame,'阅读旧消息、无新增或减少动效时不应播放动画');
      }
      if(mode==='reading') check(Math.abs(messages.scrollTop-previous)<=1,'阅读位置不应被拉回底部');
      else check(await settledAtBottom(),'跟随模式应落在最新消息底部');
    }
    if(!reduced){
      scrollDown(true);
      check(await settledAtBottom(),'开始动画打断用例前应先回到底部');
      messages.scrollTop-=20;
      lastMessageScrollTop=messages.scrollTop;
      scrollDown(true,true);
      await frame();
      check(messageScrollFrame,'小幅上翻前应存在滚动动画');
      lastMessageScrollTop=messages.scrollTop;
      messages.scrollTop-=10;
      trackMessageScroll();
      check(!messageScrollFrame && !followMessageBottom,'不足 80 像素的主动上翻也应终止动画');
    }
    scrollDown(true,true);
    await openConv(draft);
    await frame();
    check(!messageScrollFrame,'换会话后不能启动上一会话排队的滚动动画');
  }finally{ window.fetch=originalFetch; }
}

(async()=>{
  const [origin,token]=process.argv.slice(2);
  const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  try{
    const page=await browser.newPage({serviceWorkers:'block'}), errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.goto(origin); await page.fill('#pw',token); await page.click('#loginBtn');
    await page.waitForFunction(()=>!$('#app').hidden);
    // 只替换历史数据；会话切换、事件缓冲、快照及重绘均走正式页面代码。
    let draft='开头。', pending=true;
    await page.route('**/history?conv=switch-a',route=>route.fulfill({json:{turns:[{
      id:501,user:'测试切换',pending,draft:pending?draft:'',assistant:pending?'':draft,
    }],has_more:false}}));
    await page.evaluate(async()=>{
      await openConv('switch-a');
      handleEvent({type:'start',conv:'switch-a',id:101});
      handleEvent({type:'text',conv:'switch-a',id:102,seg:0,text:'开头。'});
      await openConv('local-switch-b');
      handleEvent({type:'text',conv:'switch-a',id:103,seg:0,text:'开头。中间。'});
      await openConv('switch-a');
    });
    assert.equal(await page.evaluate(()=>streamText(S.stream)),'开头。中间。','快照恢复必须补上后台对同段全文的更新');
    draft='开头。中间。追平。';
    await page.evaluate(()=>reloadHistory(true));
    assert.equal(await page.evaluate(()=>[...S.stream.flow.querySelectorAll('.seg')].map(n=>n.dataset.raw).join('')),draft,'断流时历史草稿仍能追平显示');
    draft='开头。中间。追平。结尾。';
    await page.evaluate(text=>{
      handleEvent({type:'text',conv:'switch-a',id:104,seg:0,text});
      handleEvent({type:'done',conv:'switch-a',id:105,turn_id:501,text});
    },draft);
    const actual=await page.evaluate(()=>[...$('#wrap').querySelectorAll('.row.ai .seg')].map(n=>n.dataset.raw||n.textContent).join(''));
    assert.equal(actual,draft,'切回 A 后历史追平，再继续同段全文吐字，最终正文不能重复');
    assert.equal(await page.locator('#wrap .row.ai').count(),1);
    assert.equal(await page.locator('#wrap .status').count(),0);
    pending=false;
    await page.evaluate(()=>reloadHistory(true));
    assert.equal(await page.locator('#wrap .row.ai').count(),1,'完成后重载历史仍只有一条回复');
    // 漏掉完成事件后，HTTP 核对必须同时清理详情、侧栏及可重放快照。
    pending=true; draft='等待收尾';
    await page.evaluate(async()=>{
      await openConv('local-switch-b'); await openConv('switch-a');
      handleEvent({type:'start',conv:S.conv});
      handleEvent({type:'text',conv:S.conv,seg:0,text:'等待收尾'});
    });
    pending=false; draft='权威完成内容';
    await page.evaluate(()=>reloadHistory(true));
    assert.equal(await page.evaluate(()=>!!S.live['switch-a']),false,'历史确认完成后侧栏必须停止运行状态');
    assert.equal(await page.evaluate(()=>!!S.streamSnap['switch-a']),false);
    assert.equal(await page.locator('#wrap .status').count(),0);
    await page.evaluate(async()=>{ await openConv('local-switch-b'); await openConv('switch-a'); });
    assert.equal(await page.evaluate(()=>!!S.stream),false,'切回不能复活已完成的回复');
    assert.equal(await page.locator('#wrap .row.ai').count(),1);
    // 草稿不带段号：覆盖同段、多段、丢失末帧和上游改写，不能拿它伪造真实段号。
    for(const scenario of [
      {name:'同段分次追上',initial:['甲'],draft:'甲乙丙',updates:[[0,'甲乙'],[0,'甲乙丙丁']],final:'甲乙丙丁'},
      {name:'工具前后多个段',initial:['甲','乙'],draft:'甲乙丙',updates:[[2,'丙丁']],final:'甲乙丙丁'},
      {name:'工具之后收尾',initial:['甲'],draft:'甲乙',updates:[],final:'甲乙',tool:true},
      {name:'末帧丢失',initial:['甲'],draft:'甲乙',updates:[],final:'甲乙丙'},
      {name:'完成事件无全文',initial:['甲'],draft:'甲乙',updates:[],final:undefined,expected:'甲乙'},
      {name:'正文改写',initial:['甲'],draft:'甲乙',updates:[[0,'重新回答']],final:'重新回答'},
    ]){
      pending=true; draft=scenario.initial.join('');
      await page.evaluate(async initial=>{
        await openConv('local-switch-b'); await openConv('switch-a');
        handleEvent({type:'start',conv:S.conv});
        initial.forEach((text,seg)=>handleEvent({type:'text',conv:S.conv,seg,text}));
      },scenario.initial);
      draft=scenario.draft;
      await page.evaluate(()=>reloadHistory(true));
      await page.evaluate(async scenario=>{
        for(const [seg,text] of scenario.updates) handleEvent({type:'text',conv:S.conv,seg,text});
        if(scenario.tool){
          handleEvent({type:'tool_start',conv:S.conv,name:'Bash',tool_id:'order-tool'});
          handleEvent({type:'tool_input',conv:S.conv,name:'Bash',tool_id:'order-tool',input:{command:'pwd'}});
          handleEvent({type:'tool_end',conv:S.conv,name:'Bash',tool_id:'order-tool',ok:true});
          await openConv('local-switch-b'); await openConv('switch-a');
        }
        handleEvent({type:'done',conv:S.conv,turn_id:501,text:scenario.final});
      },scenario);
      const text=await page.evaluate(()=>[...$('#wrap').querySelectorAll('.row.ai .seg')].map(n=>n.dataset.raw||n.textContent).join(''));
      assert.equal(text,scenario.expected||scenario.final,scenario.name);
      assert.equal(await page.locator('#wrap .row.ai').count(),1,scenario.name);
      if(scenario.tool) assert.deepEqual(await page.evaluate(()=>[...$('#wrap .flow').children].map(n=>n.classList.contains('seg')?n.dataset.raw:'工具')),['甲','乙','工具'],'快照恢复及收尾保持正文与工具顺序');
    }
    // 主会话正在输出时收到定时结果：不能打断输出，也不能永久漏刷。
    for(const terminal of ['done','cancelled']){
      let finished=false;
      await page.route('**/history?conv=agent-feed',route=>route.fulfill({json:{turns:[
        {id:601,user:'当前问题',pending:!finished,assistant:finished?'当前回答':'',draft:finished?'':'当前'},
        {id:602,user:'',pending:false,assistant:'定时结果已到达'},
      ],has_more:false}}));
      await page.evaluate(async()=>{
        await openConv('local-switch-b');
        S.conv='agent-feed'; S.stream=null; $('#wrap').replaceChildren();
        handleEvent({type:'start',conv:S.conv});
        handleEvent({type:'text',conv:S.conv,seg:0,text:'当前'});
        handleEvent({type:'agent_run',conv:S.conv});
      });
      assert.equal(await page.evaluate(()=>streamText(S.stream)),'当前','外部结果不能打断当前输出');
      assert.equal(await page.evaluate(()=>S.historyRefreshPending?.['agent-feed']),true);
      // 强制核对仍在运行的历史，也不能丢掉待补刷标记。
      await page.evaluate(()=>reloadHistory(true));
      assert.equal(await page.evaluate(()=>S.historyRefreshPending?.['agent-feed']),true);
      finished=true;
      await page.evaluate(type=>handleEvent({type,conv:S.conv,turn_id:601,text:'当前回答'}),terminal);
      await page.waitForFunction(()=>$('#wrap').textContent.includes('定时结果已到达'));
      assert.equal(await page.evaluate(()=>S.historyRefreshPending?.['agent-feed']),undefined);
      await page.unroute('**/history?conv=agent-feed');
    }
    await page.evaluate(cachedHistoryScenario);
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({ok:true,scenarios:10}));
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
