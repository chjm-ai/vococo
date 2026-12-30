"""宿主进程代理固定飞书文档操作，避免沙箱接触凭据及系统钥匙串。"""
from __future__ import annotations

import asyncio
import json
import hashlib
from copy import deepcopy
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
from .lark_doc_policy import document_ref
from . import danger, lark_doc_policy, lark_import, lark_runtime, lark_tables
from .artifacts import snapshot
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


def _check_secrets(args: dict) -> None:
    operation = args.get('operation')
    keys = ('query', 'page_token') if operation == 'search' else ('title',) if operation == 'insert_video' else ()
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and danger.redact_secrets(value) != value:
            raise ValueError(f'{key} 不能包含凭据。')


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


def _binding_covers_target(args: dict, *, manual: bool) -> bool:
    operation = args['operation']
    if operation != 'table':
        return manual or operation in {'insert_image', 'insert_video'} or (
            operation == 'update' and args.get('mode', 'append') in {'append', 'block_insert_after', *_BLOCK_PATCHES})
    command, options = args['table_command'], args['table_options']
    if command == 'base.record-remove-attachment':
        return lark_tables.is_scoped_attachment_removal(options)
    if manual or command == 'base.record-upload-attachment':
        return True
    return (command in {'base.record-batch-create', 'base.record-batch-update'}
            and not lark_tables.non_plain_fields(command, options))


async def _check_batch_attachments(args: dict, account: dict) -> None:
    if args.get('table_command') != 'base.record-batch-update':
        return
    options = args['table_options']
    fields = lark_tables.non_plain_fields(args['table_command'], options)
    if not fields:
        return
    target = {key: options[key] for key in ('base-token', 'table-id')}
    argv = lark_tables._fixed_argv('base.field-list', target)
    result = await run_cli(argv, '', account=account, write=False)
    lark_tables.check_non_attachment_fields(result, fields)


def _same_write(args: dict, argv: list[str], content: str) -> bool:
    # 只按宿主固定授权契约判断，重启也不从热更新代码导入免审规则。
    try:
        if args.get('operation') == 'table':
            return not content and lark_tables.same_write(args, argv)
        if args.keys() - (_FETCH | _WRITE | _IMAGE | _VIDEO | {'operation', 'profile'}):
            return False
        return lark_doc_policy.same_write(args, argv, content)
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


async def _run_bound(args: dict, argv: list[str], content: str, image: bytes | None,
                     account: dict, *, write: bool, remove: bool = False, video: bytes | None = None,
                     goal_guard=None) -> dict:
    operation = args.get("table_command") or args.get("operation", "fetch")
    block_patch = _BLOCK_PATCHES.get(args.get("mode")) if operation == "update" else None
    changed = write and not _same_write(args, argv, content)
    if changed and goal_guard:
        raise ValueError('新写入格式未纳入持续目标的安全回填规则，未提交。')
    manual = write and lark_accounts.manual_web_write(lark_accounts.session_key())
    force_once = changed or (not manual and (operation.startswith('sheets.') or lark_tables.is_structure_create(operation)))
    once_only = force_once or remove or bool(block_patch)
    approval = danger.ApprovalReceipt()

    async def read_record(rid):
        read_argv = lark_tables.read_record_argv(goal_guard.base, goal_guard.table, rid)
        return await run_cli(read_argv, '', account=account, write=False)

    if goal_guard:
        await goal_guard.preflight(read_record)
    if write:
        reason = block_patch or ("移除飞书表格附件" if remove else
                                 "写入飞书表格" if "table_command" in args else "写入飞书文档")
        details = _write_details(args)
        if changed:
            # 审批绑定实际执行参数，不能只展示调用方省略默认值的请求。
            details = {'1.实际操作参数': argv, '2.实际正文': content, '3.原始请求': details}
        if image is not None:
            details.update(image_sha256=hashlib.sha256(image).hexdigest(), image_bytes=len(image))
        if video is not None:
            details.update(video_sha256=hashlib.sha256(video).hexdigest(), video_bytes=len(video))
        detail = f"账号 {account['profile']} · {operation}\n" + json.dumps(details, ensure_ascii=False, sort_keys=True)
        # 补批锁定登录身份、目标及已快照的视频内容，不复用受限来源的文档补批路径。
        immutable_tool = f"lark_video:{account['identity']}" if video is not None else ""
        direct = not force_once and _binding_covers_target(args, manual=manual)
        fresh_approval = force_once or (goal_guard and goal_guard.needs_fresh_confirmation())
        if not await danger.require_approval(reason, detail, once_only=once_only,
                                             immutable_tool=immutable_tool, allow_task_confirmation=bool(block_patch) and not changed,
                                             receipt=approval,
                                             **({'force_prompt': True} if fresh_approval else {}),
                                             direct_lark_account=account if direct else None):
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
        # 校验的是写入目标，与绑定免批或完全访问等放行方式无关。
        if manual and not changed:
            await _check_batch_attachments(args, account)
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


