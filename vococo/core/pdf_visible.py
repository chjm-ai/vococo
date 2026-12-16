"""macOS 无网沙箱内渲染 PDF；没有沙箱时拒绝，不回退到文字层。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import attachment_policy
from .free_provider import ProviderError
from .turn_types import ImageAttachment

_INPUT_LIMIT = 16 * 1024 * 1024
_PREVIEW_B64_LIMIT = ((attachment_policy.MAX_IMAGE_BYTES + 2) // 3) * 4
_SOURCE = Path(__file__).with_name("_pdf_visible_render.swift")
_BUILD_LOCK = threading.Lock()
_BUILD_DIR: tempfile.TemporaryDirectory | None = None


def is_pdf(filename: str) -> bool:
    return Path(filename).suffix.lower() == ".pdf"


def validate(body: bytes) -> str:
    from ..gateway.codex_native import cli_binary

    cli = cli_binary() if sys.platform == "darwin" else None
    if not cli or not _SOURCE.is_file() or not Path("/usr/bin/swiftc").is_file():
        raise ProviderError("当前服务没有可用的本机 PDF 渲染沙箱，未读取底层文字。")
    if not body.startswith(b"%PDF-"):
        raise ProviderError("PDF 扩展名和实际格式不符，消息未发送。")
    if len(body) > _INPUT_LIMIT:
        raise ProviderError("本机 PDF 渲染单文件最多 16 MiB，请拆分后再发。")
    return cli


def _environment(home: str) -> dict[str, str]:
    return {"HOME": home, "TMPDIR": home, "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}


def _run_group(args, directory, timeout, *, body=None, output=subprocess.DEVNULL) -> int:
    with subprocess.Popen(
        args, cwd=directory, env=_environment(directory), start_new_session=True,
        stdin=subprocess.PIPE if body is not None else subprocess.DEVNULL,
        stdout=output, stderr=subprocess.DEVNULL,
    ) as process:
        try:
            process.communicate(body, timeout=timeout)
        except BaseException:
            # Codex 沙箱是父进程；超时后要结束同组渲染器，避免与下一轮叠加。
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise
        return process.returncode


def _binary(deadline: float) -> Path:
    global _BUILD_DIR
    with _BUILD_LOCK:
        if _BUILD_DIR is not None:
            return Path(_BUILD_DIR.name) / "renderer"
        scratch = tempfile.TemporaryDirectory(prefix="vococo-pdf-build-")
        binary = Path(scratch.name) / "renderer"
        try:
            command = ["/usr/bin/swiftc", "-O", "-module-cache-path", str(binary.parent / "modules"),
                       str(_SOURCE), "-o", str(binary)]
            if status := _run_group(command, scratch.name, max(0.1, deadline - time.monotonic())):
                raise subprocess.CalledProcessError(status, command)
        except (OSError, subprocess.SubprocessError):
            scratch.cleanup()
            raise
        _BUILD_DIR = scratch
        return binary


def _sandbox(cli: str, binary: Path, directory: str, pages: int) -> list[str]:
    rules = {":minimal": "read", "/System/Library/Fonts": "read", str(binary.resolve()): "read",
             str(Path(directory).resolve()): "write"}
    fs = ",".join(f"{json.dumps(path)}={json.dumps(access)}" for path, access in rules.items())
    return [cli, "sandbox", "-C", directory, "-P", "vococo", "-c", f"permissions.vococo.filesystem={{{fs}}}",
            "-c", "permissions.vococo.network={enabled=false}", "--", str(binary), str(pages)]


def _images(text: bytes, pages: int) -> list[ImageAttachment]:
    try:
        rows = json.loads(text)
        if not isinstance(rows, list) or not 1 <= len(rows) <= pages:
            raise ValueError
        result = []
        for row in rows:
            mime, data = row["mediaType"], row["data"]
            if mime not in ("image/png", "image/jpeg") or not isinstance(data, str) or len(data) > _PREVIEW_B64_LIMIT:
                raise ValueError
            result.append(ImageAttachment(data, mime))
        return result
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise ProviderError("PDF 页面预览结果无效，未发送。") from None


def render(body: bytes, *, pages: int, timeout: float = 45) -> list[ImageAttachment]:
    cli = validate(body)
    if not 1 <= pages <= attachment_policy.MAX_IMAGES:
        raise ProviderError("没有剩余页面图片额度，请拆分后再发。")
    deadline = time.monotonic() + timeout
    limit = pages * (_PREVIEW_B64_LIMIT + 256)
    try:
        binary = _binary(deadline)
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired("pdf-renderer", timeout)
        with tempfile.TemporaryDirectory(prefix="vococo-pdf-run-") as scratch, tempfile.TemporaryFile() as output:
            status = _run_group(_sandbox(cli, binary, scratch, pages), scratch, seconds, body=body, output=output)
            output.seek(0)
            text = output.read(limit + 1)
    except (OSError, subprocess.SubprocessError):
        raise ProviderError("本机 PDF 渲染超时或不可用，未发送文档内容。") from None
    if status == 4:
        raise ProviderError("PDF 含批注、表单、可选图层或特殊视图裁剪，请先导出为扁平的可见页面。")
    if status == 3 or len(text) > limit:
        raise ProviderError("PDF 超出本轮页面图片额度，请拆分后再发。")
    if status or not text:
        raise ProviderError("PDF 损坏、加密或无法在本机安全渲染，未发送文档内容。")
    return _images(text, pages)
