import shlex
import sys

import pytest

from vococo.gateway import codex_native, codex_tools as tools


requires_sandbox = pytest.mark.skipif(
    sys.platform != "darwin" or not codex_native.cli_binary(), reason="需本机官方 Codex 命令沙箱",
)


@pytest.mark.anyio
async def test_edits_require_bound_copy_and_successful_guard(isolated, monkeypatch):
    root = (isolated / "checkout").resolve()
    root.mkdir()
    script = root / "hello.py"
    script.write_text('print("before")\n', encoding="utf-8")
    tool = tools.CodeTools("web:codex-fixture", root)
    monkeypatch.setattr(tools.repository_gate, "repository_for_location", lambda *_: str(root))
    monkeypatch.setattr(tools.repository_gate, "is_prepared_write", lambda *_: False)
    edit = {"path": "hello.py", "old_text": "before", "new_text": "after"}
    with pytest.raises(tools.ToolDenied, match="prepare_repository"):
        await tool.run("edit_file", edit)
    monkeypatch.setattr(tools.repository_gate, "is_prepared_write", lambda *_: True)

    async def deny(*_, **__):
        return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "测试拒绝"}}

    monkeypatch.setattr(tools.danger, "pretool_guard_hook", deny)
    with pytest.raises(tools.ToolDenied, match="测试拒绝"):
        await tool.run("edit_file", edit)
    assert script.read_text() == 'print("before")\n'

    async def allow(*_, **__):
        return {}

    monkeypatch.setattr(tools.danger, "pretool_guard_hook", allow)
    ok, diff = await tool.run("edit_file", edit)
    assert ok and '+print("after")' in diff
    assert (await tool.run("read_file", {"path": "hello.py"}))[1] == 'print("after")\n'
    write = {"path": "src/nested/new.py", "content": "VALUE = 42\n"}
    assert (await tool.run("write_file", write))[0]
    assert (root / write["path"]).read_text() == write["content"]
    with pytest.raises(FileExistsError):
        await tool.run("write_file", write)
    with pytest.raises(tools.ToolDenied, match="唯一匹配"):
        await tool.run("edit_file", edit)
    with pytest.raises(tools.ToolDenied, match="私密"):
        await tool.run("read_file", {"path": ".env"})
    with pytest.raises(tools.ToolDenied, match="范围"):
        await tool.run("read_file", {"path": str(isolated / "other.txt")})
    (root / "link").symlink_to(isolated / "other.txt")
    with pytest.raises(tools.ToolDenied, match="软链接"):
        await tool.run("write_file", {"path": "link", "content": "blocked"})


@pytest.mark.anyio
@requires_sandbox
async def test_shell_runs_tests_and_cannot_read_or_write_outside_copy(tmp_path):
    root = (tmp_path / "checkout").resolve()
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside fixture", encoding="utf-8")
    inside = root / "check.py"
    inside.write_text('assert 2 + 2 == 4\nprint("PASS_TEST")\n', encoding="utf-8")
    ok, output = await tools._run_command(root, root, f"{shlex.quote(sys.executable)} check.py")
    assert ok and "PASS_TEST" in output, output
    ok, output = await tools._run_command(root, root, f"/bin/cat {shlex.quote(str(outside))}")
    assert not ok and "outside fixture" not in output
    ok, _ = await tools._run_command(root, root, f"printf failure > {shlex.quote(str(outside))}")
    assert not ok and outside.read_text() == "outside fixture"
    nested = root / "nested"
    nested.mkdir()
    (nested / ".env").write_text("sensitive fixture", encoding="utf-8")
    ok, output = await tools._run_command(root, root, "/bin/cat nested/.env")
    assert not ok and "sensitive fixture" not in output


@pytest.mark.anyio
@requires_sandbox
async def test_command_timeout_covers_wait_after_stdout_closes(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setattr(tools, "_COMMAND_TIMEOUT", 0.5)
    with pytest.raises(TimeoutError):
        await tools._run_command(root, root, "exec >/dev/null 2>&1; /bin/sleep 5")
