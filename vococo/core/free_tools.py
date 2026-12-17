"""自研聊天只提供时间与本轮附件的只读工具。"""
import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from ..gateway import codex_tools
from ..memory import agents, session_store
from ..tools import danger
from . import free_table

_MAX_RESULT = 12_000


def _spec(name: str, description: str, properties: dict) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False,
    }}}


def _clean_result(text: str) -> str:
    text = danger.redact_secrets(text)
    text = session_store._HANDOFF_CREDENTIAL_URL.sub("[已省略凭据地址]", text)
    text = session_store._HANDOFF_CREDENTIAL.sub("[已省略凭据]", text)
    if len(text) > _MAX_RESULT:
        text = text[:8000] + "\n[工具结果过长，已截取首尾]\n" + text[-3900:]
    return text


def attachment_read_allowed(key: str, *, draft_owner: dict | None = None) -> bool:
    if draft_owner is not None and not session_store.session_binding(key):
        # 首条消息先校验上传，再绑定会话；这里只接受网页已核实的 Agent。
        denied = draft_owner.get("disallowed_tools") if draft_owner["id"] != agents.GENERAL_ID else None
    else:
        denied = agents.runtime_for_session(key).get("disallowed_tools")
    return not codex_tools._matches_denied(("Read", "read_file", "read_attachment"), denied or ())


class Tools:
    def __init__(self, key: str, turn_id: int, attachments=None):
        self.key = key
        self.turn_id = turn_id
        self.attachments = attachments

    def _may_read(self) -> bool:
        return (self.attachments is not None and session_store.get_chat_engine(self.key) == "free"
                and session_store.has_live_attachment_turn(self.key, self.turn_id) and attachment_read_allowed(self.key))

    def can_page_attachment(self) -> bool:
        return bool(self.attachments and self.attachments.deferred and self._may_read())

    def _attachment_args(self, args: dict) -> bool:
        return (self.can_page_attachment() and set(args) == {"index", "offset"}
                and all(type(args[k]) is int for k in args))

    def _table_allowed(self) -> bool:
        if not self.attachments or not self.attachments.tables or not self._may_read():
            return False
        denied = agents.runtime_for_session(self.key).get("disallowed_tools") or ()
        return not codex_tools._matches_denied((free_table.NAME,), denied)

    async def _calculate_table(self, args: dict) -> tuple[bool, str]:
        if not self._table_allowed():
            return False, "原轮结束或附件权限已变，未核算。"
        try:
            result = await asyncio.to_thread(free_table.calculate, self.attachments.tables, args)
        except free_table.TableError as exc:
            return False, str(exc)
        if not self._table_allowed():
            return False, "原轮结束或附件权限已变，没有交回核算结果。"
        payload = json.dumps(result, ensure_ascii=False)
        if _clean_result(payload) != payload:
            return False, "核算结果不能安全交回，需人工核对。"
        return True, payload

    def specs(self) -> list[dict]:
        definitions = [_spec("get_current_time", "只读获取当前北京时间（UTC+8）。", {})]
        if self.can_page_attachment():
            definitions.append(_spec("read_attachment", "按本轮清单编号和 UTF-8 字节偏移读取未内联的附件正文。",
                                     {"index": {"type": "integer"}, "offset": {"type": "integer"}}))
        if self._table_allowed():
            definitions.append({"type": "function", "function": {"name": free_table.NAME,
                "description": f"仅对本轮表格编号 {sorted(self.attachments.tables)} 按用户规则核算。"
                               "基表按原值匹配，关联表键须唯一；匹配后筛选、分组并求金额和。"
                               "逐行或逐组舍入，总计为分组金额之和。只声称已核算，不等于答案已验证。",
                "parameters": free_table.SCHEMA}})
        return definitions

    def validate(self, name: str, args: dict) -> None:
        if name == "get_current_time" and not args:
            return
        if name == "read_attachment" and self._attachment_args(args):
            return
        if name == free_table.NAME and self._table_allowed() and free_table.valid(args, self.attachments.tables):
            return
        raise codex_tools.ToolDenied("工具未开放或参数无效。")

    async def run(self, name: str, args: dict) -> tuple[bool, str]:
        if name == "get_current_time" and args == {}:
            return True, datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
        if name == "read_attachment" and self._attachment_args(args):
            ok, text = self.attachments.read(args["index"], args["offset"])
            return ok, _clean_result(text)
        if name == free_table.NAME:
            return await self._calculate_table(args)
        return False, "工具未开放或参数无效。"
