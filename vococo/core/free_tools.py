"""自研引擎的工具白名单，代码操作复用现有的受控宿主工具。"""
import asyncio
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from pathlib import Path

from .. import config
from ..gateway import codex_tools, settings_store
from ..memory import agents, free_operations, session_store
from ..tools import danger, repository_gate
from . import business_repositories, free_mcp, free_repository, free_table, free_workbench, isolated_git_status, worktree

# Git 状态和表格核算是受控复核；任意命令即使叫「测试」也按副作用处理。
_CODE_EFFECTS = {"write_file": "file", "edit_file": "file", "run_command": "command"}
EFFECTS = {**_CODE_EFFECTS, free_repository.NAME: "repository",
           free_workbench.CREATE: "create", free_workbench.UPDATE: "record_update"}
_CODE_NAMES = {"list_files", "read_file", *_CODE_EFFECTS}
_GIT_MODES = ("status", "staged_stat", "unstaged_stat")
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


class _SessionCodeTools(codex_tools.CodeTools):
    def _roots(self):
        # 不继承原仓和共享业务目录，避免读取服务数据与其他会话副本。
        workspace = worktree.conversation_workspace_path(self.key)
        roots = {workspace} if workspace.resolve() == workspace else set()
        own = session_store.get_worktree(self.key)
        candidates = [Path(own)] if own else []
        if owner := agents.agent_for_session(self.key):
            candidates.extend(c.checkout for c in business_repositories.copies_for_session(owner, self.key))
        for candidate in candidates:
            if repository_gate.is_prepared_write(self.key, str(candidate), str(self.cwd)):
                roots.add(candidate.resolve())
        return roots


def attachment_read_allowed(key: str, *, draft_owner: dict | None = None) -> bool:
    if draft_owner is not None and not session_store.session_binding(key):
        # 首条消息先校验上传，再绑定会话；这里只接受网页已核实的 Agent。
        denied = draft_owner.get("disallowed_tools") if draft_owner["id"] != agents.GENERAL_ID else None
    else:
        denied = agents.runtime_for_session(key).get("disallowed_tools")
    return not codex_tools._matches_denied(("Read", "read_file", "read_attachment"), denied or ())


