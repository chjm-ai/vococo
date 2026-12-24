"""只使用临时假库，通过官方客户端验证同一 MCP 端点的权限及读写。"""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from deployment_fixture import deployment_config
from test_brain_mcp import BRIDGE, STATIC, UPSTREAM, call, session_for

from vococo.gateway import brain_mcp, obsidian_mcp, obsidian_vault

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="用 macOS 原子文件操作验收")


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def vault_dir(tmp_path):
    vault = tmp_path.resolve() / "vault"
    state = vault.with_name("state")
    vault.mkdir()
    state.mkdir(mode=0o700)
    return vault, state


@pytest.fixture
def mcp_app(vault_dir, isolated, monkeypatch):
    vault, state = vault_dir
    monkeypatch.setenv("VOCOCO_MCP_EVENTS_DB", str(isolated / "mcp-events.db"))
    monkeypatch.setenv("VOCOCO_MCP_UPSTREAM_TOKEN", UPSTREAM)
    monkeypatch.setenv("VOCOCO_BRAIN_BRIDGE_TOKEN", BRIDGE)
    monkeypatch.setenv("VOCOCO_MCP_STATIC_TOKEN", STATIC)
    monkeypatch.setenv("VOCOCO_MCP_OBSIDIAN_ROOT", str(vault))
    monkeypatch.setenv("VOCOCO_MCP_OBSIDIAN_STATE", str(state))
    return brain_mcp.create_app(brain_mcp.create_server())


@pytest.mark.anyio
async def test_oauth_crud_across_sessions_and_recoverable_delete(mcp_app, vault_dir):
    vault, state = vault_dir
    async with session_for(mcp_app) as session:
        names = {tool.name for tool in (await session.list_tools()).tools}
        assert len(names) == 15 and "obsidian_delete" in names
        for path in ("外贸/基线.md", "日记/今日.md"):
            assert (await call(session, "obsidian_create", {"path": path, "content": "初始基线"}))["ok"]
            assert (await call(session, "obsidian_create", {"path": path, "content": "no"}))["error"] == "already_exists"
    path = "外贸/基线.md"
    restarted = brain_mcp.create_app(brain_mcp.create_server())
    async with session_for(restarted) as session:
        assert len((await call(session, "obsidian_search", {"query": "初始"}))["matches"]) == 2
        start = await call(session, "obsidian_read", {"path": path, "length": 2})
        args = {"path": path, "expected_version": start["version"]}
        end = await call(session, "obsidian_read", {**args, "offset": start["next_offset"]})
        assert start["content"] + end["content"] == "初始基线"
        appended = await call(session, "obsidian_append", {**args, "content": "追加"})
        assert (vault / path).read_text() == "初始基线\n追加"
        assert (await call(session, "obsidian_delete", args))["error"] == "version_conflict"
        updated = await call(session, "obsidian_update", {"path": path, "content": "新进度", "expected_version": appended["version"]})
        removed = await call(session, "obsidian_delete", {"path": path, "expected_version": updated["version"]})
        assert removed["deleted"] and not (vault / path).exists()
        assert (state / removed["backup"]).read_text() == "新进度"
        assert (state / removed["backup"]).stat().st_mode & 0o777 == 0o600
    audit = (state / "audit.jsonl").read_text()
    assert "新进度" not in audit and "初始基线" not in audit
    assert {"requested", "complete", "not_confirmed"} <= {json.loads(line)["status"] for line in audit.splitlines()}
    assert (vault / "日记/今日.md").read_text() == "初始基线"


@pytest.mark.anyio
async def test_static_cannot_discover_or_invoke_obsidian_and_anonymous_gets_401(mcp_app, vault_dir):
    vault, _ = vault_dir
    (vault / "笔记.md").write_text("不可给静态入口")
    async with session_for(mcp_app, token=STATIC, path="/mcp/token") as session:
        assert len((await session.list_tools()).tools) == 8
        read = await session.call_tool("obsidian_read", {"path": "笔记.md"})
        assert read.is_error and "不可给静态入口" not in str(read.content)
        create = await session.call_tool("obsidian_create", {"path": "意外.md", "content": "no"})
        assert create.is_error and not (vault / "意外.md").exists()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mcp_app)) as client:
        response = await client.post("http://127.0.0.1:8852/mcp", json={"method": "tools/list"})
        assert response.status_code == 401


