import json
import subprocess
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from vococo.tools import lark_documents, lark_import


def manifest(count=1):
    return {'base-token': 'BaseA', 'table-id': 'tblA', 'key-field': '编号',
            'rows': {'SKU': {'材质': '厂方资料', '尺寸': '新资料'}},
            'images': [{'sku': 'SKU', 'field': '图片', 'file': f'{i}.jpg',
                        'sha256': lark_import.digest(str(i).encode())} for i in range(count)]}


def test_accepts_all_868_files_in_one_manifest():
    obj = manifest(868)
    assert lark_import.load_manifest(json.dumps(obj).encode()) == obj


@pytest.mark.parametrize('path', ['../escape.jpg', '/absolute.jpg', 'nest/../../escape.jpg', 'https://a.test/a.jpg', 'data.svg'])
def test_rejects_unapproved_file_types_and_paths(path):
    obj = manifest()
    obj['images'][0]['file'] = path
    with pytest.raises(ValueError):
        lark_import.load_manifest(json.dumps(obj).encode())


@pytest.mark.parametrize('value', [[], {'file_token': 'fake'}, False, '', float('nan')])
def test_rejects_non_text_non_number_and_empty_patch(value):
    obj = manifest()
    obj['rows']['SKU']['材质'] = value
    with pytest.raises(ValueError):
        lark_import.load_manifest(json.dumps(obj).encode())


@pytest.fixture
def anyio_backend():
    return 'asyncio'


@pytest.fixture
def fake_job(tmp_path, monkeypatch):
    monkeypatch.setattr(lark_import.config, 'DATA_DIR', tmp_path)
    row = {'编号': 'SKU', '材质': None, '尺寸': '合伙人填写', '图片': [{'file_token': 'Existing'}]}
    columns = list(row)
    state = {'writes': [], 'unknown': False}

    async def cli(argv, content, image, *, account, write):
        assert account['profile'] == 'yxx'
        verb = argv[1]
        if verb == '+field-list':
            payload = {'fields': [{'name': c, 'type': 'attachment' if c == '图片' else 'text', 'id': 'fldA'}
                                  for c in columns]}
        elif verb in ('+record-list', '+record-get'):
            payload = {'fields': columns, 'data': [[row[c] for c in columns]],
                       'record_id_list': ['recA'], 'has_more': False}
        elif verb == '+record-batch-update':
            assert write
            update = json.loads(next(a[7:] for a in argv if a.startswith('--json=')))['update_records']['recA']
            assert '尺寸' not in update
            row.update(update)
            state['writes'].append('fields')
            payload = {'record_id_list': ['recA']}
        else:
            assert verb == '+record-upload-attachment' and write and image
            token = {'file_token': f'New{len(state["writes"])}'}
            row['图片'].append(token)
            state['writes'].append('image')
            if state['unknown']:
                raise TimeoutError
            payload = {'attachments': {'recA': {'fldA': [token]}}}
        return {'ok': True, 'data': deepcopy(payload)}

    async def snapshot(path, session):
        assert session == 'web:test'
        return path.rsplit('/', 1)[-1], path.rsplit('/', 1)[-1].split('.')[0].encode()

    monkeypatch.setattr(lark_import, 'snapshot', snapshot)
    monkeypatch.setattr(lark_import, 'normalize_image', lambda _, data: b'safe:' + data)
    obj = manifest(3)
    obj['images'][0]['verified-token'] = 'Existing'
    return lark_import.Job(obj, tmp_path, 'web:test', {'profile': 'yxx', 'identity': 'user'}, 'digest', cli), state


@pytest.fixture
def import_release(tmp_path, monkeypatch):
    runtime = lark_import.lark_runtime
    original = (runtime._ROOT / 'vococo/lark_worker/imports.py').read_bytes()
    root = tmp_path / 'releases'
    file = root / 'vococo/lark_worker/imports.py'
    file.parent.mkdir(parents=True)
    monkeypatch.setattr(runtime, '_ROOT', root)
    monkeypatch.setattr(runtime, '_MAIN', True)

    def git(*args):
        return subprocess.check_output(['git', '-C', str(root), '-c', 'user.name=Test', '-c',
                                        'user.email=test@example.org', '-c', 'commit.gpgSign=false',
                                        '-c', 'core.hooksPath=/dev/null', *args]).decode().strip()

    git('init', '-q', '-b', 'main')

    def publish(prefix=b'', commit=True):
        file.write_bytes(prefix + original)
        if commit:
            git('add', 'vococo/lark_worker/imports.py')
            git('commit', '-qm', '测试批量执行器独立发布')
        return git('rev-parse', 'main:vococo/lark_worker/imports.py')

    return publish


