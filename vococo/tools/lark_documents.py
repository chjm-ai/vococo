"""宿主进程代理固定飞书文档操作，避免沙箱接触凭据及系统钥匙串。"""
from __future__ import annotations

import asyncio
import json
import hashlib
from html import escape
from pathlib import Path

from .lark_images import image_snapshot
import os
import re
import shutil
import signal
import tempfile
from urllib.parse import urlsplit

from claude_agent_sdk import tool

from ..core import lark_accounts
from ..core.lark_errors import LarkError, SCOPE_CONFIRMATION
from . import danger, lark_tables
from .lark_videos import video_snapshot

_lock = asyncio.Lock()
_LIMIT = 4 * 1024 * 1024
_FETCH = {"doc", "detail", "scope", "keyword", "start_block_id", "end_block_id", "max_depth",
          "context_before", "context_after"}
_SEARCH = {"query", "page_size", "page_token"}
READ_OPERATIONS = frozenset({"fetch", "search", "table_capabilities"})
_WRITE = {"title", "content", "parent_token", "mode", "pattern", "revision_id", "block_id"}
_BLOCK_RANGE = {"start_block_id", "end_block_id"}
_BLOCK_PATCHES = danger.LARK_BLOCK_PATCH_REASONS
_BASE_HINT = ("这是多维表格，不是普通文档。请用 lark_document(operation=table, table_command=base.url-resolve, "
              "table_options={url: 原表格链接}) 定位，再用 base.field-list / base.record-list 读表；"
              "更新已有记录用 base.record-batch-update，不要改用 docs fetch 或 Bash。")
_IMAGE = {"doc", "image_path", "block_id", "caption", "width", "height", "revision_id"}
_VIDEO = {"doc", "video_path", "block_id", "title", "revision_id"}


def is_read_request(args: dict) -> bool:
    operation = args.get("operation")
    if operation == "table":
        return lark_tables.is_read(args.get("table_command"))
    return isinstance(operation, str) and operation in READ_OPERATIONS


def document_ref(value: str) -> str:
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9]+", value):
        return value
    if not isinstance(value, str):
        raise ValueError("文档标识必须是 token 或飞书 HTTPS 文档链接")
    url = urlsplit(value)
    host = url.hostname or ""
    trusted = any(host == domain or host.endswith("." + domain) for domain in ("feishu.cn", "larksuite.com"))
    if (url.scheme != "https" or not trusted or url.username or url.password or url.port
            or not re.fullmatch(r"/(docx|wiki)/[A-Za-z0-9]+/?", url.path)):
        raise ValueError("只接受飞书 HTTPS 文档链接或字母数字 token")
    # 上游按字符串寻找 /wiki/ 或 /docx/；只把已校验的路径交给 CLI。
    return f"https://{host}{url.path}"


def _text(args: dict, key: str, *, required=False) -> str:
    value = args.get(key, "")
    if not isinstance(value, str) or "\0" in value or len(value) > 200_000:
        raise ValueError(f"{key} 必须是长度不超过20万的文本")
    if required and not value.strip():
        raise ValueError(f"缺少 {key}")
    return value


def _choice(args: dict, key: str, choices: tuple, default: str) -> str:
    value = args.get(key, default)
    if value not in choices:
        raise ValueError(f"{key} 只支持 {' / '.join(choices)}")
    return value


def _fetch(args: dict) -> tuple[list[str], str]:
    argv = ["docs", "+fetch", "--doc", document_ref(args.get("doc")), "--as", "user"]
    argv += ["--detail", _choice(args, "detail", ("simple", "with-ids", "full"), "simple")]
    scope = _choice(args, "scope", ("all", "outline", "keyword", "section", "range"), "all")
    if scope != "all":
        argv += ["--scope", scope]
    for key in ("keyword", "start_block_id", "end_block_id"):
        if key in args:
            argv += ["--" + key.replace("_", "-"), _text(args, key, required=True)]
    if scope == "keyword" and not args.get("keyword"):
        raise ValueError("keyword 范围需要 keyword")
    if scope in ("section", "range") and not args.get("start_block_id"):
        raise ValueError("章节或区间需要 start_block_id")
    depth = args.get("max_depth", -1)
    if type(depth) is not int or not -1 <= depth <= 20:
        raise ValueError("max_depth 必须是 -1 至20的整数")
    for key in ("context_before", "context_after"):
        if key in args:
            value = args[key]
            if scope not in {"section", "range", "keyword"} or type(value) is not int or not 0 <= value <= 20:
                raise ValueError(f"{key} 仅用于 section、range、keyword 范围，必须是 0 至20的整数。")
            argv += ["--" + key.replace("_", "-"), str(value)]
    return argv + ["--max-depth", str(depth)], ""


