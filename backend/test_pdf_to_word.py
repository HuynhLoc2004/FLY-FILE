import io
from pathlib import Path
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

import fitz
from docx import Document
from docx.oxml.ns import qn

from services.pdf_to_word import (
    _analyze_pdf_layout_lock,
    _canonical_word_font,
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

    def test_two_column_with_right_table_stays_separated_and_rejoins_hyphens(self):
        pdf = fitz.open()
        p1 = pdf.new_page(width=595, height=842)
        p1.insert_textbox(
            (48, 42, 547, 115),
            "Development of a 360 Virtual Heritage Sys-\ntem for Museum Tours",
            fontsize=15,
            align=1,
            fontname="tibo",
        )
        p1.insert_textbox(
            (48, 150, 290, 320),
            "1) Room Scanning Video Ingestion: Curators capture a continu-\nous panning video using a standard smartphone camera.",
            fontsize=9.5,
            fontname="tiro",
        )
        # Draw a 4-column IEEE booktabs table inside the right column alongside left prose
        p1.draw_line((305, 150), (547, 150), width=1)
        p1.draw_line((305, 170), (547, 170), width=0.5)
        p1.draw_line((305, 240), (547, 240), width=1)
        xs = [308, 365, 435, 490]
        for x, h in zip(xs, ["Modality", "Input", "Time", "Size"]):
            p1.insert_text((x, 164), h, fontsize=8, fontname="tibo")
        for r_i, row in enumerate([
            ["Local Photo", "17 frames", "42.5 s", "0.78 MB"],
            ["Scan Video", "20 frames", "19.0 s", "0.53 MB"],
            ["Live Scan", "7 views", "4.3 s", "1.73 MB"],
        ]):
            for x, val in zip(xs, row):
                p1.insert_text((x, 188 + r_i * 18), val, fontsize=8, fontname="tiro")

        pdf_bytes = pdf.tobytes()
        pdf.close()

        docx_bytes = convert_pdf_bytes_to_docx_bytes(pdf_bytes)
        doc = Document(io.BytesIO(docx_bytes))

        all_para_text = "\n".join(p.text for p in doc.paragraphs if p.text)
        self.assertIn("System", all_para_text)
        self.assertNotIn("Sys-", all_para_text)
        self.assertIn("continuous", all_para_text)
        self.assertIn("Room Scanning Video Ingestion", all_para_text)

        # Left-column prose must stay out of the 4-column Modality table
        modality_tables = [t for t in doc.tables if any("Modality" in c.text for r in t.rows for c in r.cells)]
        self.assertTrue(modality_tables)
        self.assertEqual(len(modality_tables[0].columns), 4)
        flat_cells = " ".join(c.text for r in modality_tables[0].rows for c in r.cells)
        self.assertNotIn("Room Scanning", flat_cells)

        # Section-break empty paragraphs must carry minimal line spacing instead of 15pt blanks
        sect_paras = [p for p in doc.paragraphs if not p.text.strip() and "sectPr" in p._p.xml]
        for sp in sect_paras:
            self.assertIn('w:line="20"', sp._p.xml)

    def test_pdf_to_word_preserves_clickable_hyperlinks_in_main_and_fallback(self):
        pdf = fitz.open()
        page = pdf.new_page(width=595, height=842)
        page.insert_text((72, 100), "Open Portal", fontsize=12, color=(0, 0, 1))
        page.insert_link({
            "kind": fitz.LINK_URI,
            "from": fitz.Rect(70, 86, 180, 108),
            "uri": "https://example.com/portal",
        })
        pdf_bytes = pdf.tobytes()
        pdf.close()

        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        for converter_bytes in (
            convert_pdf_bytes_to_docx_bytes(pdf_bytes),
            build_docx_from_blocks(parse_pdf_to_blocks(pdf_bytes)),
        ):
            with zipfile.ZipFile(io.BytesIO(converter_bytes)) as zf:
                doc_xml = zf.read("word/document.xml").decode("utf-8")
                rels_xml = zf.read("word/_rels/document.xml.rels").decode("utf-8")
            root = ET.fromstring(doc_xml)
            self.assertEqual(len(root.findall(".//w:r/w:hyperlink", ns)), 0)
            self.assertGreaterEqual(len(root.findall(".//w:p/w:hyperlink", ns)), 1)
            self.assertIn("https://example.com/portal", rels_xml)

    def test_layout_lock_canonicalizes_fonts_and_prevents_justified_tab_splits(self):
        self.assertEqual(_canonical_word_font("ABCDEF+NimbusRomNo9L-Regu")[0], "Times New Roman")
        self.assertEqual(_canonical_word_font("Helvetica-Bold")[0], "Arial")

        pdf = fitz.open()
        page = pdf.new_page(width=595, height=842)
        for line_idx in range(42):
            y = 48 + line_idx * 17
            words = ["Layout", "locking", "keeps", "word", "gaps", "consistent."]
            x = 48.0
            for word in words:
                page.insert_text((x, y), word, fontsize=10, fontname="tiro")
                x += fitz.get_text_length(word, fontname="tiro", fontsize=10) + 6.5

        layout_lock = _analyze_pdf_layout_lock(pdf)
        self.assertGreaterEqual(layout_lock["line_separate_threshold"], 6.5)

        pdf_bytes = pdf.tobytes()
        pdf.close()

        docx_bytes = convert_pdf_bytes_to_docx_bytes(pdf_bytes)
        with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
            doc_xml = zf.read("word/document.xml").decode("utf-8")

        self.assertIn("Times New Roman", doc_xml)
        self.assertEqual(doc_xml.count("<w:tbl>"), 0)
        self.assertEqual(doc_xml.count("<w:tab"), 0)

    def test_two_column_glued_markers_refs_tables_and_urls_stay_clean(self):
        doc = fitz.open()
        p1 = doc.new_page(width=595, height=842)
        p1.insert_textbox(
            fitz.Rect(42, 60, 286, 180),
            "1)Room Scanning Video Ingestion: Curators capture a continu-\nous panning video using a standard smartphone.",
            fontsize=9.5,
            fontname="tiro",
        )
        p1.insert_textbox(
            fitz.Rect(42, 185, 286, 260),
            "achieves 360 loop closure at angle 15 with 188 RANSAC inliers\nand -35.7 px drift.",
            fontsize=9.5,
            fontname="tiro",
        )
        p1.insert_textbox(fitz.Rect(310, 68, 375, 85), "Modality", fontsize=8.5, fontname="helv")
        p1.insert_textbox(fitz.Rect(380, 68, 455, 85), "Input / Frames", fontsize=8.5, fontname="helv")
        p1.insert_textbox(fitz.Rect(460, 68, 550, 85), "Output Size", fontsize=8.5, fontname="helv")
        p1.insert_textbox(fitz.Rect(310, 92, 375, 110), "Local Photo", fontsize=8.5, fontname="tiro")
        p1.insert_textbox(fitz.Rect(380, 92, 455, 110), "17 -> 12 sharp", fontsize=8.5, fontname="tiro")
        p1.insert_textbox(fitz.Rect(460, 92, 550, 125), "2560 x 1280 (0.78\nMB)", fontsize=8.5, fontname="tiro")
        p1.insert_textbox(fitz.Rect(310, 185, 550, 220), "digitizing operations.\nHybrid dual-engine.", fontsize=9.5, fontname="tiro")
        p1.insert_textbox(
            fitz.Rect(42, 300, 286, 365),
            '[8]Khronos Group, OpenGL Specs, 2024.\n[14]MongoDB Inc., "MongoDB," Available at: https://www.mongodb.com/docs/atlas/\noverview/ (accessed 2026).',
            fontsize=8.5,
            fontname="tiro",
        )
        p1.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(140, 325, 280, 345), "uri": "https://www.mongodb.com/docs/atlas/overview/"})
        p1.insert_textbox(fitz.Rect(310, 300, 390, 325), "Evaluation Metric", fontsize=8.5, fontname="helv")
        p1.insert_textbox(fitz.Rect(395, 300, 475, 325), "Local CPU", fontsize=8.5, fontname="helv")
        p1.insert_textbox(fitz.Rect(480, 300, 555, 325), "Cloud AI", fontsize=8.5, fontname="helv")
        p1.insert_textbox(fitz.Rect(310, 328, 390, 365), "Hardware Re-\nsource", fontsize=8.5, fontname="tiro")
        p1.insert_textbox(fitz.Rect(395, 328, 475, 365), "Standard CPU,\n2GB RAM", fontsize=8.5, fontname="tiro")
        p1.insert_textbox(fitz.Rect(480, 328, 555, 365), "NVIDIA A100\nGPU", fontsize=8.5, fontname="tiro")
        pdf_bytes = doc.tobytes()
        doc.close()

        docx_bytes = convert_pdf_bytes_to_docx_bytes(pdf_bytes)
        wdoc = Document(io.BytesIO(docx_bytes))
        para_texts = [p.text for p in wdoc.paragraphs if p.text.strip()]
        joined = "\n".join(para_texts)

        self.assertIn("1) Room Scanning Video Ingestion", joined)
        self.assertIn("continuous panning", joined)
        self.assertIn("[8] Khronos Group", joined)
        self.assertIn("https://www.mongodb.com/docs/atlas/overview/", joined)
        self.assertNotIn("MB)", para_texts)
        self.assertFalse(any("inliers" in t and "digitizing operations" in t for t in para_texts))

        links = [r.target_ref for r in wdoc.part.rels.values() if "hyperlink" in r.reltype]
        self.assertIn("https://www.mongodb.com/docs/atlas/overview/", links)

        self.assertEqual(len(wdoc.tables), 2)
        self.assertEqual(wdoc.tables[0].rows[1].cells[2].text.strip(), "2560 x 1280 (0.78 MB)")
        self.assertEqual(len(wdoc.tables[1].rows), 2)
        self.assertEqual(wdoc.tables[1].rows[0].cells[0].text.strip(), "Evaluation Metric")
        self.assertEqual(wdoc.tables[1].rows[1].cells[0].text.strip(), "Hardware Resource")
        self.assertEqual(wdoc.tables[1].rows[1].cells[1].text.strip(), "Standard CPU, 2GB RAM")
        self.assertEqual(wdoc.tables[1].rows[1].cells[2].text.strip(), "NVIDIA A100 GPU")

    def test_multipage_25_page_document_preserves_columns_and_links(self):
        doc25 = fitz.open()
        for i in range(25):
            pg = doc25.new_page(width=595, height=842)
            pg.insert_textbox(fitz.Rect(42, 45, 553, 85), f"Section {i + 1}: Multi-Page Architecture Evaluation", fontsize=14, fontname="helv")
            pg.insert_textbox(
                fitz.Rect(42, 100, 286, 760),
                f"Page {i + 1} Left Column.\nA.Local Check for column {i + 1}.\n1)First Item with continu-\nous streaming and https://example.org/page-{i + 1} reference.\n"
                + ("Column alignment stays locked across pages. " * 10),
                fontsize=9.5,
                fontname="tiro",
            )
            pg.insert_textbox(
                fitz.Rect(310, 100, 553, 760),
                f'Page {i + 1} Right Column. [14]Author et al., "Study {i + 1}," 2026.\n'
                + ("Metrics remain properly aligned in right column. " * 10),
                fontsize=9.5,
                fontname="tiro",
            )
            pg.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(42, 130, 260, 155), "uri": f"https://example.org/page-{i + 1}"})
        pdf_bytes = doc25.tobytes()
        doc25.close()

        docx_bytes = convert_pdf_bytes_to_docx_bytes(pdf_bytes)
        wdoc = Document(io.BytesIO(docx_bytes))
        joined = "\n".join(p.text for p in wdoc.paragraphs if p.text.strip())
        links = [r.target_ref for r in wdoc.part.rels.values() if "hyperlink" in r.reltype]

        self.assertIn("Section 1:", joined)
        self.assertIn("Section 25:", joined)
        self.assertEqual(len(links), 25)
        self.assertIn("A. Local Check", joined)
        self.assertIn("1) First Item", joined)

    def test_justified_prose_and_mid_line_citations_never_split_into_fake_tables_or_tabs(self):
        pdf = fitz.open()
        pg = pdf.new_page(width=595, height=842)
        # Centered 2-line title with slight x-center jitter (~2.5pt)
        pg.insert_text((70.0, 58.0), "Development of an Integrated Virtual Heritage", fontsize=16, fontname="tibo")
        pg.insert_text((235.0, 79.0), "Digital Museum", fontsize=16, fontname="tibo")

        # Left column: heading + justified body where word gaps are 14pt + mid-line [8]. wrap
        pg.insert_text((110.0, 120.0), "I. INTRODUCTION", fontsize=10, fontname="tibo")
        words = ["severe", "parallax", "displacement", "and", "ghosting", "seams."]
        x = 46.0
        for w in words:
            pg.insert_text((x, 140.0), w, fontsize=9.5, fontname="tiro")
            x += fitz.get_text_length(w, fontname="tiro", fontsize=9.5) + 14.0
        pg.insert_text((46.0, 152.0), "WebGL pipeline with Three.js [7],", fontsize=9.5, fontname="tiro")
        pg.insert_text((46.0, 164.0), "[8]. It renders panoramic scenes.", fontsize=9.5, fontname="tiro")

        # Right column: bibliography items separated after sentence-ending period
        pg.insert_textbox(
            fitz.Rect(312, 120, 552, 260),
            '[12] Node.js Foundation, "Documentation," 2024.\nAvailable: https://nodejs.org.\n[13] PostgreSQL Group, "SQL Engine," 2024.\nAvailable: https://www.postgresql.org/docs/16.',
            fontsize=8.5,
            fontname="tiro",
        )
        pdf_bytes = pdf.tobytes()
        pdf.close()

        docx_bytes = convert_pdf_bytes_to_docx_bytes(pdf_bytes)
        wdoc = Document(io.BytesIO(docx_bytes))
        self.assertEqual(len(wdoc.tables), 0)
        total_tabs = sum(len(p._p.xpath(".//w:tab")) for p in wdoc.paragraphs)
        self.assertEqual(total_tabs, 0)

        para_texts = [p.text.strip() for p in wdoc.paragraphs if p.text.strip()]
        joined = "\n".join(para_texts)
        self.assertIn("I. INTRODUCTION", joined)
        # Heading must stay separate from body paragraph
        self.assertFalse(any("I. INTRODUCTION" in t and "severe" in t for t in para_texts))
        # Wrapped mid-sentence "[8]. It renders..." must stay in same paragraph as "Three.js [7],"
        self.assertTrue(any("Three.js [7]," in t and "[8]. It renders" in t for t in para_texts))
        # Distinct bibliography entries [12] and [13] must be separate paragraphs
        self.assertTrue(any(t.startswith("[12]") and "[13]" not in t for t in para_texts))
        self.assertTrue(any(t.startswith("[13]") for t in para_texts))

    def test_centered_header_emails_accidental_uri_unwrap_and_vmerge_table_fix(self):
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from services.pdf_to_word import _postprocess_pdf2docx_bytes

        pdf = fitz.open()
        pg = pdf.new_page(width=595, height=842)
        pg.insert_textbox(fitz.Rect(50, 42, 545, 95), "Development of an Integrated 360 Virtual Tour\nSystem for the Museum of History", fontsize=15, align=1, fontname="tibo")
        pg.insert_textbox(fitz.Rect(50, 100, 545, 118), "Huynh Tan Loc1, Trinh Vi Thanh1, Tran Thi Minh Khoa1,*", fontsize=10, align=1, fontname="tiro")
        pg.insert_textbox(fitz.Rect(50, 120, 545, 136), "1Faculty of Information Technology, Industrial University", fontsize=9.5, align=1, fontname="tiit")
        pg.insert_textbox(fitz.Rect(100, 138, 495, 152), "22686171.loc@student.iuh.edu.vn, 22689411.thanh@student.iuh.edu.vn,", fontsize=8.5, align=1, fontname="tiit")
        pg.insert_textbox(fitz.Rect(252, 154, 343, 168), "ttmkhoa@iuh.edu.vn", fontsize=8.5, align=1, fontname="tiit")
        pg.insert_textbox(fitz.Rect(46, 185, 286, 360), "Abstract-- WebGL system for preservation.", fontsize=9.5, fontname="tiro")
        pg.insert_textbox(fitz.Rect(310, 185, 550, 360), "preservation. Commercial platforms rely on plugins.", fontsize=9.5, fontname="tiro")
        pg.insert_textbox(fitz.Rect(46, 380, 286, 460), '[14] MongoDB Inc., "MongoDB 7.0 Manual: Document-Oriented Distribut-\ned NoSQL Database Architecture," 2024. Available:\nhttps://www.mongodb.com/docs/v7.0.', fontsize=8.5, fontname="tiro")
        pg.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(46, 392, 286, 422), "uri": "https://www.mongodb.com/docs/v7.0"})

        wdoc = Document(io.BytesIO(convert_pdf_bytes_to_docx_bytes(pdf.tobytes())))
        pdf.close()
        header_paras = [p for p in wdoc.paragraphs if any(k in p.text for k in ("Development", "Huynh Tan Loc", "Faculty", "22686171", "ttmkhoa"))]
        self.assertEqual(len(header_paras), 5)
        for hp in header_paras:
            self.assertEqual(hp.alignment, WD_ALIGN_PARAGRAPH.CENTER)

        ref14 = next(p for p in wdoc.paragraphs if "[14]" in p.text)
        hl_texts = ["".join(t.text or "" for t in h.xpath(".//w:t")).strip() for h in ref14._p if h.tag == qn("w:hyperlink")]
        self.assertEqual(hl_texts, ["https://www.mongodb.com/docs/v7.0."])

        # Also validate w:vMerge subrow collapse + header gridCol rebalancing in _postprocess_pdf2docx_bytes
        tdoc = Document()
        tbl = tdoc.add_table(rows=2, cols=6)
        for gc, w in zip(tbl._tbl.tblGrid.findall(qn("w:gridCol")), [1300, 900, 750, 620, 700, 730]):
            gc.set(qn("w:w"), str(w))
        for j, h in enumerate(["Scenario", "Samples", "Avg (ms)", "Min/Max", "Throughput", "Error (%)"]):
            tbl.rows[0].cells[j].paragraphs[0].add_run(h).bold = True
        tbl2 = tdoc.add_table(rows=3, cols=3)
        for j, h in enumerate(["Evaluation Metric", "Local CPU", "Cloud AI"]):
            tbl2.rows[0].cells[j].paragraphs[0].add_run(h).bold = True
        tbl2.rows[1].cells[0].paragraphs[0].add_run("Hardware Re-")
        tbl2.rows[1].cells[1].paragraphs[0].add_run("Standard CPU,")
        tbl2.rows[1].cells[2].paragraphs[0].add_run("NVIDIA A100 GPU")
        tbl2.rows[2].cells[0].paragraphs[0].add_run("source")
        tbl2.rows[2].cells[1].paragraphs[0].add_run("2GB RAM")
        tbl2.rows[1].cells[2].merge(tbl2.rows[2].cells[2])

        buf = io.BytesIO()
        tdoc.save(buf)
        post_doc = Document(io.BytesIO(_postprocess_pdf2docx_bytes(buf.getvalue())))
        rebalanced = [int(gc.get(qn("w:w"))) for gc in post_doc.tables[0]._tbl.tblGrid.findall(qn("w:gridCol"))]
        self.assertGreater(rebalanced[3], 620)
        self.assertGreater(rebalanced[4], 700)
        self.assertEqual(len(post_doc.tables[1].rows), 2)
        self.assertEqual(post_doc.tables[1].rows[1].cells[0].text.strip(), "Hardware Resource")
        self.assertEqual(post_doc.tables[1].rows[1].cells[1].text.strip(), "Standard CPU, 2GB RAM")
        self.assertEqual(post_doc.tables[1].rows[1].cells[2].text.strip(), "NVIDIA A100 GPU")

    def test_row_anchor_booktabs_tables_centered_title_uniform_refs_and_30_page_scale(self):
        from docx.enum.text import WD_ALIGN_PARAGRAPH

        pdf = fitz.open()
        pg = pdf.new_page(width=595, height=842)

        # Full-width Line-1 centered title + shorter centered Line-2
        pg.insert_textbox(
            fitz.Rect(46, 36, 549, 88),
            "Development of an Integrated 360 Virtual Tour and 3D Digital Heritage\nSystem for the Ho Chi Minh City Museum of History",
            fontsize=13.5,
            align=1,
            fontname="tibo",
        )
        pg.insert_textbox(
            fitz.Rect(46, 92, 549, 112),
            "Huynh Tan Loc1, Trinh Vi Thanh1, Tran Thi Minh Khoa1,*",
            fontsize=10,
            align=1,
            fontname="tiro",
        )
        pg.insert_textbox(
            fitz.Rect(46, 114, 549, 132),
            "1Faculty of Information Technology, Industrial University of Ho Chi Minh City",
            fontsize=9,
            align=1,
            fontname="tiit",
        )

        # Left column: TABLE II (6 staggered data rows + header)
        t2_cols = [(42, 118), (120, 202), (204, 286)]
        pg.draw_line((42, 178), (286, 178), width=0.8)
        for (x0, x1), h in zip(t2_cols, ["Evaluation Metric", "Local CPU", "Cloud AI"]):
            pg.insert_textbox(fitz.Rect(x0, 180, x1, 208), h, fontsize=8, align=1, fontname="tibo")
        pg.draw_line((42, 209), (286, 209), width=0.5)
        t2_rows = [
            (212, 238, ["Generation Time", "~6 - 10 mins (CPU)", "~45 - 60 sec (4-view)"]),
            (242, 270, ["Hardware Re-\nsource", "Standard CPU,\n2GB RAM", "NVIDIA A100 GPU"]),
            (274, 298, ["API & Server Cost", "Zero Cost", "Cloud GPU quota"]),
            (302, 330, ["Geometric Com-\nplexity", "Flat / low-relief", "Full statues"]),
            (334, 362, ["Texture & Output\nSize", "4096px (~1.5 MB)", "PBR maps"]),
            (366, 390, ["Offline Capability", "100% Offline", "Requires Internet"]),
        ]
        for y0, y1, vals in t2_rows:
            for (x0, x1), v in zip(t2_cols, vals):
                pg.insert_textbox(fitz.Rect(x0, y0, x1, y1), v, fontsize=8, align=0, fontname="tiro")
        pg.draw_line((42, 392), (286, 392), width=0.8)

        # Left column below TABLE II: mixed 2-line and 3-line hanging-indent references
        ref_y = 430.0
        ref_entries = [
            ("[6]", ["Author A, Author B, \"Three-Line Digital Heritage", "Photogrammetry Reconstruction Benchmark for", "Vietnamese Cultural Museums,\" IEEE Access, 2024."]),
            ("[7]", ["Author C, \"Two-Line WebGL Panorama Viewer", "Framework for Interactive Tours,\" ACM, 2024."]),
            ("[8]", ["Author D, Author E, \"Three-Line Load Testing and", "Rate Limiting Resilience Evaluation for High", "Traffic Heritage Portals,\" Springer, 2025."]),
            ("[10]", ["Author F, \"Two-Line Distributed NoSQL Metadata", "Indexing Architecture,\" O'Reilly Media, 2025."]),
        ]
        for tag, lines in ref_entries:
            pg.insert_text((42.0, ref_y), f"{tag} {lines[0]}", fontsize=8.5, fontname="tiro")
            for sub in lines[1:]:
                ref_y += 10.5
                pg.insert_text((58.0, ref_y), sub, fontsize=8.5, fontname="tiro")
            ref_y += 14.0

        # Right column: TABLE I (4 cols with MB) and 12-view wraps)
        t1_cols = [(308, 362), (364, 434), (436, 482), (484, 553)]
        pg.draw_line((308, 178), (553, 178), width=0.8)
        for (x0, x1), h in zip(t1_cols, ["Modality", "Input / Frames", "VPS Time", "Output Size"]):
            pg.insert_textbox(fitz.Rect(x0, 180, x1, 208), h, fontsize=8, align=1, fontname="tibo")
        pg.draw_line((308, 209), (553, 209), width=0.5)
        t1_rows = [
            (212, 240, ["Local Photo", "17 -> 12 sharp", "42.49 s", "2560 x 1280 (0.78\nMB)"]),
            (244, 272, ["Scan Video", "20 -> 19 frames", "19.00 s", "2560 x 1280 (0.53\nMB)"]),
            (276, 306, ["Live Scan", "7 (8-view) / 11 (12-\nview)", "4.32 s / 6.42 s", "2560 x 1280 (0.49\nMB)"]),
            (310, 338, ["Webcam", "16 views (loop)", "40.09 s", "2560 x 1280 (0.53\nMB)"]),
        ]
        for y0, y1, vals in t1_rows:
            for (x0, x1), v in zip(t1_cols, vals):
                pg.insert_textbox(fitz.Rect(x0, y0, x1, y1), v, fontsize=8, align=1, fontname="tiro")
        pg.draw_line((308, 340), (553, 340), width=0.8)

        # Right column: TABLE III (6 cols JMETER with multi-line Scenario and 30.15% (429))
        t3_cols = [(308, 376), (377, 411), (412, 441), (442, 478), (479, 518), (519, 553)]
        pg.draw_line((308, 396), (553, 396), width=0.8)
        for (x0, x1), h in zip(t3_cols, ["Scenario", "Samples", "Avg\n(ms)", "Min/Max", "Through-\nput", "Error\n(%)"]):
            pg.insert_textbox(fitz.Rect(x0, 398, x1, 428), h, fontsize=7.5, align=1, fontname="tibo")
        pg.draw_line((308, 429), (553, 429), width=0.5)
        t3_rows = [
            (432, 470, ["50 users / 25\ns (5\nloops)", "500", "26", "8 / 382", "20.2 req/s", "0.00%"]),
            (474, 512, ["1,000 users /\n120 s\n(1 loop)", "2,000", "54", "8 / 365", "16.7 req/s", "0.00%"]),
            (516, 554, ["1,000 users /\n30 s\n(1-IP burst)", "2,000", "87", "4 / 2,293", "66.9 req/s", "30.15%\n(429)"]),
        ]
        for y0, y1, vals in t3_rows:
            for (x0, x1), v in zip(t3_cols, vals):
                pg.insert_textbox(fitz.Rect(x0, y0, x1, y1), v, fontsize=7.5, align=1, fontname="tiro")
        pg.draw_line((308, 556), (553, 556), width=0.8)

        wdoc = Document(io.BytesIO(convert_pdf_bytes_to_docx_bytes(pdf.tobytes())))
        pdf.close()

        # 1. Full-width Line-1 title must be centered
        title_p = next(p for p in wdoc.paragraphs if "Development of an Integrated" in p.text)
        self.assertEqual(title_p.alignment, WD_ALIGN_PARAGRAPH.CENTER)

        # 2. All 3 tables intact with uniform font sizes (no 12pt unstyled run explosion)
        self.assertEqual(len(wdoc.tables), 3)
        by_cols = {len(t.columns): t for t in wdoc.tables}
        self.assertEqual(set(by_cols.keys()), {3, 4, 6})

        tbl1 = by_cols[4]
        self.assertEqual(len(tbl1.rows), 5)
        t1_all = "\n".join(c.text.strip() for r in tbl1.rows for c in r.cells)
        self.assertIn("2560 x 1280 (0.78 MB)", t1_all)
        self.assertIn("12-view", t1_all)
        self.assertNotIn("MB) 2560", t1_all)
        t1_sizes = {round(r.font.size.pt, 1) for row in tbl1.rows for c in row.cells for p in c.paragraphs for r in p.runs if r.text.strip() and r.font.size}
        self.assertEqual(t1_sizes, {8.0})

        tbl2 = by_cols[3]
        self.assertEqual(len(tbl2.rows), 7)
        row_map = {r.cells[0].text.strip(): r.cells[2].text.strip() for r in tbl2.rows[1:]}
        self.assertEqual(row_map.get("Hardware Resource"), "NVIDIA A100 GPU")
        self.assertEqual(row_map.get("API & Server Cost"), "Cloud GPU quota")
        self.assertEqual(row_map.get("Geometric Complexity"), "Full statues")
        self.assertEqual(row_map.get("Offline Capability"), "Requires Internet")
        t2_sizes = {round(r.font.size.pt, 1) for row in tbl2.rows for c in row.cells for p in c.paragraphs for r in p.runs if r.text.strip() and r.font.size}
        self.assertEqual(t2_sizes, {8.0})

        tbl3 = by_cols[6]
        self.assertEqual(len(tbl3.rows), 4)
        self.assertIn("1,000 users", tbl3.rows[2].cells[0].text)
        self.assertIn("(1 loop)", tbl3.rows[2].cells[0].text)
        self.assertIn("30.15%", tbl3.rows[3].cells[5].text)
        self.assertIn("(429)", tbl3.rows[3].cells[5].text)
        t3_sizes = {round(r.font.size.pt, 1) for row in tbl3.rows for c in row.cells for p in c.paragraphs for r in p.runs if r.text.strip() and r.font.size}
        self.assertEqual(t3_sizes, {7.5})

        # 3. 2-line and 3-line bibliography items share identical hanging indent
        ref_paras = [p for p in wdoc.paragraphs if any(p.text.strip().startswith(tag) for tag in ("[6]", "[7]", "[8]", "[10]"))]
        self.assertEqual(len(ref_paras), 4)
        indents = {
            (
                round(p.paragraph_format.left_indent.pt, 1) if p.paragraph_format.left_indent else 0.0,
                round(p.paragraph_format.first_line_indent.pt, 1) if p.paragraph_format.first_line_indent else 0.0,
            )
            for p in ref_paras
        }
        self.assertEqual(len(indents), 1)
        li, fi = next(iter(indents))
        self.assertGreater(li, 8.0)
        self.assertLess(fi, -8.0)

        # 4. 30-page scalability: mixed 2-column + booktabs table + hyperlink on every page
        doc30 = fitz.open()
        for idx in range(30):
            p30 = doc30.new_page(width=595, height=842)
            p30.insert_textbox(fitz.Rect(42, 40, 553, 72), f"Chapter {idx + 1}: Multi-Page Scale Evaluation", fontsize=13, align=1, fontname="tibo")
            p30.insert_textbox(
                fitz.Rect(42, 92, 286, 260),
                f"Page {idx + 1} analysis text with link https://example.org/p/{idx + 1} preserved across columns.",
                fontsize=9.5,
                fontname="tiro",
            )
            p30.insert_link({"kind": fitz.LINK_URI, "from": fitz.Rect(42, 92, 260, 128), "uri": f"https://example.org/p/{idx + 1}"})
            cols30 = [(308, 390), (392, 472), (474, 553)]
            p30.draw_line((308, 92), (553, 92), width=0.8)
            for (x0, x1), h in zip(cols30, ["Metric", "Local CPU", "Cloud GPU"]):
                p30.insert_textbox(fitz.Rect(x0, 94, x1, 118), h, fontsize=8, align=1, fontname="tibo")
            p30.draw_line((308, 120), (553, 120), width=0.5)
            for y0, y1, vals in [
                (122, 150, ["Hardware Re-\nsource", "Standard CPU,\n2GB RAM", "NVIDIA A100"]),
                (154, 182, ["Output Size", "2560 x 1280 (0.53\nMB)", "PBR maps"]),
            ]:
                for (x0, x1), v in zip(cols30, vals):
                    p30.insert_textbox(fitz.Rect(x0, y0, x1, y1), v, fontsize=8, align=0, fontname="tiro")
            p30.draw_line((308, 184), (553, 184), width=0.8)
        pdf30_bytes = doc30.tobytes()
        doc30.close()

        wdoc30 = Document(io.BytesIO(convert_pdf_bytes_to_docx_bytes(pdf30_bytes)))
        links30 = [r.target_ref for r in wdoc30.part.rels.values() if "hyperlink" in r.reltype]
        self.assertEqual(len(wdoc30.tables), 30)
        self.assertEqual(len(links30), 30)
        self.assertTrue(all(len(t.rows) == 3 for t in wdoc30.tables))


if __name__ == "__main__":
    unittest.main()