@pytest.mark.anyio
async def test_import_hot_release_pins_preview_and_inflight_then_rolls_back(fake_job, import_release):
    job, state = fake_job
    first = import_release()
    assert (await job.preview())['preview_worker_version'] == first
    import_release(b'invalid syntax\n', commit=False)
    assert (await replace(job, release=None).preview())['preview_worker_version'] == first
    second = import_release(b'assert __name__ == "__main__"\n')
    assert second != first and (await replace(job, release=None).preview())['preview_worker_version'] == second
    import_release(b'raise SystemExit(2)\n')
    with pytest.raises(ValueError):
        await replace(job, release=None).preview()
    await job.work()
    assert job.summary()['status'] == 'completed' and job.summary()['import_worker_version'] == first
    assert import_release() == first
    assert (await replace(job, release=None).preview())['images_to_upload'] == 0
    assert state['writes'] == ['fields', 'image', 'image']


@pytest.mark.anyio
@pytest.mark.parametrize('message', [
    {'op': 'patch', 'selection': {'recA': ['尺寸']}}, {'op': 'patch', 'selection': {'recB': ['材质']}},
    {'op': 'upload', 'index': -1}, {'op': 'upload', 'index': 0}, {'op': 'accept_image', 'index': 1},
    {'op': 'upload', 'index': True}, {'op': 'cli', 'argv': ['other']}, {'op': 'done'},
])
async def test_worker_cannot_change_scope_or_write_during_preview(fake_job, message):
    job, state = fake_job
    code = b'''import json, sys, os
plan = json.loads(sys.stdin.buffer.readline())
assert not set(plan) & {'profile', 'session', 'account', 'root', 'file', 'base-token', 'table-id'}
assert 'HOME' not in os.environ and 'PATH' not in os.environ
print(json.dumps({'protocol': 1, 'op': 'ready'}), flush=True)
sys.stdin.buffer.readline()
print(''' + repr(json.dumps({'protocol': 1, **message})).encode() + b''', flush=True)
'''
    job.release = ('test', code)
    with pytest.raises(ValueError, match='预检不能'):
        await job.preview()
    await job.work()
    assert not state['writes'] and job.summary()['status'] == 'stopped'
    assert not job.journal()['receipts']


@pytest.mark.anyio
async def test_worker_crash_after_upload_preserves_pending_and_blocks_replay(fake_job):
    job, state = fake_job
    _, code = lark_import.lark_runtime.import_release()
    job.release = ('test', code.replace(b"token = receipt['token']", b'raise SystemExit(3)'))
    await job.work()
    assert job.summary()['status'] == 'needs_reconciliation'
    assert job.journal()['pending']
    with pytest.raises(ValueError, match='禁止自动重传'):
        await replace(job, release=None).preview()
    assert state['writes'] == ['fields', 'image']


