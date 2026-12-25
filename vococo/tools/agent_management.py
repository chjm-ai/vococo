"""对话中的持久 Agent 管理：只允许配置已存在的能力。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from claude_agent_sdk import tool

from ..gateway import settings_store
from ..memory import agents, projects
from . import danger


def _result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def _capabilities(args: dict) -> dict:
    result = {}
    for key in ("skills", "mcp"):
        if key not in args:
            continue
        value = args[key]
        if value is None:
            result[key] = None
            continue
        if not isinstance(value, list) or any(not isinstance(x, str) or not x.strip() for x in value):
            raise ValueError(f"{key} 必须是非空名称的列表或 null")
        names = list(dict.fromkeys(x.strip() for x in value))
        if key == "skills":
            available = {x["name"] for x in settings_store.list_skills()}
        else:
            available = {x["name"] for x in settings_store.list_external() if x.get("enabled", True)}
        missing = sorted(set(names) - available)
        if missing:
            scope = "设置页全局技能中未找到" if key == "skills" else "未找到或未全局启用"
            raise ValueError(f"{key} {scope}：{', '.join(missing)}")
        result[key] = names
    return result


def _check_new(name: str, path: str | None) -> None:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
        raise ValueError("名称须为 1–40 个字符")
    by_hash = agents._agents_by_project_hash()
    for project in projects.list_projects():
        agent_id = by_hash.get(project["hash"], project["hash"])
        meta = agents._read_meta(agent_id)
        if not meta.get("name") and not (agents.home(agent_id) / "AGENT.md").is_file():
            continue
        existing = agents._build(agent_id, meta, project["path"])
        if existing["name"].casefold() == name.strip().casefold():
            raise ValueError("同名 Agent 已存在，请勿重复创建")
    if path is not None:
        if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isdir(path):
            raise ValueError("工作目录须为已存在的绝对路径")
        normalized = projects.normalize_project_path(path)
        phash = projects.project_hash(normalized)
        if by_hash.get(phash) or (agents.home(phash) / "AGENT.md").is_file() or agents._read_meta(phash).get("name"):
            raise ValueError("工作目录已绑定 Agent，不能通过创建操作重命名")


def _describe_caps(changes: dict) -> str:
    return "；".join(f"{k}: {'跟随全局' if v is None else ', '.join(v) or '无'}" for k, v in changes.items()) or "能力跟随全局"


def _cosmetic_settings(args: dict) -> dict:
    changes = {}
    if "name" in args:
        name = args["name"]
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
            raise ValueError("名称须为 1–40 个字符")
        changes["name"] = name.strip()
    if "avatar" in args:
        avatar = args["avatar"]
        allowed = {"shape": agents.AVATAR_SHAPES, "color": agents.AVATAR_COLORS, "eyes": agents.AVATAR_EYES}
        if not isinstance(avatar, dict) or not avatar:
            raise ValueError("头像须为包含 shape/color/eyes 的对象")
        if any(key not in allowed or not isinstance(value, str) or value not in allowed[key]
               for key, value in avatar.items()):
            raise ValueError("头像字段或取值无效")
        changes["avatar"] = avatar
    return changes


def _read_agent(agent_id: str) -> dict | None:
    meta = agents._read_meta(agent_id)
    if meta.get("workdir"):
        return agents._build(agent_id, meta, meta["workdir"])
    for project in projects.list_projects():
        if project["hash"] != agent_id or agents._agents_by_project_hash().get(agent_id):
            continue
        if meta.get("name") or (agents.home(agent_id) / "AGENT.md").is_file():
            return agents._build(agent_id, meta, project["path"])
    return None


def _visible_agents() -> list[dict]:
    with agents.read_snapshot():
        by_hash = agents._agents_by_project_hash()
        rows = [agents._build(agents.GENERAL_ID, agents._read_meta(agents.GENERAL_ID), None)]
        for project in projects.list_projects():
            aid = by_hash.get(project["hash"], project["hash"])
            meta = agents._read_meta(aid)
            if agents.is_current_project(meta, project["hash"]) and (
                    meta.get("name") or (agents.home(aid) / "AGENT.md").is_file()):
                rows.append(agents._build(aid, meta, project["path"]))
        return rows


@tool(
    "inspect_agent_access",
    "只读查询 Agent 的工作目录、成果目录、默认权限档位、飞书绑定及关联目录。省略 id 查询可见的所有 Agent。"
    "不读取配置正文、不返回登录凭据、不修改配置。查看权限优先用此入口，不用终端读配置文件。",
    {"type": "object", "properties": {"id": {"type": "string"}}, "additionalProperties": False},
)
async def inspect_agent_access(args: dict) -> dict:
    from ..memory import session_store
    from ..core import tasks

    key = danger.repository_session_key()
    task = tasks.task_for_session(key) if key else None
    sources = (session_store.active_source_access(key), tasks.automatic_access(task) if task else {})
    if (not key or danger._is_group_session(key)
            or any(s.get("remote_brain") or s.get("cross_session_delivery") for s in sources)):
        return _result("该入口仅供本机直接会话查看 Agent 配置摘要。")
    target = args.get("id")
    rows = [{"id": a["id"], "name": a["name"], "permission": a["permission"],
             "workdir": a["workdir"], "output_dir": a["output_dir"],
             "workdir_available": a["workdir_available"],
             "lark_profiles": a["lark_profiles"], "linked_folders": [x["path"] for x in a["links"]]}
            for a in _visible_agents() if target is None or target == a["id"]]
    return _result(json.dumps({"agents": rows}, ensure_ascii=False))


def _folder_scope(raw: str) -> tuple[Path, tuple[int, int]]:
    from .. import config

    if not isinstance(raw, str) or not raw.startswith("/") or "\0" in raw:
        raise ValueError("请提供具体项目目录的绝对路径。")
    given = Path(raw)
    path = given.resolve(strict=True)
    home = Path.home().resolve()
    if not path.is_dir() or path != given or not path.is_relative_to(home):
        raise ValueError("只接受用户目录下真实存在、无符号链接的普通文件夹。")
    parts = path.relative_to(home).parts
    if len(parts) < 2 or any(p.startswith(".") for p in parts):
        raise ValueError("请缩小到具体项目子目录，不授权整个主目录、一级目录或隐藏目录。")
    if parts[0] == "Library" and (parts[:2] != ("Library", "Mobile Documents") or len(parts) < 5):
        raise ValueError("只允许 iCloud Drive 中的具体项目资料子目录。")
    roots = (config.DATA_DIR, config.AGENT_WORKSPACES_DIR, config.AI_BRAIN_DIR)
    if (any(path.is_relative_to(p.resolve()) or p.resolve().is_relative_to(path) for p in roots)
            or any((p / ".git").exists() for p in (path, *path.parents))):
        raise ValueError("Git 仓库、运行数据和记忆目录不通过此入口授权。")
    info = path.stat()
    return path, (info.st_dev, info.st_ino)


@tool(
    "authorize_agent_folder",
    "用户明确要求长期授权某个具体资料目录后使用。仅给当前项目 Agent 关联该目录，需单次批准；"
    "已关联不会重复问。只为普通资料使用；Git 仓库用 prepare_repository。不要自行从单次编辑推断长期授权。",
    {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"], "additionalProperties": False},
)
async def authorize_agent_folder(args: dict) -> dict:
    from ..gateway import clarify
    from ..memory import session_store
    from ..core import tasks

    ctx = clarify.current()
    key = ctx.session_key if ctx else ""
    if not ctx or getattr(ctx.adapter, "platform", "") != "web" or tasks.task_id_from_session_key(key):
        return _result("请在该 Agent 的普通网页会话中授权。")
    access = session_store.active_source_access(key)
    if access.get("remote_brain") or access.get("cross_session_delivery"):
        return _result("续接或远程来源不能增加 Agent 的目录权限。")
    try:
        path, identity = _folder_scope(args.get("path"))
        owner = agents.agent_for_session(key)
        if not owner or owner["id"] == agents.GENERAL_ID:
            raise ValueError("请在目标项目 Agent 的会话中授权。")
        if str(path) in {r["path"] for r in owner["links"]}:
            return _result("此目录已经关联，无需重复审批。")
        if not await danger.require_approval("关联 Agent 资料目录", f"{owner['name']} · {path}\n"
                                             "允许当前 Agent 持续读写此目录及其子项，可在设置中撤销。", once_only=True):
            return _result("未获批准，没有增加目录权限。")
        with agents._UPDATE_LOCK:
            current = agents.agent_for_session(key)
            if (not current or current["id"] != owner["id"] or _folder_scope(args["path"]) != (path, identity)
                    or current["links"] != owner["links"]):
                raise ValueError("目录或 Agent 关联在审批期间发生变化，请重新核对。")
            saved = agents.update(owner["id"], links=[*current["links"], {"path": str(path)}],
                                  pinned_folder=(str(path), identity))
            if saved is None:
                raise ValueError("未保存，Agent 已不可用。")
    except (OSError, ValueError) as exc:
        return _result(f"未关联目录：{exc}")
    return _result(f"已关联：{owner['name']} → {path}；仅授予这个目录。")


@tool(
    "create_agent",
    "创建持久 Agent，需经过审批。名称或工作目录已被占用时拒绝，不会重命名已有 Agent。"
    "skills/mcp 可选，仅接受设置页列出的全局技能和已启用的外部 MCP；省略或 null 跟随全局，"
    "空列表清空专属名单，但插件技能或会话临时 MCP 仍可能加载。不会安装技能、改变权限或创建定时任务。",
    {"type": "object", "properties": {
        "name": {"type": "string"}, "path": {"type": "string"},
        "skills": {"type": ["array", "null"], "items": {"type": "string"}},
        "mcp": {"type": ["array", "null"], "items": {"type": "string"}},
    }, "required": ["name"]},
)
async def create_agent(args: dict) -> dict:
    name, path = args.get("name"), args.get("path")
    try:
        _check_new(name, path)
        changes = _capabilities(args)
    except ValueError as exc:
        return _result(f"未创建：{exc}")
    resolved_path = projects.normalize_project_path(path) if path else None
    detail = f"创建「{name.strip()}」；工作目录：{resolved_path or '自动新建'}；{_describe_caps(changes)}"
    if not await danger.require_approval("创建或配置 Agent", detail):
        return _result("未批准，未创建 Agent。")
    with agents._UPDATE_LOCK:
        try:
            if path and projects.normalize_project_path(path) != resolved_path:
                raise ValueError("工作目录在审批期间发生变化，请重新确认")
            _check_new(name, resolved_path)
            changes = _capabilities(args)
        except ValueError as exc:
            return _result(f"未创建：{exc}")
        try:
            agent = agents.create(name.strip(), resolved_path)
        except Exception as exc:
            return _result(f"创建失败：{exc}；可能留下部分文件，请先检查 Agent 列表和工作目录，勿直接重试。")
        try:
            if changes:
                agent = agents.update(agent["id"], **changes)
        except Exception as exc:
            return _result(f"Agent 已创建（ID：{agent['id']}），但配置能力失败：{exc}；请检查后重试配置。")
    return _result(f"已创建 Agent「{agent['name']}」，ID：{agent['id']}，工作目录：{agent['workdir']}；{_describe_caps(changes)}。")


def _check_migration_session(agent_id: str) -> None:
    from ..core import tasks
    from ..gateway import clarify
    from ..memory import session_store

    ctx = clarify.current()
    key = ctx.session_key if ctx else ""
    if not ctx or getattr(ctx.adapter, "platform", "") != "web" or tasks.task_id_from_session_key(key):
        raise ValueError("请在目标 Agent 的普通网页会话中迁移。")
    access = session_store.active_source_access(key)
    if access.get("remote_brain") or access.get("cross_session_delivery"):
        raise ValueError("续接或远程来源不能迁移目录。")
    if (agents.agent_for_session(key) or {}).get("id") != agent_id:
        raise ValueError("只能迁移当前会话所属的 Agent。")


async def _migrate_workdir(args: dict, before: dict) -> dict:
    try:
        if set(args) != {"id", "workdir"}:
            raise ValueError("工作目录迁移不能与其他设置同时提交。")
        agent_id = before["id"]
        _check_migration_session(agent_id)
        path, identity = _folder_scope(args["workdir"])
        agents.check_workdir_migration(before, str(path))
        if str(path) == before["workdir"] and before["workdir_available"] is not False:
            return _result(f"工作目录已经是 {path}，无需迁移。")
        detail = (f"{before['name']}（{agent_id}）\n原工作目录：{before['workdir']}\n新工作目录：{path}\n"
                  "授予新目录持续读写；不搬文件。保留会话、记忆、正式成果目录和调度。")
        if not await danger.require_approval("迁移 Agent 工作目录", detail, force_prompt=True, once_only=True):
            return _result("未批准，工作目录未变。")
        _check_migration_session(agent_id)
        with agents._UPDATE_LOCK:
            if _folder_scope(args["workdir"]) != (path, identity):
                raise ValueError("目录身份在审批期间发生变化。")
            updated = agents.migrate_workdir(agent_id, before["workdir"], str(path), identity)
    except (OSError, ValueError) as exc:
        return _result(f"未迁移：{exc}")
    return _result(f"已迁移 Agent「{updated['name']}」（{agent_id}）工作目录：{updated['workdir']}；"
                   f"正式成果仍存：{updated['output_dir']}。")


@tool(
    "update_agent",
    "配置已有 Agent。仅修改 name(名称)或 avatar(头像)免审批；技能和外部 MCP 仍需审批。"
    "迁移业务 Agent 工作目录用 id 和 workdir（已存在的绝对路径），不能与其他字段同传；只在本 Agent 普通网页会话中单次审批。"
    "按 ID 指定；能力名单省略不修改，null 跟随全局，空列表清空专属名单。"
    "仅接受设置页已有技能和启用的 MCP，不更改权限。头像字段 shape/color/eyes 使用已有合法值。",
    {"type": "object", "properties": {
        "id": {"type": "string"},
        "workdir": {"type": "string"},
        "name": {"type": "string"},
        "avatar": {"type": "object", "properties": {
            "shape": {"type": "string", "enum": sorted(agents.AVATAR_SHAPES)},
            "color": {"type": "string", "enum": sorted(agents.AVATAR_COLORS)},
            "eyes": {"type": "string", "enum": sorted(agents.AVATAR_EYES)},
        }, "additionalProperties": False},
        "skills": {"type": ["array", "null"], "items": {"type": "string"}},
        "mcp": {"type": ["array", "null"], "items": {"type": "string"}},
    }, "required": ["id"]},
)
async def update_agent(args: dict) -> dict:
    agent_id = args.get("id")
    if not isinstance(agent_id, str) or not agents.valid_id(agent_id) or agent_id == agents.GENERAL_ID:
        return _result("请提供有效的项目 Agent ID；总助理使用全局设置。")
    before = _read_agent(agent_id)
    if not before:
        return _result("Agent 不存在。")
    if "workdir" in args:
        return await _migrate_workdir(args, before)
    try:
        changes = _capabilities(args)
        cosmetic = _cosmetic_settings(args)
        if not changes and not cosmetic:
            raise ValueError("请指定 name、avatar、skills 或 mcp")
    except ValueError as exc:
        return _result(f"未修改：{exc}")
    detail = f"配置「{before['name']}」（{agent_id}）；原配置：{_describe_caps({k: before.get(k) for k in changes})}；新配置：{_describe_caps(changes)}"
    if changes and not await danger.require_approval("创建或配置 Agent", detail):
        return _result("未批准，未修改 Agent。")
    with agents._UPDATE_LOCK:
        current = _read_agent(agent_id)
        if not current or any(current.get(k) != before.get(k) for k in ("name", "workdir", *changes)):
            return _result("Agent 或相关配置在审批期间发生变化，请重新确认。")
        try:
            changes = _capabilities(args)
            # agents.update 在同一把锁内重读元数据，只提交指定字段，不回写权限快照。
            updated = agents.update(agent_id, **changes, **cosmetic)
        except ValueError as exc:
            return _result(f"未修改：{exc}")
    summary = _describe_caps(changes) if changes else "已更新名称/头像，未更改能力或权限"
    return _result(f"已配置 Agent「{updated['name']}」（{agent_id}）：{summary}。")
