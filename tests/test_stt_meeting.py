"""会议录音转写(voice/stt.py):时长分流、paraformer 结果聚合、失败降级。

真实 DashScope 调用不在这测(要 key+花钱),网络层全部 mock;ffprobe 探测用
真实 ffmpeg 造音频验证(本机装有 ffmpeg)。
"""
from __future__ import annotations

import io
import json
import subprocess
import wave
from unittest.mock import AsyncMock

import pytest

from vococo.voice import stt


def _transcripts(sentences):
    """sentences: [(speaker_id, text), ...] → paraformer 结果 JSON 的 transcripts。"""
    return [{"channel_id": "0", "text": "x", "sentences": [
        {"speaker_id": sid, "text": t} for sid, t in sentences
    ]}]


async def _noop_cleanup(text: str) -> str:
    return text


@pytest.mark.anyio
async def test_format_meeting_groups_by_speaker(monkeypatch):
    """连续同一人合并、编号按首次开口顺序、跳号 speaker_id 也连续编号。"""
    trans = _transcripts([
        (2, "首先我们过一下进度。"),
        (2, "上周完成了两件事。"),
        (7, "好的收到。"),
        (2, "那接下来看预算。"),
        (7, "没问题。"),
    ])
    monkeypatch.setattr(stt, "_cleanup", _noop_cleanup)  # 不触发外网清洗
    out = await stt._format_meeting(trans)
    assert out == (
        "[说话人1] 首先我们过一下进度。上周完成了两件事。\n"
        "[说话人2] 好的收到。\n"
        "[说话人1] 那接下来看预算。\n"
        "[说话人2] 没问题。"
    )


@pytest.mark.anyio
async def test_format_meeting_no_speaker_uses_plain_text(monkeypatch):
    """没有 sentence 级输出(分离未生效)时退回整段全文。"""
    trans = [{"channel_id": "0", "text": "整段转写文本", "sentences": []}]
    monkeypatch.setattr(stt, "_cleanup", _noop_cleanup)
    assert await stt._format_meeting(trans) == "整段转写文本"


@pytest.mark.anyio
@pytest.mark.parametrize("raw,cleaned,expected_calls", [
    ("password=synthetic-secret", "不该到达清洗", 0),
    ("合成测试文本", "password=synthetic-secret", 1),
    ("合成测试原句", "合成测试校对句", 1),
])
async def test_short_transcript_stops_sensitive_text_and_does_not_log_content(
    isolated, monkeypatch, capsys, raw, cleaned, expected_calls,
):
    monkeypatch.setattr(stt.config, "DASHSCOPE_API_KEY", "fixture-only")
    cleanup = AsyncMock(return_value=cleaned)
    monkeypatch.setattr(stt, "_cleanup", cleanup)

    class Response:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def text(self):
            return json.dumps({"output": {"choices": [{"message": {"content": [{"text": raw}]}}]}})

    class Session(Response):
        def post(self, _url, **kwargs):
            assert kwargs["allow_redirects"] is False
            return Response()

    monkeypatch.setattr(stt.aiohttp, "ClientSession", lambda **_: Session())
    text, error = await stt.transcribe(b"fixture sound", "memo.wav", "audio/wav")
    assert cleanup.await_count == expected_calls
    if "password=" in raw + cleaned:
        assert text is None and "凭据" in error
    else:
        assert text == cleaned and not error
    log = capsys.readouterr().out
    assert raw not in log and cleaned not in log


@pytest.mark.anyio
async def test_audio_credentials_stop_before_probe_or_network(isolated, monkeypatch):
    monkeypatch.setattr(stt.config, "DASHSCOPE_API_KEY", "fixture-only")
    probe = AsyncMock()
    monkeypatch.setattr(stt, "probe_duration", probe)
    monkeypatch.setattr(stt.aiohttp, "ClientSession", lambda **_: pytest.fail("不应请求转写服务"))
    result = await stt.transcribe_attachment(b"fixture sound", "credentials.wav", "audio/wav", host="fixture.invalid")
    assert result[0] is None and "凭据" in result[1]
    probe.assert_not_called()
    for convert, kwargs in ((stt.transcribe, {}), (stt.transcribe_meeting, {"host": "fixture.invalid"})):
        result = await convert(b"metadata: fixture-only", "memo.wav", "audio/wav", **kwargs)
        assert result[0] is None and "凭据" in result[1]


def _silent_wav(seconds):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\0\0" * (8000 * seconds))
    return buffer.getvalue()


