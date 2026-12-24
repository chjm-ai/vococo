"""以专用系统账户运行飞书 CLI；只接收可信启动器传入的单一连接。"""
from __future__ import annotations

import argparse
import asyncio
import base64
import os
import shutil
import signal
import socket

from ..core import lark_accounts, lark_channel
from . import lark_documents
from .lark_images import MAX_BYTES, normalize_image

_active_document: asyncio.Task | None = None


def _binary() -> str:
    binary = shutil.which("lark-cli")
    if not binary:
        raise ValueError("独立飞书账户未安装 lark-cli。")
    return binary


def _decode_image(raw, *, needed: bool) -> bytes | None:
    if raw is None and not needed:
        return None
    if not needed or not isinstance(raw, str) or len(raw) > (MAX_BYTES + 2) // 3 * 4:
        raise ValueError("飞书隔离服务收到无效图片。")
    data = base64.b64decode(raw, validate=True)
    return normalize_image("snapshot.png", data)


async def _document(data: dict) -> dict:
    args = data.get("document")
    if not isinstance(args, dict) or "image_path" in args:
        raise ValueError("飞书隔离服务只接受文档参数和已授权的图片快照。")
    account = lark_accounts._normalize([data.get("account")], stored=True)[0]
    op = args.get("operation", "fetch")
    if not isinstance(op, str):
        raise ValueError("飞书文档操作无效。")
    lark_accounts.select([account], account["profile"], write=op not in lark_documents.READ_OPERATIONS)
    image = _decode_image(data.get("image"), needed=op == "insert_image")
    argv, content = lark_documents.command_for({**args, "image_path": "snapshot.png"} if image else args)
    binary = _binary()
    await asyncio.to_thread(lark_accounts.verify, account, binary)
    return await lark_documents._run_in_temp(binary, ["--profile", account["profile"], *argv], content, image)


async def _document_task(data: dict) -> dict:
    global _active_document
    _active_document = asyncio.current_task()
    try:
        return await _document(data)
    finally:
        _active_document = None


def _handle(data: dict) -> dict:
    action = data.get("action")
    if action == "hello":
        return {"uid": os.geteuid()}
    if action == "inventory":
        return lark_accounts._local_inventory()
    if action == "identity" and lark_accounts._profile_ok(profile := data.get("profile")):
        return {"identity": lark_accounts._identity(profile, _binary())}
    if action == "document":
        return asyncio.run(_document_task(data))
    raise ValueError("飞书隔离服务不接受此操作。")


def serve(fd: int) -> None:
    if fd < 3 or os.geteuid() == 0:
        raise ValueError("飞书服务必须使用非 root 账户和独立连接。")
    os.set_inheritable(fd, False)
    with socket.socket(fileno=fd) as stream, stream.makefile("rb") as reader:
        if stream.family != socket.AF_UNIX or stream.type != socket.SOCK_STREAM:
            raise ValueError("飞书隔离连接必须是本地流式 socket。")
        while True:
            try:
                data = lark_channel.read_frame(reader)
            except (EOFError, OSError, ValueError):
                return
            try:
                response = {"result": _handle(data)}
            except ValueError as exc:
                response = {"error": str(exc)}
            except (OSError, TimeoutError):
                response = {"error": "飞书服务未确认结果，请核对后再操作。"}
            try:
                lark_channel.write_frame(stream, response)
            except (OSError, ValueError):
                return


def _shutdown(*_) -> None:
    if _active_document is None:
        raise SystemExit(0)
    # 只取消文档请求；不要同时打断正在派生 CLI 的子任务及清理。
    task = _active_document
    if not task.cancelling():
        task.get_loop().call_soon_threadsafe(task.cancel)


def main() -> None:
    parser = argparse.ArgumentParser(description="启动飞书专用账号进程，不监听地址。")
    parser.add_argument("--fd", type=int, required=True)
    signal.signal(signal.SIGTERM, _shutdown)
    try:
        serve(parser.parse_args().fd)
    except asyncio.CancelledError:
        return


if __name__ == "__main__":
    main()
