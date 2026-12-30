"""在隔离目录模拟卷的挂载状态，不挂载或拔掉用户的实际设备。"""
import json
import os
import plistlib
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from vococo import config
from vococo.core import business_repositories as repos, repository_cleanup, workspace_volume as storage, worktree
from vococo.core.repository_locks import session_digest
from vococo.memory import agents
from vococo.tools import artifacts, repository_gate

UUID = 'D551F82D-D18F-4239-B829-CA4D6A006E5D'


@pytest.fixture
def disk(isolated, monkeypatch):
    volume = storage.Volume(isolated.resolve() / 'disk', UUID, 'all')
    volume.root.mkdir(parents=True)
    state = config.DATA_DIR / 'workspace-volume'
    state.mkdir(parents=True)
    state.with_suffix('.json').write_text('{}')
    env = SimpleNamespace(volume=volume, online=True, uuid=UUID)
    monkeypatch.setattr(storage, 'binding', lambda: env.volume)
    monkeypatch.setattr(Path, 'is_mount', lambda path: path == volume.mount and env.online)

    def verify(v):
        if v.uuid != env.uuid:
            raise storage.VolumeError('卷 UUID 不匹配')

    monkeypatch.setattr(storage, '_verify_mount', verify)
    return env


def test_disabled_by_default_and_invalid_config_is_not_silently_ignored(isolated):
    assert storage.roots() == (config.AGENT_WORKSPACES_DIR.resolve(),)
    state = config.DATA_DIR / 'workspace-volume'
    state.mkdir(parents=True)
    path = state.with_suffix('.json')
    (state / 'mode').write_text('off')
    with pytest.raises(storage.VolumeError):
        storage.binding()
    for mount in ['/Volumes/..', '/Volumes/disk/data', '/tmp/fake']:
        path.write_text(json.dumps(dict(mount=mount, uuid=UUID, state_inode=state.stat().st_ino)))
        with pytest.raises(storage.VolumeError):
            storage.binding()
    path.write_text(json.dumps(dict(mount='/Volumes/Example', uuid=UUID.lower(), state_inode=state.stat().st_ino)))
    assert storage.binding() == storage.Volume(Path('/Volumes/Example'), UUID, 'off')
    state.rename(config.DATA_DIR / 'held')
    with pytest.raises(worktree.WorktreeIsolationError):
        worktree.conversation_workspace('lost')
    state.mkdir()
    (state / 'mode').write_text('off')
    with pytest.raises(storage.VolumeError):
        storage.binding()


@pytest.mark.parametrize('field,bad', [('Internal', True), ('Writable', False), ('FilesystemType', 'exfat'),
                                       ('MountPoint', '/Volumes/Other'), ('VolumeUUID', 'other')])
def test_wrong_disk_metadata_rejected(monkeypatch, field, bad):
    volume = storage.Volume(Path('/Volumes/Example'), UUID, 'all')
    info = dict(VolumeUUID=UUID, MountPoint=str(volume.mount), Internal=False, Writable=True, FilesystemType='apfs')
    info[field] = bad
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout=plistlib.dumps(info)))
    with pytest.raises(storage.VolumeError):
        storage._check_format(volume, 102)


def test_chat_keeps_identity_across_disconnect_reconnect_and_rollback(disk):
    old = worktree.conversation_workspace_path('old')
    old.mkdir(parents=True)
    assert Path(worktree.conversation_workspace('old')) == old
    new = Path(worktree.conversation_workspace('new'))
    assert new == disk.volume.root / '.conversations' / session_digest('new')
    (new / 'result.txt').write_text('成果')
    disk.online = False
    with pytest.raises(worktree.WorktreeIsolationError):
        worktree.conversation_workspace('new')
    assert not (storage.local_root() / '.conversations' / new.name).exists()
    rescue = Path(worktree.conversation_workspace('rescue'))
    assert rescue.is_relative_to(storage.local_root())
    disk.online = True
    assert Path(worktree.conversation_workspace('rescue')) == rescue
    disk.uuid = 'wrong'
    with pytest.raises(worktree.WorktreeIsolationError):
        worktree.conversation_workspace('new')
    disk.uuid = UUID
    disk.volume = replace(disk.volume, mode='off')
    assert Path(worktree.conversation_workspace('new')) == new
    assert (new / 'result.txt').read_text() == '成果'
    assert Path(worktree.conversation_workspace('later')).is_relative_to(storage.local_root())


