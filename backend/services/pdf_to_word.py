"""
PDF → Word (DOCX) Converter.
- Hỗ trợ tài liệu nhiều trang tổng quát bằng pdf2docx (giữ cột, bảng, lề, header/footer, ảnh)
  kèm báo cáo tiến độ từng trang cho SSE queue.
- Tự động nhận diện trang scan để chạy OCR offline (Tesseract vie+eng → RapidOCR fallback),
  không phụ thuộc AI API bên ngoài.
- Bộ fallback nội bộ tôn trọng ngắt trang, cỡ chữ thực, bảng biểu và bố cục trái/phải.
"""

from __future__ import annotations

import copy
import gc
import io
import logging
import os
import re
import threading
from typing import Callable
import unicodedata

import fitz  # PyMuPDF
from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_ROW_HEIGHT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

logger = logging.getLogger(__name__)
GLOBAL_OCR_ENGINE = None
TESSERACT_AVAILABLE = None  # None = unchecked, True/False after first check

ProgressCallback = Callable[[int, str, int | None, int | None], None]

_INVALID_XML_CHARS = re.compile(
    "[\x00-\x08\x0B\x0C\x0E-\x1F\uFFFE\uFFFF]"
)


def _emit_progress(
    callback: ProgressCallback | None,
    progress: int,
    message: str,
    current_page: int | None = None,
    total_pages: int | None = None,
) -> None:
    if callback is None:
        return
    try:
        callback(progress, message, current_page, total_pages)
    except Exception:
        logger.debug("Progress callback failed", exc_info=True)


def _clean_text(value: object) -> str:
    """Return Unicode text that is safe to put in JSON and DOCX XML."""
    text = "" if value is None else str(value)
    # Some Vietnamese PDFs store tone marks as combining characters. Word can
    # render those inconsistently, so compose them before creating the DOCX.
    text = unicodedata.normalize("NFC", text)
    return _INVALID_XML_CHARS.sub("", text)


def _extract_page_uri_links(page) -> list[tuple[fitz.Rect, str]]:
    """Collect clickable external URI link bounding boxes from a PDF page."""
    links: list[tuple[fitz.Rect, str]] = []
    try:
        raw_links = page.get_links() or []
    except Exception:
        return links
    for link in raw_links:
        if link.get("kind") != fitz.LINK_URI:
            continue
        uri = str(link.get("uri") or "").strip()
        rect_raw = link.get("from")
        if not uri or not rect_raw:
            continue
        try:
            rect = fitz.Rect(rect_raw)
            if not rect.is_empty:
                links.append((rect, uri))
        except Exception:
            continue
    return links


def _match_span_uri(span_bbox: tuple | list | None, uri_links: list[tuple[fitz.Rect, str]]) -> str | None:
    if not span_bbox or not uri_links:
        return None
    s_rect = fitz.Rect(span_bbox)
    if s_rect.is_empty:
        return None
    s_area = max(s_rect.get_area(), 1.0)
    cx = (s_rect.x0 + s_rect.x1) / 2.0
    cy = (s_rect.y0 + s_rect.y1) / 2.0
    best_uri = None
    best_overlap = 0.0
    for l_rect, uri in uri_links:
        inter = s_rect & l_rect
        overlap_ratio = inter.get_area() / s_area if not inter.is_empty else 0.0
        center_inside = l_rect.x0 - 1.5 <= cx <= l_rect.x1 + 1.5 and l_rect.y0 - 1.5 <= cy <= l_rect.y1 + 1.5
        if (overlap_ratio >= 0.35 or center_inside) and overlap_ratio >= best_overlap:
            best_overlap = max(overlap_ratio, 0.35 if center_inside else 0.0)
            best_uri = uri
    return best_uri


def _span_text_with_spacing(
    spans: list[dict],
    uri_links: list[tuple[fitz.Rect, str]] | None = None,
) -> list[dict]:
    """Copy PDF spans while restoring spaces omitted at span boundaries."""
    result: list[dict] = []
    previous_span = None

    for span in spans:
        text = _clean_text(span.get("text", ""))
        if not text:
            continue

        if result and previous_span is not None:
            previous_text = result[-1]["text"]
            previous_bbox = previous_span.get("bbox") or (0, 0, 0, 0)
            current_bbox = span.get("bbox") or (0, 0, 0, 0)
            gap = float(current_bbox[0]) - float(previous_bbox[2])
            font_size = min(
                float(previous_span.get("size") or 11),
                float(span.get("size") or 11),
            )
            needs_space = (
                previous_text
                and not previous_text[-1].isspace()
                and not text[0].isspace()
                and gap > max(0.8, font_size * 0.12)
                and previous_text[-1] not in "([{/\u2018\u201c"
                and text[0] not in ".,;:!?%)]}/\u2019\u201d"
            )
            if needs_space:
                result[-1]["text"] += " "

        raw_color = span.get("color", 0)
        uri = _match_span_uri(span.get("bbox"), uri_links or [])
        result.append({
            "text": text,
            "bold": bool(span.get("flags", 0) & 16),
            "italic": bool(span.get("flags", 0) & 2),
            "size": round(float(span.get("size") or 11), 1),
            "color": None if raw_color == 0 else f"#{raw_color:06X}",
            "uri": uri,
        })
        previous_span = span

    return result


# ── OCR helpers (100% offline, no external AI API) ───────────────────────────

def _try_tesseract_ocr(pix_bytes: bytes, zoom: float) -> list:
    """Run Tesseract (vie+eng) and return (x0, y0, x1, y1, text) boxes in PDF points."""
    global TESSERACT_AVAILABLE
    if TESSERACT_AVAILABLE is False:
        return []
    try:
        import pytesseract
        from PIL import Image

        windows_tesseract = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        if os.path.exists(windows_tesseract):
            pytesseract.pytesseract.tesseract_cmd = windows_tesseract
        img = Image.open(io.BytesIO(pix_bytes))

        data = None
        for psm in ("3", "6"):
            candidate = pytesseract.image_to_data(
                img,
                lang="vie+eng",
                output_type=pytesseract.Output.DICT,
                config=f"--psm {psm}",
            )
            if any((t or "").strip() for t in candidate.get("text", [])):
                data = candidate
                break

        TESSERACT_AVAILABLE = True
        if not data:
            return []

        lines: dict = {}
        n = len(data["text"])
        for i in range(n):
            txt = (data["text"][i] or "").strip()
            try:
                conf = int(float(data["conf"][i]))
            except (TypeError, ValueError):
                conf = -1
            if not txt or conf < 30:
                continue
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            x, y, w, h = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
            lines.setdefault(key, {"words": [], "x0": x, "y0": y, "x1": x + w, "y1": y + h})
            entry = lines[key]
            entry["words"].append(txt)
            entry["x0"] = min(entry["x0"], x)
            entry["y0"] = min(entry["y0"], y)
            entry["x1"] = max(entry["x1"], x + w)
            entry["y1"] = max(entry["y1"], y + h)

        results = []
        for key in sorted(lines.keys()):
            e = lines[key]
            text = _clean_text(" ".join(e["words"]))
            if not text:
                continue
            results.append((
                e["x0"] / zoom, e["y0"] / zoom,
                e["x1"] / zoom, e["y1"] / zoom,
                text,
            ))
        return results
    except Exception:
        TESSERACT_AVAILABLE = False
        return []


def _try_rapid_ocr(pix_bytes: bytes, zoom: float) -> list:
    """Run RapidOCR without allowing an OCR failure to abort the document."""
    global GLOBAL_OCR_ENGINE
    try:
        if GLOBAL_OCR_ENGINE is None:
            from rapidocr_onnxruntime import RapidOCR
            GLOBAL_OCR_ENGINE = RapidOCR()

        ocr_result, _ = GLOBAL_OCR_ENGINE(pix_bytes)
        raw_boxes = []
        for box, text, _score in ocr_result or []:
            text = _clean_text(text).strip()
            if not text:
                continue
            xs = [point[0] for point in box]
            ys = [point[1] for point in box]
            raw_boxes.append((
                min(xs) / zoom, min(ys) / zoom,
                max(xs) / zoom, max(ys) / zoom,
                text,
            ))

        if not raw_boxes:
            return []

        # Group fragments on the same horizontal visual line into readable runs,
        # while keeping distinct columns separate when separated by a wide gap.
        raw_boxes.sort(key=lambda b: ((b[1] + b[3]) / 2.0, b[0]))
        rows: list[list[tuple]] = []
        for box in raw_boxes:
            y_mid = (box[1] + box[3]) / 2.0
            h = max(box[3] - box[1], 6.0)
            if rows:
                prev = rows[-1][-1]
                prev_mid = (prev[1] + prev[3]) / 2.0
                prev_h = max(prev[3] - prev[1], 6.0)
                if abs(y_mid - prev_mid) <= max(h, prev_h) * 0.55:
                    rows[-1].append(box)
                    continue
            rows.append([box])

        merged_results = []
        for row in rows:
            row.sort(key=lambda b: b[0])
            clusters: list[list[tuple]] = []
            for box in row:
                if clusters:
                    prev = clusters[-1][-1]
                    line_h = max(box[3] - box[1], prev[3] - prev[1], 8.0)
                    gap = box[0] - prev[2]
                    if gap <= max(18.0, line_h * 1.8):
                        clusters[-1].append(box)
                        continue
                clusters.append([box])
            for cluster in clusters:
                merged_results.append((
                    min(b[0] for b in cluster),
                    min(b[1] for b in cluster),
                    max(b[2] for b in cluster),
                    max(b[3] for b in cluster),
                    " ".join(b[4] for b in cluster),
                ))
        return merged_results
    except Exception:
        logger.warning("RapidOCR failed; preserving the scanned page as an image", exc_info=True)
        return []


