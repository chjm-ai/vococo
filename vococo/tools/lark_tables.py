"""常驻宿主的表格策略。只用启动时的固定规则判断直通、移除和目标回读。"""
from __future__ import annotations

import json
import re

from urllib.parse import urlsplit

from .lark_images import MAX_BYTES, image_snapshot

# 宿主独占免审条件，不能让独立发布的适配器改变既有操作的权限。
READS = frozenset('base.url-resolve base.field-list base.table-list base.record-list base.record-get '
                  'base.view-list base.view-get sheets.workbook-info sheets.sheet-info sheets.cells-get sheets.csv-get'.split())
_CREATES = {'base.base-create', 'base.table-create', 'base.field-create'}
WRITES = _CREATES | set('base.record-batch-update base.record-batch-create base.record-upload-attachment '
                        'base.record-remove-attachment sheets.workbook-create sheets.cells-set sheets.cells-set-image '
                        'sheets.styles-put sheets.sheet-create sheets.dim-insert'.split())


def is_read(command) -> bool:
    return isinstance(command, str) and command in READS


def is_structure_create(command) -> bool:
    return command in _CREATES


def _validate_url(value: str, *, base: bool) -> None:
    url = urlsplit(value)
    host = url.hostname or ''
    keys = url.query.split('&') if url.query else []
    if (not base or url.scheme != 'https' or url.netloc.lower() != host or url.fragment
            or not any(host == d or host.endswith('.' + d) for d in ('feishu.cn', 'larksuite.com'))
            or not re.fullmatch(r'/(base|wiki)/[A-Za-z0-9]+/?', url.path)
            or any(ch.isspace() or ord(ch) < 32 or ch == '\\' for ch in value)
            or len({k.split('=', 1)[0] for k in keys}) != len(keys)
            or any(not re.fullmatch(r'(table|view)=[A-Za-z0-9]+', k) for k in keys)):
        raise ValueError('目标不是明确的飞书多维表格链接。')


def _tokens(value) -> list[str]:
    values = value if isinstance(value, list) else [value]
    if not 1 <= len(values) <= 20 or not all(isinstance(v, str) for v in values):
        raise ValueError('附件标识不正确。')
    return values


def _rows(command, payload):
    updating = command == 'base.record-batch-update'
    key = 'update_records' if updating else 'create_records'
    if not isinstance(payload, dict) or set(payload) != {key}:
        raise ValueError('写入格式不在常规授权范围内。')
    rows = payload[key]
    if updating:
        if not isinstance(rows, dict) or not all(re.fullmatch(r'rec[A-Za-z0-9]{1,125}', rid) for rid in rows):
            raise ValueError('记录标识不正确。')
        rows = list(rows.values())
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200 or not all(
            isinstance(row, dict) and row and all(name.strip() for name in row) for row in rows):
        raise ValueError('记录字段不正确。')
    return rows


def _fixed_argv(command, options):
    argv = ['base', '+' + command.split('.')[1], '--as', 'user', '--format=json']
    for key, value in sorted(options.items()):
        if key == 'json':
            _rows(command, value)
            value = json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        elif key != 'file-token' and not isinstance(value, str):
            raise ValueError('目标标识类型不正确。')
        argv.extend(f'--{key}={item}' for item in _tokens(value))
    if command == 'base.record-upload-attachment':
        argv.append('--file=./image.png')
    if command == 'base.record-remove-attachment':
        argv.append('--yes')
    return argv


def same_write(args, argv) -> bool:
    command, options = args['table_command'], args['table_options']
    fields = {'base-token', 'table-id'}
    if command in {'base.record-batch-create', 'base.record-batch-update'}:
        fields.add('json')
    elif command in {'base.record-upload-attachment', 'base.record-remove-attachment'}:
        fields.update({'record-id', 'field-id'})
        if command == 'base.record-remove-attachment':
            fields.add('file-token')
    else:
        return False
    return set(options) == fields and _fixed_argv(command, options) == argv


def read_record_argv(base, table, record):
    options = {'base-token': base, 'table-id': table, 'record-id': record}
    if not _exact_base_table(options) or not re.fullmatch(r'rec[A-Za-z0-9]{1,125}', record):
        raise ValueError('回读目标必须为明确的表格和记录标识。')
    return _fixed_argv('base.record-get', options)


def _plain_value(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list):
        return bool(value) and all(isinstance(item, str) and item.strip() for item in value)
    return type(value) in (int, float, bool)


def _exact_base_table(options: dict) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9]{1,128}", options["base-token"])
                and re.fullmatch(r"tbl[A-Za-z0-9]{1,125}", options["table-id"]))


def _exact_attachment_cell(options: dict) -> bool:
    return bool(_exact_base_table(options) and re.fullmatch(r"rec[A-Za-z0-9]{1,125}", options["record-id"])
                and re.fullmatch(r"fld[A-Za-z0-9]{1,125}", options["field-id"]))


def is_scoped_attachment_removal(options: dict) -> bool:
    return _exact_attachment_cell(options) and all(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", token)
        for token in _tokens(options['file-token'])
    )


def scoped_attachment_removal_argv(options: dict) -> list[str]:
    if not is_scoped_attachment_removal(options):
        raise ValueError("免重复确认的附件移除必须使用明确 ID 和 file-token。")
    # 通用快捷命令把 field-id 也当字段名查找；固定请求直接使用 ID，不做别名解析。
    path = f"/open-apis/base/v3/bases/{options['base-token']}/tables/{options['table-id']}/remove_attachments"
    items = [{"file_token": token} for token in dict.fromkeys(_tokens(options['file-token']))]
    body = {"attachments": {options["record-id"]: {options["field-id"]: items}}}
    return ["api", "POST", path, "--as", "user", "--format=json",
            "--data=" + json.dumps(body, ensure_ascii=False, separators=(",", ":"))]


def is_routine_write(command: str, options: dict) -> bool:
    """只对已校验且无清空、关系改写或结构变更的操作启用常规写入策略。"""
    if command not in {"base.record-batch-create", "base.record-batch-update", "base.record-upload-attachment"}:
        return False
    if command == "base.record-upload-attachment":
        return _exact_attachment_cell(options)
    if not _exact_base_table(options):
        return False
    return all(_plain_value(value) for row in _rows(command, options["json"]) for value in row.values())


async def attachment_for(args: dict) -> bytes | None:
    if "image_path" not in args:
        return None
    path = args["image_path"]
    if not isinstance(path, str) or not path.strip():
        raise ValueError("image_path 必须是已授权的本地图片路径。")
    data = await image_snapshot(path)
    if len(data) > MAX_BYTES:
        raise ValueError("表格图片不能超过 20 MiB。")
    return data