def test_missing_bound_directory_does_not_recreate(disk):
    path = Path(worktree.conversation_workspace('pinned'))
    path.rename(path.with_name('saved'))
    with pytest.raises(worktree.WorktreeIsolationError):
        worktree.conversation_workspace('pinned')
    assert not path.exists()


def test_same_name_replacement_and_mid_turn_disconnect_are_rejected(disk):
    path = Path(worktree.conversation_workspace('pinned'))
    assert not repository_gate.reason('Write', {'file_path': 'result.txt'}, str(path), 'pinned')
    disk.online = False
    with pytest.raises(storage.VolumeError):
        repository_gate.reason('Bash', {'command': 'pwd'}, str(path), 'pinned')
    disk.online = True
    path.rename(path.with_name('saved'))
    path.mkdir()
    with pytest.raises(worktree.WorktreeIsolationError):
        worktree.conversation_workspace('pinned')


def test_external_collision_or_symlink_fails_closed(disk):
    folder = disk.volume.root / '.conversations'
    shadow = folder / session_digest('unbound')
    shadow.mkdir(parents=True)
    with pytest.raises(worktree.WorktreeIsolationError):
        worktree.conversation_workspace('unbound')
    folder.rename(disk.volume.root / 'old')
    folder.symlink_to(disk.volume.root / 'old')
    with pytest.raises(worktree.WorktreeIsolationError):
        worktree.conversation_workspace('redirected')
    assert not (folder / session_digest('redirected')).exists()


def test_concurrent_first_access_only_creates_one_binding(disk):
    with ThreadPoolExecutor(max_workers=5) as pool:
        paths = list(pool.map(worktree.conversation_workspace, ['same'] * 10))
    assert len(set(paths)) == 1
    assert Path(paths[0]).is_relative_to(disk.volume.root)
    assert len(list((config.DATA_DIR / 'workspace-volume').glob('*.route'))) == 1


def test_delivery_checks_both_roots_even_with_full_access(disk, monkeypatch):
    from vococo.core import permissions
    monkeypatch.setattr(permissions, 'is_full', lambda _: True)
    disk.online = False
    local = Path(worktree.conversation_workspace('local'))
    disk.online = True
    remote = Path(worktree.conversation_workspace('remote'))
    for key, own, foreign in [('local', local, remote), ('remote', remote, local)]:
        assert artifacts._source_root(own / 'note.txt', key, str(own)) == own
        with pytest.raises(ValueError, match='其他会话'):
            artifacts._source_root(foreign / 'note.txt', key, str(own))
        with pytest.raises(ValueError, match='其他会话'):
            artifacts._source_root(Path(str(foreign).upper()) / 'note.txt', key, str(own))


def _source(tmp_path):
    source = tmp_path.resolve() / 'source'
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(source)], check=True)
    subprocess.run(['git', '-C', str(source), '-c', 'user.name=test', '-c', 'user.email=test@example.invalid',
                    'commit', '--allow-empty', '-qm', '初始内容'], check=True)
    owner = agents.create('外置工作盘测试')
    agents.update(owner['id'], repositories=[str(source)])
    return owner, agents.main_session_key(owner), source


def test_real_git_external_lock_and_isolation(disk, isolated):
    owner, key, source = _source(isolated)
    assert not (disk.volume.root / '.repositories').exists()
    result = repos.prepare_for_session(key, str(source))
    path = result.checkout
    assert path.is_relative_to(disk.volume.root / '.repositories')
    assert storage.checkout_lock(path).is_relative_to(config.DATA_DIR)
    assert (repos._git_path(path, '--git-dir') / 'locked').is_file()
    assert repository_gate._managed_checkout(path / 'file.py')
    assert repos.session_copy_root(owner['id'], key) == path.parent
    assert path in list(repository_cleanup._candidates({}, session_digest(key)))
    assert repository_cleanup._collect_path(path, closing=True)['inventory_only']
    with pytest.raises(ValueError, match='原仓库'):
        repos._authorization_target(key, str(path))
    local_file = path / 'uncommitted.txt'
    local_file.write_text('本地改动')
    disk.online = False
    with pytest.raises(storage.VolumeError):
        repos.prepare_for_session(key, str(source))
    assert not (storage.local_root() / '.repositories').exists()
    disk.online = True
    assert repos.prepare_for_session(key, str(source)) == result
    assert local_file.read_text() == '本地改动'


