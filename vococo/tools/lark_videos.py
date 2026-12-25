"""从授权成果目录读取并规范化飞书视频上传快照。"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from .artifacts import snapshot

MAX_BYTES = 64 * 1024 * 1024
_LOCAL_MP4 = ("-protocol_whitelist", "file", "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0")


def _check_codecs(ffprobe: str, path: Path) -> None:
    result = subprocess.run([ffprobe, "-v", "error", *_LOCAL_MP4, "-show_entries",
                             "stream=codec_name,codec_type", "-of", "json", str(path)],
                            check=True, capture_output=True, timeout=15)
    codecs = {(s.get("codec_type"), s.get("codec_name")) for s in json.loads(result.stdout)["streams"]}
    if not codecs or ("video", "h264") not in codecs or codecs - {("video", "h264"), ("audio", "aac")}:
        raise ValueError("视频须为 H.264 MP4，音轨如有须为 AAC。")


def _has_mp4_brand(data: bytes) -> bool:
    offset = 0
    while offset + 8 <= len(data):
        size = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        header = 8
        if size == 1:
            header = 16
            size = int.from_bytes(data[offset + 8:offset + 16], "big")
        if size < header or offset + size > len(data):
            return False
        if kind == b"ftyp":
            return size >= header + 8
        if kind not in {b"free", b"skip", b"wide"}:
            return False
        offset += size
    return False


def normalize_video(filename: str, data: bytes) -> bytes:
    if Path(filename).suffix.lower() != ".mp4" or not 0 < len(data) <= MAX_BYTES or not _has_mp4_brand(data):
        raise ValueError("视频须为真实 MP4 且不超过64MiB。")
    ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise ValueError("宿主缺少 ffmpeg 或 ffprobe，未上传视频。")
    try:
        with tempfile.TemporaryDirectory(prefix="vococo-video-") as directory:
            source, target = Path(directory) / "input.mp4", Path(directory) / "clean.mp4"
            source.write_bytes(data)
            subprocess.run([ffmpeg, "-v", "error", "-nostdin", *_LOCAL_MP4, "-i", str(source),
                            "-map", "0:V:0", "-map", "0:a?", "-map_metadata", "-1", "-map_chapters", "-1",
                            "-c", "copy", "-movflags", "+faststart", str(target)],
                           check=True, capture_output=True, timeout=45)
            if not 0 < target.stat().st_size <= MAX_BYTES:
                raise ValueError("规范化视频超出64MiB或为空，未上传。")
            _check_codecs(ffprobe, target)
            return target.read_bytes()
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError, KeyError) as exc:
        raise ValueError("无法安全读取 MP4，未上传视频。") from exc


async def video_snapshot(path: str) -> bytes:
    from ..gateway import clarify

    ctx = clarify.current()
    if ctx is None or not ctx.session_key:
        raise ValueError("缺少当前会话，不能读取视频。")
    filename, data = await snapshot(path, ctx.session_key)
    return await asyncio.to_thread(normalize_video, filename, data)
