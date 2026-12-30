"""飞书凭据代理边界：只允许固定文档操作，不接受命令或本机文件。"""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from vococo.lark_worker import documents
from vococo.tools import lark_documents as lark


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("args", [
    {"operation": "logout"},
    {"operation": "search", "query": "资料", "profile": "other"},
    {"operation": "search", "query": "资料", "output": "/tmp/records"},
    {"operation": "search", "query": "资料", "page_size": 21},
    {"operation": "search", "query": "资料", "page_token": "不 是 分 页"},
    {"operation": "search", "query": "第一行\n第二行"},
    {"operation": "fetch", "doc": "@/etc/passwd"},
    {"operation": "fetch", "doc": "https://localhost/docx/abc"},
    {"operation": "fetch", "doc": "https://evil.example/docx/abc"},
    {"operation": "fetch", "doc": "abc", "command": "whoami"},
    {"operation": "create", "content": "@/etc/passwd"},
    {"operation": "create", "content": '正文\n<source path="@./pyproject.toml"/>'},
    {"operation": "create", "content": "正文\n![logo](@./docs/images/logo.png)"},
    {"operation": "create", "content": '<img href="http://127.0.0.1/private"/>'},
    {"operation": "update", "doc": "abc", "content": "x", "mode": "delete"},
    {"operation": "fetch", "doc": "abc", "scope": "section"},
])
def test_rejects_commands_files_and_invalid_parameters(args):
    with pytest.raises(ValueError):
        documents.command_for(args)


@pytest.mark.parametrize("invalid", [
    {"block_id": "0"}, {"block_id": "-1"}, {"block_id": "doc123"}, {"block_id": "blkA,blkB"},
    {"start_block_id": "blkA", "end_block_id": "-1"}, {"start_block_id": "blkA"},
    {"start_block_id": "blkA", "end_block_id": "blkB", "block_id": "blkA"},
    {"block_id": "blkA", "revision_id": -1}, {"block_id": "blkA", "revision_id": 0},
    {"block_id": "blkA", "content": ""}, {"block_id": "blkA", "pattern": "旧内容"},
])
def test_block_delete_rejects_implicit_ranges_roots_and_content(invalid):
    with pytest.raises(ValueError):
        documents.command_for({"operation": "update", "doc": "doc123", "mode": "block_delete",
                          "revision_id": 9, **invalid})


def test_scoped_document_reads_and_block_patch_argv():
    argv, _ = documents.command_for({"operation": "fetch", "doc": "doc123", "scope": "section", "detail": "with-ids",
                                "start_block_id": "blkA", "context_before": 1, "context_after": 2})
    assert argv[argv.index("--context-before") + 1:] == ["1", "--context-after", "2", "--max-depth", "-1"]
    update = {"operation": "update", "doc": "doc123", "start_block_id": "blkA", "end_block_id": "blkB"}
    with pytest.raises(ValueError, match="revision_id"):
        documents.command_for({**update, "mode": "block_delete"})
    argv, content = documents.command_for({**update, "mode": "block_delete", "revision_id": 9})
    assert argv == ["docs", "+update", "--as", "user", "--doc", "doc123", "--command", "block_delete",
                    "--end-block-id", "blkB", "--start-block-id", "blkA", "--revision-id", "9"]
    assert content == ""
    replace = {**update, "mode": "block_replace", "revision_id": 9}
    argv, content = documents.command_for({**replace, "content": "## 改过的段落"})
    assert argv[-4:] == ["--doc-format", "markdown", "--content", "-"]
    assert content == "## 改过的段落"
    with pytest.raises(ValueError, match="纯 Markdown"):
        documents.command_for({**replace, "content": '<source path="@secret.mp4"/>'})


@pytest.mark.parametrize('args', [
    {'operation': 'create', 'content': '正文'},
    {'operation': 'update', 'doc': 'docA', 'mode': 'append', 'content': '正文'},
    {'operation': 'update', 'doc': 'docA', 'mode': 'block_insert_after', 'block_id': 'blkA', 'content': '正文'},
    {'operation': 'update', 'doc': 'docA', 'mode': 'overwrite', 'content': '正文'},
    {'operation': 'update', 'doc': 'docA', 'mode': 'str_replace', 'pattern': '查找', 'content': ''},
    {'operation': 'update', 'doc': 'docA', 'mode': 'block_delete', 'block_id': 'blkA', 'revision_id': 2},
    {'operation': 'update', 'doc': 'docA', 'mode': 'block_replace', 'block_id': 'blkA', 'revision_id': 2, 'content': '正文'},
    {'operation': 'insert_image', 'doc': 'docA', 'block_id': 'blkA', 'image_path': 'snapshot'},
    {'operation': 'insert_video', 'doc': 'docA', 'block_id': 'blkA', 'video_path': 'snapshot'},
])
def test_document_binding_covers_exact_plan_only(args):
    argv, content = documents.command_for(args)
    assert lark._same_write(args, argv, content) and lark._binding_covers_target(args, manual=True)
    if args['operation'] == 'create' or args.get('mode') in {'overwrite', 'str_replace'}:
        assert not lark._binding_covers_target(args, manual=False)
    assert not lark._same_write(args, argv, content + '额外正文')


