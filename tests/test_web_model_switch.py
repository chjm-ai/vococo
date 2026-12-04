"""用真实的网页发送函数验证模型回执与语音转写的路由。"""
import shutil
import subprocess
from pathlib import Path

import pytest


STATIC = Path(__file__).parents[1] / "vococo/gateway/adapters/web_static"


def _run_node(source, scenario):
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node.js")
    result = subprocess.run([node, "-e", source + "\n" + scenario], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_handoff_dialog_is_not_inside_a_surface_hidden_by_chat_mode():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    # 必须是通话、工作台和普通聊天之外的独立弹窗，否则 showModal 也不可见。
    dialog = page.index('<dialog id="modelHandoffDialog"')
    assert page.index('</main>', page.index('<main id="workbenchView"')) < dialog
    assert dialog < page.index('<main id="callView"')


def test_model_menu_keeps_quota_for_hidden_antigravity_models():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    source = page[page.index("function modelShort("):page.index("var usageTipEl =")]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const hidden="agy-native:gemini-pro-orchestrator-neon";
const agy=["agy-native:gemini-4-neon", "Gemini 4 Neon", "agy-native"];
const apiModel=["deepseek-flash", "DeepSeek Flash", "api"];
const S={surface:"chat", model:hidden, models:{choices:[agy,apiModel],
  chosen_model:hidden, chosen_native_label:"Orchestrator (Neon)", agy_quota:true}};
const pop={querySelector:()=>null, querySelectorAll:()=>[]};
const $=()=>pop, esc=x=>x, agyCopyActive=()=>false, startQuotaResetClock=()=>{}, hideUsageTip=()=>{};
let quotaArgs;
const loadModelQuotas=(...args)=>{ quotaArgs=args; };
const renders=id=>pop.innerHTML.includes('data-m="'+id+'"');
renderModelPop();
assert.ok(!renders(hidden)); assert.ok(renders(agy[0]));
assert.equal(modelShort(curModel()),"Orchestrator (Neon)","已有会话仍显示当前模型名");
S.models.choices=[apiModel];
renderModelPop();
assert.match(pop.innerHTML,/Antigravity<\/span><span class="mgmeta"><span class="mreset" data-m="agy-native"><\/span><button class="mring" data-m="agy-native"/,
  "即使隐藏全部 AGY 模型，也要保留重置时间和额度圆环");
assert.deepEqual(quotaArgs,[[apiModel],true]);
S.surface="call";
renderModelPop();
assert.ok(!renders("agy-native"));
assert.deepEqual(quotaArgs,[[apiModel],false]);
''')


def test_model_menu_distinguishes_native_codex_from_relay_and_hides_it_in_calls():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    source = page[page.index("function modelShort("):page.index("var usageTipEl =")]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const relay=["gpt-6-luna", "Luna", "codex"], native=["codex-native:gpt-6-luna", "GPT-6 Luna", "codex-native"];
const S={surface:"chat", model:native[0], models:{choices:[relay,native]}};
const pop={querySelector:()=>null, querySelectorAll:()=>[]};
const $=()=>pop, esc=x=>x, agyCopyActive=()=>false, loadModelQuotas=()=>{}, hideUsageTip=()=>{};
const startQuotaResetClock=()=>{};
renderModelPop();
assert.match(pop.innerHTML,/GPT 中转/);
assert.match(pop.innerHTML,/Codex 原生/);
assert.match(pop.innerHTML,/data-m="codex-native:gpt-6-luna"/);
S.surface="call";
renderModelPop();
assert.doesNotMatch(pop.innerHTML,/codex-native:gpt-6-luna/);
''')


