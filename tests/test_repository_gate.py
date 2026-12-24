"""使用真实 Git 登记，确保目录位置、权限档位不等于开发授权。"""
import subprocess

import pytest

from vococo.memory import session_store
from vococo.tools import repository_gate as gate


def git(path, *args):
    subprocess.run(['git', '-C', str(path), *args], check=True, capture_output=True)


@pytest.fixture
def checkout(isolated, monkeypatch):
    from vococo import config

    source, wt = isolated / 'main repo', isolated / 'one'
    monkeypatch.setattr(config, 'resolve_execution_root', lambda **kw: str(source))
    source.mkdir()
    git(source, 'init', '-b', 'main')
    git(source, '-c', 'user.name=Tests', '-c', 'user.email=test@example.invalid',
        'commit', '--allow-empty', '-m', '初始化')
    git(source, 'worktree', 'add', '-b', 'vococo/one', str(wt))
    session_store.set_worktree('web:one', str(wt))
    return source, wt


@pytest.mark.parametrize('tool,path', [('Write','src/App.tsx'), ('Edit','package.json'),
                                      ('MultiEdit','src/main.go'), ('NotebookEdit','research.ipynb')])
def test_only_current_registered_checkout(checkout, tool, path):
    source, wt = checkout
    args = {'notebook_path' if tool == 'NotebookEdit' else 'file_path': path}
    assert gate.reason(tool, args, str(wt), 'web:one') is None
    assert gate.reason(tool, args, str(source), 'web:one')
    assert gate.reason(tool, args, str(wt), 'web:two')
    (wt / 'escape').symlink_to(source, target_is_directory=True)
    assert gate.reason(tool, {**args, next(iter(args)): 'escape/' + path}, str(wt), 'web:one')


@pytest.mark.parametrize('command', ["cat > app.py <<'EOF'\nprint(1)\nEOF", 'echo a >> site.js',
                                     'tee app.css', 'touch Dockerfile', 'sed -i s/a/b/ model.ts',
                                     'cp original.txt app.py', 'python3 -c \'from pathlib import Path; Path("app.py").write_text("test")\''])
def test_shell_source_outside(isolated, command):
    assert gate.reason('Bash', {'command': command}, str(isolated), 'web:one')


def test_shell_registered_write_and_local_copy(checkout):
    source, wt = checkout
    def check(command):
        return gate.reason('Bash', {'command': command}, str(source.parent), 'web:one')
    assert check(f'cd "{wt}" && printf test > app.js') is None
    assert check(f'cp -R "{source}" archive')
    assert check(f'git clone "{source}" archive')
    assert check(f'git -C "{source}" status') is None
    assert check('git init new-project') is None


@pytest.mark.parametrize('tool,args', [('Write', {'file_path':'notes/README.md'}),
                                      ('Write', {'file_path':'report.html','content':'<p>报告</p>'}),
                                      ('Bash', {'command':'python3 existing_report.py'}),
                                      ('Bash', {'command':'ls *.py > list.txt'})])
def test_documents_and_running_tools_do_not_need_checkout(isolated, tool, args):
    assert gate.reason(tool, args, str(isolated), 'web:one') is None


def test_branch_and_source_are_checked(checkout, monkeypatch):
    from vococo import config

    source, wt = checkout
    args = {'file_path': str(wt / 'code.py')}
    git(wt, 'switch', '-c', 'other')
    assert gate.reason('Write', args, None, 'web:one')
    git(wt, 'switch', 'vococo/one')
    other = source.parent / 'elsewhere'
    other.mkdir()
    git(other, 'init')
    monkeypatch.setattr(config, 'resolve_execution_root', lambda **kw: str(other))
    assert gate.reason('Write', args, None, 'web:one')


@pytest.mark.anyio
async def test_primary_prepare_reports_changed_checkout_branch(checkout, monkeypatch):
    from vococo.core import worktree
    from vococo.tools import builtin, danger

    source, wt = checkout
    monkeypatch.setattr(danger, '_current_session_key', lambda: 'web:one')

    async def ensure(key):
        assert key == 'web:one'
        return str(wt)

    monkeypatch.setattr(worktree, 'ensure_worktree', ensure)
    git(wt, 'switch', '-c', 'other')
    result = await builtin.prepare_repository.handler({'path': str(source)})
    assert result.get('isError') and 'vococo/one' in result['content'][0]['text']
    assert 'vococo/one' in gate.reason('Write', {'file_path': 'app.py'}, str(wt), 'web:one')
    git(wt, 'switch', 'vococo/one')
    assert not (await builtin.prepare_repository.handler({'path': str(source)})).get('isError')


def test_wrong_managed_worktree_is_rejected_even_for_markdown(checkout):
    source, wt = checkout
    stale = source / 'data' / 'worktrees' / 'project' / 'stale'
    stale.parent.mkdir(parents=True)
    git(source, 'worktree', 'add', '-b', 'vococo/stale', str(stale))
    session_store.set_worktree('web:stale', str(stale))
    target = stale / 'README.md'
    assert '不能用审批' in gate.reason('Write', {'file_path': str(target)}, str(wt), 'web:one')
    assert '不能用审批' in gate.reason('Bash', {'command': f'printf text > "{target}"'}, str(wt), 'web:one')
    assert '不能用审批' in gate.reason('Bash', {'command': f'git -C "{stale}" restore README.md'}, str(wt), 'web:one')
    assert gate.reason('Bash', {'command': f'git -C "{stale}" status'}, str(wt), 'web:one') is None
    assert gate.reason('Write', {'file_path': str(target)}, str(stale), 'web:stale') is None


