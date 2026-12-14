"""受资源限额的离线文档正文提取进程，不渲染或执行附件。"""
from __future__ import annotations

import io
import posixpath
import re
import resource
import sys
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from defusedxml.ElementTree import fromstring

_INPUT_LIMIT = 32 * 1024 * 1024
_TEXT_LIMIT = 1024 * 1024
_ARCHIVE_LIMIT = 32 * 1024 * 1024
_XML_LIMIT = 4 * 1024 * 1024
_CREDENTIAL_LABELS = {
    "password", "passwd", "authorization", "apikey", "token", "accesstoken", "refreshtoken",
    "clientsecret", "secret", "credential", "credentials", "密码", "口令", "令牌", "密钥",
}
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DRAW = "http://schemas.openxmlformats.org/drawingml/2006/main"
_SLIDE = "http://schemas.openxmlformats.org/presentationml/2006/main"


class LimitError(ValueError):
    pass


class ProtectedError(ValueError):
    pass


def _tag(namespace, name):
    return f"{{{namespace}}}{name}"


def _xml(archive, filename):
    item = archive.getinfo(filename)
    if item.file_size > _XML_LIMIT:
        raise LimitError("XML size limit")
    with archive.open(item) as stream:
        data = stream.read(_XML_LIMIT + 1)
    if len(data) > _XML_LIMIT:
        raise LimitError("XML size limit")
    return fromstring(data, forbid_dtd=True)


def _text(node, namespace, name="t"):
    return "".join(item.text or "" for item in node.iter(_tag(namespace, name)))


def _targets(archive, folder, relfile, allowed_prefix):
    targets = {}
    for entry in _xml(archive, relfile):
        target = entry.get("Target", "")
        if entry.get("TargetMode", "Internal") != "Internal" or "\\" in target:
            continue
        path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
        if path.startswith(allowed_prefix) and path.endswith(".xml"):
            targets[entry.get("Id")] = path
    return targets


def _target(targets, node):
    path = targets.get(node.get(_tag(_REL, "id")))
    if not path:
        raise ValueError("missing document part")
    return path


def _word_hidden(props):
    return props is not None and any(
        node.get(_tag(_WORD, "val"), "1") not in ("0", "false", "off")
        for tag in ("vanish", "webHidden", "specVanish") for node in props.iter(_tag(_WORD, tag))
    )


def _check_word_styles(archive, body):
    if "word/styles.xml" not in archive.namelist():
        return
    styles = _xml(archive, "word/styles.xml")
    if _word_hidden(styles.find(_tag(_WORD, "docDefaults"))):
        raise ValueError("hidden text default")
    by_id = {item.get(_tag(_WORD, "styleId")): item for item in styles.iter(_tag(_WORD, "style"))}
    used = {node.get(_tag(_WORD, "val")) for name in ("pStyle", "rStyle", "tblStyle")
            for node in body.iter(_tag(_WORD, name))}
    used.update(key for key, item in by_id.items() if item.get(_tag(_WORD, "default")) in ("1", "true", "on"))
    seen = set()
    while used:
        key = used.pop()
        if key in seen or key not in by_id:
            continue
        seen.add(key)
        style = by_id[key]
        if _word_hidden(style):
            raise ValueError("hidden text style")
        base = style.find(_tag(_WORD, "basedOn"))
        if base is not None:
            used.add(base.get(_tag(_WORD, "val")))


def _word_parts(node):
    if node.tag == _tag(_WORD, "r") and _word_hidden(node.find(_tag(_WORD, "rPr"))):
        return
    for child in node:
        if child.tag == _tag(_WORD, "t"):
            yield child.text or ""
        elif child.tag in (_tag(_WORD, "br"), _tag(_WORD, "cr")):
            yield "\n"
        elif child.tag in (_tag(_WORD, "tab"), _tag(_WORD, "ptab")):
            yield "\t"
        else:
            yield from _word_parts(child)


def _docx(archive):
    body = _xml(archive, "word/document.xml").find(_tag(_WORD, "body"))
    _check_word_styles(archive, body)
    for paragraph in body.iter(_tag(_WORD, "p")):
        yield "".join(_word_parts(paragraph))


def _slide_paragraphs(node):
    if node.tag in {_tag(_SLIDE, k) for k in ("sp", "pic", "cxnSp", "graphicFrame", "grpSp")}:
        props = node.find(f"./*/{_tag(_SLIDE, 'cNvPr')}")
        if props is not None and props.get("hidden") in ("1", "true"):
            return
    if node.tag == _tag(_DRAW, "p"):
        yield "".join("\n" if child.tag == _tag(_DRAW, "br") else _text(child, _DRAW) for child in node)
        return
    for child in node:
        yield from _slide_paragraphs(child)


