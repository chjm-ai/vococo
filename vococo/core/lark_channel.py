"""管理通道只接受由可信启动器继承的已连接 socket，不监听公共地址。"""
from __future__ import annotations

import json
import os
import socket
import threading

ENV_FD = "VOCOCO_LARK_CHANNEL_FD"
MAX_FRAME = 30 * 1024 * 1024  # 20 MiB 图片经 Base64 后仍能放下。
_lock = threading.Lock()
_socket: socket.socket | None = None
_reader = None


def read_frame(reader) -> dict:
    data = reader.readline(MAX_FRAME + 1)
    if not data:
        raise EOFError("飞书隔离连接已关闭。")
    if len(data) > MAX_FRAME or not data.endswith(b"\n"):
        raise ValueError("飞书隔离消息超过限制。")
    row = json.loads(data)
    if not isinstance(row, dict):
        raise ValueError("飞书隔离消息格式错误。")
    return row


def write_frame(stream: socket.socket, row: dict) -> None:
    data = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    if len(data) > MAX_FRAME:
        raise ValueError("飞书隔离消息超过限制。")
    stream.sendall(data)


def connect_from_env() -> None:
    """尽早领走 FD，禁止它继续传给 Agent、定时任务或外部工具。"""
    global _socket, _reader
    raw = os.environ.pop(ENV_FD, "")
    if not raw:
        return
    fd = int(raw)
    if fd < 3 or _socket is not None:
        raise ValueError("飞书隔离启动描述符无效。")
    os.set_inheritable(fd, False)
    stream = socket.socket(fileno=fd)
    if stream.family != socket.AF_UNIX or stream.type != socket.SOCK_STREAM:
        stream.close()
        raise ValueError("飞书隔离连接必须是本地流式 socket。")
    stream.settimeout(135)
    _socket, _reader = stream, stream.makefile("rb")


def _disconnect() -> None:
    global _socket, _reader
    if _reader is not None:
        _reader.close()
    if _socket is not None:
        _socket.close()
    _reader = _socket = None


def request(action: str, *, before_send=None, **payload) -> dict:
    with _lock:
        if _socket is None:
            raise ValueError("未连接独立飞书服务；不会回退到宿主登录账号。")
        if before_send is not None:
            before_send()
        try:
            write_frame(_socket, {"action": action, **payload})
            reply = read_frame(_reader)
        except (EOFError, OSError, ValueError) as exc:
            _disconnect()  # 不能把超时请求的迟到回执用于下一次操作。
            raise ValueError("飞书隔离连接中断，执行结果未确认；请先核对，不要直接重试写入。") from exc
        if "error" in reply:
            raise ValueError(str(reply["error"]))
        if not isinstance(reply.get("result"), dict):
            _disconnect()
            raise ValueError("飞书隔离服务返回了无效回执。")
        return reply["result"]


def verify_service() -> None:
    if _socket is None:
        return
    try:
        peer = request("hello")
        uid = peer.get("uid")
        if type(uid) is not int or uid <= 0 or uid == os.geteuid():
            raise ValueError("飞书服务必须使用独立的非 root 系统账户。")
    except ValueError:
        with _lock:
            _disconnect()
        raise