@pytest.mark.anyio
async def test_full_size_import_in_subprocess_and_second_preview(fake_job):
    job, _ = fake_job
    job.manifest = manifest(868)
    rows = {f'rec{i}': [f'S{i}', None, []] for i in range(119)}
    job.manifest['rows'] = {sku: {'材质': '棉'} for sku, _, _ in rows.values()}
    for i, item in enumerate(job.manifest['images']):
        item['sku'] = f'S{i % len(rows)}'
    columns = ['编号', '材质', '图片']
    batches, uploads = [], set()

    async def cli(argv, content, image, *, account, write):
        verb = argv[1]
        options = dict(v[2:].split('=', 1) for v in argv if '=' in v)
        if verb == '+field-list':
            data = {'fields': [{'name': c, 'type': 'attachment' if c == '图片' else 'text', 'id': 'fldA'} for c in columns]}
        elif verb in ('+record-list', '+record-get'):
            start = int(options.get('offset', 0))
            ids = [options['record-id']] if verb == '+record-get' else list(rows)[start:start + 100]
            data = {'fields': columns, 'record_id_list': ids, 'data': [rows[k] for k in ids],
                    'has_more': verb == '+record-list' and start + len(ids) < len(rows)}
        elif verb == '+record-batch-update':
            patch = json.loads(options['json'])['update_records']
            batches.append(len(patch))
            for rid, values in patch.items():
                assert write and rows[rid][1] is None
                rows[rid][1] = values['材质']
            data = {}
        else:
            rid = options['record-id']
            assert verb == '+record-upload-attachment' and write and image not in uploads
            uploads.add(image)
            rows[rid][2].append({'file_token': f'Pic{len(uploads)}', 'size': len(image)})
            data = {'attachments': {rid: {'fldA': rows[rid][2]}}}
        return {'ok': True, 'data': data}

    job.cli = cli
    await job.work()
    assert job.summary()['status'] == 'completed' and job.summary()['images_verified'] == 868
    assert len(uploads) == 868 and batches == [40, 40, 39]
    assert (await replace(job, release=None).preview())['images_to_upload'] == 0


@pytest.mark.anyio
async def test_uncertain_patch_persists_before_write_and_blocks_replay(fake_job):
    job, state = fake_job
    cli = job.cli

    async def timeout(argv, *args, **kwargs):
        if argv[1] == '+record-batch-update':
            assert job.journal()['pending']['selection'] == {'recA': ['材质']}
            state['writes'].append('timeout')
            raise TimeoutError
        return await cli(argv, *args, **kwargs)

    job.cli = timeout
    await job.work()
    assert job.summary()['status'] == 'needs_reconciliation'
    assert job.summary()['pending_check']['kind'] == 'fields'
    with pytest.raises(ValueError, match='禁止自动重传'):
        await replace(job, session='web:other', sha='other').preview()
    await job.work()
    assert state['writes'] == ['timeout']


@pytest.mark.anyio
async def test_record_identity_checked_after_conversion(fake_job, monkeypatch):
    job, state = fake_job
    cli = job.cli
    changed = False

    def convert(name, raw):
        nonlocal changed
        changed = True
        return raw

    async def moved(argv, *args, **kwargs):
        result = await cli(argv, *args, **kwargs)
        if changed and argv[1] == '+record-get':
            result['data']['data'][0][0] = 'OTHER'
        return result

    monkeypatch.setattr(lark_import, 'normalize_image', convert)
    job.cli = moved
    await job.work()
    assert job.summary()['status'] == 'stopped' and job.summary()['fields_preserved'] == 1
    assert state['writes'] == ['fields'] and not job.journal()['pending']


@pytest.mark.anyio
async def test_only_missing_values_sent_and_missing_column_is_controlled(fake_job):
    job, state = fake_job
    skus, rows, fields = await job.scope()
    rows['recA']['尺寸'] = 'sensitive' * 4096
    host = lark_import._ImportHost(job, job.state(), skus, fields, False)
    plan = host.plan(rows)
    assert plan['pending'] == {'recA': {'材质': '厂方资料'}} and 'sensitive' not in json.dumps(plan)
    cli = job.cli

    async def incomplete(argv, *args, **kwargs):
        result = await cli(argv, *args, **kwargs)
        if argv[1] == '+record-list':
            result['data']['fields'].pop()
            result['data']['data'][0].pop()
        return result

    job.cli = incomplete
    with pytest.raises(ValueError, match='缺少目标列'):
        await job.preview()
    assert not state['writes']


@pytest.mark.anyio
async def test_invalid_worker_message_does_not_claim_no_reads(fake_job):
    job, state = fake_job
    job.release = ('bad', b'''import sys
sys.stdin.buffer.readline()
print('{"protocol":1}')
''')
    with pytest.raises(ValueError, match='批量执行器异常'):
        await job.preview()
    assert not state['writes']


@pytest.mark.anyio
async def test_import_preserves_existing_cells_and_verified_images_and_is_resumable(fake_job):
    job, state = fake_job
    await job.work()
    assert job.summary()['status'] == 'completed'
    assert job.summary()['images_verified'] == 3
    assert job.summary()['fields_preserved'] == 1
    assert state['writes'] == ['fields', 'image', 'image']
    await job.work()
    assert state['writes'] == ['fields', 'image', 'image']


