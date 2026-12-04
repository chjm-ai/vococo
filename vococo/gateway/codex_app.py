"""官方 Codex App Server 的有界 stdio 客户端；本机操作只由宿主工具执行。"""
from __future__ import annotations

import asyncio
import json
import re
import tempfile
import tomllib
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import anyio


_OFFICIAL = {"chatgpt_base_url": "https://chatgpt.com/backend-api/", "model_provider": "openai"}


class ProtocolError(ValueError):
    pass


class ResumeError(ProtocolError):
    pass


class InputLimit(ProtocolError):
    pass


def _command(binary: str, env: dict) -> list[str]:
    home = Path(env.get("CODEX_HOME") or Path(env["HOME"]) / ".codex")
    path = home / "config.toml"
    config = tomllib.loads(path.read_text()) if path.exists() else {}
    # 用户桌面的 MCP、Hooks 和通知不是 vococo 会话的授权。
    servers = config.get("mcp_servers", {})
    if not isinstance(servers, dict) or len(servers) > 50:
        raise ProtocolError("无法隔离 Codex 桌面的 MCP 配置。")
    if any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", name) for name in servers):
        raise ProtocolError("Codex 桌面的 MCP 名称无法安全隔离。")
    options = ["notify=[]", 'web_search="disabled"', "project_doc_max_bytes=0", "otel.log_user_prompt=false",
               "analytics.enabled=false", *[f"{key}={json.dumps(value)}" for key, value in _OFFICIAL.items()]]
    options.extend(f"mcp_servers.{name}.enabled=false" for name in servers)
    features = ("shell_tool", "unified_exec", "apps", "plugins", "multi_agent", "multi_agent_v2", "code_mode",
                "code_mode_only", "skill_search", "skill_mcp_dependency_install", "hooks")
    return [binary, "app-server", "--listen", "stdio://", *[arg for value in options for arg in ("-c", value)],
            *[arg for flag in features for arg in ("--disable", flag)], "--enable", "skip_host_skill_discovery"]


class Client:
    def __init__(self, process):
        self.process = process
        self.sequence = 0
        self.received = 0
        self.thread = ""
        self.turn = ""

    async def send(self, payload):
        self.process.stdin.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
        await self.process.stdin.drain()

    async def read(self):
        line = await self.process.stdout.readline()
        self.received += len(line)
        if not line or self.received > 24 * 1024 * 1024:
            raise ProtocolError("Codex App Server 已断开或输出超出限额。")
        try:
            message = json.loads(line)
        except ValueError:
            raise ProtocolError("Codex App Server 返回了无效消息。") from None
        if not isinstance(message, dict):
            raise ProtocolError("Codex App Server 返回了无效消息。")
        return message

    async def call(self, method, params):
        self.sequence += 1
        seq = self.sequence
        await self.send({"id": seq, "method": method, "params": params})
        while True:
            message = await self.read()
            if "method" in message and "id" in message:
                await self.deny(message)
                raise ProtocolError("Codex 在允许工具前请求了未授权操作。")
            if message.get("id") != seq:
                continue
            if error := message.get("error"):
                from ..core.engine_replay import payload_limit

                if payload_limit(str(error)):
                    raise InputLimit("完整上下文超过上游上限，本轮没有裁剪后重发。")
                if method == "thread/resume":
                    raise ResumeError("Codex 线程无法恢复。")
                raise ProtocolError(f"Codex App Server 未完成 {method}。")
            return message.get("result") or {}

    async def deny(self, message):
        await self.send({"id": message["id"], "error": {"code": -32601, "message": "操作未授权"}})

    async def initialize(self, cwd):
        await self.call("initialize", {"clientInfo": {"name": "vococo", "version": "1"},
                                       "capabilities": {"experimentalApi": True}})
        await self.send({"method": "initialized", "params": {}})
        config = (await self.call("config/read", {"cwd": cwd, "includeLayers": False})).get("config", {})
        # 设置 API 地址会覆盖 ChatGPT 账号的默认路由，即使它也是官方地址。
        if (any(config.get(key) != value for key, value in _OFFICIAL.items()) or config.get("openai_base_url")
                or "openai" in (config.get("model_providers") or {})):
            raise ProtocolError("Codex 官方上游地址未能锁定，本轮未发送。")
        servers = config.get("mcp_servers") or {}
        if (not isinstance(servers, dict) or any(not isinstance(entry, dict) or entry.get("enabled") is not False
                                                  for entry in servers.values())):
            raise ProtocolError("Codex 桌面的 MCP 未能隔离，本轮未发送。")

    async def open_thread(self, model, cwd, tools, previous):
        options = {"model": model, "cwd": cwd, "sandbox": "read-only", "approvalPolicy": "never",
                   "modelProvider": "openai"}
        if previous:
            result = await self.call("thread/resume", {**options, "threadId": previous, "excludeTurns": True})
        else:
            result = await self.call("thread/start", {**options, "dynamicTools": tools, "ephemeral": False})
        thread = (result.get("thread") or {}).get("id", "")
        if not isinstance(thread, str) or not re.fullmatch(r"[0-9a-f-]{36}", thread) or previous and thread != previous:
            raise ProtocolError("Codex 返回的线程身份不匹配。")
        self.thread = thread

    async def start_turn(self, model, effort, inputs, cwd):
        result = await self.call("turn/start", {"threadId": self.thread, "input": inputs, "cwd": cwd,
                                              "model": model, "effort": effort, "approvalPolicy": "never"})
        self.turn = (result.get("turn") or {}).get("id", "")
        if not isinstance(self.turn, str) or not self.turn:
            raise ProtocolError("Codex 未确认本轮身份。")

    async def interrupt(self):
        if self.thread and self.turn:
            self.sequence += 1
            await self.send({"id": self.sequence, "method": "turn/interrupt",
                             "params": {"threadId": self.thread, "turnId": self.turn}})

    async def next_event(self):
        while True:
            event = await self.read()
            params = event.get("params") or {}
            method = event.get("method")
            if "id" in event and method:
                if (method != "item/tool/call" or params.get("threadId") != self.thread
                        or params.get("turnId") != self.turn):
                    await self.deny(event)
                    raise ProtocolError("Codex 请求了未经批准的本机操作。")
                return method, params, event["id"]
            if params.get("threadId") != self.thread:
                continue
            turn_id = params.get("turnId") or (params.get("turn") or {}).get("id")
            if turn_id == self.turn:
                return method, params, None

    async def tool_result(self, request_id, text, ok):
        await self.send({"id": request_id, "result": {"success": ok,
                                                        "contentItems": [{"type": "inputText", "text": text}]}})


@asynccontextmanager
async def connect(binary, env):
    with tempfile.TemporaryDirectory(prefix="vococo-codex-app-") as cwd:
        argv = await asyncio.to_thread(_command, binary, env)
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=8 * 1024 * 1024,
        )
        client = Client(process)
        try:
            await asyncio.wait_for(client.initialize(cwd), 12)
            yield client, cwd
        finally:
            with anyio.CancelScope(shield=True):
                await _stop(client)


async def _stop(client):
    process = client.process
    if process.returncode is None:
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(client.interrupt(), 0.5)
        process.stdin.close()
        with suppress(TimeoutError):
            await asyncio.wait_for(process.communicate(), 1)
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    with suppress(TimeoutError):
        await asyncio.wait_for(process.communicate(), 2)