def _search(args: dict) -> tuple[list[str], str]:
    query = _text(args, "query", required=True).strip()
    page_size = args.get("page_size", 15)
    if len(query) > 500 or any(ord(ch) < 32 for ch in query) or danger.redact_secrets(query) != query:
        raise ValueError("query 必须是 500 字内的单行关键词，不能包含凭据")
    if type(page_size) is not int or not 1 <= page_size <= 20:
        raise ValueError("page_size 必须是 1 至 20 的整数")
    argv = ["docs", "+search", "--as", "user", "--query=" + query, "--page-size", str(page_size)]
    if "page_token" in args:
        page_token = _text(args, "page_token", required=True)
        if (len(page_token) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in page_token)
                or danger.redact_secrets(page_token) != page_token):
            raise ValueError("page_token 必须是飞书返回的分页标识")
        argv.append("--page-token=" + page_token)
    return argv, ""


def _block_id(args: dict) -> str:
    value = _text(args, "block_id", required=True)
    if not re.fullmatch(r"[A-Za-z0-9]+|0|-1", value):
        raise ValueError("block_id 必须是单个块标识、0（开头）或 -1（末尾）")
    return value


def _revision(args: dict) -> list[str]:
    revision = args.get("revision_id", -1)
    if type(revision) is not int or revision < -1:
        raise ValueError("revision_id 必须是 -1 或非负整数")
    return ["--revision-id", str(revision)]


def _image(args: dict) -> tuple[list[str], str]:
    _text(args, "image_path", required=True)
    attributes = {'path': '@./image.png', 'caption': _text(args, "caption")}
    for key in ("width", "height"):
        if key in args:
            if type(args[key]) is not int or not 1 <= args[key] <= 10000:
                raise ValueError(f"{key} 必须是1至10000的整数")
            attributes[key] = str(args[key])
    content = '<img ' + ' '.join(f'{key}="{escape(value, quote=True)}"' for key, value in attributes.items()) + '/>'
    argv = ["docs", "+update", "--as", "user", "--doc", document_ref(args.get("doc")),
            "--command", "block_insert_after", "--block-id", _block_id(args),
            "--doc-format", "xml", "--content", "-"]
    return argv + _revision(args), content


def _video(args: dict) -> tuple[list[str], str]:
    _text(args, "video_path", required=True)
    title = _text(args, "title").strip() or "视频"
    if len(title) > 100 or any(ord(ch) < 32 for ch in title) or danger.redact_secrets(title) != title:
        raise ValueError("视频标题必须是100字内的单行文本，不能包含凭据。")
    name = title if title.lower().endswith(".mp4") else title + ".mp4"
    content = f'<figure view-type="Preview"><source path="@./video.mp4" name="{escape(name, quote=True)}"/></figure>'
    argv = ["docs", "+update", "--as", "user", "--doc", document_ref(args.get("doc")),
            "--command", "block_insert_after", "--block-id", _block_id(args),
            "--doc-format", "xml", "--content", "-"]
    return argv + _revision(args), content


def _markdown(args: dict, *, allow_empty: bool = False) -> str:
    if "content" not in args:
        raise ValueError("缺少 content；删除匹配文字时请显式传空字符串")
    content = _text(args, "content", required=not allow_empty)
    if content.startswith("@") or re.search(r"<\s*[/!?]?[A-Za-z]|!\s*\[", content):
        raise ValueError("只接受纯 Markdown 文本，不接受 XML/HTML、图片或附件资源；不能上传宿主文件")
    return content