# ── page classification & layout helpers ──────────────────────────────────────

def _page_image_coverage(page: fitz.Page) -> float:
    page_area = max(page.rect.width * page.rect.height, 1.0)
    image_coverage = 0.0
    for image in page.get_images(full=True):
        try:
            for rect in page.get_image_rects(image[0]):
                image_coverage = min(
                    1.0,
                    image_coverage
                    + max(rect.width, 0.0) * max(rect.height, 0.0) / page_area,
                )
        except Exception:
            continue
    return image_coverage


def _page_needs_ocr(page: fitz.Page) -> tuple[bool, str, float]:
    """Return (needs_ocr, raw_text, image_coverage) for a PDF page."""
    raw_text = _clean_text(page.get_text("text")).strip()
    image_coverage = _page_image_coverage(page)
    bad_glyphs = raw_text.count("\ufffd") + raw_text.count("\x00")
    usable_chars = sum(1 for ch in raw_text if not ch.isspace() and ch not in "\ufffd\x00")
    text_is_corrupt = bool(raw_text) and bad_glyphs / max(len(raw_text), 1) > 0.08
    # Drawn lines/boxes are common in native forms and must not push a native
    # text page through OCR. OCR only pages covered mostly by a raster image
    # with almost no usable text or corrupted font encoding.
    needs_ocr = image_coverage >= 0.55 and (usable_chars < 15 or text_is_corrupt)
    return needs_ocr, raw_text, image_coverage


def _inside_table(bbox, table_bboxes):
    cx = (bbox[0] + bbox[2]) / 2
    cy = (bbox[1] + bbox[3]) / 2
    for tx0, ty0, tx1, ty1 in table_bboxes:
        if tx0 - 4 <= cx <= tx1 + 4 and ty0 - 4 <= cy <= ty1 + 4:
            return True
    return False


def _detect_align(x0, x1, page_width):
    mid = page_width / 2
    block_w = x1 - x0
    sym = abs(x0 - (page_width - x1))
    if x0 > mid * 1.1 and block_w < page_width * 0.45:
        return "right"
    if sym < page_width * 0.08:
        return "center"
    return "left"


def _words_in_rect(page_words, rx0, ry0, rx1, ry1):
    """Lấy words nằm trong rect, sắp theo y rồi x, ghép bằng space."""
    found = []
    for wx0, wy0, wx1, wy1, wtext, *_ in page_words:
        wcx = (wx0 + wx1) / 2
        wcy = (wy0 + wy1) / 2
        if rx0 - 2 <= wcx <= rx1 + 2 and ry0 - 2 <= wcy <= ry1 + 2:
            found.append((wy0, wx0, wtext))
    found.sort()
    return " ".join(w[2] for w in found)


def _merge_paragraph_blocks(blocks, page_width):
    """Gộp các block liền kề thực chất là cùng một đoạn văn."""
    if not blocks:
        return blocks

    merged = []
    current = blocks[0]

    for nxt in blocks[1:]:
        if current["type"] != "paragraph" or nxt["type"] != "paragraph":
            merged.append(current)
            current = nxt
            continue

        cb = current["bbox"]
        nb = nxt["bbox"]

        gap = nb[1] - cb[3]
        line_h = max((cb[3] - cb[1]), 6)
        cur_size = current.get("font_size", 11) or 11
        nxt_size = nxt.get("font_size", 11) or 11

        gap_ok = -2 <= gap < line_h * 1.45
        align_ok = current.get("align") == nxt.get("align")
        indent_ok = abs(cb[0] - nb[0]) < page_width * 0.06
        size_ok = abs(cur_size - nxt_size) < 2.0

        cur_lines = current.get("lines", [])
        last_text = ""
        if cur_lines and cur_lines[-1].get("runs"):
            last_text = "".join(r["text"] for r in cur_lines[-1]["runs"]).rstrip()
        ends_sentence = last_text.endswith((".", "!", "?", ":", ".\n"))

        should_merge = gap_ok and align_ok and indent_ok and size_ok and not ends_sentence

        if should_merge:
            nxt_lines = nxt.get("lines", [])
            if cur_lines and cur_lines[-1].get("runs"):
                last_run = cur_lines[-1]["runs"][-1]
                if last_run["text"] and not last_run["text"].endswith(" "):
                    last_run["text"] += " "

            current = {
                **current,
                "bbox": [min(cb[0], nb[0]), cb[1], max(cb[2], nb[2]), nb[3]],
                "lines": cur_lines + nxt_lines,
                "font_size": max(cur_size, nxt_size),
                "is_bold": current.get("is_bold", False) or nxt.get("is_bold", False),
                "is_heading": current.get("is_heading", False) and nxt.get("is_heading", False),
            }
        else:
            merged.append(current)
            current = nxt

    merged.append(current)
    return merged


# ── core extraction (fallback & OCR pipeline) ─────────────────────────────────

def _parse_single_page_to_blocks(page: fitz.Page, page_index: int) -> dict:
    page_width = page.rect.width
    page_height = page.rect.height

    page_words = page.get_text("words")
    try:
        tables = page.find_tables()
    except Exception:
        logger.warning("Could not detect tables on PDF page %s", page_index + 1, exc_info=True)
        tables = []

    table_bboxes = []
    extracted_tables = []

    for t in tables:
        try:
            row_count = t.row_count
            col_count = t.col_count
            cells_better = []
            raw_table = None
            for r in range(row_count):
                row = []
                for c in range(col_count):
                    cell_rect = t.cells[r * col_count + c]
                    if cell_rect is not None:
                        txt = _clean_text(_words_in_rect(
                            page_words,
                            cell_rect[0], cell_rect[1],
                            cell_rect[2], cell_rect[3],
                        ))
                    else:
                        if raw_table is None:
                            raw_table = t.extract()
                        txt = (
                            _clean_text(raw_table[r][c] or "")
                            if raw_table and r < len(raw_table) and c < len(raw_table[r])
                            else ""
                        )
                    row.append(txt)
                cells_better.append(row)

            extracted_tables.append({
                "type": "table",
                "bbox": list(t.bbox),
                "cells": cells_better,
            })
            table_bboxes.append(list(t.bbox))
        except Exception:
            logger.warning(
                "Could not extract a table on PDF page %s; continuing without it",
                page_index + 1,
                exc_info=True,
            )

    needs_ocr, _raw_text, _image_coverage = _page_needs_ocr(page)
    paragraphs = []

    if needs_ocr:
        zoom = 2.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        pix_bytes = pix.tobytes("png")

        ocr_lines = _try_tesseract_ocr(pix_bytes, zoom)
        if not ocr_lines:
            ocr_lines = _try_rapid_ocr(pix_bytes, zoom)

        for x0, y0, x1, y1, t_str in ocr_lines:
            if _inside_table([x0, y0, x1, y1], table_bboxes):
                continue
            h = max(y1 - y0, 6)
            size = round(min(max(h * 0.72, 8.0), 36.0), 1)
            paragraphs.append({
                "type": "paragraph",
                "bbox": [x0, y0, x1, y1],
                "align": _detect_align(x0, x1, page_width),
                "is_bold": size > 14,
                "is_heading": size > 14,
                "font_size": size,
                "lines": [{"runs": [{
                    "text": t_str,
                    "bold": size > 14,
                    "italic": False,
                    "size": size,
                    "color": None,
                }]}],
            })

        if not paragraphs and not extracted_tables:
            paragraphs.append({
                "type": "image",
                "bbox": [0, 0, page_width, page_height],
                "ext": "png",
                "image": pix_bytes,
                "align": "center",
            })
        paragraphs = _merge_paragraph_blocks(paragraphs, page_width)

    else:
        raw = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_PRESERVE_IMAGES)
        uri_links = _extract_page_uri_links(page)

        all_sizes = []
        for blk in raw["blocks"]:
            if blk["type"] == 0:
                for ln in blk.get("lines", []):
                    for sp in ln["spans"]:
                        if sp["text"].strip():
                            all_sizes.append(sp["size"])
        avg_size = sum(all_sizes) / len(all_sizes) if all_sizes else 11.0
        heading_thresh = avg_size * 1.18

        for blk in raw["blocks"]:
            bbox = list(blk["bbox"])
            if _inside_table(bbox, table_bboxes):
                continue

            if blk["type"] == 1:
                paragraphs.append({
                    "type": "image",
                    "bbox": bbox,
                    "ext": blk.get("ext", "png"),
                    "image": blk["image"],
                    "align": _detect_align(bbox[0], bbox[2], page_width),
                })
                continue

            if blk["type"] != 0:
                continue

            line_list = []
            max_size = 0.0
            blk_bold = False

            for ln in blk["lines"]:
                for sp in ln["spans"]:
                    sz = sp["size"]
                    bold = bool(sp["flags"] & 16)
                    if sz > max_size:
                        max_size = sz
                    if bold:
                        blk_bold = True
                line_runs = _span_text_with_spacing(ln["spans"], uri_links=uri_links)
                if line_runs:
                    line_list.append({"runs": line_runs})

            if not line_list:
                continue

            x0, y0, x1, y1 = bbox
            is_heading = (max_size >= heading_thresh) or blk_bold

            paragraphs.append({
                "type": "paragraph",
                "bbox": bbox,
                "align": _detect_align(x0, x1, page_width),
                "is_bold": blk_bold,
                "is_heading": is_heading,
                "font_size": round(max_size, 1),
                "lines": line_list,
            })

    all_blocks = paragraphs + extracted_tables
    all_blocks = _sort_blocks_reading_order(all_blocks, page_width, page_height)
    all_blocks = _merge_drop_caps(all_blocks)
    return {
        "page_num": page_index + 1,
        "width": round(page_width, 2),
        "height": round(page_height, 2),
        "blocks": all_blocks,
    }


