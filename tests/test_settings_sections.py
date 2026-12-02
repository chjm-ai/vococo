"""设置按分区读取：服务端不能先拼全量；客户端不让旧响应覆盖当前页签。"""
import shutil
import subprocess
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from vococo import config, providers
from vococo.gateway import settings_store
from vococo.gateway.adapters.web import WebAdapter


@pytest.mark.anyio
async def test_scoped_settings_skip_unrelated_readers_and_preserve_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'WEB_AUTH_TOKEN', '')
    monkeypatch.setattr(config, 'AI_BRAIN_DIR', tmp_path)
    store = tmp_path / 'settings.json'
    monkeypatch.setattr(settings_store, '_PATH', store)
    settings_store.upsert_web_provider('relay', {'api_key': 'test', 'base_url': 'https://example.org', 'model': 'example'})
    original = store.read_bytes()
    adapter = WebAdapter()
    app = web.Application()
    app.router.add_get('/settings', adapter._handle_settings)
    app.router.add_post('/settings/mcp/vococo', adapter._handle_settings_mcp_vococo)
    async with TestClient(TestServer(app)) as client:
        with monkeypatch.context() as m:
            def unexpected(*args, **kwargs):
                pytest.fail('请求了无关设置')
            m.setattr(settings_store, 'list_skills', unexpected)
            m.setattr(providers, 'available_models', unexpected)
            m.setattr(adapter, '_list_brain_files', unexpected)
            assert set(await (await client.get('/settings?section=mcp')).json()) == {'mcp'}
            assert (await client.get('/settings?section=bogus')).status == 400
        monkeypatch.setattr(settings_store, 'list_skills', lambda: [])
        full = await (await client.get('/settings')).json()
        assert set(full) == {'models', 'mcp', 'skills', 'files', 'brain_dir'}
        for section in ['skills', 'mcp', 'models', 'memory']:
            result = await (await client.get('/settings', params={'section': section})).json()
            if section == 'memory':
                assert result == {'files': [f for f in full['files'] if f['group'] == 'memory']}
            elif section == 'models':
                assert full['models']['builtin'] == full['models']['choices']
                assert result == {'models': {k: v for k, v in full['models'].items() if k != 'builtin'}}
                assert result['models']['providers'][0]['api_key'] == 'test'
            else:
                assert result == {section: full[section]}
        assert store.read_bytes() == original
        assert (await client.post('/settings/mcp/vococo', json={'enabled': False})).status == 200
        after = await (await client.get('/settings')).json()
        assert not after['mcp']['vococo_enabled']
        assert {k: v for k, v in after.items() if k != 'mcp'} == {k: v for k, v in full.items() if k != 'mcp'}


def test_frontend_reads_only_current_tab_and_coalesces_stats():
    node = shutil.which('node')
    if not node:
        pytest.skip('需要 Node 执行设置前端逻辑')
    static = Path(__file__).resolve().parents[1] / 'vococo/gateway/adapters/web_static'
    script = (static / 'settings.js').read_text() + (static / 'stats.js').read_text()
    test = """
const assert=require('node:assert/strict');
const modal={hidden:true}, pane={}, $=s=>s==='#setModal'?modal:pane;
const vococoLazy={ready(){}}, closeSidebar=()=>{};
const pending=[], paths=[];
function api(url){ paths.push(url); return new Promise(resolve=>pending.push(data=>resolve({ok:true,json:async()=>data}))); }
""" + script + """
let draws=[];
renderAppearancePane=()=>draws.push('appearance'); renderMcpPane=()=>draws.push('mcp');
renderSkillPane=()=>draws.push('skill'); drawStats=()=>draws.push(ST.data?.range||'loading');
(async()=>{
  SET.tab='appearance'; await openSettings(); assert.deepEqual(paths,[]);
  SET.tab='mcp'; const first=renderSetTab(), second=renderSetTab();
  SET.tab='skill'; const skills=renderSetTab();
  pending[1]({skills:{items:[]}}); await skills;
  pending[0]({mcp:{external:['relay']}}); await Promise.all([first,second]);
  assert.deepEqual(draws,['appearance','skill']);
  SET.tab='mcp'; await renderSetTab(); assert.equal(draws.at(-1),'mcp');
  assert.deepEqual(SET.data,{skills:{items:[]},mcp:{external:['relay']}});
  assert.deepEqual(paths,['/settings?section=mcp','/settings?section=skills']);
  SET.tab='stats'; const old=renderSetTab(), same=renderSetTab();
  ST.range='7d'; const current=loadStats(); pending[3]({range:'7d'}); await current;
  pending[2]({range:'30d'}); await Promise.all([old,same]);
  assert.equal(draws.at(-1),'7d'); ST.range='30d'; await loadStats(); assert.equal(draws.at(-1),'30d');
  closeSettings(); await openSettings();
  assert.deepEqual(paths.slice(2),['/stats?range=30d','/stats?range=7d']);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    result = subprocess.run([node, '-'], input=test, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_model_list_shows_overrides_once_and_can_filter_hidden_models():
    node = shutil.which('node')
    if not node:
        pytest.skip('需要 Node 执行设置前端逻辑')
    static = Path(__file__).resolve().parents[1] / 'vococo/gateway/adapters/web_static'
    core = (static / 'app-core.js').read_text()
    script = core[core.index('function html(strings'):core.index('// 标题栏弹层互斥')]
    script += (static / 'settings.js').read_text()
    test = """
const assert=require('node:assert/strict');
const $=()=>({}), vococoLazy={ready(){}}, esc=s=>String(s).replaceAll('<','&lt;');
""" + script + """
const md={active:'relay/claude-sonnet',providers:[{name:'relay',label:'API 中转'}],choices:[
  {id:'relay/claude-sonnet',config_id:'claude-sonnet',label:'手填显示名',provider:'relay',group:'api'},
  {id:'agy-native:gemini-4-neon',label:'Gemini 4 Neon',group:'agy-native',disabled:true}
],custom:[{id:'claude-sonnet',label:'原始配置'},{id:'orphan',label:'无连接'}]};
const shown=modelListHtml(md);
assert.match(shown,/显示中 1/); assert.match(shown,/已隐藏 1/); assert.match(shown,/全部 3/);
assert.match(shown,/API 中转/); assert.match(shown,/新会话默认/); assert.doesNotMatch(shown,/Gemini 4 Neon|原始配置/);
SET.modelFilter='hidden';
const hidden=modelListHtml(md);
assert.match(hidden,/data-modelrow="agy-native:gemini-4-neon"/);
assert.match(hidden,/aria-label="在聊天列表显示 Gemini 4 Neon"/);
assert.doesNotMatch(hidden,/data-mdedit=|data-modelrow="relay/);
SET.modelFilter='all';
const all=modelListHtml(md);
assert.equal((all.match(/data-modelrow=/g)||[]).length,3);
assert.match(all,/暂不可用/); assert.doesNotMatch(all,/data-modeltgl="orphan"/);
"""
    result = subprocess.run([node, '-'], input=test, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
