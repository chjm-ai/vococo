import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from vococo.lark_worker import documents
from vococo.tools import lark_documents as lark


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def video_request():
    return {"operation": "insert_video", "doc": "docx123", "block_id": "blk123",
            "video_path": "clips/case.mp4", "title": '案例"<&'}


def test_video_command_only_inserts_controlled_preview(video_request):
    argv, content = documents.command_for(video_request)
    assert argv[argv.index("--command") + 1] == "block_insert_after"
    assert argv[argv.index("--block-id") + 1] == "blk123"
    assert content == ('<figure view-type="Preview"><source path="@./video.mp4" '
                       'name="案例&quot;&lt;&amp;.mp4"/></figure>')
    assert video_request["video_path"] not in content
    assert not lark.is_read_request(video_request)


@pytest.mark.anyio
@pytest.mark.parametrize("approved", [False, True])
async def test_bound_video_uses_normal_document_approval(monkeypatch, video_request, approved):
    account = {"profile": "work", "identity": "work-user"}
    monkeypatch.setattr(lark, "_managed_account", lambda profile, *, write: account)
    monkeypatch.setattr(lark, "video_snapshot", AsyncMock(return_value=b"video"))
    authorize = AsyncMock(return_value=approved)
    monkeypatch.setattr(lark.danger, "require_approval", authorize)
    cli = AsyncMock(return_value={"ok": True, "data": {"result": "success", "document": {
        "new_blocks": [{"block_type": "file", "block_id": "blk456", "block_token": "file123"}]}}})
    monkeypatch.setattr(lark, "run_cli", cli)
    result = await lark.execute({**video_request, "profile": "work"})
    assert result["isError"] is not approved
    approval = authorize.call_args
    assert approval.args[0] == "写入飞书文档"
    assert approval.kwargs["once_only"] is False
    assert all(x in approval.args[1] for x in ("work", "docx123", "blk123", "video_sha256"))
    assert video_request["video_path"] not in approval.args[1]
    if approved:
        cli.assert_awaited_once()
        assert cli.call_args.kwargs == {"account": account, "write": True, "video": b"video"}
    else:
        cli.assert_not_awaited()


@pytest.mark.anyio
async def test_late_video_approval_only_matches_original_upload(isolated, monkeypatch, video_request):
    from vococo.gateway import clarify
    from vococo.memory import notices

    account = {"profile": "work", "identity": "work-user"}
    snapshot = AsyncMock(return_value=b"video")
    cli = AsyncMock(return_value={"ok": True, "data": {"result": "success", "document": {
        "new_blocks": [{"block_type": "file", "block_id": "blk456", "block_token": "file123"}]}}})
    monkeypatch.setattr(lark, "_managed_account", lambda profile, *, write: account)
    monkeypatch.setattr(lark, "video_snapshot", snapshot)
    monkeypatch.setattr(lark, "run_cli", cli)
    monkeypatch.setattr(clarify, "background_adapter", lambda: None)
    key = "web:test-video-approval"
    token = lark.danger.set_task_session(key)
    try:
        assert (await lark.execute(video_request))["isError"]
        notice, = notices.list_open()
        assert notice["session_key"] == key and notice["operation_key"]
        lark.danger.grant_once(key, notice["reason"], notice["operation_key"])
        assert (await lark.execute({**video_request, "doc": "otherDoc"}))["isError"]
        snapshot.return_value = b"different-video"
        assert (await lark.execute(video_request))["isError"]
        snapshot.return_value = b"video"
        account["identity"] = "different-user"
        assert (await lark.execute(video_request))["isError"]
        cli.assert_not_awaited()
        account["identity"] = "work-user"
        assert not (await lark.execute(video_request))["isError"]
        cli.assert_awaited_once()
    finally:
        lark.danger.reset_task_session(token)
        lark.danger.clear_session_approvals(key)


@pytest.mark.anyio
async def test_video_without_attachment_receipt_is_not_success(monkeypatch, video_request):
    monkeypatch.setattr(lark, "_managed_account", lambda profile, *, write: {"profile": "work", "identity": "work-user"})
    monkeypatch.setattr(lark, "video_snapshot", AsyncMock(return_value=b"video"))
    monkeypatch.setattr(lark.danger, "require_approval", AsyncMock(return_value=True))
    cli = AsyncMock(return_value={"ok": True, "data": {"result": "success", "warnings": ["upload failed"]}})
    monkeypatch.setattr(lark, "run_cli", cli)
    result = await lark.execute(video_request)
    assert result["isError"]
    assert "读回" in result["content"][0]["text"]
    cli.assert_awaited_once()


@pytest.mark.anyio
async def test_read_only_binding_denies_before_accessing_file(monkeypatch, video_request):
    def read_only(profile, *, write):
        assert write
        raise ValueError("只读绑定")

    monkeypatch.setattr(lark, "_managed_account", read_only)
    snapshot = AsyncMock()
    monkeypatch.setattr(lark, "video_snapshot", snapshot)
    result = await lark.execute(video_request)
    assert result["isError"] and "只读" in result["content"][0]["text"]
    snapshot.assert_not_awaited()


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="需本机媒体工具")
def test_video_normalization_keeps_media_and_discards_metadata(tmp_path):
    from vococo.tools.lark_videos import normalize_video

    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], text=True)
    if "libx264" not in encoders:
        pytest.skip("本机 ffmpeg 没有 libx264")
    path = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=32x32:r=5:d=1",
                    "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono:d=1",
                    "-map", "0:v", "-map", "1:a", "-map", "1:a", "-c:v", "libx264", "-c:a", "aac",
                    "-movflags", "+empty_moov+frag_keyframe+default_base_moof",
                    "-metadata", "comment=remove-this", str(path)], check=True)
    # 头部可有填充 box；双音轨不该在容器规范化时丢失。
    data = normalize_video(path.name, b"\x00\x00\x00\x08free" + path.read_bytes())
    assert b"remove-this" not in data
    with pytest.raises(ValueError):
        normalize_video("source.mov", path.read_bytes())
    with pytest.raises(ValueError):
        normalize_video("fake.mp4", b"not a movie")
    path.write_bytes(data)
    result = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)]))
    assert [s["codec_name"] for s in result["streams"]] == ["h264", "aac", "aac"]


@pytest.mark.anyio
async def test_cli_receives_only_video_snapshot_in_private_directory(monkeypatch):
    monkeypatch.setattr(lark.shutil, "which", lambda _: "lark-cli")
    monkeypatch.setattr(lark.lark_accounts, "for_session", lambda _: None)
    seen = []

    async def invoke(binary, argv, content, directory):
        root = Path(directory)
        seen.append(root)
        assert {p.name for p in root.iterdir()} == {"video.mp4"}
        assert (root / "video.mp4").read_bytes() == b"video"
        assert (root / "video.mp4").stat().st_mode & 0o777 == 0o600
        return {"ok": True}

    monkeypatch.setattr(lark, "_invoke", invoke)
    assert (await lark.run_cli([], "", video=b"video"))["ok"]
    assert seen and not seen[0].exists()