def test_open_model_menu_updates_when_a_saved_visibility_change_arrives():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    source = page[page.index("async function loadModels()"):page.index("async function reloadSavedModels(")]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const active="gpt-6.2-sol", agy="agy-native:gemini-pro-orchestrator-argon";
const S={conv:"session:test",model:active,models:{choices:[[active,"GPT","codex"]],chosen_model:active,agy_quota:true}};
const permConvId=id=>id, sessionModels=new Map(), pop={hidden:true}, $=()=>pop;
let modelsLoadSeq=0, renders=0, resolve;
const setModel=model=>{ S.model=model; }, renderModelPop=()=>{ renders++; };
const api=()=>new Promise(ok=>resolve=ok);
(async()=>{
  const reloading=loadModels();
  pop.hidden=false;
  resolve({ok:true,json:async()=>({...S.models,choices:[...S.models.choices,[agy,"Argon","agy-native"]]})});
  await reloading;
  assert.equal(renders,1); assert.equal(S.model,active);
})().catch(error=>{console.error(error);process.exitCode=1;});
''')


def test_agy_quota_draws_ring_and_preserves_official_details():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    source = page[page.index("async function loadUsage("):page.index("function metaRow(")]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const model="agy-native", choices=[["agy-native:gemini","Gemini",model]];
const quotaCache={}, quotaGroupData={}, QUOTA_GROUPS=[model], QUOTA_ARC=50.27, esc=x=>x;
let now=1800000000000, calls=0, agyQuotaRequest=null, visibleTip;
startQuotaResetClock=()=>{};
Date.now=()=>now;
const limit={label:"5 小时", utilization:0.75, remaining_fraction:0.25, resets_at:now/1000+10};
const weekly={label:"每周", utilization:0.20, remaining_fraction:0.8, resets_at:now/1000+7200};
const data={provider:"agy", primary_limit:limit, groups:[{name:"Gemini Models", limits:[limit,weekly]},
  {name:"Claude and GPT models", limits:[{...weekly,utilization:1,remaining_fraction:0,resets_at:null}]}],
  fetched_at:now/1000, expires_at:now/1000+86400};
let reply={status:200, body:data};
const api=async(path,opts,behavior)=>{
  assert.equal(path,"/api/usage?model=agy-native");
  assert.equal(behavior.trackService,false);
  calls++;
  const {status,body}=reply;
  return {ok:status===200, status, json:async()=>body};
};
const arc={style:{}, setAttribute(key,value){ this[key]=value; }}, tip={};
const ring={dataset:{m:model}, querySelector:selector=>selector===".qa"?arc:tip};
const reset={dataset:{m:model}};
const pop={hidden:false, querySelectorAll:selector=>selector===".mring"?[ring]:[reset]};
const $=()=>pop, usageTipRing=ring, showUsageTip=()=>{ visibleTip=tip.innerHTML; };
(async()=>{
  loadModelQuotas(choices);
  loadModelQuotas(choices);
  await agyQuotaRequest;
  assert.equal(calls,1,"模型菜单重绘复用进行中的请求");
  assert.match(reset.textContent,/重置/);
  assert.equal(ring.dataset.state,"ok");
  assert.equal(+arc["stroke-dashoffset"],QUOTA_ARC*0.25,"圆环采用尚有余量的 Gemini，而不是已用完的 Claude");
  assert.match(visibleTip,/剩余最多.*25\.0%.*官方 CLI · 查询于.*Gemini Models.*5 小时.*剩 25\.0%.*重置.*每周.*剩 80\.0%.*Claude and GPT models.*剩 0\.0%.*重置时间未知/);
  now+=10000;
  applyUsageRow(model,data);
  assert.equal(reset.textContent,"待更新");
  assert.equal(arc.style.stroke,"var(--dim2)");
  assert.match(visibleTip,/5 小时.*待更新.*每周.*剩 80\.0%/);
  assert.doesNotMatch(visibleTip,/25\.0%/);
  applyUsageRow(model,{...data,stale:true,refresh_error:"官方 CLI 暂未返回额度"});
  assert.equal(reset.textContent,"上次记录");
  assert.match(visibleTip,/上次记录.*官方 CLI 暂未返回额度.*剩 25\.0%/);
  now=data.expires_at*1000;
  applyUsageRow(model,data);
  assert.match(visibleTip,/暂无近期额度/);
  reply={status:502, body:{provider:"agy", error:"官方 CLI 提示：当前地区不支持 Antigravity"}};
  loadModelQuotas(choices);
  assert.ok(!(model in quotaGroupData),"旧快照不能覆盖新查询的加载态");
  await agyQuotaRequest;
  assert.equal(calls,2,"后续打开时由服务端提供缓存");
  assert.equal(reset.textContent,"额度未获取");
  assert.match(visibleTip,/当前地区不支持 Antigravity/);
  assert.doesNotMatch(visibleTip,/%/);
})().catch(e=>{console.error(e);process.exitCode=1;});
''')


