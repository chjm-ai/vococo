import json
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
    monkeypatch.setattr(lark_import, 'VERIFY_DELAYS', (0, 0))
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

    monkeypatch.setattr(lark_import, 'VERIFY_DELAYS', (0, 0))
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
    monkeypatch.setattr(lark_import, 'VERIFY_DELAYS', (0, 0))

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
    monkeypatch.setattr(lark_import, 'VERIFY_DELAYS', (0, 0))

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
    monkeypatch.setattr(lark_import, 'VERIFY_DELAYS', (0, 0))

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
