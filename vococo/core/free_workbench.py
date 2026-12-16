"""自研普通任务的人工待办写入；审批绑定唯一对象和批准前快照。"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from dataclasses import dataclass

from jsonschema import Draft202012Validator

from ..gateway import agy_tools, settings_store
from ..memory import workbench
from ..tools import danger
from . import free_mcp

CREATE = "create_workbench_task"
UPDATE = "update_workbench_task"

_TEXT = {
    "title": {"type": "string", "maxLength": 160},
    "detail": {"type": "string", "maxLength": 2000},
    "date": {"type": "string", "maxLength": 10, "description": "YYYY-MM-DD；空字符串清除日、周、月排期。"},
}
_PROPERTIES = {
    CREATE: {"project": {"type": "string", "pattern": r"^wp_[0-9a-f]{12}$"}, **_TEXT},
    UPDATE: {"task": {"type": "string", "pattern": r"^wt_[0-9a-f]{12}$"}, **_TEXT,
             "status": {"type": "string", "enum": ["todo", "done", "focus", "block"]},
             "reason": {"type": "string", "maxLength": 240}},
}
_SCHEMAS = {name: {"type": "object", "properties": props, "additionalProperties": False,
                   "required": ["project", "title"] if name == CREATE else ["task", "reason"]}
            for name, props in _PROPERTIES.items()}
_DESCRIPTIONS = {
    CREATE: "在已存在的工作台项目中新建一条人工待办，须一次性批准。project 用项目 ID，不会派 AI 或新建项目。",
    UPDATE: "按任务 ID 修改现有人工待办的标题、备注、日期或状态。reason 说明原因；须批准，不删除、不移动、不改变执行者。",
}


def allowed(key: str, turn_id: int, name: str) -> bool:
    return (name in _SCHEMAS and free_mcp.manual_task_active(key, turn_id) and settings_store.vococo_enabled()
            and not agy_tools._denied(name, free_mcp._denied(key)))


def specs(key: str, turn_id: int) -> list[dict]:
    return [{"type": "function", "function": {"name": name, "description": _DESCRIPTIONS[name], "parameters": schema}}
            for name, schema in _SCHEMAS.items() if allowed(key, turn_id, name)]


def normalized(name: str, args: dict) -> dict:
    data = {key: value.strip() if isinstance(value, str) else value for key, value in args.items()}
    if name == CREATE:
        for key in ("date", "detail"):
            data.setdefault(key, "")
    return data


def valid(name: str, args: dict) -> bool:
    schema = _SCHEMAS.get(name)
    if not schema or not Draft202012Validator(schema).is_valid(args):
        return False
    data = normalized(name, args)
    if ("title" in data and not data["title"]) or (name == UPDATE and not data["reason"]):
        return False
    if data.get("date"):
        try:
            if dt.date.fromisoformat(data["date"]).isoformat() != data["date"]:
                return False
        except ValueError:
            return False
    return not free_mcp._credential_text(json.dumps(data, ensure_ascii=False))


def _project(project_id):
    return next((row for row in workbench.list_projects() if row["id"] == project_id), None)


def _date_fields(date: str) -> dict:
    if not date:
        return {"date": None, "month": None, "week": None}
    day = dt.date.fromisoformat(date)
    monday = day - dt.timedelta(days=day.weekday())
    return {"date": date, "month": date[:7], "week": monday.isoformat()}


@dataclass(frozen=True)
class Change:
    project: dict
    fields: dict
    task: dict | None = None
    reason: str = ""

    def preview(self) -> dict:
        target = {"项目 ID": self.project["id"], "项目名": self.project["name"], "执行者": "人工"}
        if self.task is None:
            return {"操作": "新建人工待办", "目标": target, "写入": self.fields}
        target.update({"任务 ID": self.task["id"], "当前标题": self.task["title"]})
        return {"操作": "修改人工待办", "目标": target, "原因": self.reason,
                "修改前": {key: self.task.get(key) for key in self.fields}, "修改后": self.fields}

    def apply(self):
        if self.task is None:
            return workbench.create_task(self.project["id"], expected_project_name=self.project["name"], **self.fields)
        expected = (self.task["updatedAt"], self.project["id"], self.project["name"])
        return workbench.update_task(self.task["id"], expected_human_task=expected, **self.fields)


def _plan(name, args) -> Change | None:
    if name == CREATE:
        project = _project(args["project"])
        fields = {"title": args["title"], "detail": args["detail"], **_date_fields(args["date"])}
        return Change(project, fields) if project else None
    task = workbench.get_task(args["task"])
    if not task or task["assignee"] != "human" or task["deletedAt"] is not None:
        return None
    project = _project(task["project"]) if task["project"] else {"id": "", "name": "未分组"}
    fields = {key: args[key] for key in ("title", "detail", "status") if key in args}
    if "date" in args:
        fields.update(_date_fields(args["date"]))
    fields = {key: value for key, value in fields.items() if task.get(key) != value}
    return Change(project, fields, task, args["reason"]) if project and fields else None


async def invoke(key: str, turn_id: int, name: str, args: dict, *, operation=None) -> tuple[bool, str]:
    if not allowed(key, turn_id, name) or not valid(name, args):
        return False, "本轮工具不可用，或参数未通过校验。"
    plan = _plan(name, normalized(name, args))
    if plan is None:
        return False, "找不到可用的人工任务或项目，或者没有需要修改的字段。"
    preview = free_mcp.approval_detail(plan.preview())
    if free_mcp._credential_text(preview):
        return False, "操作详情可能含凭据，未提交审批。"
    if operation:
        target = plan.task["id"] if plan.task else plan.project["id"]
        version = (plan.project["id"], plan.project["name"], plan.task["updatedAt"] if plan.task else None)
        operation.prepare(target, version, canonical_args=plan.fields, approval_detail=preview)
    if not await danger.require_approval("自研写入工作台人工待办", preview, force_prompt=True, private_detail=True):
        return False, "未获得本轮批准，工作台没有修改。"
    if not allowed(key, turn_id, name):
        return False, "审批结束时原轮或工具已关闭，工作台没有修改。"
    if operation:
        operation.approve()
        operation.start()
    try:
        task = plan.apply()
    except sqlite3.Error:
        return False, "工作台写入结果未确认，请先查询状态，不要直接重试。"
    if task is None:
        if operation:
            operation.receipt(False, "目标已变化，未修改")
        return False, "批准后目标已变化，未修改；请重新查询，不要沿用旧批准。"
    note = f"已{'新建' if name == CREATE else '修改'}人工待办，ID：{task['id']}。"
    if operation:
        operation.receipt(True, note)
    return True, note