@pytest.mark.anyio
@pytest.mark.parametrize('fault', ['stale', 'timeout', 'unavailable', 'missing', 'changed_sku'])
async def test_final_check_retries_only_reads(fake_job, monkeypatch, fault):
    job, state = fake_job
    job.manifest['rows'] = {}
    cli = job.cli
    reads = 0

    async def delayed(argv, *args, **kwargs):
        nonlocal reads
        response = await cli(argv, *args, **kwargs)
        if argv[1] != '+record-list' or not state['writes']:
            return response
        reads += 1
        row = response['data']['data'][0]
        if fault == 'changed_sku':
            row[0] = 'OTHER'
        elif fault == 'missing' or (fault == 'stale' and reads == 1):
            row[-1].pop()
        elif fault == 'timeout' and reads == 1:
            raise TimeoutError
        elif fault == 'unavailable' and reads == 1:
            return {'ok': False}
        return response

    job.cli = delayed
    await job.work()
    result = job.summary()
    if fault in ('missing', 'changed_sku'):
        assert result['status'] == 'stopped' and '验收' in result['note']
        assert reads == (3 if fault == 'missing' else 1)
        assert result['images_verified'] < 3
        await job.work()
        assert job.summary()['status'] == 'stopped'
    else:
        assert result['status'] == 'completed' and result['images_verified'] == 3
        assert reads == 2
    assert state['writes'] == ['image', 'image']


@pytest.mark.anyio
async def test_preview_checks_current_receipts_without_changing_job(fake_job):
    job, state = fake_job
    assert (await job.preview())['images_to_upload'] == 2
    assert not job.state_path.exists() and not job.journal_path.exists()
    await job.work()
    previous = job.state()
    previous.update(status='stopped', images_checked=1)
    lark_import._save(job.state_path, previous)
    preview = await job.preview()
    assert preview['images_matched'] == 3 and preview['images_to_upload'] == 0
    assert job.state() == previous and state['writes'] == ['fields', 'image', 'image']
    job.manifest['images'][0]['verified-token'] = 'NotFound'
    with pytest.raises(ValueError):
        await replace(job, sha='other').preview()


@pytest.mark.anyio
async def test_preview_rejects_seed_conflicting_with_upload_receipt(fake_job):
    job, _ = fake_job
    await job.work()
    job.manifest['images'][1]['verified-token'] = 'ConflictingToken'
    with pytest.raises(ValueError, match='冲突'):
        await replace(job, sha='other').preview()


@pytest.mark.anyio
async def test_preview_checks_access_before_reporting_busy_table(fake_job, monkeypatch):
    job, _ = fake_job
    monkeypatch.setitem(lark_import._jobs, job.lock_key, object())

    async def denied(*args, **kwargs):
        raise ValueError('无读取权限')

    job.cli = denied
    with pytest.raises(ValueError, match='无读取权限'):
        await job.preview()


@pytest.mark.anyio
async def test_failed_final_check_does_not_reuse_full_count_on_resume(fake_job, monkeypatch):
    job, state = fake_job
    job.manifest['rows'] = {}
    await job.work()
    assert job.summary()['images_verified'] == 3
    cli = job.cli
    reads = 0

    async def missing(argv, *args, **kwargs):
        nonlocal reads
        response = await cli(argv, *args, **kwargs)
        if argv[1] == '+record-list':
            reads += 1
            if reads > 1:
                response['data']['data'][0][-1].pop()
        return response

    job.cli = missing
    await job.work()
    assert job.summary()['status'] == 'stopped'
    assert job.summary()['images_verified'] < 3
    assert job.summary()['images_received'] == 3
    assert state['writes'] == ['image', 'image']


@pytest.mark.anyio
async def test_lost_upload_receipt_blocks_restart_without_repeating_write(fake_job):
    job, state = fake_job
    state['unknown'] = True
    await job.work()
    assert job.summary()['status'] == 'needs_reconciliation'
    assert job.summary()['pending_check']['index'] == 1
    for candidate in (job, replace(job, sha='another-manifest', session='web:another')):
        with pytest.raises(ValueError, match='禁止自动重传'):
            candidate.start()
    assert state['writes'] == ['fields', 'image']