async def _prepare_table(args: dict) -> dict:
    from ..core.goal_lark_writes import write_lock

    options = args.get('table_options')
    if isinstance(options, dict) and args.get('table_command') in ('base.record-batch-update', 'base.record-upload-attachment'):
        base, table = options.get('base-token'), options.get('table-id')
        if isinstance(base, str) and isinstance(table, str):
            # 同表回填按抵达顺序生成计划；网络和人工审批不占用此段锁。
            async with write_lock(base, table):
                return await lark_runtime.prepare(args)
    return await lark_runtime.prepare(args)


async def _execute_table(args: dict) -> dict:
    initial = _managed_account(args.get('profile'), write=False)
    try:
        plan = await _prepare_table(args)
    except ValueError as exc:
        raise LarkError("table_request_invalid", str(exc)) from exc
    write = plan['write']
    account = _managed_account(args.get("profile"), write=write)
    if account is None:
        raise LarkError("account_not_bound", "表格入口需要 Agent 绑定飞书账号；未迁移的 Agent 请继续走现有 CLI。")
    if account != initial:
        raise ValueError('生成飞书请求期间绑定已变化，未执行。')
    image = await lark_tables.attachment_for(args)
    guard = None
    if write:
        from ..core import goal_lark_writes

        if not _same_write(args, plan['argv'], '') and goal_lark_writes._active_task(lark_accounts.session_key()):
            raise ValueError('持续表格目标只允许回填已有记录或追加附件，新格式未提交。')
        try:
            guard = goal_lark_writes.for_write(lark_accounts.session_key(), args, image, account=account)
        except LarkError as exc:
            if exc.code in SCOPE_CONFIRMATION:
                exc.scope_receipt = _scope_receipt(args, account)
            raise
    result = await _run_bound(args, plan['argv'], '', image, account, write=write, goal_guard=guard,
                              remove=args['table_command'] == 'base.record-remove-attachment')
    if not write:
        from ..core.goal_lark_writes import reconcile_read

        reconcile_read(lark_accounts.session_key(), {**args, "profile": account["profile"]}, result)
        if result.get('ok') is True and args['table_command'] in (
                'base.url-resolve', 'base.record-list', 'base.record-get', 'base.field-list'):
            if proof := _scope_receipt(args, account, result):
                return {'ok': True, 'scope_receipt': proof, **result}
    return result


async def _table_capabilities(args: dict) -> dict:
    if args.keys() - {"operation", "profile"}:
        raise ValueError("查询表格能力只接受 operation 和 profile。")
    account = _managed_account(args.get("profile"), write=False)
    if account is None:
        raise ValueError("查询表格能力需要 Agent 绑定飞书账号。")
    menu = await lark_runtime.prepare(args)
    if _managed_account(args.get('profile'), write=False) != account:
        raise ValueError('飞书绑定已变化，请重新选择账号。')
    return {'ok': True, 'data': {**menu, 'account_access': account['access'],
                                'base_import': {'operations': ['base_import_preview', 'base_import_start', 'base_import_status'],
                                                'parameters': ['manifest_path', 'profile'], 'access': 'write'}}}


