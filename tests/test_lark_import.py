import json
from copy import deepcopy
from dataclasses import replace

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
async def test_changed_image_is_not_uploaded(fake_job):
    job, state = fake_job
    job.manifest['images'][1]['sha256'] = '0' * 64
    await job.work()
    assert job.summary()['status'] == 'stopped'
    assert state['writes'] == ['fields']


@pytest.mark.anyio
async def test_unconfirmed_bulk_start_does_not_schedule(fake_job, monkeypatch):
    job, state = fake_job
    monkeypatch.setattr(lark_documents, '_require_import_turn', lambda _: None)

    async def deny(*args, **kwargs):
        assert kwargs['once_only'] and kwargs['force_prompt']
        assert 'manifest_sha256' in args[1] and 'yxx' in args[1]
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