class Tools:
    def __init__(self, key: str, cwd: str | None, attachments=None, *, user_text: str = ""):
        self.key = key
        self.code = _SessionCodeTools(key, cwd) if cwd else None
        self.attachments = attachments
        self.user_text = user_text
        self.mcp: dict[str, free_mcp.McpTool] = {}
        self.workbench: dict[str, dict] = {}
        self.turn_id: int | None = None

    async def enable_mcp(self, turn_id: int):
        if not self.attachments:
            self.mcp = await free_mcp.discover(self.key, turn_id)
            self.workbench = {item["function"]["name"]: item for item in free_workbench.specs(self.key, turn_id)}
            self.turn_id = turn_id

    def mcp_mutation(self, name: str) -> bool:
        tool = self.mcp.get(name)
        return bool(tool and tool.mutation)

    def can_show_mcp_observation(self, name: str, args: dict) -> bool:
        tool = self.mcp.get(name)
        return bool(tool and not tool.mutation and self.turn_id is not None
                    and free_mcp.can_use(self.key, self.turn_id, tool) and tool.valid(args))

    def can_page_attachment(self) -> bool:
        if not self.attachments or not self.attachments.deferred:
            return False
        return attachment_read_allowed(self.key)

    def _attachment_args(self, args: dict) -> bool:
        return (self.can_page_attachment() and set(args) == {"index", "offset"}
                and all(type(args[k]) is int for k in args))

    def _table_allowed(self) -> bool:
        if not self.attachments or not self.attachments.tables or self.turn_id is None:
            return False
        denied = agents.runtime_for_session(self.key).get("disallowed_tools") or ()
        return (attachment_read_allowed(self.key) and not codex_tools._matches_denied((free_table.NAME,), denied)
                and session_store.get_chat_engine(self.key) == "free"
                and session_store.has_live_attachment_turn(self.key, self.turn_id))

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

    def _prepare_allowed(self) -> bool:
        return (self.code is not None and self.attachments is None and self.turn_id is not None
                and free_mcp.manual_task_active(self.key, self.turn_id) and codex_tools._allowed(self.key, free_repository.NAME))

    def _git_allowed(self) -> bool:
        return (self.turn_id is not None and free_mcp.manual_task_active(self.key, self.turn_id)
                and isolated_git_status.allowed(self.key))

    def _git_args(self, args: dict) -> bool:
        return set(args) == {"mode"} and args["mode"] in _GIT_MODES and self._git_allowed()

    def _skill_allowed(self) -> bool:
        denied = agents.runtime_for_session(self.key).get("disallowed_tools") or ()
        return self.code is not None and not codex_tools._matches_denied(("Skill", "Read", "load_skill"), denied)

    def _verify_allowed(self) -> bool:
        return (self.code is not None and self.attachments is None and self.turn_id is not None
                and free_mcp.manual_task_active(self.key, self.turn_id) and codex_tools._allowed(self.key, "read_file")
                and not codex_tools._matches_denied(("verify_file_operation",), free_mcp._denied(self.key)))

    def _verify_args(self, args: dict) -> bool:
        return (set(args) == {"path", "operation_id"} and isinstance(args["path"], str) and 0 < len(args["path"]) <= 2048
                and isinstance(args["operation_id"], str) and bool(re.fullmatch(r"[0-9a-f]{32}", args["operation_id"]))
                and self._verify_allowed())

    def specs(self) -> list[dict]:
        definitions = [_spec("get_current_time", "只读获取当前北京时间（UTC+8）。", {})]
        definitions.extend(tool.spec() for tool in self.mcp.values())
        definitions.extend(self.workbench.values())
        if self._verify_allowed():
            definitions.append(_spec("verify_file_operation", "只读核对本会话未确认文件操作的实际内容与预期是否一致；"
                                     "需要宿主操作 ID 和原副本文件路径，不重试或改写旧回执。",
                                     {"path": {"type": "string", "maxLength": 2048},
                                      "operation_id": {"type": "string", "pattern": "^[0-9a-f]{32}$"}}))
        if self._prepare_allowed():
            definitions.append(_spec(free_repository.NAME, "准备或复用已明确指定的本地原仓隔离副本；"
                                     "只操作返回的副本。未关联仓库沿用宿主审批；不联网、不修改原仓工作文件。",
                                     {"path": {"type": "string", "maxLength": 2048}}))
        if self._git_allowed():
            definitions.append(_spec("git_status", "隔离查看本会话已登记项目工作树的已追踪状态或 diff 统计；不读原仓配置、不写入。",
                                     {"mode": {"type": "string", "enum": list(_GIT_MODES)}}))
        if self.can_page_attachment():
            definitions.append(_spec("read_attachment", "按本轮清单编号和 UTF-8 字节偏移读取未内联的附件正文。",
                                     {"index": {"type": "integer"}, "offset": {"type": "integer"}}))
        if self._table_allowed():
            definitions.append({"type": "function", "function": {"name": free_table.NAME,
                "description": f"仅对本轮表格编号 {sorted(self.attachments.tables)} 按用户规则核算。"
                               "基表按原值匹配，关联表键须唯一；匹配后筛选、分组并求金额和。"
                               "逐行或逐组舍入，总计为分组金额之和。只声称已核算，不等于答案已验证。",
                "parameters": free_table.SCHEMA}})
        if not self.code:
            return definitions
        for entry in codex_tools.specs():
            name = entry["name"]
            if name in _CODE_NAMES and codex_tools._allowed(self.key, name):
                definitions.append({"type": "function", "function": {"name": name,
                    "description": entry["description"], "parameters": entry["inputSchema"]}})
        if self._skill_allowed():
            definitions.append(_spec("load_skill", "按明确名称读取本会话已启用技能的说明；不自动执行技能。",
                                     {"name": {"type": "string"}}))
        return definitions

    def validate(self, name: str, args: dict) -> None:
        if name == "get_current_time" and not args:
            return
        if name == "read_attachment" and self._attachment_args(args):
            return
        if name == free_table.NAME and self._table_allowed() and free_table.valid(args, self.attachments.tables):
            return
        if name in self.mcp and self.mcp[name].valid(args):
            return
        if name in self.workbench and free_workbench.valid(name, args):
            return
        if name == free_repository.NAME and self._prepare_allowed() and free_repository.valid(args):
            return
        if name == "verify_file_operation" and self._verify_args(args):
            return
        if name == "git_status" and self._git_args(args):
            return
        if name == "load_skill" and self._skill_allowed() and set(args) == {"name"} and isinstance(args["name"], str):
            return
        if self.code and name in _CODE_NAMES:
            codex_tools._arguments(name, args)
            return
        raise codex_tools.ToolDenied("工具未开放或参数无效。")

    async def verify_file(self, args):
        if not self._verify_args(args):
            return False, "文件核对未开放或参数无效。", "no_observation"
        try:
            return await self.code.verify_file_operation(self.turn_id, args, self._verify_allowed)
        except codex_tools.ToolDenied as exc:
            return False, _clean_result(str(exc)), "no_observation"
        except (OSError, ValueError, TimeoutError):
            return False, "文件核对未完成。", "no_observation"

    async def run(self, name: str, args: dict, *, operation=None) -> tuple[bool, str]:
        if name in EFFECTS and operation is None:
            return False, "未登记宿主操作，未执行。"
        if name == "get_current_time" and args == {}:
            return True, datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
        if name == "read_attachment" and self._attachment_args(args):
            ok, text = self.attachments.read(args["index"], args["offset"])
            return ok, _clean_result(text)
        if name == free_table.NAME:
            return await self._calculate_table(args)
        if self.turn_id is not None and name in self.mcp:
            ok, detail = await free_mcp.invoke(self.key, self.turn_id, self.mcp[name], args, operation=operation)
            return ok, _clean_result(detail)
        if name == "verify_file_operation":
            ok, detail, _ = await self.verify_file(args)
            return ok, detail
        try:
            if name == free_repository.NAME:
                ok, detail = await free_repository.invoke(self.key, self.turn_id, args, user_text=self.user_text,
                                                          operation=operation, tool_allowed=self._prepare_allowed)
                return ok, _clean_result(detail)
            if name == "git_status" and self._git_args(args):
                result = await isolated_git_status.inspect(self.key, args["mode"], is_current=self._git_allowed)
                if not self._git_allowed():
                    return False, "原轮结束或工具权限已变，没有交回 Git 结果。"
                return True, _clean_result(result)
            if self.turn_id is not None and name in self.workbench:
                ok, detail = await free_workbench.invoke(self.key, self.turn_id, name, args, operation=operation)
                return ok, _clean_result(detail)
            if name == "load_skill" and self._skill_allowed():
                return True, _clean_result(await asyncio.to_thread(self._skill, args))
            if self.code and name in _CODE_NAMES:
                ok, detail = await self.code.run(name, args, operation=operation)
                return ok, _clean_result(detail)
        except (codex_tools.ToolDenied, isolated_git_status.StatusError, free_operations.OperationStopped) as exc:
            return False, _clean_result(str(exc))
        except (OSError, ValueError, TimeoutError):
            return False, "工具未成功完成；如涉及写入，先检查文件现状再决定是否重试。"
        return False, "工具未开放或参数无效。"

    def _skill(self, args: dict) -> str:
        name = args.get("name")
        if set(args) != {"name"} or not isinstance(name, str) or not name or len(name) > 100:
            raise codex_tools.ToolDenied("技能名称无效。")
        enabled = agents.runtime_for_session(self.key).get("skills")
        if enabled is None:
            project = config.project_root_for(self.key)
            enabled = settings_store.effective_skills(project or str(self.code.cwd), is_explicit_project=bool(project))
        if isinstance(enabled, list) and name not in enabled:
            raise codex_tools.ToolDenied("这个技能未在本会话启用。")
        root = settings_store._SKILLS_DIR.resolve()
        for folder in sorted(root.iterdir()):
            if folder.name.startswith(".") or folder.name != name:
                continue
            # 已安装的根可软链；不能通过子目录或叶文件软链读取根外数据。
            path = folder / "SKILL.md"
            if path.resolve() == path:
                return codex_tools._read(path)[0][:_MAX_RESULT]
        raise codex_tools.ToolDenied("未找到这个已安装的技能。")
