"""用合成文档验证本机正文提取，不调用外部服务。"""
import io
import zipfile

import pytest
from docx import Document
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from pptx import Presentation
from pptx.util import Inches

from vococo.core import document_text, free_attachments
from vococo.core.agent import FileAttachment
from vococo.core.free_provider import ProviderError


def _sample_docx():
    doc = Document()
    doc.add_paragraph("合成文档正文")
    doc.add_table(rows=1, cols=1).cell(0, 0).text = "合成文档表格"
    output = io.BytesIO()
    doc.save(output)
    return output.getvalue()


def _sample_xlsx():
    book = Workbook()
    book.active.title = "成本"
    book.active["B8"] = "合成表格数值"
    book.active["C3"] = "=2+2"
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


def _sample_pptx():
    deck = Presentation()
    for text in ("第一张幻灯片", "第二张幻灯片"):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = text
    output = io.BytesIO()
    deck.save(output)
    return output.getvalue()


@pytest.mark.parametrize("name,sample,expected", [
    ("report.docx", _sample_docx, ("合成文档正文", "合成文档表格")),
    ("cost.xlsx", _sample_xlsx, ("工作表：成本", "B8\t合成表格数值", "C3\t[公式无缓存值]")),
    ("deck.pptx", _sample_pptx, ("[幻灯片 1]\n第一张幻灯片", "[幻灯片 2]\n第二张幻灯片")),
])
@pytest.mark.anyio
async def test_attachment_uses_extracted_text_not_original_bytes(name, sample, expected):
    original = sample()
    prepared = await free_attachments.prepare([FileAttachment(original, "application/octet-stream", name)])
    assert all(text.replace("\n", "\\n").replace("\t", "\\t") in prepared.context for text in expected)
    assert not prepared.images and not prepared.deferred
    assert "文档提取文字" in prepared.context


@pytest.mark.anyio
async def test_large_document_is_readable_by_page_and_credentials_are_rejected():
    def docx_with(text):
        doc = Document()
        doc.add_paragraph(text)
        output = io.BytesIO()
        doc.save(output)
        return FileAttachment(output.getvalue(), "application/octet-stream", "notes.docx")

    long_doc = await free_attachments.prepare([docx_with("brief block " * 2500 + "tail")])
    assert "brief block" not in long_doc.context
    ok, page = long_doc.read(1, len(long_doc.deferred[1]) - len(b"tail\n"))
    assert ok and page.endswith("tail\n")
    with pytest.raises(ProviderError, match="凭据"):
        await free_attachments.prepare([docx_with("password=synthetic-only-secret")])


def test_invalid_document_fails_without_partial_text():
    with pytest.raises(ProviderError, match="实际格式不符"):
        document_text.extract("fake.docx", b"not a document")
    with pytest.raises(ProviderError, match="文档损坏"):
        document_text.extract("bad.docx", b"PK\x03\x04truncated")


def test_spreadsheet_skips_hidden_content_and_rejects_separated_credentials():
    book = Workbook()
    book.active["A1"] = "公开合计"
    book.active["B1"] = "隐列"
    book.active.column_dimensions["B"].hidden = True
    book.active["A2"] = "隐行"
    book.active.row_dimensions[2].hidden = True
    hidden = book.create_sheet("隐页")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "隐藏正文"
    original = io.BytesIO()
    book.save(original)
    text = document_text.extract("sample.xlsx", original.getvalue())
    assert "公开合计" in text and "隐" not in text
    book.active["A3"] = "Password"
    book.active["C3"] = "synthetic-adjacent-value"
    protected = io.BytesIO()
    book.save(protected)
    with pytest.raises(ProviderError, match="凭据字段"):
        document_text.extract("sample.xlsx", protected.getvalue())


def test_docx_and_pptx_preserve_separators_and_skip_hidden_text():
    docx = Document()
    p = docx.add_paragraph("标签\t12\n34")
    p.add_run("隐藏 Word 字段").font.hidden = True
    word = io.BytesIO()
    docx.save(word)
    text = document_text.extract("word.docx", word.getvalue())
    assert "标签\t12\n34" in text and "隐藏 Word 字段" not in text

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    shown = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1))
    shown.text_frame.paragraphs[0].text = "12\v34"
    hidden = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(6), Inches(1))
    hidden.text = "隐藏演示字段"
    hidden._element.xpath(".//p:cNvPr")[0].set("hidden", "1")
    slides = io.BytesIO()
    deck.save(slides)
    text = document_text.extract("slides.pptx", slides.getvalue())
    assert "12\n34" in text and "隐藏演示字段" not in text


def test_xlsx_skips_charts_and_default_hidden_rows():
    book = Workbook()
    book.active["A1"] = 42
    chart = BarChart()
    chart.add_data(Reference(book.active, min_col=1, min_row=1, max_row=1))
    book.create_chartsheet("图表页").add_chart(chart)
    hidden = book.create_sheet("默认隐藏行")
    hidden.sheet_format.zeroHeight = True
    hidden["A1"] = "不应提取的默认隐藏值"
    output = io.BytesIO()
    book.save(output)
    text = document_text.extract("view.xlsx", output.getvalue())
    assert "A1\t42" in text and "不应提取" not in text and "图表页" not in text


def test_office_rejects_nonstandard_compression_before_xml_read():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_BZIP2) as archive:
        archive.writestr("word/document.xml", "plain fixture")
    with pytest.raises(ProviderError, match="文档损坏"):
        document_text.extract("unsupported.docx", output.getvalue())


def test_document_text_rejects_unsupported_xml_declarations():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("word/document.xml", '<?xml version="1.0"?><!DOCTYPE doc><doc/>')
    with pytest.raises(ProviderError, match="文档损坏"):
        document_text.extract("disabled.docx", output.getvalue())
