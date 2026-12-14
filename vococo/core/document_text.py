"""自研引擎读取本轮上传文档的文字，不向模型或工具提供本机路径。"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

from .free_provider import ProviderError

FORMATS = {".docx", ".xlsx", ".pptx"}
_LIMIT = 1024 * 1024
_WORKER = Path(__file__).with_name("_document_worker.py")


def extract(filename: str, content: bytes, *, timeout: float = 12) -> str | None:
    extension = Path(filename).suffix.lower()
    if extension not in FORMATS:
        return None
    if not content.startswith(b"PK\x03\x04"):
        raise ProviderError("文档扩展名和实际格式不符，消息未发送。")
    try:
        with tempfile.TemporaryDirectory(prefix="vococo-doc-") as scratch, tempfile.TemporaryFile() as output:
            result = subprocess.run(
                [sys.executable, "-IB", str(_WORKER), extension], input=content, stdout=output,
                stderr=subprocess.DEVNULL, cwd=scratch, timeout=timeout, check=False,
                env={"HOME": scratch, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            )
            output.seek(0)
            text = output.read(_LIMIT + 1)
    except (subprocess.TimeoutExpired, OSError):
        raise ProviderError("文档本机解析超时或不可用，消息未发送。") from None
    if result.returncode == 3 or len(text) > _LIMIT:
        raise ProviderError("文档超出本机解析预算，请拆分后重试。")
    if result.returncode == 4:
        raise ProviderError("表格包含疑似凭据字段，消息未发送。")
    if result.returncode or not text:
        raise ProviderError("文档损坏、加密、没有可提取文字或超出解析能力，消息未发送。")
    return text.decode("utf-8")
