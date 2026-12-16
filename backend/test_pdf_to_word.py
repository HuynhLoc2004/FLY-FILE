import io
from pathlib import Path
import unittest
from unittest.mock import patch

import fitz
from docx import Document
from docx.oxml.ns import qn

from services.pdf_to_word import (
    _clean_text,
    _sort_blocks_reading_order,
    _span_text_with_spacing,
    build_docx_from_blocks,
    convert_pdf_bytes_to_docx_bytes,
    parse_pdf_to_blocks,
)

FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "NotoSans-Regular.ttf"


def _make_pdf(draw_page):
    document = fitz.open()
    page = document.new_page()
    draw_page(page)
    result = document.tobytes()
    document.close()
    return result


def _make_multipage_vietnamese_pdf(page_count: int = 5) -> bytes:
    document = fitz.open()
    for idx in range(1, page_count + 1):
        page = document.new_page(width=595, height=842)
        page.insert_font(fontname="noto", fontfile=str(FONT_PATH))
        page.insert_text(
            (50, 55),
            f"Trang {idx}: Cộng hòa Xã hội Chủ nghĩa Việt Nam",
            fontname="noto",
            fontsize=14,
        )
        page.insert_textbox(
            fitz.Rect(50, 90, 545, 220),
            f"Nội dung trang {idx} phải giữ nguyên vị trí trang, không dồn trang và giữ cỡ chữ.",
            fontname="noto",
            fontsize=11.5,
        )
        # Bordered 2x2 table on every page
        for r in range(3):
            page.draw_line((50, 250 + r * 28), (450, 250 + r * 28))
        for c in range(3):
            page.draw_line((50 + c * 200, 250), (50 + c * 200, 306))
        page.insert_text((58, 268), f"Cột A{idx}", fontname="noto", fontsize=10)
        page.insert_text((258, 268), f"Cột B{idx}", fontname="noto", fontsize=10)
        page.insert_text((58, 296), f"Giá trị {idx}", fontname="noto", fontsize=10)
        page.insert_text((258, 296), f"Ghi chú {idx}", fontname="noto", fontsize=10)
    data = document.tobytes()
    document.close()
    return data


def _block_text(parsed):
    values = []
    for page in parsed["pages"]:
        for block in page["blocks"]:
            if block["type"] == "paragraph":
                for line in block["lines"]:
                    values.append("".join(run["text"] for run in line["runs"]))
            elif block["type"] == "table":
                values.extend(value for row in block["cells"] for value in row)
            elif block["type"] == "row_pair":
                for side in ("left", "right"):
                    for line in block[side].get("lines", []):
                        values.append("".join(run["text"] for run in line["runs"]))
    return "\n".join(values)


