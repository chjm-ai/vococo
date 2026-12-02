// 旧模型设置脚本入口；现在校验聊天模型页不再展示高级配置，并覆盖显示和隐藏回执。
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const assert=require('node:assert/strict');
const dir=path.join(__dirname,'../vococo/gateway/adapters/web_static');
const core=fs.readFileSync(path.join(dir,'app-core.js'),'utf8');
const settings=fs.readFileSync(path.join(dir,'settings.js'),'utf8');
const context=vm.createContext({assert,console,
  $:()=>({}), vococoLazy:{ready(){}}, document:{activeElement:null},
  esc:value=>String(value).replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('"','&quot;')});

const scenario=`
const relay='relay/claude-sonnet', agy='agy-native:gemini-pro-orchestrator-neon';
SET.data.models={providers:[{api_key:'old-credential'}],verbosities:{[relay]:{value:'high'}}};
SET.data.model_visibility=[{id:relay,label:'中转 <Claude>',source:'中转',disabled:false}];
SET.data.native_models=[{id:agy,label:'Orchestrator (Neon)',group:'agy-native',disabled:true}];
const S={models:{choices:[]}, model:relay};
let failed=false, changes=[], reads=0, releaseOld;
async function api(url,options){
  if(url.endsWith('section=native_models')){
    const result=SET.data.native_models.map(row=>({...row}));
    if(++reads===1) await new Promise(resolve=>releaseOld=resolve);
    return {ok:true,json:async()=>({native_models:result})};
  }
  changes.push([url,JSON.parse(options.body)]);
  return {ok:!failed,json:async()=>failed?{error:'暂时无法保存'}:{ok:true}};
}
async function loadModels(){ S.models={choices:modelPickerRows().filter(m=>!m.disabled)}; }
(async()=>{
  const markup=modelListHtml(false);
  const [shown, hidden]=markup.split('<details');
  assert.match(shown,/中转 &lt;Claude>/);
  assert.match(shown,/aria-label="隐藏 中转 &lt;Claude>"/);
  assert.doesNotMatch(shown,/Orchestrator/);
  assert.match(hidden,/^ id="mdHidden">/);
  assert.match(hidden,/已隐藏 · 1/);
  assert.match(hidden,/aria-label="显示 Orchestrator \\(Neon\\)"/);
  assert.doesNotMatch(markup,/old-credential|思考摘要|输出详细程度|添加服务商|<input|<select/);
  const button={dataset:{modeltgl:agy}};
  const stale=loadSetSection('native_models');
  await toggleModelVisibility(button);
  releaseOld(); await stale;
  assert.equal(reads,2,'旧目录回包不能覆盖已保存的可见性');
  assert.deepEqual(changes[0],['/settings/model',{action:'toggle',id:agy,disabled:false}]);
  assert.equal(SET.data.native_models[0].disabled,false);
  assert.equal(S.model,relay);
  failed=true;
  await toggleModelVisibility(button);
  assert.equal(SET.data.native_models[0].disabled,false);
  assert.equal(SET.modelVisibilityError,'暂时无法保存');
  assert.equal(button.disabled,false);
})()
`;
Promise.resolve(vm.runInContext(core.slice(core.indexOf('function html(strings'),core.indexOf('// 标题栏弹层互斥'))+
  settings+'\n'+scenario,context)).catch(error=>{console.error(error);process.exitCode=1;});