@pytest.mark.anyio
async def test_private_attachment_probes_real_audio_and_never_uses_public_route(isolated, monkeypatch):
    monkeypatch.setattr(stt.config, "DASHSCOPE_API_KEY", "fixture-only")
    monkeypatch.setattr(stt.config, "PUBLISHED_DIR", isolated / "published")
    monkeypatch.setattr(stt.config, "ASR_FLASH_MAX_SECONDS", 2)
    short = AsyncMock(return_value=("转写完成", ""))
    public = AsyncMock()
    monkeypatch.setattr(stt, "transcribe", short)
    monkeypatch.setattr(stt, "transcribe_meeting", public)

    monkeypatch.setattr(stt, "_PRIVATE_MAX_SECONDS", 3)
    assert await stt.transcribe_private_attachment(_silent_wav(1), "memo.wav", "audio/wav") == ("转写完成", "")
    memo = isolated / "memo.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc",
                    "-t", "1", "-c:a", "aac", str(memo)], check=True)
    assert await stt.transcribe_private_attachment(memo.read_bytes(), "memo.m4a", "audio/mp4") == ("转写完成", "")
    video = isolated / "fixture.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=64x64",
                    "-f", "lavfi", "-i", "anullsrc", "-t", "1", "-c:v", "mpeg4", str(video)], check=True)
    multi = isolated / "multiple.mka"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc",
                    "-map", "0:a:0", "-map", "0:a:0", "-t", "1", "-c:a", "pcm_s16le", str(multi)], check=True)
    for audio, error in ((_silent_wav(4), "超限未发送"), (b"not an audio file", "无法确认"),
                         (video.read_bytes(), "无法确认"), (multi.read_bytes(), "无法确认")):
        text, note = await stt.transcribe_private_attachment(audio, "memo.wav", "audio/wav")
        assert text is None and error in note
    assert short.await_count == 2
    public.assert_not_called()
    assert not stt.config.PUBLISHED_DIR.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["complete", "part_failed", "credential_split", "revoked"])
async def test_private_long_audio_transcribes_real_segments_without_publishing(isolated, monkeypatch, case):
    monkeypatch.setattr(stt.config, "DASHSCOPE_API_KEY", "fixture-only")
    monkeypatch.setattr(stt.config, "PUBLISHED_DIR", isolated / "published")
    monkeypatch.setattr(stt.config, "ASR_FLASH_MAX_SECONDS", 2)
    public = AsyncMock()
    monkeypatch.setattr(stt, "transcribe_meeting", public)
    checked, sent = [], []

    async def recheck():
        checked.append(True)
        if case == "revoked" and len(checked) == 2:
            raise ValueError("旧的上传请求")

    async def transcribe(data, name, mime, *, timeout_sec, before_upload, cleanup, require_completion):
        await before_upload()
        assert mime == "audio/wav" and not cleanup and timeout_sec == 180 and require_completion
        with wave.open(io.BytesIO(data), "rb") as stream:
            assert stream.getframerate() == 16000 and stream.getnchannels() == 1
            assert 0 < stream.getnframes() < 2 * stream.getframerate()
        sent.append(name)
        index = len(sent)
        if case == "part_failed" and index == 2:
            return None, "模拟转写失败"
        if case == "credential_split":
            return ("尾" if index == 1 else "password=synt" if index == 2 else "hetic-secret"), ""
        return f"文字{index}", ""

    monkeypatch.setattr(stt, "transcribe", transcribe)
    if case == "revoked":
        with pytest.raises(ValueError, match="旧的上传请求"):
            await stt.transcribe_private_attachment(_silent_wav(3), "memo.wav", "audio/wav", before_upload=recheck)
        assert len(sent) == 1
    else:
        result, error = await stt.transcribe_private_attachment(
            _silent_wav(3), "memo.wav", "audio/wav", before_upload=recheck,
        )
        if case == "complete":
            assert result == "[00:00] 文字1\n\n[00:01] 文字2\n\n[00:02] 文字3" and not error
        elif case == "part_failed":
            assert result is None and "未提交部分" in error and len(sent) == 2
        else:
            assert result is None and "凭据" in error
    public.assert_not_called()
    assert not stt.config.PUBLISHED_DIR.exists()
    assert not list(stt.config.AUDIO_DIR.rglob("private-asr-*"))


def test_long_audio_segments_require_finished_asr_response():
    for choices in ([], [{"message": {"content": [{"text": ""}]}}],
                    [{"finish_reason": "length", "message": {"content": [{"text": "不完整"}]}}],
                    [{"finish_reason": "stop", "message": {"content": []}}]):
        with pytest.raises(ValueError):
            stt._flash_transcript(json.dumps({"output": {"choices": choices}}), require_completion=True)
    silent = {"output": {"choices": [{"finish_reason": "stop", "message": {"content": [{"text": ""}]}}]}}
    assert stt._flash_transcript(json.dumps(silent), require_completion=True) == ""


