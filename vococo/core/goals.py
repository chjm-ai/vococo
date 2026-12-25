"""网页持续目标的边界、验收和段末决策；不执行用户提供的 Shell。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from pathlib import Path, PurePosixPath

from . import tasks
from .agent import ToolInput
from .turn_types import ToolFinished

_MAX_STEPS = 8
_MAX_FILE = 512 * 1024
_HELP = ('用法：目标和验收各占一行，例如：\n'
         '/goal 整理导入检查报告\n验收：文件 output/report.md 包含 核对完成\n限时：90\n预算：200000\n'
         '限时单位为分钟，预算单位为 token。首版只支持文件内容验收。')


def _safe_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return (bool(parts) and not path.startswith('/') and all(
        re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*', part) for part in parts
    ))


def _criterion(text: str) -> dict:
    if m := re.fullmatch(r'文件 (\S+) 包含 (.{1,256})', text):
        if _safe_path(m[1]) and m[2].strip():
            return {'file': m[1], 'contains': m[2]}
    raise ValueError(_HELP)


def parse(text: str) -> tuple[str, dict]:
    if not text or len(text) > 6000:
        raise ValueError(_HELP)
    goal, fields = [], {}
    for line in text.splitlines():
        line = line.strip()
        if m := re.fullmatch(r'(验收|限时|预算)[:：]\s*(.+)', line):
            if m[1] in fields:
                raise ValueError(f'{m[1]}只能指定一次。')
            fields[m[1]] = m[2]
        elif line:
            goal.append(line)
    if not goal or '验收' not in fields:
        raise ValueError(_HELP)
    minutes = _limit(fields.get('限时', '90'), 120)
    budget = _limit(fields.get('预算', '200000'), 500000)
    return '\n'.join(goal), {'criterion': _criterion(fields['验收']), 'deadline': time.time() + 60 * minutes,
                             'minutes': minutes, 'budget': budget, 'used': 0, 'steps': 0, 'idle': 0, 'seen': []}


def _limit(raw: str, maximum: int) -> int:
    if not re.fullmatch(r'[0-9]{1,6}', raw) or not 1 <= int(raw) <= maximum:
        raise ValueError(f'限时或预算不在允许范围（当前字段上限 {maximum}）。')
    return int(raw)


def describe(c: dict) -> str:
    return f"文件 {c['file']} 包含指定文本"


def command(arg: str, key: str, model: str, chat_id) -> str:
    from ..gateway import agy_trial, codex_native
    from ..memory import session_store
    from ..tools import danger
    from . import free_provider, task_runner

    row = tasks.latest_goal(key)
    if not arg or arg == 'cancel':
        return _control(row, arg == 'cancel', task_runner.cancel)
    if row and (row['status'] in ('queued', 'running') or tasks.goal_state(row).get('waiting')):
        return '当前会话已有持续任务。用 `/goal` 查看，或用 `/goal cancel` 取消后再启动。'
    if tasks.task_for_session(key):
        return '请在普通网页会话中创建持续任务。'
    if session_store.get_chat_engine(key) != 'sdk' or agy_trial.is_trial_model(model) or codex_native.is_native_model(model):
        return '持续任务首版只支持能用于后台任务的 Claude SDK 模型。'
    if (route := free_provider.resolve(model)) and not route.profile.sdk_compatible:
        return '当前模型不支持 Claude SDK 后台任务。'
    if danger.redact_secrets(arg) != arg:
        return '目标可能包含凭据，未创建任务。'
    try:
        objective, state = parse(arg)
        state['model'] = model
        task = task_runner.dispatch(f'目标：{objective.splitlines()[0]}'[:36], objective, model=model,
                                    origin='chat', dispatch_platform='web', dispatch_chat_id=chat_id,
                                    context_session_key=key, goal=state)
    except ValueError as exc:
        return str(exc)
    return (f"已创建持续任务 `{task['id']}`。验收：{describe(state['criterion'])}；"
            f"限时 {state['minutes']} 分钟，预算 {state['budget']:,} token。`/goal` 查看进度。")


def _control(row, cancel, cancel_task) -> str:
    if not row:
        return '当前会话没有持续任务。\n' + _HELP
    state = tasks.goal_state(row)
    waiting = row['status'] == 'failed' and state.get('waiting')
    if cancel:
        if (row['status'] in ('queued', 'running') or waiting) and cancel_task(row['id']):
            return '已请求取消，保留现有产出。'
        return '当前目标未在排队、运行或等待审批，无需取消。'
    status = '等待处理' if waiting else tasks.status_word(row['status'])
    return (f"持续任务 `{row['id']}` · {status}\n"
            f"验收：{describe(state['criterion'])}\n已执行 {state['steps']} 段，"
            f"已记账 {state['used']:,} / {state['budget']:,} token。\n"
            f"{row['result_summary'] or row['progress_note'] or '等待执行'}")


def instruction(state: dict, objective: str) -> str:
    c = state['criterion']
    rule = (f"宿主只核验任务工作目录里的 `{c['file']}` 是否含这段字面文本：{c['contains']!r}。"
            ' 必须做完实际工作才写入验收产物，不要只写入验收词。'
            ' 若使用 prepare_repository，请把可验收的产物留在任务工作目录。')
    return (f'持续目标（第 {state["steps"] + 1} 段）：\n{objective}\n\n{rule}\n'
            '核对当前产物与前段证据后推进，不重复已完成或回执不明的操作。'
            '只在真正缺少授权或无法判断的事项上等待用户，不扩大权限，也不另外派发后台任务。')


def _file_passed(cwd: str, c: dict) -> bool:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(Path(cwd), flags | os.O_DIRECTORY)
    try:
        parts = PurePosixPath(c['file']).parts
        for part in parts[:-1]:
            child = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.fdopen(os.open(parts[-1], flags, dir_fd=fd), 'rb') as f:
            info = os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
            data = f.read(_MAX_FILE + 1)
            return len(data) <= _MAX_FILE and c['contains'].encode() in data
    finally:
        os.close(fd)


class Evidence:
    """只信本段顶层 SDK 工具回执和宿主读取结果，不信正文的完成声明。"""

    def __init__(self, criterion: dict):
        self.criterion = criterion
        self.pending: dict[str, str] = {}
        self.actions: set[str] = set()

    def observe(self, event) -> None:
        if isinstance(event, ToolInput) and event.parent_id is None:
            if event.name in ('Bash', 'Write', 'Edit', 'MultiEdit', 'NotebookEdit') and len(self.pending) < 100:
                raw = json.dumps([event.name, event.tool_input], sort_keys=True).encode()
                self.pending[event.tool_id] = hashlib.sha256(raw).hexdigest()
        elif isinstance(event, ToolFinished) and event.parent_id is None:
            action = self.pending.pop(event.tool_id, '')
            if event.ok and action and len(self.actions) < 50:
                self.actions.add(action)

    def verified(self, cwd: str) -> bool:
        try:
            return _file_passed(cwd, self.criterion)
        except OSError:
            return False


def checkpoint(state: dict, evidence: Evidence, cwd: str, cost: int, *, blocked: bool) -> tuple[str, str]:
    state['used'] += cost
    state['steps'] += 1
    if blocked:
        return 'failed', '本段有待处理的审批或提问，持续目标已暂停。请查看任务会话和铃铛。'
    if time.time() >= state['deadline']:
        return 'failed', '持续目标达到时限，未自动续跑。'
    if state['used'] >= state['budget']:
        return 'failed', '持续目标达到 token 上限，未自动续跑。'
    if evidence.verified(cwd):
        return 'done', '独立验收通过：' + describe(state['criterion'])
    seen = set(state['seen'])
    state['idle'] = 0 if evidence.actions - seen else state['idle'] + 1
    state['seen'] = sorted(seen | evidence.actions)
    if state['idle'] >= 2 or state['steps'] >= _MAX_STEPS:
        return 'failed', '验收未通过：连续两段无新的执行动作，或已到最大执行段数。'
    return 'queued', f"第 {state['steps']} 段已保存；验收未通过，排队继续。"