def parse_pdf_to_blocks(
    pdf_bytes: bytes,
    progress_callback: ProgressCallback | None = None,
) -> dict:
    pdf_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    if pdf_doc.needs_pass:
        pdf_doc.close()
        raise ValueError("File PDF được bảo vệ bằng mật khẩu. Vui lòng mở khóa file trước khi chuyển đổi.")
    if pdf_doc.page_count == 0:
        pdf_doc.close()
        raise ValueError("File PDF không có trang nào.")

    total_pages = len(pdf_doc)
    pages_data = []

    try:
        for page_index in range(total_pages):
            pct = 10 + int((page_index / max(total_pages, 1)) * 68)
            _emit_progress(
                progress_callback,
                pct,
                f"Đang đọc nội dung trang {page_index + 1}/{total_pages}...",
                page_index + 1,
                total_pages,
            )
            page = pdf_doc.load_page(page_index)
            pages_data.append(_parse_single_page_to_blocks(page, page_index))
    finally:
        pdf_doc.close()

    return {"pages": pages_data}


def _is_true_two_column_page(
    left_blocks: list[dict],
    right_blocks: list[dict],
    page_height: float,
) -> bool:
    """Distinguish real two-column prose from side-by-side headers or signature rows."""
    if not left_blocks or not right_blocks:
        return False

    left_y0 = min(b["bbox"][1] for b in left_blocks)
    left_y1 = max(b["bbox"][3] for b in left_blocks)
    right_y0 = min(b["bbox"][1] for b in right_blocks)
    right_y1 = max(b["bbox"][3] for b in right_blocks)

    overlap_y = max(0.0, min(left_y1, right_y1) - max(left_y0, right_y0))
    left_span = left_y1 - left_y0
    right_span = right_y1 - right_y0

    # A single short side-by-side pair (e.g. header or signature block) should
    # stay as a horizontal row rather than splitting the page into 2 Word columns.
    if len(left_blocks) == 1 and len(right_blocks) == 1:
        if left_span < page_height * 0.14 and right_span < page_height * 0.14:
            return False

    return overlap_y >= max(40.0, page_height * 0.08) and (
        max(left_span, right_span) >= page_height * 0.16
        or (len(left_blocks) >= 2 and len(right_blocks) >= 2)
    )


def _group_side_by_side_rows(blocks: list[dict], page_width: float) -> list[dict]:
    """Keep short non-overlapping left/right pairs on the same horizontal row."""
    if len(blocks) < 2:
        return blocks

    ordered = sorted(blocks, key=lambda b: (b["bbox"][1], b["bbox"][0]))
    grouped: list[dict] = []
    i = 0
    while i < len(ordered):
        cur = ordered[i]
        if (
            i + 1 < len(ordered)
            and cur.get("type") == "paragraph"
            and ordered[i + 1].get("type") == "paragraph"
        ):
            nxt = ordered[i + 1]
            cb = cur["bbox"]
            nb = nxt["bbox"]
            ch = max(cb[3] - cb[1], 1.0)
            nh = max(nb[3] - nb[1], 1.0)
            v_overlap = max(0.0, min(cb[3], nb[3]) - max(cb[1], nb[1]))
            h_overlap = max(0.0, min(cb[2], nb[2]) - max(cb[0], nb[0]))
            same_band = v_overlap >= min(ch, nh) * 0.45 or abs(cb[1] - nb[1]) <= 6.0
            no_x_collision = h_overlap <= 2.0
            both_short = ch < 85.0 and nh < 85.0
            wide_gap = abs(max(cb[0], nb[0]) - min(cb[2], nb[2])) >= max(18.0, page_width * 0.04)

            if same_band and no_x_collision and both_short and wide_gap:
                left_blk, right_blk = (cur, nxt) if cb[0] <= nb[0] else (nxt, cur)
                grouped.append({
                    "type": "row_pair",
                    "column": "full",
                    "bbox": [
                        min(cb[0], nb[0]),
                        min(cb[1], nb[1]),
                        max(cb[2], nb[2]),
                        max(cb[3], nb[3]),
                    ],
                    "left": left_blk,
                    "right": right_blk,
                })
                i += 2
                continue
        grouped.append(cur)
        i += 1
    return grouped


def _sort_blocks_reading_order(blocks: list[dict], page_width: float, page_height: float) -> list[dict]:
    """Sort page blocks in natural reading order while avoiding false 2-col splits."""
    if not blocks:
        return []

    col_mid = page_width / 2.0

    for b in blocks:
        bbox = b["bbox"]
        w = bbox[2] - bbox[0]
        cx = (bbox[0] + bbox[2]) / 2.0
        spans_center = bbox[0] < col_mid - 25 and bbox[2] > col_mid + 25
        sym = abs(bbox[0] - (page_width - bbox[2]))
        is_centered = (sym < page_width * 0.08) and (w > page_width * 0.35)

        is_col = (w <= 0.48 * page_width) and not spans_center and not is_centered
        if is_col:
            b["column"] = 0 if (cx < col_mid) else 1
        else:
            b["column"] = "full"

    left_candidates = [b for b in blocks if b.get("column") == 0]
    right_candidates = [b for b in blocks if b.get("column") == 1]

    if not _is_true_two_column_page(left_candidates, right_candidates, page_height):
        for b in blocks:
            b["column"] = "full"
        return _group_side_by_side_rows(blocks, page_width)

    col_blocks = left_candidates + right_candidates
    first_col_y = min(b["bbox"][1] for b in col_blocks)
    last_col_y = max(b["bbox"][3] for b in col_blocks)

    header, footer, left_col, right_col, spanning_mid = [], [], [], [], []

    for b in blocks:
        bbox = b["bbox"]
        col = b.get("column", "full")
        if col == "full":
            if bbox[3] <= first_col_y + 12:
                header.append(b)
            elif bbox[1] >= last_col_y - 12:
                footer.append(b)
            else:
                spanning_mid.append(b)
        elif col == 0:
            left_col.append(b)
        else:
            right_col.append(b)

    header.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
    footer.sort(key=lambda b: (b["bbox"][1], b["bbox"][0]))
    left_col.sort(key=lambda b: b["bbox"][1])
    right_col.sort(key=lambda b: b["bbox"][1])
    spanning_mid.sort(key=lambda b: b["bbox"][1])

    if spanning_mid:
        result = list(header)
        for span_b in spanning_mid:
            span_y = span_b["bbox"][1]
            lb = [b for b in left_col if b["bbox"][3] <= span_y]
            rb = [b for b in right_col if b["bbox"][3] <= span_y]
            left_col = [b for b in left_col if b not in lb]
            right_col = [b for b in right_col if b not in rb]
            result.extend(lb)
            result.extend(rb)
            result.append(span_b)
        result.extend(left_col)
        result.extend(right_col)
        result.extend(footer)
        return result

    return header + left_col + right_col + footer


def _merge_drop_caps(blocks: list[dict]) -> list[dict]:
    """Merge standalone drop-cap letters into the following paragraph."""
    merged = []
    i = 0
    while i < len(blocks):
        b = blocks[i]
        if b.get("type") == "paragraph" and i + 1 < len(blocks):
            next_b = blocks[i + 1]
            if next_b.get("type") == "paragraph":
                lines = b.get("lines") or []
                if len(lines) == 1:
                    runs = lines[0].get("runs") or []
                    all_text = "".join(r.get("text", "") for r in runs).strip()
                    if len(all_text) == 1 and all_text.isupper():
                        next_lines = next_b.get("lines") or []
                        if next_lines:
                            next_runs = next_lines[0].get("runs") or []
                            if next_runs:
                                drop_run = dict(runs[0])
                                drop_run["bold"] = True
                                drop_run["size"] = next_runs[0].get("size", 11.0)
                                next_lines[0]["runs"] = [drop_run] + next_runs
                                i += 1
                                continue
        merged.append(b)
        i += 1
    return merged


# ── DOCX builder (fallback / OCR / edited blocks) ────────────────────────────

def _set_section_cols(section, num_cols: int, space_twips: int = 288):
    cols_el = section._sectPr.find(qn("w:cols"))
    if cols_el is None:
        cols_el = OxmlElement("w:cols")
        section._sectPr.append(cols_el)
    cols_el.set(qn("w:num"), str(num_cols))
    cols_el.set(qn("w:space"), str(space_twips))


def _configure_section(section, page_width_pt: float | None, page_height_pt: float | None, cols: int) -> None:
    if page_width_pt and page_height_pt and page_width_pt > 72 and page_height_pt > 72:
        section.page_width = Pt(page_width_pt)
        section.page_height = Pt(page_height_pt)
    section.top_margin = Inches(0.65)
    section.bottom_margin = Inches(0.65)
    section.left_margin = Inches(0.65)
    section.right_margin = Inches(0.65)
    _set_section_cols(section, cols, 288)


def _clear_table_borders(tbl) -> None:
    tbl_pr = tbl._tbl.tblPr
    tbl_borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "none")
        el.set(qn("w:sz"), "0")
        el.set(qn("w:color"), "auto")
        tbl_borders.append(el)
    existing = tbl_pr.find(qn("w:tblBorders"))
    if existing is not None:
        tbl_pr.remove(existing)
    tbl_pr.append(tbl_borders)