@pytest.mark.anyio
async def test_private_transcription_rechecks_at_the_network_boundary(isolated, monkeypatch):
    monkeypatch.setattr(stt.config, "DASHSCOPE_API_KEY", "fixture-only")
    monkeypatch.setattr(stt, "probe_duration", AsyncMock(return_value=1.0))
    monkeypatch.setattr(stt.aiohttp, "ClientSession", lambda **_: pytest.fail("未经最终复验不得连接"))
    recheck = AsyncMock(side_effect=ValueError("已失效"))
    with pytest.raises(ValueError, match="已失效"):
        await stt.transcribe_private_attachment(b"fixture", "memo.wav", "audio/wav", before_upload=recheck)
    recheck.assert_awaited_once()


@pytest.mark.anyio
async def test_attachment_routes_by_duration(isolated, monkeypatch):
    """三档分流:≥40 分钟会议(带分离);4.5~40 分钟个人长录音(paraformer 不开分离);
    <4.5 分钟走 qwen3-asr-flash;探测失败不阻塞。"""
    from vococo import config

    monkeypatch.setattr(config, "AUDIO_DIR", isolated / "audio")
    monkeypatch.setattr(config, "PUBLISHED_DIR", isolated / "published")
    monkeypatch.setattr(config, "DASHSCOPE_API_KEY", "k")
    durations = [3600.0]
    seen_diarize = []

    async def fake_probe(audio, filename):
        return durations[0]

    async def fake_meeting(audio, filename, ctype, *, host, diarize=True):
        seen_diarize.append(diarize)
        return ("[说话人1] 会议内容" if diarize else "个人长录音内容", "")

    async def fake_short(audio, filename, ctype, *, timeout_sec=180):
        return ("短录音", "")

    monkeypatch.setattr(stt, "probe_duration", fake_probe)
    monkeypatch.setattr(stt, "transcribe_meeting", fake_meeting)
    monkeypatch.setattr(stt, "transcribe", fake_short)

    durations[0] = 3600.0  # ≥40 分钟:会议,开分离
    text, _ = await stt.transcribe_attachment(b"x", "m.m4a", "audio/m4a", host="h")
    assert text == "[说话人1] 会议内容"

    durations[0] = 600.0  # 10 分钟:个人长录音,paraformer 不开分离
    text, _ = await stt.transcribe_attachment(b"x", "m.m4a", "audio/m4a", host="h")
    assert text == "个人长录音内容"

    durations[0] = 60.0  # <4.5 分钟:qwen3-asr-flash
    text, _ = await stt.transcribe_attachment(b"x", "m.m4a", "audio/m4a", host="h")
    assert text == "短录音"

    durations[0] = None  # ffprobe 失败
    text, _ = await stt.transcribe_attachment(b"x", "m.m4a", "audio/m4a", host="h")
    assert text == "短录音"

    assert seen_diarize == [True, False]  # 会议开分离、个人长录音关分离