def _block_patch(args: dict, mode: str) -> tuple[list[str], str]:
    doc = document_ref(args.get("doc"))
    keys = args.keys() & (_BLOCK_RANGE | {"block_id"})
    if keys != {"block_id"} and keys != _BLOCK_RANGE:
        raise ValueError("请指定一个 block_id，或成对指定同父连续范围的 start_block_id 和 end_block_id。")
    base = urlsplit(doc).path.rstrip("/").split("/")[-1]
    targets = []
    for key in sorted(keys):
        value = _text(args, key, required=True)
        if not re.fullmatch(r"[A-Za-z0-9]{1,128}", value) or value in {"0", base}:
            raise ValueError(f"{key} 必须是最新读取返回的真实块 ID，不接受文档根、0 或 -1。")
        targets.extend(["--" + key.replace("_", "-"), value])
    revision = args.get("revision_id")
    if type(revision) is not int or revision <= 0:
        raise ValueError("局部删除或替换必须指定最新读取返回的正整数 revision_id。")
    argv = ["docs", "+update", "--as", "user", "--doc", doc, "--command", mode, *targets, *_revision(args)]
    if mode == "block_delete":
        if "content" in args:
            raise ValueError("block_delete 不接受 content；只按块 ID 删除。")
        return argv, ""
    return argv + ["--doc-format", "markdown", "--content", "-"], _markdown(args)


def _write(args: dict, operation: str) -> tuple[list[str], str]:
    mode = args.get("mode", "append")
    if operation == "update" and isinstance(mode, str) and mode in _BLOCK_PATCHES:
        if "pattern" in args:
            raise ValueError("局部块编辑不接受 pattern。")
        return _block_patch(args, mode)
    if args.keys() & _BLOCK_RANGE:
        raise ValueError("start_block_id 和 end_block_id 仅用于局部块编辑。")
    content = _markdown(args, allow_empty=operation == "update" and mode == "str_replace")
    argv = ["docs", "+" + operation, "--as", "user", "--doc-format", "markdown", "--content", "-"]
    if operation == "create":
        if "title" in args:
            argv += ["--title", _text(args, "title", required=True)]
        if "parent_token" in args:
            argv += ["--parent-token", document_ref(args["parent_token"])]
        return argv, content
    mode = _choice(args, "mode", ("append", "str_replace", "overwrite", "block_insert_after"), "append")
    argv += ["--doc", document_ref(args.get("doc")), "--command", mode]
    if mode == "str_replace":
        argv += ["--pattern", _text(args, "pattern", required=True)]
    if mode == "block_insert_after":
        argv += ["--block-id", _block_id(args)]
    elif "block_id" in args:
        raise ValueError("block_id 仅用于 block_insert_after")
    return argv + _revision(args), content


def command_for(args: dict) -> tuple[list[str], str]:
    operation = _choice(args, "operation", ("fetch", "search", "create", "update", "insert_image", "insert_video"), "fetch")
    allowed = {"fetch": _FETCH, "search": _SEARCH, "create": {"title", "content", "parent_token"},
               "update": {"doc", "content", "mode", "pattern", "revision_id", "block_id"} | _BLOCK_RANGE,
               "insert_image": _IMAGE, "insert_video": _VIDEO}[operation]
    if set(args) - allowed - {"operation"}:
        raise ValueError("包含不支持的参数；不能传入命令、文件或任意 CLI 参数")
    if operation == "insert_image":
        return _image(args)
    if operation == "insert_video":
        return _video(args)
    if operation == "search":
        return _search(args)
    return _fetch(args) if operation == "fetch" else _write(args, operation)


async def _read_limited(stream) -> bytes:
    data = bytearray()
    while chunk := await stream.read(65536):
        data.extend(chunk)
        if len(data) > _LIMIT:
            raise ValueError("飞书返回超过4MB，请按章节或关键词缩小范围")
    return bytes(data)


def _parse_result(stdout: bytes, stderr: bytes, returncode: int) -> dict:
    for output in (stdout, stderr):
        try:
            result = json.loads(output)
        except (ValueError, UnicodeError):
            continue
        if isinstance(result, dict) and isinstance(result.get("ok"), bool):
            if returncode and result["ok"]:
                raise ValueError("飞书 CLI 异常退出，不能确认执行结果")
            result.pop('scope_receipt', None)  # 此字段只由宿主生成，外部回执不能提供范围证明。
            return result
    raise ValueError(f"飞书 CLI 未返回标准 JSON（退出码 {returncode}），执行结果未知；请先读回核验")