def _pptx(archive):
    targets = _targets(archive, "ppt", "ppt/_rels/presentation.xml.rels", "ppt/slides/")
    for index, slide in enumerate(_xml(archive, "ppt/presentation.xml").iter(_tag(_SLIDE, "sldId")), 1):
        content = _xml(archive, _target(targets, slide))
        if content.get("show") in ("0", "false"):
            continue
        yield f"[幻灯片 {index}]"
        yield from _slide_paragraphs(content)


def _cell_text(cell, strings):
    kind = cell.get("t")
    value = cell.findtext(_tag(_SHEET, "v"))
    if kind == "inlineStr":
        return _text(cell, _SHEET)
    if kind == "s" and value is not None:
        index = int(value)
        if not 0 <= index < len(strings):
            raise ValueError("invalid shared string index")
        return strings[index]
    if not value and cell.find(_tag(_SHEET, "f")) is not None:
        return "[公式无缓存值]"
    return value or ""


def _visible_cells(content):
    # 列区间用差值表，避免为大片隐藏列逐个重复展开。
    changes = [0] * 16386
    for col in content.iter(_tag(_SHEET, "col")):
        if col.get("hidden") in ("1", "true"):
            first, last = int(col.get("min", "0")), int(col.get("max", "0"))
            if not 1 <= first <= last <= 16384:
                raise ValueError("invalid hidden columns")
            changes[first] += 1
            changes[last + 1] -= 1
    for index in range(1, len(changes)):
        changes[index] += changes[index - 1]
    settings = content.find(_tag(_SHEET, "sheetFormatPr"))
    default_hidden = settings is not None and settings.get("zeroHeight") in ("1", "true")
    for row in content.iter(_tag(_SHEET, "row")):
        hidden = row.get("hidden")
        if hidden in ("1", "true") or (default_hidden and hidden not in ("0", "false")):
            continue
        for cell in row.iter(_tag(_SHEET, "c")):
            ref = cell.get("r", "")
            match = re.fullmatch(r"([A-Z]{1,3})[1-9][0-9]{0,6}", ref)
            if not match:
                raise ValueError("invalid cell address")
            column = 0
            for letter in match[1]:
                column = column * 26 + ord(letter) - ord("A") + 1
            if column > 16384:
                raise ValueError("invalid cell column")
            if not changes[column]:
                yield ref, cell


def _xlsx(archive):
    targets = _targets(archive, "xl", "xl/_rels/workbook.xml.rels", ("xl/worksheets/", "xl/chartsheets/"))
    strings = []
    if "xl/sharedStrings.xml" in archive.namelist():
        strings = [_text(item, _SHEET) for item in _xml(archive, "xl/sharedStrings.xml").iter(_tag(_SHEET, "si"))]
    for sheet in _xml(archive, "xl/workbook.xml").iter(_tag(_SHEET, "sheet")):
        if sheet.get("state", "visible") != "visible":
            continue
        path = _target(targets, sheet)
        if path.startswith("xl/chartsheets/"):
            continue
        yield f"[工作表：{sheet.get('name', '')}]"
        content = _xml(archive, path)
        for ref, cell in _visible_cells(content):
            if value := _cell_text(cell, strings):
                # 标签和值经常分列/分行，普通文本的凭据正则看不到这个结构。
                label = re.sub(r"[\s_-]+", "", value.casefold()).strip(":：=")
                if label in _CREDENTIAL_LABELS:
                    raise ProtectedError("credential column")
                yield f"{ref}\t{value}"


def _office(extension, data):
    parser = {".docx": _docx, ".xlsx": _xlsx, ".pptx": _pptx}[extension]
    with ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if (len(entries) > 2000 or sum(item.file_size for item in entries) > _ARCHIVE_LIMIT
                or len({entry.filename for entry in entries}) != len(entries)):
            raise LimitError("archive limit")
        if any(item.compress_type not in (ZIP_STORED, ZIP_DEFLATED) or item.flag_bits & 1 for item in entries):
            raise ValueError("unsupported archive encoding")
        if any(item.filename.lower().endswith("vbaproject.bin") for item in entries):
            raise ValueError("macro project")
        yield from parser(archive)


def _limits():
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    resource.setrlimit(resource.RLIMIT_FSIZE, (_TEXT_LIMIT, _TEXT_LIMIT))
    # Darwin 不支持设置 RLIMIT_AS；两端都仍有解压、对象数、CPU 和墙钟上限。
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)


def _collect(lines):
    out = bytearray()
    for line in lines:
        if not line.strip():
            continue
        data = (line + "\n").encode("utf-8")
        if len(out) + len(data) > _TEXT_LIMIT:
            raise LimitError("text limit")
        out.extend(data)
    if not out:
        raise ValueError("no extracted text")
    return out


def main():
    _limits()
    try:
        data = sys.stdin.buffer.read(_INPUT_LIMIT + 1)
        if len(data) > _INPUT_LIMIT:
            raise LimitError("input limit")
        sys.stdout.buffer.write(_collect(_office(sys.argv[1], data)))
    except LimitError:
        return 3
    except ProtectedError:
        return 4
    except Exception:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