def _populate_paragraph_from_block(p, block: dict, current_cols: int) -> None:
    lines = block.get("lines", [])
    align_str = block.get("align", "left")
    dom_size = block.get("font_size", 11.0) or 11.0
    is_heading = block.get("is_heading", False)
    bbox = block.get("bbox", [0, 0, 0, 0])
    blk_col = block.get("column", "full")

    if align_str == "center":
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif align_str == "right":
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    elif current_cols == 2:
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    else:
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        x0 = bbox[0]
        if blk_col == "full" and x0 > 95:
            p.paragraph_format.left_indent = Inches(min(2.2, max(0.0, (x0 - 50.0) / 72.0)))

    p.paragraph_format.space_before = Pt(2 if is_heading else 0)
    p.paragraph_format.space_after = Pt(4 if is_heading else 3)
    p.paragraph_format.line_spacing = 1.12
    if is_heading:
        p.paragraph_format.keep_with_next = True

    all_runs = []
    for l_idx, ln in enumerate(lines):
        for r_idx, rdata in enumerate(ln.get("runs", [])):
            txt = _clean_text(rdata.get("text", ""))
            if not txt:
                continue
            if r_idx == 0 and l_idx > 0:
                if all_runs and not all_runs[-1]["text"].endswith(" "):
                    all_runs[-1]["text"] += " "
            sz = float(rdata.get("size") or dom_size or 11.0)
            sz = max(6.5, min(48.0, round(sz, 1)))
            all_runs.append({
                "text": txt,
                "bold": bool(rdata.get("bold", False)),
                "italic": bool(rdata.get("italic", False)),
                "size": sz,
                "color": rdata.get("color"),
                "uri": rdata.get("uri"),
            })

    def _apply_run_style(run, rdata: dict, is_link: bool = False) -> None:
        run.font.name = "Times New Roman"
        run.font.size = Pt(rdata["size"])
        run.bold = rdata["bold"]
        run.italic = rdata["italic"]
        if is_link:
            run.underline = True
        color_hex = rdata.get("color") or ("#0563C1" if is_link else None)
        if color_hex and len(color_hex) == 7 and color_hex.startswith("#"):
            try:
                r = int(color_hex[1:3], 16)
                g = int(color_hex[3:5], 16)
                b = int(color_hex[5:7], 16)
                run.font.color.rgb = RGBColor(r, g, b)
            except ValueError:
                pass

    idx = 0
    while idx < len(all_runs):
        uri = all_runs[idx].get("uri")
        if uri:
            group = [all_runs[idx]]
            j = idx + 1
            while j < len(all_runs) and all_runs[j].get("uri") == uri:
                group.append(all_runs[j])
                j += 1
            r_id = p.part.relate_to(uri, RT.HYPERLINK, is_external=True)
            hyperlink = OxmlElement("w:hyperlink")
            hyperlink.set(qn("r:id"), r_id)
            hyperlink.set(qn("w:history"), "1")
            for item in group:
                run = p.add_run(item["text"])
                _apply_run_style(run, item, is_link=True)
                p._p.remove(run._r)
                hyperlink.append(run._r)
            p._p.append(hyperlink)
            idx = j
        else:
            run = p.add_run(all_runs[idx]["text"])
            _apply_run_style(run, all_runs[idx], is_link=False)
            idx += 1


def _append_page_blocks_to_doc(
    doc: Document,
    page: dict,
    is_first_page: bool,
    current_cols: int,
    current_size: tuple[float | None, float | None],
) -> tuple[int, tuple[float | None, float | None]]:
    page_w = page.get("width")
    page_h = page.get("height")
    page_blocks = page.get("blocks", [])
    first_blk_cols = 2 if (page_blocks and page_blocks[0].get("column") in (0, 1)) else 1

    if not is_first_page:
        size_changed = bool(
            page_w and page_h and current_size[0] and current_size[1]
            and (abs(page_w - current_size[0]) > 4 or abs(page_h - current_size[1]) > 4)
        )
        if size_changed or first_blk_cols != current_cols:
            sec = doc.add_section(WD_SECTION.NEW_PAGE)
            _configure_section(sec, page_w, page_h, first_blk_cols)
            current_cols = first_blk_cols
            current_size = (page_w, page_h)
        else:
            doc.add_page_break()

    for block in page_blocks:
        blk_col = block.get("column", "full")
        needed_cols = 2 if blk_col in (0, 1) else 1

        if needed_cols != current_cols:
            sec = doc.add_section(WD_SECTION.CONTINUOUS)
            _configure_section(sec, page_w or current_size[0], page_h or current_size[1], needed_cols)
            current_cols = needed_cols

        btype = block.get("type")
        if btype == "table":
            cells = block.get("cells", [])
            if not cells:
                continue
            n_rows = len(cells)
            n_cols = max((len(r) for r in cells), default=0)
            if n_cols == 0:
                continue

            tbl = doc.add_table(rows=n_rows, cols=n_cols)
            tbl.style = "Table Grid"
            for r_i, row in enumerate(cells):
                for c_i in range(n_cols):
                    val = _clean_text(row[c_i] or "") if c_i < len(row) else ""
                    cell = tbl.cell(r_i, c_i)
                    cell.text = val
                    for cp in cell.paragraphs:
                        cp.paragraph_format.space_before = Pt(1)
                        cp.paragraph_format.space_after = Pt(1)
                        cp.paragraph_format.line_spacing = 1.05
                        for cr in cp.runs:
                            cr.font.name = "Times New Roman"
                            cr.font.size = Pt(9.5)

        elif btype == "row_pair":
            left_blk = block.get("left")
            right_blk = block.get("right")
            if not left_blk or not right_blk:
                continue
            tbl = doc.add_table(rows=1, cols=2)
            _clear_table_borders(tbl)
            for idx, sub_blk in enumerate((left_blk, right_blk)):
                cell = tbl.cell(0, idx)
                cp = cell.paragraphs[0]
                _populate_paragraph_from_block(cp, sub_blk, current_cols=1)

        elif btype == "image":
            img_bytes = block.get("image")
            if not img_bytes:
                continue
            p = doc.add_paragraph()
            align_str = block.get("align", "center")
            p.alignment = (
                WD_ALIGN_PARAGRAPH.CENTER if align_str == "center"
                else WD_ALIGN_PARAGRAPH.RIGHT if align_str == "right"
                else WD_ALIGN_PARAGRAPH.LEFT
            )
            p.paragraph_format.space_before = Pt(3)
            p.paragraph_format.space_after = Pt(3)
            pdf_width = block["bbox"][2] - block["bbox"][0]
            max_w = 3.2 if blk_col in (0, 1) else 6.8
            docx_width = Inches(min(max_w, max(0.6, pdf_width / 72.0)))
            run = p.add_run()
            try:
                run.add_picture(io.BytesIO(img_bytes), width=docx_width)
            except Exception:
                try:
                    from PIL import Image as PILImage

                    pil_img = PILImage.open(io.BytesIO(img_bytes))
                    if pil_img.mode not in ("RGB", "RGBA", "L"):
                        pil_img = pil_img.convert("RGBA" if "A" in pil_img.getbands() else "RGB")
                    png_buf = io.BytesIO()
                    pil_img.save(png_buf, format="PNG")
                    png_buf.seek(0)
                    run.add_picture(png_buf, width=docx_width)
                except Exception:
                    run.text = f"[Hình ảnh: lỗi định dạng .{block.get('ext', 'img')}]"

        else:
            lines = block.get("lines", [])
            raw_text = " ".join(
                "".join(r["text"] for r in ln.get("runs", []))
                for ln in lines
            ).strip()
            if not raw_text:
                continue
            p = doc.add_paragraph()
            _populate_paragraph_from_block(p, block, current_cols=current_cols)

    return current_cols, current_size


def build_docx_from_blocks(
    blocks_data: dict,
    progress_callback: ProgressCallback | None = None,
) -> bytes:
    doc = Document()

    pages = blocks_data.get("pages", [])
    first_w = pages[0].get("width") if pages else None
    first_h = pages[0].get("height") if pages else None
    _configure_section(doc.sections[0], first_w, first_h, 1)

    normal = doc.styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(2)
    normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.line_spacing = 1.12

    current_cols = 1
    current_size = (first_w, first_h)
    total_pages = len(pages)

    for p_idx, page in enumerate(pages):
        _emit_progress(
            progress_callback,
            78 + int((p_idx / max(total_pages, 1)) * 18),
            f"Đang dựng trang Word {p_idx + 1}/{total_pages}...",
            p_idx + 1,
            total_pages,
        )
        current_cols, current_size = _append_page_blocks_to_doc(
            doc,
            page,
            is_first_page=(p_idx == 0),
            current_cols=current_cols,
            current_size=current_size,
        )

    out = io.BytesIO()
    doc.save(out)
    out.seek(0)
    return out.read()


# ── pdf2docx multi-page converter with Unicode NFC + SSE progress ────────────

_PDF2DOCX_TLS = threading.local()
_PDF2DOCX_HOOK_LOCK = threading.Lock()
_PDF2DOCX_ORIG_PARSE_SECTION = None
_PDF2DOCX_ORIG_ADJUST_LAST_WORD = None
_PDF2DOCX_ORIG_PARSE_LINE_BREAK = None

_HYPHEN_WRAP_RE = re.compile(
    r"([A-Za-zÀ-ỹ]{2,})-(?:\u00ad|\s)+(?!(?:and|or|to|for|of|in)\b)([a-zà-ỹ]{2,})"
)


