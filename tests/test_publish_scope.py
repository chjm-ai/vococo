"""临时 HTML 发布器不得接管业务仓库的既有部署流程。"""
from pathlib import Path

import pytest

from vococo.core.business_repositories import RepositoryCopy, prompt_note
from vococo.tools import builtin


SKILL = Path(__file__).parents[1] / "vococo/plugin/skills/vococo-web-publish/SKILL.md"


def test_skill_routes_temporary_html_but_excludes_business_repositories():
    text = SKILL.read_text()
    metadata, body = text[4:].split("\n---\n", 1)
    assert "临时" in metadata and "HTML" in metadata
    assert "报告" in metadata and "PPT" in metadata
    assert "业务仓库的网站/应用上线不适用" in metadata
    assert "文件在仓库内也一样" in metadata
    assert "不按文件是否位于仓库判断" in body
    assert "deploy.sh" in body and "不受本技能限制" in body
    assert "不能因为本工具不支持" in body
    assert "审批" in body and "远端" in body


def test_tool_description_limits_unified_publish_rule_to_temporary_artifacts():
    description = builtin.publish_website.description
    assert "临时 HTML" in description
    assert "业务仓库" in description and "部署脚本" in description
    assert "不受本工具限制" in description


def test_bound_repository_prompt_explicitly_preserves_native_deployment():
    copy = RepositoryCopy(Path("/source"), Path("/copy"), "vococo/test")
    note = prompt_note((copy,))
    assert "部署脚本" in note and "publish_website" in note
    assert "不适用" in note and "审批" in note
    assert "仓库内的临时 HTML" in note and "仍走 publish_website" in note


@pytest.mark.parametrize('native_root', ['agy-handoff', 'agy-native'])
def test_publish_allows_own_native_output_but_not_private_workspaces(isolated, monkeypatch, native_root):
    from vococo import config
    from vococo.tools import danger, publishing

    root = config.AGENT_WORKSPACES_DIR / native_root
    current, other = root / 'current', root / 'other'
    for folder in (current / 'output', current / 'context', other):
        folder.mkdir(parents=True)
        (folder / 'index.html').write_bytes(b'<p>Demo</p>')
    monkeypatch.setattr(danger, 'current_cwd', lambda: str(current))
    assert publishing._read_publish_entry(str(current / 'output/index.html')) == b'<p>Demo</p>'
    assert 'index.html' in publishing._directory_manifest(str(current / 'output'))
    for folder in (current / 'context', other):
        with pytest.raises(ValueError, match='私有'):
            publishing._read_publish_entry(str(folder / 'index.html'))
        with pytest.raises(ValueError, match='私有'):
            publishing._directory_manifest(str(folder))
    with pytest.raises(ValueError, match='私有'):
        publishing._directory_manifest(str(current))


@pytest.mark.anyio
@pytest.mark.parametrize('replacement', ['symlink', 'hardlink'])
async def test_publish_directory_rechecks_replaced_source_after_approval(isolated, monkeypatch, replacement):
    from vococo import config
    from vococo.tools import danger, publishing

    source = isolated / 'output'
    source.mkdir()
    entry = source / 'index.html'
    entry.write_bytes(b'<p>Demo</p>')
    monkeypatch.setattr(config, 'PUBLISHED_DIR', isolated / 'published')

    async def approve(*_):
        if replacement == 'symlink':
            saved = source.rename(isolated / 'saved-output')
            source.symlink_to(saved, target_is_directory=True)
        else:
            entry.hardlink_to(entry.rename(isolated / 'original.html'))
        return True

    monkeypatch.setattr(danger, 'require_approval', approve)
    with pytest.raises(publishing.EntryChangedError, match='审批期间发生改动'):
        await publishing.publish({'target': 'local', 'slug': 'demo', 'source_dir': str(source)})
    assert not config.PUBLISHED_DIR.exists()


def test_publish_checks_new_credentials_without_breaking_legacy_manifest(isolated):
    from vococo.tools import publishing

    source = isolated / 'output'
    (source / '.gnupg').mkdir(parents=True)
    (source / 'index.html').write_bytes(b'<p>Demo</p>')
    assert set(publishing._manifest(source)) == {'index.html'}
    with pytest.raises(ValueError, match='私密'):
        publishing._directory_manifest(str(source))

    new = isolated / 'new-output'
    new.mkdir()
    (new / 'index.html').write_bytes(b'<p>Demo</p>')
    (new / 'config.json').write_text('{"refresh_token": "synthetic-only"}')
    with pytest.raises(ValueError, match='疑似凭据'):
        publishing._directory_manifest(str(new))