@pytest.mark.anyio
async def test_invalid_configuration_disables_only_obsidian(vault_dir, monkeypatch, caplog):
    vault, state = vault_dir
    monkeypatch.setenv("VOCOCO_MCP_UPSTREAM_TOKEN", UPSTREAM)
    monkeypatch.setenv("VOCOCO_BRAIN_BRIDGE_TOKEN", BRIDGE)
    monkeypatch.setenv("VOCOCO_MCP_OBSIDIAN_ROOT", str(vault))
    state.chmod(0o755)
    monkeypatch.setenv("VOCOCO_MCP_OBSIDIAN_STATE", str(state))
    context = obsidian_mcp.OAUTH_REQUEST.set(True)
    try:
        assert len(await brain_mcp.create_server().list_tools()) == 8
    finally:
        obsidian_mcp.OAUTH_REQUEST.reset(context)
    assert "Obsidian 工具未启用" in caplog.text and str(vault) not in caplog.text


def test_state_must_be_outside_vault_and_protected_subfolders_cannot_be_roots(vault_dir):
    root, state = vault_dir
    (root / "state").mkdir(mode=0o700)
    (root / "AI_Brain/sub").mkdir(parents=True)
    (root / ".obsidian/sub").mkdir(parents=True)
    for candidate in (root / "AI_Brain", root / "AI_Brain/sub", root / ".obsidian/sub"):
        with pytest.raises(ValueError, match="Obsidian MCP"):
            obsidian_vault.ObsidianVault(str(candidate), str(state))
    alternate_brain = root / "内部记忆"
    alternate_brain.mkdir()
    with pytest.raises(ValueError, match="Obsidian MCP"):
        obsidian_vault.ObsidianVault(str(root), str(state), alternate_brain)
    obsidian_vault.ObsidianVault(str(root), str(state), root / "AI_Brain/sub")
    alias = root.with_name(root.name.upper())
    for candidate in [root, *([alias] if alias.exists() else [])]:
        with pytest.raises(ValueError, match="Obsidian MCP"):
            obsidian_vault.ObsidianVault(str(candidate), str(root / "state"))


def test_memory_link_retargeted_after_startup_blocks_vault_calls(vault_dir):
    root, state = vault_dir
    (root / "AI_Brain").mkdir()
    (root / "改址").mkdir()
    (root / "改址/内部.md").write_text("不可读取")
    brain = root.with_name("brain")
    brain.symlink_to(root / "AI_Brain", target_is_directory=True)
    vault = obsidian_vault.ObsidianVault(str(root), str(state), brain)
    assert vault.run("list_dir", ".", offset=0, limit=20)["ok"]
    new_link = brain.with_name("new-brain")
    new_link.symlink_to(root / "改址", target_is_directory=True)
    new_link.replace(brain)
    assert vault.run("search", ".", query="不可", after=None, limit=10)["error"] == "unsafe_memory_location"
    assert vault.run("create", "改址/意外.md", content="no")["error"] == "unsafe_memory_location"
    assert not (root / "改址/意外.md").exists()


def test_vault_boundaries_and_icloud_placeholder(vault_dir):
    root, state = vault_dir
    vault = obsidian_vault.ObsidianVault(str(root), str(state))
    outside = root.with_name("outside")
    outside.mkdir()
    (outside / "秘密.md").write_text("不公开")
    (root / "跳转").symlink_to(outside, target_is_directory=True)
    (root / "笔记链接.md").symlink_to(outside / "秘密.md")
    os.link(outside / "秘密.md", root / "硬链接.md")
    (root / "AI_Brain").mkdir()
    (root / ".obsidian").mkdir()
    (root / ".离线.md.icloud").touch()
    os.mkfifo(root / "管道.md")
    for path in ("../outside/秘密.md", str(outside / "秘密.md"), "跳转/秘密.md", "笔记链接.md",
                 "硬链接.md", "管道.md", "AI_Brain/秘密.md", ".obsidian/配置.md", "x\\y.md", "z.png"):
        assert not vault.run("read", path, offset=0, length=20, expected_version=None)["ok"], path
        assert not vault.run("create", path, content="no")["ok"], path
    for operation, options in (("read", {"offset": 0, "length": 20, "expected_version": None}),
                               ("create", {"content": "no"})):
        assert vault.run(operation, "离线.md", **options)["error"] == "not_downloaded"
    assert vault.run("list_dir", ".", offset=0, limit=20)["entries"] == []
    assert (outside / "秘密.md").read_text() == "不公开"