@pytest.mark.anyio
async def test_stale_reads_do_not_repeat_writes_or_confuse_full_cell_receipt(fake_job, monkeypatch):
    job, state = fake_job
    cli = job.cli
    delayed = {'fields', 'image', 'before'}
    tokens = [{'file_token': 'Existing'}]

    async def lagging(argv, *args, **kwargs):
        result = await cli(argv, *args, **kwargs)
        data = result['data']
        if argv[1] == '+record-list' and state['writes'] and 'fields' in delayed:
            data['data'][0][1] = None
            delayed.remove('fields')
        if argv[1] == '+record-get' and 'before' in delayed:
            data['data'][0][-1] = None
            delayed.remove('before')
        if argv[1] == '+record-get' and 'image' in state['writes'] and 'image' in delayed:
            data['data'][0][-1] = tokens[:1]
            delayed.remove('image')
        if argv[1] == '+record-upload-attachment':
            tokens.extend(data['attachments']['recA']['fldA'])
            data['attachments']['recA']['fldA'] = tokens.copy()
        return result

    job.cli = lagging
    await job.work()
    assert job.summary()['images_verified'] == 3 and not delayed
    assert state['writes'] == ['fields', 'image', 'image']


@pytest.mark.anyio
@pytest.mark.parametrize('case', ['before', 'empty', 'multiple', 'wrong_cell', 'other_upload', 'changed', 'lost_old', 'mixed', 'size'])
async def test_attachment_conflicts_fail_closed(fake_job, monkeypatch, case):
    job, state = fake_job
    cli = job.cli
    other = {'file_token': 'Other', 'size': len(b'safe:1')}

    async def conflicting(argv, *args, **kwargs):
        result = await cli(argv, *args, **kwargs)
        if argv[1] == '+record-upload-attachment':
            receipts = result['data']['attachments']['recA']
            if case == 'mixed':
                receipts['fldB'] = [other]
            if case == 'multiple':
                receipts['fldA'].append(other)
            if case == 'empty':
                receipts['fldA'] = []
            if case == 'wrong_cell':
                result['data']['attachments'] = {'recB': {'fldA': [other]}}
        if argv[1] == '+record-get':
            cell = result['data']['data'][0][-1]
            if case == 'before':
                cell.append(other)
            if 'image' in state['writes']:
                cell[-1]['size'] = 999 if case == 'size' else len(b'safe:1')
                if case == 'other_upload':
                    cell.append(other)
                if case == 'changed':
                    cell[-1] = other
                if case == 'lost_old':
                    cell.pop(0)
        return result

    job.cli = conflicting
    await job.work()
    assert job.summary()['status'] == ('stopped' if case == 'before' else 'needs_reconciliation')
    assert state['writes'].count('image') == (0 if case == 'before' else 1)
    assert not job.journal()['receipts']
    assert bool(job.journal()['pending']) == (case != 'before')


@pytest.mark.anyio
@pytest.mark.parametrize('change', ['removed', 'extra', 'duplicate'])
async def test_final_check_and_resume_keep_non_manifest_attachments(fake_job, monkeypatch, change):
    job, state = fake_job
    cli = job.cli
    job.manifest['images'] = job.manifest['images'][1:2]

    async def edited(argv, *args, **kwargs):
        result = await cli(argv, *args, **kwargs)
        if argv[1] == '+record-list' and 'image' in state['writes']:
            cell = result['data']['data'][0][-1]
            if change == 'removed':
                cell.pop(0)
            else:
                cell.append(cell[-1] if change == 'duplicate' else {'file_token': 'Extra'})
        return result

    job.cli = edited
    for candidate in (job, job, replace(job, session='web:another')):
        await candidate.work()
        assert candidate.summary()['status'] == 'stopped'
        assert state['writes'] == ['fields', 'image']
    with pytest.raises(ValueError):
        await replace(job, session='web:another').preview()


@pytest.mark.anyio
async def test_changed_image_is_not_uploaded(fake_job):
    job, state = fake_job
    job.manifest['images'][1]['sha256'] = '0' * 64
    await job.work()
    assert job.summary()['status'] == 'stopped'
    assert state['writes'] == ['fields']