def test_content_is_stdin_not_cli_file_expansion():
    argv, content = documents.command_for({"operation": "create", "title": "标题", "content": "正文\n$(whoami)"})
    assert argv[:2] == ["docs", "+create"]
    assert argv[argv.index("--content") + 1] == "-"
    assert "$(whoami)" not in argv
    assert content == "正文\n$(whoami)"


@pytest.mark.anyio
@pytest.mark.parametrize("remote", [False, True])
async def test_search_uses_fixed_read_command_without_general_cli_approval(isolated, monkeypatch, remote):
    from vococo import config
    from vococo.memory import session_store

    approve = AsyncMock()
    run = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(lark.danger, "require_approval", approve)
    monkeypatch.setattr(lark, "run_cli", run)
    monkeypatch.setattr(lark.danger, "current_session_key", lambda: "web:local-lark")
    monkeypatch.setattr(session_store, "active_source_access", lambda _: {"remote_brain": remote})
    monkeypatch.setattr(config, "LARK_CLI_AUTO_ALLOW", False)
    result = await lark.execute({"operation": "search", "query": "--help; $(whoami)", "page_size": 3})
    approve.assert_not_awaited()
    if remote:
        assert result["isError"]
        run.assert_not_awaited()
    else:
        assert not result["isError"]
        run.assert_awaited_once_with(["docs", "+search", "--as", "user", "--query=--help; $(whoami)",
                                      "--page-size", "3"], "")


@pytest.mark.anyio
async def test_wiki_view_query_does_not_change_document_routing(monkeypatch):
    run = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(lark, "run_cli", run)
    result = await lark.execute({"operation": "fetch", "doc": "https://tenant.feishu.cn/wiki/WikiA?view=abc"})
    assert not result["isError"]
    assert run.call_args.args[0][:4] == ["docs", "+fetch", "--doc", "https://tenant.feishu.cn/wiki/WikiA"]


@pytest.mark.anyio
async def test_base_resolution_failure_is_not_marked_resolved(monkeypatch):
    monkeypatch.setattr(lark, "_managed_account", lambda profile, *, write: {"profile": "work"})
    run = AsyncMock(return_value={"ok": False, "error": {"message": "没有访问权限"}})
    monkeypatch.setattr(lark, "run_cli", run)
    result = await lark.execute({"operation": "fetch", "doc": "https://tenant.feishu.cn/base/BaseA"})
    assert result["isError"] and "resolved_via" not in json.loads(result["content"][0]["text"])
    assert run.call_args.args[0][:2] == ["base", "+url-resolve"]


@pytest.mark.anyio
async def test_plain_document_fetch_reports_bitable_route_after_official_type_error(monkeypatch):
    run = AsyncMock(return_value={"ok": False, "error": {"code": 3380002,
                                                        "message": "Unsupported document type 'bitable'."}})
    monkeypatch.setattr(lark, "run_cli", run)
    result = await lark.execute({"operation": "fetch", "doc": "OpaqueToken"})
    assert result["isError"]
    payload = json.loads(result["content"][0]["text"])
    assert payload["error"]["code"] == 3380002 and "base.url-resolve" in payload["hint"]
    run.assert_awaited_once()


@pytest.mark.anyio
async def test_block_edit_partial_result_preserves_upstream_evidence(monkeypatch):
    data = {"result": "partial_success", "document": {"revision_id": 10}, "updated_blocks_count": 1,
            "warnings": ["只删除了部分块"]}
    monkeypatch.setattr(lark, "_managed_account", lambda profile, *, write: {"profile": "work"})
    monkeypatch.setattr(lark.danger, "require_approval", AsyncMock(return_value=True))
    run = AsyncMock(return_value={"ok": True, "data": data})
    monkeypatch.setattr(lark, "run_cli", run)
    result = await lark.execute({"operation": "update", "mode": "block_delete", "doc": "docA",
                                 "start_block_id": "blkA", "end_block_id": "blkB", "revision_id": 9})
    assert result["isError"] and json.loads(result["content"][0]["text"])["data"] == data
    run.assert_awaited_once()


@pytest.mark.anyio
async def test_write_denial_never_launches_cli(monkeypatch):
    approve = AsyncMock(return_value=False)
    run = AsyncMock()
    monkeypatch.setattr(lark.danger, "require_approval", approve)
    monkeypatch.setattr(lark, "run_cli", run)
    result = await lark.execute({"operation": "create", "content": "正文"})
    assert result["isError"]
    run.assert_not_awaited()


