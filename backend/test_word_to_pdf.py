import io
import unittest

import fitz
from docx import Document
from docx.enum.section import WD_ORIENT
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt

from services.word_to_pdf import (
    _convert_via_html,
    _docx_to_html_enhanced,
    _html_document,
    _maximum_table_columns,
    _unicode_font_path,
    convert_word_bytes_to_pdf_bytes,
)


class WordToPdfTests(unittest.TestCase):
    def test_detects_wide_table_and_uses_landscape_css(self):
        row = "".join(f"<td>Cột {index}</td>" for index in range(10))
        html = f"<table><tr>{row}</tr></table>"
        self.assertEqual(_maximum_table_columns(html), 10)
        self.assertIn("size:A4 landscape", _html_document(html))

    def test_uses_a3_for_extra_wide_table(self):
        row = "".join(f"<td>Cột {index}</td>" for index in range(14))
        self.assertIn("size:A3 landscape", _html_document(f"<table><tr>{row}</tr></table>"))

    def test_unicode_font_is_available(self):
        font = _unicode_font_path()
        self.assertIsNotNone(font)
        self.assertEqual(font.name, "NotoSans-Regular.ttf")

    def test_html_fallback_keeps_vietnamese_and_auto_landscapes_wide_table(self):
        document = Document()
        document.add_paragraph("Cộng hòa Xã hội Chủ nghĩa Việt Nam")
        table = document.add_table(rows=2, cols=10)
        table.style = "Table Grid"
        for index, cell in enumerate(table.rows[0].cells):
            cell.text = f"Cột {index + 1}"
        for index, cell in enumerate(table.rows[1].cells):
            cell.text = f"Nội dung tiếng Việt {index + 1}"
        word_buffer = io.BytesIO()
        document.save(word_buffer)

        pdf_bytes = _convert_via_html(word_buffer.getvalue())
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        text = "\n".join(page.get_text() for page in pdf)

        self.assertIn("Cộng hòa Xã hội Chủ nghĩa Việt Nam", text)
        self.assertIn("Nội dung tiếng Việt", text)
        self.assertNotIn("\ufffd", text)
        self.assertGreater(pdf[0].rect.width, pdf[0].rect.height)
        pdf.close()

    def test_html_fallback_preserves_page_breaks_and_table_borders(self):
        document = Document()
        layout_tbl = document.add_table(rows=1, cols=2)
        layout_tbl.cell(0, 0).text = "Bên A"
        layout_tbl.cell(0, 1).text = "Bên B"

        document.add_page_break()

        grid_tbl = document.add_table(rows=2, cols=2)
        grid_tbl.style = "Table Grid"
        grid_tbl.cell(0, 0).text = "STT"
        grid_tbl.cell(0, 1).text = "Nội dung trang hai"
        grid_tbl.cell(1, 0).text = "1"
        grid_tbl.cell(1, 1).text = "Hồ sơ công chứng"

        buf = io.BytesIO()
        document.save(buf)

        body_html, _meta = _docx_to_html_enhanced(buf.getvalue())
        self.assertIn("border-top:none", body_html)
        self.assertIn("border-top:1px solid", body_html)

        pdf_bytes = _convert_via_html(buf.getvalue())
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        self.assertEqual(len(pdf), 2)
        self.assertIn("Bên A", pdf[0].get_text())
        self.assertIn("Nội dung trang hai", pdf[1].get_text())
        pdf.close()

    def test_convert_word_bytes_to_pdf_bytes_preserves_multipage_vietnamese_and_landscape(self):
        document = Document()
        sec = document.sections[0]
        sec.orientation = WD_ORIENT.LANDSCAPE
        sec.page_width = Inches(11)
        sec.page_height = Inches(8.5)

        for idx in range(1, 4):
            if idx > 1:
                document.add_page_break()
            p = document.add_paragraph(f"Trang {idx}: Cộng hòa Xã hội Chủ nghĩa Việt Nam")
            for run in p.runs:
                run.font.size = Pt(13)

        buf = io.BytesIO()
        document.save(buf)

        events = []
        pdf_bytes = convert_word_bytes_to_pdf_bytes(
            buf.getvalue(),
            filename="multipage.docx",
            progress_callback=lambda pct, msg, cur, tot: events.append(pct),
        )
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        self.assertEqual(len(pdf), 3)
        self.assertGreater(pdf[0].rect.width, pdf[0].rect.height)
        for idx in range(3):
            page_text = pdf[idx].get_text()
            self.assertIn(f"Trang {idx + 1}:", page_text)
            self.assertNotIn("\ufffd", page_text)
        pdf.close()
        self.assertTrue(any(pct >= 90 for pct in events))

    def test_html_fallback_preserves_hyperlinks_as_clickable_pdf_links(self):
        document = Document()
        p = document.add_paragraph()
        r_id = p.part.relate_to("https://example.com/docs", RT.HYPERLINK, is_external=True)
        hl = OxmlElement("w:hyperlink")
        hl.set(qn("r:id"), r_id)
        run = p.add_run("Click Documentation")
        p._p.remove(run._r)
        hl.append(run._r)
        p._p.append(hl)

        buf = io.BytesIO()
        document.save(buf)

        body_html, _meta = _docx_to_html_enhanced(buf.getvalue())
        self.assertIn('href="https://example.com/docs"', body_html)

        pdf_bytes = _convert_via_html(buf.getvalue())
        pdf = fitz.open(stream=pdf_bytes, filetype="pdf")
        uris = [lnk.get("uri") for lnk in pdf[0].get_links()]
        self.assertIn("https://example.com/docs", uris)
        pdf.close()


if __name__ == "__main__":
    unittest.main()