def _find_dominant_two_column_gutter(rows: list, x0_bound: float, x1_bound: float, page_height: float) -> float | None:
    """Detect a consistent 2-column vertical corridor even when one column holds a table."""
    page_w = max(x1_bound - x0_bound, 1.0)
    candidates: list[tuple[float, float, float]] = []

    for row in rows:
        cols = row.group_by_columns()
        if len(cols) < 2:
            continue
        best_candidate = None
        for ci in range(len(cols) - 1):
            left_box = cols[ci].bbox
            right_box = cols[ci + 1].bbox
            gap_width = right_box[0] - left_box[2]
            gap_mid = (left_box[2] + right_box[0]) / 2.0
            if not (x0_bound + page_w * 0.36 <= gap_mid <= x0_bound + page_w * 0.64):
                continue
            left_els = [el for el in row if (el.bbox[0] + el.bbox[2]) / 2.0 < gap_mid]
            right_els = [el for el in row if (el.bbox[0] + el.bbox[2]) / 2.0 >= gap_mid]
            if not left_els or not right_els:
                continue
            if any(el.bbox[2] > gap_mid + 3.0 for el in left_els):
                continue
            if any(el.bbox[0] < gap_mid - 3.0 for el in right_els):
                continue
            left_span = max(el.bbox[2] for el in left_els) - min(el.bbox[0] for el in left_els)
            right_span = max(el.bbox[2] for el in right_els) - min(el.bbox[0] for el in right_els)
            if left_span >= page_w * 0.14 and right_span >= page_w * 0.14:
                # Score by horizontal gap width minus small distance penalty from page center
                center_dist = abs(gap_mid - (x0_bound + page_w * 0.5))
                score = gap_width - 0.15 * center_dist
                if best_candidate is None or score > best_candidate[0]:
                    best_candidate = (score, round(gap_mid, 1), row.bbox[1], row.bbox[3])
        if best_candidate is not None:
            candidates.append(best_candidate[1:])

    if len(candidates) < 2:
        return None

    mids = sorted(item[0] for item in candidates)
    median_x = mids[len(mids) // 2]
    aligned = [item for item in candidates if abs(item[0] - median_x) <= 24.0]
    if len(aligned) < 2:
        return None

    aligned_mids = sorted(item[0] for item in aligned)
    split_x = aligned_mids[len(aligned_mids) // 2]

    # Measure total vertical span and widths across all non-crossing rows in the 2-column region
    non_crossing_y0 = None
    non_crossing_y1 = None
    left_widths = []
    right_widths = []
    for row in rows:
        crosses = any(
            el.bbox[0] < split_x - 6.0
            and el.bbox[2] > split_x + 6.0
            and (el.bbox[2] - el.bbox[0]) > page_w * 0.25
            for el in row
        )
        if crosses:
            continue
        row_left = [el for el in row if (el.bbox[0] + el.bbox[2]) / 2.0 < split_x]
        row_right = [el for el in row if (el.bbox[0] + el.bbox[2]) / 2.0 >= split_x]
        if row_left:
            left_widths.append(max(el.bbox[2] for el in row_left) - min(el.bbox[0] for el in row_left))
        if row_right:
            right_widths.append(max(el.bbox[2] for el in row_right) - min(el.bbox[0] for el in row_right))
        if non_crossing_y0 is None or row.bbox[1] < non_crossing_y0:
            non_crossing_y0 = row.bbox[1]
        if non_crossing_y1 is None or row.bbox[3] > non_crossing_y1:
            non_crossing_y1 = row.bbox[3]

    if non_crossing_y0 is None or non_crossing_y1 is None or not left_widths or not right_widths:
        return None

    span_y = non_crossing_y1 - non_crossing_y0
    if span_y < max(50.0, page_height * 0.08):
        return None
    if max(left_widths) < page_w * 0.20 or max(right_widths) < page_w * 0.20:
        return None

    return split_x


def _parse_section_preserving_columns(raw_page, **settings):
    """Keep 2-column prose & right/left-column tables separated instead of merging into 1-col stream tables."""
    from pdf2docx.common.Collection import Collection
    from pdf2docx.layout.Column import Column
    from pdf2docx.layout.Section import Section

    x0_bound, y0_bound, x1_bound, _ = raw_page.working_bbox
    elements = Collection()
    elements.extend(raw_page.blocks)
    elements.extend(raw_page.shapes)
    if not elements:
        return []

    rows = list(elements.group_by_rows())
    page_w = max(x1_bound - x0_bound, 1.0)
    page_h = max(float(getattr(raw_page, "height", 0.0) or 0.0), 1.0)
    split_x = _find_dominant_two_column_gutter(rows, x0_bound, x1_bound, page_h)
    if split_x is None:
        return _PDF2DOCX_ORIG_PARSE_SECTION(raw_page, **settings)

    lines = Collection()
    sections = []

    def close_section(num_col: int, sec_elements: Collection, y_ref: float) -> None:
        if not sec_elements:
            return
        if sections and sections[-1].num_cols == num_col == 1:
            column = sections[-1][0]
            column.union_bbox(sec_elements)
            column.add_elements(sec_elements)
            return

        if num_col == 2:
            left_els = Collection([el for el in sec_elements if (el.bbox[0] + el.bbox[2]) / 2.0 < split_x])
            right_els = Collection([el for el in sec_elements if (el.bbox[0] + el.bbox[2]) / 2.0 >= split_x])
            if left_els and right_els:
                v0 = min(left_els.bbox[1], right_els.bbox[1])
                c1 = Column().update_bbox((x0_bound, left_els.bbox[1], split_x, left_els.bbox[3]))
                c1.add_elements(left_els)
                c2 = Column().update_bbox((split_x, right_els.bbox[1], x1_bound, right_els.bbox[3]))
                c2.add_elements(right_els)
                sec = Section(space=0, columns=[c1, c2])
                sec.before_space = round(max(v0 - y_ref, 0.0), 1)
                sections.append(sec)
                return

        sec = raw_page._create_section(1, sec_elements, (x0_bound, x1_bound), y_ref)
        if sec:
            sections.append(sec)

    pre_num_col = 1
    y_ref = y0_bound
    min_sec_h = float(settings.get("min_section_height", 20.0))

    for row in rows:
        crosses_gutter = any(
            el.bbox[0] < split_x - 6.0
            and el.bbox[2] > split_x + 6.0
            and (el.bbox[2] - el.bbox[0]) > page_w * 0.25
            for el in row
        )
        current_num_col = 1 if crosses_gutter else 2

        if current_num_col != pre_num_col:
            if pre_num_col == 2 and lines:
                _, ly0, _, ly1 = lines.bbox
                left_only = all((el.bbox[0] + el.bbox[2]) / 2.0 < split_x for el in lines)
                right_only = all((el.bbox[0] + el.bbox[2]) / 2.0 >= split_x for el in lines)
                if (left_only or right_only) and (ly1 - ly0) < min_sec_h:
                    pre_num_col = 1
            close_section(pre_num_col, lines, y_ref)
            if sections:
                y_ref = sections[-1][-1].bbox[3]
            lines = Collection(row)
            pre_num_col = current_num_col
        else:
            lines.extend(row)

    close_section(pre_num_col, lines, y_ref)
    return sections


def _install_pdf2docx_section_hook() -> None:
    global _PDF2DOCX_ORIG_PARSE_SECTION, _PDF2DOCX_ORIG_ADJUST_LAST_WORD, _PDF2DOCX_ORIG_PARSE_LINE_BREAK
    with _PDF2DOCX_HOOK_LOCK:
        if _PDF2DOCX_ORIG_PARSE_SECTION is None:
            from pdf2docx.page.RawPage import RawPage

            _PDF2DOCX_ORIG_PARSE_SECTION = RawPage.parse_section

            def _dispatch_parse_section(self, **settings):
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    return _parse_section_preserving_columns(self, **settings)
                return _PDF2DOCX_ORIG_PARSE_SECTION(self, **settings)

            RawPage.parse_section = _dispatch_parse_section

        if _PDF2DOCX_ORIG_ADJUST_LAST_WORD is None:
            from pdf2docx.text.Lines import Lines
            from pdf2docx.text.TextSpan import TextSpan

            _PDF2DOCX_ORIG_ADJUST_LAST_WORD = Lines.adjust_last_word
            _PDF2DOCX_ORIG_PARSE_LINE_BREAK = Lines.parse_line_break

            def _dispatch_adjust_last_word(self, delete_end_line_hyphen: bool):
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False) and delete_end_line_hyphen:
                    for i, line in enumerate(self._instances[:-1]):
                        if not getattr(line, "spans", None) or not getattr(self._instances[i + 1], "spans", None):
                            continue
                        end_span = line.spans[-1]
                        start_span = self._instances[i + 1].spans[0]
                        if not isinstance(end_span, TextSpan) or not isinstance(start_span, TextSpan):
                            continue
                        end_chars = end_span.chars
                        start_chars = start_span.chars
                        if not end_chars or not start_chars:
                            continue
                        # Strip trailing spaces right after hyphen before lowercase continuation
                        while len(end_chars) >= 2 and end_chars[-1].c == " " and end_chars[-2].c == "-":
                            end_chars[-1].c = ""
                            end_chars.pop()
                        end_c = end_chars[-1].c if end_chars else ""
                        nxt_c = next((ch.c for ch in start_chars if ch.c != " "), "")
                        if end_c.endswith("-") and nxt_c and nxt_c[0].islower():
                            setattr(line, "_fly_hyphen_joined", True)
                return _PDF2DOCX_ORIG_ADJUST_LAST_WORD(self, delete_end_line_hyphen)

            def _dispatch_parse_line_break(self, bbox, line_break_width_ratio: float, line_break_free_space_ratio: float):
                res = _PDF2DOCX_ORIG_PARSE_LINE_BREAK(
                    self, bbox, line_break_width_ratio, line_break_free_space_ratio
                )
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    for line in self._instances:
                        if getattr(line, "_fly_hyphen_joined", False):
                            line.line_break = 0
                return res

            Lines.adjust_last_word = _dispatch_adjust_last_word
            Lines.parse_line_break = _dispatch_parse_line_break


def _set_paragraph_tiny_mark_height(paragraph) -> None:
    p_pr = paragraph._p.get_or_add_pPr()
    r_pr = p_pr.find(qn("w:rPr"))
    if r_pr is None:
        r_pr = OxmlElement("w:rPr")
        sect_pr = p_pr.find(qn("w:sectPr"))
        if sect_pr is not None:
            sect_pr.addprevious(r_pr)
        else:
            p_pr.append(r_pr)
    for tag in ("w:sz", "w:szCs"):
        el = r_pr.find(qn(tag))
        if el is None:
            el = OxmlElement(tag)
            r_pr.append(el)
        el.set(qn("w:val"), "2")


def _clean_text_and_hyphens(value: str) -> str:
    cleaned = _clean_text(value).replace("\u00ad", "")
    return _HYPHEN_WRAP_RE.sub(r"\1\2", cleaned)


def _merge_cross_run_hyphens(runs: list) -> bool:
    changed = False
    for idx in range(len(runs) - 1):
        cur_txt = runs[idx].text or ""
        nxt_txt = runs[idx + 1].text or ""
        if not cur_txt or not nxt_txt:
            continue
        m_left = re.search(r"([A-Za-zÀ-ỹ]{2,})-(?:\u00ad|\s)*$", cur_txt)
        m_right = re.match(r"^\s+([a-zà-ỹ]{2,})", nxt_txt)
        if m_left and m_right and m_right.group(1) not in {"and", "or", "to", "for", "of", "in"}:
            # Avoid corrupting dash phrases like "word - next"
            prefix_before_hyphen = cur_txt[: m_left.end(1)]
            runs[idx].text = cur_txt[: m_left.start(1)] + prefix_before_hyphen
            runs[idx + 1].text = nxt_txt[m_right.start(1) :]
            changed = True
    return changed


def _is_empty_ghost_table(tbl) -> bool:
    if len(tbl.rows) != 1 or len(tbl.columns) != 1:
        return False
    cell = tbl.rows[0].cells[0]
    if any(p.text.strip() for p in cell.paragraphs):
        return False
    xml_str = tbl._tbl.xml
    if "graphicData" in xml_str or "pict" in xml_str or "w:shd" in xml_str:
        return False
    # Keep empty boxes if they draw explicit visible cell/table borders
    if re.search(r'w:val="(?!none"|nil")[^"]+"', xml_str):
        return False
    return True


def _merge_rpr_defaults(inner_r, outer_r_pr) -> None:
    """Copy missing outer run formatting into inner hyperlink <w:r> and ensure underline style."""
    r_pr = inner_r.find(qn("w:rPr"))
    if r_pr is None:
        r_pr = OxmlElement("w:rPr")
        inner_r.insert(0, r_pr)

    if outer_r_pr is not None:
        for child in outer_r_pr:
            if child.tag in (qn("w:rStyle"),):
                continue
            if r_pr.find(child.tag) is None:
                r_pr.append(copy.deepcopy(child))

    if r_pr.find(qn("w:u")) is None:
        u_el = OxmlElement("w:u")
        u_el.set(qn("w:val"), "single")
        r_pr.append(u_el)

    color_el = r_pr.find(qn("w:color"))
    if color_el is None:
        color_el = OxmlElement("w:color")
        color_el.set(qn("w:val"), "0563C1")
        r_pr.append(color_el)


def _unwrap_nested_hyperlinks(paragraph) -> bool:
    """Promote invalid <w:r><w:hyperlink>...</w:hyperlink></w:r> emitted by pdf2docx to <w:p>."""
    p_el = paragraph._p
    changed = False
    for child in list(p_el):
        if child.tag != qn("w:r") or child.find(qn("w:hyperlink")) is None:
            continue

        outer_r_pr = child.find(qn("w:rPr"))
        replacement_nodes = []
        buffered_r = None

        def _flush_buffer() -> None:
            nonlocal buffered_r
            if buffered_r is not None:
                replacement_nodes.append(buffered_r)
                buffered_r = None

        for sub in list(child):
            if sub.tag == qn("w:rPr"):
                continue
            if sub.tag == qn("w:hyperlink"):
                _flush_buffer()
                child.remove(sub)
                for inner_r in sub.findall(qn("w:r")):
                    _merge_rpr_defaults(inner_r, outer_r_pr)
                replacement_nodes.append(sub)
            else:
                if buffered_r is None:
                    buffered_r = OxmlElement("w:r")
                    if outer_r_pr is not None:
                        buffered_r.append(copy.deepcopy(outer_r_pr))
                child.remove(sub)
                buffered_r.append(sub)

        _flush_buffer()
        insert_pos = list(p_el).index(child)
        p_el.remove(child)
        for offset, node in enumerate(replacement_nodes):
            p_el.insert(insert_pos + offset, node)
        changed = True
    return changed


_FONT_PREFIX_RE = re.compile(r"^[A-Z]{6}\+")


def _canonical_word_font(font_name: str | None) -> tuple[str | None, str]:
    """Map embedded PDF font names to cross-platform Word/LibreOffice/Web fonts + base-14 metric family."""
    if not font_name:
        return None, "tiro"
    cleaned = _FONT_PREFIX_RE.sub("", str(font_name)).strip().strip('"').strip("'")
    if not cleaned:
        return None, "tiro"
    low = re.sub(r"[\s_\-]+", "", cleaned.lower())

    if any(tok in low for tok in ("courier", "nimbusmono", "consolas", "dejavusansmono", "liberationmono")):
        if "consolas" in low:
            return "Consolas", "cour"
        return "Courier New", "cour"
    if any(tok in low for tok in ("calibri", "carlito")):
        return "Calibri", "helv"
    if any(tok in low for tok in ("cambria", "caladea")):
        return "Cambria", "tiro"
    if "georgia" in low:
        return "Georgia", "tiro"
    if "verdana" in low:
        return "Verdana", "helv"
    if "tahoma" in low:
        return "Tahoma", "helv"
    if "segoe" in low:
        return "Segoe UI", "helv"
    if any(tok in low for tok in (
        "times", "nimbusrom", "liberationserif", "cmr", "cmbx", "cmti", "cmsl", "texgyreterm", "stix",
    )):
        return "Times New Roman", "tiro"
    if any(tok in low for tok in (
        "arial", "helvetica", "nimbussan", "liberationsans", "roboto", "noto", "dejavusans", "opensans",
    )):
        return "Arial", "helv"
    return cleaned, "tiro"


def _analyze_pdf_layout_lock(fitz_doc, max_sample_pages: int = 8) -> dict:
    """Measure word gaps, body font size, and glyph width ratios before building DOCX."""
    total = len(fitz_doc)
    if total <= 0:
        return {"median_font_size": 11.0, "line_separate_threshold": 6.5, "font_scale_pct": 100}

    step = max(1, total // max(1, max_sample_pages))
    sample_indices = list(range(0, total, step))[:max_sample_pages]

    font_sizes: list[float] = []
    word_gaps: list[float] = []
    width_ratios: list[float] = []

    for idx in sample_indices:
        try:
            page = fitz_doc[idx]
            raw = page.get_text("dict", flags=fitz.TEXT_PRESERVE_WHITESPACE)
        except Exception:
            continue
        for blk in raw.get("blocks", []):
            if blk.get("type") != 0:
                continue
            for ln in blk.get("lines", []):
                spans = [sp for sp in ln.get("spans", []) if (sp.get("text") or "").strip()]
                if not spans:
                    continue
                for sp in spans:
                    sz = float(sp.get("size") or 0.0)
                    if 6.0 <= sz <= 28.0:
                        font_sizes.append(sz)
                # Measure inline gaps inside justified/multi-span text lines
                for i in range(len(spans) - 1):
                    g = float(spans[i + 1]["bbox"][0]) - float(spans[i]["bbox"][2])
                    sz_ref = min(float(spans[i].get("size") or 11.0), float(spans[i + 1].get("size") or 11.0))
                    if 0.5 <= g <= max(14.0, sz_ref * 1.4):
                        word_gaps.append(g)
                # Measure empirical horizontal width density against base-14 equivalent
                if len(spans) == 1:
                    sp = spans[0]
                    txt = " ".join((sp.get("text") or "").split())
                    sz = float(sp.get("size") or 0.0)
                    pdf_w = float(sp["bbox"][2]) - float(sp["bbox"][0])
                    if len(txt) >= 18 and txt.count(" ") >= 3 and 7.0 <= sz <= 18.0 and pdf_w > 40.0:
                        _canon, base14 = _canonical_word_font(sp.get("font"))
                        try:
                            target_w = fitz.get_text_length(txt, fontname=base14, fontsize=sz)
                            if target_w > 1.0:
                                ratio = pdf_w / target_w
                                if 0.80 <= ratio <= 1.20:
                                    width_ratios.append(ratio)
                        except Exception:
                            pass

    font_sizes.sort()
    median_sz = font_sizes[len(font_sizes) // 2] if font_sizes else 11.0
    median_sz = max(8.0, min(14.0, median_sz))

    word_gaps.sort()
    p90_gap = word_gaps[min(len(word_gaps) - 1, int(len(word_gaps) * 0.9))] if word_gaps else 0.0
    locked_sep = max(6.5, min(14.0, max(median_sz * 0.85, p90_gap + 1.2)))

    font_scale_pct = 100
    if len(width_ratios) >= 5:
        width_ratios.sort()
        med_ratio = width_ratios[len(width_ratios) // 2]
        if 0.86 <= med_ratio < 0.985:
            font_scale_pct = max(93, min(98, int(round(med_ratio * 100))))

    return {
        "median_font_size": round(median_sz, 2),
        "line_separate_threshold": round(locked_sep, 2),
        "font_scale_pct": font_scale_pct,
    }


def _estimate_block_height_pt(block) -> float:
    before = max(0.0, float(getattr(block, "before_space", 0.0) or 0.0))
    after = max(0.0, float(getattr(block, "after_space", 0.0) or 0.0))
    if getattr(block, "is_table_block", False):
        tbl_h = sum(max(0.0, float(getattr(r, "height", 0.0) or 0.0)) for r in block)
        return before + after + tbl_h

    lines = getattr(block, "lines", None)
    rows = max(1, int(getattr(block, "row_count", 1) or 1))
    ls_type = getattr(block, "line_space_type", 1)
    ls = float(getattr(block, "line_space", 1.12) or 1.12)
    bbox_h = max(0.0, float(block.bbox[3]) - float(block.bbox[1])) if getattr(block, "bbox", None) else 0.0
    if ls_type == 0:
        content_h = max(bbox_h, ls * rows)
    else:
        max_sz = 11.0
        if lines:
            sizes = [
                float(getattr(sp, "size", 11.0) or 11.0)
                for ln in lines
                for sp in getattr(ln, "spans", [])
                if getattr(sp, "size", None)
            ]
            if sizes:
                max_sz = max(sizes)
        content_h = max(bbox_h, rows * max_sz * max(1.0, ls) * 1.15)
    return before + after + content_h


def _lock_parsed_page_vertical_budget(page) -> None:
    """Keep parsed blocks inside a single PDF page's vertical budget so trailing lines don't spill."""
    if not getattr(page, "finalized", False) or not getattr(page, "sections", None):
        return
    try:
        margin = getattr(page, "margin", (36.0, 36.0, 36.0, 36.0)) or (36.0, 36.0, 36.0, 36.0)
        top_m = min(float(margin[2]), 46.0) if len(margin) >= 3 else 40.0
        bottom_m = min(float(margin[3]), 42.0) if len(margin) >= 4 else 40.0
        usable_h = max(float(getattr(page, "height", 842.0) or 842.0) - top_m - bottom_m, 120.0)

        def _estimate_total() -> tuple[float, float]:
            total = 0.0
            gap_budget = 0.0
            for sec in page.sections:
                sb = max(0.0, float(getattr(sec, "before_space", 0.0) or 0.0))
                total += sb
                if sb > 4.0:
                    gap_budget += sb - 4.0
                col_heights = []
                for col in sec:
                    ch = 0.0
                    for blk in col.blocks:
                        ch += _estimate_block_height_pt(blk)
                        b_sp = max(0.0, float(getattr(blk, "before_space", 0.0) or 0.0))
                        a_sp = max(0.0, float(getattr(blk, "after_space", 0.0) or 0.0))
                        if b_sp > 4.0:
                            gap_budget += (b_sp - 4.0) / max(len(sec), 1)
                        if a_sp > 4.0:
                            gap_budget += (a_sp - 4.0) / max(len(sec), 1)
                    col_heights.append(ch)
                total += max(col_heights, default=0.0)
            return total, gap_budget

        est_h, gap_h = _estimate_total()
        target_h = usable_h * 0.96
        if est_h <= target_h:
            return

        overflow = est_h - target_h
        if gap_h > 1.0:
            shrink = max(0.35, 1.0 - min(0.65, overflow / gap_h))
            for sec in page.sections:
                if getattr(sec, "before_space", 0.0) > 4.0:
                    sec.before_space = round(4.0 + (sec.before_space - 4.0) * shrink, 1)
                for col in sec:
                    for blk in col.blocks:
                        if getattr(blk, "before_space", 0.0) > 4.0:
                            blk.before_space = round(4.0 + (blk.before_space - 4.0) * shrink, 1)
                        if getattr(blk, "after_space", 0.0) > 4.0:
                            blk.after_space = round(4.0 + (blk.after_space - 4.0) * shrink, 1)

        est_after_gaps, _ = _estimate_total()
        if est_after_gaps > usable_h * 0.97:
            for sec in page.sections:
                for col in sec:
                    for blk in col.blocks:
                        if not getattr(blk, "is_text_block", False):
                            continue
                        if int(getattr(blk, "row_count", 1) or 1) < 2:
                            continue
                        if getattr(blk, "line_space_type", 1) == 0:
                            cur_ls = float(getattr(blk, "line_space", 0.0) or 0.0)
                            if cur_ls > 8.0:
                                blk.line_space = round(max(cur_ls * 0.95, 8.0), 1)
                        else:
                            cur_ls = float(getattr(blk, "line_space", 1.1) or 1.1)
                            if cur_ls > 1.04:
                                blk.line_space = round(max(cur_ls * 0.95, 1.03), 2)
    except Exception:
        logger.debug("Skipping per-page vertical budget lock", exc_info=True)


def _canonicalize_rfonts_el(r_pr) -> bool:
    if r_pr is None:
        return False
    r_fonts = r_pr.find(qn("w:rFonts"))
    if r_fonts is None:
        return False
    changed = False
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        raw = r_fonts.get(qn(attr))
        if raw:
            canon, _ = _canonical_word_font(raw)
            if canon and canon != raw:
                r_fonts.set(qn(attr), canon)
                changed = True
    return changed


def _apply_horizontal_scale_to_rpr(r_pr, scale_pct: int) -> bool:
    if scale_pct >= 100 or r_pr is None:
        return False
    w_el = r_pr.find(qn("w:w"))
    target_val = str(scale_pct)
    if w_el is not None:
        if w_el.get(qn("w:val")) == target_val:
            return False
        w_el.set(qn("w:val"), target_val)
        return True
    w_el = OxmlElement("w:w")
    w_el.set(qn("w:val"), target_val)
    sz_el = r_pr.find(qn("w:sz"))
    if sz_el is not None:
        sz_el.addprevious(w_el)
    else:
        r_pr.append(w_el)
    return True


def _postprocess_pdf2docx_bytes(docx_bytes: bytes, font_scale_pct: int = 100) -> bytes:
    """Normalize fonts, Vietnamese NFC text, OOXML hyperlinks, word scale, and spacer bloat."""
    try:
        from docx.text.run import Run

        doc = Document(io.BytesIO(docx_bytes))
        changed = False

        # Canonicalize font names on styles as well as runs so Word/LibreOffice/Browser agree on metrics
        for st in doc.styles:
            st_rpr = st.element.find(qn("w:rPr"))
            if _canonicalize_rfonts_el(st_rpr):
                changed = True

        # Ensure default Normal style doesn't inject 8-10pt spacer gaps on empty section paragraphs
        if "Normal" in doc.styles:
            normal_pf = doc.styles["Normal"].paragraph_format
            if normal_pf.space_before != Pt(0):
                normal_pf.space_before = Pt(0)
                changed = True
            if normal_pf.space_after != Pt(0):
                normal_pf.space_after = Pt(0)
                changed = True

        # Keep margins tight enough that font-metric differences don't wrap edge words or overflow pages
        for sec in doc.sections:
            if sec.top_margin and sec.top_margin > Pt(48):
                sec.top_margin = Pt(46)
                changed = True
            if sec.bottom_margin and sec.bottom_margin > Pt(46):
                sec.bottom_margin = Pt(42)
                changed = True
            if sec.right_margin and sec.right_margin > Pt(24):
                sec.right_margin = sec.right_margin - Pt(4)
                changed = True

        def _compact_spacing(pf, cap_pt: float) -> None:
            nonlocal changed
            for attr in ("space_before", "space_after"):
                val = getattr(pf, attr, None)
                if val is not None and val.pt > cap_pt:
                    compressed = min(cap_pt, 14.0 + (val.pt - 14.0) * 0.35)
                    setattr(pf, attr, Pt(round(compressed, 1)))
                    changed = True

        def _all_paragraph_runs(p) -> list[Run]:
            return [Run(r_el, p) for r_el in p._p.xpath(".//w:r")]

        def _process_paragraphs(paragraphs, compress_large_gaps: bool) -> None:
            nonlocal changed
            for p in paragraphs:
                if _unwrap_nested_hyperlinks(p):
                    changed = True

                runs = _all_paragraph_runs(p)
                para_text_len = sum(len((r.text or "").strip()) for r in runs)
                apply_scale = font_scale_pct < 100 and para_text_len >= 16
                for run in runs:
                    r_pr = run._r.find(qn("w:rPr"))
                    if _canonicalize_rfonts_el(r_pr):
                        changed = True
                    if apply_scale and (run.text or "").strip():
                        r_pr_for_scale = run._r.get_or_add_rPr()
                        if _apply_horizontal_scale_to_rpr(r_pr_for_scale, font_scale_pct):
                            changed = True
                    if run.text:
                        cleaned = _clean_text_and_hyphens(run.text)
                        if cleaned != run.text:
                            run.text = cleaned
                            changed = True
                if len(runs) > 1 and _merge_cross_run_hyphens(runs):
                    changed = True

                p_xml = p._p.xml
                has_media = ("graphicData" in p_xml) or ("pict" in p_xml)
                has_text = bool("".join(p._p.itertext()).strip())
                if not has_text and not has_media:
                    pf = p.paragraph_format
                    has_sect = "sectPr" in p_xml
                    if pf.space_before != Pt(0):
                        pf.space_before = Pt(0)
                        changed = True
                    if has_sect:
                        cur_after = pf.space_after.pt if pf.space_after is not None else None
                        if cur_after is None:
                            pf.space_after = Pt(0)
                            changed = True
                        elif cur_after > 14.0:
                            pf.space_after = Pt(12.0)
                            changed = True
                        pf.line_spacing = Pt(1.0)
                        _set_paragraph_tiny_mark_height(p)
                        changed = True
                    else:
                        if pf.space_after is None or pf.space_after.pt > 12.0:
                            pf.space_after = Pt(6.0 if pf.space_after and pf.space_after.pt > 12.0 else 0.0)
                            changed = True
                        if pf.line_spacing is None or (hasattr(pf.line_spacing, "pt") and pf.line_spacing.pt > 8.0):
                            pf.line_spacing = Pt(2.0)
                            changed = True
                        _set_paragraph_tiny_mark_height(p)
                elif compress_large_gaps:
                    _compact_spacing(p.paragraph_format, 24.0)
                    ri = p.paragraph_format.right_indent
                    if ri is not None and Pt(0) < ri <= Pt(8):
                        p.paragraph_format.right_indent = Pt(0)
                        changed = True

        def _process_tables(tables) -> None:
            nonlocal changed
            for tbl in list(tables):
                if _is_empty_ghost_table(tbl):
                    parent = tbl._tbl.getparent()
                    if parent is not None:
                        parent.remove(tbl._tbl)
                        changed = True
                    continue
                for row in tbl.rows:
                    if row.height_rule == WD_ROW_HEIGHT.EXACTLY:
                        row.height_rule = WD_ROW_HEIGHT.AT_LEAST
                        changed = True
                    tr_xml = row._tr.xml
                    row_has_media = ("graphicData" in tr_xml) or ("pict" in tr_xml) or ("w:tbl" in row._tr.xpath("./w:tc//w:tbl") and True)
                    row_text_len = sum(len("".join(p._p.itertext()).strip()) for c in row.cells for p in c.paragraphs)
                    if not row_has_media and row_text_len <= 80 and row.height and row.height > Pt(34):
                        row.height = Pt(22)
                        changed = True
                    for cell in row.cells:
                        _process_paragraphs(cell.paragraphs, compress_large_gaps=False)
                        if cell.tables:
                            _process_tables(cell.tables)

        compress_gaps = len(doc.paragraphs) >= 6
        _process_paragraphs(doc.paragraphs, compress_large_gaps=compress_gaps)
        _process_tables(doc.tables)
        for sec in doc.sections:
            for hf in (sec.header, sec.footer, sec.first_page_header, sec.first_page_footer):
                if hf is not None:
                    _process_paragraphs(hf.paragraphs, compress_large_gaps=False)
                    _process_tables(hf.tables)

        if not changed:
            return docx_bytes
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()
    except Exception:
        logger.debug("Skipping DOCX post-processing pass", exc_info=True)
        return docx_bytes


def _normalize_docx_bytes_unicode(docx_bytes: bytes, font_scale_pct: int = 100) -> bytes:
    """Compose combining Vietnamese marks (NFD → NFC) and clean layout spacing."""
    return _postprocess_pdf2docx_bytes(docx_bytes, font_scale_pct=font_scale_pct)


def _convert_with_pdf2docx(
    pdf_bytes: bytes,
    total_pages: int,
    progress_callback: ProgressCallback | None = None,
) -> bytes | None:
    """Convert multi-page native PDF via pdf2docx with pre-conversion layout lock & SSE progress."""
    from pdf2docx import Converter

    _install_pdf2docx_section_hook()

    _emit_progress(
        progress_callback,
        12,
        f"Đang phân tích và khóa bố cục tài liệu ({total_pages} trang)...",
        None,
        total_pages,
    )

    cv = Converter(stream=pdf_bytes)
    try:
        cv.load_pages()
        layout_lock = _analyze_pdf_layout_lock(cv._fitz_doc)

        settings = dict(cv.default_settings)
        settings["multi_processing"] = False
        settings["ignore_page_error"] = True
        settings["delete_end_line_hyphen"] = True
        settings["page_margin_factor_top"] = 1.0
        settings["page_margin_factor_bottom"] = 1.0
        settings["line_break_width_ratio"] = 0.25
        settings["line_break_free_space_ratio"] = 0.45
        settings["line_separate_threshold"] = layout_lock["line_separate_threshold"]
        settings["min_section_height"] = 40.0

        _PDF2DOCX_TLS.preserve_two_columns = True
        try:
            cv.parse_document(**settings)
        finally:
            _PDF2DOCX_TLS.preserve_two_columns = False

        pages = [pg for pg in cv._pages if not pg.skip_parsing]
        num_pages = len(pages)
        if num_pages == 0:
            return None

        for idx, page in enumerate(pages, start=1):
            pct = 20 + int((idx / num_pages) * 54)
            _emit_progress(
                progress_callback,
                pct,
                f"Đang chuyển đổi bố cục trang {idx}/{num_pages}...",
                idx,
                total_pages,
            )
            try:
                _PDF2DOCX_TLS.preserve_two_columns = True
                try:
                    page.parse(**settings)
                finally:
                    _PDF2DOCX_TLS.preserve_two_columns = False
                _lock_parsed_page_vertical_budget(page)
            except Exception as exc:
                logger.warning("pdf2docx failed on page %s: %s", page.id + 1, exc)

        if not any(pg.finalized for pg in pages):
            return None

        docx_doc = Document()
        for idx, page in enumerate(pages, start=1):
            pct = 76 + int((idx / num_pages) * 18)
            _emit_progress(
                progress_callback,
                pct,
                f"Đang tạo trang Word {idx}/{num_pages}...",
                idx,
                total_pages,
            )
            rendered = False
            if page.finalized:
                try:
                    page.make_docx(docx_doc)
                    rendered = True
                except Exception as exc:
                    logger.warning("pdf2docx make_docx failed on page %s: %s", page.id + 1, exc)
            if not rendered:
                fitz_page = cv._fitz_doc.load_page(page.id)
                fallback_page = _parse_single_page_to_blocks(fitz_page, page.id)
                if idx == 1:
                    _configure_section(
                        docx_doc.sections[0],
                        fallback_page.get("width"),
                        fallback_page.get("height"),
                        1,
                    )
                else:
                    sec = docx_doc.add_section(WD_SECTION.NEW_PAGE)
                    _configure_section(
                        sec,
                        fallback_page.get("width"),
                        fallback_page.get("height"),
                        1,
                    )
                _append_page_blocks_to_doc(
                    docx_doc,
                    fallback_page,
                    is_first_page=True,
                    current_cols=1,
                    current_size=(fallback_page.get("width"), fallback_page.get("height")),
                )

        out = io.BytesIO()
        docx_doc.save(out)
        data = out.getvalue()
        if not data:
            return None

        _emit_progress(progress_callback, 96, "Đang chuẩn hóa font và ký tự tiếng Việt...", total_pages, total_pages)
        return _normalize_docx_bytes_unicode(data, font_scale_pct=layout_lock["font_scale_pct"])
    finally:
        try:
            cv.close()
        except Exception:
            pass
        gc.collect()


# ── public entry point ────────────────────────────────────────────────────────

def convert_pdf_bytes_to_docx_bytes(
    pdf_bytes: bytes,
    progress_callback: ProgressCallback | None = None,
) -> bytes:
    if not pdf_bytes:
        raise ValueError("File PDF trống.")
    if not pdf_bytes.lstrip().startswith(b"%PDF-"):
        raise ValueError("File tải lên không phải là PDF hợp lệ.")

    _emit_progress(progress_callback, 6, "Đang kiểm tra định dạng và số trang PDF...", None, None)

    pdf_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        if pdf_doc.needs_pass:
            raise ValueError("File PDF được bảo vệ bằng mật khẩu. Vui lòng mở khóa file trước khi chuyển đổi.")
        page_count = len(pdf_doc)
        if page_count == 0:
            raise ValueError("File PDF không có trang nào.")

        scanned_pages = 0
        for idx in range(page_count):
            needs_ocr, _raw, _cov = _page_needs_ocr(pdf_doc.load_page(idx))
            if needs_ocr:
                scanned_pages += 1
    except fitz.FileDataError as exc:
        raise ValueError("File PDF bị hỏng hoặc không thể đọc được.") from exc
    finally:
        pdf_doc.close()

    is_scanned_document = scanned_pages > 0 and scanned_pages >= max(1, (page_count + 1) // 2)

    # 1. Native / mixed-layout PDFs (any page count) → pdf2docx preserves
    # multi-page margins, columns, tables, headers/footers, and floating images.
    if not is_scanned_document:
        try:
            data = _convert_with_pdf2docx(pdf_bytes, page_count, progress_callback=progress_callback)
            if data:
                return data
        except ValueError:
            raise
        except Exception as exc:
            logger.warning("pdf2docx failed (%s); falling back to block layout builder", exc)

    # 2. Scanned PDFs (offline Tesseract/RapidOCR) or pdf2docx fallback.
    try:
        blocks_data = parse_pdf_to_blocks(pdf_bytes, progress_callback=progress_callback)
        return build_docx_from_blocks(blocks_data, progress_callback=progress_callback)
    except ValueError:
        raise
    except fitz.FileDataError as exc:
        raise ValueError("File PDF bị hỏng hoặc không thể đọc được.") from exc
    except Exception:
        logger.exception("Layout-preserving PDF to Word conversion failed; using plain-text fallback")
        return build_plain_text_docx(pdf_bytes)


def build_plain_text_docx(pdf_bytes: bytes) -> bytes:
    """Fallback converter that preserves scanned pages instead of placeholders."""
    pdf_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    doc = Document()

    for section in doc.sections:
        section.top_margin = Inches(1.0)
        section.bottom_margin = Inches(1.0)
        section.left_margin = Inches(1.18)
        section.right_margin = Inches(1.18)

    normal = doc.styles["Normal"]
    normal.font.name = "Times New Roman"
    normal.font.size = Pt(12)

    for page_index, page in enumerate(pdf_doc):
        if page_index:
            doc.add_page_break()

        text = _clean_text(page.get_text("text")).strip()
        if text:
            for line in text.splitlines():
                p = doc.add_paragraph(line)
                for run in p.runs:
                    run.font.name = "Times New Roman"
                    run.font.size = Pt(12)
        else:
            pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5), alpha=False)
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_after = Pt(0)
            p.add_run().add_picture(io.BytesIO(pix.tobytes("png")), width=Inches(5.8))

    pdf_doc.close()
    out = io.BytesIO()
    doc.save(out)
    out.seek(0)
    return out.read()