class PdfToWordContentTests(unittest.TestCase):
    def test_normalizes_vietnamese_combining_marks_and_removes_invalid_xml(self):
        self.assertEqual(_clean_text("Vie\u0302\u0323t Nam\x00"), "Việt Nam")

    def test_restores_visual_space_between_separate_spans(self):
        spans = [
            {"text": "Nguyễn", "bbox": (10, 10, 45, 22), "size": 11, "flags": 0, "color": 0},
            {"text": "Văn", "bbox": (49, 10, 68, 22), "size": 11, "flags": 16, "color": 0},
        ]
        runs = _span_text_with_spacing(spans)
        self.assertEqual("".join(run["text"] for run in runs), "Nguyễn Văn")
        self.assertTrue(runs[1]["bold"])

    def test_short_native_text_on_a_drawn_form_is_not_replaced_by_ocr(self):
        def draw(page):
            page.draw_rect(fitz.Rect(40, 40, 300, 100))
            page.insert_text((55, 72), "VALID TEXT")

        pdf = _make_pdf(draw)
        with patch("services.pdf_to_word._try_tesseract_ocr") as tesseract, patch(
            "services.pdf_to_word._try_rapid_ocr"
        ) as rapid:
            parsed = parse_pdf_to_blocks(pdf)

        self.assertIn("VALID TEXT", _block_text(parsed))
        tesseract.assert_not_called()
        rapid.assert_not_called()

    def test_builder_keeps_all_paragraphs_separate_and_content_editable(self):
        blocks = {
            "pages": [{
                "page_num": 1,
                "blocks": [
                    {"type": "paragraph", "bbox": [50, 20, 200, 35], "align": "center",
                     "font_size": 12, "lines": [{"runs": [{"text": "Dòng thứ nhất", "size": 12}]}]},
                    {"type": "paragraph", "bbox": [50, 38, 200, 53], "align": "center",
                     "font_size": 12, "lines": [{"runs": [{"text": "Dòng thứ hai", "size": 12}]}]},
                ],
            }],
        }
        output = build_docx_from_blocks(blocks)
        document = Document(io.BytesIO(output))
        text_paragraphs = [p.text for p in document.paragraphs if p.text]
        self.assertEqual(text_paragraphs, ["Dòng thứ nhất", "Dòng thứ hai"])

    def test_two_column_academic_paper_preserves_full_width_header_and_two_column_body(self):
        pw = 612.0
        ph = 792.0
        blocks = [
            {"type": "paragraph", "bbox": [58.0, 53.0, 554.0, 70.0], "lines": [{"runs": [{"text": "Title Line 1"}]}]},
            {"type": "paragraph", "bbox": [126.0, 73.0, 486.0, 91.0], "lines": [{"runs": [{"text": "Title Line 2"}]}]},
            {"type": "paragraph", "bbox": [127.0, 101.0, 485.0, 138.0], "lines": [{"runs": [{"text": "Authors & Affiliation"}]}]},
            {"type": "paragraph", "bbox": [47.0, 150.0, 301.0, 400.0], "lines": [{"runs": [{"text": "Abstract paragraph"}]}]},
            {"type": "paragraph", "bbox": [313.0, 150.0, 567.0, 400.0], "lines": [{"runs": [{"text": "Right column paragraph"}]}]},
            {"type": "image", "bbox": [317.0, 540.0, 560.0, 667.0], "ext": "png", "image": b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"},
        ]
        sorted_blocks = _sort_blocks_reading_order(blocks, pw, ph)

        self.assertEqual(sorted_blocks[0]["column"], "full")
        self.assertEqual(sorted_blocks[1]["column"], "full")
        self.assertEqual(sorted_blocks[2]["column"], "full")
        self.assertEqual(sorted_blocks[3]["column"], 0)
        self.assertEqual(sorted_blocks[4]["column"], 1)
        self.assertEqual(sorted_blocks[5]["column"], 1)

        docx_data = build_docx_from_blocks({"pages": [{"page_num": 1, "blocks": sorted_blocks}]})
        doc = Document(io.BytesIO(docx_data))
        self.assertEqual(len(doc.sections), 2)
        cols_el = doc.sections[1]._sectPr.find(qn("w:cols"))
        self.assertIsNotNone(cols_el)
        self.assertEqual(cols_el.get(qn("w:num")), "2")

    def test_multipage_pdf_preserves_all_pages_tables_and_reports_progress(self):
        pdf_bytes = _make_multipage_vietnamese_pdf(5)
        events = []

        def _cb(pct, msg, cur, tot):
            events.append((pct, msg, cur, tot))

        docx_bytes = convert_pdf_bytes_to_docx_bytes(pdf_bytes, progress_callback=_cb)
        doc = Document(io.BytesIO(docx_bytes))

        full_text = "\n".join(
            [p.text for p in doc.paragraphs if p.text]
            + [cell.text for tbl in doc.tables for row in tbl.rows for cell in row.cells]
        )
        for idx in range(1, 6):
            self.assertIn(f"Trang {idx}: Cộng hòa Xã hội Chủ nghĩa Việt Nam", full_text)
            self.assertIn(f"Nội dung trang {idx}", full_text)
            self.assertIn(f"Giá trị {idx}", full_text)

        self.assertGreaterEqual(len(doc.tables), 5)
        self.assertTrue(any(pct >= 90 for pct, *_ in events))
        self.assertTrue(any(cur == 5 and tot == 5 for _, _, cur, tot in events))

    def test_fallback_builder_preserves_page_breaks_even_when_one_page_has_two_columns(self):
        blocks = {
            "pages": [
                {
                    "page_num": 1, "width": 595, "height": 842,
                    "blocks": [{"type": "paragraph", "column": "full", "bbox": [50, 50, 400, 70],
                                "font_size": 14, "lines": [{"runs": [{"text": "Trang một", "size": 14}]}]}],
                },
                {
                    "page_num": 2, "width": 595, "height": 842,
                    "blocks": [
                        {"type": "paragraph", "column": 0, "bbox": [45, 80, 280, 350],
                         "font_size": 11.5, "lines": [{"runs": [{"text": "Cột trái trang hai", "size": 11.5}]}]},
                        {"type": "paragraph", "column": 1, "bbox": [310, 80, 545, 350],
                         "font_size": 11.5, "lines": [{"runs": [{"text": "Cột phải trang hai", "size": 11.5}]}]},
                    ],
                },
                {
                    "page_num": 3, "width": 595, "height": 842,
                    "blocks": [{"type": "paragraph", "column": "full", "bbox": [50, 50, 400, 70],
                                "font_size": 12, "lines": [{"runs": [{"text": "Trang ba", "size": 12}]}]}],
                },
            ]
        }
        docx_bytes = build_docx_from_blocks(blocks)
        doc = Document(io.BytesIO(docx_bytes))
        # Sections transition 1-col (page 1) -> 2-col NEW_PAGE (page 2) -> 1-col NEW_PAGE (page 3)
        self.assertEqual(len(doc.sections), 3)
        sizes = [run.font.size.pt for p in doc.paragraphs for run in p.runs if run.font.size]
        self.assertIn(14.0, sizes)
        self.assertIn(11.5, sizes)

    def test_side_by_side_header_pair_stays_horizontal_row_not_two_column_split(self):
        blocks = [
            {"type": "paragraph", "bbox": [50.0, 40.0, 230.0, 70.0], "align": "center",
             "font_size": 10.5, "lines": [{"runs": [{"text": "CÔNG TY ABC", "size": 10.5}]}]},
            {"type": "paragraph", "bbox": [330.0, 40.0, 545.0, 70.0], "align": "center",
             "font_size": 10.5, "lines": [{"runs": [{"text": "CỘNG HÒA XHCN VIỆT NAM", "size": 10.5}]}]},
            {"type": "paragraph", "bbox": [50.0, 120.0, 545.0, 180.0], "align": "left",
             "font_size": 12.0, "lines": [{"runs": [{"text": "Nội dung chính nằm toàn trang.", "size": 12.0}]}]},
        ]
        sorted_blocks = _sort_blocks_reading_order(blocks, 595.0, 842.0)
        self.assertEqual(sorted_blocks[0]["type"], "row_pair")
        docx_bytes = build_docx_from_blocks({"pages": [{"page_num": 1, "blocks": sorted_blocks}]})
        doc = Document(io.BytesIO(docx_bytes))
        self.assertEqual(len(doc.sections), 1)
        self.assertEqual(len(doc.tables), 1)
        self.assertIn("CÔNG TY ABC", doc.tables[0].cell(0, 0).text)
        self.assertIn("CỘNG HÒA XHCN VIỆT NAM", doc.tables[0].cell(0, 1).text)

    def test_scanned_pdf_uses_offline_ocr_and_keeps_multipage_breaks(self):
        # Create 2 image-only pages (rasterized pages with no text layer)
        src = fitz.open()
        for idx in (1, 2):
            p = src.new_page(width=400, height=600)
            p.insert_text((50, 100), f"Scan {idx}")
            pix = p.get_pixmap()
            img_page = src.new_page(width=400, height=600)
            img_page.insert_image(img_page.rect, stream=pix.tobytes("png"))
        # Keep only the 2 image-only pages
        scan_doc = fitz.open()
        scan_doc.insert_pdf(src, from_page=1, to_page=1)
        scan_doc.insert_pdf(src, from_page=3, to_page=3)
        scan_bytes = scan_doc.tobytes()
        src.close()
        scan_doc.close()

        ocr_calls = 0

        def fake_tess(_pix, _zoom):
            nonlocal ocr_calls
            ocr_calls += 1
            return [(40.0, 50.0, 320.0, 68.0, f"Văn bản scan trang {ocr_calls}")]

        with patch("services.pdf_to_word._try_tesseract_ocr", side_effect=fake_tess):
            docx_bytes = convert_pdf_bytes_to_docx_bytes(scan_bytes)

        doc = Document(io.BytesIO(docx_bytes))
        joined = "\n".join(p.text for p in doc.paragraphs if p.text)
        self.assertIn("Văn bản scan trang 1", joined)
        self.assertIn("Văn bản scan trang 2", joined)
        self.assertEqual(ocr_calls, 2)


if __name__ == "__main__":
    unittest.main()