def test_web_waits_for_model_ack_and_does_not_send_queue_implicitly():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    source = page[page.index("var modelSwitching ="):page.index('$("#modelBtn").onclick')]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const old="agy-native:gemini-4-neon", next="gpt-6.2-sol";
const job={text:"未发送的原话"};
const S={conv:"x", models:{chosen_model:old}, sending:{}, pending:{x:[job]}};
const permConvId=x=>x, hideUsageTip=()=>{}, agyCopyActive=()=>false;
const curModel=()=>S.models.chosen_model;
const setModel=id=>{ S.models.chosen_model=id; };
const drawPending=()=>{}, updateUsageMeta=()=>{}, reloadSavedModels=async()=>{};
let modelsLoadSeq=0, disabled=false, calls=[], alerts=[], resolveChoice;
const box={};
const dialog={showModal(){}, addEventListener(_,fn){ resolveChoice=fn; }};
const $=name=>name==="#modelHandoffDialog" ? dialog : box;
const window={alert:text=>alerts.push(text)};
const updateSendBtn=()=>{ disabled=isModelSwitching(); };
let resolveAck;
const api=async (path, opts)=>{
  calls.push(JSON.parse(opts.body));
  if(calls.length===1) return {ok:false,json:async()=>({code:"handoff_required"})};
  return new Promise(resolve=>{ resolveAck=resolve; });
};
(async()=>{
  const pending=pickModel(next);
  assert.equal(curModel(),old);
  assert.equal(disabled,true);
  while(!resolveChoice) await Promise.resolve();
  dialog.returnValue="recent"; resolveChoice();
  while(!resolveAck) await Promise.resolve();
  assert.equal(curModel(),old,"等待服务端确认期间不得乐观改模型");
  assert.equal(calls[1].handoff,"recent");
  assert.equal(calls[1].previous_model,old);
  resolveAck({ok:true,json:async()=>({chosen_model:next})}); await pending;
  assert.equal(curModel(),next);
  assert.equal(disabled,false);
  assert.equal(job.modelMismatch,true,"原待发消息只能由用户明确重试");
  assert.equal(job.text,"未发送的原话");
  const second=pickModel(old);
  while(calls.length!==3) await Promise.resolve();
  resolveAck({ok:false,json:async()=>({error:"会话忙碌"})}); await second;
  assert.equal(curModel(),next);
  assert.deepEqual(alerts,["会话忙碌"]);
})().catch(e=>{console.error(e);process.exitCode=1;});
''')


def test_gemini_gpt_uses_one_request_per_switch_without_confirmation():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    source = page[page.index("var modelSwitching ="):page.index('$("#modelBtn").onclick')]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const gemini="agy-native:gemini-4-neon", gpt="gpt-6.2-sol";
const S={conv:"x", models:{chosen_model:gemini, engine_segment:"original"}, sending:{}, pending:{}};
const permConvId=x=>x, hideUsageTip=()=>{}, agyCopyActive=()=>false;
const curModel=()=>S.models.chosen_model, setModel=id=>{ S.models.chosen_model=id; };
const drawPending=()=>{}, updateUsageMeta=()=>{}, updateSendBtn=()=>{}, reloadSavedModels=async()=>{};
let modelsLoadSeq=0, calls=[];
const $=id=>{ assert.notEqual(id,"#modelHandoffDialog"); return {querySelectorAll:()=>[]}; };
const window={alert: text=>{ throw new Error(text); }};
const api=async(path, opts)=>{
  const body=JSON.parse(opts.body); calls.push(body);
  assert.equal(path,"/model");
  assert.equal(body.previous_model,curModel());
  assert.equal(body.handoff,undefined);
  return {ok:true,json:async()=>({chosen_model:body.model, engine_segment:"segment-"+calls.length})};
};
(async()=>{
  await pickModel(gpt); assert.equal(curModel(),gpt);
  await pickModel(gemini); assert.equal(curModel(),gemini);
  assert.deepEqual(calls.map(call=>call.model),[gpt,gemini]);
})().catch(e=>{console.error(e);process.exitCode=1;});
''')


def test_context_recovers_from_sidebar_without_hiding_ordinary_turn_usage():
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    sidebar = (STATIC / "sidebar.js").read_text(encoding="utf-8")
    source = page[page.index("const CTX_WINDOW"):page.index("function updateUsageMeta(")]
    source += page[page.index("function metaRow("):page.index("function copyConvId(")]
    source += sidebar[sidebar.index("async function readConvsPage("):sidebar.index("function loadConvsSoon(")]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const agy="agy-native:gemini-4-neon", sdk="claude-sonnet-5-5";
