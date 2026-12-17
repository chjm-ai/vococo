"""Adapter 协议 —— 每个平台只需实现:收消息、发消息、给一个渲染用的 Sink。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import AsyncIterator, Protocol

from ... import config
from ...core.agent import (
    AudioAttachment,
    FileAttachment,
    ImageAttachment,
    VideoAttachment,
)
from ..core import Choice, Sink


@dataclass
class OutboxDelivery:
    id: int
    request_id: str
    model: str
    segment: str | None
    turn_id: int = 0
    error: str = ""
    recovery_of: int | None = None


@dataclass
class Incoming:
    """归一化的入站消息。"""

    platform: str
    chat_id: int | str
    text: str
    images: list[ImageAttachment] = field(default_factory=list)
    audios: list[AudioAttachment] = field(default_factory=list)
    files: list[FileAttachment] = field(default_factory=list)
    videos: list[VideoAttachment] = field(default_factory=list)
    # 入库替代文本:系统注入的消息(如自我重启还魂)用它,让长指令不当用户话显示/存库
    store_text: str | None = None
    # 仅服务端注入设置；浏览器请求不得提供自动来源权限。
    source_access: dict | None = None
    agy_trial_model: str = ""  # 只由已认证的 Web 发送入口对已选试用模型设置

    publish_key: str = ""  # 仅已认证网页对上一轮具体发布的答复可携带
    codex_session_refs: frozenset[str] = frozenset()  # 仅从网页本轮原始正文提取，不从附件提取。
    retry_turn: tuple[int, str, str | None] | None = None  # 服务端绑定的旧轮、模型和通道段
    manual_web: bool = False  # 已认证的网页文本来源（含对该原文的受控重试）
    chat_engine_route: tuple[str, str | None] | None = None  # 服务端记录入队时的引擎和交接段
    outbox: OutboxDelivery | None = None  # 仅服务端待发送队列设置

    @property
    def restart_retry(self) -> bool:
        return self.outbox is not None and self.outbox.recovery_of is not None

    @property
    def session_key(self) -> str:
        # 统一开关下各入口共享同一会话(跨入口连续);否则按平台隔离
        return config.resolve_session_key(self.platform, self.chat_id)


class Adapter(Protocol):
    platform: str

    async def receive(self) -> AsyncIterator[Incoming]:
        """长连接/轮询,逐条 yield 入站消息(已做白名单过滤)。"""
        ...

    async def send(self, chat_id: int | str, text: str) -> None:
        """发一条完整消息(主动推送也走这)。"""
        ...

    def make_sink(self, chat_id: int | str) -> Sink:
        """给一轮对话造一个渲染 sink(流式更新)。"""
        ...

    async def present_choice(self, chat_id: int | str, choice: Choice) -> None:
        """渲染交互选项(各端原生:TG inline 按钮 / 飞书卡片)。选中后由该端把命令回灌 dispatch。"""
        ...
