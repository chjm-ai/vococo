"""「定时」中的记忆复盘任务入口。"""
from __future__ import annotations

import os
from contextlib import redirect_stdout

import anyio

from ..tools.danger import redact_secrets
from . import audit


async def _run() -> str:
    with audit.run_lock() as acquired:
        if not acquired:
            return ""
        return (await audit.stage_report()).get("text", "")


def main() -> int:
    try:
        # 脚本调度将任何额外 stdout 当成一条通知，不能让模型诊断破坏静默。
        with open(os.devnull, "w") as discard, redirect_stdout(discard):
            text = anyio.run(_run)
    except Exception as error:
        print(f"{audit.REPORT_TITLE}\n\n⚠️ 复盘未完成；请核对审计状态及备份：{redact_secrets(str(error) or type(error).__name__)}")
        return 1
    if text:
        print(f"{audit.REPORT_TITLE}\n\n{text}")
    print("##CRON_SIGNAL:0##")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
