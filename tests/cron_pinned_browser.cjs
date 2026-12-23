const {chromium}=require('playwright');
const assert=require('node:assert/strict');

(async()=>{
  const [origin,token,conv,device]=process.argv.slice(2);
  const browser=await chromium.launch({headless:true,...(process.env.CHROME_PATH?{executablePath:process.env.CHROME_PATH}:{})});
  try{
    const page=await browser.newPage(device==='mobile'?{viewport:{width:390,height:844},isMobile:true,hasTouch:true,userAgent:'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148'}:{});
    const errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.goto(origin);
    await page.fill('#pw',token); await page.click('#loginBtn');
    await page.waitForFunction(()=>!$('#app').hidden && S.cronJobs.length===1);
    // 模拟旧版本曾把这条任务加入「稍后」，不依赖已移除的界面入口。
    await page.evaluate(conv=>pinConv(conv,true),conv);
    await page.waitForFunction(()=>S.cronJobs[0].pinned===true);
    await page.evaluate(async conv=>{ await openConv(conv); openAgentPanelTab('tasks'); },conv);
    await page.locator('#apBody .aptask .more').click();
    const reminder=page.locator('.convmenu [data-cron-reminder-id]');
    await reminder.waitFor();
    assert.equal(await reminder.count(),1);
    assert.equal(await page.locator('.convmenu').getByText('稍后处理').count(),0);
    await page.getByRole('button',{name:'关闭主动提醒',exact:true}).click();
    await page.waitForFunction(()=>S.cronJobs[0].reminders_enabled===false);
    await page.reload();
    await page.waitForFunction(()=>!$('#app').hidden && S.cronJobs.length===1);
    await page.evaluate(conv=>openConv(conv),conv);
    await page.waitForFunction(()=>!$('#convCronMore').hidden);
    if(await page.locator('#apClose').isVisible()) await page.locator('#apClose').click();
    await page.locator('#convCronMore').click();
    assert.equal(await page.locator('.convmenu').getByText('稍后处理').count(),0);
    await page.getByRole('button',{name:'打开主动提醒',exact:true}).click();
    await page.waitForFunction(()=>S.cronJobs[0].reminders_enabled===null);
    await page.evaluate(()=>{ S.sideTab='pinned'; renderConvs(); expandSidebarResponsive(); });
    assert.equal(await page.locator('#convBody .conv[data-conv="'+conv+'"]').count(),0);
    assert.equal(await page.evaluate(()=>S.cronJobs[0].enabled),true);
    assert.deepEqual(errors,[]);
    console.log('定时任务：提醒双向切换、刷新持久化、旧稍后标记不再展示');
  }finally{ await browser.close(); }
})().catch(error=>{console.error(error);process.exit(1);});
