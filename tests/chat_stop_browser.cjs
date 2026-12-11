const {chromium}=require('playwright');
const assert=require('node:assert/strict');
(async()=>{
  const [origin,token]=process.argv.slice(2);
  const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  try{
    const page=await browser.newPage({serviceWorkers:'block'}), errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.goto(origin); await page.fill('#pw',token); await page.click('#loginBtn');
    await page.waitForFunction(()=>!$('#app').hidden);
    let aborts=0;
    await page.route('**/abort',route=>{aborts++; return route.fulfill({json:{ok:true,stopped:true}});});
    await page.evaluate(async()=>{
      await openConv('local-stop-a');
      S.convs.push({conv:S.conv,title:'停止测试',turns:1});
      handleEvent({type:'start',conv:S.conv});
      handleEvent({type:'text',conv:S.conv,seg:0,text:'已有部分回复'});
    });
    await page.locator('#wrap .statusstop').click();
    await page.waitForFunction(()=>!S.stream);
    assert.deepEqual(errors,[]);
    // 取消期间已在途的帧不能复活已经停止的回复。
    await page.evaluate(()=>handleEvent({type:'thinking',conv:S.conv,text:'迟到的思考'}));
    assert.equal(await page.evaluate(()=>!!S.live[S.conv]),false);
    await page.waitForTimeout(2700);
    await page.evaluate(()=>handleEvent({type:'text',conv:S.conv,seg:0,text:'收尾超过两秒的旧回复'}));
    assert.equal(await page.locator('#wrap .status').count(),0);
    assert.ok((await page.locator('#wrap').innerText()).includes('已有部分回复'));
    await page.evaluate(async()=>{
      await openConv('local-stop-b');
      handleEvent({type:'start',conv:S.conv});
      handleEvent({type:'thinking',conv:'local-stop-a',text:'后台迟到帧'});
    });
    assert.equal(await page.evaluate(()=>!!S.live['local-stop-a']),false);
    assert.equal(await page.locator('#wrap .status').count(),1,'停止 A 不能干扰 B');
    await page.evaluate(async()=>{
      handleEvent({type:'cancelled',conv:'local-stop-a'});
      handleEvent({type:'done',conv:S.conv,text:'B 完成'});
      await openConv('local-stop-a');
    });
    assert.equal(aborts,1);
    await page.evaluate(()=>{
      handleEvent({type:'start',conv:S.conv});
      handleEvent({type:'thinking',conv:S.conv,text:'新轮思考'});
      handleEvent({type:'cancelled',conv:S.conv});
    });
    assert.equal(await page.evaluate(()=>!!S.live[S.conv]),false,'远端取消同样清空进行中缓冲');
    assert.equal(await page.locator('#wrap .status').count(),0);

    // 队列操作交给服务端；取消/完成帧都不能由浏览器重新提交消息。
    const items=[{id:'first',text:'仍然排队',names:[],status:'waiting'},
      {id:'second',text:'优先发送',names:[],status:'waiting'}];
    let submits=0, action;
    await page.route('**/outbox?*',route=>{
      const conv=new URL(route.request().url()).searchParams.get('conv');
      return route.fulfill({json:{items:conv==='stop-queue'?items:[]}});
    });
    await page.route('**/outbox/action',route=>{
      action=route.request().postDataJSON(); items.pop();
      return route.fulfill({json:{ok:true}});
    });
    await page.route('**/send',route=>{submits++; return route.fulfill({json:{ok:true}});});
    await page.evaluate(async()=>{
      await openConv('stop-queue');
      handleEvent({type:'start',conv:S.conv});
      $('#ta').value='未发送的新草稿';
    });
    const buttons=page.getByRole('button',{name:'停止当前回复并立即发送'});
    assert.deepEqual(await buttons.nth(1).locator('svg path').evaluateAll(paths=>paths.map(p=>p.getAttribute('d'))),
      ['M5 3h14','m18 13-6-6-6 6','M12 7v14']);
    await buttons.nth(1).click();
    await page.waitForFunction(()=>$('#pending').textContent.includes('仍然排队') && !$('#pending').textContent.includes('优先发送'));
    assert.deepEqual(action,{conv:'stop-queue',id:'second',action:'now'});
    await page.evaluate(()=>{
      handleEvent({type:'cancelled',conv:S.conv});
      handleEvent({type:'user',conv:S.conv,text:'优先发送',from_outbox:true});
      handleEvent({type:'done',conv:S.conv,text:'第二条完成'});
    });
    assert.equal(submits,0);
    assert.equal(await page.locator('#wrap .row.me').filter({hasText:'优先发送'}).count(),1);
    assert.equal(await page.locator('#ta').inputValue(),'未发送的新草稿');
    await page.evaluate(()=>{ S.pending[S.conv][0].text='很长的待发送消息'.repeat(30); drawPending(); });
    for(const width of [320,375,390,768,1280]){
      await page.setViewportSize({width,height:812});
      const sizes=await page.locator('#pending .pnow').evaluate(button=>{
        const row=button.closest('.pi'), box=button.getBoundingClientRect(), bounds=row.getBoundingClientRect();
        return {fits:box.left>=bounds.left && box.right<=bounds.right,width:box.width,height:bounds.height,
          font:parseFloat(getComputedStyle(row).fontSize),icon:button.querySelector('svg').getBoundingClientRect().width};
      });
      assert.ok(sizes.fits); assert.equal(sizes.width,40); assert.ok(sizes.height>=56);
      assert.equal(sizes.font,15); assert.equal(sizes.icon,24);
    }

    // 文本面板在真实发送帧之后显示气泡，服务端 start 前不可停止。
    await page.unroute('**/send'); await page.unroute('**/abort');
    await page.evaluate(()=>openCallView({fresh:true}));
    const current=await page.evaluate(()=>S.conv), stops=[];
    let payload;
    await page.route('**/send',route=>{
      payload=route.request().postDataJSON();
      return route.fulfill({json:{ok:true,queued:true}});
    });
    await page.route('**/abort',route=>{
      stops.push(route.request().postDataJSON());
      return route.fulfill({json:{ok:true,stopped:true}});
    });
    await page.fill('#ta','等待状态测试'); await page.click('#sendBtn');
    await page.waitForFunction(()=>!S.sending[S.conv]);
    await page.evaluate(()=>handleEvent({type:'user',conv:S.conv,text:'等待状态测试',from_outbox:true}));
    await page.waitForSelector('#callView #wrap .status',{timeout:3000});
    assert.equal(await page.locator('#callView #wrap .statusstop').count(),0);
    await page.evaluate(()=>handleEvent({type:'start',conv:S.conv}));
    for(const width of [320,375,390,768,1280]){
      await page.setViewportSize({width,height:844});
      for(const theme of ['dark','light']){
        await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);
        const status=page.locator('#callView #wrap .status');
        assert.ok(await status.isVisible());
        const bounds=await status.locator('.statusstop').boundingBox();
        assert.ok(bounds && bounds.x>=0 && bounds.x+bounds.width<=width);
      }
    }
    await page.locator('#callView #wrap .statusstop').click();
    await page.waitForSelector('#callView #wrap .status',{state:'hidden'});
    assert.deepEqual(stops,[{conv:current}]);
    await page.evaluate(()=>handleEvent({type:'cancelled',conv:S.conv}));
    await page.unroute('**/send');
    await page.route('**/send',route=>route.fulfill({status:400,json:{error:'测试失败'}}));
    await page.fill('#ta','失败测试'); await page.click('#sendBtn');
    await page.waitForFunction(()=>$('#wrap').textContent.includes('测试失败'));
    assert.equal(await page.inputValue('#ta'),'失败测试');
    await page.waitForSelector('#callView #wrap .status',{state:'hidden'});
    await page.locator('#file').setInputFiles({name:'chat-report.txt',mimeType:'text/plain',buffer:Buffer.from('聊天附件内容')});
    await page.waitForFunction(()=>S.files.length===1 && !!S.files[0].id);
    await page.click('#sendBtn');
    await page.waitForFunction(()=>!S.sending[S.conv] && S.files.length===1);
    assert.equal(await page.locator('#wrap .row.me').filter({hasText:'chat-report.txt'}).count(),0);
    await page.unroute('**/send');
    await page.route('**/send',route=>{
      payload=route.request().postDataJSON(); return route.fulfill({json:{ok:true,queued:true}});
    });
    await page.fill('#ta',''); await page.click('#sendBtn');
    await page.waitForFunction(()=>!S.sending[S.conv] && S.files.length===0);
    assert.equal(payload.conv,current); assert.equal(payload.text,''); assert.equal(payload.files.length,1);
    await page.evaluate(()=>handleEvent({type:'user',conv:S.conv,text:'附件',attachment_names:['chat-report.txt'],from_outbox:true}));
    assert.equal(await page.locator('#wrap .row.me').filter({hasText:'chat-report.txt'}).count(),1);
    await page.evaluate(()=>handleEvent({type:'done',conv:S.conv,text:'附件已处理'}));
    await page.waitForFunction(()=>$('#wrap').textContent.includes('附件已处理'));
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({ok:true,aborts,chatStops:stops.length,chatAttachments:true}));
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exit(1);});
