"""常驻宿主的表格策略。只用启动时的固定规则判断直通、移除和目标回读。"""
from __future__ import annotations

import json
import re

from urllib.parse import urlsplit

from .lark_images import MAX_BYTES, image_snapshot

# 宿主独占免审条件，不能让独立发布的适配器改变既有操作的权限。
READS = frozenset('base.url-resolve base.field-list base.table-list base.record-list base.record-get '
                  'base.view-list base.view-get sheets.workbook-info sheets.sheet-info sheets.cells-get sheets.csv-get'.split())
_BOOK = 'spreadsheet-token url'
_TAB = f'{_BOOK} sheet-id sheet-name'
# 宿主只认已核对过的命令和选项。适配器热更新添加的参数不能自动获得旧授权。
_WRITE_OPTIONS = {
    'base.base-create': ('name table-name fields', 'folder-token use-default-folder'),
    'base.table-create': ('base-token name fields', ''),
    'base.field-create': ('base-token table-id json', ''),
    'base.record-batch-create': ('base-token table-id json', ''),
    'base.record-batch-update': ('base-token table-id json', ''),
    'base.record-upload-attachment': ('base-token table-id record-id field-id', ''),
    'base.record-remove-attachment': ('base-token table-id record-id field-id file-token', ''),
    'sheets.workbook-create': ('title', 'folder-token values sheets styles'),
    'sheets.cells-set': ('', f'{_TAB} range cells writes allow-overwrite copy-to-range'),
    'sheets.cells-set-image': ('range', f'{_TAB} name'),
    'sheets.styles-put': ('styles', _BOOK),
    'sheets.sheet-create': ('title', f'{_BOOK} row-count col-count index'),
    'sheets.dim-insert': ('position count', f'{_TAB} inherit-style'),
}
WRITES = frozenset(_WRITE_OPTIONS)


def is_read(command) -> bool:
    return isinstance(command, str) and command in READS


def is_structure_create(command) -> bool:
    return command in {'base.base-create', 'base.table-create', 'base.field-create'}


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


def _option_values(command, key, value):
    if key in {'json', 'fields', 'cells', 'writes', 'values', 'sheets', 'styles'}:
        if not isinstance(value, (dict, list)):
            raise ValueError('表格数据必须是对象或数组。')
        if command.startswith('base.record-batch-'):
            _rows(command, value)
        return [json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)]
    if key == 'allow-overwrite' and type(value) is bool:
        return [str(value).lower()]
    if key in {'count', 'row-count', 'col-count', 'index'} and type(value) is int:
        return [str(value)]
    if key != 'file-token' and not isinstance(value, str):
        raise ValueError('目标标识类型不正确。')
    values = _tokens(value)
    if any(not v.strip() or v.startswith('@') for v in values):
        raise ValueError('只接受明确的表格参数，不接受外部文件。')
    return values


def _fixed_argv(command, options):
    domain, name = command.split('.')
    argv = [domain, '+' + name, '--as', 'user', '--format=json']
    for key, value in sorted(options.items()):
        if key == 'use-default-folder' and command == 'base.base-create' and value is True:
            continue
        argv.extend(f'--{key}={item}' for item in _option_values(command, key, value))
    if command == 'base.record-upload-attachment':
        argv.append('--file=./image.png')
    if command == 'sheets.cells-set-image':
        argv.append('--image=./image.png')
    if command == 'base.record-remove-attachment':
        argv.append('--yes')
    return argv


def _structure_name(value):
    return (isinstance(value, str) and 1 <= len(value) <= 100 and value == value.strip()
            and value.isprintable() and not value.startswith('@'))


def _known_structure(command, options):
    if any(not _structure_name(options[key]) for key in ('name', 'table-name') if key in options):
        return False
    for key in ('base-token', 'folder-token'):
        if key in options and not re.fullmatch(r'[A-Za-z0-9]{1,128}', options[key]):
            return False
    fields = options.get('json') if command == 'base.field-create' else options.get('fields')
    if command == 'base.field-create' and isinstance(fields, dict):
        fields = [fields]
    if not isinstance(fields, list) or not 1 <= len(fields) <= 50:
        return False
    seen = set()
    for field in fields:
        if not isinstance(field, dict) or not _structure_name(field.get('name')):
            return False
        name = field['name'].casefold()
        if name in seen:
            return False
        seen.add(name)
        if field.get('type') not in ('text', 'number', 'attachment'):
            return False
        if set(field) != {'name', 'type'} and not (
                set(field) == {'name', 'type', 'style'} and field['type'] == 'text' and field['style'] == {'type': 'url'}):
            return False
    return command == 'base.field-create' or fields[0]['type'] == 'text'


def same_write(args, argv) -> bool:
    command, options = args['table_command'], args['table_options']
    if command not in WRITES or args.keys() - {'operation', 'profile', 'table_command', 'table_options', 'image_path'}:
        return False
    required, optional = _WRITE_OPTIONS[command]
    if not set(required.split()) <= options.keys() <= set((required + ' ' + optional).split()):
        return False
    if is_structure_create(command) and not _known_structure(command, options):
        return False
    if command == 'base.base-create' and (('folder-token' in options) == ('use-default-folder' in options)
                                          or options.get('use-default-folder', True) is not True):
        return False
    if command.startswith('sheets.') and command != 'sheets.workbook-create':
        if len(options.keys() & {'spreadsheet-token', 'url'}) != 1:
            return False
    if 'table-id' in options and not _exact_base_table(options):
        return False
    if command == 'base.record-upload-attachment' and not _exact_attachment_cell(options):
        return False
    return _fixed_argv(command, options) == argv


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


def non_plain_fields(command: str, options: dict) -> set[str]:
    return {name for row in _rows(command, options['json']) for name, value in row.items() if not _plain_value(value)}


def check_non_attachment_fields(result: dict, names: set[str]) -> None:
    """批量清空或关系改写不能代替按 file-token 移除附件。"""
    data = result.get('data')
    fields = data.get('fields') if isinstance(data, dict) else None
    if (result.get('ok') is not True or not isinstance(fields, list) or data.get('has_more')
            or data.get('result') in {'failed', 'partial_success'}):
        raise ValueError('无法核实字段类型，未写入。')
    types = {}
    for field in fields:
        if not isinstance(field, dict):
            raise ValueError('字段信息不完整，未写入。')
        for key in (field.get('name'), field.get('id')):
            if key in names:
                if key in types:
                    raise ValueError('字段名称或 ID 不唯一，未写入。')
                types[key] = field.get('type')
    for name in names:
        kind = types.get(name)
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError('无法核实字段类型，未写入。')
        if kind.lower() == 'attachment':
            raise ValueError('附件不能用批量更新清空或替换；请指定字段 ID 和 file-token 移除。')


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
