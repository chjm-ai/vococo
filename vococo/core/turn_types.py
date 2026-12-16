"""自研与 SDK 共用的附件、流式事件和回复，不导入任何执行引擎。"""
from dataclasses import dataclass
from typing import Literal


ToolEvidence = Literal["live_observation", "snapshot", "no_observation",
                       "verification_match", "verification_mismatch", "verification_missing",
                       "confirmed_operation", "historical_receipt", "unknown_operation", "unconfirmed_operation"]


@dataclass
class ImageAttachment:
    """一张 base64 编码的图片；各引擎自行决定是否支持发送。"""

    data: str
    media_type: str
    local_path: str = ""  # 落盘后可在授权范围内读取
    source_index: int = 0  # 部分图片未直传时仍保留用户原始序号


@dataclass
class FileAttachment:
    """保留原件；由执行引擎按格式、权限和额度决定如何读取。"""

    data: bytes
    media_type: str
    filename: str
    local_path: str = ""


@dataclass
class AudioAttachment:
    """保留原始音频供回放；喂给模型的是已完成的转写，而不是音频内容块。"""

    data: bytes
    media_type: str
    filename: str
    transcript: str
    local_path: str = ""
    transcript_path: str = ""  # 完整转写文字稿，长内容按需分段读取


@dataclass
class AgentReply:
    text: str
    tool_calls: list[str]
    cost_usd: float | None
    is_error: bool
    error: str = ""  # 错误详情，空表示无错误
    api_error_status: int | None = None  # 模型接口失败的 HTTP 状态码
    context_tokens: int = 0  # 当前上下文占用（input + cache）
    turn_tokens: int = 0  # 本轮消耗的 token
    context_window: int = 200_000
    cli_context_window: int = 0  # CLI 实际采用的窗口，可能比模型窗口小
    cli_compact_threshold: int = 0  # 0=未知，-1=关闭
    input_fresh: int = 0
    cache_read: int = 0
    output_tokens: int = 0
    model: str = ""
    sdk_session_id: str = ""  # 仅 SDK 续接使用
    num_turns: int = 0
    # 流式累计的新鲜 token（含缓存写入、输出和子代理）；预算中断时终态用量可能不全。
    stream_tokens: int = 0
    budget_exceeded: bool = False
    agy_usage: dict[str, str | int] | None = None
    free_table_rules: str | None = None  # 宿主实际执行的唯一核算规则，不代表回复已验证


@dataclass
class TextDelta:
    """正文 token 增量。"""

    text: str


@dataclass
class ToolStarted:
    """模型开始调用某工具。"""

    name: str
    tool_id: str = ""
    parent_id: str | None = None  # 非空时归入拥有它的子代理工具卡


@dataclass
class ToolFinished:
    """工具结果：单行摘要和可选的截断详情。"""

    name: str
    ok: bool
    preview: str
    tool_id: str = ""
    detail: str = ""
    parent_id: str | None = None
    evidence: ToolEvidence | None = None  # 宿主判定；SDK 未提供等价证据时留空。


@dataclass
class Done:
    """本轮结束，带最终回复。"""

    reply: AgentReply