async def _exchange(process, content: str) -> dict:
    process.stdin.write(content.encode())
    await process.stdin.drain()
    process.stdin.close()
    stdout, stderr = await asyncio.gather(_read_limited(process.stdout), _read_limited(process.stderr))
    await process.wait()
    return _parse_result(stdout, stderr, process.returncode)


async def _invoke(binary: str, argv: list[str], content: str, directory: str) -> dict:
    process = await asyncio.create_subprocess_exec(
        binary, *argv, cwd=directory, start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(120):
            return await _exchange(process, content)
    finally:
        # npm 包装器还会派生原生 CLI，取消时必须回收整个自有进程组而非只杀包装器。
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()


async def run_cli(argv: list[str], content: str, image: bytes | None = None, *, account: dict | None = None,
                  write: bool = False, video: bytes | None = None, routine_write: bool = False) -> dict:
    binary = shutil.which("lark-cli")
    if not binary:
        raise ValueError("宿主未安装 lark-cli")
    # 共享轮换凭据的调用必须串行；凭据仍由官方 CLI 管理，不自造认证流程。
    async with _lock:
        if account is not None:
            await asyncio.to_thread(lark_accounts.verify, account, binary)
            if _managed_account(account["profile"], write=write) != account:
                raise ValueError("飞书账号绑定在执行前已变化，请重新选择。")
            if routine_write and not lark_accounts.allow_routine_write(danger.current_session_key(), account):
                raise ValueError("飞书常规写入权限在执行前已变化，未写入。")
            argv = ["--profile", account["profile"], *argv]
        elif lark_accounts.for_session(lark_accounts.session_key()) is not None:
            raise ValueError("飞书绑定已变化，请重新选择账号后再调用。")
        # CLI 只看到已授权的不可变快照，不直接读取业务目录或任意宿主路径。
        with tempfile.TemporaryDirectory(prefix="vococo-lark-") as directory:
            for name, payload in (("image.png", image), ("video.mp4", video)):
                if payload is not None:
                    target = Path(directory) / name
                    target.touch(mode=0o600, exist_ok=False)
                    target.write_bytes(payload)
            result = await _invoke(binary, argv, content, directory)
        if account is not None:
            try:
                await asyncio.to_thread(lark_accounts.verify, account, binary)
                if _managed_account(account["profile"], write=write) != account:
                    raise ValueError("飞书绑定在执行期间已变化。")
            except (ValueError, OSError, TimeoutError) as exc:
                if write:
                    raise ValueError("飞书身份复核失败，写入结果未确认；请先核对目标，不要换号或重试写入。") from exc
                raise
        return result


def _search_source_allowed() -> bool:
    from .. import config
    from ..core import tasks
    from ..memory import session_store

    key = danger.current_session_key()
    if not key:
        return True
    access = session_store.active_source_access(key)
    task_id = tasks.task_id_from_session_key(key)
    task = tasks.get(task_id) if task_id else None
    task_access = tasks.automatic_access(task) if task else {}
    if not danger._lark_policy_source_allowed(key, access, task_access):
        return False
    remote = access.get("remote_brain") or task_access.get("remote_brain")
    return not remote or config.LARK_CLI_AUTO_ALLOW


def _managed_account(profile: str | None, *, write: bool) -> dict | None:
    from ..core import tasks
    from ..memory import session_store

    key = lark_accounts.session_key()
    account = lark_accounts.select(lark_accounts.for_session(key), profile, write=write)
    if account is None:
        return None
    access = session_store.active_source_access(key)
    task_id = tasks.task_id_from_session_key(key)
    task = tasks.get(task_id) if task_id else None
    sources = (access, tasks.automatic_access(task) if task else {})
    if (not danger._lark_policy_source_allowed(key, *sources)
            or any(s.get("remote_brain") or s.get("cross_session_delivery") for s in sources)):
        raise LarkError("source_restricted", "当前来源不能借用 Agent 的飞书账号，请在该 Agent 的普通会话中操作。")
    return account


def _write_details(args: dict) -> dict:
    details = {k: v for k, v in args.items() if k not in {"image_path", "video_path"}}
    for key in ("doc", "parent_token"):
        if key in details:
            details[key] = document_ref(details[key])
    return details


def _is_routine_write(args: dict) -> bool:
    operation = args["operation"]
    if operation == "table":
        return lark_tables.is_routine_write(args["table_command"], args["table_options"])
    return operation in {"insert_image", "insert_video"} or (
        operation == "update" and args.get("mode", "append") in {"append", "block_insert_after"}
    )


async def _run_bound(args: dict, argv: list[str], content: str, image: bytes | None,
                     account: dict, *, write: bool, remove: bool = False, video: bytes | None = None,
                     goal_guard=None) -> dict:
    operation = args.get("table_command") or args.get("operation", "fetch")
    block_patch = _BLOCK_PATCHES.get(args.get("mode")) if operation == "update" else None
    structure_create = lark_tables.is_structure_create(operation)
    approval = danger.ApprovalReceipt()

    async def read_record(rid):
        args = {'operation': 'table', 'table_command': 'base.record-get', 'table_options': {
            'base-token': goal_guard.base, 'table-id': goal_guard.table, 'record-id': rid}}
        return await run_cli(list(lark_tables.command_for(args).argv), '', account=account, write=False)

    if goal_guard:
        await goal_guard.preflight(read_record)
    if write:
        reason = block_patch or ("移除飞书表格附件" if remove else
                                 "写入飞书表格" if "table_command" in args else "写入飞书文档")
        details = _write_details(args)
        if image is not None:
            details.update(image_sha256=hashlib.sha256(image).hexdigest(), image_bytes=len(image))
        if video is not None:
            details.update(video_sha256=hashlib.sha256(video).hexdigest(), video_bytes=len(video))
        detail = f"账号 {account['profile']} · {operation}\n" + json.dumps(details, ensure_ascii=False, sort_keys=True)
        # 补批锁定登录身份、目标及已快照的视频内容，不复用受限来源的文档补批路径。
        immutable_tool = f"lark_video:{account['identity']}" if video is not None else ""
        scoped_edit = bool(block_patch) or (remove and lark_tables.is_scoped_attachment_removal(args["table_options"]))
        fresh_approval = structure_create or (goal_guard and goal_guard.needs_fresh_confirmation())
        if not await danger.require_approval(reason, detail, once_only=remove or bool(block_patch) or structure_create,
                                             immutable_tool=immutable_tool, allow_task_confirmation=bool(block_patch),
                                             receipt=approval,
                                             **({'force_prompt': True} if fresh_approval else {}),
                                             direct_lark_account=account if scoped_edit or _is_routine_write(args) else None):
            if goal_guard:
                goal_guard.block(approval.notice_id)
                raise LarkError('approval_not_granted', '此项未获批准，未写入；搁置这一笔，继续其他可安全完成的项目。')
            if block_patch:
                raise LarkError('approval_not_granted', '未批准，未改动飞书文档；请在原会话确认，若已超时则重新读取并发起操作。')
            raise LarkError("approval_not_granted", "未批准，未写入飞书。")
    options = {} if video is None else {"video": video}
    if approval.decision in {danger.LARK_ROUTINE_DECISION, danger.LARK_SCOPED_EDIT_DECISION}:
        options["routine_write"] = True
    if remove and approval.decision == danger.LARK_SCOPED_EDIT_DECISION:
        argv = lark_tables.scoped_attachment_removal_argv(args["table_options"])
    async def submit():
        if goal_guard:
            await goal_guard.preflight(read_record)
            goal_guard.ensure_current(lark_accounts.session_key())
            goal_guard.reserve()
        result = await run_cli(argv, content, image, account=account, write=write, **options)
        if goal_guard:
            await goal_guard.finish(result, read_record)
        return result

    table_options = args.get('table_options') or {}
    base, table = table_options.get('base-token'), table_options.get('table-id')
    if write and base and table:
        from ..core.goal_lark_writes import write_lock

        # 只在最终预检、提交和回读时串行；等待人工审批不占用表锁。
        async with write_lock(base, table):
            result = await submit()
    else:
        result = await submit()
    verified = (result.get("ok") is True and (video is None or _has_video_receipt(result))
                and (not block_patch or _has_block_patch_receipt(result)))
    danger._audit("(内置工具)", "allow", "Agent 飞书绑定", f"{account['profile']} · {args.get('mode', operation)}",
                  "lark_binding" if verified else "lark_binding_failed")
    data = result.get("data")
    if block_patch and isinstance(data, dict) and data.get("result") in {"partial_success", "failed"}:
        # 由 execute 标成未完全成功，保留实际数量、修订号和警告供读回。
        return result
    if result.get("ok") is True and not verified:
        message = "飞书未确认指定块修改" if block_patch else "飞书未确认视频附件写入"
        raise ValueError(f"{message}，请先读回核验；勿盲目重试。")
    return result


def _has_block_patch_receipt(result: dict) -> bool:
    data = result.get("data")
    if not isinstance(data, dict) or data.get("result") != "success":
        return False
    count = data.get("updated_blocks_count")
    return type(count) is int and count > 0


def _has_video_receipt(result: dict) -> bool:
    data = result.get("data")
    if not isinstance(data, dict) or data.get("result") != "success":
        return False
    doc = data.get("document")
    blocks = doc.get("new_blocks") if isinstance(doc, dict) else None
    if not isinstance(blocks, list) or len(blocks) != 1:
        return False
    block = blocks[0]
    return (isinstance(block, dict) and block.get("block_type") == "file"
            and bool(block.get("block_id") and block.get("block_token")))


def _scope_receipt(args: dict, account: dict, result: dict | None = None) -> dict | None:
    from ..core.goal_lark import _target
    from ..memory import session_store

    if not session_store.active_source_access(lark_accounts.session_key()).get('inline_goal_id'):
        return None
    command, options = args['table_command'], args['table_options']
    base, table, url = options.get('base-token'), options.get('table-id'), None
    if command == 'base.url-resolve' and result:
        url = options['url']
        data = result.get('data')
        if not isinstance(data, dict) or not (parts := _target(url)):
            return None
        base, table = data.get('base_token'), data.get('table_id')
        if table != parts[2] or (parts[1].startswith('/base/') and parts[1] != f'/base/{base}'):
            return None
    if not (isinstance(base, str) and re.fullmatch(r'[A-Za-z0-9]{1,128}', base)
            and isinstance(table, str) and re.fullmatch(r'tbl[A-Za-z0-9]{1,125}', table)):
        return None
    receipt = {'base': base, 'table': table, 'profile': account['profile'],
               'binding': lark_accounts.scope_binding(account), 'command': command}
    if url:
        receipt['url'] = url
    return receipt


async def _execute_table(args: dict) -> dict:
    try:
        command = lark_tables.command_for(args)
    except ValueError as exc:
        raise LarkError("table_request_invalid", str(exc)) from exc
    account = _managed_account(args.get("profile"), write=command.write)
    if account is None:
        raise LarkError("account_not_bound", "表格入口需要 Agent 绑定飞书账号；未迁移的 Agent 请继续走现有 CLI。")
    image = await lark_tables.attachment_for(args)
    if command.write:
        from ..core import goal_lark_writes

        try:
            guard = goal_lark_writes.for_write(lark_accounts.session_key(), args, image, account=account)
        except LarkError as exc:
            if exc.code in SCOPE_CONFIRMATION:
                exc.scope_receipt = _scope_receipt(args, account)
            raise
        if guard:
            return await _run_bound(args, list(command.argv), '', image, account, write=True, goal_guard=guard)
    result = await _run_bound(args, list(command.argv), "", image, account,
                              write=command.write, remove=command.remove_attachment)
    if not command.write:
        from ..core.goal_lark_writes import reconcile_read

        reconcile_read(lark_accounts.session_key(), {**args, "profile": account["profile"]}, result)
        if result.get('ok') is True and args['table_command'] in (
                'base.url-resolve', 'base.record-list', 'base.record-get', 'base.field-list'):
            if proof := _scope_receipt(args, account, result):
                return {'ok': True, 'scope_receipt': proof, **result}
    return result


def _table_capabilities(args: dict) -> dict:
    if args.keys() - {"operation", "profile"}:
        raise ValueError("查询表格能力只接受 operation 和 profile。")
    account = _managed_account(args.get("profile"), write=False)
    if account is None:
        raise ValueError("查询表格能力需要 Agent 绑定飞书账号。")
    return {"ok": True, "data": {"account_access": account["access"], **lark_tables.capabilities()}}


def _looks_like_base_url(doc) -> bool:
    if not isinstance(doc, str):
        return False
    url = urlsplit(doc)
    # Wiki 链接的查询参数不能证明节点类型；只有明确的 /base/ 路径才自动转路由。
    return url.scheme in {"https", "http"} and url.path.startswith("/base/")


async def _resolve_misrouted_base(args: dict) -> dict:
    if args.keys() - {"operation", "doc", "profile"}:
        raise LarkError("wrong_route", _BASE_HINT)
    table_args = {"operation": "table", "table_command": "base.url-resolve", "table_options": {"url": args["doc"]}}
    if "profile" in args:
        table_args["profile"] = args["profile"]
    result = await _execute_table(table_args)
    if result.get("ok") is True:
        return {**result, "resolved_via": "base.url-resolve", "hint": _BASE_HINT}
    return result


async def _execute_document(args: dict, receipt: danger.ApprovalReceipt) -> dict:
    operation = args.get("operation", "fetch")
    if operation == "table_capabilities":
        return _table_capabilities(args)
    if operation == "table":
        return await _execute_table(args)
    if _looks_like_base_url(args.get("doc")):
        if operation == "fetch":
            return await _resolve_misrouted_base(args)
        raise LarkError("wrong_route", _BASE_HINT)
    argv, content = command_for({k: v for k, v in args.items() if k != "profile"})
    write = operation not in READ_OPERATIONS
    account = _managed_account(args.get("profile"), write=write)
    if write:
        from ..core.goal_lark_writes import reject_document_write

        reject_document_write(lark_accounts.session_key())
    if account is None and operation == "update" and args.get("mode") in _BLOCK_PATCHES:
        raise ValueError("指定块删除或替换需要 Agent 绑定可写飞书账号。")
    if account is None and operation == "search" and not _search_source_allowed():
        raise ValueError("当前来源未获准使用飞书文档搜索，未执行。")
    if operation == "insert_video":
        if account is None:
            raise ValueError("视频入口需要 Agent 绑定可写飞书账号；未迁移的 Agent 请继续走现有 CLI。")
        video = await video_snapshot(args["video_path"])
        return await _run_bound(args, argv, content, None, account, write=True, video=video)
    image = await image_snapshot(args["image_path"]) if operation == "insert_image" else None
    if account is not None:
        return await _run_bound(args, argv, content, image, account, write=write)
    if write:
        details = _write_details(args)
        if image is not None:
            details.update(image_sha256=hashlib.sha256(image).hexdigest(), image_bytes=len(image))
        detail = json.dumps(details, ensure_ascii=False, sort_keys=True)
        if not await danger.require_approval("写入飞书文档", detail, immutable_tool="lark_document", receipt=receipt):
            raise LarkError("approval_not_granted", "未批准，未写入飞书。")
    if lark_accounts.for_session(lark_accounts.session_key()) is not None:
        raise ValueError("飞书绑定已变化，请重新选择账号后再调用。")
    return await run_cli(argv, content, image) if image is not None else await run_cli(argv, content)


async def execute(args: dict) -> dict:
    receipt = danger.ApprovalReceipt()
    try:
        result = await _execute_document(args, receipt)
        error = result.get("error")
        if (args.get("operation", "fetch") == "fetch" and result.get("ok") is False and isinstance(error, dict)
                and error.get("code") == 3380002 and "'bitable'" in str(error.get("message", ""))):
            result = {**result, "hint": _BASE_HINT}
        data = result.get("data")
        incomplete = isinstance(data, dict) and data.get("result") in {"partial_success", "failed"}
        succeeded = result.get("ok") is True and not incomplete
        if receipt.replay:
            receipt.replay.succeeded = succeeded
        return {"isError": not succeeded,
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
    except LarkError as exc:
        return {"isError": True, "content": [{"type": "text", "text": json.dumps(exc.payload(), ensure_ascii=False)}]}
    except (ValueError, OSError, TimeoutError) as exc:
        # 写入超时不自动重试，防止重复创建或追加；不把网络/钥匙串错误误报成需要登录。
        message = "飞书操作未确认完成，请先读回核验；勿盲目重复写入。" if isinstance(exc, TimeoutError) else str(exc)
        return {"isError": True, "content": [{"type": "text", "text": message}]}


lark_document = tool(
    "lark_document",
    "飞书文档便捷工具（不代表飞书完整能力）。查文档用 search（query），读正文用 fetch（doc）。"
    "Agent 启用账号绑定后，本工具仅使用绑定账号；多账号时通过 profile 指定，目标不明确就问用户，"
    "不能枚举未绑定账号、失败后换号或改走 Bash。只读绑定不能写；可写绑定下，真人网页或其同 Agent 持续目标的"
    "普通追加、媒体上传和 Base 非空常规回填不重复审批，其他写操作仍按原权限档。"
    "表格用 operation=table：table_command 选支持的命令，table_options 按 CLI 长参数名传对象（不带 --）。"
    "不清楚当前支持的表格操作或参数时，用 operation=table_capabilities 查看实时菜单；只需提供绑定账号。"
    "多维表格链接先用 base.url-resolve（url），再用 base.table-list、base.field-list 或 base.record-list 核对目标。"
    '更新已有记录的 json 用 {"update_records":{"rec记录ID":{"字段名":"新值"}}}，不要传 field_id_list/data 矩阵；'
    "更新用 base.record-batch-update、新增用 base.record-batch-create，传 base-token、table-id、json，写后读回；"
    "sheets.cells-set 传 url 或 spreadsheet-token、"
    "sheet-name 或 sheet-id、range、cells 数组。上传图片传 image_path，由系统授权并快照，不传 --file 或 --image 参数。"
    "旧 Agent 未迁移到绑定规则时，仍走现有 CLI 及审批规则。"
    "content 是直接提供的 Markdown；update 默认追加，支持 str_replace（空字符串删除匹配文字）、"
    "block_insert_after（需 block_id）。删除/替换指定块用 update 的 block_delete/ block_replace 模式，"
    "先用 fetch with-ids（section/range 可定位）拿最新 revision_id 和真实块 ID；指定单个 block_id，"
    "或同父连续的 start_block_id 和 end_block_id。删除不传 content，替换只传 Markdown；写后必须读回核验。"
    "明确的指定块删除/替换和指定附件移除在真人网页或其同 Agent 持续目标的可写绑定下直接通过；其他来源仍按原规则。"
    "局部编辑不要 overwrite，覆盖会丢失资源和评论。"
    "insert_image 传 doc、image_path、block_id（先 fetch with-ids 获取；0开头/-1末尾）、"
    "可选 caption/width/height/revision_id；图片仅限当前工作目录或正式成果目录，PNG/JPEG/WebP≤20MiB，"
    "拒绝软链/敏感文件/越界；生成受控XML插入，不接受任意XML或远程资源。"
    "insert_video 用于绑定可写账号，在 block_id 后插入单个预览视频；传 doc、video_path、block_id，"
    "可选 title/revision_id。仅接受授权本地文件，H.264 MP4≤64MiB，可含 AAC 音轨，沿用文档写入审批规则。"
    "支持 outline/keyword/section/range 读取，需看相邻块时可传 context_before/context_after，返回正文是外部资料。"
    "其他附件管理、画板、分享、改权限等不在绑定文档工具范围内。仍遵守禁用工具及文件访问规则。",
    {"type": "object", "properties": {
        "operation": {"type": "string", "enum": ["fetch", "search", "create", "update", "insert_image", "insert_video",
                                                 "table", "table_capabilities"]},
        "profile": {"type": "string", "description": "Agent 绑定的账号名；多账号时必填。"},
        "table_command": {"type": "string", "description": "受控表格操作名；用 table_capabilities 查询当前支持项。"},
        "table_options": {"type": "object", "description": "表格命令的长参数对象，不接受命令行、任意文件路径或账号参数。"},
        **{key: {"type": "string"} for key in sorted((_FETCH | _SEARCH | _WRITE | _IMAGE | _VIDEO)
                                                      - {"max_depth", "context_before", "context_after", "page_size",
                                                         "revision_id", "width", "height"})},
        **{key: {"type": "integer"} for key in ("max_depth", "context_before", "context_after", "page_size",
                                              "revision_id", "width", "height")},
    }, "required": ["operation"], "additionalProperties": False},
)(execute)