@pytest.mark.anyio
async def test_attachment_falls_back_to_meeting_when_flash_says_too_long(isolated, monkeypatch):
    """探测失败/判成短录音,但快速通道以"超过时长限制"拒绝时,兜底改走会议转写重试,
    不直接把错误甩给用户(2026-08-25 谈判策略录音就是撞在这:探测失败误判成短录音,
    直接报错没重试)。"""
    from vococo import config

    monkeypatch.setattr(config, "AUDIO_DIR", isolated / "audio")
    monkeypatch.setattr(config, "PUBLISHED_DIR", isolated / "published")
    monkeypatch.setattr(config, "DASHSCOPE_API_KEY", "k")

    async def fake_probe(audio, filename):
        return None  # ffprobe 探测失败

    async def fake_short(audio, filename, ctype, *, timeout_sec=180):
        return None, "音频超过转写服务时长限制,暂不支持"

    seen_diarize = []

    async def fake_meeting(audio, filename, ctype, *, host, diarize=True):
        seen_diarize.append(diarize)
        return "个人长录音内容", ""

    monkeypatch.setattr(stt, "probe_duration", fake_probe)
    monkeypatch.setattr(stt, "transcribe", fake_short)
    monkeypatch.setattr(stt, "transcribe_meeting", fake_meeting)

    text, err = await stt.transcribe_attachment(b"x", "m.m4a", "audio/m4a", host="h")
    assert text == "个人长录音内容"
    assert err == ""
    assert seen_diarize == [False]  # 兜底重试不开说话人分离


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["clean", "with_speaker", "sentence_only"])
async def test_meeting_result_cleans_public_file_without_retrying_sensitive_text(isolated, monkeypatch, kind):
    """转写成功或检测到凭据时，都按原有流程撤下临时文件；敏感结果不触发再次外发。"""
    import aiohttp

    from vococo import config

    monkeypatch.setattr(config, "AUDIO_DIR", isolated / "audio")
    monkeypatch.setattr(config, "PUBLISHED_DIR", isolated / "published")
    monkeypatch.setattr(config, "DASHSCOPE_API_KEY", "k")
    monkeypatch.setattr(stt, "_cleanup_stale_meeting_files", lambda: None)

    async def fake_channels(p):
        return 1  # 单声道,不转码

    monkeypatch.setattr(stt, "_meeting_channels", fake_channels)

    cleaner = AsyncMock(side_effect=_noop_cleanup)
    short = AsyncMock()
    monkeypatch.setattr(stt, "_cleanup", cleaner)
    monkeypatch.setattr(stt, "transcribe", short)

    class _Resp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _SubmitResp(_Resp):
        async def text(self):
            return json.dumps({"output": {"task_id": "t1"}})

    class _QueryResp(_Resp):
        async def text(self):
            return json.dumps({
                "output": {
                    "task_status": "SUCCEEDED",
                    "results": [{"transcription_url": "https://result.oss/1.json"}],
                }
            })

    class _DownloadResp(_Resp):
        async def text(self):
            # 真实结果 JSON:transcripts → sentences(带 speaker_id)
            return json.dumps({"transcripts": [{
                "channel_id": "0",
                "text": "" if kind == "sentence_only" else "你好",
                "sentences": ([{"text": "password=synthetic-secret"}] if kind == "sentence_only" else [
                    {"speaker_id": 0, "text": "你好"},
                    {"speaker_id": 1, "text": "再见" if kind == "clean" else "password=synthetic-secret"},
                ]),
            }]})

    class _Sess:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, url, **k):
            return _SubmitResp()

        def get(self, url, **k):
            return _DownloadResp() if "result.oss" in url else _QueryResp()

    monkeypatch.setattr(stt.aiohttp, "ClientSession", _Sess)
    text, err = await stt.transcribe_meeting(
        b"audio-bytes", "m.m4a", "audio/m4a", host="vococo.example.com"
    )
    if kind != "clean":
        assert text is None and "凭据" in err
        cleaner.assert_not_called()
    else:
        assert text == "[说话人1] 你好\n[说话人2] 再见" and not err
        cleaner.assert_awaited_once()
    short.assert_not_called()
    assert list(config.PUBLISHED_DIR.iterdir()) == []  # 公网临时文件已删
    # 本地探测/转码残留清空(.meeting 空目录留着无害)
    tmp_dir = config.AUDIO_DIR / ".meeting"
    assert not tmp_dir.exists() or list(tmp_dir.iterdir()) == []


@pytest.mark.anyio
async def test_meeting_falls_back_on_submit_error(isolated, monkeypatch):
    """提交任务网络失败 → 降级 qwen3-asr-flash,不把失败抛给用户,临时文件照删。"""
    import aiohttp

    from vococo import config

    monkeypatch.setattr(config, "AUDIO_DIR", isolated / "audio")
    monkeypatch.setattr(config, "PUBLISHED_DIR", isolated / "published")
    monkeypatch.setattr(config, "DASHSCOPE_API_KEY", "k")
    monkeypatch.setattr(stt, "_cleanup_stale_meeting_files", lambda: None)

    async def fake_channels(p):
        return 1

    monkeypatch.setattr(stt, "_meeting_channels", fake_channels)

    seen = {}

    async def fake_short(audio, filename, ctype, *, timeout_sec=180):
        seen["timeout"] = timeout_sec
        return ("降级文本", "")

    monkeypatch.setattr(stt, "transcribe", fake_short)

    class _Sess:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def post(self, *a, **k):
            raise aiohttp.ClientError("connection refused")

    monkeypatch.setattr(stt.aiohttp, "ClientSession", _Sess)
    text, err = await stt.transcribe_meeting(
        b"audio-bytes", "m.m4a", "audio/m4a", host="vococo.example.com"
    )
    assert text == "降级文本"
    assert seen["timeout"] == 180
    assert list(config.PUBLISHED_DIR.iterdir()) == []


@pytest.mark.anyio
async def test_probe_duration_real_ffmpeg(isolated, monkeypatch):
    """真实 ffmpeg 造 2 秒音频,验证 ffprobe 探测链路(本机装有 ffmpeg)。"""
    from vococo import config

    monkeypatch.setattr(config, "AUDIO_DIR", isolated / "audio")
    wav = isolated / "two_sec.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "anullsrc=r=16000:cl=mono", "-t", "2", str(wav)],
        check=True,
    )
    with open(wav, "rb") as f:
        audio = f.read()
    d = await stt.probe_duration(audio, "two_sec.wav")
    assert d is not None and abs(d - 2.0) < 0.2
