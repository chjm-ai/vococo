"""由宿主按固定规则核算本轮已有的 CSV/TSV 数据，不接收路径或表达式。"""
from __future__ import annotations

import csv
import io
import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP, localcontext

NAME = "calculate_attachment_table"
MAX_BYTES = 96 * 1024
_MAX_ROWS = 2500
_MAX_COLUMNS = 32
_MAX_GROUPS = 32
_MONEY = re.compile(r"[+-]?[0-9]{1,18}(?:\.[0-9]{1,6})?")
_ROUNDING = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN}


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _choice(*values):
    return {"type": "string", "enum": list(values)}


_INDEX = {"type": "integer", "minimum": 1, "maximum": 32}
_COLUMN = {"type": "string", "minLength": 1, "maxLength": 64}
_REF = _object(table=_INDEX, column=_COLUMN)
SCHEMA = _object(
    base=_INDEX,
    joins={"type": "array", "maxItems": 3, "items": _object(table=_INDEX, base_key=_COLUMN, key=_COLUMN)},
    filters={"type": "array", "maxItems": 4, "items": _object(
        ref=_REF, op=_choice("eq", "ne"), value={"type": "string", "maxLength": 128})},
    group_by={"type": "array", "maxItems": 2, "items": _REF},
    amount=_REF,
    scale={"type": "integer", "minimum": 0, "maximum": 6},
    rounding=_choice(*_ROUNDING),
    round_at=_choice("row", "group"),
)


class TableError(ValueError):
    pass


def _valid(value, schema) -> bool:
    kind = schema["type"]
    if kind == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
    if kind == "string":
        return (isinstance(value, str) and schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", 128)
                and ("enum" not in schema or value in schema["enum"]))
    if kind == "array":
        return isinstance(value, list) and len(value) <= schema["maxItems"] and all(_valid(x, schema["items"]) for x in value)
    return (isinstance(value, dict) and set(value) == set(schema["required"])
            and all(_valid(value[k], rule) for k, rule in schema["properties"].items()))


def valid(args, tables) -> bool:
    if not _valid(args, SCHEMA):
        return False
    indices = [args["base"], *(join["table"] for join in args["joins"])]
    refs = [args["amount"], *args["group_by"], *(item["ref"] for item in args["filters"])]
    return (len(set(indices)) == len(indices) and all(index in tables for index in indices)
            and all(ref["table"] in indices for ref in refs))


@dataclass(frozen=True)
class Table:
    columns: tuple[str, ...]
    rows: list[dict[str, str]]

    def check(self, column: str) -> str:
        if column not in self.columns:
            raise TableError("缺少规则指定的列，未核算。")
        return column


def _check_time(deadline):
    if time.monotonic() >= deadline:
        raise TableError("核算超时，未交付不完整的汇总。")


def _read(source, deadline) -> Table:
    data, delimiter = source
    stream = io.StringIO(data.decode("utf-8"), newline="")
    reader = csv.reader(stream, delimiter=delimiter, strict=True)
    columns = tuple(next(reader, ()))
    if (not 0 < len(columns) <= _MAX_COLUMNS or len(set(columns)) != len(columns)
            or any(not 0 < len(name) <= 64 for name in columns)):
        raise TableError("表头为空、重复或超限，未核算。")
    rows = []
    for row in reader:
        _check_time(deadline)
        if len(rows) >= _MAX_ROWS or len(row) != len(columns) or any(len(cell) > 256 for cell in row):
            raise TableError("表格行列不齐或超限，未核算。")
        rows.append(dict(zip(columns, row)))
    return Table(columns, rows)


def _lookup(table: Table, key: str, deadline) -> dict:
    table.check(key)
    result = {}
    for row in table.rows:
        _check_time(deadline)
        value = row[key]
        if not value.strip() or value in result:
            raise TableError("匹配表有空键或重复键，无法唯一匹配，未核算。")
        result[value] = row
    return result


def _join_plan(args, tables, deadline):
    base = tables[args["base"]]
    joins = []
    for item in args["joins"]:
        index = item["table"]
        joins.append((index, base.check(item["base_key"]), _lookup(tables[index], item["key"], deadline)))
    return joins


def _ref(ref, tables):
    return ref["table"], tables[ref["table"]].check(ref["column"])


def _cell(rows, ref):
    index, column = ref
    return rows[index][column]


def _matches(rows, filters):
    return all((_cell(rows, ref) == value) == equals for ref, equals, value in filters)


class Totals:
    def __init__(self, args):
        self.groups: dict[tuple, tuple[int, Decimal]] = {}
        self.rounds_to = Decimal(1).scaleb(-args["scale"])
        self.rounding = _ROUNDING[args["rounding"]]
        self.per_row = args["round_at"] == "row"

    def rounded(self, amount):
        return amount.quantize(self.rounds_to, rounding=self.rounding)

    def add(self, group, amount):
        if group not in self.groups and len(self.groups) >= _MAX_GROUPS:
            raise TableError("分组数超限，未交付截断的汇总。")
        count, subtotal = self.groups.get(group, (0, Decimal(0)))
        self.groups[group] = count + 1, subtotal + (self.rounded(amount) if self.per_row else amount)

    def output(self):
        groups = [{"key": key, "rows": count, "amount": str(self.rounded(subtotal))}
                  for key, (count, subtotal) in sorted(self.groups.items())]
        total = sum((Decimal(group["amount"]) for group in groups), Decimal(0))
        return groups, str(self.rounded(total))


def _sum(args, tables, deadline):
    index = args["base"]
    joins = _join_plan(args, tables, deadline)
    fields = [_ref(ref, tables) for ref in args["group_by"]]
    amount = _ref(args["amount"], tables)
    filters = [(_ref(item["ref"], tables), item["op"] == "eq", item["value"]) for item in args["filters"]]
    counts = dict(input=len(tables[index].rows), calculated=0, filtered=0, unmatched=0, invalid_amount=0)
    totals = Totals(args)
    for row in tables[index].rows:
        _check_time(deadline)
        rows = {index: row, **{target: lookup.get(row[key]) for target, key, lookup in joins}}
        if None in rows.values():
            counts["unmatched"] += 1
        elif not _matches(rows, filters):
            counts["filtered"] += 1
        elif not _MONEY.fullmatch(value := _cell(rows, amount)):
            counts["invalid_amount"] += 1
        else:
            totals.add(tuple(_cell(rows, ref) for ref in fields), Decimal(value))
            counts["calculated"] += 1
    return counts, *totals.output()


def calculate(tables, args) -> dict:
    if not valid(args, tables):
        raise TableError("核算参数或附件编号无效。")
    ids = [args["base"], *(item["table"] for item in args["joins"])]
    if sum(len(tables[index][0]) for index in ids) > MAX_BYTES:
        raise TableError("本次核算的表格总大小超限。")
    deadline = time.monotonic() + 1
    try:
        parsed = {index: _read(tables[index], deadline) for index in ids}
        with localcontext() as context:
            context.prec = 40
            counts, groups, total = _sum(args, parsed, deadline)
    except (csv.Error, UnicodeError):
        raise TableError("附件不是有效的 UTF-8 CSV/TSV 表格，未核算。") from None
    partial = counts["unmatched"] or counts["invalid_amount"]
    result = {"calculation_state": "部分完成" if partial else "已核算", "answer_state": "待核对",
              "rules": args, "counts": counts, "groups": groups, "total": total}
    _check_time(deadline)
    if len(json.dumps(result, ensure_ascii=False).encode("utf-8")) > 7000:
        raise TableError("核算输出超限，未交付截断的汇总。")
    return result
