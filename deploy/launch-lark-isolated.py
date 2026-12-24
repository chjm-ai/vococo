#!/usr/bin/env python3
"""可信启动器：两个降权子进程、一个私有 socketpair；不创建账户或迁移凭据。"""
from __future__ import annotations

import argparse
import os
import pwd
import signal
import socket
import subprocess
import time
from pathlib import Path

FD_VAR = "VOCOCO_LARK_CHANNEL_FD"


def parse_args():
    parser = argparse.ArgumentParser(description="以独立系统账户启动飞书进程及 Vococo。")
    parser.add_argument("--gateway-user", required=True)
    parser.add_argument("--gateway-dir", required=True)
    parser.add_argument("--worker-user", required=True)
    parser.add_argument("--worker-python", required=True)
    parser.add_argument("--worker-path", required=True, help="独立账户的 PATH，须含官方 lark-cli")
    parser.add_argument("gateway", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    args.gateway = args.gateway[1:] if args.gateway[:1] == ["--"] else args.gateway
    if not args.gateway or not all(Path(path).is_absolute() for path in
                                   (args.gateway[0], args.gateway_dir, args.worker_python)):
        parser.error("须传入绝对路径的工作目录、独立 Python 和网关启动命令。")
    if any(not Path(part).is_absolute() for part in args.worker_path.split(os.pathsep)):
        parser.error("独立进程 PATH 只允许绝对目录。")
    return args


def child(cmd, *, user, cwd, env, stream):
    clean_env = dict(env, HOME=user.pw_dir, USER=user.pw_name, LOGNAME=user.pw_name)
    clean_env.pop(FD_VAR, None)
    if env.get(FD_VAR):
        clean_env[FD_VAR] = str(stream.fileno())
    return subprocess.Popen(cmd, cwd=cwd, env=clean_env, user=user.pw_uid, group=user.pw_gid,
                            extra_groups=[], close_fds=True, pass_fds=(stream.fileno(),), umask=0o077)


def stop(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main() -> int:
    args = parse_args()
    if os.geteuid() != 0:
        raise SystemExit("须由管理员安装的系统服务启动，不从 Agent 终端提权。")
    gw, worker = (pwd.getpwnam(name) for name in (args.gateway_user, args.worker_user))
    if not gw.pw_uid or not worker.pw_uid or gw.pw_uid == worker.pw_uid or gw.pw_dir == worker.pw_dir:
        raise SystemExit("两个进程必须使用不同非 root 账户和不同 home。")
    restarting = False

    def shutdown(*_):
        nonlocal restarting
        restarting = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, shutdown)
    cli = app = None
    gateway_end, worker_end = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        with gateway_end, worker_end:
            cli = child([args.worker_python, "-m", "vococo.tools.lark_worker", "--fd", str(worker_end.fileno())],
                        user=worker, cwd=worker.pw_dir, env={"PATH": args.worker_path}, stream=worker_end)
            app = child(args.gateway, user=gw, cwd=args.gateway_dir,
                        env={**os.environ, FD_VAR: "1"}, stream=gateway_end)
        while not restarting and app.poll() is None and cli.poll() is None:
            time.sleep(0.2)
        return 0 if restarting else (app.returncode or cli.returncode or 1)
    finally:
        stop(app)
        stop(cli)


if __name__ == "__main__":
    raise SystemExit(main())
