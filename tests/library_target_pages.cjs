// 独立接口夹具：选第 21 个引用目标，不改侧栏、不向真实会话发消息。
const {chromium}=require('playwright');
const fs=require('node:fs'), path=require('node:path'), assert=require('node:assert/strict');
const root=path.resolve(__dirname,'../vococo/gateway/adapters/web_static');
(async()=>{
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_PATH});
  try{
    const page=await browser.newPage(), calls=[], errors=[];
    page.on('pageerror',error=>errors.push(error.message));
    const first=Array.from({length:20},(_,i)=>({conv:'session:'+i,title:'目标 '+i}));
    const last={conv:'session:20',title:'页外目标'}, cursor='[1,"session:19"]';
    let legacy=false;
    await page.route('http://localhost:8401/**',async route=>{
      const url=new URL(route.request().url()), file=path.join(root,url.pathname==='/'?'index.html':url.pathname);
      if(fs.existsSync(file) && fs.statSync(file).isFile()) return route.fulfill({path:file});
      let data={};
      if(url.pathname==='/conversations') data={main:{},conversations:first};
      if(url.pathname==='/conversations' && !url.searchParams.has('scope') && url.searchParams.get('summary')==='0'){
        calls.push({query:Object.fromEntries(url.searchParams),token:route.request().headers()['x-auth-token']});
        data=legacy ? {conversations:[...first,last]} : {conversations:[first[19],last],next_cursor:null,has_more:false};
      }
      if(url.pathname==='/history') data={turns:[]};
      return route.fulfill({json:data});
    });
    await page.goto('http://localhost:8401');
    await page.evaluate(async({first,cursor})=>{
      await vococoLazy.load('library'); S.token='fixture';
      $('#app').hidden=false; $('#login').style.display='none'; S.convFilter='active';
      S.convs=first; S.conv=LIB.returnConv='main'; S.surface='library'; $('#libraryView').hidden=false;
      S.sidebarPages={conversations:{head:{filter:'active',next_cursor:cursor}}};
      LIB.selected={id:'fixture',kind:'website',title:'测试作品'};
      $('#libraryDetail').showModal(); renderLibraryDetail();
    },{first,cursor});
    const more=page.getByRole('button',{name:'加载更多目标会话'}), target=page.locator('#libraryTarget');
    assert.equal(calls.length,0); assert.equal(await target.locator('option').count(),21);
    await more.click(); await target.selectOption(last.conv);
    assert.deepEqual(calls,[{query:{limit:'20',filter:'active',summary:'0',cursor},token:'fixture'}]);
    assert.equal(await target.locator('option').count(),22); assert.equal(await more.isVisible(),false);
    assert.equal(await page.evaluate(()=>S.convs.length),20);
    await page.evaluate(()=>{S.sending['session:20']=true;});
    const add=page.getByRole('button',{name:'加入待发送附件'});
    await add.click(); assert.match(await page.locator('#libraryDetailMessage').innerText(),/正在发送/);
    await page.evaluate(()=>{delete S.sending['session:20']; S.sidebarPages=null;});
    await add.click(); await page.waitForFunction(()=>S.conv==='session:20' && S.libraryRefs.length===1);
    assert.equal(await page.locator('#convTitle').innerText(),last.title);
    assert.equal(await page.evaluate(()=>S.libraryRefs[0].id),'fixture');
    legacy=true;
    await page.evaluate(()=>{
      S.conv=LIB.returnConv='main'; LIB.selected={id:'old',kind:'website',title:'旧服务端'};
      $('#libraryDetail').showModal(); renderLibraryDetail();
    });
    assert.equal(calls.length,1); await more.click(); await target.selectOption(last.conv);
    assert.equal(calls.length,2); assert.equal(calls[1].query.cursor,undefined);
    assert.equal(await target.locator('option').count(),22); assert.equal(await more.isVisible(),false);
    assert.deepEqual(errors,[]); console.log('PASS: 引用选择器按需续页、带认证与筛选、去重、忙碌保护、页外目标元数据和待发送附件、旧版无游标响应');
  }finally{ await browser.close(); }
})().catch(error=>{ console.error(error); process.exitCode=1; });