@pytest.mark.anyio
async def test_write_approval_is_bound_to_target_and_content(monkeypatch):
    approve = AsyncMock(return_value=True)
    run = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(lark.danger, "require_approval", approve)
    monkeypatch.setattr(lark, "run_cli", run)
    target = "https://tenant.feishu.cn/docx/docA"
    await lark.execute({"operation": "update", "doc": target + "#next=/wiki/otherDoc",
                        "content": "新增内容", "mode": "append"})
    detail = json.loads(approve.call_args.args[1])
    assert detail["doc"] == target and detail["content"] == "新增内容"
    run.assert_awaited_once()
    argv = run.call_args.args[0]
    assert argv[argv.index("--doc") + 1] == target


@pytest.mark.anyio
async def test_real_subprocess_refresh_serialization_and_readback(tmp_path, monkeypatch):
    # 假 CLI 模拟两次调用争用轮换凭证；实际运行子进程而非 mock communicate。
    binary = tmp_path / "lark-cli"
    token = tmp_path / "token"
    binary.write_text("#!/usr/bin/env python3\nimport pathlib,time,json,sys\n"
                      f"p=pathlib.Path({str(token)!r})\n"
                      "n=int(p.read_text()) if p.exists() else 0\n"
                      "time.sleep(.05)\np.write_text(str(n+1))\n"
                      "print(json.dumps({'ok':True,'data':{'generation':n+1,'content':sys.stdin.read()}}))\n")
    binary.chmod(0o700)
    monkeypatch.setattr(lark.shutil, "which", lambda _: str(binary))
    lark._lock = asyncio.Lock()
    results = await asyncio.gather(*(lark.run_cli(["docs", "+fetch"], "正文") for _ in range(3)))
    assert [r["data"]["generation"] for r in results] == [1, 2, 3]
    assert token.read_text() == "3"
    assert all(r["data"]["content"] == "正文" for r in results)


@pytest.mark.anyio
async def test_classifies_tls_without_requesting_relogin(monkeypatch):
    monkeypatch.setattr(lark, "run_cli", AsyncMock(return_value={
        "ok": False, "error": {"type": "network", "subtype": "tls", "message": "OSStatus -26276"}}))
    result = await lark.execute({"operation": "fetch", "doc": "abc"})
    assert result["isError"]
    assert "tls" in result["content"][0]["text"]
    assert "重新登录" not in result["content"][0]["text"]


@pytest.mark.anyio
async def test_real_stderr_error_is_preserved(tmp_path, monkeypatch):
    binary = tmp_path / "lark-cli"
    binary.write_text("#!/usr/bin/env python3\nimport sys\n"
                      "print('{\"ok\":false,\"error\":{\"subtype\":\"tls\"}}',file=sys.stderr)\n"
                      "sys.exit(4)\n")
    binary.chmod(0o700)
    monkeypatch.setattr(lark.shutil, "which", lambda _: str(binary))
    result = await lark.run_cli(["docs", "+fetch"], "")
    assert result == {"ok": False, "error": {"subtype": "tls"}}


@pytest.mark.anyio
async def test_cancel_reaps_wrapper_and_native_child(tmp_path, monkeypatch):
    import subprocess
    import sys

    binary, pidfile = tmp_path / "lark-cli", tmp_path / "child.pid"
    binary.write_text(f"#!{sys.executable}\nimport subprocess,sys,time,pathlib\n"
                      "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])\n"
                      f"pathlib.Path({str(pidfile)!r}).write_text(str(p.pid))\n"
                      "time.sleep(30)\n")
    binary.chmod(0o700)
    monkeypatch.setattr(lark.shutil, "which", lambda _: str(binary))
    task = asyncio.create_task(lark.run_cli(["docs", "+fetch"], ""))
    try:
        async with asyncio.timeout(5):
            while not pidfile.exists():
                await asyncio.sleep(.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        status = subprocess.run(["ps", "-p", pidfile.read_text(), "-o", "stat="], capture_output=True, text=True)
        assert not status.stdout.strip() or status.stdout.strip().startswith("Z")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_registered_tool_and_business_guidance():
    from vococo.core import execution
    from vococo.tools.builtin import build_mcp_servers
    assert "vococo" in build_mcp_servers()
    assert lark.lark_document.name == "lark_document"
    from pathlib import Path
    policy = execution.ExecutionPolicy("test", Path("/tmp/work"), Path("/tmp/out"), ())
    note = execution.prompt_note(policy)
    assert "官方 lark-cli 的完整原生能力" in note
    assert "按需发现" in note
    assert "必须用 lark_document" not in note
    description = lark.lark_document.description
    assert "不代表飞书完整能力" in description
    assert "尚无宿主入口" not in description