@pytest.mark.anyio
@pytest.mark.parametrize('access,resent', [('write', False), ('write', True), ('read', False)])
async def test_bulk_start_only_skips_prompt_for_live_writable_web_turn(isolated, fake_job, monkeypatch, access, resent):
    from vococo.gateway import clarify
    from vococo.memory import approvals, session_store

    job, _ = fake_job
    key = 'session:' + 'a' * 32
    turn = session_store.start_turn(key, '导入产品清单')
    ctx = clarify._Ctx(key, object(), key, turn_id=turn, human_web=not resent)
    monkeypatch.setattr(clarify, 'current', lambda: ctx)
    monkeypatch.setattr(session_store, 'active_outbox_resend', lambda _: resent)
    monkeypatch.setattr(lark_documents.lark_accounts, 'for_session', lambda _: [{**job.account, 'access': access}])
    job.manifest['table-id'] = 'tbl' + 'a' * 120
    snapshot = AsyncMock(return_value=('list.json', json.dumps(job.manifest).encode()))
    monkeypatch.setattr(lark_documents, 'snapshot', snapshot)
    monkeypatch.setattr(lark_documents, 'run_cli', job.cli)
    prompt = AsyncMock(return_value=False)
    monkeypatch.setattr(lark_documents.danger, '_approve_continuation', prompt)
    started = []
    monkeypatch.setattr(lark_import.Job, 'start', lambda current: started.append(current))

    result = await lark_documents.execute({'operation': 'base_import_start', 'profile': 'yxx',
                                           'manifest_path': str(isolated / 'list.json')})
    prompt.assert_not_awaited()
    if access == 'read' or resent:
        assert result['isError'] and not started
        assert ('真人网页' if resent else '只读') in result['content'][0]['text']
        return
    assert not result['isError'] and len(started) == 1
    audit = approvals.list_audit(session_key=key)[0]
    assert audit['decision'] == lark_documents.danger.LARK_SCOPED_EDIT_DECISION
    assert started[0].sha in audit['detail'] and 'yxx' in audit['detail']
    assert job.manifest['table-id'] in audit['detail'] and '"images_to_upload": 2' in audit['detail']


@pytest.mark.anyio
async def test_unconfirmed_bulk_start_does_not_schedule(fake_job, monkeypatch):
    job, state = fake_job
    monkeypatch.setattr(lark_documents, '_require_import_turn', lambda _: None)

    async def deny(*args, **kwargs):
        assert kwargs['once_only'] and kwargs['direct_lark_account'] == job.account
        assert 'manifest_sha256' in args[1] and 'yxx' in args[1]
        assert '"images_to_upload": 2' in args[1]
        return False

    monkeypatch.setattr(lark_documents.danger, 'require_approval', deny)
    with pytest.raises(lark_documents.LarkError, match='未批准'):
        await lark_documents._approve_base_import(job, lark_documents.danger.ApprovalReceipt())
    assert state['writes'] == [] and job.summary()['status'] == 'ready'


@pytest.mark.parametrize(('key', 'human', 'live', 'same', 'task_id', 'allowed'), [
    ('web:old', True, True, True, None, True),
    ('session:' + 'a' * 32, True, True, True, None, True),
    ('session:' + 'a' * 32, False, True, True, None, False),
    ('session:' + 'a' * 32, True, False, True, None, False),
    ('session:' + 'a' * 32, True, True, False, None, False),
    ('session:' + 'a' * 32, True, True, True, 'background-id', False),
    ('task:background', True, True, True, None, False),
    ('voice-chat:current', True, True, True, None, False),
])
def test_bulk_start_requires_current_manual_web_source(monkeypatch, key, human, live, same, task_id, allowed):
    from vococo.core import tasks
    from vococo.gateway import clarify
    from vococo.memory import session_store

    ctx = clarify._Ctx(key if same else 'web:someone-else', object(), 'chat', turn_id=7, human_web=human)
    monkeypatch.setattr(clarify, 'current', lambda: ctx)
    monkeypatch.setattr(tasks, 'task_id_from_session_key', lambda session: task_id if session == key else None)
    monkeypatch.setattr(session_store, 'has_live_manual_turn', lambda session, turn_id: live and (session, turn_id) == (key, 7))
    if allowed:
        lark_documents._require_import_turn(key)
    else:
        with pytest.raises(ValueError):
            lark_documents._require_import_turn(key)
