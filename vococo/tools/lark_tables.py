"""绑定账号可用的飞书表格命令；不执行任意 CLI 或读取参数指定的本机文件。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from . import lark_table_switches
from .lark_images import MAX_BYTES, image_snapshot

_BASE = "base-token table-id"
_ATTACHMENT = f"{_BASE} record-id field-id"
_STRUCTURE_CREATES = {
    "base.base-create": ("name table-name fields", "folder-token use-default-folder", "write"),
    "base.table-create": ("base-token name fields", "", "write"),
    "base.field-create": (f"{_BASE} json", "", "write"),
}
_SHEET = "spreadsheet-token url"
_TAB = f"{_SHEET} sheet-id sheet-name"
_TABLE = {
    "base.url-resolve": ("url", "", ""),
    "base.field-list": (_BASE, "", ""),
    "base.table-list": ("base-token", "", ""),
    "base.record-list": (_BASE, "field-id view-id filter-json sort-json offset limit", ""),
    "base.record-get": (f"{_BASE} record-id", "", ""),
    "base.record-batch-update": (f"{_BASE} json", "", "write"),
    "base.record-batch-create": (f"{_BASE} json", "", "write"),
    "base.record-upload-attachment": (_ATTACHMENT, "", "upload"),
    "base.record-remove-attachment": (f"{_ATTACHMENT} file-token", "", "remove"),
    **_STRUCTURE_CREATES,
    "sheets.workbook-info": ("", _SHEET, ""),
    "sheets.sheet-info": ("", _TAB, ""),
    "sheets.cells-get": ("range", f"{_TAB} include max-chars skip-hidden", ""),
    "sheets.csv-get": ("", f"{_TAB} range max-chars skip-hidden include-row-prefix", ""),
    "sheets.workbook-create": ("title", "folder-token values sheets styles", "write"),
    "sheets.cells-set": ("", f"{_TAB} range cells writes allow-overwrite copy-to-range", "write"),
    "sheets.cells-set-image": ("range", f"{_TAB} name", "upload"),
    "sheets.styles-put": ("styles", _SHEET, "write"),
    "sheets.sheet-create": ("title", f"{_SHEET} row-count col-count index", "write"),
    "sheets.dim-insert": ("position count", f"{_TAB} inherit-style", "write"),
}
# 只读扩展的底层命令、参数和权限由代码固定；配置只能选开哪项。
_OPTIONAL_READS = {
    "base.view-list": (_BASE, "", ""),
    "base.view-get": (f"{_BASE} view-id", "", ""),
}
_SWITCHES = frozenset(_OPTIONAL_READS)
_JSON = {"json", "cells", "writes", "styles", "filter-json", "sort-json", "values", "sheets", "fields"}
_LIST = {"file-token", "field-id"}
_BOOL = {"skip-hidden", "allow-overwrite", "include-row-prefix"}
_INT = {"offset", "limit", "max-chars", "row-count", "col-count", "index", "count"}


@dataclass(frozen=True)
class TableCommand:
    argv: tuple[str, ...]
    write: bool
    remove_attachment: bool = False
    attachment: bytes | None = None


def _validate_url(value: str, *, base: bool = False) -> None:
    if any(ch.isspace() or ord(ch) < 32 or ch == "\\" for ch in value):
        raise ValueError("飞书表格链接不能包含空白或控制字符。")
    url = urlsplit(value)
    host = url.hostname or ""
    trusted = any(host == d or host.endswith("." + d) for d in ("feishu.cn", "larksuite.com"))
    if url.scheme != "https" or not trusted or url.netloc.lower() != host:
        raise ValueError("只接受 feishu.cn 或 larksuite.com 的 HTTPS 表格链接。")
    paths = "base|wiki" if base else "sheets|wiki"
    if not re.fullmatch(rf"/({paths})/[A-Za-z0-9]+/?", url.path):
        raise ValueError("飞书表格链接格式不正确。")
    if base:
        parts = url.query.split("&") if url.query else []
        keys = {part.split("=", 1)[0] for part in parts}
        if url.fragment or len(keys) != len(parts) or any(
            not re.fullmatch(r"(?:table|view)=[A-Za-z0-9]+", part) for part in parts
        ):
            raise ValueError("多维表格链接只接受不重复的 table 和 view 定位参数。")


def _option_values(name: str, value) -> list[str]:
    if name in _JSON:
        if not isinstance(value, (dict, list)):
            raise ValueError(f"{name} 须为 JSON 对象或数组，不能传文件路径。")
        return [json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)]
    if name in _BOOL and type(value) is bool:
        return [str(value).lower()]
    if name in _INT and type(value) is int and -1 <= value <= 500_000:
        return [str(value)]
    if name in _BOOL | _INT:
        raise ValueError(f"{name} 类型或数值不正确。")
    values = value if name in _LIST and isinstance(value, list) else [value]
    if not values or len(values) > 20:
        raise ValueError(f"{name} 最多提供 20 项。")
    if any(not isinstance(v, str) or not v.strip() or len(v) > 2_000 or "\0" in v or v.startswith("@")
           for v in values):
        raise ValueError(f"{name} 只接受普通文本或标识，不接受文件。")
    return values


def capabilities() -> dict:
    enabled, status = lark_table_switches.enabled(_SWITCHES)
    commands = {**_TABLE, **{name: _OPTIONAL_READS[name] for name in sorted(enabled)}}
    return {
        "extension_status": status,
        "sheets_note": "除新建外需指定 spreadsheet-token 或 url；需指定工作表时用 sheet-id 或 sheet-name。",
        "table_commands": {
            name: {"required": required.split(), "optional": optional.split(), "access": mode or "read"}
            for name, (required, optional, mode) in commands.items()
        },
    }


def _definition(command):
    if not isinstance(command, str):
        return None
    if command in _TABLE:
        return _TABLE[command]
    if command in _OPTIONAL_READS and command in lark_table_switches.enabled(_SWITCHES)[0]:
        return _OPTIONAL_READS[command]
    return None


def is_read(command) -> bool:
    # 关闭的只读操作仍是读请求，由执行器拒绝，不应占用写请求额度。
    return isinstance(command, str) and (
        command in _OPTIONAL_READS or (command in _TABLE and _TABLE[command][2] == "")
    )


def _cells(value) -> bool:
    return isinstance(value, list) and bool(value) and all(
        isinstance(row, list) and row and all(isinstance(cell, dict) for cell in row) for row in value)


def _check_cell_write(options: dict) -> None:
    sheets = options.keys() & {"sheet-name", "sheet-id"}
    if len(sheets) > 1:
        raise ValueError("sheet-id 和 sheet-name 只能指定一个。")
    if "writes" not in options:
        if not sheets or not options.get("range") or not _cells(options.get("cells")):
            raise ValueError("单范围写入必须指定工作表、range 和二维 cells 数组。")
        return
    if options.keys() & {"range", "cells", "copy-to-range"}:
        raise ValueError("多范围 writes 不可与 range、cells 或 copy-to-range 一起使用。")
    writes = options["writes"]
    if not isinstance(writes, list) or not 1 <= len(writes) <= 100 or not all(
        isinstance(r, dict) and isinstance(r.get("range"), str) and r["range"].strip() and _cells(r.get("cells"))
        and (sum(isinstance(r.get(k), str) and bool(r[k].strip()) for k in ("sheet_id", "sheet_name")) == 1
             or (not (r.keys() & {"sheet_id", "sheet_name"}) and bool(sheets))) for r in writes
    ):
        raise ValueError("writes 必须包含明确工作表、range 和二维 cells 数组。")


def _batch_rows(command: str, payload) -> list[dict]:
    updating = command == "base.record-batch-update"
    field = "update_records" if updating else "create_records"
    records = payload.get(field) if isinstance(payload, dict) else None
    if updating:
        if (not isinstance(records, dict) or not all(isinstance(key, str) and re.fullmatch(r"rec[A-Za-z0-9]{1,125}", key)
                                                     for key in records)
                or payload.keys() != {field}):
            raise ValueError('批量更新须用 {"update_records":{"rec记录ID":{"字段名":"新值"}}}；'
                             '不接受 field_id_list/data 矩阵。')
        rows = list(records.values())
    else:
        if not isinstance(records, list) or payload.keys() != {field}:
            raise ValueError('批量新增须用 {"create_records":[{"字段名":"新值"}]}。')
        rows = records
    if not 1 <= len(rows) <= 200 or not all(
            isinstance(row, dict) and row and all(isinstance(name, str) and name.strip() for name in row)
            for row in rows):
        raise ValueError(f"{field} 每次 1 至 200 条，且每条必须有明确字段。")
    return rows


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
        for token in _option_values("file-token", options["file-token"])
    )


def scoped_attachment_removal_argv(options: dict) -> list[str]:
    if not is_scoped_attachment_removal(options):
        raise ValueError("免重复确认的附件移除必须使用明确 ID 和 file-token。")
    # 通用快捷命令把 field-id 也当字段名查找；固定请求直接使用 ID，不做别名解析。
    path = f"/open-apis/base/v3/bases/{options['base-token']}/tables/{options['table-id']}/remove_attachments"
    items = [{"file_token": token} for token in dict.fromkeys(_option_values("file-token", options["file-token"]))]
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
    return all(_plain_value(value) for row in _batch_rows(command, options["json"]) for value in row.values())


def is_structure_create(command) -> bool:
    return isinstance(command, str) and command in _STRUCTURE_CREATES


def _structure_name(value) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= 100 and value == value.strip()
            and value.isprintable() and not value.startswith('@'))


def _basic_field(field) -> bool:
    if not isinstance(field, dict) or not _structure_name(field.get('name')):
        return False
    kind = field.get('type')
    if kind not in ('text', 'number', 'attachment'):
        return False
    if set(field) == {'name', 'type'}:
        return True
    return kind == 'text' and set(field) == {'name', 'type', 'style'} and field['style'] == {'type': 'url'}


def _check_structure_create(command: str, options: dict) -> None:
    add_fields = command == 'base.field-create'
    if command == 'base.base-create':
        has_folder = 'folder-token' in options
        has_default = 'use-default-folder' in options
        if has_folder == has_default or (has_default and options['use-default-folder'] is not True):
            raise ValueError('新建多维表格须在指定 folder-token 与明确 use-default-folder=true 之间二选一。')
    if any(not _structure_name(options[key]) for key in ('name', 'table-name') if key in options):
        raise ValueError('多维表格和数据表名称必须为 1 至 100 个可见字符。')
    targets = {'folder-token': r'[A-Za-z0-9]{1,128}', 'base-token': r'[A-Za-z0-9]{1,128}',
               'table-id': r'tbl[A-Za-z0-9]{1,125}'}
    for key, pattern in targets.items():
        if key in options and (not isinstance(options[key], str) or not re.fullmatch(pattern, options[key])):
            raise ValueError(f'{key} 必须是明确的飞书目标标识。')
    fields = options['json'] if add_fields else options['fields']
    if add_fields and isinstance(fields, dict):
        fields = [fields]
    if not isinstance(fields, list) or not 1 <= len(fields) <= 50 or not all(map(_basic_field, fields)):
        raise ValueError('请提供 1 至 50 个字段定义，仅支持文本、链接、数字和附件。')
    if len({field['name'].casefold() for field in fields}) != len(fields):
        raise ValueError('字段名称不能重复。')
    if not add_fields and fields[0]['type'] != 'text':
        raise ValueError('新表的第一个字段必须是文本主字段。')


def _lookup(args: dict) -> tuple[str, dict, str]:
    command, options = args.get("table_command"), args.get("table_options")
    if set(args) - {"operation", "profile", "table_command", "table_options", "image_path"}:
        raise ValueError("表格工具收到不支持的字段。")
    definition = _definition(command)
    if definition is None or not isinstance(options, dict):
        raise ValueError("请指定受支持的 table_command 和 table_options 对象；用 table_capabilities 查看当前菜单。")
    required, optional, mode = definition
    need, allowed = set(required.split()), set((required + " " + optional).split())
    if not need <= options.keys() or options.keys() - allowed:
        raise ValueError(f"{command} 参数不匹配：必填 {required or '无'}；可选 {optional or '无'}。")
    if (command.startswith("sheets.") and command != "sheets.workbook-create"
            and len(options.keys() & {"spreadsheet-token", "url"}) != 1):
        raise ValueError("请明确指定 spreadsheet-token 或 url。")
    if (mode == "upload") != ("image_path" in args):
        raise ValueError("只有表格图片上传操作需要 image_path。")
    if mode in {"upload", "remove"} and isinstance(options.get("field-id"), list):
        raise ValueError("附件操作必须指定一个 field-id。")
    if command == "sheets.cells-set":
        _check_cell_write(options)
    elif command in {"sheets.cells-get", "sheets.csv-get", "sheets.cells-set-image", "sheets.dim-insert", "sheets.sheet-info"}:
        if len(options.keys() & {"sheet-id", "sheet-name"}) != 1:
            raise ValueError("必须明确指定一个工作表。")
    if command.startswith("base.record-batch-"):
        _batch_rows(command, options["json"])
    if is_structure_create(command):
        _check_structure_create(command, options)
    return command, options, mode


def command_for(args: dict) -> TableCommand:
    command, options, mode = _lookup(args)
    domain, name = command.split(".")
    argv = [domain, "+" + name, "--as", "user", "--format=json"]
    for key, value in sorted(options.items()):
        if key == 'use-default-folder':
            continue  # 仅用于声明审批目标；官方命令不传 folder-token 即使用默认位置。
        values = _option_values(key, value)
        if key == "url":
            _validate_url(values[0], base=domain == "base")
        argv.extend(f"--{key}={v}" for v in values)
    if sum(len(v.encode()) for v in argv) > 100_000:
        raise ValueError("表格参数太大，请分批提交。")
    if mode == "upload":
        argv.append("--file=./image.png" if domain == "base" else "--image=./image.png")
    if mode == "remove":
        argv.append("--yes")  # 只在宿主审批闸核对来源和目标后执行。
    return TableCommand(tuple(argv), bool(mode), mode == "remove")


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