def test_business_identity_does_not_reuse_old_development_tree(checkout, monkeypatch):
    _, wt = checkout
    monkeypatch.setattr(gate.agents, 'agent_for_session', lambda _: {'id': 'biz', 'execution_mode': 'workspace'})
    monkeypatch.setattr(gate.repos, 'copies_for_session', lambda *_: ())
    assert gate.reason('Write', {'file_path': 'app.py'}, str(wt), 'web:one')


def test_move_checks_source_and_snapshot_checks_subdirectories(checkout):
    source, wt = checkout
    def check(cmd):
        return gate.reason('Bash', {'command': cmd}, str(source.parent), 'web:one')
    (source / 'util.py').write_text('')
    assert check(f'mv "{source}/util.py" "{wt}/"')
    assert check(f'cp "{source}/util.py" "{wt}/"') is None
    (source.parent / 'snapshot' / 'src').mkdir(parents=True)
    assert check('cp -R snapshot snapshot-v2')
    assert check('git apply --check change.patch') is None


def test_agy_manual_publish_packaging_denial_does_not_trigger_repository_choice(checkout):
    source, wt = checkout
    work = source.parent / 'handoff'
    destination = work / 'publish-demo' / 'index.html'
    destination.parent.mkdir(parents=True)
    destination.write_text('<script>old()</script>')
    reason = gate.reason('Bash', {'command': f'cp "{wt}/demo.html" "{destination}"'},
                         str(work), 'web:one', native_workspace=str(work))
    assert reason.startswith('发布打包失败') and 'entry_file' in reason
    assert not gate.is_setup_denial(reason)


@pytest.mark.parametrize('entry_name', [
    '.ssh/index.html', '.env.production/index.html', '.git/index.html',
    '.hidden/credentials/index.html', '.hidden/node_modules/index.html',
])
def test_publish_entry_rejects_sensitive_paths(isolated, entry_name):
    from vococo.tools import publishing

    entry = isolated / entry_name
    entry.parent.mkdir(parents=True)
    entry.write_text('<p>不应该打包</p>')
    with pytest.raises(ValueError, match='凭据'):
        publishing._read_publish_entry(str(entry))


def test_publish_entry_rejects_service_runtime_data(isolated):
    from vococo import config
    from vococo.tools import publishing

    entry = config.DATA_DIR / 'internal.html'
    entry.parent.mkdir(exist_ok=True)
    entry.write_text('<p>内部文件</p>')
    with pytest.raises(ValueError, match='运行数据'):
        publishing._read_publish_entry(str(entry))


def test_publish_entry_rejects_parent_symlink_swapped_after_validation(isolated, monkeypatch):
    from vococo.tools import publishing

    parent = isolated / 'release'
    parent.mkdir()
    entry = parent / 'demo.html'
    entry.write_text('<p>普通成果</p>')
    read = publishing.read_regular

    def replace_directory(*args, **kwargs):
        saved = parent.rename(parent.with_name('saved-release'))
        parent.symlink_to(saved, target_is_directory=True)
        return read(*args, **kwargs)

    monkeypatch.setattr(publishing, 'read_regular', replace_directory)
    with pytest.raises(OSError):
        publishing._read_publish_entry(str(entry))


def test_html_edit_uses_existing_document(isolated):
    path = isolated / 'demo.html'
    path.write_text('<script>render()</script>')
    assert gate.reason('Edit', {'file_path': str(path), 'new_string': 'draw()'}, None, 'web:one')
    path.write_text('<script type="application/json">{}</script>')
    assert gate.reason('Edit', {'file_path': str(path), 'new_string': '报告'}, None, 'web:one') is None


def test_tui_turn_supplies_repository_identity_only():
    from vococo.gateway import clarify
    from vococo.tools import danger

    token = clarify.bind_turn('tui:one', 1)
    try:
        assert danger.repository_session_key() == 'tui:one'
        assert not danger.current_session_key()
    finally:
        clarify.unbind_turn('tui:one', 1, token)


@pytest.mark.anyio
async def test_new_empty_main_repository_can_start(isolated, monkeypatch):
    from pathlib import Path
    from vococo import config
    from vococo.core import worktree

    source = isolated / 'new-project'
    source.mkdir()
    git(source, 'init', '-b', 'main')
    monkeypatch.setattr(config, 'resolve_execution_root', lambda **kw: str(source))
    wt = await worktree.ensure_worktree('web:new-project')
    assert wt and Path(wt).is_dir()
    from vococo.tools import danger

    key = danger.set_task_session('web:new-project')
    cwd = danger.set_cwd(wt, project_root=str(source))
    monkeypatch.setattr(config, 'DANGER_GUARD', False)
    monkeypatch.setattr(config, 'APPROVAL_GATE', False)
    try:
        async def write(path):
            return await danger.pretool_guard_hook({'tool_name': 'Write', 'tool_input': {'file_path': str(path)}}, None, {})
        assert await write('app.py') == {}
        assert (await write(isolated / 'draft' / 'app.py'))['hookSpecificOutput']['permissionDecision'] == 'deny'
    finally:
        danger.reset_cwd(cwd)
        danger.reset_task_session(key)
