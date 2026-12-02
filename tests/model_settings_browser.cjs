// 真实设置页脚本 + 隔离的 aiohttp 接口；不碰生产配置。
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const {spawn}=require('node:child_process');
const {chromium}=require(process.env.PLAYWRIGHT_MODULE||'playwright');
const root=path.resolve(__dirname,'..');
const staticDir=path.join(root,'vococo/gateway/adapters/web_static');
const serverCode=`
import tempfile
from pathlib import Path
from aiohttp import web
from vococo import config
from vococo.gateway import agy_trial, settings_store
from vococo.gateway.adapters.web import WebAdapter

async def native_spec():
    return {'models': {'agy-native:gemini-pro-orchestrator-neon': {'label': 'Orchestrator (Neon)'}}}

with tempfile.TemporaryDirectory() as directory:
    config.WEB_AUTH_TOKEN = ''
    config.AI_BRAIN_DIR = Path(directory)
    settings_store._PATH = Path(directory) / 'settings.json'
    settings_store.upsert_web_provider('codex-gpt', {'base_url':'http://127.0.0.1:8317','api_key':'fake-key','model':'gpt-6.1-sol'})
    settings_store.set_web_default_model('gpt-6.1-sol')
    agy_trial.native_spec = native_spec
    adapter = WebAdapter()
    app = web.Application()
    app.add_routes([web.get('/settings',adapter._handle_settings),web.get('/models',adapter._handle_models),web.post('/settings/model',adapter._handle_settings_model)])
    async def fixture(request): return web.Response(text='<html><body></body></html>',content_type='text/html')
    app.router.add_get('/',fixture)
    web.run_app(app,host='127.0.0.1',port=0,print=lambda text: print(text,flush=True))
`;
(async()=>{
  const server=spawn('uv',['run','python','-u','-c',serverCode],{cwd:root,env:{...process.env,CLAUDE_CODE_OAUTH_TOKEN:'test-token'}});
  let browser, stderr='';
  server.stderr.on('data',data=>{stderr+=data;});
  try{
    const origin=await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(new Error('服务启动超时 '+stderr)),20000);
      server.once('exit',code=>{clearTimeout(timer);reject(new Error('服务退出 '+code+' '+stderr));});
      server.stdout.on('data',data=>{const found=String(data).match(/http:\/\/127\.0\.0\.1:\d+/);if(found){clearTimeout(timer);resolve(found[0]);}});
    });
    browser=await chromium.launch({headless:true,executablePath:process.env.PLAYWRIGHT_EXECUTABLE});
    const page=await browser.newPage();
    await page.goto(origin);
    await page.setContent('<button id="setClose"></button><div id="setTabs"></div><div id="setModal"><div class="setbox"><div class="setbody"><div class="setpane" id="setPane"></div></div></div></div><div id="modelPop" hidden></div>');
    await page.addStyleTag({path:path.join(staticDir,'styles.css')});
    await page.addScriptTag({content:`
      const $=selector=>document.querySelector(selector);
      const S={model:'gpt-6.1-sol',models:{},conv:''};
      const vococoLazy={ready(){}}, sessionModels=new Map(), permConvId=id=>id;
      let modelsLoadSeq=0;
      function setModel(id){ S.model=id||''; }
      const ic=()=>'';
      const esc=value=>String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
      const api=(url,options)=>fetch(url,options);
      function closeSidebar(){}
    `});
    const index=fs.readFileSync(path.join(staticDir,'index.html'),'utf8');
    await page.addScriptTag({content:index.match(/async function loadModels\(\)\{[\s\S]*?\n\}/)[0]});
    const core=fs.readFileSync(path.join(staticDir,'app-core.js'),'utf8');
    await page.addScriptTag({content:core.slice(core.indexOf('function html(strings'),core.indexOf('// 标题栏弹层互斥'))});
    await page.addScriptTag({path:path.join(staticDir,'settings.js')});
    await page.evaluate(async()=>{await loadModels();SET.tab='models';await openSettings();});
    await page.locator('#mdHidden > summary').waitFor();
    assert.equal(await page.locator('#mdHidden').getAttribute('open'),null);
    await page.locator('#mdHidden > summary').click();
    const agy='[data-modelrow="agy-native:gemini-pro-orchestrator-neon"]';
    await page.locator('#mdHidden '+agy+' button').click();
    await page.locator('#mdShown '+agy).waitFor();
    await page.locator('#mdShown '+agy+' button').click();
    await page.locator('#mdHidden '+agy).waitFor({state:'attached'});
    const gpt='[data-modelrow="gpt-6.1-sol"]';
    await page.locator('#mdShown '+gpt+' button').click();
    await page.waitForFunction(()=>!S.models.choices.some(m=>m[0]==='gpt-6.1-sol'));
    assert.equal(await page.evaluate(()=>S.model),'gpt-6.1-sol');
    assert.equal(await page.locator('#setPane input, #setPane select').count(),0);
    console.log('PASS: 原生模型可恢复、可重新隐藏；聊天当前模型未切换。');
  }finally{if(browser) await browser.close();server.kill();}
})().catch(error=>{console.error(error);process.exitCode=1;});