def test_search_continues_after_empty_page_and_does_not_duplicate_notes(vault_dir, monkeypatch):
    root, state = vault_dir
    vault = obsidian_vault.ObsidianVault(str(root), str(state))
    (root / "a").mkdir()
    (root / "a/a.md").write_text("无关")
    (root / "a/b.md").write_text("线索\n线索")
    (root / "b.md").write_text("线索")
    monkeypatch.setattr(obsidian_vault, "SCAN_BATCH", 1)
    first = vault.run("search", ".", query="线索", after=None, limit=10)
    assert not first["matches"] and first["next_after"] == "a/a.md"
    second = vault.run("search", ".", query="线索", after=first["next_after"], limit=10)
    assert [hit["path"] for hit in second["matches"]] == ["a/b.md"]
    third = vault.run("search", ".", query="线索", after=second["next_after"], limit=10)
    assert [hit["path"] for hit in third["matches"]] == ["b.md"] and third["next_after"] is None


def test_concurrent_writes_do_not_lose_content_and_external_change_is_detected(vault_dir):
    root, state = vault_dir
    vault = obsidian_vault.ObsidianVault(str(root), str(state))
    created = vault.run("create", "note.md", content="原始")
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda text: vault.run("append", "note.md", content=text,
                                                     expected_version=created["version"]), ("甲", "乙")))
    assert sum(r["ok"] for r in results) == 1
    assert next(r["error"] for r in results if not r["ok"]) in {"version_conflict", "vault_busy"}
    assert vault.run("append", "note.md", content="额外", expected_version=created["version"])["error"] == "version_conflict"
    version = next(r["version"] for r in results if r["ok"])
    (root / "note.md").write_text("本地修改")
    assert vault.run("delete", "note.md", expected_version=version)["error"] == "version_conflict"
    assert (root / "note.md").read_text() == "本地修改"


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_noncooperating_editor_race_preserves_displaced_content(vault_dir, monkeypatch, operation):
    root, state = vault_dir
    vault = obsidian_vault.ObsidianVault(str(root), str(state))
    note = root / "note.md"
    created = vault.run("create", note.name, content="最早版本")
    native_rename = obsidian_vault._rename

    def save_just_before_rename(parent, source, target, flags):
        monkeypatch.setattr(obsidian_vault, "_rename", native_rename)
        note.write_text("外部编辑")
        native_rename(parent, source, target, flags)

    monkeypatch.setattr(obsidian_vault, "_rename", save_just_before_rename)
    args = {"content": "远程编辑"} if operation == "update" else {}
    result = vault.run(operation, note.name, expected_version=created["version"], **args)
    assert not result["ok"]
    if operation == "delete":
        assert result["error"] == "version_conflict" and note.read_text() == "外部编辑"
    else:
        assert result["error"] == "concurrent_change_preserved"
        assert result["recovery_directory"] == "private_state"
        assert (state / result["recovery_file"]).read_text() == "外部编辑"
        assert note.read_text() == "远程编辑"


@pytest.mark.parametrize("operation", ["update", "delete"])
def test_open_external_editor_fd_remains_recoverable_after_mcp_returns(vault_dir, operation):
    root, state = vault_dir
    vault = obsidian_vault.ObsidianVault(str(root), str(state))
    note = root / "note.md"
    created = vault.run("create", note.name, content="原文")
    with note.open("r+b") as editor:
        args = {"content": "远程编辑"} if operation == "update" else {}
        result = vault.run(operation, note.name, expected_version=created["version"], **args)
        assert result["ok"] and result["recovery_directory"] == "private_state"
        editor.write("迟到的保存".encode())
        editor.truncate()
    assert (state / result["recovery_file"]).read_text() == "迟到的保存"
    assert (state / result["backup"]).read_text() == "原文"


def test_state_rejects_extended_acl_even_with_mode_0700(vault_dir):
    root, state = vault_dir
    subprocess.run(["/bin/chmod", "+a", "everyone allow list,file_inherit,directory_inherit", str(state)], check=True)
    assert state.stat().st_mode & 0o777 == 0o700
    with pytest.raises(ValueError, match="Obsidian MCP"):
        obsidian_vault.ObsidianVault(str(root), str(state))


def test_update_preserves_file_mode_and_extended_attributes(vault_dir):
    root, state = vault_dir
    vault = obsidian_vault.ObsidianVault(str(root), str(state))
    note = root / "note.md"
    created = vault.run("create", note.name, content="原文")
    note.chmod(0o640)
    subprocess.run(["/usr/bin/xattr", "-w", "com.vococo.test", "sample", str(note)], check=True)
    previous = os.umask(0o077)
    try:
        assert vault.run("update", note.name, content="新版", expected_version=created["version"])["ok"]
    finally:
        os.umask(previous)
    assert note.stat().st_mode & 0o777 == 0o640
    assert subprocess.check_output(["/usr/bin/xattr", "-p", "com.vococo.test", str(note)]).strip() == b"sample"
