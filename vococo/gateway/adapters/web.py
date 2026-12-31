"""Web 适配器 —— 手机浏览器直连的自建渠道。

一个进程内起 aiohttp:
- GET  /                 单页应用(聊天界面)
- GET  /events           SSE 长连接,服务器把流式事件推给浏览器
- POST /send             浏览器发消息(文本 + 可选图片)进 inbox
- GET  /conversations    会话列表(侧边栏)
- GET  /history?conv=    某会话最近历史(切换会话时加载;带 before 可向前翻页)
- POST /conv/rename      重命名会话
- POST /conv/delete      删除会话

只负责 Web 的 I/O 和渲染;命令/会话/事件流都在 gateway.core。
Web 端不改写 Markdown 表格(浏览器能原生渲染),这正是"样式更好"的地方。
"""
from __future__ import annotations

import asyncio
import hashlib
import functools
import hmac
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from collections import Counter, deque
from contextlib import nullcontext
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable
from urllib.parse import unquote, urlsplit

from aiohttp import web

from ... import config, providers
from ...core import attachment_policy, engine_replay, free_engine, model_preferences, title
from ...core.agent import AgentReply, FileAttachment, upstream_label
from ...memory import session_store, workbench
from .. import agy_trial, codex_native, codex_tools
from .. import git_status, settings_store, stats
from ..core import COMMAND_LIST, MODEL_CHOICES, Choice, Sink, blocked_model_commands, is_command
from .base import AudioAttachment, ImageAttachment, Incoming, OutboxDelivery, VideoAttachment
from ..web_auth import check_media_ticket, check_web_auth, sign_media_ticket
from .web_push import PUSH
from .web_outbox import QueueFull, WebOutbox

_STATIC = Path(__file__).resolve().parent / "web_static"
_SEND_RECEIPT_TTL = 60 * 60
_SEND_RECEIPT_LIMIT = 2000
_SEND_PENDING_LIMIT = 16
_SEND_REQUEST_TIMEOUT = 300

# index.html 引用的可版本化静态资源:_handle_index 把 "/name" 引用改写成 "?v=内容哈希"
_VERSIONED_ASSETS = (
    "styles.css", "mascot.css", "library.css", "library.js", "tool-card.js",
    # 2026-08-14 前端模块化:从 index.html 拆出的功能块(加载顺序即此顺序)
    "lazy.js", "app-core.js", "mascot.js", "preview.js", "mermaid-11.12.2.min.js", "markdown.js", "sidebar.js", "settings.js", "stats.js",
    "workbench.js", "automation-workbench.js",
    "research.js", "stream.js", "notices.js", "agents.js", "find.js", "composer.js", "voice.js",
)
_DOC_PREVIEW_MAX = 3 * 1024 * 1024  # 文档预览分屏读文件上限;超过就不读,前端提示下载/自己开
# 文档预览模糊兜底搜索用:直接拼接找不到时,按路径尾部扫一遍——AI 提到文件时经常掉了包名
# 前缀(比如把 vococo/memory/images.py 说成 memory/images.py)。跳过这些目录纯粹是
# 图快、避免误判(里面几乎不会是用户真正想看的文档),不是安全边界(边界仍是越界即拒)。
_DOC_SEARCH_SKIP_DIRS = {
    ".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build",
    ".next", ".cache", "target", ".pytest_cache", ".mypy_cache", ".obsidian",
}
_DOC_SEARCH_MAX_SCAN = 20000  # 扫描文件数上限,避免大仓库/大 vault 卡住请求

# 会话文档列表只收实际交付的可阅读文档/表格/演示稿；HTML 和代码文件都不显示。
_SESSION_DOC_EXTENSIONS = {
    ".md", ".markdown", ".txt", ".pdf", ".doc", ".docx", ".odt", ".rtf",
    ".csv", ".tsv", ".xls", ".xlsx", ".numbers", ".ppt", ".pptx", ".key", ".pages",
}
_SESSION_DOC_TRAILING = ".,;:!?，。；：！？）】》」』"

# 纵深防御(审计 web#5/#9 · 2-9)。CSP 里 script/style 仍留 'unsafe-inline'——前端是单文件
# 内联脚本,去掉会整页崩;但收紧 connect/img、禁 frame 嵌入/base/object/表单外发,给「未来
# 新增 innerHTML 分支忘了转义」兜底。frame-ancestors 'none' 顺带防点击劫持。
# frame-src/img-src 额外放 blob:/https: 是给文档预览分屏用(openDocPreview)——本地文件
# 走 /doc/preview 读成 blob 再塞 iframe/img,外部文档链接(比如已发布页面)直接 iframe 真
# URL。这条不影响 frame-ancestors 'none':那个管"别人能不能嵌我们",这个管"我们能不能嵌别人"。
_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "media-src 'self' data: blob:; "  # 保活音轨/防熄屏视频走 data: 内联(voice.js),blob: 给 WebRTC 兜底
    "img-src 'self' data: blob: https:; "
    "frame-src 'self' blob: https:; "
    "connect-src 'self'; "
    "base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'self'"
)

# 发布页(/pub/*)沙箱化 CSP:在站点默认策略上加 `sandbox`——强制把响应文档放进「不透明源」,
# 读不到聊天主站的 localStorage/Cookie(哪怕发布的页面被投毒也偷不走 X-Auth-Token),状态
# 变更请求 fetch 出来的 Origin 也会变成 "null",照样撞上 `_security_mw` 的同源校验被拦。
# allow-scripts/allow-popups 留给自包含 demo 页正常跑 JS、点外链跳转。
# frame-ancestors 从 'none' 改成 'self':文档预览分屏要把 /pub/ 页面直接塞进本站的 iframe
# 里(见 openDocPreview),继承 _CSP 原样的 'none' 会连自己都嵌不进去,导致预览面板一直空白
# (2026-07-30 踩过)。放宽到 'self' 只是"允许本站嵌自己发布的页面",不影响"防第三方站点
# 盗嵌"这条防线;真正防"页面被投毒偷 token"的是前面那句 sandbox 没给 allow-same-origin,
# 跟 frame-ancestors 无关,放宽这条不削弱那道防护。
_PUBLISH_CSP = (
    "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; "
    + _CSP.replace("frame-ancestors 'none'", "frame-ancestors 'self'")
)

# 应用型发布页白名单(相对发布根目录的精确路径):这类页面需要直连外部 API(用户自填 Key,
# 服务端不保存不转发)和 localStorage/IndexedDB 持久化,sandbox 会同时杀掉这两者,所以
# 对白名单页用宽松 CSP:去掉 sandbox(同源存储/请求恢复),connect-src 只放行白名单里
# 写明的外部域,其余指令沿用站点默认 _CSP 的收紧。子目录同名文件不能继承信任,
# 其它 /pub 页面维持 _PUBLISH_CSP 沙箱不动——不要往这里加不可信内容。
_APP_PUBLISH_PATHS = {"food-log.html", "workshop-checkin-20260802.html"}
# 目录级白名单(相对于 PUBLISHED_DIR 的目录前缀):该目录下所有文件都走宽松 CSP。
# 用途:多文件小站点(如 ai-radar)的 index.html 需 fetch 同目录 data.json,sandbox 的
# opaque origin 会让相对路径 fetch 变成跨域被拦;这些站点是我们自己的可信内容,不是用
# 户上传的,可以安全解除 sandbox。
_APP_PUBLISH_DIRS = {"ai-radar"}
_APP_PUBLISH_CSP = (
    _CSP.replace(
        "connect-src 'self'",
        "connect-src 'self' https://api.moonshot.cn https://api.moonshot.ai",
    ).replace("frame-ancestors 'none'", "frame-ancestors 'self'")
)


def _same_origin(origin: str, host: str) -> bool:
    """Origin 的 host:port 是否与请求的 Host 一致(同源)。用于挡跨站写 / DNS rebinding。"""
    from urllib.parse import urlsplit

    return bool(host) and urlsplit(origin).netloc.lower() == host.strip().lower()


@web.middleware
async def _security_mw(request: web.Request, handler):
    """① 状态变更请求带跨源 Origin → 拒绝(挡 DNS rebinding / 跨站 POST);
    ② 给非流式响应补 CSP / nosniff / DENY 等安全头。"""
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        origin = request.headers.get("Origin")
        if origin and not _same_origin(origin, request.headers.get("Host", "")):
            return web.json_response({"error": "cross-origin forbidden"}, status=403)
    resp = await handler(request)
    # SSE 等已 prepare 的流式响应不能再改头,跳过
    if not getattr(resp, "prepared", False):
        resp.headers.setdefault("Content-Security-Policy", _CSP)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


def _new_native_chat(key: str) -> bool:
    # 网页草稿先查 /models 后才绑定 Agent。任务、语音、已有历史不继承原生默认值。
    return bool(config.WEB_NATIVE_DEFAULT and key.startswith("session:")
                and not agy_trial.chat_session(key) and codex_native.accepts_session(key)
                and not session_store.latest_turn_id(key) and not session_store.engine_context(key)
                and session_store.get_chat_engine(key) == free_engine.SDK)


def _initial_native_model(choices) -> str:
    wanted = config.WEB_NATIVE_DEFAULT
    for model, _, group in choices:
        if group not in ("codex-native", "agy-native"):
            continue
        if (group == "codex-native" and model == wanted) or (wanted == "agy" and engine_replay.is_gemini(model)):
            return model
    return ""


def _retry_model(key: str) -> str:
    from ...cron.scheduler import model_for_session

    job_model = model_for_session(key)
    selected = session_store.get_chosen_model(key) if job_model is None else job_model
    return selected or settings_store.get_web_default_model() or config.MODEL


def _can_regenerate(key: str, turn_id: int | None) -> bool:
    chosen = session_store.get_chosen_model(key)
    return (turn_id is not None and not agy_trial.is_trial_model(chosen)
            and not codex_native.is_native_model(chosen)
            and turn_id > session_store.engine_context(key).get("cutoff", 0))


class _WebSink(Sink):
    """把一轮事件流以 SSE 增量推给浏览器(按 conv 打标)。

    发【全文快照】而非增量:每个 thinking/text 事件都带当前累积的完整内容。
    这样断线补发时任何一帧都能把画面修正确,丢几帧也不会缺字。

    正文按【段】发:顶层工具一启动就切新段(seg 自增),text 帧带 seg 序号和
    该段的全文快照。前端按段建独立文字块,与工具卡按到达顺序交错排列 ——
    这才是 Claude Code 那种"说一句、跑个工具、接着说"的画面。
    """

    def __init__(self, adapter: "WebAdapter", conv: str):
        super().__init__()
        self.a = adapter
        self.conv = conv
        self._seg = 0  # 当前文字段序号
        self._text = ""  # 当前段累积正文,每次发该段全文
        self._sent_text = ""  # 当前段最后一次发出的快照,切段时只补未发送尾字
        self._think = ""  # 累积思考
        # SSE 限流:150ms 内 text/thinking 合并为一次发出,大幅减少跨境小包数
        self._last_think_ts = 0.0
        self._last_text_ts: dict[int, float] = {}
        self.a._emit({"conv": conv, "type": "start"})

    async def restore_goal(self, turn_id: int, draft: str, blocks: list) -> None:
        """进程重启后，用原回复已经存下的时间线重建现有 SSE 流。"""
        for block in blocks:
            kind = block.get('type')
            if kind == 'text':
                await self.text(block.get('text', ''))
            elif kind == 'tool':
                name, tool_id = block.get('name', ''), block.get('id', '')
                await self.tool_started(name, tool_id)
                await self.tool_input(name, tool_id, block.get('input') or {})
                await self.tool_finished(name, block.get('ok', True), block.get('preview', ''), tool_id,
                                         block.get('detail', ''), evidence=block.get('evidence'))
            elif kind == 'checklist':
                await self.checklist(block.get('items', []))
            elif kind == 'compact':
                await self.compacted(block.get('trigger', ''))
        if draft and not any(block.get('type') == 'text' for block in blocks):
            await self.text(draft)
        self._flush_text()
        key = config.resolve_session_key('web', self.conv)
        turns = session_store.load_history(key, limit=1, before_id=turn_id + 1)
        if not turns or turns[0]['id'] != turn_id:
            return
        _sign_history_videos(turns)
        turn = turns[0]
        media = {'images': turn.get('ai_images'), 'videos': turn.get('ai_videos'),
                 'html_previews': turn.get('html_previews'), 'artifacts': turn.get('artifacts')}
        if any(media.values()):
            self.a._emit({'conv': self.conv, 'type': 'message', 'mid_turn': True, **media})

    async def turn_saved(self) -> None:
        self.a._emit({"conv": self.conv, "type": "sidebar_refresh"})

    async def thinking(self, text: str) -> None:
        self._think += text
        now = time.time()
        if now - self._last_think_ts < 0.15:
            return
        self._last_think_ts = now
        self.a._emit({"conv": self.conv, "type": "thinking", "text": self._think})

    async def text(self, text: str) -> None:
        self._text += text
        now = time.time()
        last = self._last_text_ts.get(self._seg, 0.0)
        if now - last < 0.15:
            return
        self._last_text_ts[self._seg] = now
        self._sent_text = self._text
        self.a._emit(
            {"conv": self.conv, "type": "text", "seg": self._seg, "text": self._text}
        )

    def _flush_text(self) -> None:
        # 切段前补齐限流期间攒下的尾字，否则工具前一句会在实时画面里缺字。
        if self._text and self._text != self._sent_text:
            self._sent_text = self._text
            self.a._emit({"conv": self.conv, "type": "text", "seg": self._seg, "text": self._text})

    async def tool_started(
        self, name: str, tool_id: str = "", parent_id: str | None = None
    ) -> None:
        # 顶层工具启动且当前段已有文字 → 切段,之后的正文进新文字块(交错排布)
        if not parent_id and self._text:
            self._flush_text()
            self._seg += 1
            self._text = ""
            self._sent_text = ""
        # parent 非空 = 子代理(Task)内部的工具,前端嵌进对应 Task 卡片
        self.a._emit(
            {
                "conv": self.conv,
                "type": "tool_start",
                "name": name,
                "tool_id": tool_id,
                "parent": parent_id or "",
            }
        )

    async def tool_input(
        self,
        name: str,
        tool_id: str,
        tool_input: dict,
        parent_id: str | None = None,
    ) -> None:
        # 把工具入参推给前端 → 渲染 diff / todo 清单 / 计划卡 / 命令预览
        self.a._emit(
            {
                "conv": self.conv,
                "type": "tool_input",
                "name": name,
                "tool_id": tool_id,
                "input": tool_input,
                "parent": parent_id or "",
            }
        )

    async def tool_finished(
        self,
        name: str,
        ok: bool,
        preview: str,
        tool_id: str = "",
        detail: str = "",
        parent_id: str | None = None,
        evidence: str | None = None,
    ) -> None:
        self.a._emit(
            {
                "conv": self.conv,
                "type": "tool_end",
                **({"evidence": evidence} if evidence is not None else {}),
                "name": name,
                "tool_id": tool_id,
                "ok": ok,
                "preview": preview,
                "detail": detail,
                "parent": parent_id or "",
            }
        )

    async def checklist(self, items: list[dict]) -> None:
        self.a._emit({"conv": self.conv, "type": "checklist", "items": items})

    async def compacted(self, trigger: str = "") -> None:
        # CLI 自动压缩了上下文:压缩点之后正文进新段(旧段已定格),前端插系统条
        if self._text:
            self._flush_text()
            self._seg += 1
            self._text = ""
            self._sent_text = ""
        self.a._emit({"conv": self.conv, "type": "compact", "trigger": trigger})

    async def upstream_retry(
        self,
        status: int = 0,
        attempt: int = 0,
        max_retries: int = 0,
        delay_ms: int = 0,
        reason: str = "",
    ) -> None:
        # 上游报错、CLI 自己在退避重试。这段最长能安静地占几分钟(10 次重试 + 逐步
        # 拉长的退避),以前完全不透传,前端一直只显示「思考中」,看着就是卡死。
        # 推个瞬时状态:前端把状态行换成「上游 503 · 重试 3/10 · 18s 后重试」,
        # 有正文/工具事件进来时自动清掉(见 stream.js 的 clearUpstreamRetry)。
        # 不落 timeline:重试是给"正盯着看"的人看的,历史回看不该留一堆重试痕迹。
        self.a._emit(
            {
                "conv": self.conv,
                "type": "upstream_retry",
                "status": status,
                "attempt": attempt,
                "max_retries": max_retries,
                "delay_ms": delay_ms,
                "reason": reason,
            }
        )

    async def cancelled(self) -> None:
        # 用户手动取消:清理「进行中」快照,避免刷新页面后重放旧内容。
        self.a._live.pop(self.conv, None)
        self.a._emit({"conv": self.conv, "type": "cancelled"})

    async def context_usage(self) -> None:
        key = config.resolve_session_key("web", self.conv)
        self.a._emit({**session_store.session_summary(key), "conv": self.conv, "type": "usage"})

    async def done(self, reply: AgentReply, turn_id: int | None = None) -> None:
        # 先让侧栏收起工作提示，不让它排在最后几帧全文之后；气泡仍由 done 收尾。
        self.a._emit({"conv": self.conv, "type": "reply_finished"})
        # 发 done 前先输出最终全文快照,补全限流可能漏掉的尾巴,确保重连缓冲里有完整版
        if self._think:
            self.a._emit({"conv": self.conv, "type": "thinking", "text": self._think, "reply_finished": True})
        if self._text:
            self.a._emit({"conv": self.conv, "type": "text", "seg": self._seg, "text": self._text, "reply_finished": True})
        # converse() 已在此之前写好 token 计量,读回最新明细推给前端(实时刷新顶栏)
        key = config.resolve_session_key("web", self.conv)
        meta = session_store.session_summary(key)
        artifacts, previews = session_store.turn_file_cards(key, turn_id)
        self.a._emit(
            {
                "conv": self.conv,
                "type": "done",
                "text": reply.text or ("⚠️ 出了点问题,请重试" if reply.is_error else "(空回复)"),
                "is_error": reply.is_error,
                "error": reply.error or "",
                "api_error_status": reply.api_error_status,
                # 侧栏状态条按实际供应商显示,不能再一律写「Claude」
                "error_upstream": upstream_label(
                    meta.get("chosen_model") or reply.model
                ),
                # 这轮落库的 turn id:前端刚说完就能就地挂"复制/重新生成"按钮,
                # 不用等下次打开会话才从 /history 里补——见 _handle_turn_regenerate。
                "turn_id": turn_id,
                "can_regenerate": (_can_regenerate(key, turn_id) and bool(
                    session_store.retry_text(key, turn_id, _retry_model(key)))),
                "html_previews": previews,
                "artifacts": artifacts,
                "ctx_tokens": meta.get("ctx_tokens", 0),
                "total_tokens": meta.get("total_tokens", 0),
                "ctx_window": meta.get("ctx_window", 0),
                "ctx_cli_window": meta.get("ctx_cli_window", 0),
                "ctx_compact_threshold": meta.get("ctx_compact_threshold", 0),
                "last_in": meta.get("last_in", 0),
                "last_cache": meta.get("last_cache", 0),
                "last_out": meta.get("last_out", 0),
                "model": meta.get("model", ""),
                "chosen_model": meta.get("chosen_model", ""),
                "engine_segment": meta.get("engine_segment"),
                "cache_read_total": meta.get("cache_read_total", 0),
                "input_fresh_total": meta.get("input_fresh_total", 0),
            }
        )


def _conv_id_for_key(key: str) -> str:
    """session_key → 前端认的 conv id(前端只认 conv,不认完整 session_key)。

    规则统一收口在这一处:主会话(config.SESSION_KEY,与 TG/CLI 共享)固定叫
    "main";web: 前缀剥掉前缀;其余(后台任务 task:xxx 等非项目 key)原样用完整
    key——resolve_session_key 的透传分支要吃完整字符串。这条规则以前在
    _handle_conversations/_handle_conv_search/_handle_voice_sidebar 三处分别
    手写,新增一种前缀时容易漏改一处(2026-07-29 复盘)。
    """
    if key == config.SESSION_KEY:
        return "main"
    return config.conversation_id_for_key(key)


def _session_metadata(row: dict) -> dict:
    from ...core import tasks
    from ...memory import agents

    key = row["key"]
    binding = session_store.session_binding(key)
    if not binding and not key.startswith("session:"):
        owner_id = row["agent_id"] if "agent_id" in row else agents.legacy_owner_id(key)
        binding = {"agent_id": owner_id or "general",
                   "project_hash": config.project_hash_from_key(key)}
    if (aid := binding.get("agent_id")) and (phash := binding.get("project_hash")):
        if current := agents.migrated_project_hash(aid, phash):
            binding["project_hash"] = current
    task = tasks.task_for_session(key)
    row["title"] = session_store.get_title(key) or (
        task["title"] if task else row.get("title") or "新对话"
    )
    from ...memory import chats

    row.update(binding)
    row["conversation_mode"] = chats.mode(key)
    row.setdefault("agent_id", None)
    row.setdefault("project_hash", None)
    row.update(conv=_conv_id_for_key(key), conversation_id=_conv_id_for_key(key),
               task_id=task["id"] if task else None, job_id=task.get("job_id") if task else None,
               relation=task.get("relation", "independent") if task else "independent",
               parent_session_key=task.get("source_session_key") if task and task.get("relation") == "child" else None)
    return row


def _search_session_rows(query: str) -> list[dict]:
    from ...core import tasks

    rows = {row["key"]: row for row in session_store.search_sessions(query, limit=50)}
    for key in tasks.legacy_title_matches(query):
        row = next((row for row in session_store.list_sessions(key) if row["key"] == key), None)
        if row is not None:
            rows[key] = {**row, "title": tasks.conversation_title(key), "match": "title", "snippet": ""}
    return sorted(rows.values(), key=lambda row: (
        row.get("match") != "title", -float(row.get("last_ts") or 0),
    ))[:50]


def _bind_browser_session(key: str, ownership: dict | None, *, bind: bool = True) -> dict | None:
    """验证新浏览器会话的归属；仅校验时返回已核实的 Agent，不写库。"""
    from ...memory import agents

    if not key.startswith("session:") or session_store.session_binding(key):
        return  # 已绑定的会话不采纳浏览器传来的归属。
    try:
        uuid.UUID(key.removeprefix("session:"))
    except ValueError:
        raise ValueError("无效的会话 ID") from None
    if ownership is None:
        raise ValueError("新会话必须显式指定 Agent")
    aid, phash = ownership.get("agent_id"), ownership.get("project_hash")
    if not isinstance(aid, str) or (phash is not None and not isinstance(phash, str)):
        raise ValueError("无效的会话归属")
    owner = agents.get(aid)
    if owner is None:
        raise ValueError("项目与 Agent 不匹配")
    current_hash = owner.get("project_hash") or None
    if current_hash != phash and (not phash or agents.is_current_project(agents._read_meta(aid), phash)):
        raise ValueError("项目与 Agent 不匹配")
    phash = current_hash
    if phash and not session_store.path_for_hash(phash):
        raise ValueError("项目不存在")
    if bind:
        session_store.bind_session(key, agent_id=aid, project_hash=phash)
    return owner


def _rows_with_conv(prefix: str, *, archived: bool | None = None,
                    include_empty: bool = True) -> list[dict]:
    """session_store.list_sessions(prefix) 的结果统一装上 conv 字段。

    普通会话/语音任务两个侧栏分组都从这里取数据——它们和 pending_review/
    last_error/archived 这套"完成态信号"字段全部来自同一个 list_sessions()
    调用,以后这套信号加新字段会自动对两个分组同时生效,不会有第三处忘了接
    (cron-task 分组数据源是 scheduler.load_jobs() 而非 list_sessions() 直接
    返回的行,结构不同,不套用本函数,但仍可用 list_sessions() 查同一份字段,
    见 _handle_cron_sidebar 的 _pending_map 用法)。

    archived 透传给 list_sessions:None 取全部,True/False 只取归档/未归档。
    """
    rows = session_store.list_sessions(prefix, archived=archived, include_empty=include_empty)
    for r in rows:
        _session_metadata(r)
    return rows


def _pending_map(prefix: str) -> dict[str, bool]:
    """非会话列表的数据源只读未读元数据，不聚合全部历史或解析 Agent。"""
    return session_store.pending_reviews(prefix)


def _compressed_json(data: dict | list) -> web.Response:
    """首屏/侧边栏的大 JSON 协商压缩，避免跨隧道传输拖慢刷新。

    中文按原文输出:默认 ensure_ascii 会把每个汉字转成 6 字节的 \\uXXXX(原文 3 字节),
    实测 /tasks 因此从 ~100KB 胀到 510KB。
    """
    resp = web.json_response(data, dumps=functools.partial(json.dumps, ensure_ascii=False))
    resp.enable_compression()
    return resp


def _video_url(name: str) -> str:
    """视频取流 URL + 限时票据(见 web_auth.sign_media_ticket)。

    <video src> 带不了 X-Auth-Token,所以视频这一类必须让浏览器能直接拉——票据只对
    这一个文件名有效且会过期,不是把全局口令搬进 query。
    """
    return f"/video?name={name}{sign_media_ticket('video', name)}"


def _video_preview_url(name: str) -> str | None:
    """低码率预览版的 URL;【只在预览版已经生成好时】才给,否则 None(前端就播原片)。

    不能"先给 preview URL、没好就回原片顶上":播放器对同一个 URL 会发多次 Range 请求,
    中途预览版转好了,后面的片段就换成另一个文件,播到一半直接卡死。
    """
    if session_store.video_preview_path(name) is None:
        return None
    return f"/video?name={name}&preview=1{sign_media_ticket('video', name)}"


def _tag_cron_turns(turns: list[dict]) -> None:
    """Agent 主会话里定时任务写进来的「⏰ 任务名」轮,就地补 cron_job=任务 id,
    前端把那颗胶囊做成可点、跳到该任务的会话看完整过程。"""
    from ...memory import agents

    sys_ids = [t["id"] for t in turns if str(t.get("user") or "").startswith(agents.SYS_MARKER)]
    if not sys_ids:
        return
    try:
        jobs = agents.job_ids_for_turns(sys_ids)
    except Exception as exc:  # noqa: BLE001 —— 查不到只是胶囊不能点,不影响看历史
        print(f"[web] 查定时任务轮归属失败:{exc}", flush=True)
        return
    for t in turns:
        hit = jobs.get(t["id"])
        # 文字对得上才认:防删轮后 id 复用,把别的系统胶囊错标成可点
        if hit and t.get("user") == f"{agents.SYS_MARKER} ⏰ {hit[1]}":
            t["cron_job"] = hit[0]


def _sign_history_videos(turns: list[dict]) -> list[str]:
    """把 load_history 里的裸 /video?name= 就地换成带票据的 URL(用户/AI 两侧都要),
    预览版已就绪的顺带附上 preview_url。返回还缺预览版、值得去转的文件名。"""
    pending: list[str] = []
    for t in turns:
        for field in ("videos", "ai_videos"):
            for item in t.get(field) or []:
                name = str(item.get("url", "")).removeprefix("/video?name=")
                if name:
                    item["url"] = _video_url(name)
                    if pv := _video_preview_url(name):
                        item["preview_url"] = pv
                    elif session_store.video_needs_preview(name):
                        pending.append(name)
    return pending


def _document_ref(value: object) -> str | None:
    """规范化一条候选路径/URL；不是文档或只有代码后缀时返回 None。"""
    if not isinstance(value, str):
        return None
    value = value.strip().rstrip(_SESSION_DOC_TRAILING)
    if not value:
        return None
    # URL 查询参数/锚点不属于文件名；本地路径中的 # 也无需作为预览目标的一部分。
    filename = value.split("?", 1)[0].split("#", 1)[0]
    if Path(filename).suffix.lower() not in _SESSION_DOC_EXTENSIONS:
        return None
    return value


def _session_documents(turns: list[dict]) -> list[dict]:
    """从创建或编辑工具事件提取实际文档，忽略聊天中仅提及的路径。"""
    found: dict[str, dict] = {}
    tool_actions = {
        "Write": "创建",
        "Edit": "编辑",
        "MultiEdit": "编辑",
        "NotebookEdit": "编辑",
    }

    for turn in turns:
        ts = turn.get("ts") or 0
        for event in turn.get("events") or []:
            if not isinstance(event, dict):
                continue
            action = tool_actions.get(event.get("name")) if event.get("type") == "tool" else None
            if not action:
                continue
            inp = event.get("input") or {}
            for value in (inp.get("file_path"), inp.get("notebook_path")):
                path = _document_ref(value)
                if path is None:
                    continue
                row = found.get(path)
                if row is None:
                    name = Path(path.split("?", 1)[0].split("#", 1)[0]).name or path
                    row = found[path] = {"path": path, "name": name, "actions": [], "last_ts": ts or 0}
                if action not in row["actions"]:
                    row["actions"].append(action)
                    row["actions"].sort(key=lambda item: ("创建", "编辑").index(item))
                row["last_ts"] = max(row["last_ts"], ts or 0)

    return sorted(found.values(), key=lambda row: (-row["last_ts"], row["path"].lower()))


def _authed(fn):
    """handler 装饰器:先过鉴权闸(_guard),未授权直接 401,handler 本体不再写这两行。"""
    @functools.wraps(fn)
    async def wrapper(self, request):
        if (g := self._guard(request)) is not None:
            return g
        return await fn(self, request)
    return wrapper


def _sidebar_read(fn):
    """慢磁盘和历史归属解析不得堵住 SSE；同一请求只扫描一次 Agent。"""
    @functools.wraps(fn)
    async def wrapper(self, request):
        from ...core import tasks
        from ...memory import _db, agents

        # 共享连接的首次建表仍串行，避免多个侧栏同时启动时竞相迁移。
        session_store._conn()
        tasks._conn()

        def read():
            with _db.read_connection(), tasks.read_connection(), agents.read_snapshot():
                return fn(self, request)

        return await asyncio.to_thread(read)
    return wrapper