const S={conv:"x",models:{engine_segment:"a"},voiceSidebar:{},convs:[]};
const permConvId=x=>x, isDraftConv=()=>false, esc=x=>x, ic=()=>"", modelShort=x=>x;
const curModel=()=>S.model;
const setModel=x=>{ S.model=x; renderMeta(); };
const nodes=new Map();
const $=id=>nodes.get(id) || nodes.set(id,{style:{},classList:{toggle(){}}}).get(id);
const applyConvs=(d, refresh)=>{ S.convs=d; refillCurrentMeta(refresh); };
const prefetchHistories=()=>{}, idbSet=()=>{};
let respond;
const loadConvs=()=>readConvsPage('/conversations?limit=20',S.convFilter);
const api=()=>new Promise(resolve=>{ respond=d=>resolve({json:async()=>d}); });
const snap=(used)=>({conv:"x",chosen_model:agy,model:agy,ctx_tokens:used,ctx_window:1000,engine_segment:"a"});
(async()=>{
  setMeta(snap(50));
  const missed=loadConvs(); respond([snap(200)]); await missed;
  assert.equal($("#ctxPct").textContent,"20%","侧栏能补回漏掉的同一会话段用量");
  const delayed=loadConvs(); setMeta(snap(300)); respond([snap(200)]); await delayed;
  assert.equal($("#ctxPct").textContent,"30%","迟到的侧栏回执不能覆盖实时快照");
  setMeta({chosen_model:sdk,model:sdk,last_in:12,last_out:9,last_cache:3,total_tokens:24});
  assert.equal($("#ctxPct").textContent,"—");
  for(const label of ["本轮新增输入","其中缓存复用","本轮输出","累计消耗"]){
    assert.ok($("#ctxPop").innerHTML.includes(label));
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
''')


def test_manual_voice_transcript_has_its_pinned_model_and_preserves_draft():
    js = (STATIC / "composer.js").read_text(encoding="utf-8")
    source = js[js.index("function agyModelMarker("):js.index("async function send(")]
    source += js[js.index("function postComposerTurn("):js.index("// /send 已入队")]
    source += js[js.index("function retainUnsentText("):js.index("// 转写没识别到内容")]
    _run_node(source, r'''
const assert=require("node:assert/strict");
const agy="agy-native:gemini-4-neon";
let model=agy, saved, resolveTranscript, sends=[];
const row={remove(){}};
const bubble={classList:{remove(){}},closest:()=>row};
const S={conv:"x",voiceRec:{x:{bubble}}, models:{engine_segment:"segment-1"},sendAcks:{}};
const curModel=()=>model, isModelSwitching=()=>false, agyCopyActive=()=>false;
const ta={value:"已有草稿"}, $=()=>ta, autoGrow=()=>{}, addBubble=()=>{};
const saveDraft=(key,text)=>{ saved={key,text}; };
const permConvId=x=>x, convOwnership=()=>({agent_id:"general"}), newClientRequestId=()=>"request-id";
const loadConvs=()=>{};
const api=(path,opts)=>{
  if(path==="/send") { sends.push(JSON.parse(opts.body)); return Promise.resolve({ok:true}); }
  return new Promise(resolve=>{resolveTranscript=()=>resolve({ok:true,json:async()=>({text:"口述内容"})});});
};
(async()=>{
  const first=sendVoice(new Blob(["x"]),"webm","x"); resolveTranscript(); await first;
  assert.equal(sends[0].agy_trial_model,agy);
  assert.equal(sends[0].engine_segment,"segment-1");
  assert.equal(sends[0].expected_model,agy);
  assert.equal(sends[0].images,undefined);
  assert.equal(ta.value,"已有草稿");
  S.voiceRec.x={bubble};
  const second=sendVoice(new Blob(["x"]),"webm","x"); model="gpt-6.2-sol";
  resolveTranscript(); await second;
  assert.equal(sends.length,1);
  assert.deepEqual(saved,{key:"x",text:"已有草稿\n口述内容"});
})().catch(e=>{console.error(e);process.exitCode=1;});
''')
