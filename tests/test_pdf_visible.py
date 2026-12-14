"""合成 PDF 验证本机可见页渲染，不连接外部服务。"""
import base64
import io
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from vococo.core import free_attachments, pdf_visible
from vococo.core.agent import FileAttachment
from vococo.core.free_provider import ProviderError
from vococo.gateway.codex_native import cli_binary

mac_pdf = pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/swiftc").is_file() or not cli_binary(),
    reason="需要 macOS 系统渲染器和本机沙箱",
)


def _pdf(*, annotation=False, view_clip=False):
    stream = (b"BT /F1 24 Tf 72 710 Td (VISIBLE 42) Tj ET\n"
              b"BT /F1 24 Tf 72 620 Td (COVERED 987) Tj ET\n"
              b"0 0 0 rg 60 598 300 65 re f\n")
    page = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> ")
    page += b"/Annots [6 0 R] >>" if annotation else b">>"
    catalog = b"<< /Type /Catalog /Pages 2 0 R "
    catalog += b"/ViewerPreferences << /ViewClip /TrimBox >> >>" if view_clip else b">>"
    objects = [catalog, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>", page,
               f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    if annotation:
        objects.append(b"<< /Type /Annot /Subtype /Square /Rect [60 680 360 755] >>")
    data = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(data)


@mac_pdf
def test_rendered_pdf_contains_black_mask_not_underlying_glyphs():
    raw = _pdf()
    assert b"COVERED 987" in raw
    page, = pdf_visible.render(raw, pages=1, timeout=55)
    preview = base64.b64decode(page.data)
    assert b"COVERED" not in preview and len(preview) < 1024 * 1024
    with Image.open(io.BytesIO(preview)) as image:
        grey = image.convert("L")
        width, height = image.size

        def rectangle(left, bottom, right, top):
            return grey.crop((int(width * left / 612), int(height * (792 - top) / 792),
                              int(width * right / 612), int(height * (792 - bottom) / 792)))

        assert max(image.size) <= 1568
        assert rectangle(78, 609, 236, 649).getextrema() == (0, 0)
        assert rectangle(68, 707, 245, 740).getextrema() == (0, 255)


@mac_pdf
@pytest.mark.anyio
async def test_pdf_preflight_and_execution_use_only_the_verified_vision_path(monkeypatch):
    raw = _pdf()
    file = FileAttachment(raw, "application/pdf", "fixture.pdf")
    render = pdf_visible.render

    def not_yet(*_, **__):
        pytest.fail("预检不应重复渲染 PDF")

    monkeypatch.setattr(pdf_visible, "render", not_yet)
    with pytest.raises(ProviderError, match="未验证 PDF 读图"):
        await free_attachments.prepare([file])
    assert not (await free_attachments.prepare([file], allow_pdf=True, preflight=True)).images
    monkeypatch.setattr(pdf_visible, "render", render)
    result = await free_attachments.prepare([file], allow_pdf=True)
    block, = result.image_blocks()
    assert block["image_url"]["url"].startswith("data:image/")
    assert "PDF 可见页预览" in result.context and "COVERED" not in result.context
    assert file.data == raw


@mac_pdf
@pytest.mark.parametrize("flags", [{"annotation": True}, {"view_clip": True}])
def test_pdf_ambiguous_visibility_fails_closed(flags):
    with pytest.raises(ProviderError, match="视图裁剪"):
        pdf_visible.render(_pdf(**flags), pages=1, timeout=55)


@pytest.mark.skipif(sys.platform == "win32", reason="需要 POSIX 进程组")
def test_renderer_timeout_also_stops_child_process(tmp_path):
    child = "import time,pathlib; pathlib.Path('ready').touch(); time.sleep(2); pathlib.Path('survived').touch()"
    parent = f"import subprocess,sys; subprocess.run([sys.executable, '-c', {child!r}])"
    with pytest.raises(subprocess.TimeoutExpired):
        pdf_visible._run_group([sys.executable, "-c", parent], str(tmp_path), timeout=1)
    assert (tmp_path / "ready").exists()
    time.sleep(1.2)
    assert not (tmp_path / "survived").exists()


def test_unsupported_host_never_uses_hidden_pdf_text(monkeypatch):
    monkeypatch.setattr(pdf_visible.sys, "platform", "linux")
    with pytest.raises(ProviderError, match="未读取底层文字"):
        pdf_visible.render(_pdf(), pages=1)