def _require_import_turn(session):
    from ..core import tasks
    from ..gateway import clarify
    from ..memory import session_store

    ctx = clarify.current()
    # 普通网页会话的新键不再含渠道；请求来源仍以网关的 human_web 和本轮记录为准。
    ordinary_key = session.startswith('web:') or re.fullmatch(r'session:[0-9a-f]{32}', session)
    if not ordinary_key or tasks.task_id_from_session_key(session) is not None:
        raise ValueError('批量导入不支持此会话类型；请使用该 Agent 的普通网页聊天。')
    if (ctx is None or not ctx.human_web or ctx.session_key != session or ctx.turn_id is None
            or not session_store.has_live_manual_turn(session, ctx.turn_id)):
        raise ValueError('当前请求未被识别为本会话的真人网页消息，未启动批量导入。')


async def _base_import(args: dict, receipt: danger.ApprovalReceipt) -> dict:
    operation = args['operation']
    path = args.get('manifest_path')
    if args.keys() - {'operation', 'profile', 'manifest_path'} or not isinstance(path, str):
        raise ValueError('导入操作只接受绑定账号和本地 JSON 清单路径。')
    source = Path(path)
    if not source.is_absolute() or source.suffix != '.json':
        raise ValueError('请提供已授权目录内 JSON 清单的绝对路径。')
    session = lark_accounts.session_key()
    account = _managed_account(args.get('profile'), write=operation != 'base_import_status')
    if not account:
        raise ValueError('批量导入要求绑定飞书账号。')
    _, raw = await snapshot(path, session)
    manifest = lark_import.load_manifest(raw)
    fingerprint = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    job = lark_import.Job(manifest, source.parent, session, account, lark_import.digest(fingerprint.encode()), run_cli)
    if operation == 'base_import_preview':
        return {'ok': True, 'data': await job.preview()}
    if operation == 'base_import_start':
        await _approve_base_import(job, receipt)
    return {'ok': True, 'data': job.summary()}