def test_offline_repository_preserves_business_chat_and_inventory(disk, isolated):
    from vococo.core.execution import policy_for_session
    from vococo.gateway.git_status import _session_repositories

    owner, key, source = _source(isolated)
    path = repos.prepare_for_session(key, str(source)).checkout
    disk.online = False
    policy = policy_for_session(key)
    assert policy.workspace.is_relative_to(storage.local_root()) and not policy.repositories
    assert path not in policy.writable_roots
    assert _session_repositories(key, owner)[0]['state'] == 'error'
    assert list(repository_cleanup._candidates({}, session_digest(key))) == [path.parent]
    assert repository_cleanup._collect_path(path.parent, closing=True)['inventory_only']
    disk.online = True
    assert policy_for_session(key).repositories[0].checkout == path


def test_mode_changed_while_waiting_for_allocation_lock(disk, monkeypatch):
    flock = storage.fcntl.flock

    def switch(fd, flags):
        flock(fd, flags)
        disk.volume = replace(disk.volume, mode='off')

    monkeypatch.setattr(storage.fcntl, 'flock', switch)
    path = Path(worktree.conversation_workspace('switch'))
    assert path.is_relative_to(storage.local_root())
    assert not (disk.volume.root / '.conversations').exists()


def test_volume_configuration_requires_permission(isolated):
    from vococo.tools import danger

    for relative in ['workspace-volume.json', 'workspace-volume/mode', 'workspace-volume/.conversations-abc.route']:
        path = config.DATA_DIR / relative
        assert danger._is_agent_config(str(path), None)
        assert danger._bash_edits_permission_config(f'echo change > {path}')
        assert danger._hard_guard('Read', {'file_path': str(path)}, '/')


def test_codex_list_does_not_open_swapped_volume(disk, monkeypatch):
    import asyncio
    from vococo.gateway.codex_tools import CodeTools, ToolDenied
    from vococo.tools import danger

    root = Path(worktree.conversation_workspace('key'))
    tool = CodeTools('key', root)
    monkeypatch.setattr(danger, 'repository_session_key', lambda: 'key')
    monkeypatch.setattr(tool, '_roots', lambda: {root})
    monkeypatch.setattr(tool, '_list', lambda *_: pytest.fail('不能枚举错盘'))
    disk.uuid = 'wrong'
    with pytest.raises(ToolDenied):
        asyncio.run(tool._file('list_files', {'path': '.'}))


@pytest.mark.parametrize('tool', ['Read', 'Glob', 'Grep'])
def test_tools_refuse_disconnected_workspace(disk, monkeypatch, tool):
    from vococo.tools import danger

    root = worktree.conversation_workspace('key')
    monkeypatch.setattr(danger, 'repository_session_key', lambda: 'key')
    disk.online = False
    with pytest.raises(storage.VolumeError):
        danger._hard_guard(tool, {}, root)
    with pytest.raises(storage.VolumeError):
        danger._hard_guard(tool, {'file_path' if tool == 'Read' else 'path': root}, '/')


def test_local_repository_not_switched_by_later_enable(disk, isolated):
    disk.volume = replace(disk.volume, mode='conversations')
    _, key, source = _source(isolated)
    first = repos.prepare_for_session(key, str(source))
    assert first.checkout.is_relative_to(storage.local_root())
    disk.volume = replace(disk.volume, mode='all')
    assert repos.prepare_for_session(key, str(source)) == first
    assert not (disk.volume.root / '.repositories').exists()


def test_disconnect_before_checkout_stops_git_add(disk, isolated):
    _, key, source = _source(isolated)
    with pytest.raises(storage.VolumeError):
        repos.prepare_for_session(key, str(source), is_current=lambda: True,
                                  before_checkout=lambda: setattr(disk, 'online', False))
    listing = subprocess.check_output(['git', '-C', str(source), 'worktree', 'list', '--porcelain'], text=True)
    assert listing.count('worktree ') == 1
    assert not (storage.local_root() / '.repositories').exists()


def test_readonly_disk_blocks_new_repo_without_local_shadow(disk, monkeypatch):
    monkeypatch.setattr(os, 'statvfs', lambda _: SimpleNamespace(f_flag=os.ST_RDONLY))
    relative = Path('.repositories/agent') / session_digest('test')
    with pytest.raises(storage.VolumeError, match='只读'):
        storage.directory(relative, allocate=True)
    assert not (storage.local_root() / relative).exists()
    assert not (disk.volume.root / relative).exists()
