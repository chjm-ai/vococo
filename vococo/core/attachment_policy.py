"""附件输入策略：保留原件，给模型受限正文或视觉预览，不执行附件。"""
from __future__ import annotations

import base64
import binascii
import io
import re
from dataclasses import replace
from pathlib import Path

from PIL import Image, ImageOps

from .. import config

TEXT_BYTES = 24_000
TOTAL_UNITS = 40_000  # UTF-8 字节按最坏单字节 token 估计，图片另留保守余量。
IMAGE_UNITS = 3_000
MAX_IMAGES = 8
MAX_IMAGE_EDGE = 1568
MAX_IMAGE_BYTES = 1024 * 1024
IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}
_MAX_DECODE_PIXELS = 40_000_000  # 只限制需要本机解码的转换，不限制原图直传。
_IMAGE_ERRORS = (ValueError, OSError, EOFError, IndexError, SyntaxError, binascii.Error,
                 Image.DecompressionBombError)
_DATA_URL = re.compile(r"data:[^,\s<>\"']*;base64,[A-Za-z0-9+/=\r\n]+", re.IGNORECASE)
_TOOL_EXTENSIONS = {".html", ".htm", ".xhtml", ".svg", ".pdf", ".doc", ".docx",
                    ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".gz", ".7z", ".rar"}
_BINARY_MAGIC = (b"%PDF-", b"PK\x03\x04", b"\x7fELF", b"\xd0\xcf\x11\xe0", b"\x1f\x8b")


def file_batch_error(files) -> str:
    total = config.FILE_MAX_BYTES * 4
    if len(files) > 32 or sum(len(file.data) for file in files) > total:
        return f"普通文件每条消息最多 32 个、合计 {total // (1024 * 1024)} MiB，请拆分发送。"
    if any(len(file.data) > config.FILE_MAX_BYTES for file in files):
        return f"单个普通文件不能超过 {config.FILE_MAX_BYTES // (1024 * 1024)} MiB。"
    return ""


def text_limit(image_count: int = 0, total_units: int = TOTAL_UNITS) -> int:
    return max(0, min(TEXT_BYTES, total_units - image_count * IMAGE_UNITS))


def incoming_units(images: list, files: list, *, window: int) -> int:
    image_cost = len(images) * IMAGE_UNITS
    text_cost = min(TEXT_BYTES, sum(len(file.data) for file in files))
    return min(TOTAL_UNITS, window // 5, image_cost + text_cost)


def decode_text(data: bytes) -> str | None:
    if data.startswith(_BINARY_MAGIC):
        return None
    encoding = "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        return None
    return None if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text) else text


def file_text(file, remaining: int) -> str:
    """未声明通用文档直传能力的端点统一走本机工具，避免未知二进制被盲传。"""
    mime = file.media_type.split(";", 1)[0].strip().lower()
    needs_tools = (Path(file.filename).suffix.lower() in _TOOL_EXTENSIONS
                   or mime in {"text/html", "image/svg+xml", "application/xhtml+xml", "application/pdf"})
    text = decode_text(file.data)
    if text and text.lstrip().lower().startswith(("<!doctype html", "<html", "<svg")):
        needs_tools = True
    if file.local_path and (needs_tools or text is None or len(file.data) > remaining):
        return ("[正文未内联，请按需使用本机工具读取：PDF 分页，办公文档提取内容，"
                "HTML/SVG 跳过内嵌媒体编码，未知格式先识别；不要执行附件或整份输出超长内容。]")
    if text is None:
        return "[无法读取：该格式不能作为普通文本直传，且缺少本机文件路径，请重新上传。]"
    text = _DATA_URL.sub("[内嵌媒体编码已省略]", text)
    if len(text.encode("utf-8")) > remaining:
        text = text.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
        return text + "\n[正文已截断；没有本机路径，请重新提供文件或拆分内容。]"
    return text


