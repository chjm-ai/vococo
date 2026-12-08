"""Antigravity 正式仓库入口和无法定仓时的操作卡。"""
from __future__ import annotations

import logging
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from .. import config
from ..core import business_repositories as repos
from ..memory import agents, notices
from . import clarify

log = logging.getLogger(__name__)

NOTICE_REASON = "需要确认代码仓库"
_OPTIONS = ["指定已有仓库", "新项目，确认建仓目录"]
_PROMPT = (
    "正式代码仓库副本未就绪。请选择下一步：已有仓库，提供原仓的绝对路径；"
    "如果是新项目，先确认专用代码目录，不在当前资料目录建仓。选择不会直接创建仓库或批准写入。"
)


def scoped_checkouts(key: str) -> tuple[str, ...]:
    """允许沙箱进入会话已准备的隔离副本，不加入原仓或临时授权目录。"""
    from ..memory import session_store
    from ..tools import repository_gate

    owner = agents.agent_for_session(key)
    copies = repos.copies_for_session(owner, key) if owner else ()
    candidates = [session_store.get_worktree(key), *(str(copy.checkout) for copy in copies)]
    allowed = []
    for path in dict.fromkeys(candidates):
        try:
            if path and Path(path).is_dir() and not Path(path).is_symlink() and repository_gate.is_prepared_write(key, path, None):
                allowed.append(path)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
    return tuple(allowed)


def prompt_for_session(key: str) -> str:
    """只展示会话已知的来源，不用宿主默认项目当作客户项目。"""
    owner = agents.agent_for_session(key)
    candidates = repos.session_sources(owner, key) if owner else []
    project = config.project_root_for(key)
    project_git = None
    if project:
        try:
            project_git = repos._git(Path(project), "rev-parse", "--show-toplevel")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    lines = ["正式仓库任务：如果用户指定原仓，或当前项目明确属于一个仓库，先调用 prepare_repository。"
             "只在工具返回的副本路径内读写和构建：Read/Write/Edit 使用绝对路径，终端命令显式使用该工作目录。"
             "多个候选不能猜；无对应仓库时让用户指定已有原仓，或确认新项目的专用目录，不在资料目录初始化。"]
    if project_git:
        lines.append(f"当前项目所属 Git 原仓：{project_git}")
    if candidates:
        lines.append("本会话可准备的其他原仓（不一定是当前项目）：\n" + "\n".join(dict.fromkeys(candidates)))
    return "\n" + "\n".join(lines)


@dataclass
class Setup:
    targets: set[str | None] = field(default_factory=set)
    missing_path: bool = False

    @property
    def blocked(self) -> bool:
        return bool(self.targets or self.missing_path)

    def preparation_result(self, result: dict) -> None:
        data = result.get("structuredContent") or {}
        if result.get("isError"):
            self.missing_path |= data.get("repository_setup_required") is True
        elif source := data.get("repository_source"):
            self.missing_path = False
            self.targets.discard(source)

    async def present(self, key: str, turn_id: int, model: str) -> str:
        if not self.blocked:
            return ""
        ctx = clarify.current()
        if (not ctx or ctx.session_key != key or ctx.turn_id != turn_id
                or getattr(ctx.adapter, "platform", None) != "web"):
            return "仓库写入未执行。请提供已有仓库路径，或先确认新项目的专用建仓目录。"
        return await _present_choice(ctx, model)


async def _present_choice(ctx, model: str) -> str:
    from .core import Choice

    cid = uuid.uuid4().hex[:10]
    # 不阻塞回合：聊天按钮和铃铛都复用已结束提问的补答链路，不产生任何审批许可。
    try:
        if notices.refresh_repository_choice(ctx.session_key, NOTICE_REASON, ctx.turn_id, model):
            return "仓库仍未就绪，已更新原铃铛卡。也可直接回复已有仓库的绝对路径。"
        nid = notices.add(session_key=ctx.session_key, kind="ask", prompt=_PROMPT, options=_OPTIONS,
                          clarify_id=cid, status="expired", reason=NOTICE_REASON, tool="prepare_repository",
                          source_turn_id=ctx.turn_id, resume_model=model)
        cid = (notices.get(nid) or {}).get("clarify_id") or cid
    except Exception:
        log.warning("AGY 仓库提醒登记失败，turn_id=%s", ctx.turn_id, exc_info=True)
        return "仓库未就绪，未能保存提醒。请直接回复已有仓库的路径，或确认新项目的专用目录。"
    try:
        await ctx.adapter.present_choice(ctx.chat_id, Choice(
            prompt=_PROMPT, clarify_id=cid,
            options=[(f"/clarify {cid} {i}", label) for i, label in enumerate(_OPTIONS)],
        ))
    except Exception:
        log.warning("AGY 仓库选择卡未送达；提醒已保存在铃铛，turn_id=%s", ctx.turn_id, exc_info=True)
        return "仓库未就绪，提醒已保存在铃铛；聊天操作卡未能送达。"
    return "仓库未就绪。请选择聊天里的仓库操作卡；铃铛也已保留这条提醒。"