def _json_body(fn):
    """handler 装饰器:解析 POST JSON,坏 body 直接 400;好 body 注入为第三个位置参数。"""
    @functools.wraps(fn)
    async def wrapper(self, request):
        body, err = await self._read_json(request)
        if err is not None:
            return err
        return await fn(self, request, body)
    return wrapper


class SessionClosingError(RuntimeError):
    pass


class ModelChangedError(RuntimeError):
    pass


class UploadExpiredError(RuntimeError):
    pass


def _upload_expired_response() -> web.Response:
    return web.json_response({"code": "upload_expired", "error": "附件上传已失效，请重新上传后再发送"}, status=400)


class WebAdapter:
    platform = "web"

    def __init__(self) -> None:
        self._inbox: asyncio.Queue[Incoming] = asyncio.Queue()
        self._queued_sessions: Counter[str] = Counter()
        self._outbox = WebOutbox(config.DATA_DIR / "web_outbox.sqlite3")
        self._outbox_recovered = False
        self._outbox_stopping: set[str] = set()
        self.outbox_dispatch_busy: Callable[[str], bool] = lambda _: False
        self._closing_sessions: dict[str, asyncio.Event] = {}
        # 每个浏览器 SSE 连接一个队列,元素是 (事件编号, JSON 串)
        self._clients: set[asyncio.Queue[tuple[int, str]]] = set()
        self._seq = 0  # 全局单调递增的事件编号
        self._buffer: deque[tuple[int, str]] = deque(maxlen=2000)  # 断线补发用的环形缓冲
        self._video_preview_tasks: set[asyncio.Task] = set()  # 后台转预览版的任务(持强引用防回收)
        # 每会话「进行中那一轮」的活状态快照:conv -> {started, phase, frames:[(seq,payload)]}。
        # 刷新/首连时据此「状态先行、内容随后」地恢复——先秒推一条状态帧让用户知道
        # 「这轮还在跑、到哪一步」(避免空窗误发),再慢慢补回思考/正文/工具帧。
        self._live: dict[str, dict] = {}
        # 音频附件"先转写、后发送"两步走的中间态:选完文件立刻上传转写(见
        # _handle_upload_audio),/send 时只带 id 引用,不用把音频原始字节再走一遍
        # JSON+base64 塞进 /send 请求体(100MB 音频那样编码一遍代价太大)。
        # id -> (bytes, filename, media_type, transcript, 存入时刻);
        # 每次新增顺手清一遍超过 1 小时没被 /send 消费掉的(用户选了没发/半路放弃)。
        self._pending_audio: dict[str, tuple[bytes, str, str, str, float]] = {}
        self._private_audio_lock = asyncio.Lock()
        # 通用文件附件同样只在「选择 → 发送」之间短暂保留；类型不做白名单。
        # id -> (bytes, filename, media_type, 存入时刻)
        self._pending_files: dict[str, tuple[bytes, str, str, float]] = {}
        # 视频同理:体积最大,更不能走 /send 的 JSON+base64,只在「选择 → 发送」之间暂存。
        # id -> (bytes, filename, media_type, 存入时刻)
        self._pending_videos: dict[str, tuple[bytes, str, str, float]] = {}
        # 回执只留小对象，不保留图片正文；重试必须在同会话内复用同一请求 ID。
        self._send_receipts: dict[tuple[str, str], tuple] = {}
        self._send_pending: dict[tuple[str, str], tuple[str, asyncio.Task]] = {}
        self._runner: web.AppRunner | None = None
        self._cancel_callback: Callable[[str], bool] | None = None
        self.voice_turn_lock = None
        self._cancel_and_wait_callback: Callable[[str], Awaitable[tuple[bool, bool]]] | None = None
        self._model_switch_callback: Callable[[str, str], None] | None = None
        # 进程本次启动的标识:重启后这个值必变。前端拿它跟上次记住的值比对——
        # 一旦不一样就说明断线期间进程重启过,上面的环形缓冲/_live 全被清空了,
        # 断线补发这条路救不回来,前端得主动整体核对一次(侧栏 + 当前会话历史)。
        self._boot_id = f"{int(time.time() * 1000)}-{os.getpid()}"
        # 注册后台任务桥接:task: 状态变化经主 SSE 推给前端,让侧栏小红点闪烁。
        # 懒加载避免非语音场景循环依赖;bridge 本身只要 _emit,不依赖 voice 包的其他模块。
        from ...core import task_events
        task_events.register_main_event_bridge(self._emit)
        task_events.register_stream_sink_factory(
            lambda key: _WebSink(self, _conv_id_for_key(key))
        )

    def set_cancel_callback(self, cb: Callable[[str], bool]) -> None:
        self._cancel_callback = cb

    def set_cancel_and_wait_callback(
        self, cb: Callable[[str], Awaitable[tuple[bool, bool]]]
    ) -> None:
        """注册删除会话专用的取消回调：取消后必须等 Agent 真的收尾。"""
        self._cancel_and_wait_callback = cb

    def set_model_switch_callback(self, cb: Callable[[str, str], None]) -> None:
        """注册模型切换回调:UI 切模型时同步更新 GatewayRunner 的内存缓存。"""
        self._model_switch_callback = cb

    # ── 认证 ────────────────────────────────────────────────────────────
    # 规则实现收在 gateway/web_auth.py(与 task_routes 共用);这里只留两个薄委托,
    # 保住既有调用面(_authed 装饰器走 _guard;SSE 走 _ok_token 要纯文本 401)。
    def _ok_token(self, request: web.Request) -> bool:
        return check_web_auth(request) is None

    def _guard(self, request: web.Request) -> web.Response | None:
        return check_web_auth(request)

    async def _handle_healthz(self, request: web.Request) -> web.Response:
        """本机存活探针：不经过鉴权，且不泄露配置或会话数据。"""
        from ...tools import selfops

        return web.json_response(
            {
                "ok": True,
                "boot_id": self._boot_id,
                "pid": os.getpid(),
                "revision": selfops.running_revision(),
            }
        )

    @staticmethod
    async def _read_json(request: web.Request) -> tuple[dict, web.Response | None]:
        """解析 POST body 成 dict;跟 _guard 同一个用法 —— 非 None 就直接 return。

        以前这四行 try/except 在本文件里原样重复了近 20 次,收口成这一个 helper。
        """
        try:
            return await request.json(), None
        except (json.JSONDecodeError, ValueError):
            return {}, web.json_response({"error": "bad json"}, status=400)

    # ── SSE 广播 ─────────────────────────────────────────────────────────
    def _emit(self, payload: dict) -> None:
        """给事件编号，发给在线浏览器并记录回放快照。

        编号(id)让前端能去重、让重连时按 Last-Event-ID 补发漏掉的事件——
        这就是 web 版的"中间仓库",丢一帧断一线都能补回来。
        """
        self._seq += 1
        seq = self._seq
        payload = {**payload, "id": seq}
        data = json.dumps(payload, ensure_ascii=False)
        self._buffer.append((seq, data))
        self._track_live(payload, seq)  # 维护「进行中那一轮」快照,供刷新恢复
        for q in list(self._clients):
            # 拥塞时先舍弃可选提示，给随后原有的 thinking、text、done 留出位置。
            if payload.get("type") == "reply_finished" and q.maxsize and q.maxsize - q.qsize() < 4:
                continue
            try:
                q.put_nowait((seq, data))
            except asyncio.QueueFull:
                pass

    def _track_live(self, payload: dict, seq: int) -> None:
        """把每帧折进 conv 的「进行中回合」快照;start 开一轮,done/message 收一轮。

        text/thinking 是全文快照,同类型只留最新一帧(防长回复撑爆);工具帧按序累积。
        这样首连时只需重放这一小撮帧,就能把画面恢复到当前进度,而非翻遍全局缓冲。
        """
        conv = payload.get("conv")
        if not conv:
            return
        t = payload.get("type")
        if t == "start":
            self._live[conv] = {
                "started": time.time(), "phase": "思考中", "frames": [(seq, payload)]
            }
            return
        # send_image 工具中途发的图(mid_turn=True):这一轮还没结束,只按普通帧追加,
        # 不能当"message"收轮——否则重连的客户端拿不到这条之后还会继续的正文/工具帧。
        if t == 'message' and payload.get('preserve_reply'):
            return  # 独立的命令回执不改变当前模型轮次的回放状态。
        if t == "message" and payload.get("mid_turn"):
            st = self._live.get(conv)
            if st is not None:
                st["frames"].append((seq, payload))
            return
        if t in ("done", "message", "cancelled"):
            self._live.pop(conv, None)  # 一轮结束(choice 是审批暂停,不收轮)
            return
        st = self._live.get(conv)
        if st is None:
            return  # 没有进行中的回合,零散帧忽略
        if t in ("thinking", "text"):
            st["phase"] = "回复中" if t == "text" else "思考中"
            # text 是分段全文快照:同段只留最新一帧(不同段各留各的,保住交错顺序);
            # thinking 全局只留最新一帧。
            seg = payload.get("seg")
            st["frames"] = [
                (s, p) for s, p in st["frames"]
                if p.get("type") != t or (t == "text" and p.get("seg") != seg)
            ]
            st["frames"].append((seq, payload))
        elif t in ("tool_start", "tool_input", "tool_end"):
            st["phase"] = f"执行 {payload.get('name') or '工具'}"
            st["frames"].append((seq, payload))
        elif t == "checklist":
            st["frames"] = [(s, p) for s, p in st["frames"] if p.get("type") != "checklist"]
            st["frames"].append((seq, payload))
        elif t == "compact":  # 压缩标记按序保留,刷新重放时系统条不丢
            st["frames"].append((seq, payload))
        elif t == "upstream_retry":  # 上游重试状态:整页刷新/断线重连回来也能看到「为什么没动静」
            st["frames"].append((seq, payload))

    # ── Web Push 系统通知 ────────────────────────────────────────────────
    def _push_notify(
        self,
        *,
        title: str,
        body: str,
        conv: str,
        kind: str,
        enabled: bool,
        url: str | None = None,
        extra: dict | None = None,
    ) -> None:
        """按场景发一条系统推送(非阻塞:丢进后台任务,绝不拖慢 SSE)。

        enabled 来自 config 里各场景开关;未配 VAPID 或没订阅设备则静默跳过。
        """
        if not enabled or not PUSH.is_configured():
            return
        try:
            asyncio.get_event_loop().create_task(
                PUSH.notify(title, body, conv=conv, kind=kind, url=url, extra=extra)
            )
        except RuntimeError:
            pass  # 没有运行中的事件循环(理论上不会走到),放弃这条通知

    def sync_external_result(self, session_key: str) -> None:
        """回执是历史增量，不是当前回复的终态事件。"""
        session_store.set_pending_review(session_key, True)
        self._emit({"conv": _conv_id_for_key(session_key), "type": "sync", "history_changed": True})

    # ── Adapter 协议 ─────────────────────────────────────────────────────
    def send_parallel_reply(self, chat_id: int | str, text: str) -> None:
        self._emit({'conv': str(chat_id), 'type': 'message', 'text': text, 'preserve_reply': True})

    async def send(self, chat_id: int | str, text: str, *, notify: bool = True) -> None:
        """主动消息可推送；执行结果副本只展示，完成通知由统一入口负责。"""
        from ...core import tasks

        conv = str(chat_id)
        key = config.resolve_session_key('web', conv)
        if conv in self._live and (tasks.active_inline_goal(key) or tasks.paused_inline_goal(key)):
            self.send_parallel_reply(conv, text)
        else:
            self._emit({'conv': conv, 'type': 'message', 'text': text})
        # 主动消息可以和当前目标并存，但不能替目标收尾。
        session_store.set_pending_review(key, True)
        if not notify:
            return
        # 工具可把消息发到另一个 Web 会话；发送了正文不代表要绕过来源任务的静音。
        from ...cron.scheduler import phone_reminders_allowed
        from ...tools.danger import current_session_key

        if not phone_reminders_allowed(current_session_key()):
            return
        # 主动消息与工具报错共用这条出口，执行完成不再走这里。
        is_err = text.lstrip().startswith("⚠️")
        self._push_notify(
            title="⚠️ 出错了" if is_err else config.PERSONA_NAME,
            body=text,
            conv=str(chat_id),
            kind="error" if is_err else "proactive",
            enabled=config.PUSH_ON_ERROR if is_err else config.PUSH_ON_PROACTIVE,
        )

    async def send_file(self, chat_id: object, session_key: str, turn_id: int,
                        filename: str, title: str, content: bytes) -> None:
        from ...tools.danger import redact_secrets

        if session_key != config.resolve_session_key("web", str(chat_id)):
            raise ValueError("会话路由不匹配。")
        if redact_secrets(filename + title) != filename + title:
            raise ValueError("文件保护：文件名或标题含疑似密钥。")
        entry = session_store.append_artifact(session_key, turn_id, filename, title, content)
        self._emit({"conv": str(chat_id), "type": "message", "text": "",
                    "artifacts": [entry], "html_previews": session_store.turn_html_previews(session_key, turn_id),
                    "turn_id": turn_id, "mid_turn": True})
        session_store.set_pending_review(session_key, True)

    @_authed
    async def _handle_artifact_download(self, request: web.Request) -> web.Response:
        from urllib.parse import quote

        conv = request.query.get("conv", "")
        artifact_id = request.match_info.get("artifact_id", "")
        if not conv or not re.fullmatch(r"[A-Za-z0-9_-]{43}", artifact_id):
            raise web.HTTPNotFound()
        key = config.resolve_session_key("web", conv)
        row = session_store.artifact_content(key, artifact_id) if request.method != "HEAD" else None
        if row is None:
            state = session_store.artifact_availability(key, artifact_id)
            if state == "expired":
                return web.json_response({"error": "附件已过期，请返回聊天查看恢复选项。"}, status=410,
                                         headers={"Cache-Control": "private, no-store"})
            if state == "available" and request.method == "HEAD":
                return web.Response(headers={"Cache-Control": "private, no-store"})
            raise web.HTTPNotFound(text="附件不存在或不属于当前会话。")
        filename, content = row
        if request.query.get("format") == "office":
            from ..office_preview import office_response

            return await office_response(filename, content)
        return web.Response(body=content, content_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename=download; filename*=UTF-8''" + quote(filename, safe=""),
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        })

    @_authed
    @_json_body
    async def _handle_artifact_retention(self, request: web.Request, body: dict) -> web.Response:
        artifact_id = request.match_info.get("artifact_id", "")
        if request.content_type != "application/json" or not isinstance(body, dict):
            raise web.HTTPBadRequest()
        conv, action = body.get("conv"), body.get("action")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", artifact_id) or not isinstance(conv, str) or not conv:
            raise web.HTTPNotFound()
        if action not in ("pin", "unpin", "restore"):
            raise web.HTTPBadRequest()
        key = config.resolve_session_key("web", conv)
        try:
            entry = session_store.update_artifact_retention(key, artifact_id, action)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        if entry is None:
            raise web.HTTPNotFound()
        return web.json_response(entry, headers={"Cache-Control": "private, no-store"})

    async def show_html(self, chat_id: object, session_key: str, turn_id: int,
                        source: str, title: str = "", *, filename: str = "preview.html",
                        content: bytes | None = None) -> str | None:
        from ...tools.danger import redact_secrets
        from ...tools.html_preview import MAX_BYTES, snapshot_id

        if session_key != config.resolve_session_key("web", str(chat_id)):
            return "会话路由不匹配，未展示 HTML。"
        metadata = source + title + filename
        if len(source.encode("utf-8")) > MAX_BYTES or redact_secrets(metadata) != metadata:
            return "HTML 过大或含疑似秘密，未展示。"
        data = content if content is not None else source.encode("utf-8")
        entry = {"id": snapshot_id(filename, data),
                 "html": source, "title": title}
        try:
            added = session_store.append_html_preview(session_key, turn_id, entry, filename, content)
        except ValueError as exc:
            return str(exc)
        if not added:
            return "此 HTML 快照已展示，本轮不重复发送。"
        entry = next(item for item in session_store.turn_html_previews(session_key, turn_id)
                     if item["id"] == entry["id"])
        self._emit({"conv": str(chat_id), "type": "message", "text": "",
                    "html_previews": [entry], "turn_id": turn_id, "mid_turn": True})
        session_store.set_pending_review(session_key, True)
        return None

    @staticmethod
    def _media_turn_id(session_key: str) -> int | None:
        from .. import clarify

        ctx = clarify.get_context()
        return ctx.turn_id if ctx and ctx.session_key == session_key else None

    async def send_image(self, chat_id: int | str, src_path: Path, caption: str = "") -> str | None:
        """把本地图片文件复制进 IMAGES_DIR 并作为一条 assistant 气泡推给前端;返回错误信息(None=成功)。

        供 send_image 工具用 —— 模型生图/截图后主动把本地文件发出去,复用 send() 的
        已读标记/推送逻辑,只是多带一份 images 字段。带 mid_turn=True 标记:这是本轮
        回复过程中途发的,不代表整轮结束,前端据此只把图片挂进当前流式气泡,不会当
        "回合已完成"提前收尾(否则本轮后续还要继续输出的正文会被拆成第二个气泡)。
        """
        if not src_path.is_file():
            return f"文件不存在:{src_path}"
        ext = src_path.suffix.lower().lstrip(".")
        if ext not in {"png", "jpg", "jpeg", "gif", "webp"}:
            return f"不支持的图片格式:{ext or '(无后缀)'}"
        config.IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        # "ai_"前缀是 session_store.load_history 从 turns.images 里拆分"AI发的图"
        # 与"用户上传图"的唯一依据(见 memory/images.py 的 AI_IMAGE_PREFIX),不能改名。
        name = f"{session_store.AI_IMAGE_PREFIX}{uuid.uuid4().hex}.{ext}"
        (config.IMAGES_DIR / name).write_bytes(src_path.read_bytes())
        self._emit({
            "conv": str(chat_id), "type": "message", "text": caption,
            "images": [f"/image?name={name}"], "mid_turn": True,
        })
        session_key = config.resolve_session_key("web", str(chat_id))
        # 落库进当前轮次:只推 SSE 不落库的话,断线重连/刷新页面后这张图会永久消失
        # (历史只认 turns.images 这一列),但工具调用卡片仍显示"已发送"造成错觉。
        session_store.append_turn_image(session_key, name, turn_id=self._media_turn_id(session_key))
        session_store.set_pending_review(session_key, True)
        self._push_notify(
            title=config.PERSONA_NAME, body=caption or "[图片]", conv=str(chat_id),
            kind="proactive", enabled=config.PUSH_ON_PROACTIVE,
        )
        return None

    async def send_video(self, chat_id: int | str, src_path: Path, caption: str = "") -> str | None:
        """把本地视频文件复制进 VIDEOS_DIR 并作为一条 assistant 气泡推给前端;返回错误信息(None=成功)。

        跟 send_image 一条路子(mid_turn=True、落库、推送),只是格式白名单换成浏览器
        <video> 真能播的那几种:mkv/avi 之流发出去只是个黑框,不如直接拒了让模型先转码。
        """
        if not src_path.is_file():
            return f"文件不存在:{src_path}"
        ext = src_path.suffix.lower().lstrip(".")
        if ext not in session_store.VIDEO_EXTS:
            return (
                f"不支持的视频格式:{ext or '(无后缀)'};"
                f"浏览器能直接播的是 {'/'.join(sorted(session_store.VIDEO_EXTS))},"
                "其他格式请先用 ffmpeg 转成 mp4(H.264+AAC)再发。"
            )
        size = src_path.stat().st_size
        if size > config.VIDEO_MAX_BYTES:
            return (
                f"视频 {size / 1024 / 1024:.0f}MB,超过 "
                f"{config.VIDEO_MAX_BYTES // 1024 // 1024}MB 上限,请先压缩再发。"
            )
        config.VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
        # "ai_"前缀同图片:load_history 靠它把 AI 发的视频贴回 AI 气泡,不能改名
        name = f"{session_store.AI_VIDEO_PREFIX}{uuid.uuid4().hex}.{ext}"
        (config.VIDEOS_DIR / name).write_bytes(src_path.read_bytes())
        if session_store.video_needs_preview(name):
            self._spawn_video_preview(name)  # 发出去就开始转预览版,用户点播放时多半已经好了
        self._emit({
            "conv": str(chat_id), "type": "message", "text": caption,
            "videos": [{
                "url": _video_url(name),
                "filename": src_path.name,
                "media_type": f"video/{ext}",
            }],
            "mid_turn": True,
        })
        session_key = config.resolve_session_key("web", str(chat_id))
        # 落库进当前轮次:只推 SSE 不落库的话,刷新后这个视频会永久消失(同 send_image)
        session_store.append_turn_video(session_key, {
            "file": name, "filename": src_path.name, "media_type": f"video/{ext}",
        }, turn_id=self._media_turn_id(session_key))
        session_store.set_pending_review(session_key, True)
        self._push_notify(
            title=config.PERSONA_NAME, body=caption or "[视频]", conv=str(chat_id),
            kind="proactive", enabled=config.PUSH_ON_PROACTIVE,
        )
        return None

    def make_sink(self, chat_id: int | str) -> Sink:
        return _WebSink(self, str(chat_id))

    async def present_choice(self, chat_id: int | str, choice: Choice) -> None:
        from ...core import tasks
        from ...memory import chats
        from ...tools.danger import PUBLISH_REASON

        conv = str(chat_id)
        key = config.resolve_session_key("web", conv)
        n = self._notice_for_choice(choice)
        event = {
            "conv": conv,
            "type": "choice",
            "title": tasks.conversation_title(key, fallback=""),
            "chat_mode": chats.mode(key) == "chat",
            "publish_approval": bool(n and n['reason'] == PUBLISH_REASON),
            "clarify_id": choice.clarify_id,
            "prompt": choice.prompt,
            "options": [[cmd, label] for cmd, label in choice.options],
        }
        self._emit(event)
        # 场景②「需要审批/确认」:高优先级,SW 前台也会弹,确保不漏。
        # 对应铃铛里有这条通知时:通知上带「允许一次 / 拒绝」按钮(安卓/电脑),点通知本身打开铃铛
        url, extra = None, None
        if n is not None:
            from .. import notice_actions

            url = "/?notices=1"
            labels = notice_actions.quick_labels(n)
            extra = {"notice": n["id"], "sig": notice_actions.quick_sig(n["id"]),
                     "actions": [{"action": f"q{i}", "title": lab} for i, lab in enumerate(labels)]}
        self._push_notify(
            title="需要你确认",
            body=choice.prompt,
            conv=str(chat_id),
            kind="approval",
            enabled=config.PUSH_ON_APPROVAL,
            url=url,
            extra=extra,
        )

    @staticmethod
    def _notice_for_choice(choice: Choice) -> dict | None:
        """按钮命令是 /clarify <id> <序号>,据 id 找铃铛里对应的通知。"""
        from ...memory import notices

        try:
            if choice.clarify_id:
                return notices.by_clarify(choice.clarify_id)
            parts = choice.options[0][0].split()
            return notices.by_clarify(parts[1]) if parts[0] == "/clarify" else None
        except (IndexError, AttributeError):
            return None
        except Exception:  # noqa: BLE001 —— 查不到就发普通推送
            return None

    def _queue_incoming(self, incoming: Incoming) -> None:
        self._inbox.put_nowait(incoming)
        self._queued_sessions[incoming.session_key] += 1

    def session_closing(self, session_key: str) -> bool:
        return session_key in self._closing_sessions or session_store.is_deleted_web_session(session_key)

    async def wait_session_open(self, session_key: str) -> bool:
        event = self._closing_sessions.get(session_key)
        if event is not None:
            await event.wait()
        return not self.session_closing(session_key)

    def has_queued(self, session_key: str, *, include_outbox: bool = True) -> bool:
        return self._queued_sessions[session_key] > 0 or (include_outbox and self._outbox.has_waiting(session_key))

    def _outbox_changed(self, conv: str, request_id: str = "") -> None:
        self._emit({"type": "outbox_changed", "conv": conv, "accepted_request_id": request_id})

    def _outbox_busy(self, key: str) -> bool:
        from ...core import task_runner
        from .. import clarify

        return (key in self._outbox_stopping or self.has_queued(key, include_outbox=False)
                or self.outbox_dispatch_busy(key) or task_runner.session_busy(key, include_scripts=False)
                or clarify.has_pending(key) or key in clarify._active_sessions)

    async def _pump_outbox(self) -> None:
        for key in self._outbox.ready_keys():
            if session_store.is_deleted_web_session(key):
                self._outbox.discard_session(key)
            elif not self.session_closing(key) and not self._outbox_busy(key):
                await self._deliver_outbox_head(key)

    async def _deliver_outbox_head(self, key: str) -> None:
        if session_store.get_chat_engine(key) == free_engine.FREE and not free_engine.accepts_session(key):
            self._outbox.retire_chat_engine(key)
            self._outbox_changed(_conv_id_for_key(key))
            return
        row = self._outbox.head(key)
        if row is None or not self._outbox.claim(row["id"], linked=True):
            return
        conv = row["conv"]
        try:
            route = json.loads(row["route"])
            if (config.resolve_session_key("web", conv) != key
                    or self._outbox_model(key) != (route["model"], route["segment"])):
                self._outbox.fail(row["id"], "模型、会话或上下文已变化，请取消后重新发送。")
                return
            attachments = self._outbox.attachments(row["id"])
            if sum(map(len, attachments.values())) != len(json.loads(row["names"])):
                self._outbox.fail(row["id"], "有附件原件缺失，未发送。")
                return
            await self._ingest(conv, row["text"], **attachments, client_request_id=row["request_id"],
                               agy_trial_model=route["marker"], codex_session_refs=frozenset(route["codex_refs"]),
                               manual_web=True, outbox=OutboxDelivery(row["id"], row["request_id"],
                                                                     route["model"], route["segment"],
                                                                     recovery_of=row["recovery_of"]))
        except Exception:
            logging.getLogger(__name__).exception("待发送消息未能投递：%s", key)
            self._outbox.fail(row["id"], "投递失败，消息仍保留在队列中。", retryable=True)
        finally:
            self._outbox_changed(conv)

    def start_outbox(self, incoming: Incoming, turn_id: int) -> None:
        delivery = incoming.outbox
        if delivery is None:
            return
        delivery.turn_id = turn_id
        self._outbox.mark_started(delivery.id)
        if incoming.restart_retry:
            print(f"[重启重发] 原轮 {delivery.recovery_of} → 新轮 {turn_id}", flush=True)
        self._emit_user(incoming, "" if incoming.restart_retry else delivery.request_id, turn_id=turn_id)
        self._outbox_changed(str(incoming.chat_id))

    def finish_outbox(self, incoming: Incoming) -> None:
        delivery = incoming.outbox
        if delivery is None:
            return
        if delivery.turn_id:
            self._outbox.finish(delivery.id)
        else:
            self._outbox.fail(delivery.id, delivery.error or "这一轮未能开始，消息已保留。",
                              retryable=not delivery.error)
        self._outbox_changed(str(incoming.chat_id))

    async def receive(self) -> AsyncIterator[Incoming]:
        if not self._outbox_recovered:
            scheduled = self._outbox.recover()
            self._outbox_recovered = True
            if scheduled:
                print(f"[重启重发] 已登记 {scheduled} 条原消息及附件", flush=True)
        await self._start_server()
        while True:
            try:
                incoming = await asyncio.wait_for(self._inbox.get(), timeout=0.35)
            except asyncio.TimeoutError:
                await self._pump_outbox()
                continue
            self._queued_sessions.subtract([incoming.session_key])
            if self._queued_sessions[incoming.session_key] <= 0:
                self._queued_sessions.pop(incoming.session_key, None)
            yield incoming

    # ── HTTP 路由 ────────────────────────────────────────────────────────
    @staticmethod
    def _inject_asset_versions(html_bytes: bytes) -> bytes:
        """把 HTML 里的静态资源引用改写成带内容哈希的 ?v= URL。

        URL 即版本:文件一变哈希就变,配合 _versioned_static 的 immutable 头,
        CF 边缘/浏览器长缓存直接命中;文件没变则 URL 稳定,缓存持续有效。
        文件读不到就原样返回(引用裸路径也能工作,只是回到协商缓存)。
        """
        for name in _VERSIONED_ASSETS:
            try:
                digest = hashlib.md5((_STATIC / name).read_bytes()).hexdigest()[:12]
            except OSError:
                continue
            html_bytes = html_bytes.replace(
                f'"/{name}"'.encode(), f'"/{name}?v={digest}"'.encode()
            )
        return html_bytes

    async def _handle_index(self, request: web.Request) -> web.Response:
        # 每次请求实时读盘:改了 UI 刷新浏览器即可,不用重启 serve。no-cache 的语义是
        # "每次用之前先跟服务器核对",不是"不许缓存"——配合 ETag,内容没变就回 304
        # 空包(2026-07-10:手机杀掉 PWA 重开,254KB 的 index.html 每次全量重传,走
        # 隧道+跨境链路首屏能拖好几秒;改动后没变=304 秒开,变了=照常拿到新页面)。
        try:
            html_bytes = self._inject_asset_versions((_STATIC / "index.html").read_bytes())
        except OSError:
            html_bytes = "<h1>index.html 缺失</h1>".encode("utf-8")
        etag = f'"{hashlib.md5(html_bytes).hexdigest()}"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(
                status=304, headers={"Cache-Control": "no-cache", "ETag": etag}
            )
        resp = web.Response(
            body=html_bytes,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache", "ETag": etag},
        )
        resp.enable_compression()  # 起源端 gzip:250KB 文本压到几十 KB,弱网首屏立省
        return resp

    async def _handle_doc_preview_page(self, request: web.Request) -> web.Response:
        """文档预览的独立窗口页(见 markdown.js 里 dpWinBtn):跟 index.html 一样是静态壳,
        不做服务端鉴权——页面 JS 从 localStorage 读 token 走 /doc/preview 取内容,真正
        的口令校验在那个数据接口上(query 不收 token,见 web_auth.py),这里没有额外攻击面。
        """
        try:
            html_bytes = self._inject_asset_versions((_STATIC / "doc-preview.html").read_bytes())
        except OSError:
            html_bytes = b"<h1>doc-preview.html missing</h1>"
        etag = f'"{hashlib.md5(html_bytes).hexdigest()}"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers={"Cache-Control": "no-cache", "ETag": etag})
        resp = web.Response(
            body=html_bytes, content_type="text/html", charset="utf-8",
            headers={"Cache-Control": "no-cache", "ETag": etag},
        )
        resp.enable_compression()
        return resp

    async def _handle_events(self, request: web.Request) -> web.StreamResponse:
        if not self._ok_token(request):
            return web.Response(status=401, text="unauthorized")
        resp = web.StreamResponse(
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",  # 关代理缓冲,保证流式即时
            }
        )
        await resp.prepare(request)
        # 重连时浏览器会自动带上 Last-Event-ID(上次收到的最后编号);首连则为空。
        # 首连不带 → 从当前最新编号起步,只接新事件(旧历史走 HTTP 拉,不重放缓冲);
        # 重连带了 → 从该编号补发漏掉的事件。
        raw_last = request.headers.get("Last-Event-ID") or request.query.get("last_id")
        try:
            last_id = int(raw_last) if raw_last else self._seq
        except ValueError:
            last_id = self._seq
        q: asyncio.Queue[tuple[int, str]] = asyncio.Queue(maxsize=1000)
        self._clients.add(q)  # 先挂上队列,再补发,漏网的靠前端按 id 去重
        try:
            # 不带 SSE id(不占游标、不参与去重):告诉前端这次连的是哪个进程实例,
            # 前端跟自己记的上一个值一比对,变了就知道服务端重启过、缓冲补不全了。
            # 顺带带上当前 seq:重启后编号从 0 重新数,前端拿到新进程的编号起点,
            # 把旧的去重游标(上次进程的最大编号)重置掉——否则新事件 id 全小于旧游标,
            # 被前端当"补发的旧事件"丢弃,页面就此静默断流,只能靠手动刷新救回来。
            from ...cron import scheduler

            hello = json.dumps(
                {"type": "hello", "boot_id": self._boot_id, "seq": self._seq, "active_convs": list(self._live),
                 "running_scripts": scheduler.running_script_sessions(),
                 "persistent_outbox": True},
                ensure_ascii=False,
            )
            # 首连/重连都两阶段恢复「进行中那一轮」——先秒推状态帧(几十字节,让用户立刻看到
            # "还在跑、到哪步",不会误发),内容帧随后慢补。旧历史仍走 /history 拉,不在此重放。
            # 重连也要走这条路:下面的环形缓冲只有 512 条,长时间断线或多会话同时飙事件很容易
            # 把它撑爆,导致某个后台会话的 done 被挤出缓冲、前端永远等不到收尾(卡死在"思考中")。
            # `_live` 按会话只留最新一帧,不受缓冲大小影响,补发它才能保证重连必定能追平现状。
            # 首次写出前冻结所有恢复帧；写出期间的新事件只走队列，不能插入旧快照。
            replay = {seq: data for seq, data in self._buffer if seq > last_id}
            statuses = []
            if self._live:
                now = time.time()
                for conv, st in list(self._live.items()):  # 阶段①:状态帧先行
                    status = json.dumps(
                        {
                            "conv": conv, "type": "live_status",
                            "phase": st.get("phase", ""),
                            "elapsed": max(0, int(now - st.get("started", now))),
                        },
                        ensure_ascii=False,
                    )
                    # 不带 SSE id:纯状态提示,不去重、不污染重连游标
                    statuses.append(status)
                for conv, st in list(self._live.items()):  # 阶段②:内容帧随后
                    # 按 seq 升序补发,保证前端按 id 去重时单调不丢帧
                    for seq, payload in sorted(st["frames"], key=lambda x: x[0]):
                        if payload.get("type") == "start":  # start 带真实已跑秒数
                            payload = {**payload,
                                       "elapsed": max(0, int(now - st.get("started", now)))}
                        replay[seq] = json.dumps(payload, ensure_ascii=False)
            await resp.write(b": connected\n\n")
            await resp.write(f"data: {hello}\n\n".encode("utf-8"))
            for status in statuses:
                await resp.write(f"data: {status}\n\n".encode("utf-8"))
            # 快照和漏接事件必须全局有序；先发较新的快照会让前端丢掉其他会话的完成帧。
            for seq, data in sorted(replay.items()):
                await resp.write(f"id: {seq}\ndata: {data}\n\n".encode("utf-8"))
            while True:
                try:
                    seq, data = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    await resp.write(b": ping\n\n")  # 心跳保活,防代理掐断
                    continue
                await resp.write(f"id: {seq}\ndata: {data}\n\n".encode("utf-8"))
        except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
            pass
        finally:
            self._clients.discard(q)
        return resp

    def _prune_send_receipts(self) -> None:
        cutoff = time.monotonic() - _SEND_RECEIPT_TTL
        while self._send_receipts:
            first = next(iter(self._send_receipts))
            if len(self._send_receipts) <= _SEND_RECEIPT_LIMIT and self._send_receipts[first][1] > cutoff:
                return
            self._send_receipts.pop(first)

    async def _run_send_request(self, request, body, key, fingerprint) -> tuple:
        try:
            try:
                response = await asyncio.wait_for(self._handle_send_once(request, body), _SEND_REQUEST_TIMEOUT)
            except asyncio.TimeoutError:
                response = web.json_response({"error": "发送处理超时，请使用同一请求 ID 重试"}, status=504)
            except Exception as exc:
                print(f"[web] 发送处理失败:{exc}", flush=True)
                response = web.json_response({"error": "发送处理失败，请重试"}, status=500)
            receipt = (response.status, response.body, dict(response.headers))
            if 200 <= response.status < 300:
                self._send_receipts[key] = (fingerprint, time.monotonic(), receipt)
                self._prune_send_receipts()
            return receipt
        finally:
            self._send_pending.pop(key, None)

    async def _send_with_id(self, request, body, key, fingerprint) -> web.Response:
        self._prune_send_receipts()
        cached = self._send_receipts.get(key)
        pending = self._send_pending.get(key)
        previous_fingerprint = cached[0] if cached else pending[0] if pending else None
        if previous_fingerprint is not None and previous_fingerprint != fingerprint:
            return web.json_response({"code": "request_conflict", "error": "同一请求 ID 不能用于不同消息"}, status=409)
        if cached:
            status, data, headers = cached[2]
            return web.Response(status=status, body=data, headers=headers)
        if pending is None:
            if len(self._send_pending) >= _SEND_PENDING_LIMIT:
                return web.json_response({"error": "发送请求过多，请稍后重试"}, status=429)
            task = asyncio.create_task(self._run_send_request(request, body, key, fingerprint))
            pending = (fingerprint, task)
            self._send_pending[key] = pending
        # HTTP 连接断开不能取消已经开始的入队操作，其他重试继续等同一个结果。
        status, data, headers = await asyncio.shield(pending[1])
        return web.Response(status=status, body=data, headers=headers)

    @_authed
    @_json_body
    async def _handle_send(self, request: web.Request, body: dict) -> web.Response:
        request_id = body.get("client_request_id", "")
        if not isinstance(request_id, str) or len(request_id) > 128:
            return web.json_response({"error": "client_request_id 必须是不超过 128 字的字符串"}, status=400)
        if not request_id:
            return await self._handle_send_once(request, body)
        conv = str(body.get("conv") or "main")
        if len(conv) > 256:
            return web.json_response({"error": "会话 ID 过长"}, status=400)
        fingerprint = await asyncio.to_thread(
            lambda: hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        )
        if body.get("persist_queue") is True:
            saved = self._outbox.receipt(config.resolve_session_key("web", conv), request_id)
            if saved is not None:
                if saved != fingerprint:
                    return web.json_response({"code": "request_conflict", "error": "同一请求 ID 不能用于不同消息"}, status=409)
                return web.json_response({"ok": True, "queued": True})
        return await self._send_with_id(request, body, (conv, request_id), fingerprint)

    @_authed
    async def _handle_outbox(self, request: web.Request) -> web.Response:
        conv = request.query.get("conv") or "main"
        key = config.resolve_session_key("web", conv)
        request_id = request.query.get("request_id", "")
        items, accepted = [], False
        if not self.session_closing(key):
            items = self._outbox.items(key)
            accepted = bool(request_id and self._outbox.receipt(key, request_id) is not None)
        in_flight = bool(request_id and (conv, request_id) in self._send_pending)
        return web.json_response({"items": items, "accepted": accepted, "in_flight": in_flight},
                                 headers={"Cache-Control": "no-store"})

    @_authed
    @_json_body
    async def _handle_outbox_action(self, request: web.Request, body: dict) -> web.Response:
        conv = str(body.get("conv") or "main")
        key = config.resolve_session_key("web", conv)
        action, request_id = body.get("action"), body.get("id")
        if action not in ("cancel", "retry", "now") or not isinstance(request_id, str) or len(request_id) > 128:
            return web.json_response({"error": "无效的队列操作"}, status=400)
        if self.session_closing(key) or key in self._outbox_stopping or not self._outbox.action(key, request_id, action):
            return web.json_response({"error": "队列已变化，请刷新后重试"}, status=409)
        self._outbox_changed(conv)
        if action == "now":
            self._outbox_stopping.add(key)
            try:
                await self._abort_session(conv)
            finally:
                self._outbox_stopping.discard(key)
        return web.json_response({"ok": True})

    @staticmethod
    def _outbox_model(key: str) -> tuple[str, str | None]:
        model = session_store.get_chosen_model(key) or settings_store.get_web_default_model() or config.MODEL
        return model, session_store.engine_context(key).get("segment")

    def _accept_outbox(self, message: Incoming, body: dict, key: str, ownership: dict, route: dict) -> web.Response:
        request_id = body["client_request_id"]
        # 转写可能让出事件循环；提交前确认临时附件还没被别的请求消费。
        uploads = [(cache, item["id"]) for field, cache in self._upload_caches() for item in body.get(field) or []]
        if any(item_id not in cache for cache, item_id in uploads):
            return _upload_expired_response()
        _bind_browser_session(key, ownership)
        fingerprint = self._send_pending[(str(message.chat_id), request_id)][0]
        try:
            self._outbox.add(key, request_id, fingerprint, message, route)
        except QueueFull as exc:
            return web.json_response({"code": "queue_full", "error": str(exc)}, status=409)
        for cache, item_id in uploads:
            cache.pop(item_id, None)
        self._outbox_changed(str(message.chat_id), request_id)
        return web.json_response({"ok": True, "queued": True})

    async def _handle_send_once(self, request: web.Request, body: dict) -> web.Response:
        conv = str(body.get("conv") or "main")
        ownership = {"agent_id": body.get("agent_id"), "project_hash": body.get("project_hash")}
        try:
            draft_owner = _bind_browser_session(config.resolve_session_key("web", conv), ownership, bind=False)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        async def check_open():
            if self.session_closing(config.resolve_session_key("web", conv)):
                raise SessionClosingError("会话正在删除或已删除")

        try:
            await check_open()
            key = config.resolve_session_key("web", conv)
            text = str(body.get("text") or "").strip()
            command = is_command(text)
            goal_command = command and text.split(None, 1)[0].lower() == '/goal'
            if goal_command and (error := codex_native.validate_message(text, body, command=True)):
                return web.json_response({'error': error}, status=400)
            save_queue = (body.get("persist_queue") is True and bool(body.get("client_request_id"))
                          and not command and not body.get("publish_reply"))
            if (save_queue and text and request.headers.get('X-Vococo-Chat-Retry') != '1'
                    and not any(body.get(field) for field in ('images', 'audios', 'files', 'videos', 'library_refs'))):
                from ...core import goals, tasks

                if goals.wants_resume(text) and tasks.paused_inline_goal(key):
                    save_queue = False  # 目标控制不是可回放的普通消息。
            selected = session_store.get_chosen_model(key)
            if not selected and _new_native_chat(key):
                # 首屏未加载或指定 CLI 不可用时，不能把消息交给其他供应商。
                return web.json_response({"code": "model_mismatch", "error": "请等待模型加载，或在面板选择可用模型后重试。"}, status=409)
            segment = session_store.engine_context(key).get("segment")
            effective = selected or settings_store.get_web_default_model() or config.MODEL
            if (body.get("expected_model", effective) != effective
                    or body.get("engine_segment", segment) != segment):
                raise ModelChangedError
            expected = body.get("agy_trial_model", "")
            chat_engine = session_store.get_chat_engine(key)
            if chat_engine == free_engine.FREE:
                if not free_engine.accepts_session(key):
                    return web.json_response({"error": "自研仅保留在聊天模式；请先切回 Claude SDK。"}, status=409)
                if text.startswith("/clarify ") or body.get("publish_reply"):
                    return web.json_response({"error": "旧审批不会在自研聊天中执行，请重新发起操作。"}, status=409)
                if body.get("engine_segment") != segment or body.get("expected_model") != effective:
                    raise ModelChangedError
                route = free_engine.model_credentials(effective)
                if not route:
                    return web.json_response({"error": "当前模型没有可用的自研路由，请另选模型。"}, status=400)
                if body.get("images") and not free_engine.supports_images(route):
                    return web.json_response({"error": "当前模型的自研通道不支持图片，请选支持图片的模型。"}, status=400)
                error = free_engine.message_error(text, attachments=any(body.get(k) for k in ("videos", "library_refs")))
                if command and any(body.get(k) for k in ("files", "audios", "images")):
                    error = "命令和附件请分开发送，本轮未发送。"
                elif command and not goal_command and text.split()[0] not in ("/clear", "/reset", "/new", "/history", "/status", "/help"):
                    error = "自研引擎试用版不支持这条命令，请使用网页控件或切回 Claude SDK。"
                if error:
                    return web.json_response({"error": error}, status=400)
            elif (sdk_candidate := free_engine.model_credentials(effective)) and not sdk_candidate.profile.sdk_compatible:
                return web.json_response({"error": "所选模型的 API 通道仅用于自研聊天，请切换引擎或模型。"}, status=400)
            clarify_reply = text.startswith("/clarify ")
            codex_marker = ""
            if codex_native.is_native_model(selected):
                if error := codex_native.validate_message(text, body, command=command):
                    return web.json_response({"error": error}, status=400)
                if not command:
                    if body.get("expected_model") != selected:
                        raise ModelChangedError
                    if not (selected in codex_native.MODELS and codex_native.accepts_session(key)
                            and codex_native.cli_binary()):
                        return web.json_response({"error": "这个会话的 Codex 原生不可用"}, status=400)
                    codex_marker = selected
            # 审批按钮走 /send，但由网关在进模型前消费，不能要求按钮带模型标记。
            native_marker = isinstance(expected, str) and agy_trial.is_native_model(expected)
            native_involved = not clarify_reply and (agy_trial.is_native_model(selected) or native_marker)
            if native_involved:
                spec = await agy_trial.native_spec_for_session(key)
                if session_store.get_chosen_model(key) != selected:
                    raise ModelChangedError
                for value_name in ("selected", "expected"):
                    value = selected if value_name == "selected" else expected
                    if not isinstance(value, str) or not agy_trial.is_native_model(value):
                        continue
                    hit = agy_trial.resolve_native_choice(spec, value)
                    if not hit:
                        return web.json_response(
                            {"error": "Antigravity 模型列表已更新，请重新选择模型"}, status=409)
                    norm_id, norm_meta, suffix = hit
                    if value_name == "selected":
                        if norm_id != selected:
                            if suffix and suffix in norm_meta["efforts"]:
                                session_store.set_model_preferences(key, norm_id, {"effort": suffix})
                            session_store.set_chosen_model(key, norm_id)
                            selected = norm_id
                    else:
                        if suffix and suffix in norm_meta["efforts"]:
                            session_store.set_model_preferences(key, norm_id, {"effort": suffix})
                        expected = norm_id
            trial_model = selected if agy_trial.is_trial_model(selected) else ""
            manual_only = not clarify_reply and (agy_trial.is_native_model(trial_model) or native_marker or not command)
            if expected != trial_model and manual_only:
                logging.getLogger(__name__).info("网页发送模型不同步: session=%s marker_present=%s", key, bool(expected))
                return web.json_response({"code": "model_mismatch", "error": "模型未同步，消息未发送。请确认模型后重试。"}, status=409)
            if trial_model and (manual_only or clarify_reply):
                from ...tools import danger

                text = body.get("text")
                if isinstance(text, str) and danger.redact_secrets(text) != text:
                    return web.json_response({"error": "这段文字可能含凭据，未发送或保存"}, status=400)
                if manual_only and (not agy_trial.enabled() or not agy_trial.accepts_session(key)):
                    return web.json_response({"error": "这个会话的 Antigravity 试用不可用，请切换模型"}, status=400)
                if command and any(body.get(field) for field in ("images", "audios", "files", "videos", "library_refs")):
                    return web.json_response({"error": "命令和附件请分开发送，本轮未发送。"}, status=400)
                if not agy_trial.is_native_model(trial_model) and any(
                        body.get(field) for field in ("images", "audios", "files", "videos", "library_refs")):
                    return web.json_response({"error": "旧版 Antigravity 通道不支持附件，请选新的 Antigravity 模型。"}, status=400)

            async def check_model():
                await check_open()
                if (session_store.get_chosen_model(key) != selected
                        or session_store.engine_context(key).get("segment") != segment):
                    raise ModelChangedError
                if chat_engine == free_engine.FREE and (body.get("images") or body.get("files")):
                    if free_engine.model_credentials(effective) != route:
                        raise ModelChangedError

            await check_model()
            # 重试只重发原消息；当前回合后来开启的文本审批不能消费它。
            if (save_queue and chat_engine != free_engine.FREE and text
                    and request.headers.get("X-Vococo-Chat-Retry") != "1"
                    and not any(body.get(field) for field in ("files", "audios", "videos", "images", "library_refs"))):
                from .. import clarify

                if clarify.resolve_text_for_session(key, text, awaiting_text_only=True):
                    request_id = body["client_request_id"]
                    self._outbox.record_answer(key, conv, request_id, self._send_pending[(conv, request_id)][0])
                    self._outbox_changed(conv, request_id)
                    return web.json_response({"ok": True, "answered": True})
            message = await self._prepare_message(request, body, before_accept=check_model,
                                                  consume_uploads=not save_queue,
                                                  free_attachment_key=key if chat_engine == free_engine.FREE else None,
                                                  draft_owner=draft_owner,
                                                  free_pdf=chat_engine == free_engine.FREE and free_engine.supports_images(route),
                                                  native_images="codex" if codex_marker else agy_trial.is_native_model(trial_model))
            if isinstance(message, web.Response):
                return message
            await check_model()
            publish_key = ''
            reply_to = body.get('publish_reply')
            if (config.WEB_AUTH_TOKEN and isinstance(reply_to, str) and reply_to and message.text == '发布'
                    and not any(body.get(k) for k in ('images', 'audios', 'files', 'videos', 'library_refs'))):
                from .. import notice_actions

                replied, publish_key = notice_actions.accept_publish_reply(key, reply_to)
                if replied:
                    return web.json_response({'ok': True})
            marker = codex_marker or (trial_model if expected == trial_model else "")
            codex_refs = codex_tools.explicit_session_refs(text) if codex_marker else frozenset()
            if save_queue:
                model = selected or effective
                if self._outbox_model(key) != (model, segment):
                    raise ModelChangedError
                return self._accept_outbox(message, body, key, ownership, {
                    "model": model, "segment": segment, "marker": marker, "codex_refs": sorted(codex_refs),
                })
            await self._ingest(
                conv, message.text, publish_key=publish_key, images=message.images, audios=message.audios,
                files=message.files, videos=message.videos,
                client_request_id=str(body.get("client_request_id") or ""), ownership=ownership,
                agy_trial_model=marker, codex_session_refs=codex_refs,
                manual_web=not publish_key, chat_engine_route=(chat_engine, segment),
            )
        except ModelChangedError:
            return web.json_response({"code": "model_mismatch", "error": "模型已变化，消息未发送。请确认模型后重试。"}, status=409)
        except SessionClosingError:
            return web.json_response({"error": "会话正在删除或已删除"}, status=409)
        return web.json_response({"ok": True})

    def _upload_caches(self):
        return (("files", self._pending_files), ("audios", self._pending_audio), ("videos", self._pending_videos))

    async def _prepare_free_media(self, body: dict, key: str, before_accept, consume_uploads: bool, free_pdf: bool,
                                  draft_owner: dict | None):
        from ...voice import stt

        file_rows = {item["id"]: self._pending_files[item["id"]] for item in body.get("files") or []}
        audio_rows = {item["id"]: self._pending_audio[item["id"]] for item in body.get("audios") or []}
        raw_images = body.get("images") or []
        if (not isinstance(raw_images, list)
                or any(not isinstance(item, dict) or not isinstance(item.get("data"), str) or not item["data"]
                       or item.get("media_type", "image/jpeg") not in attachment_policy.IMAGE_TYPES.values()
                       for item in raw_images)):
            return web.json_response({"error": "图片格式不正确。"}, status=400)
        images = [ImageAttachment(item["data"], item.get("media_type", "image/jpeg")) for item in raw_images]
        if len(audio_rows) > 4 or sum(len(row[0]) for row in audio_rows.values()) > config.AUDIO_MAX_BYTES:
            return web.json_response({"error": "自研每条消息最多 4 段音频，合计不能超过音频上传上限。"}, status=400)
        files = [FileAttachment(data, mime, name) for data, name, mime, _ in file_rows.values()]

        async def recheck():
            if before_accept is not None:
                await before_accept()
            if any(cache.get(upload) is not row for cache, rows in (
                (self._pending_audio, audio_rows), (self._pending_files, file_rows),
            ) for upload, row in rows.items()):
                raise UploadExpiredError

        try:
            if files or images:
                await free_engine.prepare_attachments(key, files, images=images, allow_pdf=free_pdf,
                                                      preflight=True, draft_owner=draft_owner)
            async with (self._private_audio_lock if audio_rows else nullcontext()):
                audios = []
                for data, name, mime, _, _ in audio_rows.values():
                    await recheck()
                    transcript, error = await stt.transcribe_private_attachment(data, name, mime, before_upload=recheck)
                    if transcript is None:
                        raise free_engine.ProviderError(error)
                    audios.append(AudioAttachment(data, mime, name, transcript))
                if audios:
                    await free_engine.prepare_attachments(key, files, audios, images, allow_pdf=free_pdf,
                                                          preflight=True, draft_owner=draft_owner)
                await recheck()
                if consume_uploads:
                    for cache, rows in ((self._pending_audio, audio_rows), (self._pending_files, file_rows)):
                        for upload in rows:
                            cache.pop(upload)
        except UploadExpiredError:
            return _upload_expired_response()
        except free_engine.ProviderError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        conv = str(body.get("conv") or "main")
        text = (body.get("text") or "").strip()
        if not text:
            text = "请解读本轮上传的附件。"
        return Incoming(self.platform, conv, text, audios=audios, files=files, images=images)

    async def _prepare_message(self, request: web.Request, body: dict, *, before_accept=None,
                               native_images: bool | str = False, consume_uploads: bool = True,
                               free_attachment_key: str | None = None, free_pdf: bool = False,
                               draft_owner: dict | None = None) -> Incoming | web.Response:
        """共用附件解析；持久队列在 SQLite 提交之后消费上传缓存。"""
        def uploaded(cache, item_id):
            return cache.pop(item_id, None) if consume_uploads else cache.get(item_id)

        for field, pending in self._upload_caches():
            items = body.get(field) or []
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                return web.json_response({"error": "附件格式不正确"}, status=400)
            ids = [item.get("id") for item in items]
            if any(not isinstance(item_id, str) or item_id not in pending for item_id in ids):
                return _upload_expired_response()
            if len(set(ids)) != len(ids):
                return web.json_response({"error": "附件不能重复提交"}, status=400)
        if free_attachment_key and any(body.get(k) for k in ("files", "audios", "images")):
            return await self._prepare_free_media(body, free_attachment_key, before_accept, consume_uploads, free_pdf, draft_owner)
        conv = str(body.get("conv") or "main")
        text = (body.get("text") or "").strip()
        images = [
            ImageAttachment(
                data=i["data"], media_type=i.get("media_type", "image/jpeg")
            )
            for i in (body.get("images") or [])
            if i.get("data")
        ]
        from .. import library_api

        try:
            ref_images, ref_links = await asyncio.to_thread(
                library_api.resolve_refs, body.get("library_refs", [])
            )
        except (KeyError, FileNotFoundError) as exc:
            return web.json_response({"error": str(exc)}, status=404)
        except (ValueError, TypeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception:
            import logging

            logging.getLogger(__name__).exception("作品引用读取失败")
            return web.json_response({"error": "作品引用读取失败，请重试"}, status=500)
        images.extend(ref_images)
        if native_images and images:
            from ..agy_acp import image_input_available

            try:
                await asyncio.to_thread(attachment_policy.prepare_model_images, images, allow_local_fallback=False)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            if native_images != "codex" and not await image_input_available():
                return web.json_response({"error": "当前 Antigravity 图片能力不可用，消息未发送；可稍后重试或切换模型。"}, status=409)
        if ref_links:
            text += "\n\n" + "\n".join(ref_links)
        requested_file_ids = [str(item.get("id") or "") for item in body.get("files") or []]
        missing_file_ids = [file_id for file_id in requested_file_ids if file_id not in self._pending_files]
        if missing_file_ids:
            return _upload_expired_response()
        audios: list[AudioAttachment] = []
        consumed_audio = {}
        try:
            for a in body.get("audios") or []:
                audio_id = a.get("id") or ""
                pending = uploaded(self._pending_audio, audio_id)
                if pending is None:
                    continue  # 持久队列在提交前会再次校验全部上传 ID。
                if consume_uploads:
                    consumed_audio[audio_id] = pending
                data, filename, media_type, transcript, _ts = pending
                if not transcript:
                    # 上传时只存文件;转写在这里现场做,做完才进对话流(短音频 1~2s,
                    # 会议录音 ≥40 分钟走 paraformer 说话人分离,可能要几分钟)。
                    # 转写失败不丢消息:错误文本拼进 transcript,模型回复里自然说明。
                    from ...voice import stt as voice_stt

                    transcript, t_err = await voice_stt.transcribe_attachment(
                        data, filename, media_type, host=request.host, timeout_sec=180
                    )
                    if transcript is None:
                        transcript = f"(音频转写失败:{t_err},请重新上传)"
                audios.append(AudioAttachment(
                    data=data, media_type=media_type, filename=filename, transcript=transcript,
                ))
            if before_accept is not None:
                await before_accept()
        except (asyncio.CancelledError, Exception):
            # 转写尚未入队，取消/异常时恢复本次全部音频供同一请求重试。
            self._pending_audio.update(consumed_audio)
            raise
        files: list[FileAttachment] = []
        for file_id in requested_file_ids:
            pending = self._pending_files.get(file_id)
            if pending is None:
                self._pending_audio.update(consumed_audio)
                return _upload_expired_response()
            data, filename, media_type, _ts = pending
            files.append(FileAttachment(data=data, filename=filename, media_type=media_type))
        if error := attachment_policy.file_batch_error(files):
            self._pending_audio.update(consumed_audio)
            return web.json_response({"error": error}, status=400)
        if consume_uploads:
            for file_id in requested_file_ids:
                self._pending_files.pop(file_id, None)
        videos: list[VideoAttachment] = []
        for v in body.get("videos") or []:
            pending = uploaded(self._pending_videos, v.get("id") or "")
            if pending is None:
                continue  # id 不存在/已消费/已过期:静默跳过这条,别整条消息发不出去
            data, filename, media_type, _ts = pending
            videos.append(VideoAttachment(data=data, media_type=media_type, filename=filename))
        if not text and not images and not audios and not files and not videos:
            return web.json_response({"error": "empty"}, status=400)
        if not text:
            if audios:
                text = "(语音/音频,无文字说明,请解读转写内容)"
            elif files:
                text = "(文件附件,无文字说明,请读取附件内容)"
            elif videos:
                # 不写"看看视频里是什么":模型看不了,写成那样只会诱导它假装看过
                text = "(视频,无文字说明,先别自行分析内容,等我说要做什么)"
            else:
                text = "(图片,无文字说明,看看图里是什么)"
        return Incoming(self.platform, conv, text, images=images, audios=audios, files=files, videos=videos)

    async def _ingest(
        self,
        conv: str,
        text: str,
        images: list[ImageAttachment] | None = None,
        audios: list[AudioAttachment] | None = None,
        files: list[FileAttachment] | None = None,
        videos: list[VideoAttachment] | None = None,
        client_request_id: str = "",
        source_access: dict | None = None,
        ownership: dict | None = None,
        agy_trial_model: str = "",
        publish_key: str = "",
        codex_session_refs: frozenset[str] = frozenset(),
        retry_turn: tuple[int, str, str | None] | None = None,
        manual_web: bool = False,
        chat_engine_route: tuple[str, str | None] | None = None,
        outbox: OutboxDelivery | None = None,
    ) -> None:
        """把一条消息塞进指定会话的处理流水线——浏览器发送(_handle_send)和外部注入
        (语音跨端续聊,见 inject()/gateway/web_bridge.py)共用同一份逻辑,保证标题
        占位/项目 touch/用户气泡广播/入队 dispatch 完全一致的行为,不会两边走岔。"""
        session_key = config.resolve_session_key("web", conv)
        if self.session_closing(session_key):
            raise SessionClosingError("会话正在删除或已删除")
        _bind_browser_session(session_key, ownership)
        images = images or []
        audios = audios or []
        files = files or []
        videos = videos or []
        # 首条消息自动给会话起个名(命令 / 主会话除外):先落一个截断兜底标题,
        # 同时立刻异步起模型总结(不等 AI 首轮回复——那可能跑很久,侧边栏不能干等)
        if retry_turn is None and not (outbox and outbox.recovery_of) and not is_command(text) and conv != "main":
            session_key = config.resolve_session_key("web", conv)
            if session_store.get_title(session_key) == "新聊天":
                from ...memory import chats

                if chats.mode(session_key) == "chat":
                    session_store.set_title(session_key, " ".join(text.split())[:40] or "新聊天")
                    self._emit({"conv": conv, "type": "title", "title": session_store.get_title(session_key)})
            placeholder = session_store.ensure_title(session_key, text)
            if (placeholder and session_store.get_chat_engine(session_key) != free_engine.FREE
                    and not (agy_trial_model or agy_trial.is_trial_model(session_store.get_chosen_model(session_key)))):
                asyncio.create_task(
                    self._summarize_title(conv, session_key, text, placeholder)
                )
        # 项目会话(conv = p<hash>:<convid>)→ 刷新项目最近使用时间,好让侧边栏排序
        phash = config.project_hash_from_key(session_key)
        if phash:
            session_store.touch_project(phash)
        incoming = Incoming(self.platform, conv, text, images=images, audios=audios, files=files, videos=videos,
                            source_access=source_access, agy_trial_model=agy_trial_model, publish_key=publish_key,
                            codex_session_refs=codex_session_refs, retry_turn=retry_turn, manual_web=manual_web,
                            outbox=outbox, chat_engine_route=chat_engine_route)
        if outbox is None and not is_command(text):
            self._emit_user(incoming, client_request_id)
        self._queue_incoming(incoming)

    def _emit_user(self, inc: Incoming, request_id: str, *, turn_id: int = 0) -> None:
        event = {"conv": inc.chat_id, "type": "user", "text": inc.text,
                 "images": [f"data:{i.media_type};base64,{i.data}" for i in inc.images]}
        # 大附件不塞入 SSE，落库后由聊天历史补齐播放器。
        if inc.videos:
            event["video_names"] = [v.filename for v in inc.videos]
        if request_id:
            event["client_request_id"] = request_id
        if turn_id:
            event.update(from_outbox=True, turn_id=turn_id,
                         attachment_names=[a.filename for a in [*inc.audios, *inc.files]],
                         refresh_media=bool(inc.audios or inc.videos))
        self._emit(event)

    async def inject(self, conv: str, text: str, *, source_access: dict | None = None,
                     agy_trial_model: str = "") -> None:
        """服务端续聊入口；只有真实网页仓库卡补答才带原生模型标记。"""
        await self._ingest(conv, text, source_access=source_access,
                           agy_trial_model=agy_trial_model if not source_access else "")

    def inject_by_key(self, session_key: str, text: str, *, source_access: dict | None = None) -> None:
        """按完整 session_key 投递到该会话的收件箱(不补标题、不猜 conv)。

        外部 MCP 续接要投递的可能是 task:/session: 会话,侧栏里看到的就是这些 key;
        它们经 web adapter 的路由交给 GatewayRunner._dispatch,与真人发消息同一条
        执行链(锁/审批/clarify/落库一致)。
        同步(只 put_nowait):调用方要「忙碌判定 → 登记 → 投递」无 await 空档地完成。"""
        if self.session_closing(session_key):
            raise SessionClosingError("会话正在删除或已删除")
        conv = _conv_id_for_key(session_key)
        self._emit({"conv": conv, "type": "user", "text": text, "images": []})
        self._queue_incoming(Incoming(self.platform, conv, text, source_access=source_access))

    @_authed
    @_json_body
    async def _handle_engine_switch(self, request: web.Request, body: dict) -> web.Response:
        from ...core import tasks
        from .. import web_bridge

        conv, engine = body.get("conv"), body.get("engine")
        if not isinstance(conv, str) or not conv or engine not in (free_engine.SDK, free_engine.FREE):
            return web.json_response({"error": "无效的会话或引擎。"}, status=400)
        key = config.resolve_session_key("web", conv)
        if (self.session_closing(key) or self.has_queued(key, include_outbox=False)
                or web_bridge.session_busy(key) or tasks.active_inline_goal(key)):
            return web.json_response({"error": "会话正在回复、删除或有消息待发，请结束后再切换。"}, status=409)
        model = session_store.get_chosen_model(key) or settings_store.get_web_default_model() or config.MODEL
        if (body.get("previous_model") != model or
                body.get("engine_segment") != session_store.engine_context(key).get("segment")):
            return web.json_response({"error": "模型或引擎已变化，请刷新后重试。"}, status=409)
        if engine == free_engine.SDK and session_store.get_chat_engine(key) != free_engine.FREE:
            return web.json_response({"ok": True, **session_store.session_summary(key)})
        from ...core.repository_locks import bound_session_lease

        try:
            with bound_session_lease(key):
                chat_eligible = free_engine.accepts_session(key)
                route = free_engine.model_credentials(model)
                if engine == free_engine.FREE and (not chat_eligible or not route):
                    return web.json_response({"error": "自研引擎只用于网页聊天，且需选择已接入的模型。"}, status=400)
                if engine == free_engine.SDK and route and not route.profile.sdk_compatible:
                    return web.json_response({"error": "请先选择可用于 Claude SDK 的模型。"}, status=400)
                retired = engine == free_engine.SDK and not chat_eligible
                if retired:
                    self._outbox.retire_chat_engine(key)
                    self._outbox_changed(conv)
                if self._outbox.has_waiting(key):
                    return web.json_response({"error": "会话有消息正在发送，请结束后再切换。"}, status=409)
                if retired:
                    from ...core import repository_cleanup

                    copies = repository_cleanup.isolated_inventory(key)
                    repository_cleanup.record_retained_session(key, copies, archive_only=True)
                session_store.set_chat_engine(key, engine, model, carry=not retired)
        except BlockingIOError:
            return web.json_response({"error": "仓库正在执行或检查，请稍后再切换引擎。"}, status=409)
        except (OSError, ValueError):
            return web.json_response({"error": "无法确认旧会话仓库已保留，未切换引擎。"}, status=409)
        self.chat_route_changed(conv)
        return web.json_response({"ok": True, **session_store.session_summary(key)})

    def chat_route_changed(self, conv: str) -> None:
        self._emit({"type": "chat_engine_changed", "conv": conv})

    @_authed
    @_json_body
    async def _handle_model_switch(self, request: web.Request, body: dict) -> web.Response:
        """静默切模型：不走命令管道、不触发任何 SSE/推送通知。直接落库。"""
        conv = str(body.get("conv") or "main")
        model = body.get("model")
        if not isinstance(model, str) or not (model := model.strip()):
            return web.json_response({"error": "empty model"}, status=400)
        session_key = config.resolve_session_key("web", conv)
        trial = agy_trial.is_trial_model(model)
        native = agy_trial.is_native_model(model)
        codex = codex_native.is_native_model(model)
        if codex and not (model in codex_native.MODELS and codex_native.accepts_session(session_key)
                          and codex_native.cli_binary()):
            return web.json_response({"error": "该 Codex 原生模型或会话不可用"}, status=400)
        effort = ""
        if native:
            spec = await self._agy_web_spec(session_key)
            hit = agy_trial.resolve_native_choice(spec, model)
            if not hit or (session_key == config.SESSION_KEY and not engine_replay.is_gemini(model)):
                return web.json_response({"error": "该 Antigravity 模型或会话不可用"}, status=400)
            norm_id, _meta, suffix = hit
            if norm_id != model:
                model, effort = norm_id, suffix
            if self.session_closing(session_key):
                return web.json_response({"error": "会话正在删除或已删除"}, status=409)
        elif trial and (model not in agy_trial.CHOICES or not agy_trial.enabled()
                        or not agy_trial.accepts_session(session_key)):
            return web.json_response({"error": "Antigravity 试用不可用"}, status=400)
        from .. import web_bridge

        current = session_store.get_chosen_model(session_key) or settings_store.get_web_default_model() or config.MODEL
        old_context = session_store.engine_context(session_key)
        model_route = free_engine.model_credentials(model)
        if session_store.get_chat_engine(session_key) == free_engine.FREE and not model_route:
            return web.json_response({"error": "此模型不支持自研引擎，请先切回 Claude SDK。"}, status=400)
        direct_only = bool(model_route and not model_route.profile.sdk_compatible)
        if direct_only and not free_engine.accepts_session(session_key):
            return web.json_response({"error": "所选模型的 API 通道只用于网页聊天。"}, status=400)
        if (body.get("previous_model", current) != current
                or body.get("engine_segment", old_context.get("segment")) != old_context.get("segment")):
            return web.json_response({"code": "model_mismatch", "error": "模型已在另一处变化，请重新选择。"}, status=409)
        was_agy = agy_trial.is_native_model(current)
        was_codex = codex_native.is_native_model(current)
        crossing = was_agy != native or was_codex != codex
        # 已接力的 SDK 会话再次换模型，也要重新校验目标，不沿用上一站的交接权限。
        resegment = crossing or (current != model and bool(old_context) and not (native or codex))
        if current != model and (
                self._outbox.has_waiting(session_key)
                or ((native or codex or resegment) and (agy_trial.native_pending(session_key)
                    or self.has_queued(session_key, include_outbox=False) or web_bridge.session_busy(session_key)))):
            return web.json_response({"error": "会话正在回复或有消息待发送，请等本轮结束再切换。"}, status=409)
        handoff = ""
        if resegment:
            requested = body.get("handoff")
            if requested == "recent":
                return web.json_response({"error": "模型切换方式已更新，请刷新页面后重新选择。"}, status=409)
            if requested == "fresh":  # 兼容旧客户端明确选择不交接
                handoff = "fresh"
            else:
                handoff = "full" if native or codex or providers.accepts_portable_history(model) else "isolated"
        if self.session_closing(session_key):
            return web.json_response({"error": "会话正在删除或已删除"}, status=409)
        session_store.backfill_chosen_models()  # 冻结老会话
        from ...core import tasks

        if tasks.active_inline_goal(session_key):
            return web.json_response({'error': '持续目标正在执行，请结束后再切换模型。'}, status=409)
        session_store.set_chosen_model(session_key, model, handoff=handoff, portable=handoff == "full")
        if effort:
            session_store.set_model_preferences(session_key, model, {"effort": effort})
        if not (direct_only or trial or codex or crossing or old_context or session_store.agy_native_session(session_key)):
            settings_store.set_web_default_model(model)
        # 同步更新 GatewayRunner 的内存缓存,否则下一条消息还会用旧模型
        if self._model_switch_callback:
            self._model_switch_callback(session_key, model)
        return web.json_response({"ok": True, **session_store.session_summary(session_key),
                                  "blocked_commands": blocked_model_commands(model)})

    async def _summarize_title(
        self, conv: str, session_key: str, text: str, placeholder: str
    ) -> None:
        """首条消息发出后异步总结标题(Haiku 订阅优先,DeepSeek 兜底,见 core/title)。

        完成后仅当标题仍是截断兜底时才覆盖——期间用户手动改过名就尊重用户;
        失败静默放弃,保留兜底标题,不打扰。
        """
        try:
            new_title = await title.summarize(text)
        except Exception:
            return
        if not new_title or session_store.get_title(session_key) != placeholder:
            return
        session_store.set_title(session_key, new_title)
        # 广播让各客户端刷新侧边栏/标题栏(前端收到 type=title 只做 loadConvs)
        self._emit({"conv": conv, "type": "title", "title": new_title})

    @_authed
    @_json_body
    async def _handle_abort(self, request: web.Request, body: dict) -> web.Response:
        stopped = await self._abort_session(str(body.get("conv") or "main"))
        return web.json_response({"ok": True, "stopped": stopped})

    async def _abort_session(self, conv: str) -> bool:
        session_key = config.resolve_session_key("web", conv)
        stopped = bool(self._cancel_callback and self._cancel_callback(session_key))
        # 任务会话(task:<id>)的「停止回复」不能只停 GatewayRunner 的轮次——
        # 任务本体跑在 task_runner 的独立循环里,不登记在 _cancel_scopes 中,
        # cancel_turn 管不到它。这里对任务会话直接停任务本体:排队中置 cancelled,
        # 运行中打断并等收尾落库(逻辑同 _handle_voice_task_cancel)。
        from ...core import tasks as bg_tasks  # 懒加载,同 _handle_voice_sidebar
        from ...core import task_runner as bg_task_runner

        row = bg_tasks.task_for_session(session_key)
        task_id = row["id"] if row else bg_tasks.task_id_from_session_key(session_key)
        if task_id is not None:
            row = row or bg_tasks.get(task_id)
            if row is not None and row["status"] not in bg_tasks.TERMINAL_STATUSES:
                ok = bg_task_runner.cancel(task_id)
                if not ok and row["status"] == "queued":
                    # 竞态:排队中被并发拉起成 running 了,cancel 的 queued 分支会失败
                    cur = bg_tasks.get(task_id)
                    if cur and cur["status"] == "running":
                        ok = bg_task_runner.cancel(task_id)
                if row["status"] == "running" and ok:
                    await bg_task_runner.cancel_and_wait(task_id)  # 等收尾,前端拿到的是准结果
                stopped = stopped or ok
        return stopped

    @_authed
    @_sidebar_read
    def _handle_conversations(self, request: web.Request) -> web.Response:
        # ?filter=active|archived 时在 SQL 层就把另一半过滤掉,只传前端要看的
        # 那部分——不带该参数(如首屏用户偏好还没加载出来前那次)则保持全量,
        # 见 sidebar.js loadConvs()/app-core.js tryEnter() 里的调用方注释。
        archived = {"active": False, "archived": True}.get(request.query.get("filter"))
        from ...cron import scheduler

        cron_keys = {j.get("conv") or f"task:{j['id']}" for j in scheduler.load_jobs()}
        # 主会话(与 TG/CLI 共享的统一会话)固定置顶,conv id 用 "main"
        main = session_store.session_summary(config.resolve_session_key("web", "main"))
        main.update(key=config.SESSION_KEY, title="主会话", pinned=True, conv="main")
        _session_metadata(main)
        main["native_landing"] = bool(config.WEB_NATIVE_DEFAULT)
        main["voice_enabled"] = config.VOICE_ENABLED
        main["transcription"] = bool(config.DASHSCOPE_API_KEY)
        if "limit" in request.query or "cursor" in request.query:
            return self._sidebar_page(request, main, cron_keys, voice=False)
        convs = [c for prefix in ("web:", "session:")
                 for c in _rows_with_conv(prefix, archived=archived, include_empty=False)
                 if not c["task_id"] and c["key"] not in cron_keys
                 and c["conversation_mode"] != "chat"]
        return _compressed_json({"main": main, "conversations": convs})

    def _sidebar_page(self, request, main, cron_keys, *, voice):
        from .sidebar_pages import read_page

        # _live 只在真正 start 后建立；user 的入队回显不是开工。
        live = {config.resolve_session_key("web", conv) for conv in self._live.copy()}
        page = read_page(request.query, voice=voice, cron_keys=cron_keys, live=live, metadata=_session_metadata)
        if not voice:
            main.update(page.get("agent_summary", {}).get("general", {}).get("main", {}))
        return _compressed_json({"main": main, **page})

    @_authed
    @_sidebar_read
    def _handle_conv_search(self, request: web.Request) -> web.Response:
        """侧边栏全局搜索(⌘F):标题优先、正文其次,含归档会话;被删除的
        会话已物理删除,天然不在结果里。"""
        q = (request.query.get("q") or "").strip()
        from .sidebar_pages import add_search_flags
        from ...cron import scheduler

        items = _search_session_rows(q)
        add_search_flags(items)

        jobs = {config.resolve_session_key("web", j.get("conv") or f"task:{j['id']}"): j
                for j in scheduler.load_jobs()}
        for it in items:
            key = it["key"]
            _session_metadata(it)
            if key in jobs:
                it["job_id"] = jobs[key]["id"]
            if key == config.SESSION_KEY:
                it["title"] = "主会话"
        return _compressed_json({"results": items})

    @_authed
    @_sidebar_read
    def _handle_voice_sidebar(self, request: web.Request) -> web.Response:
        """侧边栏"后台任务"固定分组:主语音会话 + 语音/网页派发的各后台任务会话。

        跟 _handle_conversations 一个模板,只是数据源换成 voice-chat:/task: 前缀
        （见 03-phase2-实现记录.md 存储统一改动一节)。任务行的 conv 字段用完整 key
        (不剥前缀)——resolve_session_key 的透传分支要吃完整字符串。

        2026-07-29 统一后 task: 前缀不再是语音专属(cron/chat 触发的任务也落在这个
        前缀下),这里按 origin 过滤:排除 cron(定时任务有自己专属的
        _handle_cron_sidebar,重复出现会两处都能看到同一条、造成困惑),但保留
        chat(dispatch_session 派发的独立会话)——2026-08-18 发现 dispatch_session
        建的会话原先被这里的 origin=="voice" 硬过滤掉,又不在 _handle_conversations
        的 web: 前缀里,导致"派了个独立会话"却哪个列表都找不到,只能靠全局搜索碰运气
        (见 tools/builtin.py dispatch_session 工具描述)。2026-08-22 同理把 workbench
        (工作台任务卡片"执行"按钮派发)加进白名单——凡是新增一个 task_runner.dispatch
        调用方且想让会话出现在这个分组,都要记得把新 origin 加进这条白名单。任务元数据(voice.db)行
        万一缺失(row is None)时保留展示——判不出 origin,当作语音任务的残留数据。
        但 mode="script" 的 cron 任务从不经过 task_runner.dispatch(),天生就没有
        voice.db 行(见 cron/scheduler.py _run_job),这条"缺失即语音"的假设对它们
        不成立——会让脚本类定时任务永久漏进本分组/"最近"分组(2026-08-18 排查
        task:7c099f16 发现)。这里额外拿 cron_jobs.json 的 job id 集合兜底剔除,
        行缺失也不会误判成语音任务。
        """
        from ...core import tasks as bg_tasks  # 懒加载,避免非任务场景也引入这块
        from ...cron import scheduler as cron_scheduler

        jobs = cron_scheduler.load_jobs()
        cron_keys = {job.get("conv") or f"task:{job['id']}" for job in jobs}
        main = session_store.session_summary("voice-chat:main")
        main.update(key="voice-chat:main", conv="voice-chat:main", title="语音通话", pinned=True)
        _session_metadata(main)
        if "limit" in request.query or "cursor" in request.query:
            return self._sidebar_page(request, main, cron_keys, voice=True)
        task_convs = []
        for prefix in ("task:", "session:"):
            for c in _rows_with_conv(prefix):
                row = bg_tasks.task_for_session(c["key"])
                if c["key"] in cron_keys or (row and (row.get("job_id") or row.get("origin") == "cron")):
                    continue
                if row is None and prefix == "session:":
                    continue
                if row:
                    c.update(task_status=row["status"], task_updated_at=row["updated_at"],
                             agent_id=c.get("agent_id") or row.get("agent_id"))
                task_convs.append(c)
        return _compressed_json({"main": main, "tasks": task_convs})

    @_authed
    @_json_body
    async def _handle_voice_task_cancel(self, request: web.Request, body: dict) -> web.Response:
        """侧边栏「语音任务」行上的停止按钮:停一个后台任务(排队中直接置
        cancelled;运行中打断当前这轮并等收尾落库)。跟 voice_cancel_task 走同一套
        task_runner.cancel 逻辑,前端只传完整 conv(task:<id>),不猜字段。"""
        from ...core import task_runner as bg_task_runner  # 懒加载,同 _handle_voice_sidebar
        from ...core import tasks as bg_tasks

        conv = str(body.get("conv") or "")
        key = config.resolve_session_key("web", conv)
        row = bg_tasks.task_for_session(key)
        task_id = row["id"] if row else bg_tasks.task_id_from_session_key(key) or conv
        row = row or bg_tasks.get(task_id)
        if row is None:
            return web.json_response({"ok": False, "reason": "not_found", "message": "任务不存在"})
        if row["status"] in bg_tasks.TERMINAL_STATUSES:
            return web.json_response({"ok": False, "reason": "already_done",
                                      "message": f"任务已结束,不用再停"})
        ok = bg_task_runner.cancel(task_id)
        if not ok and row["status"] == "queued":
            # 竞态:排队中被并发拉起成 running 了,cancel 的 queued 分支会失败——
            # 重新取状态,若已在跑就走 running 分支再试一次。
            cur = bg_tasks.get(task_id)
            if cur and cur["status"] == "running":
                ok = bg_task_runner.cancel(task_id)
        if row["status"] == "running" and ok:
            await bg_task_runner.cancel_and_wait(task_id)  # 等收尾,前端拿到的是准结果
        if not ok:
            cur = bg_tasks.get(task_id)
            return web.json_response({"ok": False, "reason": "cancel_failed",
                                      "message": f"取消失败,任务当前状态:"
                                                 f"{cur['status'] if cur else '已不存在'}"})
        cur = bg_tasks.get(task_id)
        return web.json_response({"ok": True, "task_id": task_id,
                                  "status": cur["status"] if cur else "cancelled",
                                  "message": "已停止"})

    # ── 定时任务 ─────────────────────────────────────────────────────────
    @staticmethod
    def _cron_job_fields(job: dict, *, summary: bool) -> dict:
        from ...cron import scheduler

        fields = dict(job_id=job["id"], title=job.get("name") or "定时任务",
                      schedule_desc=scheduler.describe_schedule(job.get("schedule", {})),
                      enabled=bool(job.get("enabled")), last_status=job.get("last_status"),
                      reminders_enabled=job.get("reminders_enabled"),
                      model=job.get("model"), agent_id=job.get("agent_id"))
        if not summary:
            # 只有旧客户端和单条详情需要原始配置（schedule 可能含 Webhook 密钥）。
            fields.update({key: job.get(key) for key in
                           ("prompt", "schedule", "target", "cwd", "command", "summarize_prompt")})
            fields["mode"] = job.get("mode") or "agent"
        return fields

    @_authed
    @_sidebar_read
    def _handle_cron_sidebar(self, request: web.Request) -> web.Response:
        """侧边栏"定时任务"分组:每个任务一条专属会话(task:<job_id>,job_id 本身
        就复用作统一后台任务引擎的 task_id,见 core/tasks.py 的 origin 字段说明),
        跟"语音任务"同一个模板。只在有任务时前端才渲染这个分组。"""
        from ...cron import scheduler

        summary = request.query.get("summary") == "1"
        jobs = scheduler.load_jobs()
        # session_summary() 不带 pending_review(那是 list_sessions 的字段),这里单独查一遍
        # 补上,否则任务跑完了侧边栏也不会冒未读灰点(见 _pending_map 的说明)。task: 前缀
        # 现在也装着语音/chat 触发的任务,但下面只按 jobs 自己的 conv 精确取值,不会串。
        pending_by_conv = {**_pending_map("task:"), **_pending_map("session:")}
        rows = []
        for j in jobs:
            conv = j.get("conv") or f"task:{j['id']}"
            key = config.resolve_session_key("web", conv)
            row = session_store.session_summary(key)
            row["key"] = key
            _session_metadata(row)
            row.update(conv=conv, pending_review=pending_by_conv.get(key, False),
                       **self._cron_job_fields(j, summary=summary))
            rows.append(row)
        return _compressed_json({"jobs": rows})

    @_authed
    async def _handle_cron_job_detail(self, request: web.Request) -> web.Response:
        """按准确 ID 只读一条编辑配置，不触发旧任务迁移。"""
        from ...cron import scheduler

        job_id = request.query.get("id", "").strip()
        if not job_id:
            return web.json_response({"error": "缺少任务 ID"}, status=400)
        jobs = await asyncio.to_thread(scheduler.load_jobs, migrate=False)
        job = next((j for j in jobs if j.get("id") == job_id), None)
        if job is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        conv = job.get("conv") or f"task:{job_id}"
        if conv.startswith("cron-task:"):
            conv = f"task:{job_id}"
        return _compressed_json({"job": {"conv": conv, **self._cron_job_fields(job, summary=False)}})

    @_authed
    @_json_body
    async def _handle_cron_create(self, request: web.Request, body: dict) -> web.Response:
        """管理界面直接新建定时任务(不经过建议/审批——用户在管理界面上的操作本身
        就是明确的第一方意图)。"""
        from ...cron import scheduler

        name = (body.get("name") or "").strip()
        prompt = (body.get("prompt") or "").strip()
        schedule = body.get("schedule")
        if not name or not prompt:
            return web.json_response({"error": "name / prompt 不能为空"}, status=400)
        err = scheduler.validate_schedule(schedule or {})
        if err:
            return web.json_response({"error": err}, status=400)
        target = body.get("target") or None
        if target is not None and not (target.get("platform") and target.get("chat_id") is not None):
            target = None
        cwd = body.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            return web.json_response({"error": "cwd 必须是字符串"}, status=400)
        model = body.get("model") or None
        mode = body.get("mode")
        command = body.get("command")
        summarize_prompt = body.get("summarize_prompt")
        try:
            job = scheduler.create_job(
                name=name, prompt=prompt, schedule=schedule, target=target, cwd=cwd,
                model=model, mode=mode, command=command, summarize_prompt=summarize_prompt,
                agent_id=(body.get("agent_id") or None),
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"job": job})

    @_authed
    @_json_body
    async def _handle_cron_update(self, request: web.Request, body: dict) -> web.Response:
        """管理界面编辑已有定时任务(名称/指令/调度/推送目标),同样不经过审批。"""
        from ...cron import scheduler

        job_id = (body.get("id") or "").strip()
        name = (body.get("name") or "").strip()
        prompt = (body.get("prompt") or "").strip()
        schedule = body.get("schedule")
        if not job_id or not name or not prompt:
            return web.json_response({"error": "name / prompt 不能为空"}, status=400)
        err = scheduler.validate_schedule(schedule or {})
        if err:
            return web.json_response({"error": err}, status=400)
        target = body.get("target") or None
        if target is not None and not (target.get("platform") and target.get("chat_id") is not None):
            target = None
        kwargs = {}
        if "cwd" in body:
            cwd = body["cwd"]
            if cwd is not None and not isinstance(cwd, str):
                return web.json_response({"error": "cwd 必须是字符串"}, status=400)
            kwargs["cwd"] = cwd
        for field in ("model", "mode", "command", "summarize_prompt", "agent_id"):
            if field in body:
                kwargs[field] = body[field]
        try:
            job = scheduler.update_job(
                job_id, name=name, prompt=prompt, schedule=schedule, target=target, **kwargs
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if job is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        return web.json_response({"job": job})

    @_authed
    @_json_body
    async def _handle_cron_rotate_secret(self, request: web.Request, body: dict) -> web.Response:
        """Webhook 任务重新生成密钥(旧触发链接立刻失效)。"""
        from ...cron import scheduler

        job = scheduler.rotate_webhook_secret(str((body or {}).get("id", "")))
        if job is None:
            return web.json_response({"error": "不是 Webhook 任务或任务不存在"}, status=404)
        return web.json_response({"job": job})

    @_authed
    @_json_body
    async def _handle_cron_set_enabled(self, request: web.Request, body: dict) -> web.Response:
        from ...cron import scheduler

        job_id = (body.get("id") or "").strip()
        enabled = bool(body.get("enabled"))
        try:
            job = scheduler.set_job_enabled(job_id, enabled)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if job is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        return web.json_response({"ok": True, "job": job})

    @_authed
    @_json_body
    async def _handle_cron_reminders(self, request: web.Request, body: dict) -> web.Response:
        from ...cron import scheduler

        if not isinstance(body, dict) or "reminders_enabled" not in body:
            return web.json_response({"error": "提醒设置格式无效"}, status=400)
        job_id, enabled = body.get("id"), body["reminders_enabled"]
        if not isinstance(job_id, str) or not job_id.strip() or (enabled is not None and type(enabled) is not bool):
            return web.json_response({"error": "缺少任务 ID 或提醒开关无效"}, status=400)
        if not await asyncio.to_thread(scheduler.set_job_reminders, job_id.strip(), enabled):
            return web.json_response({"error": "任务不存在"}, status=404)
        return web.json_response({"ok": True, "reminders_enabled": enabled})

    @_authed
    @_json_body
    async def _handle_cron_reorder(self, request: web.Request, body: dict) -> web.Response:
        """定时任务拖拽排序:body={"order": [job_id, ...]},按新顺序整体覆盖 cron_jobs.json。"""
        from ...cron import scheduler

        order = body.get("order")
        if not isinstance(order, list):
            return web.json_response({"error": "order 必须是数组"}, status=400)
        with scheduler.JOBS_LOCK:
            jobs = scheduler.load_jobs()
            by_id = {j["id"]: j for j in jobs}
            reordered = [by_id[jid] for jid in order if jid in by_id]
            remaining = [j for j in jobs if j["id"] not in set(order)]
            scheduler.save_jobs(reordered + remaining)
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_cron_delete(self, request: web.Request, body: dict) -> web.Response:
        from ...cron import scheduler

        job_id = (body.get("id") or "").strip()
        job = next((j for j in scheduler.load_jobs() if j.get("id") == job_id), None)
        if job is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        key = config.resolve_session_key("web", job.get("conv") or f"task:{job_id}")
        from ...core import tasks, task_runner

        if not scheduler.begin_job_delete(job_id):
            return web.json_response({"error": "定时任务正在删除，请稍后再试"}, status=409)
        try:
            if not await scheduler.stop_script_job(job_id):
                return web.json_response({"error": "脚本仍在停止，请稍后再试"}, status=409)
            if self._cancel_and_wait_callback is not None:
                running, stopped = await self._cancel_and_wait_callback(key)
                if running and not stopped:
                    return web.json_response({"error": "回复仍在停止，请稍后再试"}, status=409)
            task = tasks.task_for_session(key)
            if task:
                await task_runner.cancel_and_wait(task["id"])
                current = tasks.get(task["id"])
                if current and current["status"] not in tasks.TERMINAL_STATUSES:
                    return web.json_response({"error": "任务仍在停止，请稍后再试"}, status=409)
            with scheduler.JOBS_LOCK:
                jobs = scheduler.load_jobs()
                current_job = next((j for j in jobs if j.get("id") == job_id), None)
                if current_job != job:
                    return web.json_response({"error": "定时任务已变化，请刷新后重试"}, status=409)
                jobs.remove(current_job)
                scheduler.save_jobs(jobs)
            session_store.delete_session(key)
            return web.json_response({"ok": True})
        finally:
            scheduler.end_job_delete(job_id)

    @_authed
    @_json_body
    async def _handle_cron_run(self, request: web.Request, body: dict) -> web.Response:
        """「试跑」:立刻触发一次,不动下次到点时间。"""
        from ...cron import scheduler

        try:
            job = scheduler.run_now(str((body or {}).get("id") or ""))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except RuntimeError as exc:
            return web.json_response({"error": str(exc)}, status=503)
        if job is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        return web.json_response({"ok": True, "conv": job.get("conv")})

    # ── 本机系统任务(只读)───────────────────────────────────────────────
    # 2026-08-15 事故:枚举/读脚本是同步阻塞 IO,直接在 handler 里跑会占住整条事件循环——
    # 真机命中过 com.linxai.xhs.daily 的脚本在 ~/Desktop(iCloud 同步路径)下,open() 卡住
    # 184 秒,看门狗判定假死自杀重启(见 data/logs/watchdog.log)。用 to_thread 挪到线程池
    # + wait_for 兜超时,再慢也只拖垮这一个请求,不会波及整条事件循环/其它会话。
    _SYSTEM_TASKS_TIMEOUT_SEC = 8

    @_authed
    async def _handle_system_tasks(self, request: web.Request) -> web.Response:
        """「定时」Tab 的「本机系统任务」区块:本机 launchd/crontab 里真正带调度
        周期的任务(见 cron/system_tasks.py 模块头的识别标准),纯只读——不是
        vococo 自己管的任务,不提供增删改,只是让"我以为在跑的脚本是不是真的
        还在跑"不用开终端就能核对。"""
        from ...cron import system_tasks

        try:
            tasks = await asyncio.wait_for(
                asyncio.to_thread(system_tasks.list_tasks), self._SYSTEM_TASKS_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            return web.json_response(
                {"error": "枚举系统任务超时(可能有脚本/日志在 iCloud 未同步的路径上)"}, status=504
            )
        return _compressed_json({
            "hostname": system_tasks.hostname(),
            "tasks": tasks,
        })

    @_authed
    async def _handle_system_task_detail(self, request: web.Request) -> web.Response:
        """单条系统任务详情:脚本内容 + 日志尾部,点开列表行时按需拉取
        (不放进列表接口,避免侧栏首屏一次性读一堆脚本/日志文件)。"""
        from ...cron import system_tasks

        task_id = request.query.get("id", "")
        try:
            detail = await asyncio.wait_for(
                asyncio.to_thread(system_tasks.task_detail, task_id), self._SYSTEM_TASKS_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            return web.json_response(
                {"error": "读取超时(脚本/日志可能在 iCloud 未同步的路径上,稍后重试)"}, status=504
            )
        if detail is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        return web.json_response({"task": detail})

    # ── 项目 ─────────────────────────────────────────────────────────────
    @_authed
    async def _handle_projects(self, request: web.Request) -> web.Response:
        """项目列表(侧边栏按项目分组用)。"""
        return _compressed_json({"projects": session_store.list_projects()})

    @staticmethod
    def _browse_roots() -> list[Path]:
        """可浏览的根:用户主目录 + 已登记的项目目录。只在这些子树内列目录。"""
        roots: list[Path] = []
        try:
            roots.append(Path.home().resolve())
        except (OSError, ValueError):
            pass
        for proj in session_store.list_projects():
            raw = proj.get("path") or proj.get("root") if isinstance(proj, dict) else None
            if raw:
                try:
                    roots.append(Path(raw).resolve())
                except (OSError, ValueError):
                    pass
        return roots

    def _browse_allowed(self, target: Path, roots: list[Path]) -> bool:
        """target 必须落在某个根的子树内(含根自身)。不允许其祖先(否则 / 又全盘可枚举)。"""
        for r in roots:
            if target == r or r in target.parents:
                return True
        return False

    @_authed
    async def _handle_browse(self, request: web.Request) -> web.Response:
        """服务端目录浏览器:列出某目录下的子文件夹(默认从用户主目录起)。

        只列目录、跳过隐藏(. 开头)项;返回可上翻的 parent。**范围被限制在
        主目录 + 已登记项目目录的子树内**(审计 web#2 / 2-4):越界的 ?dir=/、
        ?dir=/etc 会被夹回主目录,避免把整块硬盘目录结构暴露出去。
        """
        roots = self._browse_roots()
        home = roots[0] if roots else Path.home()
        raw = request.query.get("dir") or str(home)
        try:
            base = Path(os.path.expanduser(raw)).resolve()
        except (OSError, ValueError):
            base = home
        if not base.is_dir() or not self._browse_allowed(base, roots):
            base = home
        entries: list[dict] = []
        try:
            for name in sorted(os.listdir(base), key=str.lower):
                if name.startswith("."):
                    continue
                p = base / name
                try:
                    if p.is_dir():
                        entries.append({"name": name, "path": str(p)})
                except OSError:
                    continue
        except (PermissionError, OSError):
            pass
        # 只在 parent 仍落在允许根内时才给「上翻」链接,免得上翻按钮把人带出沙箱
        parent = None
        if base.parent != base and self._browse_allowed(base.parent, roots):
            parent = str(base.parent)
        return web.json_response({"dir": str(base), "parent": parent, "entries": entries})

    @_authed
    @_json_body
    async def _handle_project_create(self, request: web.Request, body: dict) -> web.Response:
        """新建/复活项目:校验路径是真实目录 → 入库,返回项目信息。"""
        path = (body.get("path") or "").strip()
        if not path:
            return web.json_response({"error": "路径不能为空"}, status=400)
        norm = session_store.normalize_project_path(path)
        if not Path(norm).is_dir():
            return web.json_response({"error": f"不是有效目录:{norm}"}, status=400)
        return web.json_response({"project": session_store.upsert_project(norm)})

    @_authed
    @_json_body
    async def _handle_project_remove(self, request: web.Request, body: dict) -> web.Response:
        """兼容旧入口:有 Agent 的项目必须走完整删除链路。"""
        from ...memory import agents

        h = (body.get("hash") or "").strip()
        agent = agents.by_project_hash(h) if h else None
        if agent and agent["project_hash"] != h:
            return web.json_response({"error": "该目录仅保留历史会话，请刷新 Agent 列表。"}, status=409)
        if agent and agent["id"] != agents.GENERAL_ID:
            try:
                result = await agents.delete_and_stop(agent["id"], expected_project_hash=h)
            except ValueError as exc:
                return web.json_response({"error": str(exc)}, status=400)
            return web.json_response({"ok": True, **result})
        if h:
            session_store.hide_project(h)
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_project_reorder(self, request: web.Request, body: dict) -> web.Response:
        """侧边栏拖拽排序落库:body={"order": [hash, ...]},按新顺序整体覆盖。"""
        order = body.get("order")
        if not isinstance(order, list):
            return web.json_response({"error": "order 必须是数组"}, status=400)
        session_store.reorder_projects([str(h) for h in order])
        return web.json_response({"ok": True})

    # ── 工作台 ───────────────────────────────────────────────────────────
    @_authed
    async def _handle_workbench(self, request: web.Request) -> web.Response:
        """工作台首屏:项目/任务一次性拉全(个人规模,不分页/不筛选)。"""
        return _compressed_json({
            "projects": workbench.list_projects(),
            "tasks": workbench.list_tasks(),
        })

    @_authed
    @_json_body
    async def _handle_workbench_project_create(self, request: web.Request, body: dict) -> web.Response:
        project = workbench.create_project(str(body.get("name") or ""))
        if project is None:
            return web.json_response({"error": "名称不能为空"}, status=400)
        return web.json_response({"project": project})

    @_authed
    @_json_body
    async def _handle_workbench_project_rename(self, request: web.Request, body: dict) -> web.Response:
        project = workbench.rename_project(str(body.get("id") or ""), str(body.get("name") or ""))
        if project is None:
            return web.json_response({"error": "项目不存在或名称为空"}, status=400)
        return web.json_response({"project": project})

    @_authed
    @_json_body
    async def _handle_workbench_project_archive(self, request: web.Request, body: dict) -> web.Response:
        pid = str(body.get("id") or "")
        if pid:
            workbench.archive_project(pid)
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_workbench_project_reorder(self, request: web.Request, body: dict) -> web.Response:
        order = body.get("order")
        if not isinstance(order, list):
            return web.json_response({"error": "order 必须是数组"}, status=400)
        workbench.reorder_projects([str(pid) for pid in order])
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_workbench_task_create(self, request: web.Request, body: dict) -> web.Response:
        task = workbench.create_task(
            str(body.get("project") or ""),
            str(body.get("title") or ""),
            detail=str(body.get("detail") or ""),
            date=body.get("date") or None,
            month=body.get("month") or None,
            week=body.get("week") or None,
            parent_id=body.get("parentId") or None,
            assignee=str(body.get("assignee") or "human"),
        )
        if task is None:
            return web.json_response({"error": "project / title 不能为空"}, status=400)
        return web.json_response({"task": task})

    @_authed
    @_json_body
    async def _handle_workbench_task_update(self, request: web.Request, body: dict) -> web.Response:
        task_id = str(body.get("id") or "")
        if not task_id:
            return web.json_response({"error": "id 不能为空"}, status=400)
        fields = {k: v for k, v in body.items() if k != "id"}
        task = workbench.update_task(task_id, **fields)
        if task is None:
            return web.json_response({"error": "任务不存在或字段无效"}, status=404)
        return web.json_response({"task": task})

    @_authed
    @_json_body
    async def _handle_workbench_task_move(self, request: web.Request, body: dict) -> web.Response:
        task_id = str(body.get("id") or "")
        project_id = body.get("project")
        order = body.get("order")
        if not task_id or not isinstance(project_id, str) or not isinstance(order, list):
            return web.json_response({"error": "id / project / order 无效"}, status=400)
        task = workbench.move_task(task_id, body.get("parentId") or None, project_id, [str(item) for item in order])
        if task is None:
            return web.json_response({"error": "任务、父级、项目或排序无效"}, status=400)
        return web.json_response({"task": task})

    @_authed
    @_json_body
    async def _handle_workbench_task_delete(self, request: web.Request, body: dict) -> web.Response:
        """软删除:移入回收站,不再直接落盘删除。彻底删除见 _handle_workbench_task_purge。"""
        task_id = str(body.get("id") or "")
        workbench.delete_task(task_id)
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_workbench_rollover_dismiss(self, request: web.Request, body: dict) -> web.Response:
        """点掉日/周/月视图顶部"过期任务已自动滚动"的黄条提醒,清空对应任务的小黄点。"""
        kind = str(body.get("kind") or "")
        count = workbench.dismiss_rollover(kind)
        return web.json_response({"ok": True, "count": count})

    @_authed
    async def _handle_workbench_trash(self, request: web.Request) -> web.Response:
        """回收站列表——懒加载,不在首屏 /workbench 里带,免得平时白传这份数据。"""
        return web.json_response({"tasks": workbench.list_deleted_tasks()})

    @_authed
    async def _handle_workbench_trash_empty(self, request: web.Request) -> web.Response:
        count = workbench.empty_trash()
        return web.json_response({"ok": True, "count": count})

    @_authed
    @_json_body
    async def _handle_workbench_task_restore(self, request: web.Request, body: dict) -> web.Response:
        task = workbench.restore_task(str(body.get("id") or ""))
        if task is None:
            return web.json_response({"error": "任务不在回收站里"}, status=404)
        return web.json_response({"task": task})

    @_authed
    @_json_body
    async def _handle_workbench_task_purge(self, request: web.Request, body: dict) -> web.Response:
        ok = workbench.purge_task(str(body.get("id") or ""))
        if not ok:
            return web.json_response({"error": "任务不在回收站里"}, status=404)
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_workbench_task_image_add(self, request: web.Request, body: dict) -> web.Response:
        task_id = str(body.get("id") or "")
        data = body.get("data")
        media_type = str(body.get("mediaType") or "")
        if not task_id or not isinstance(data, str) or not data:
            return web.json_response({"error": "id / data 不能为空"}, status=400)
        name = workbench.add_task_image(task_id, data, media_type)
        if name is None:
            return web.json_response({"error": "任务不存在或图片数据无效"}, status=400)
        return web.json_response({"name": name})

    @_authed
    @_json_body
    async def _handle_workbench_task_image_remove(self, request: web.Request, body: dict) -> web.Response:
        task_id = str(body.get("id") or "")
        name = str(body.get("name") or "")
        ok = workbench.remove_task_image(task_id, name)
        return web.json_response({"ok": ok})

    @staticmethod
    def _match_workbench_project_cwd(project_id: str) -> str | None:
        """按任务分组名匹配执行侧项目(文件夹名大小写不敏感全等);匹配不到回落默认项目。

        任务分组(workbench_projects)和执行侧项目(projects,即侧边栏文件夹)是两张
        互不关联的表,这里靠名字做唯一的桥接。
        """
        wb_project = next((p for p in workbench.list_projects() if p["id"] == project_id), None)
        if wb_project is None:
            return None
        name = wb_project["name"].strip().lower()
        if not name:
            return None
        for proj in session_store.list_projects():
            if proj["name"].strip().lower() == name:
                return proj["path"]
        return None

    @_authed
    @_json_body
    async def _handle_workbench_task_dispatch(self, request: web.Request, body: dict) -> web.Response:
        """从任务发起一个 AI 会话执行。prompt 不传则用 task.detail。"""
        from ...core import task_runner

        task_id = str(body.get("id") or "")
        task = workbench.get_task(task_id)
        if task is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        prompt = str(body.get("prompt") or "").strip() or task["detail"]
        if not prompt:
            return web.json_response({"error": "任务没有备注/prompt，无法执行"}, status=400)
        title = task["title"][:20]
        cwd = self._match_workbench_project_cwd(task["project"])
        session = task_runner.dispatch(
            title=title, prompt=prompt, cwd=cwd,
            origin="workbench",
        )
        workbench.link_session(task_id, session["id"])
        updated_task = workbench.get_task(task_id)
        return web.json_response({"sessionId": session["id"], "task": updated_task})

    @_authed
    @_json_body
    async def _handle_workbench_task_link(self, request: web.Request, body: dict) -> web.Response:
        """把一个已存在的会话 conv 关联回任务(任务卡片"会话N"链接的数据来源)。

        用于"预填草稿、用户手动发送"这条路径:发草稿转正成真实 conv 后前端才知道
        conv id,此时才回头补关联,不像 _handle_workbench_task_dispatch 那样起跑瞬间
        就知道 session id。
        """
        task_id = str(body.get("id") or "")
        conv = str(body.get("conv") or "")
        if not task_id or not conv:
            return web.json_response({"error": "id / conv 不能为空"}, status=400)
        updated_task = workbench.link_session(task_id, conv)
        if updated_task is None:
            return web.json_response({"error": "任务不存在"}, status=404)
        return web.json_response({"task": updated_task})

    @_authed
    @_json_body
    async def _handle_conv_pin(self, request: web.Request, body: dict) -> web.Response:
        """置顶/取消置顶会话:body={"conv": ..., "pinned": bool}。"""
        conv = str(body.get("conv") or "")
        if not conv:
            return web.json_response({"error": "conv 不能为空"}, status=400)
        session_store.set_conv_pinned(config.resolve_session_key("web", conv), bool(body.get("pinned")))
        return web.json_response({"ok": True})

    @_authed
    async def _handle_conv_perm(self, request: web.Request) -> web.Response:
        """GET /conv/perm?conv= — 会话当前权限档位(输入框上的 🔓 胶囊用,见 core/permissions.py)。"""
        from ...core import permissions

        conv = request.query.get("conv") or "main"
        return web.json_response(permissions.state(config.resolve_session_key("web", conv)))

    @_authed
    @_json_body
    async def _handle_conv_perm_set(self, request: web.Request, body: dict) -> web.Response:
        """POST /conv/perm {conv, mode: ""|"standard"|"full", hours} — 设会话权限覆盖。

        mode 空串 = 跟随 Agent;hours>0 只对完全访问有效(到点自动回到跟随 Agent)。"""
        from ...core import permissions

        conv = str(body.get("conv") or "")
        if not conv or conv.startswith("local-"):
            return web.json_response({"error": "会话还没开始,先发一条消息"}, status=400)
        try:
            hours = float(body.get("hours") or 0)
            st = permissions.set_session(
                config.resolve_session_key("web", conv), str(body.get("mode") or ""), hours
            )
        except (TypeError, ValueError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(st)

    @_authed
    async def _handle_models(self, request: web.Request) -> web.Response:
        # 模型清单 = 官方档 + 设置页里配好的 DeepSeek/Kimi 等(available_models);
        # label 带描述(如订阅/API 标签),前端 renderModelPop 直接展示。
        # default=当前激活的模型(跟随设置页默认或 config.MODEL)。
        choices = list(providers.available_models(MODEL_CHOICES))
        # 无 conv 的清单同时用于定时任务编辑，不能移除原任务锁定的型号。
        if request.query.get("conv") and config.WEB_NATIVE_DEFAULT and config.SUBSCRIPTION_DISABLED:
            choices = [item for item in choices if item[2] != "anthropic"]
        # default = web 端上次选定的模型;没设过才回落到 config.MODEL
        active_model = settings_store.get_web_default_model() \
            or config.MODEL
        conv = request.query.get("conv", "")
        key = config.resolve_session_key("web", conv) if conv else ""
        handoff = self._agy_handoff_available(key)
        # Codex 冷启动先返回首屏；前端另取完整清单，避免等 AGY 网络重试。
        defer_agy = (request.query.get("quick") == "1" and handoff
                     and codex_native.is_native_model(config.WEB_NATIVE_DEFAULT)
                     and not session_store.get_chosen_model(key) and _new_native_chat(key)
                     and bool(codex_native.cli_binary()))
        spec = {"models": {}} if defer_agy else await self._agy_web_spec(key)
        native_models = spec["models"]
        hidden = settings_store.hidden_native_models(native_models) if native_models else set()
        native_choices = {mid: meta for mid, meta in native_models.items() if mid not in hidden}
        choices.extend((mid, meta["label"], "agy-native") for mid, meta in native_choices.items())
        if key and codex_native.accepts_session(key) and codex_native.cli_binary():
            choices.extend((mid, label, "codex-native") for mid, label in codex_native.MODELS.items())
        chosen = session_store.get_chosen_model(key) if key else ""
        if key and not chosen:
            if _new_native_chat(key):
                chosen = active_model = _initial_native_model(choices)
                if chosen:
                    # 与手动进入原生通道相同，绑定失效时可用本地历史恢复。
                    session_store.set_chosen_model(key, chosen, handoff="full", portable=True)
            else:
                chosen = active_model
                session_store.set_chosen_model(key, chosen)
        if (key and agy_trial.is_native_model(chosen) and spec["models"]
                and not agy_trial.native_pending(key)):
            # 旧版把 High/Medium/Low 存成了独立模型；升级后映射回模型族，保留原档位。
            hit = agy_trial.resolve_native_choice(spec, chosen)
            if hit:
                norm_id, norm_meta, suffix = hit
            else:
                norm_id = chosen
            if hit and norm_id != chosen:
                if suffix and suffix in norm_meta["efforts"]:
                    session_store.set_model_preferences(key, norm_id, {"effort": suffix})
                session_store.set_chosen_model(key, norm_id)
                chosen = norm_id
        efforts, tiers = {}, {}
        selected = chosen or active_model
        chat_engine = session_store.get_chat_engine(key) if key else free_engine.SDK
        chat_eligible = bool(key and free_engine.accepts_session(key))
        free_route = free_engine.model_credentials(selected) if chat_eligible else None
        free_effort = free_route.effort if free_route else ""
        # 保留 SDK 偏好快照与切回时使用的选项；当前自研发出的档位单独返回。
        # 隐藏只影响选择器。仍在用的原生模型保留思考档位，不中断已有会话。
        active_native = [(chosen, "", "agy-native")] if chosen in native_models and chosen not in native_choices else []
        for model, _, group in [*choices, *active_native]:
            if group == "codex-native":
                efforts[model] = {"levels": [(level, level) for level in codex_native.effort_levels(model)],
                                  "value": codex_native.effort_for(key, model)}
                continue
            if group == "agy-native":
                entry = native_models.get(model) or {}
                levels = entry.get("efforts") or []
                options = model_preferences.for_model(key, model)
                value = options["effort"] if options["effort"] in levels else entry.get("default_effort", "")
                efforts[model] = {"levels": agy_trial.effort_choices(entry) if entry else [],
                                  "value": value}
                continue
            options = model_preferences.for_model(key, model)
            levels = providers.effort_levels_for_model(model)
            value = options["effort"]
            tier = providers.priority_state(model)
            tiers[model] = {**tier, "value": options["service_tier"] if tier["supported"] else ""}
            efforts[model] = {
                "levels": providers.effort_choices_for_model(model),
                # 旧版可能留有此模型不支持的值；不回显为已选，运行时也不会传它。
                "value": value if value in levels else "",
            }
        return _compressed_json(
            {
                "default": active_model,
                "chosen_model": chosen,
                "effort": free_effort if chat_engine == free_engine.FREE else efforts.get(selected, {}).get("value", ""),
                "efforts": efforts,
                "service_tiers": tiers,
                "agy_handoff": handoff and not agy_trial.is_native_model(chosen),
                "agy_quota": bool(native_models),
                "agy_deferred": defer_agy,
                "show_codex_native": config.WEB_SHOW_CODEX_NATIVE,
                "chosen_native_label": (native_models.get(chosen) or {}).get("label", ""),
                "engine_segment": session_store.engine_context(key).get("segment") if key else None,
                "chat_engine": chat_engine,
                "chat_engine_switchable": chat_eligible,
                "free_engine_available": bool(free_route),
                "free_engine_effort": free_effort,
                "free_engine_capabilities": free_route.capabilities() if free_route else None,
                "blocked_commands": blocked_model_commands(chosen or active_model),
                "choices": [[v, label, group] for v, label, group in choices],
            }
        )

    @staticmethod
    def _free_effort_refusal(key: str) -> web.Response | None:
        if not key or session_store.get_chat_engine(key) != free_engine.FREE:
            return None
        model = session_store.get_chosen_model(key) or settings_store.get_web_default_model() or config.MODEL
        route = free_engine.model_credentials(model)
        reason = "自研引擎使用固定思考档位" if route else "此模型没有可用的自研路由"
        return web.json_response({"error": f"{reason}，未修改设置。", "effort": route.effort if route else "",
                                  "fixed": bool(route)}, status=409)

    @_authed
    @_json_body
    async def _handle_effort_switch(self, request: web.Request, body: dict) -> web.Response:
        """仅切换 SDK/原生通道的模型思考档位；自研使用路由登记值。"""
        conv = body.get("conv")
        if "conv" in body and (not isinstance(conv, str) or not conv.strip()):
            return web.json_response({"error": "会话标识不能为空"}, status=400)
        key = config.resolve_session_key("web", conv) if conv else ""
        if (refusal := self._free_effort_refusal(key)) is not None:
            return refusal
        effort = (body.get("effort") or "").strip()
        model = (body.get("model") or "").strip()
        if not model:
            # 兼容更新前缓存住的 Web 页面：旧客户端没传 model 时按当前默认模型落库。
            model = settings_store.get_web_default_model() \
                or config.MODEL
        if codex_native.is_native_model(model):
            levels = codex_native.effort_levels(model)
            if not levels:
                return web.json_response({"error": "模型不可用"}, status=400)
        elif agy_trial.is_native_model(model):
            spec = await agy_trial.native_spec()
            hit = agy_trial.find_native_model(spec, model)
            if not hit:
                return web.json_response({"error": "模型不可用"}, status=400)
            model, entry, _suffix = hit
            levels = entry["efforts"]
        else:
            available = {item[0] for item in providers.available_models(MODEL_CHOICES)}
            if model not in available:
                return web.json_response({"error": "模型不可用"}, status=400)
            levels = providers.effort_levels_for_model(model)
        if (refusal := self._free_effort_refusal(key)) is not None:
            return refusal
        if effort not in levels:
            return web.json_response(
                {"error": f"{model} 仅支持 {'/'.join(levels)}"}, status=400
            )
        if key:
            model_preferences.for_model(key, model)
            session_store.set_model_preferences(key, model, {"effort": effort})
        # 最近选择仅作为新会话的初始值；已有会话继续读自己的快照。
        settings_store.set_web_effort(effort, model=model)
        return web.json_response({"ok": True, "model": model, "effort": effort})

    @_authed
    @_json_body
    async def _handle_service_tier_switch(self, request: web.Request, body: dict) -> web.Response:
        model, tier = body.get("model"), body.get("tier")
        if not isinstance(model, str) or not isinstance(tier, str):
            return web.json_response({"error": "模型和优先档必须是字符串"}, status=400)
        conv = body.get("conv")
        if "conv" in body and (not isinstance(conv, str) or not conv.strip()):
            return web.json_response({"error": "会话标识不能为空"}, status=400)
        key = config.resolve_session_key("web", conv) if conv else ""
        if key and session_store.get_chat_engine(key) == free_engine.FREE:
            return web.json_response({"error": "自研引擎没有优先档，未修改设置。"}, status=409)
        available = {item[0] for item in providers.available_models(MODEL_CHOICES)}
        if model not in available or not providers.supports_priority_tier(model):
            return web.json_response({"error": "此模型不支持优先档"}, status=400)
        if tier not in ("", "priority"):
            return web.json_response({"error": "不支持的优先档"}, status=400)
        if key:
            model_preferences.for_model(key, model)
            session_store.set_model_preferences(key, model, {"service_tier": tier})
        else:
            settings_store.set_web_service_tier(tier, model=model)
        return web.json_response({"ok": True, "model": model, "tier": tier})

    @_authed
    @_json_body
    async def _handle_verbosity_switch(self, request: web.Request, body: dict) -> web.Response:
        model, verbosity = body.get("model"), body.get("verbosity")
        if not isinstance(model, str) or not isinstance(verbosity, str):
            return web.json_response({"error": "模型和输出详细程度必须是字符串"}, status=400)
        available = {item[0] for item in providers.available_models(MODEL_CHOICES, True)}
        if model not in available:
            return web.json_response({"error": "模型不可用"}, status=400)
        levels = providers.verbosity_choices_for_model(model)
        if verbosity not in tuple(level for level, _ in levels):
            return web.json_response({"error": "此模型不支持该输出详细程度"}, status=400)
        settings_store.set_web_verbosity(verbosity, model=model)
        return web.json_response({"ok": True, "model": model, "verbosity": verbosity})

    @_authed
    @_json_body
    async def _handle_summary_switch(self, request: web.Request, body: dict) -> web.Response:
        model, summary = body.get("model"), body.get("summary")
        if not isinstance(model, str) or not isinstance(summary, str):
            return web.json_response({"error": "模型和思考摘要必须是字符串"}, status=400)
        available = {item[0] for item in providers.available_models(MODEL_CHOICES, True)}
        if model not in available:
            return web.json_response({"error": "模型不可用"}, status=400)
        levels = providers.summary_choices_for_model(model)
        if summary not in tuple(level for level, _ in levels):
            return web.json_response({"error": "此模型不支持该思考摘要设置"}, status=400)
        settings_store.set_web_summary(summary, model=model)
        return web.json_response({"ok": True, "model": model, "summary": summary})

    @_authed
    async def _handle_commands(self, request: web.Request) -> web.Response:
        # 斜杠命令清单 = COMMAND_LIST(单一来源,和 TG /help、setMyCommands 共用),
        # 供输入框 "/" 触发的快捷菜单渲染 + 前缀过滤。
        # skills 另开一段(带分隔线):只列当前已启用、对 agent 可见的,和
        # gateway/core.py 里放行 "/skill名" 穿透给 agent 的判定(_enabled_skill_names)同一口径。
        skills = [s for s in settings_store.list_skills() if s["enabled"]]
        return _compressed_json(
            {
                "commands": [{"name": n, "desc": d} for n, d in COMMAND_LIST] + [
                    {"name": "goal", "desc": "在当前会话持续执行；无参数查进度，resume 接续，cancel 停止"},
                ],
                "skills": [{"name": s["name"], "desc": s["description"]} for s in skills],
            }
        )

    @staticmethod
    def _agy_handoff_available(key: str) -> bool:
        if (not config.WEB_AUTH_TOKEN or not key or key.startswith(("task:", "voice-chat:"))
                or not os.access(agy_trial.cli_binary(), os.X_OK)):
            return False
        if key.startswith("session:") and not session_store.session_binding(key):
            try:
                uuid.UUID(key.removeprefix("session:"))
            except ValueError:
                return False
        return agy_trial.accepts_session(key)

    @classmethod
    def _agy_native_available(cls, key: str) -> bool:
        return cls._agy_handoff_available(key)

    async def _agy_web_spec(self, key: str) -> dict:
        if not self._agy_native_available(key):
            return {"models": {}}
        return await agy_trial.native_spec_for_session(key)

    @_authed
    @_json_body
    async def _handle_agy_handoff(self, request: web.Request, body: dict) -> web.Response:
        from .. import agy_handoff

        if not config.WEB_AUTH_TOKEN or not os.access(agy_trial.cli_binary(), os.X_OK):
            return web.json_response({"error": "本机 Antigravity CLI 交接不可用"}, status=503)
        conv = body.get("conv") if isinstance(body, dict) else None
        if not isinstance(conv, str) or not conv or len(conv) > 160 or conv.startswith("local-"):
            return web.json_response({"error": "请先打开已归属 Agent 的会话"}, status=400)
        key = config.resolve_session_key("web", conv)
        if not self._agy_handoff_available(key):
            return web.json_response({"error": "请先打开已归属 Agent 的普通会话"}, status=400)
        try:
            owner = _bind_browser_session(key, body, bind=False)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        try:
            context = await asyncio.to_thread(agy_handoff.prepare, key, draft_owner=owner)
        except (OSError, ValueError):
            return web.json_response({"error": "无法准备此会话的 Agent 交接目录"}, status=400)
        if owner is not None and (binding := session_store.session_binding(key)):
            if binding.get("agent_id") != context["agent_id"]:
                return web.json_response({"error": "会话归属已变更，请重新准备 CLI 指令"}, status=409)
        return web.json_response(context, headers={"Cache-Control": "no-store"})

    # ── 订阅配额查询 ───────────────────────────────────────────────────────
    @_authed
    async def _handle_api_usage(self, request: web.Request) -> web.Response:
        """GET /api/usage — 查询当前模型的订阅配额(5h/7d 利用率+重置时间)。

        Antigravity 试用仅供 Web 使用，不进入常规模型供应商。
        """
        model = request.query.get("model")
        if model in ("agy-handoff", "agy-native") or agy_trial.is_trial_model(model):
            payload, status = await agy_trial.quota_usage(model)
            return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})
        payload, status = await providers.usage_for_model(model)
        return web.json_response(payload, status=status)

    # ── 运行数据面板 ───────────────────────────────────────────────────────
    @_authed
    async def _handle_stats(self, request: web.Request) -> web.Response:
        """GET /stats?range=7d|30d|all — 设置页「数据」面板的全部数据。

        聚合与增量 ETL 都在 gateway/stats.py,这里只做 HTTP 壳。首次调用要建库
        (扫一遍 ~/.claude 日志,约 20 秒),之后走增量、几百毫秒。
        """
        rng = request.query.get("range") or "30d"
        if rng not in ("7d", "30d", "all"):
            rng = "30d"
        try:
            data = await stats.payload(rng)
        except Exception as exc:  # 统计页挂了不该影响别的设置分区
            return web.json_response({"error": f"{type(exc).__name__}: {exc}"}, status=500)
        return web.json_response(data)

    # ── 语音转文字 ───────────────────────────────────────────────────────
    @_authed
    async def _handle_transcribe(self, request: web.Request) -> web.Response:
        """收手机录音 → 调阿里 DashScope 转成文字回给前端(填进输入框)。

        识别本体复用 voice/stt.py(与语音伴聊模式同一套阿里云实现,含转写后的
        口癖/同音字清洗),这里不再维护第二份协议实现——之前这里还留着切
        SenseVoice 前的旧代码(config.STT_MODEL 等属性已改名/删除),
        导致每次转写都直接 AttributeError、前端只能显示"没识别到内容"。
        """
        from ...voice import stt as voice_stt  # 懒加载,避免非语音场景也引入这个包

        if not config.DASHSCOPE_API_KEY:
            return web.json_response(
                {"error": "未配置语音转写:请在 .env 设 DASHSCOPE_API_KEY"},
                status=503,
            )
        t0 = time.monotonic()
        audio, filename, ctype = await voice_stt.read_audio(request)
        if not audio:
            return web.json_response({"error": "没收到音频"}, status=400)
        t1 = time.monotonic()
        text, error = await voice_stt.transcribe(audio, filename, ctype)
        t2 = time.monotonic()
        print(
            f"[transcribe] size={len(audio) / 1024:.1f}KB "
            f"recv={t1 - t0:.2f}s stt={t2 - t1:.2f}s total={t2 - t0:.2f}s",
            flush=True,
        )
        if text is None:
            return web.json_response({"error": error}, status=502)
        return web.json_response({"text": text})

    # ── 音频附件:上传即转写,AI 靠转写文字"解读" ────────────────────────────
    def _prune_pending_audio(self) -> None:
        """清掉超过 1 小时没被 /send 消费的挂起音频(选完文件但没发送/中途放弃)。"""
        cutoff = time.monotonic() - 3600
        stale = [k for k, v in self._pending_audio.items() if v[4] < cutoff]
        for k in stale:
            self._pending_audio.pop(k, None)

    @_authed
    async def _handle_upload_audio(self, request: web.Request) -> web.Response:
        """收音频文件 → 秒存暂存(只存不转写),返回 id 给前端;/send 时再现场转写。

        转写从上传挪到发送:上传只负责"文件到了",秒回不卡交互(转写失败也不会
        让用户干等);发送后由 /send 现场 await 转写(短音频 1~2s,会议录音几分钟),
        转写失败把错误文本拼进消息由模型回应——见 _handle_send。

        client_id(可选 query param):前端生成的幂等 key。大文件上传可能触发
        Cloudflare 524 超时但服务端已收到数据,前端用同一 client_id 调
        /check_upload 验证,避免重复上传。
        """
        client_id = request.query.get("client_id", "")
        if client_id and client_id in self._pending_audio:
            _, filename, _, text, _ = self._pending_audio[client_id]
            return web.json_response({"id": client_id, "filename": filename, "text": text})

        from ...voice import stt as voice_stt

        audio, filename, ctype = await voice_stt.read_audio(request)
        if not audio:
            return web.json_response({"error": "没收到音频"}, status=400)
        if len(audio) > config.AUDIO_MAX_BYTES:
            return web.json_response(
                {"error": f"音频超过 {config.AUDIO_MAX_BYTES // 1024 // 1024}MB 上限"},
                status=400,
            )
        self._prune_pending_audio()
        aid = client_id or uuid.uuid4().hex
        media_type = (ctype or "audio/mpeg").split(";")[0].strip() or "audio/mpeg"
        self._pending_audio[aid] = (audio, filename, media_type, "", time.monotonic())
        return web.json_response({"id": aid, "filename": filename, "text": ""})

    def _prune_pending_files(self) -> None:
        """清掉超过 1 小时没被 /send 消费的通用附件。"""
        cutoff = time.monotonic() - 3600
        stale = [k for k, v in self._pending_files.items() if v[3] < cutoff]
        for k in stale:
            self._pending_files.pop(k, None)

    @_authed
    async def _handle_upload_file(self, request: web.Request) -> web.Response:
        """接收任意类型文件并临时保存，实际兼容性留给模型/API 判断。"""
        client_id = request.query.get("client_id", "")
        if client_id and client_id in self._pending_files:
            _, filename, _, _ = self._pending_files[client_id]
            return web.json_response({"id": client_id, "filename": filename})

        reader = await request.multipart()
        part = await reader.next()
        while part is not None and part.name != "file":
            part = await reader.next()
        if part is None or not part.filename:
            return web.json_response({"error": "没收到文件"}, status=400)
        data = await part.read(decode=False)
        if not data:
            return web.json_response({"error": "文件为空"}, status=400)
        if len(data) > config.FILE_MAX_BYTES:
            return web.json_response(
                {"error": f"文件超过 {config.FILE_MAX_BYTES // 1024 // 1024}MB 上限"}, status=400
            )
        filename = part.filename
        media_type = (part.headers.get("Content-Type", "").split(";", 1)[0].strip()
                      or "application/octet-stream")
        self._prune_pending_files()
        file_id = client_id or uuid.uuid4().hex
        self._pending_files[file_id] = (data, filename, media_type, time.monotonic())
        return web.json_response({"id": file_id, "filename": filename})

    def _prune_pending_videos(self) -> None:
        """清掉超过 1 小时没被 /send 消费的视频(体积大,留着白占内存)。"""
        cutoff = time.monotonic() - 3600
        for k in [k for k, v in self._pending_videos.items() if v[3] < cutoff]:
            self._pending_videos.pop(k, None)

    @_authed
    async def _handle_upload_video(self, request: web.Request) -> web.Response:
        """接收一个视频文件暂存,/send 时只带 id 引用(同音频那条链路,不走 base64)。"""
        client_id = request.query.get("client_id", "")
        if client_id and client_id in self._pending_videos:
            _, filename, _, _ = self._pending_videos[client_id]
            return web.json_response({"id": client_id, "filename": filename})

        reader = await request.multipart()
        part = await reader.next()
        while part is not None and part.name != "video":
            part = await reader.next()
        if part is None or not part.filename:
            return web.json_response({"error": "没收到视频"}, status=400)
        data = await part.read(decode=False)
        if not data:
            return web.json_response({"error": "视频为空"}, status=400)
        if len(data) > config.VIDEO_MAX_BYTES:
            return web.json_response(
                {"error": f"视频超过 {config.VIDEO_MAX_BYTES // 1024 // 1024}MB 上限"},
                status=400,
            )
        filename = part.filename
        # 浏览器对 mov/m4v 给的 Content-Type 常常为空:回落 video/mp4,真正决定
        # 容器的是落盘时按文件名取的扩展名(见 memory/videos.py)
        media_type = (part.headers.get("Content-Type", "").split(";", 1)[0].strip()
                      or "video/mp4")
        self._prune_pending_videos()
        vid = client_id or uuid.uuid4().hex
        self._pending_videos[vid] = (data, filename, media_type, time.monotonic())
        return web.json_response({"id": vid, "filename": filename})

    @_authed
    async def _handle_check_upload(self, request: web.Request) -> web.Response:
        """轻量查询:前端上传大文件遭 Cloudflare 524 后,用 client_id 确认数据是否已到。"""
        client_id = request.query.get("client_id", "")
        if not client_id:
            return web.json_response({"error": "missing client_id"}, status=400)
        if client_id in self._pending_audio:
            _, filename, _, text, _ = self._pending_audio[client_id]
            return web.json_response({"id": client_id, "filename": filename, "text": text})
        if client_id in self._pending_files:
            _, filename, _, _ = self._pending_files[client_id]
            return web.json_response({"id": client_id, "filename": filename})
        if client_id in self._pending_videos:
            _, filename, _, _ = self._pending_videos[client_id]
            return web.json_response({"id": client_id, "filename": filename})
        return web.json_response({"error": "not found"}, status=404)

    @_authed
    async def _handle_audio(self, request: web.Request) -> web.StreamResponse:
        """回显某轮用户发的音频(落盘在 config.AUDIO_DIR);name 经白名单校验挡路径穿越。"""
        p = session_store.audio_path(request.query.get("name", ""))
        if p is None:
            return web.json_response({"error": "not found"}, status=404)
        return web.FileResponse(p, headers={"Cache-Control": "max-age=31536000, immutable"})

    async def _handle_video(self, request: web.Request) -> web.StreamResponse:
        """回放某轮视频(落盘在 config.VIDEOS_DIR);name 经白名单校验挡路径穿越。

        鉴权走 check_media_ticket:先认 X-Auth-Token 请求头,没有则验 URL 上那张
        【只对这一个文件名有效、12 小时过期】的票据——<video src> 带不了请求头,
        不给票据就只能整段 fetch 成 blob 才能播(全下完才起播、进度条也拖不动)。
        票据泄露的上限是那一个视频文件,跟"把全局口令放 query"不是一回事。

        FileResponse 自带 Range 支持:浏览器 preload="metadata" 只拉头部几百 KB
        (够渲染出首帧当封面),点播放才继续按需取,拖进度条也只取那一段。
        """
        name = request.query.get("name", "")
        if (g := check_media_ticket(request, "video", name)) is not None:
            return g
        p = session_store.video_path(name)
        if p is None:
            return web.json_response({"error": "not found"}, status=404)
        # preview=1:气泡内播放要低码率预览版(见 memory/videos.py);下载不带这个参数拿原片。
        # 正常情况前端只在预览版就绪后才请求它(见 _video_preview_url);万一没有(被删了等)
        # 就回原片顶上,且不许长缓存,免得这个 URL 以后永远拿不到预览版。
        if request.query.get("preview"):
            pv = session_store.video_preview_path(name)
            if pv is not None:
                return web.FileResponse(pv, headers={"Cache-Control": "max-age=31536000, immutable"})
            return web.FileResponse(p, headers={"Cache-Control": "no-store"})
        return web.FileResponse(p, headers={"Cache-Control": "max-age=31536000, immutable"})

    def _spawn_video_preview(self, name: str) -> None:
        """后台转预览版(事件循环对 task 只留弱引用,不存一份可能被中途回收)。

        转好后广播 video_preview 事件:页面上还没开始播的同一视频就地切到预览版
        (刚发出来的视频不用刷新页面也能用上)。
        """
        async def run() -> None:
            await session_store.ensure_video_preview(name)
            if pv := _video_preview_url(name):
                self._emit({"type": "video_preview", "name": name, "preview_url": pv})

        t = asyncio.create_task(run())
        self._video_preview_tasks.add(t)
        t.add_done_callback(self._video_preview_tasks.discard)

    @_authed
    async def _handle_history_outline(self, request: web.Request) -> web.Response:
        """定位条按页索引，正文仍由 /history?before= 按需加载。"""
        key = config.resolve_session_key("web", request.query.get("conv", "main"))
        try:
            before = int(request.query.get("before", ""))
        except ValueError:
            before = 0
        if not 0 < before < 2**63:
            return web.json_response({"error": "bad cursor"}, status=400)
        pages = await asyncio.to_thread(session_store.history_outline, key, before)
        response = _compressed_json({"pages": pages})
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @_authed
    async def _handle_history(self, request: web.Request) -> web.Response:
        conv = request.query.get("conv", "main")
        key = config.resolve_session_key("web", conv)
        before_raw = request.query.get("before")
        before_id = None
        if before_raw:
            try:
                before_id = int(before_raw)
            except ValueError:
                return web.json_response({"error": "bad cursor"}, status=400)
            if before_id <= 0:
                return web.json_response({"error": "bad cursor"}, status=400)
        turns = session_store.load_history(key, limit=40, **(
            {"before_id": before_id} if before_id is not None else {}
        ))
        _tag_cron_turns(turns)
        if turns and before_id is None:
            latest = turns[-1]
            latest["can_regenerate"] = _can_regenerate(key, latest["id"]) and bool(
                session_store.retry_text(key, latest["id"], _retry_model(key)))
        # 打开会话就把还缺预览版的视频排上队转,别等用户点播放才开始
        for name in _sign_history_videos(turns):
            self._spawn_video_preview(name)
        has_more = bool(turns) and len(turns) == 40 and session_store.has_history_before(
            key, turns[0]["id"]
        )
        # 重会话一包 JSON 有 300~500KB(gzip 后 70~145KB),跨境隧道 ~50KB/s 一趟要好几秒;
        # 而切会话大多是"回看",内容根本没变——加 ETag/304 协商,没变只回空包。
        # 前端零改动:fetch 走浏览器 HTTP 缓存,自动带 If-None-Match、304 时透明取缓存正文。
        checklist = session_store.load_checklist(key, session_store.get_sdk_session_id(key) or "")
        body = json.dumps({"turns": turns, "has_more": has_more, "checklist": checklist}, ensure_ascii=False).encode("utf-8")
        etag = f'"{hashlib.md5(body).hexdigest()}"'
        headers = {"Cache-Control": "no-cache", "ETag": etag}
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers=headers)
        resp = web.Response(body=body, content_type="application/json", headers=headers)
        resp.enable_compression()  # 源站→CF 边缘这段也压缩着走,别指望 CF 兜底
        return resp

    @_authed
    async def _handle_conv_documents(self, request: web.Request) -> web.Response:
        """返回本会话创建或编辑过的非 HTML 文档，供标题栏文档入口按需展示。"""
        conv = request.query.get("conv", "main")
        key = config.resolve_session_key("web", conv)
        # 只读含相关工具的事件，避免打开列表时加载整段会话正文和无关工具输出。
        turns = await asyncio.to_thread(session_store.load_document_events, key)
        return _compressed_json({"documents": _session_documents(turns)})

    @_authed
    async def _handle_turn_events(self, request: web.Request) -> web.Response:
        """按 turn id 单独取某一轮的完整过程时间线(工具卡片懒加载:点开才拉)。"""
        conv = request.query.get("conv", "main")
        try:
            turn_id = int(request.query.get("id", ""))
        except ValueError:
            return web.json_response({"error": "bad id"}, status=400)
        key = config.resolve_session_key("web", conv)
        events = session_store.load_turn_events(key, turn_id)
        # 一轮完整时间线(工具 input/preview/detail 全量)常达几十~几百 KB,是详情页
        # 加载的大头——必须压缩 + ETag/304,否则跨境隧道(实测 ~50KB/s)一趟要好
        # 几秒,表现为「点开工具卡转圈/加载不出来」(同 /history 的教训,2026-08-06)。
        body = json.dumps(
            {"events": events if events is not None else []}, ensure_ascii=False
        ).encode("utf-8")
        etag = f'"{hashlib.md5(body).hexdigest()}"'
        headers = {"Cache-Control": "no-cache", "ETag": etag}
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers=headers)
        resp = web.Response(body=body, content_type="application/json", headers=headers)
        resp.enable_compression()
        return resp

    @_authed
    @_json_body
    async def _handle_turn_regenerate(self, request: web.Request, body: dict) -> web.Response:
        """保留旧轮，服务端一次校验并入队；不让浏览器分两次提交。"""
        from ...core import task_runner
        from .. import clarify, web_bridge

        conv = str(body.get("conv") or "")
        turn_id = body.get("id")
        if not conv or type(turn_id) is not int:
            return web.json_response({"error": "缺少会话或轮次编号"}, status=400)
        key = config.resolve_session_key("web", conv)
        model = _retry_model(key)
        if not _can_regenerate(key, turn_id) or agy_trial.is_trial_model(model) or codex_native.is_native_model(model):
            return web.json_response({"error": "该轮不能在当前模型通道重试，请在原会话手动继续。"}, status=409)
        if (self.session_closing(key) or self.has_queued(key) or web_bridge.session_busy(key)
                or clarify.has_pending(key) or task_runner.session_busy(key)):
            return web.json_response({"error": "会话忙碌、待答或正在关闭，未重试。"}, status=409)
        user_text = session_store.retry_text(key, turn_id, model)
        if not user_text or is_command(user_text):
            return web.json_response({"error": "只能重试当前模型下最新的网页纯文本轮；其他轮次请手动继续。"}, status=409)
        segment = session_store.engine_context(key).get("segment")
        await self._ingest(conv, user_text, retry_turn=(turn_id, model, segment), manual_web=True)
        return web.json_response({"ok": True, "status": "queued"})

    @_authed
    async def _handle_image(self, request: web.Request) -> web.StreamResponse:
        """回显某轮用户发的图片(落盘在 config.IMAGES_DIR);name 经白名单校验挡路径穿越。

        ?thumb=1 时返回缩略图(首次访问懒生成并缓存,见 images.thumb_path)——聊天气泡
        默认只拉这份小图,点击放大时前端才再拉一次不带 thumb 的原图。
        """
        name = request.query.get("name", "")
        if request.query.get("thumb"):
            # 现生成缩略图是 CPU 活(大图 150~330ms),放事件循环里会把同时进来的
            # /history、搜索、SSE 全卡住——打开一个图多的新会话曾整页卡好几秒
            p = await asyncio.to_thread(session_store.thumb_path, name)
        else:
            p = session_store.image_path(name)
        if p is None:
            return web.json_response({"error": "not found"}, status=404)
        # 图片按内容寻址(文件名带 turn_id,内容不变)→ 长缓存,刷新不重复拉
        return web.FileResponse(p, headers={"Cache-Control": "max-age=31536000, immutable"})

    @_authed
    async def _handle_rename(self, request: web.Request) -> web.Response:
        body = await request.json()
        conv = str(body.get("conv") or "")
        title = (body.get("title") or "").strip()
        if conv and conv != "main" and title:
            session_store.set_title(config.resolve_session_key("web", conv), title)
        return web.json_response({"ok": True})

    @_authed
    async def _handle_conv_duplicate(self, request: web.Request) -> web.Response:
        """POST /conv/duplicate  {conv}  复制会话:内容全量搬到新会话,标题加「副本」。

        副本使用独立 session ID，继承归属，不继承后台任务或定时配置身份。
        返回 {conv: 新会话id, title: 新标题};前端据此刷新列表并打开副本。
        """
        body = await request.json()
        conv = str(body.get("conv") or "")
        if not conv:
            return web.json_response({"error": "missing conv"}, status=400)
        src_key = config.resolve_session_key("web", conv)
        source = _session_metadata({"key": src_key})
        if not source["agent_id"]:
            return web.json_response({"error": "原会话未绑定有效 Agent，无法复制"}, status=409)
        dst_key = config.new_session_key()
        from ...core import tasks

        title = tasks.conversation_title(src_key)
        # duplicate_session 自己插入 session_meta，复制完再绑定，附件仍走原有独立克隆。
        session_store.duplicate_session(src_key, dst_key, title + "副本")
        session_store.bind_session(dst_key, agent_id=source["agent_id"],
                                   project_hash=source["project_hash"])
        result = _session_metadata({"key": dst_key, "title": title + "副本"})
        return web.json_response(result)

    @_authed
    async def _handle_delete(self, request: web.Request) -> web.Response:
        body = await request.json()
        conv = str(body.get("conv") or "")
        if not conv or conv == "main":
            return web.json_response({"ok": True, "cleanup": []})
        key = config.resolve_session_key("web", conv)
        if self.session_closing(key):
            return web.json_response({"ok": False, "error": "会话正在删除或已删除"}, status=409)
        event = self._closing_sessions[key] = asyncio.Event()
        try:
            return await self._delete_session(body)
        finally:
            self._closing_sessions.pop(key, None)
            event.set()

    async def _delete_session(self, body: dict) -> web.Response:
        conv = str(body.get("conv") or "")
        cleanup = []
        if conv and conv != "main":
            key = config.resolve_session_key("web", conv)
            from ...cron import scheduler

            if any(config.resolve_session_key("web", j.get("conv") or f"task:{j['id']}") == key
                   for j in scheduler.load_jobs()):
                return web.json_response({"ok": False, "error": "会话仍绑定定时任务，请从定时任务入口删除"}, status=409)
            # 普通 web 会话与后台任务同样必须先停再删。否则旧 Agent 持有的
            # turn_id 会在 SQLite 复用后串写进新会话；超时则拒绝删除，不能假装已停。
            if self._cancel_and_wait_callback is not None:
                was_running, stopped = await self._cancel_and_wait_callback(key)
                if was_running and not stopped:
                    return web.json_response(
                        {"ok": False, "error": "回复仍在停止，请稍后再试"}, status=409
                    )
            from ...core import tasks as bg_tasks  # 懒加载

            row = bg_tasks.task_for_session(key)
            task_id = row["id"] if row else bg_tasks.task_id_from_session_key(key)
            if task_id is not None:
                from ...core import task_runner  # 懒加载

                # 任务还在排队/运行时先取消并等收尾写完,否则收尾 finish_turn
                # 会把刚删掉的会话又写回来(侧边栏出现"复活"的空壳任务)
                await task_runner.cancel_and_wait(task_id)
                current = bg_tasks.get(task_id)
                if current and current["status"] not in bg_tasks.TERMINAL_STATUSES:
                    return web.json_response({"ok": False, "error": "任务仍在停止，请稍后再试"}, status=409)
            from ...core import repository_cleanup, worktree
            from ...core.repository_locks import lease, lifecycle_lease, session_digest
            from ...memory import agents

            if session_store.get_chat_engine(key) == free_engine.FREE:
                owner_id = session_store.session_binding(key).get("agent_id")
                owner_id = owner_id if agents.valid_id(owner_id) else None
            else:
                try:
                    owner = agents.agent_for_session(key)
                except ValueError:
                    owner = None
                owner_id = owner["id"] if owner else None
            digest = session_digest(key)
            lock = lease(owner_id, digest, exclusive=True) if owner_id else nullcontext()
            try:
                with lifecycle_lease(digest), lock:
                    # 收尾期间禁止新执行或新建副本；回执写入失败时不删除会话绑定。
                    cleanup = await worktree.remove_worktree(key, locked_owner=owner_id) or []
                    await asyncio.to_thread(repository_cleanup.record_retained_session, key, cleanup)
                    logging.getLogger(__name__).info("会话删除，副本保留：%s %s", key, cleanup)
                    session_store.delete_session(key, prevent_web_revival=True)
            except BlockingIOError:
                return web.json_response({"ok": False, "error": "会话正在执行，请稍后重试"}, status=409)
            from ...tools import danger  # 懒加载:清「本次会话都允许」记忆

            danger.clear_session_approvals(key)
            self._outbox.discard_session(key)
            self._outbox_changed(conv)
        return web.json_response({"ok": True, "cleanup": cleanup})

    # ── 项目 Git 状态 ────────────────────────────────────────────────────
    def _conv_cwd(self, conv: str) -> str | None:
        """会话对应的项目工作目录;非项目会话(main/普通 web)返回 None。

        task: 等非项目 key 的会话 project_cwd_for 认不出(见 gateway/core.py),
        补 get_worktree 兜底——否则任务栏 git 状态会回退到 serve 进程目录,
        显示成主仓库分支而非任务自己的 worktree 分支。
        """
        key = config.resolve_session_key("web", conv)
        return config.project_cwd_for(key) or session_store.get_worktree(key)

    @_authed
    async def _handle_conv_git(self, request: web.Request) -> web.Response:
        """只返回当前会话使用的 Git 副本，不展示 Agent 的仓库候选。"""
        key = config.resolve_session_key("web", request.query.get("conv", ""))
        if key.startswith("session:") and not session_store.session_binding(key):
            return web.json_response({"is_project": False})  # 草稿还没有仓库副本
        return web.json_response(await git_status.session_repository_status(key))

    @_authed
    @_json_body
    async def _handle_conv_git_branch(self, request: web.Request, body: dict) -> web.Response:
        """在项目工作目录建并切到新分支(当前改动随之带过去)。"""
        name = (body.get("name") or "").strip()

        # 先确保该会话有独立 worktree,再在它自己的目录里建分支 —— 只影响本会话,不动别人。
        # Git 项目建 worktree 失败时拒绝操作，禁止 checkout 到主检出目录。
        key = config.resolve_session_key("web", str(body.get("conv") or ""))
        from ...core.repository_locks import lifecycle_lease, session_digest, session_lease

        try:
            with lifecycle_lease(session_digest(key)):
                if session_store.get_chat_engine(key) == free_engine.FREE:
                    return await self._create_session_branch(key, name)
                async with session_lease(key):
                    if self.session_closing(key):
                        return web.json_response({"error": "会话已删除或正在删除"}, status=409)
                    return await self._create_session_branch(key, name)
        except BlockingIOError:
            return web.json_response({"error": "仓库正在执行或检查，请稍后再建分支。"}, status=409)

    async def _create_session_branch(self, key: str, name: str) -> web.Response:
        from ...core import business_repositories, tasks, worktree

        if session_store.get_chat_engine(key) == free_engine.FREE:
            return web.json_response({"error": "自研聊天不操作仓库；请在 Claude SDK 任务中建立分支。"}, status=409)
        if not name or name.startswith("-") or " " in name:
            return web.json_response({"error": "分支名非法"}, status=400)
        task = tasks.task_for_session(key)
        root = (task or {}).get("cwd") or config.project_root_for(key)
        if not root or (task and task.get("execution_profile") == "review"):
            return web.json_response({"error": "该会话没有可写的项目目录"}, status=400)
        if not task and not session_store.get_worktree(key):
            try:
                if business_repositories.has_session_copy(key, root):
                    return web.json_response({"error": "已有本会话仓库副本；此按钮不能在该副本切分支，未另建工作树。"}, status=409)
            except (OSError, ValueError):
                return web.json_response({"error": "无法确认现有副本，未另建工作树。"}, status=409)
        cwd = (await worktree.ensure_worktree_for_task(root, task["id"]) if task
               else await worktree.ensure_worktree(key))
        if not cwd or Path(cwd).resolve() == Path(root).resolve():
            return web.json_response({"error": "无法准备独立工作树"}, status=503)
        if not await self._branch_checkout_matches(root, cwd):
            return web.json_response({"error": "工作树根目录不匹配"}, status=503)
        # 交给 git 兜底校验(拒绝 .. / ~ / 控制字符 / 已占用等)
        code, _, _ = await git_status.run_git(cwd, "check-ref-format", "--branch", name)
        if code != 0:
            return web.json_response({"error": f"分支名非法:{name}"}, status=400)
        session_store.set_conv_archived(key, False)
        code, _, err = await git_status.run_git(cwd, "checkout", "-b", name)
        if code != 0:
            return web.json_response({"error": err.strip() or "创建分支失败"}, status=400)
        info = await git_status.git_status(cwd)
        info.update(is_project=True, path=cwd, name=os.path.basename(root) or root, project_path=root)
        return web.json_response(info)

    @staticmethod
    async def _branch_checkout_matches(root: str, cwd: str) -> bool:
        # 已有的目录绑定也可能来自别的仓库，不能仅凭目录存在就写入。
        _, top, _ = await git_status.run_git(cwd, "rev-parse", "--show-toplevel")
        if not top.strip() or Path(top.strip()).resolve() != Path(cwd).resolve():
            return False
        args = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        code, current, _ = await git_status.run_git(cwd, *args)
        root_code, original, _ = await git_status.run_git(root, *args)
        return not code and not root_code and current.strip() == original.strip()

    # ── 设置:技能 / MCP ─────────────────────────────────────────────────
    @_authed
    async def _handle_chat_history(self, request: web.Request) -> web.Response:
        from ...memory import chats

        try:
            return web.json_response({"chats": chats.recent(request.query.get("agent_id", "general"), active=self._live.keys())})
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    @_authed
    @_json_body
    async def _handle_chat_open(self, request: web.Request, body: dict) -> web.Response:
        from ...memory import chats

        agent_id = body.get("agent_id", "general")
        if not isinstance(agent_id, str) or (body.get("conv") is not None and not isinstance(body["conv"], str)):
            return web.json_response({"error": "无效的聊天参数"}, status=400)
        try:
            if body.get("conv"):
                row = chats.select(str(body["conv"]), agent_id)
            else:
                row = chats.create(agent_id) if body.get("new") else chats.current(agent_id)
            return web.json_response(row)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    @_authed
    @_json_body
    async def _handle_conv_archive(self, request: web.Request, body: dict) -> web.Response:
        """POST /conv/archive  {conv, archived: bool}  设置会话归档状态。"""
        conv = (body.get("conv") or "").strip()
        if not conv:
            return web.json_response({"error": "缺少 conv"}, status=400)
        archived = bool(body.get("archived", True))
        force = bool(body.get("force", False))
        session_key = config.resolve_session_key("web", conv)
        from ...core.repository_locks import bound_session_lease

        try:
            with bound_session_lease(session_key) as owner_id:
                if self.session_closing(session_key):
                    return web.json_response({"ok": False, "error": "会话已删除或正在删除"}, status=409)
                if session_store.get_chat_engine(session_key) == free_engine.FREE:
                    return await self._set_isolated_archive(session_key, archived)
                if archived:
                    return await self._archive_sdk_session(session_key, force, owner_id)
                session_store.set_conv_archived(session_key, False)
                return web.json_response({"ok": True})
        except BlockingIOError:
            return web.json_response({"ok": False, "error": "仓库正在执行或检查，请稍后再操作。"}, status=409)

    async def _set_isolated_archive(self, session_key: str, archived: bool) -> web.Response:
        from ...core import repository_cleanup

        cleanup = repository_cleanup.isolated_inventory(session_key) if archived else []
        if cleanup:
            try:
                await asyncio.to_thread(repository_cleanup.record_retained_session, session_key, cleanup,
                                        archive_only=True)
            except (OSError, ValueError):
                return web.json_response({"ok": False, "error": "无法记录保留的仓库副本，未归档。"}, status=503)
        if self.session_closing(session_key):
            return web.json_response({"ok": False, "error": "会话已删除或正在删除"}, status=409)
        session_store.set_conv_archived(session_key, archived)
        if cleanup:
            return web.json_response({"ok": True, "warning": True, "cleanup": cleanup,
                                      "msg": repository_cleanup.ISOLATED_HOLD})
        return web.json_response({"ok": True, "cleanup": []})

    async def _archive_sdk_session(self, session_key: str, force: bool, owner_id: str | None) -> web.Response:
        # 归档只收起会话，开发副本统一交每日安全巡检，不绕过观察期和租约。
        from ...core import worktree

        dirty = await worktree.worktree_dirty_summary(session_key)
        cleanup = await worktree.preview_session_cleanup(session_key, locked_owner=owner_id)
        if self.session_closing(session_key):
            return web.json_response({"ok": False, "error": "会话已删除或正在删除"}, status=409)
        warning = bool(dirty) or any(row.get("need_confirm") for row in cleanup)
        if warning and not force:
            prefix = "该会话有未提交改动或未合并提交。" if dirty else "该会话有仓库副本将进入自动回收巡检。"
            return web.json_response({
                "ok": False, "need_confirm": True, "dirty": dirty,
                "msg": f"{prefix}{worktree.ARCHIVE_EXPIRY_NOTICE}",
            })
        session_store.set_conv_archived(session_key, True)
        logging.getLogger(__name__).info("会话归档，副本预览：%s %s", session_key, cleanup)
        if warning:
            return web.json_response({
                "ok": True, "warning": True, "dirty": dirty, "cleanup": cleanup,
                "msg": f"已归档，副本暂未回收。{worktree.ARCHIVE_EXPIRY_NOTICE}",
            })
        return web.json_response({"ok": True, "cleanup": cleanup})

    @_authed
    @_json_body
    async def _handle_conv_read(self, request: web.Request, body: dict) -> web.Response:
        """POST /conv/read  {conv}  用户已打开该会话,清零 pending_review 标记。"""
        conv = (body.get("conv") or "").strip()
        if not conv:
            return web.json_response({"error": "缺少 conv"}, status=400)
        session_key = config.resolve_session_key("web", conv)
        if "through_turn_id" in body:
            turn_id = body["through_turn_id"]
            if type(turn_id) is not int or turn_id < 0:
                return web.json_response({"error": "无效的已读消息编号"}, status=400)
            cleared = session_store.clear_pending_review_through(session_key, turn_id)
            return web.json_response({"ok": True, "cleared": cleared})
        session_store.set_pending_review(session_key, False)
        return web.json_response({"ok": True})

    @_authed
    async def _handle_prefs_get(self, request: web.Request) -> web.Response:
        """GET /prefs  返回用户偏好 JSON。"""
        return web.json_response(session_store.get_prefs())

    @_authed
    @_json_body
    async def _handle_prefs_set(self, request: web.Request, body: dict) -> web.Response:
        """POST /prefs  {key: value, ...}  批量写入用户偏好。"""
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be object"}, status=400)
        session_store.set_prefs(body)
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_pref_update(self, request: web.Request, body: dict) -> web.Response:
        """PATCH /prefs  只在旧值仍匹配时写入单个偏好。"""
        if not isinstance(body, dict) or set(body) != {"key", "expected", "value"}:
            return web.json_response({"error": "无效的偏好更新"}, status=400)
        key, expected, value = body["key"], body["expected"], body["value"]
        if (not isinstance(key, str) or not key.strip() or not isinstance(value, str)
                or (expected is not None and not isinstance(expected, str))):
            return web.json_response({"error": "无效的偏好更新"}, status=400)
        if not session_store.compare_and_set_pref(key, expected, value):
            return web.json_response({"current": session_store.get_prefs().get(key)}, status=409)
        return web.json_response({"ok": True})

    @_authed
    async def _handle_settings(self, request: web.Request) -> web.Response:
        """按页签读取配置；无 section 时保留旧客户端的完整快照。"""
        section = request.query.get("section")
        if section == "model_visibility":
            return web.json_response({"model_visibility": self._settings_model_visibility()})
        if section == "native_models":
            return web.json_response({"native_models": await self._settings_native_models()})
        if section is not None and section not in {"skills", "mcp", "models", "memory"}:
            return web.json_response({"error": "未知设置分区"}, status=400)
        data = {}
        if section in (None, "skills"):
            data["skills"] = {"mode": settings_store.skills_mode(),
                              "coding_mode": settings_store.coding_skills_mode(),
                              "items": settings_store.list_skills()}
        if section in (None, "mcp"):
            data["mcp"] = {"vococo_enabled": settings_store.vococo_enabled(),
                           "external": settings_store.list_external()}
        if section in (None, "models"):
            disabled = set(settings_store.list_disabled_models())
            # 与聊天模型面板同源，同时保留已隐藏模型和原始可编辑配置。
            choices = [
                {"id": model_id, "label": label, "group": group, "disabled": model_id in disabled,
                 **providers.model_configuration(model_id, MODEL_CHOICES)}
                for model_id, label, group in providers.available_models(MODEL_CHOICES, True)
            ]
            data["models"] = {
                "active": settings_store.get_web_default_model() or config.MODEL,
                "summaries": {m["id"]: providers.summary_state(m["id"]) for m in choices
                              if providers.summary_choices_for_model(m["id"])},
                "verbosities": {m["id"]: providers.verbosity_state(m["id"]) for m in choices
                                if providers.verbosity_choices_for_model(m["id"])},
                "choices": choices,
                "custom": settings_store.list_web_extra_models(),
                "providers": settings_store.list_web_providers(),
            }
            if section is None:
                data["models"]["builtin"] = choices
        if section in (None, "memory"):
            data["files"] = self._list_brain_files(memory_only=section == "memory")
        if section is None:
            data["brain_dir"] = str(config.AI_BRAIN_DIR)
        return web.json_response(data)

    @staticmethod
    def _settings_model_visibility() -> list[dict]:
        # 只管可见性，不让这个页面拉取接入地址、密钥和编辑参数。
        disabled = set(settings_store.list_disabled_models())
        names = settings_store.web_providers_raw()
        rows = []
        for mid, label, group in providers.available_models(MODEL_CHOICES, True):
            route = providers.model_provider_name(mid)
            source = names.get(route, {}).get("label") or route
            rows.append({"id": mid, "label": label, "group": group, "source": source,
                         "disabled": mid in disabled})
        return rows

    async def _settings_native_models(self) -> list[dict]:
        # 目录冷启动会联网探测；单独加载，不把常规模型设置卡在上游请求上。
        models = (await agy_trial.native_spec())["models"]
        disabled = settings_store.hidden_native_models(models)
        return [
            {"id": mid, "label": meta["label"], "group": "agy-native", "disabled": mid in disabled}
            for mid, meta in models.items()
        ]

    @_authed
    @_json_body
    async def _handle_settings_skill(self, request: web.Request, body: dict) -> web.Response:
        name = (body.get("name") or "").strip()
        if not name:
            return web.json_response({"error": "缺少 name"}, status=400)
        scope = body.get("scope", "general")
        if scope not in {"general", "coding"}:
            return web.json_response({"error": "scope 只能是 general 或 coding"}, status=400)
        settings_store.set_skill(
            name,
            enabled=body.get("enabled") if "enabled" in body else None,
            hidden=body.get("hidden") if "hidden" in body else None,
            scope=scope,
        )
        return web.json_response({
            "ok": True,
            "mode": settings_store.skills_mode(),
            "coding_mode": settings_store.coding_skills_mode(),
        })

    @_authed
    async def _handle_settings_skills_reset(self, request: web.Request) -> web.Response:
        settings_store.reset_skills()
        return web.json_response({"ok": True})

    @_authed
    async def _handle_settings_coding_skills_reset(self, request: web.Request) -> web.Response:
        settings_store.reset_coding_skills()
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_settings_mcp_vococo(self, request: web.Request, body: dict) -> web.Response:
        settings_store.set_vococo(bool(body.get("enabled")))
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_settings_mcp_external(self, request: web.Request, body: dict) -> web.Response:
        """增删改 / 开关外部 MCP server。action: add|update|remove|toggle。"""
        action = (body.get("action") or "").strip()
        name = (body.get("name") or "").strip()
        if not name:
            return web.json_response({"error": "缺少 name"}, status=400)
        if action == "remove":
            settings_store.remove_external(name)
            return web.json_response({"ok": True})
        if action == "toggle":
            settings_store.set_external_enabled(name, bool(body.get("enabled")))
            return web.json_response({"ok": True})
        # add / update:清洗校验收在 settings_store.upsert_external 内部
        err = settings_store.upsert_external(name, body)
        if err:
            return web.json_response({"error": err}, status=400)
        return web.json_response({"ok": True})

    @_authed
    @_json_body
    async def _handle_settings_model(self, request: web.Request, body: dict) -> web.Response:
        """增/改/删手动模型档位，或隐藏/恢复模型选择面板的任意候选。
        action: add(新增/编辑,id 相同即覆盖 label)|remove|toggle。

        add/remove 用来填"新模型发布了但代码还没跟上"的空窗；toggle 对内置档位、
        Kimi/Codex 等第三方模型一视同仁。旧客户端的 toggle_builtin 继续兼容。
        不用改代码、不用重启，下一次拉 /models(即刷新页面/切模型面板)就带上。
        """
        action = body.get("action", "add")
        model_id = body.get("id")
        if not isinstance(action, str) or action not in {"add", "remove", "toggle", "toggle_builtin"}:
            return web.json_response({"error": "不支持的模型操作"}, status=400)
        if not isinstance(model_id, str) or not model_id.strip():
            return web.json_response({"error": "缺少 id"}, status=400)
        model_id = model_id.strip()
        if action in {"toggle", "toggle_builtin"}:
            if agy_trial.is_native_model(model_id):
                available = (await agy_trial.native_spec())["models"]
            else:
                available = {item[0] for item in providers.available_models(MODEL_CHOICES, True)}
            if model_id not in available:
                return web.json_response({"error": "模型不存在"}, status=404)
            settings_store.set_model_disabled(model_id, bool(body.get("disabled")))
            return web.json_response({"ok": True})
        if action == "remove":
            settings_store.remove_web_extra_model(model_id)
            return web.json_response({"ok": True})
        if agy_trial.is_native_model(model_id) or agy_trial.is_trial_model(model_id):
            return web.json_response({"error": "Antigravity 型号由上游提供，只能显示或隐藏"}, status=400)
        err = self._save_model_configuration(model_id, body)
        if err:
            return web.json_response({"error": err}, status=400)
        return web.json_response({"ok": True})

    @staticmethod
    def _save_model_configuration(model_id: str, body: dict) -> str | None:
        provider = body.get("provider")
        if (isinstance(provider, str) and provider and model_id.startswith("claude-")
                and model_id not in dict(MODEL_CHOICES)):
            choice = providers.model_choice_for_provider(model_id, provider)
            if choice:
                model_id = choice[0]
        try:
            err = providers.validate_model_provider(model_id, provider, MODEL_CHOICES)
        except ValueError as exc:
            return str(exc)
        if err:
            return err
        group = ""
        if provider is not None:
            choice = providers.model_choice_for_provider(model_id, provider)
            group = choice[2] if choice else "anthropic"
        return settings_store.upsert_web_extra_model(
            model_id, body.get("label", ""), provider=provider, group=group, order=body.get("order"),
            **{key: body[key] for key in ("context_window", "effort_levels") if key in body},
        )

    @_authed
    @_json_body
    async def _handle_settings_provider(self, request: web.Request, body: dict) -> web.Response:
        """新增/删除设置页手动加的第三方服务商。action: add|remove。

        直接落 web_settings.json,同样不用重启——providers.py 每次都现读现并。
        """
        action = (body.get("action") or "add").strip()
        name = (body.get("name") or "").strip()
        if not name:
            return web.json_response({"error": "缺少服务商名称"}, status=400)
        if action == "remove":
            settings_store.remove_web_provider(name)
            return web.json_response({"ok": True})
        err = settings_store.upsert_web_provider(name, body)
        if err:
            return web.json_response({"error": err}, status=400)
        return web.json_response({"ok": True})

    # ── 设置:记忆 / AGENTS.md 文件读写(限定在 AI_BRAIN 内)──────────────
    def _list_brain_files(self, *, memory_only: bool = False) -> list[dict]:
        """列出可编辑的长期记忆 / 人设文件(全部在 AI_BRAIN 下)。"""
        root = config.AI_BRAIN_DIR
        out: list[dict] = []
        # 固定文件:AGENTS.md(人设) + MEMORY.md(索引) + USER.md(画像)
        if not memory_only:
            out.append({"rel": "AGENTS.md", "group": "agents"})
        out.append({"rel": "MEMORY.md", "group": "memory"})
        out.append({"rel": "USER.md", "group": "memory"})
        mem_dir = root / "memory"
        try:
            for p in sorted(mem_dir.glob("*.md"), key=lambda x: x.name.lower()):
                out.append({"rel": f"memory/{p.name}", "group": "memory"})
        except OSError:
            pass
        for f in out:
            f["exists"] = (root / f["rel"]).is_file()
        return out

    def _safe_brain_path(self, rel: str) -> Path | None:
        """把前端传的相对路径解析到 AI_BRAIN 内,越界 / 非 .md 一律拒绝。"""
        rel = (rel or "").strip().lstrip("/")
        if not rel or not rel.endswith(".md"):
            return None
        root = config.AI_BRAIN_DIR.resolve()
        try:
            target = (root / rel).resolve()
        except (OSError, ValueError):
            return None
        if target != root and root not in target.parents:
            return None  # 目录穿越,拒
        return target

    @_authed
    async def _handle_file_read(self, request: web.Request) -> web.Response:
        target = self._safe_brain_path(request.query.get("rel", ""))
        if target is None:
            return web.json_response({"error": "非法路径"}, status=400)
        try:
            content = target.read_text(encoding="utf-8") if target.is_file() else ""
        except OSError:
            return web.json_response({"error": "读取失败"}, status=500)
        return web.json_response({"rel": request.query.get("rel", ""), "content": content})

    @_authed
    @_json_body
    async def _handle_file_save(self, request: web.Request, body: dict) -> web.Response:
        rel = (body.get("rel") or "").strip()
        target = self._safe_brain_path(rel)
        if target is None:
            return web.json_response({"error": "非法路径"}, status=400)
        # 只允许改已存在文件,或在 memory/ 下新建;别的地方不给凭空造文件
        if not target.is_file() and not rel.lstrip("/").startswith("memory/"):
            return web.json_response({"error": "只能新建 memory/ 下的文件"}, status=400)
        content = body.get("content")
        if not isinstance(content, str):
            return web.json_response({"error": "content 必须是字符串"}, status=400)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError:
            return web.json_response({"error": "写入失败"}, status=500)
        return web.json_response({"ok": True})

    # ── 文档预览分屏(右侧滑出,见 web_static/index.html 的 openDocPreview)──────
    def _doc_preview_bounds(self, conv_root: str, conv: str = "") -> list[Path]:
        """/doc/preview 按会话运行目录、所属 Agent 成果目录、HOME/AI_BRAIN 兜底。
        HOME 兜底,而不是死磕会话 cwd/AI_BRAIN 这种
        短名单——这台机器是单用户私人助理,agent 本来就能用 Bash/Write 碰到 HOME 下任何
        文件(Desktop/Documents/随便哪个项目),白名单卡太窄只会把大多数真实路径挡在外面,
        误报成"文件不存在"(2026-07-30 用户反馈基本没有能预览成功的例子)。这里加一道
        "不能越出 HOME"就是全部的额外防护,不是也没必要比 agent 自身权限更严。
        AI_BRAIN 单独列进来是防它被配到 HOME 之外(.env 里 AI_BRAIN_DIR 覆盖成别处)。
        """
        from ...memory import agents

        roots = [Path(conv_root)]
        agent = agents.agent_for_session(config.resolve_session_key("web", conv)) if conv else None
        # 业务运行目录与正式成果目录分离，相对交付链接必须精确尝试所属 Agent 的成果目录。
        if agent and agent["id"] != agents.GENERAL_ID:
            roots.append(Path(agent.get("output_dir") or agent["workdir"]).expanduser())
        bounds = [p.resolve() for p in [*roots, Path.home(), config.AI_BRAIN_DIR]]
        seen: set[Path] = set()
        out: list[Path] = []
        for b in bounds:
            if b not in seen:
                seen.add(b)
                out.append(b)
        return out

    def _fuzzy_doc_path(self, base: Path, rel_parts: tuple[str, ...]) -> Path | None:
        """直接拼接找不到时的兜底:在 base 下找"路径末尾几段跟 rel_parts 一样"的文件。
        典型场景是 AI 提到项目文件时把包名前缀说漏了(比如把 vococo/memory/images.py
        说成 memory/images.py)——人一看就知道该是哪个文件,这里做同样的事。候选不止一个
        时选路径最短(离 base 最近)的那个,只是个启发式,不保证猜对;猜不到才是真的
        "文件不存在"。仍然是只读、只在 base 内部搜索,不改变安全边界。
        """
        n = len(rel_parts)
        if n < 2:
            return None  # 只有孤零零一个文件名(没有目录段可"丢")→ 太容易撞同名文件,不猜
        scanned = 0
        best: Path | None = None
        best_depth = 10**9
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if d not in _DOC_SEARCH_SKIP_DIRS and not d.startswith(".")]
            for name in filenames:
                scanned += 1
                if scanned > _DOC_SEARCH_MAX_SCAN:
                    return best
                parts = (Path(dirpath) / name).relative_to(base).parts
                if len(parts) >= n and parts[-n:] == rel_parts and len(parts) < best_depth:
                    best = Path(dirpath) / name
                    best_depth = len(parts)
        return best

    def _project_prefixed_doc_path(self, bounds: list[Path], rel: Path) -> Path | None:
        """兼容 AI 把成果根目录名也写进相对链接，不向根目录外查找。"""
        if len(rel.parts) < 2 or ".." in rel.parts:
            return None
        fallback_roots = {Path.home().resolve(), config.AI_BRAIN_DIR.resolve()}
        for base in bounds:
            if base in fallback_roots or rel.parts[0] != base.name:
                continue
            try:
                target = base.joinpath(*rel.parts[1:]).resolve()
                if base in target.parents and target.is_file():
                    return target
            except (OSError, ValueError):
                continue
        return None

    def _resolve_doc_path(self, conv_root: str, rel: str, conv: str = "") -> Path | None:
        """把前端传的路径(相对或绝对)解析成真实文件路径,越界(见 _doc_preview_bounds)拒绝。
        相对路径依次按候选根目录展开,哪个真存在就用哪个——AI 给的相对路径可能是相对会话
        cwd,也可能是相对 AI_BRAIN(比如 "00-inbox/x.md" 这种收件箱惯例)。直接拼接全部落空
        再退到 _fuzzy_doc_path 按路径尾部兜底搜一遍。
        """
        rel = (rel or "").strip()
        if not rel:
            return None
        # 聊天里的 file URI 不是磁盘路径；只解码一次，再走原有边界校验。
        if rel.lower().startswith("file:"):
            try:
                uri = urlsplit(rel)
                if not rel.lower().startswith("file:///") or uri.netloc or uri.query or uri.fragment:
                    return None
                rel = unquote(uri.path, errors="strict")
            except (ValueError, UnicodeError):
                return None
            if not rel.startswith("/") or rel.startswith("//") or "\\" in rel or "\x00" in rel:
                return None
        bounds = self._doc_preview_bounds(conv_root, conv)
        p = Path(rel)
        if p.is_absolute():
            try:
                target = p.resolve()
            except (OSError, ValueError):
                return None
            return target if any(target == b or b in target.parents for b in bounds) else None
        for base in bounds:
            try:
                target = (base / p).resolve()
            except (OSError, ValueError):
                continue
            if target != base and base not in target.parents:
                continue  # rel 里带 ../.. 跳出了这个候选根,换下一个候选根试
            if target.is_file():
                return target
        # 完整相对路径全部落空后才兼容项目前缀，避免覆盖真实同名子目录里的文件。
        prefixed = self._project_prefixed_doc_path(bounds, p)
        if prefixed is not None:
            return prefixed
        for base in bounds:
            found = self._fuzzy_doc_path(base, p.parts)
            if found is not None:
                return found
        return None

    async def _local_html_card(self, request: web.Request) -> web.Response:
        from ...tools.html_preview import local_html_path, read_snapshot

        root = self._conv_cwd(request.query.get("conv", ""))
        if not root:
            return web.json_response({"error": "当前会话没有可用工作目录，无法读取 HTML。"}, status=403)
        try:
            path = local_html_path(request.query.get("path", ""))
            source = await read_snapshot(path, cwd=root, allow_external=False)
        except FileNotFoundError:
            return web.json_response({"error": "HTML 文件不存在，请确认文件位置后重试。"}, status=404)
        except PermissionError as exc:
            return web.json_response({"error": str(exc) or "无权读取 HTML 文件。"}, status=403)
        except UnicodeError:
            return web.json_response({"error": "HTML 必须是 UTF-8 文本。"}, status=422)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=422)
        except OSError:
            return web.json_response({"error": "HTML 读取失败：文件不可读或路径包含软链接。"}, status=403)
        return web.json_response({"id": hashlib.sha256(source.encode()).hexdigest(),
                                  "html": source, "title": Path(path).name},
                                 headers={"Cache-Control": "no-store"})

    @_authed
    async def _handle_doc_preview(self, request: web.Request) -> web.Response:
        if request.query.get("format") == "html-card":
            return await self._local_html_card(request)
        root = self._conv_cwd(request.query.get("conv", "")) or os.getcwd()
        # 模糊兜底可能要 os.walk 扫大几千个文件(_DOC_SEARCH_MAX_SCAN),丢进线程池——
        # 这是单进程 server,同一个 event loop 还扛着其他会话的 SSE 长连接,同步扫盘会
        # 把大伙都卡住(实测最坏情况 1.6s+,足够让人感觉到卡顿)。
        target = await asyncio.to_thread(
            self._resolve_doc_path, root, request.query.get("path", ""), request.query.get("conv", ""))
        if target is None or not target.is_file():
            return web.json_response({"error": "文件不存在或路径越界"}, status=404)
        try:
            size = target.stat().st_size
        except OSError:
            return web.json_response({"error": "读取失败"}, status=500)
        from ..office_preview import EXTENSIONS, MAX_BYTES, office_response

        is_office = target.suffix.lower() in EXTENSIONS
        limit = MAX_BYTES if is_office else _DOC_PREVIEW_MAX
        if size > limit:
            return web.json_response({"error": f"文件太大(超过 {limit // 1024 // 1024}MB),暂不支持预览"}, status=413)
        try:
            data = await asyncio.to_thread(target.read_bytes)
        except OSError:
            return web.json_response({"error": "读取失败"}, status=500)
        if request.query.get("format") == "office":
            return await office_response(target.name, data)
        ctype, _ = mimetypes.guess_type(target.name)
        resp = web.Response(body=data, headers={"Cache-Control": "no-cache"})
        resp.content_type = ctype or "text/plain"
        if resp.content_type.startswith("text/") or resp.content_type == "application/json":
            resp.charset = "utf-8"
        return resp

    # ── PWA 静态资源 + 推送订阅 ──────────────────────────────────────────
    def _static_file(
        self,
        name: str,
        content_type: str,
        extra_headers: dict | None = None,
        request: web.Request | None = None,
        compress: bool = False,
    ) -> web.Response:
        """读 web_static 下的文件返回;缺失给 404。这些是公开资源(浏览器不带 token 取)。

        传入 request 时带 ETag/304 协商:内容没变回 304 空包,省一趟跨境正文传输
        (走隧道实测带宽只有 ~50KB/s,78KB 的 CSS 整传要 1.5s+)。文本类资源再开
        compress=True 让源站 gzip——隧道「源站→CF 边缘」这一段也压缩着走。
        """
        try:
            data = (_STATIC / name).read_bytes()
        except OSError:
            return web.Response(status=404, text="not found")
        headers = {"Cache-Control": "no-cache"}
        if extra_headers:
            headers.update(extra_headers)
        if request is not None:
            etag = f'"{hashlib.md5(data).hexdigest()}"'
            headers["ETag"] = etag
            if request.headers.get("If-None-Match") == etag:
                return web.Response(status=304, headers=headers)
        resp = web.Response(body=data, content_type=content_type, headers=headers)
        if compress:
            resp.enable_compression()
        return resp

    async def _handle_manifest(self, request: web.Request) -> web.Response:
        # 几乎不改,允许 CDN 边缘缓存 1 小时,省一趟跨境回源(2026-07-21)
        return self._static_file(
            "manifest.json",
            "application/manifest+json",
            {"Cache-Control": "public, max-age=3600"},
            request=request,
            compress=True,
        )

    async def _handle_sw(self, request: web.Request) -> web.Response:
        # Service-Worker-Allowed: / 让 sw 能控整站;no-cache 保证改动能刷新
        return self._static_file(
            "sw.js", "text/javascript", {"Service-Worker-Allowed": "/"},
            request=request, compress=True,
        )

    def _versioned_static(
        self, request: web.Request, name: str, content_type: str
    ) -> web.Response:
        """CSS/JS 双轨缓存策略(2026-07-23 提速):

        - index.html 里的引用被 _handle_index 改写成 /xxx?v=<内容哈希>,带 v 的请求
          返回 immutable 一年——URL 即版本,内容一变 URL 就变,CF 边缘和浏览器都能
          长缓存直接命中,不再跨境回源(此前 CF 对 css/js 套默认 4h TTL,既可能改了
          4 小时不生效,过期后又整文件重传)。
        - 不带 v 的裸请求(直接开 URL 调试等)维持 no-cache+ETag 协商。
        """
        immutable = bool(request.query.get("v"))
        headers = (
            {"Cache-Control": "public, max-age=31536000, immutable"} if immutable else None
        )
        return self._static_file(
            name, content_type, headers, request=request, compress=True
        )

    async def _handle_styles(self, request: web.Request) -> web.Response:
        # 2026-07-23 从 index.html 内联 <style> 拆出
        return self._versioned_static(request, "styles.css", "text/css")

    async def _handle_mascot_styles(self, request: web.Request) -> web.Response:
        # 小幽像素组件样式和主样式同走版本化缓存，避免 PWA 缓存到旧页面后 404。
        return self._versioned_static(request, "mascot.css", "text/css")

    async def _handle_library_styles(self, request: web.Request) -> web.Response:
        return self._versioned_static(request, "library.css", "text/css")

    async def _handle_tool_card_js(self, request: web.Request) -> web.Response:
        # 2026-07-23 从 index.html 内联 <script> 拆出(工具卡片渲染那一段)
        return self._versioned_static(request, "tool-card.js", "text/javascript")

    async def _handle_app_js(self, request: web.Request) -> web.Response:
        # 2026-08-14 前端模块化拆出的功能 JS(app-core/sidebar/voice 等),同走双轨缓存;
        # 路由正则已把 name 限定在 _VERSIONED_ASSETS 白名单内,无路径穿越面。
        return self._versioned_static(request, request.match_info["name"], "text/javascript")

    async def _handle_favicon(self, request: web.Request) -> web.Response:
        # 跟 vococo-mark.svg 同口径:允许 CDN 边缘缓存 1 天,省跨境回源;
        # 换标后最多 1 天内生效,可接受(2026-07-21,此前是 no-cache 强制每次回源)
        return self._static_file(
            "favicon.ico",
            "image/x-icon",
            {"Cache-Control": "public, max-age=86400"},
            request=request,
        )

    async def _handle_mark(self, request: web.Request) -> web.Response:
        # 自适应深浅的 SVG favicon(内嵌 prefers-color-scheme);现代浏览器优先用它,旧的回退 PNG
        return self._static_file(
            "vococo-mark.svg",
            "image/svg+xml",
            {"Cache-Control": "public, max-age=86400"},
            request=request,
            compress=True,
        )

    # ── 发布页(公开可取,给 skill vococo-web-publish 用)────────────────────
    def _safe_published_path(self, rel: str) -> Path | None:
        """把 /pub/<rel> 解析到 config.PUBLISHED_DIR 内;越界 / 隐藏路径段一律拒绝。

        目录请求(含空路径)补 index.html,方便发多文件的小站点。
        """
        rel = (rel or "").strip().lstrip("/")
        if any(part.startswith(".") for part in rel.split("/") if part):
            return None  # 挡隐藏文件(.env 之类误放进去也取不到)
        root = config.PUBLISHED_DIR.resolve()
        try:
            target = root
            for part in Path(rel).parts:
                target = target / part
                if target.is_symlink():
                    return None
            if target.is_dir():
                target = target / "index.html"
            if target.is_symlink():
                return None
            target = target.resolve()
        except (OSError, ValueError, RuntimeError):
            return None
        if target != root and root not in target.parents:
            return None  # 补首页后仍需校验,不能借软链接越过发布边界。
        return target

    async def _handle_publish(self, request: web.Request) -> web.StreamResponse:
        """把 data/published/ 下的文件原样公开served;丢文件进去即生效,不用加路由、不用重启。

        无口令、无 _guard——发布页本来就是要给没登录的人打开的链接。安全靠 _PUBLISH_CSP
        的 sandbox 兜底(见其定义处注释),而非鉴权。"""
        target = self._safe_published_path(request.match_info.get("path", ""))
        if target is None or not target.is_file():
            return web.Response(status=404, text="not found")
        # 判断是否走宽松 CSP:相对路径精确命中 _APP_PUBLISH_PATHS,或目录前缀命中
        # _APP_PUBLISH_DIRS(多文件站点需要 fetch 同目录资源,sandbox opaque origin 会拦)。
        pub_root = config.PUBLISHED_DIR.resolve()
        try:
            rel = target.resolve().relative_to(pub_root).parts
        except ValueError:
            rel = ()
        use_app_csp = (
            "/".join(rel) in _APP_PUBLISH_PATHS
            or (len(rel) >= 2 and rel[0] in _APP_PUBLISH_DIRS)
        )
        return web.FileResponse(
            target,
            # X-Frame-Options 显式设成 SAMEORIGIN(不能不设——中间件 _security_mw 用 setdefault
            # 补 DENY,不设就会跟上面放宽的 frame-ancestors 'self' 打架,预览面板照样空白)。
            headers={
                "Cache-Control": "no-cache",
                "Content-Security-Policy": (
                    _APP_PUBLISH_CSP if use_app_csp else _PUBLISH_CSP
                ),
                "X-Frame-Options": "SAMEORIGIN",
            },
        )

    # ── 签到页同步 API(给 /pub 下的发布页用)────────────────────────────────
    def _checkin_path(self, name: str) -> Path:
        """把 API 名映射到 data/checkin/<name>.json;只允许字母数字_-。"""
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", name or "default")
        if not safe:
            safe = "default"
        p = config.DATA_DIR / "checkin"
        p.mkdir(parents=True, exist_ok=True)
        return p / f"{safe}.json"

    async def _handle_checkin_get(self, request: web.Request) -> web.Response:
        """GET /api/checkin/{name}  返回当前签到状态。"""
        path = self._checkin_path(request.match_info.get("name", ""))
        if not path.is_file():
            return web.json_response({"checked": {}})
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return web.json_response({"checked": {}})
        return web.json_response(data)

    @_json_body
    async def _handle_checkin_post(self, request: web.Request, body: dict) -> web.Response:
        """POST /api/checkin/{name}  {checked: {"姓名": bool}} 保存签到状态。"""
        path = self._checkin_path(request.match_info.get("name", ""))
        try:
            path.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        except OSError:
            return web.json_response({"error": "save failed"}, status=500)
        return web.json_response({"ok": True})

    # 只放行这几个图标名,防目录穿越
    _ICONS = {"icon-192", "icon-512", "icon-maskable-512", "apple-touch-icon"}

    async def _handle_icon(self, request: web.Request) -> web.Response:
        name = request.match_info.get("name", "")
        if name not in self._ICONS:
            return web.Response(status=404, text="not found")
        # 同 favicon:换标 1 天内生效换取免跨境回源(2026-07-21)
        return self._static_file(
            f"{name}.png",
            "image/png",
            {"Cache-Control": "public, max-age=86400"},
            request=request,
        )

    # ── 事件触发:外部 Webhook 入口(见 cron/events.py)──────────────────────
    # 不走 Web 登录口令(外部系统拿不到),改用每个任务自己的 secret:?key= 或请求头
    # X-Vococo-Key。只接受已启用的 webhook 型任务;请求体 ≤64KB,当作事件数据进缓冲,
    # 同一任务 60 秒内的多次请求会合并成一次运行。
    async def _handle_hook(self, request: web.Request) -> web.Response:
        from ...cron import events, scheduler

        job_id = request.match_info.get("job_id", "")
        job = next((j for j in scheduler.load_jobs() if j.get("id") == job_id), None)
        sch = (job or {}).get("schedule") or {}
        if job is None or sch.get("kind") != "webhook" or not job.get("enabled"):
            return web.json_response({"error": "not found"}, status=404)
        key = request.query.get("key") or request.headers.get("X-Vococo-Key", "")
        if not key or not hmac.compare_digest(str(key), str(sch.get("secret") or "")):
            return web.json_response({"error": "forbidden"}, status=403)
        raw = await request.content.read(events.WEBHOOK_MAX_BYTES + 1)
        if len(raw) > events.WEBHOOK_MAX_BYTES:
            return web.json_response({"error": "payload too large"}, status=413)
        text = raw.decode("utf-8", errors="replace").strip()
        ctype = request.headers.get("Content-Type", "")
        events.submit(job_id, f"Webhook 请求(Content-Type: {ctype or '无'}):\n{text or '(空)'}")
        return web.json_response({"ok": True, "queued": True}, status=202)

    # ── 安全:永久审批规则 / 审批记录(设置页「安全」页签)──────────────────────
    @_authed
    async def _handle_security(self, request: web.Request) -> web.Response:
        from ...memory import approvals

        decision = request.query.get("decision", "")
        return web.json_response({
            "rules": approvals.list_rules(),
            "audit": approvals.list_audit(limit=300, decision=decision),
            "decisions": approvals.DECISIONS,
        })

    @_authed
    @_json_body
    async def _handle_security_rule_delete(self, request: web.Request, body: dict) -> web.Response:
        from ...memory import approvals

        if not approvals.delete_rule(str((body or {}).get("id", ""))):
            return web.json_response({"error": "规则不存在"}, status=404)
        return web.json_response({"ok": True})

    # ── Agent(见 memory/agents.py):项目的升级版,和「项目」「定时」tab 并存 ─────────────
    @_authed
    async def _handle_agents(self, request: web.Request) -> web.Response:
        from ...cron import scheduler
        from ...memory import _db, agents

        # 定时配置仍在主线程短读，避免工作线程持调度锁时卡住同步的管理接口。
        jobs = scheduler.load_jobs()
        session_store._conn()

        def read():
            # 路径解析和简介文件读取不能挡住其他侧栏请求或 SSE。
            with _db.read_connection():
                items = agents.list_agents()
                for a in items:
                    a["task_count"] = sum(1 for j in jobs if j.get("agent_id") == a["id"])
                    a.update(agents.brief(a["id"]))
                return _compressed_json({"agents": items})

        return await asyncio.to_thread(read)

    @_authed
    @_json_body
    async def _handle_agent_create(self, request: web.Request, body: dict) -> web.Response:
        from ...memory import agents

        body = body or {}
        try:
            a = agents.create(str(body.get("name") or ""), (body.get("path") or "").strip() or None)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"agent": a})

    @_authed
    async def _handle_agent_lark_profiles(self, request: web.Request) -> web.Response:
        from ...core import lark_accounts
        from ...memory import agents

        agent_id = request.query.get("id")
        if agent_id is not None and not agents.valid_id(agent_id):
            return web.json_response({"error": "Agent 不存在"}, status=404)
        try:
            accounts = await asyncio.to_thread(lark_accounts.inventory)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=503)
        bindings = (agents.read_lark_profiles(agent_id) or []) if agent_id else []
        changed = [r["profile"] for r in bindings if accounts.get(r["profile"], {}).get("identity") != r["identity"]]
        return web.json_response({"profiles": [
            {**{key: row[key] for key in ("profile", "label", "available")}, "version": row["identity"]}
            for row in accounts.values()
        ], "changed": changed, "write_enabled": True},
                                 headers={"Cache-Control": "no-store"})

    @_authed
    @_json_body
    async def _handle_agent_update(self, request: web.Request, body: dict) -> web.Response:
        from ...memory import agents

        body = body or {}
        try:
            # skills / mcp / model / disallowed_tools:键不出现 = 不动;值为 null = 改回跟随全局
            lists = {k: body[k] for k in agents.RUNTIME_KEYS if k in body}
            if "repositories" in body:
                lists["repositories"] = body["repositories"]
            if "lark_profiles" in body:
                if "lark_expected" not in body:
                    raise ValueError("保存飞书绑定前请先加载当前设置。")
                lists.update(lark_profiles=body["lark_profiles"], lark_expected=body["lark_expected"],
                             lark_versions=body.get("lark_versions"))
            a = await asyncio.to_thread(
                agents.update, str(body.get("id") or ""),
                name=body.get("name"), avatar=body.get("avatar"), links=body.get("links"),
                permission=body.get("permission"), **lists,
            )
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if a is None:
            return web.json_response({"error": "Agent 不存在"}, status=404)
        return web.json_response({"agent": a})

    @_authed
    @_json_body
    async def _handle_agent_delete(self, request: web.Request, body: dict) -> web.Response:
        """删 Agent:名下定时任务停用、项目记录隐藏、家目录归档到 .deleted/(软删,可回滚)。"""
        from ...memory import agents

        body = body or {}
        try:
            result = await agents.delete_and_stop(str(body.get("id") or ""))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response({"ok": True, **result})

    @_authed
    async def _handle_agent_doc(self, request: web.Request) -> web.Response:
        from ...memory import agents

        aid, name = request.query.get("id", ""), request.query.get("name", "AGENT.md")
        if agents.get(aid) is None:
            return web.json_response({"error": "Agent 不存在"}, status=404)
        try:
            return web.json_response({"name": name, "text": agents.read_doc(aid, name)})
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    @_authed
    @_json_body
    async def _handle_agent_doc_save(self, request: web.Request, body: dict) -> web.Response:
        from ...memory import agents

        body = body or {}
        aid = str(body.get("id") or "")
        if agents.get(aid) is None:
            return web.json_response({"error": "Agent 不存在"}, status=404)
        name = str(body.get("name") or "")
        try:
            agents.write_doc(aid, name, str(body.get("text") or ""))
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        # 目标一写上 → 自动挂每周复盘(闭环的「复盘」一环,已挂过就不重复)
        job = agents.ensure_goal_review(aid) if name == "GOAL.md" else None
        return web.json_response({"ok": True, "review_job": job["id"] if job else None})

    @_authed
    async def _handle_agent_goal(self, request: web.Request) -> web.Response:
        """「目标」面板:GOAL.md + PLAN.md + 复盘任务 + 拆解计划要发的话。"""
        from ...cron import scheduler
        from ...memory import agents

        a = agents.get(request.query.get("id", ""))
        if a is None:
            return web.json_response({"error": "Agent 不存在"}, status=404)
        job = agents.review_job(a["id"])
        return web.json_response({
            "goal": agents.read_doc(a["id"], "GOAL.md"),
            "plan": agents.read_doc(a["id"], "PLAN.md"),
            "goal_template": agents.GOAL_TEMPLATE,
            "plan_prompt": agents.plan_prompt(a),
            "review": {
                "id": job["id"], "enabled": bool(job.get("enabled")),
                "desc": scheduler.describe_schedule(job.get("schedule") or {}),
                "last_run_at": job.get("last_run_at"),
            } if job else None,
        })

    @_authed
    async def _handle_agent_runs(self, request: web.Request) -> web.Response:
        from ...memory import agents

        aid = request.query.get("id", "")
        return _compressed_json({
            "runs": agents.recent_runs(aid, job_id=request.query.get("job") or None),
            "stats": agents.run_stats(aid),
        })

    @_authed
    async def _handle_agent_memory_sections(self, request: web.Request) -> web.Response:
        """全局记忆(AI_BRAIN/MEMORY.md)的分节清单 + 项目 Agent 默认带的那几节,给设置页勾选。
        扔线程池限时读:AI_BRAIN 在 iCloud,偶发卡住不能拖住事件循环。"""
        from ...core import prompt
        from ...memory import agents

        try:
            titles = await asyncio.wait_for(asyncio.to_thread(prompt.memory_section_titles), timeout=5)
        except asyncio.TimeoutError:
            titles = []
        return web.json_response({"sections": titles, "default": agents.default_memory_sections()})

    @_authed
    async def _handle_agent_files(self, request: web.Request) -> web.Response:
        from ...memory import agents

        data = agents.list_files(request.query.get("id", ""))
        if not data:
            return web.json_response({"error": "Agent 不存在"}, status=404)
        return _compressed_json(data)

    # ── 铃铛:待处理的提问/审批(见 memory/notices.py、gateway/notice_actions.py)───────
    @_authed
    async def _handle_notices(self, request: web.Request) -> web.Response:
        from ...core import tasks
        from ...memory import agents, chats, notices
        from .. import clarify, notice_actions

        items = []
        for n in notices.list_open():
            if n["status"] == "pending" and not (n["clarify_id"] and clarify.is_waiting(n["clarify_id"])):
                # 孤儿:等它的那一轮已经没了(被取消/异常退出)→ 转已超时,才能忽略或事后处理
                notices.set_status(n["id"], "expired")
                n["status"] = "expired"
            conv = notice_actions.conv_of(n["session_key"])
            agent = None
            if n["kind"] == "decision":  # 待拍板的事标上是哪个 Agent 提的
                try:
                    agent = agents.agent_for_session(n["session_key"])
                except Exception:  # noqa: BLE001
                    agent = None
            source = None
            source_key = n["source_session_key"]
            if n["kind"] == "decision" and source_key and source_key != n["session_key"]:
                if source_conv := notice_actions.conv_of(source_key):
                    source_chat = chats.mode(source_key) == "chat"
                    source = {
                        "conv": source_conv, "chat_mode": source_chat,
                        "agent_id": session_store.session_binding(source_key).get("agent_id") if source_chat else None,
                    }
            is_chat = chats.mode(n["session_key"]) == "chat"
            manual = n["answer"] == notice_actions.MANUAL_APPROVAL
            items.append({
                "id": n["id"], "ts": n["ts"], "kind": n["kind"], "status": n["status"],
                "prompt": f"{notice_actions.MANUAL_APPROVAL}\n\n{n['prompt']}" if manual else n["prompt"],
                "options": [] if manual else (
                    [notice_actions.RERUN_LABEL] if n["status"] in notices.RECOVERY_STATUSES else n["options"]
                ), "reason": n["reason"], "manual": manual,
                "clarify_id": n["clarify_id"] if n["status"] == "pending" else None,
                "conv": conv, "chat_mode": is_chat,
                "agent_id": session_store.session_binding(n["session_key"]).get("agent_id") if is_chat else None,
                # 拍板可来自不同会话，但答复仍发回原处理会话。
                "source": source,
                "title": tasks.conversation_title(
                    source_key if source else n["session_key"],
                    fallback=source["conv"] if source else (agent["name"] if agent else (conv or n["session_key"])),
                ),
            })
        return web.json_response({"items": items, "waiting_clarify_ids": clarify.waiting_ids()})

    @_authed
    @_json_body
    async def _handle_notice_act(self, request: web.Request, body: dict) -> web.Response:
        from .. import notice_actions

        body = body or {}
        res = await notice_actions.act(str(body.get("id", "")), str(body.get("label", "")))
        return web.json_response(res, status=200 if res.get("ok") else 400)

    @_json_body
    async def _handle_notice_quick(self, request: web.Request, body: dict) -> web.Response:
        """系统通知上的按钮(Service Worker 调用,拿不到登录口令):凭推送里带的签名授权。"""
        from .. import notice_actions

        body = body or {}
        res = await notice_actions.quick_act(
            str(body.get("id", "")), str(body.get("label", "")), str(body.get("sig", ""))
        )
        return web.json_response(res, status=200 if res.get("ok") else 400)

    @_authed
    @_json_body
    async def _handle_notice_dismiss(self, request: web.Request, body: dict) -> web.Response:
        from ...memory import notices
        from .. import clarify

        body = body or {}
        if body.get("all"):
            return web.json_response({"ok": True, "count": notices.dismiss_all()})
        n = notices.get(str(body.get("id", "")))
        if n is None or n["status"] not in notices.OPEN_STATUSES:
            return web.json_response({"error": "这条已经处理过了"}, status=404)
        if n["status"] == "pending":
            if n["kind"] != "ask":
                return web.json_response({"error": "还在等你回答,选一个选项即可"}, status=400)
            changed = clarify.dismiss_ask(n["clarify_id"], n["id"])
        else:
            changed = notices.set_status(n["id"], "dismissed", expected=n["status"])
        if not changed:
            return web.json_response({"error": "通知状态已变化，请刷新"}, status=409)
        return web.json_response({"ok": True})

    @_authed
    async def _handle_push_config(self, request: web.Request) -> web.Response:
        return web.json_response(PUSH.public_config())

    @_authed
    async def _handle_push_subs(self, request: web.Request) -> web.Response:
        return web.json_response({"subs": PUSH.list_public()})

    @_authed
    @_json_body
    async def _handle_push_subscribe(self, request: web.Request, sub: dict) -> web.Response:
        ok = PUSH.add(sub if isinstance(sub, dict) else {})
        if not ok:
            return web.json_response({"error": "invalid subscription"}, status=400)
        return web.json_response({"ok": True})

    @_authed
    async def _handle_push_unsubscribe(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = {}
        PUSH.remove((body or {}).get("endpoint", ""))
        return web.json_response({"ok": True})

    @_authed
    async def _handle_push_test(self, request: web.Request) -> web.Response:
        """自测端点:给所有已登记订阅发一条测试通知,返回送出设备数。
        kind=approval → 前台聚焦时 SW 也弹,测试时页面正开着也能看到。"""
        sent = await PUSH.notify(
            "🔔 测试通知",
            "看到这条 = 推送链路通了。",
            conv="main",
            kind="approval",
        )
        return web.json_response({"ok": True, "sent": sent})

    @staticmethod
    def _is_local_host(host: str) -> bool:
        """仅本机回环才算「本地」。绑到其它地址(0.0.0.0 / LAN IP)= 对外暴露。"""
        return host.strip().lower() in {"127.0.0.1", "localhost", "::1", ""}

    def _preflight(self) -> None:
        """启动前的 fail-closed 检查:绑非本机却没设口令 = 拒绝启动(审计 web#1 / 0-2)。

        127.0.0.1 本机调试不受影响;一旦 WEB_HOST 绑到 0.0.0.0/LAN(或经隧道对外),
        缺 WEB_AUTH_TOKEN 直接抛错,而不是打印一行警告后照样把「能执行任意代码的 agent」
        挂上公网。"""
        if not self._is_local_host(config.WEB_HOST) and not config.WEB_AUTH_TOKEN:
            raise config.ConfigError(
                f"拒绝启动 Web:绑定了非本机地址 WEB_HOST={config.WEB_HOST} 却没设 "
                "WEB_AUTH_TOKEN。这等于把能执行任意代码的 Claude 挂到公网裸奔。\n"
                "  解决:在 .env 设一个强口令 WEB_AUTH_TOKEN=...;"
                "或仅本机用就把 WEB_HOST 改回 127.0.0.1(隧道由 cloudflared/Tailscale 转发)。"
            )

    async def _start_server(self) -> None:
        from .. import agy_tools

        self._preflight()
        app = web.Application(
            # 图片走 JSON+base64(32MB 够用);音频/视频走独立的 multipart 上传端点,
            # 上限对齐两者里更大的那个(各 100MB),外加 multipart 边界等开销留一点余量
            client_max_size=max(config.CHAT_REQUEST_MAX_BYTES, config.AUDIO_MAX_BYTES, config.VIDEO_MAX_BYTES)
            + 8 * 1024 * 1024,
            middlewares=[_security_mw],  # 跨源写拦截 + 安全响应头(2-9)
        )
        app.add_routes(
            [
                web.get("/healthz", self._handle_healthz),
                web.route("*", agy_tools.PATH, agy_tools.handle),
                web.get("/", self._handle_index),
                # 工作台独立窗口(见 web_static/workbench.js 的 wb-win-btn):同一份 index.html,
                # 但用独立路径而不是 "/?view=workbench"——sw.js 的 SHELL_PATHS 只白名单了
                # "/" 本身(按 pathname 匹配,query 串不影响判定),会被当成 "/" 走那条
                # "网络优先、超时(1.2s)退回缓存"的特殊逻辑;这个全新 URL 从没进过缓存,
                # 缓存未命中时直接给 503 offline——独立窗口在跨境隧道等慢网络下就会打开
                # 一片空白。换成不在白名单里的路径,请求原样透传给浏览器默认处理,绕开这套逻辑。
                # 注意:不能叫 "/workbench"——那个路径已经是下面 _handle_workbench 的数据
                # 接口(GET /workbench 返回 JSON),撞了会导致数据接口被这条页面路由顶掉。
                web.get("/workbench/window", self._handle_index),
                web.get("/manifest.json", self._handle_manifest),
                web.get("/sw.js", self._handle_sw),
                web.get("/styles.css", self._handle_styles),
                web.get("/mascot.css", self._handle_mascot_styles),
                web.get("/library.css", self._handle_library_styles),
                web.get("/tool-card.js", self._handle_tool_card_js),
                web.get(
                    r"/{name:(?:lazy|app-core|mascot|preview|mermaid-11\.12\.2\.min|markdown|sidebar|settings|stats|workbench|automation-workbench|research|stream|notices|agents|find|composer|voice|library)\.js}",
                    self._handle_app_js,
                ),
                web.get("/favicon.ico", self._handle_favicon),
                web.get("/vococo-mark.svg", self._handle_mark),
                web.get("/pub/{path:.*}", self._handle_publish),
                web.get("/api/checkin/{name}", self._handle_checkin_get),
                web.post("/api/checkin/{name}", self._handle_checkin_post),
                web.get(r"/{name}.png", self._handle_icon),
                web.post("/hook/{job_id}", self._handle_hook),
                web.post("/cron/jobs/rotate-secret", self._handle_cron_rotate_secret),
                web.get("/security", self._handle_security),
                web.post("/security/rule/delete", self._handle_security_rule_delete),
                web.get("/agents", self._handle_agents),
                web.get("/agents/lark-profiles", self._handle_agent_lark_profiles),
                web.post("/agents/create", self._handle_agent_create),
                web.post("/agents/update", self._handle_agent_update),
                web.post("/agents/delete", self._handle_agent_delete),
                web.get("/agents/doc", self._handle_agent_doc),
                web.post("/agents/doc", self._handle_agent_doc_save),
                web.get("/agents/runs", self._handle_agent_runs),
                web.get("/agents/files", self._handle_agent_files),
                web.get("/agents/memory_sections", self._handle_agent_memory_sections),
                web.get("/agents/goal", self._handle_agent_goal),
                web.get("/notices", self._handle_notices),
                web.post("/notices/act", self._handle_notice_act),
                web.post("/notices/quick", self._handle_notice_quick),
                web.post("/notices/dismiss", self._handle_notice_dismiss),
                web.get("/push/config", self._handle_push_config),
                web.get("/push/subs", self._handle_push_subs),
                web.post("/push/subscribe", self._handle_push_subscribe),
                web.post("/push/unsubscribe", self._handle_push_unsubscribe),
                web.post("/push/test", self._handle_push_test),
                web.get("/events", self._handle_events),
                web.post("/send", self._handle_send),
                web.get("/outbox", self._handle_outbox),
                web.post("/outbox/send", self._handle_send),
                web.post("/outbox/action", self._handle_outbox_action),
                web.post("/model", self._handle_model_switch),
                web.post("/chat-engine", self._handle_engine_switch),
                web.post("/abort", self._handle_abort),
                web.get("/conversations", self._handle_conversations),
                web.get("/conv/search", self._handle_conv_search),
                web.get("/chats/history", self._handle_chat_history),
                web.post("/chats/open", self._handle_chat_open),
                web.get("/voice/sidebar", self._handle_voice_sidebar),
                web.post("/voice/tasks/cancel", self._handle_voice_task_cancel),
                web.get("/cron/sidebar", self._handle_cron_sidebar),
                web.get("/cron/jobs/detail", self._handle_cron_job_detail),
                web.post("/cron/jobs/create", self._handle_cron_create),
                web.post("/cron/jobs/update", self._handle_cron_update),
                web.post("/cron/jobs/enable", self._handle_cron_set_enabled),
                web.post("/cron/jobs/reminders", self._handle_cron_reminders),
                web.post("/cron/jobs/reorder", self._handle_cron_reorder),
                web.post("/cron/jobs/delete", self._handle_cron_delete),
                web.post("/cron/jobs/run", self._handle_cron_run),
                web.get("/system/tasks", self._handle_system_tasks),
                web.get("/system/tasks/detail", self._handle_system_task_detail),
                web.get("/projects", self._handle_projects),
                web.get("/browse", self._handle_browse),
                web.post("/projects/create", self._handle_project_create),
                web.post("/projects/remove", self._handle_project_remove),
                web.post("/projects/reorder", self._handle_project_reorder),
                web.get("/workbench", self._handle_workbench),
                web.post("/workbench/projects/create", self._handle_workbench_project_create),
                web.post("/workbench/projects/rename", self._handle_workbench_project_rename),
                web.post("/workbench/projects/archive", self._handle_workbench_project_archive),
                web.post("/workbench/projects/reorder", self._handle_workbench_project_reorder),
                web.post("/workbench/tasks/create", self._handle_workbench_task_create),
                web.post("/workbench/tasks/update", self._handle_workbench_task_update),
                web.post("/workbench/tasks/move", self._handle_workbench_task_move),
                web.post("/workbench/tasks/delete", self._handle_workbench_task_delete),
                web.post("/workbench/tasks/rollover/dismiss", self._handle_workbench_rollover_dismiss),
                web.get("/workbench/trash", self._handle_workbench_trash),
                web.post("/workbench/trash/empty", self._handle_workbench_trash_empty),
                web.post("/workbench/tasks/restore", self._handle_workbench_task_restore),
                web.post("/workbench/tasks/purge", self._handle_workbench_task_purge),
                web.post("/workbench/tasks/image/add", self._handle_workbench_task_image_add),
                web.post("/workbench/tasks/image/remove", self._handle_workbench_task_image_remove),
                web.post("/workbench/tasks/dispatch", self._handle_workbench_task_dispatch),
                web.post("/workbench/tasks/link", self._handle_workbench_task_link),
                web.post("/conv/pin", self._handle_conv_pin),
                web.get("/conv/perm", self._handle_conv_perm),
                web.post("/conv/perm", self._handle_conv_perm_set),
                web.get("/models", self._handle_models),
                web.post("/agy-handoff", self._handle_agy_handoff),
                web.post("/effort", self._handle_effort_switch),
                web.post("/service-tier", self._handle_service_tier_switch),
                web.post("/verbosity", self._handle_verbosity_switch),
                web.post("/reasoning-summary", self._handle_summary_switch),
                web.get("/api/usage", self._handle_api_usage),
                web.get("/stats", self._handle_stats),
                web.get("/commands", self._handle_commands),
                web.get("/history", self._handle_history),
                web.get("/history/outline", self._handle_history_outline),
                web.get("/conv/documents", self._handle_conv_documents),
                web.get("/turn_events", self._handle_turn_events),
                web.post("/turn/regenerate", self._handle_turn_regenerate),
                web.get("/image", self._handle_image),
                web.get("/audio", self._handle_audio),
                web.get("/video", self._handle_video),
                web.post("/transcribe", self._handle_transcribe),
                web.post("/upload_audio", self._handle_upload_audio),
                web.post("/upload_file", self._handle_upload_file),
                web.post("/upload_video", self._handle_upload_video),
                web.get("/check_upload", self._handle_check_upload),
                web.post("/conv/rename", self._handle_rename),
                web.post("/conv/duplicate", self._handle_conv_duplicate),
                web.post("/conv/delete", self._handle_delete),
                web.post("/conv/archive", self._handle_conv_archive),
                web.post("/conv/read", self._handle_conv_read),
                web.get("/conv/git", self._handle_conv_git),
                web.post("/conv/git/branch", self._handle_conv_git_branch),
                # 用户偏好
                web.get("/prefs", self._handle_prefs_get),
                web.post("/prefs", self._handle_prefs_set),
                web.patch("/prefs", self._handle_pref_update),
                # 设置页
                web.get("/settings", self._handle_settings),
                web.post("/settings/skill", self._handle_settings_skill),
                web.post("/settings/skills/reset", self._handle_settings_skills_reset),
                web.post("/settings/skills/coding/reset", self._handle_settings_coding_skills_reset),
                web.post("/settings/mcp/vococo", self._handle_settings_mcp_vococo),
                web.post("/settings/mcp/external", self._handle_settings_mcp_external),
                web.post("/settings/model", self._handle_settings_model),
                web.post("/settings/provider", self._handle_settings_provider),
                web.get("/file/read", self._handle_file_read),
                web.post("/file/save", self._handle_file_save),
                web.get("/artifacts/{artifact_id}/download", self._handle_artifact_download),
                web.post("/artifacts/{artifact_id}/retention", self._handle_artifact_retention),
                web.get("/doc/preview", self._handle_doc_preview),
                web.get("/doc-preview.html", self._handle_doc_preview_page),
            ]
        )
        from ...gateway import library_api, task_routes, preview_shares, automation_api

        preview_shares.register_routes(app)
        task_routes.register_routes(app)
        library_api.register_routes(app)
        automation_api.register_routes(app)
        if config.VOICE_ENABLED:  # 实验性语音伴聊模式,见 vococo/voice/
            from ...voice import register_routes as _voice_register_routes

            _voice_register_routes(app, prepare_message=self._prepare_message, turn_lock=self.voice_turn_lock)
        # F11 重启自愈(统一后台任务引擎,原来叫「语音任务板」)只能挂在这里(serve
        # 真正启动的唯一路径),不能挂在 register_routes 里——否则测试/脚本组建 app
        # 也会触发孤儿回收,误杀别的进程里正在跑的任务(2026-07-12 "假失败"事故
        # 根因之一)。2026-07-29 统一后不再挂在 VOICE_ENABLED 分支里——cron/chat
        # 触发的任务跟 VOICE_ENABLED 完全无关,关了语音也不能让它们的孤儿任务
        # 永远卡在 running/queued(会顶占并发上限,后续任务永远排不上队)。
        from ...core import task_runner as _task_runner

        asyncio.ensure_future(_task_runner.heal_after_restart())
        # 缩略图后台补齐:别等用户打开旧会话时才现生成(一次性,之后只补新图)
        asyncio.ensure_future(asyncio.to_thread(session_store.backfill_thumbs))
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, config.WEB_HOST, config.WEB_PORT)
        await site.start()
        lock = "🔒 已设访问口令" if config.WEB_AUTH_TOKEN else "⚠️ 未设口令(任何人可用)"
        print(
            f"✅ Web 已上线 http://{config.WEB_HOST}:{config.WEB_PORT} · "
            f"{lock} · 模型 {config.MODEL}"
        )