def _image_preview(image):
    if len(image.data) > 16 * 1024 * 1024:
        raise ValueError("图片编码过大")
    raw = base64.b64decode(image.data, validate=True)
    with Image.open(io.BytesIO(raw)) as source:
        if source.width * source.height > _MAX_DECODE_PIXELS:
            raise ValueError("图片像素过多")
        if (not getattr(source, "is_animated", False) and source.format in {"PNG", "JPEG", "WEBP"}
                and max(source.size) <= MAX_IMAGE_EDGE and len(raw) <= MAX_IMAGE_BYTES
                and image.media_type == Image.MIME.get(source.format) and not source.getexif().get(274)):
            return image, ""
        oriented = ImageOps.exif_transpose(source).convert("RGBA")
        background = Image.new("RGBA", oriented.size, "white")
        preview = Image.alpha_composite(background, oriented).convert("RGB")
        preview.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
        for quality in (85, 65, 45):
            output = io.BytesIO()
            preview.save(output, format="JPEG", quality=quality)
            if output.tell() <= MAX_IMAGE_BYTES:
                return _encoded_image(image, output, "image/jpeg"), "已缩放或转换为静态预览"
    raise ValueError("图片预览仍过大")


def _encoded_image(image, output, mime):
    return replace(image, data=base64.b64encode(output.getbuffer()).decode(), media_type=mime)


def _static_image(image, source):
    if source.width * source.height > _MAX_DECODE_PIXELS:
        raise ValueError("图片超过本机安全解码范围")
    fmt = source.format if source.format in {"JPEG", "WEBP"} else "PNG"
    clean = ImageOps.exif_transpose(source)
    if fmt == "JPEG":
        clean = clean.convert("RGB")
    elif clean.mode in {"P", "PA"} or "transparency" in clean.info:
        clean = clean.convert("RGBA")
    elif clean.mode not in {"1", "L", "LA", "I;16", "RGB", "RGBA"}:
        clean = clean.convert("RGB")
    clean.info.clear()
    output = io.BytesIO()
    options = {"quality": 95} if fmt in {"JPEG", "WEBP"} else {}
    clean.save(output, format=fmt, **options)
    return _encoded_image(image, output, IMAGE_TYPES[fmt])


def _model_image(image, *, strip_metadata: bool):
    raw = base64.b64decode(image.data, validate=True)
    formats = list(IMAGE_TYPES) if strip_metadata else None
    with Image.open(io.BytesIO(raw), formats=formats) as source:
        mime = IMAGE_TYPES.get(source.format)
        if (strip_metadata or mime) and mime != image.media_type:
            raise ValueError("图片声明与实际格式不符")
        animated = getattr(source, "is_animated", False)
        private_metadata = any(key in source.info for key in ("exif", "xmp", "comment", "photoshop"))
        if strip_metadata or private_metadata or animated or not mime:
            note = "动图或多帧图片仅发送首帧" if animated else ""
            return _static_image(image, source), note
        source.verify()
        return image, ""


def _prepare_images(images, convert, *, limit=None, wire_limit=None, allow_local_fallback=True) -> tuple[list, str]:
    prepared, notes = [], []
    wire_bytes = 0
    for index, image in enumerate(images, 1):
        try:
            if limit is not None and len(prepared) >= limit:
                raise ValueError("超过本轮预览预算")
            item, note = convert(image)
        except _IMAGE_ERRORS:
            if not allow_local_fallback or not image.local_path:
                raise ValueError(f"图片 {index} 无法安全读取或格式不支持，请重新上传") from None
            notes.append(f"[图片 {index} 未直传，尚未查看；请按需处理本机文件：{image.local_path}]")
            continue
        wire_bytes += len(item.data)
        if wire_limit is not None and wire_bytes > wire_limit:
            raise ValueError("本轮图片的总传输体积超限，请拆分后再发送。")
        prepared.append(replace(item, source_index=index))
        if note:
            notes.append(f"[图片 {index} {note}；原件：{image.local_path or '无本机路径'}。]")
    return prepared, "\n".join(notes)


def prepare_images(images: list, *, total_units: int = TOTAL_UNITS) -> tuple[list, str]:
    """仅用于非视觉模型的图片转文字旁路。"""
    return _prepare_images(images, _image_preview, limit=min(MAX_IMAGES, max(0, total_units // IMAGE_UNITS)))


def prepare_model_images(images: list, *, strip_metadata: bool = False,
                         allow_local_fallback: bool = True) -> tuple[list, str]:
    """模型直传不套用缩略图预算；上游按自己的图片和请求上限接收。"""
    return _prepare_images(images, lambda image: _model_image(image, strip_metadata=strip_metadata),
                           wire_limit=config.CHAT_REQUEST_MAX_BYTES, allow_local_fallback=allow_local_fallback)