def test_publish_rejects_known_credentials_without_field_names(isolated, monkeypatch):
    from vococo import config
    from vococo.tools import publishing

    monkeypatch.setattr(config, 'WEB_AUTH_TOKEN', 'synthetic-only-known-literal')
    body = b'<p>synthetic-only-known-literal</p>'
    with pytest.raises(ValueError, match='疑似凭据'):
        publishing._validate_single_html(body)
    (isolated / 'index.html').write_bytes(body)
    with pytest.raises(ValueError, match='疑似凭据'):
        publishing._directory_manifest(str(isolated))


@pytest.mark.anyio
@pytest.mark.parametrize('resent', [False, True])
async def test_publish_retry_preserves_pending_card_and_never_activates(isolated, monkeypatch, resent):
    import hashlib
    from types import SimpleNamespace

    from vococo.gateway import clarify, notice_actions
    from vococo.memory import notices, session_store
    from vococo.tools import danger, publishing

    monkeypatch.setattr(session_store, 'active_outbox_resend', lambda key: resent)
    key = 'web:fixture-release'
    ctx = SimpleNamespace(session_key=key, adapter=SimpleNamespace(platform='web'), turn_id=2)
    monkeypatch.setattr(clarify, 'current', lambda: ctx)
    monkeypatch.setattr(notice_actions, '_approval_scope', lambda _: (None, {}, False))
    entry = isolated / 'demo.html'
    entry.write_text('<p>fixture</p>')
    actual = danger.require_approval

    async def timeout_once(reason, detail):
        sign = hashlib.sha256(f'publish_website\0{reason}\0{detail}'.encode()).hexdigest()
        nid = notices.add(session_key=key, kind='approval', prompt='测试发布', reason=reason, detail=detail,
                          status='expired', source_turn_id=1, operation_key=sign)
        notices.set_status(nid, 'expired', '等待超时', expected='expired')
        return False

    async def must_not_activate(*args):
        pytest.fail('未批准的重试不得执行实际发布')

    monkeypatch.setattr(publishing, '_publish_receipt', must_not_activate)
    monkeypatch.setattr(danger, 'require_approval', timeout_once)
    args = {'target': 'local', 'slug': 'fixture-demo', 'entry_file': str(entry)}
    assert (await publishing.publish(args))['activation'] == 'denied'
    [before] = notices.list_open()
    monkeypatch.setattr(danger, 'require_approval', actual)
    with pytest.raises(ValueError, match='请处理原卡'):
        await publishing.publish(args)
    assert notices.list_open() == [before]

    async def capture_next(reason, detail):
        sign = hashlib.sha256(f'publish_website\0{reason}\0{detail}'.encode()).hexdigest()
        assert sign != before['operation_key']
        assert danger._existing_publish_approval(ctx, sign) is None
        return False

    monkeypatch.setattr(danger, 'require_approval', capture_next)
    entry.write_text('<p>new fixture</p>')
    assert (await publishing.publish(args))['activation'] == 'denied'


def test_publish_match_never_reuses_other_sources(isolated, monkeypatch):
    from types import SimpleNamespace
    from vococo.gateway import clarify, notice_actions
    from vococo.memory import notices
    from vococo.tools import danger

    key = 'web:fixture-release'
    ctx = SimpleNamespace(session_key=key, adapter=SimpleNamespace(platform='web'))
    nid = notices.add(session_key=key, kind='approval', reason=danger.PUBLISH_REASON, prompt='fixture',
                      operation_key='exact', clarify_id='test-pending')
    monkeypatch.setattr(clarify, 'is_waiting', lambda token: token == 'test-pending')
    monkeypatch.setattr(notice_actions, '_approval_scope', lambda _: (None, {}, True))
    assert danger._existing_publish_approval(ctx, 'exact') is None
    monkeypatch.setattr(notice_actions, '_approval_scope', lambda _: (None, {}, False))
    assert danger._existing_publish_approval(ctx, 'exact')['id'] == nid
    assert danger._existing_publish_approval(ctx, 'different') is None
    assert danger._existing_publish_approval(SimpleNamespace(session_key='web:other', adapter=ctx.adapter), 'exact') is None
