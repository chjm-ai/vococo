"""Agent 的飞书账号选择；凭据仍由官方 CLI 管理。"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile

from .lark_errors import LarkError

_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_IDENTITY = re.compile(r"[a-f0-9]{64}")


def _profile_ok(value) -> bool:
    return isinstance(value, str) and bool(_PROFILE.fullmatch(value))


def _normalize(rows, *, stored: bool) -> list[dict]:
    if not isinstance(rows, list) or len(rows) > 20:
        raise ValueError("飞书账号必须是列表，最多绑定 20 个。")
    result = []
    seen = set()
    for row in rows:
        fields = {"profile", "access", "identity"} if stored else {"profile", "access"}
        if not isinstance(row, dict) or set(row) != fields:
            raise ValueError("飞书账号字段无效。")
        profile, access = row["profile"], row["access"]
        if not _profile_ok(profile) or profile in seen or access not in ("read", "write"):
            raise ValueError("飞书账号无效、重复或权限不正确。")
        if stored and (not isinstance(row["identity"], str) or not _IDENTITY.fullmatch(row["identity"])):
            raise ValueError("飞书账号身份无效。")
        seen.add(profile)
        result.append(dict(row))
    return result


def stored_profiles(meta: dict) -> list[dict] | None:
    # 缺字段才是兼容模式。坏配置不能退回旧的实例权限。
    if "lark_profiles" not in meta:
        return None
    try:
        return _normalize(meta["lark_profiles"], stored=True)
    except ValueError:
        return []


def scope_binding(account: dict) -> str:
    """只在范围回执中传身份摘要，不传登录资料。"""
    return hashlib.sha256(('scope:' + account['identity']).encode()).hexdigest()


def public_profiles(rows: list[dict] | None) -> list[dict] | None:
    if rows is None:
        return None
    return [{"profile": row["profile"], "access": row["access"]} for row in rows]


def _query(binary: str, *args: str):
    try:
        # 不在项目目录里运行；只用官方 CLI 返回的身份元数据，不读凭据文件。
        with tempfile.TemporaryDirectory(prefix="vococo-lark-profiles-") as directory:
            proc = subprocess.run([binary, *args], cwd=directory, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=8, check=True)
        return json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError("读取飞书账号信息失败，请稍后重试。") from exc


def _identity(profile: str, binary: str) -> str | None:
    row = _query(binary, "--profile", profile, "whoami", "--as", "user")
    if not isinstance(row, dict) or row.get("profile") != profile or row.get("available") is not True:
        return None
    person = row.get("onBehalfOf")
    app, user = row.get("appId"), person.get("openId") if isinstance(person, dict) else None
    if not isinstance(app, str) or not app or not isinstance(user, str) or not user:
        return None
    return hashlib.sha256(json.dumps([app, user], ensure_ascii=False).encode()).hexdigest()


def inventory() -> dict[str, dict]:
    binary = shutil.which("lark-cli")
    if not binary:
        raise ValueError("宿主未安装 lark-cli。")
    rows = _query(binary, "profile", "list")
    if not isinstance(rows, list):
        raise ValueError("飞书 CLI 返回了未知的账号列表格式。")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not _profile_ok(row.get("name")):
            continue
        profile = row["name"]
        if profile in result:
            raise ValueError("飞书 CLI 返回了重名账号，请先核对。")
        try:
            identity = _identity(profile, binary)
        except ValueError:
            identity = None
        user = row.get("user")
        result[profile] = {"profile": profile, "label": user[:120] if isinstance(user, str) else profile,
                           "available": identity is not None, "identity": identity}
    return result


def prepare_update(rows, current=(), versions=None) -> list[dict]:
    rows = _normalize(rows, stored=False)
    previous = {row["profile"]: row for row in current or []}
    versions = versions if isinstance(versions, dict) else {}
    return [_prepare_binding(row, previous.get(row["profile"]), versions.get(row["profile"])) for row in rows]


def _prepare_binding(row: dict, old: dict | None, expected) -> dict:
    # 离线也能撤权或保持已有权限；新增和提权才需要核对所选身份。
    if old and (old["access"] == "write" or row["access"] == "read"):
        return {**row, "identity": old["identity"]}
    binary = shutil.which("lark-cli")
    if not binary or not isinstance(expected, str) or not _IDENTITY.fullmatch(expected):
        raise ValueError("请先刷新可用的飞书账号，再绑定或开通写权限。")
    if old and old["identity"] != expected:
        raise ValueError("飞书登录身份已变化，请先解除旧绑定，再绑定新账号。")
    if _identity(row["profile"], binary) != expected:
        raise ValueError("飞书账号不可用或身份已变化，请刷新账号后重新确认。")
    return {**row, "identity": expected}


def session_key() -> str:
    from .. import config
    from ..tools import danger

    return danger.repository_session_key() or config.resolve_session_key("cli", "local")


def for_session(key: str) -> list[dict] | None:
    from .. import config
    from ..memory import agents

    if not key:
        key = session_key()
    if key == "cli:local":
        return agents.read_lark_profiles(agents.GENERAL_ID)
    try:
        agent = agents.agent_for_session(key)
    except ValueError:
        return []
    if agent:
        return agents.read_lark_profiles(agent["id"])
    if key.startswith("web:") and not config.project_hash_from_key(key):
        return agents.read_lark_profiles(agents.GENERAL_ID)
    return []


def select(rows: list[dict] | None, profile: str | None, *, write: bool) -> dict | None:
    if rows is None and profile is None:
        return None
    if not rows:
        raise LarkError("account_not_bound", "当前 Agent 没有绑定飞书账号，不能调用；请在 Agent 设置中绑定。")
    if profile is None:
        if len(rows) > 1:
            names = "、".join(row["profile"] for row in rows)
            raise LarkError("account_ambiguous", f"当前 Agent 绑定了多个飞书账号：{names}。请明确选择账号。")
        profile = rows[0]["profile"]
    account = next((row for row in rows if row["profile"] == profile), None)
    if not account:
        raise LarkError("account_not_bound", "该飞书账号未绑定到当前 Agent；不能换用其他账号。")
    if write and account["access"] != "write":
        raise LarkError("account_read_only", "当前飞书账号对这个 Agent 是只读，不能写入。")
    return account


def manual_web_write(key: str) -> bool:
    """旧任务会话也可从网页手动续聊，但不能把后台执行当成人工请求。"""
    from .. import config
    from ..gateway import clarify
    from ..memory import session_store
    from . import tasks

    ctx = clarify.current()
    if (not key or not ctx or ctx.session_key != key or not ctx.human_web
            or session_store.active_source_access(key) or session_store.active_outbox_resend(key)):
        return False
    if key.startswith('task:'):
        return bool(ctx.turn_id is not None and session_store.has_live_manual_turn(key, ctx.turn_id)
                    and tasks.task_for_session(key))
    return key == config.SESSION_KEY or key.startswith(('web:', 'session:'))


def allow_routine_write(key: str, account: dict) -> bool:
    """可写绑定仅为真人网页轮和同 Agent 的真人持续目标免掉重复确认。"""
    from .. import config
    from ..gateway import clarify
    from ..memory import agents, session_store
    from ..tools import danger
    from . import tasks

    if not key:
        return False
    access = session_store.active_source_access(key)
    if session_store.active_outbox_resend(key) or not danger._lark_policy_source_allowed(key, access):
        return False
    if not access and manual_web_write(key):
        return select(for_session(key), account["profile"], write=True) == account
    if key != config.SESSION_KEY and not key.startswith(("web:", "session:")):
        return False
    inline_id = access.get("inline_goal_id")
    task = tasks.get(inline_id) if inline_id else tasks.task_for_session(key)
    if (not task or task.get("kind") != "goal" or task.get("origin") != "chat"
            or task.get("dispatch_platform") != "web" or task.get("status") != "running"):
        return False
    source = task.get("source_session_key") or ""
    if inline_id:
        turn = clarify.get_context()
        if (not turn or turn.session_key != key or turn.turn_id is None or not tasks.is_inline_goal(task)
                or source != key or access.get("inline_goal_run") != task["run_version"]):
            return False
    elif source == key:
        return False
    captured = tasks.automatic_access(task)
    if ((source != config.SESSION_KEY and not source.startswith(("web:", "session:")))
            or captured.get("session") != source
            or not danger._lark_policy_source_allowed(key, access, captured)
            or any(s.get(flag) for s in (access, captured) for flag in
                   ("remote_brain", "cross_session_delivery", "agy_continuation", "denied"))):
        return False
    owner, author = agents.agent_for_session(key), agents.agent_for_session(source)
    return bool(owner and author and owner["id"] == author["id"]
                and select(for_session(source), account["profile"], write=True) == account)


def verify(account: dict, binary: str) -> None:
    if _identity(account["profile"], binary) != account["identity"]:
        raise ValueError("绑定的飞书账号不可用或登录身份已变化，请在 Agent 设置中核对并重新绑定。")