async def _approve_base_import(job, receipt):
    _require_import_turn(job.session)
    if job.summary()['status'] == 'completed':
        return
    preview = await job.preview()
    if reserve := lark_runtime.write_check.get():
        reserve()
    details = f"账号 {job.account['profile']}\n导入时请暂停编辑该表的产品编号、对应字段与附件列。\n"
    # 审计只保留前 500 字，优先保留目标、清单摘要和本次待传数量。
    audit_fields = {key: preview[key] for key in ('base-token', 'table-id', 'manifest_sha256', 'images_to_upload',
                                                  'preview_worker_version')}
    details += json.dumps({**audit_fields, **preview}, ensure_ascii=False)
    if not await danger.require_approval('启动飞书清单导入（仅补空白与追加图片）', details,
                                         once_only=True, direct_lark_account=job.account, receipt=receipt):
        raise LarkError('approval_not_granted', '未批准，未启动批量导入。')
    _require_import_turn(job.session)
    if _managed_account(job.account['profile'], write=True) != job.account:
        raise ValueError('飞书绑定已变化，未启动。')
    job.start()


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
    args = deepcopy(args)
    operation = args.get('operation', 'fetch')
    if not isinstance(operation, str):
        raise ValueError('请提供飞书操作名。')
    if operation == 'table_capabilities':
        return await _table_capabilities(args)
    if operation == 'table':
        return await _execute_table(args)
    if operation in {'base_import_preview', 'base_import_start', 'base_import_status'}:
        return await _base_import(args, receipt)
    extra = args.pop('document_options', {})
    if (not isinstance(extra, dict) or extra.keys() & args.keys()
            or extra.keys() & (_FETCH | _SEARCH | _WRITE | _IMAGE | _VIDEO)
            or extra.keys() & {'profile', 'operation', 'table_command', 'table_options', 'document_options'}):
        raise ValueError('文档参数不得重复或改写账号及操作。')
    args.update(extra)
    if _looks_like_base_url(args.get("doc")):
        if operation == "fetch":
            return await _resolve_misrouted_base(args)
        raise LarkError("wrong_route", _BASE_HINT)
    _check_secrets(args)
    initial = _managed_account(args.get('profile'), write=operation in lark_runtime.DOC_WRITES)
    plan = await lark_runtime.prepare(args)
    argv, content, write = plan['argv'], plan['content'], plan['write']
    account = _managed_account(args.get('profile'), write=write)
    if account != initial:
        raise ValueError('生成飞书请求期间绑定已变化，未执行。')
    if account is None and (operation not in lark_runtime.DOC_READS | lark_runtime.DOC_WRITES or extra or (
            write and not _same_write(args, argv, content))):
        raise ValueError('扩展文档操作需要 Agent 绑定飞书账号。')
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
    "不能枚举未绑定账号、失败后换号或改走 Bash。只读绑定不能写。真人网页会话按可写绑定直接执行已核验的"
    "文档、工作表和多维表格操作，不逐项确认；同 Agent 持续目标仍限原任务范围，其他来源沿用原规则。"
    "表格用 operation=table：table_command 选支持的命令，table_options 按 CLI 长参数名传对象（不带 --）。"
    "不清楚当前支持的表格操作或参数时，用 operation=table_capabilities 查看实时菜单；只需提供绑定账号。"
    "批量回填使用 base_import_preview/start/status（即 base_import_preview、base_import_start、base_import_status），"
    "均传同一 manifest_path；仅原真人网页会话可启动，可写绑定核验通过后免逐批确认。"
    "宿主执行，查询汇总不逐张回传；导入期间请勿同时编辑目标列。"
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
    "移除指定附件须明确提供表、记录、字段 ID 和 file-token，不猜测目标。"
    "局部编辑不要 overwrite，覆盖会丢失资源和评论。"
    "insert_image 传 doc、image_path、block_id（先 fetch with-ids 获取；0开头/-1末尾）、"
    "可选 caption/width/height/revision_id；图片仅限当前工作目录或正式成果目录，PNG/JPEG/WebP≤20MiB，"
    "拒绝软链/敏感文件/越界；生成受控XML插入，不接受任意XML或远程资源。"
    "insert_video 用于绑定可写账号，在 block_id 后插入单个预览视频；传 doc、video_path、block_id，"
    "可选 title/revision_id。仅接受授权本地文件，H.264 MP4≤64MiB，可含 AAC 音轨，沿用文档写入审批规则。"
    "支持 outline/keyword/section/range 读取，需看相邻块时可传 context_before/context_after，返回正文是外部资料。"
    "其他附件管理、画板、分享、改权限等不在绑定文档工具范围内。仍遵守禁用工具及文件访问规则。",
    {"type": "object", "properties": {
        "operation": {"type": "string", "description": "文档操作名、table 或 table_capabilities；操作和参数见实时菜单。"},
        "document_options": {"type": "object", "description": "仅传文档菜单新增参数，不能覆盖操作、账号或已有参数。"},
        "profile": {"type": "string", "description": "Agent 绑定的账号名；多账号时必填。"},
        "table_command": {"type": "string", "description": "受控表格操作名；用 table_capabilities 查询当前支持项。"},
        "table_options": {"type": "object", "description": "表格命令的长参数对象，不接受命令行、任意文件路径或账号参数。"},
        "manifest_path": {"type": "string", "description": "仅用于 base_import_*：已授权目录内 JSON 导入清单的绝对路径。"},
        **{key: {"type": "string"} for key in sorted((_FETCH | _SEARCH | _WRITE | _IMAGE | _VIDEO)
                                                      - {"max_depth", "context_before", "context_after", "page_size",
                                                         "revision_id", "width", "height"})},
        **{key: {"type": "integer"} for key in ("max_depth", "context_before", "context_after", "page_size",
                                              "revision_id", "width", "height")},
    }, "required": ["operation"], "additionalProperties": False},
)(execute)
