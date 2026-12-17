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
_PDF2DOCX_ORIG_SPANS_RESTORE = None
_PDF2DOCX_ORIG_TEXTBLOCK_PARSE_ALIGNMENT = None
_PDF2DOCX_ORIG_TEXTBLOCK_PARSE_HSPACE = None
_PDF2DOCX_ORIG_LINE_MAKE_DOCX = None
_PDF2DOCX_ORIG_BLOCKS_CLEAN_UP = None
_PDF2DOCX_ORIG_JOIN_LINES_VERT = None
_PDF2DOCX_ORIG_CREATE_SECTION = None
_PDF2DOCX_ORIG_IS_SIMPLE_STRUCTURE = None
_PDF2DOCX_ORIG_INNER_BORDERS = None
_PDF2DOCX_ORIG_COLLECT_STREAM_LINES = None

_HYPHEN_WRAP_RE = re.compile(
    r"([A-Za-zÀ-ỹ]{2,})-(?:\u00ad|\s)+(?!(?:and|or|to|for|of|in)\b)([a-zà-ỹ]{2,})"
)

_MARKER_SPACE_RE = re.compile(
    r"^(\[\d{1,3}\]|\d{1,3}\))(?=[A-Za-zÀ-ỹ0-9\"\(])"
)
_SECTION_DOT_SPACE_RE = re.compile(
    r"^([A-Z]\.)(?=[A-ZÀ-Ỹ][A-Za-zÀ-ỹ])"
)


def _is_page_background_shape(el, x0_bound: float, x1_bound: float, page_height: float) -> bool:
    bbox = getattr(el, "bbox", None)
    if not bbox:
        return False
    page_w = max(x1_bound - x0_bound, 1.0)
    el_w = max(bbox[2] - bbox[0], 0.0)
    el_h = max(bbox[3] - bbox[1], 0.0)
    if el_w >= page_w * 0.88 and el_h >= page_height * 0.72:
        return True
    # Ignore perimeter frame strokes touching the raw page edge (causes negative before_space)
    if el_h <= 4.0 and el_w >= page_w * 0.80 and (bbox[1] <= 2.0 or bbox[3] >= page_height - 2.0):
        return True
    if el_w <= 4.0 and el_h >= page_height * 0.70 and (bbox[0] <= 2.0 or bbox[2] >= x1_bound + 40.0):
        return True
    return False


def _merge_y_intervals(intervals: list[tuple[float, float]], pad: float = 0.0) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted((min(a, b) - pad, max(a, b) + pad) for a, b in intervals)
    merged = [ordered[0]]
    for y0, y1 in ordered[1:]:
        prev_y0, prev_y1 = merged[-1]
        if y0 <= prev_y1:
            merged[-1] = (prev_y0, max(prev_y1, y1))
        else:
            merged.append((y0, y1))
    return merged


def _intervals_overlap_length(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    i = j = 0
    total = 0.0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if hi > lo:
            total += hi - lo
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return total


def _find_dominant_two_column_gutter(
    elements: list,
    x0_bound: float,
    x1_bound: float,
    page_height: float,
) -> float | None:
    """Detect a 2-column vertical corridor by direct Y-projection (immune to staggered row chaining)."""
    page_w = max(x1_bound - x0_bound, 1.0)
    active_els = [
        el
        for el in elements
        if getattr(el, "bbox", None)
        and (el.bbox[2] - el.bbox[0]) > 0.5
        and not _is_page_background_shape(el, x0_bound, x1_bound, page_height)
    ]
    if len(active_els) < 4:
        return None

    # Gather candidate gutter midpoints around the central corridor (36%..64% of usable width)
    min_gx = x0_bound + page_w * 0.36
    max_gx = x0_bound + page_w * 0.64
    probe_xs: set[float] = set()
    for step_x in range(int(x0_bound + page_w * 0.42), int(x0_bound + page_w * 0.58) + 1, 4):
        probe_xs.add(float(step_x))
    for el in active_els:
        if min_gx <= el.bbox[2] + 3.0 <= max_gx:
            probe_xs.add(round(el.bbox[2] + 3.0, 1))
        if min_gx <= el.bbox[0] - 3.0 <= max_gx:
            probe_xs.add(round(el.bbox[0] - 3.0, 1))
    probe_xs.add(round(x0_bound + page_w * 0.5, 1))

    best_score = None
    best_split = None
    center_x = x0_bound + page_w * 0.5

    for gx in sorted(probe_xs):
        left_els = [el for el in active_els if el.bbox[2] <= gx]
        right_els = [el for el in active_els if el.bbox[0] >= gx]
        if len(left_els) < 2 or len(right_els) < 2:
            continue

        # Measure column horizontal spread on real content (ignore thin vertical border strokes)
        left_content = [el for el in left_els if (el.bbox[2] - el.bbox[0]) > 4.0]
        right_content = [el for el in right_els if (el.bbox[2] - el.bbox[0]) > 4.0]
        if len(left_content) < 2 or len(right_content) < 2:
            continue
        left_span_x = max(el.bbox[2] for el in left_content) - min(el.bbox[0] for el in left_content)
        right_span_x = max(el.bbox[2] for el in right_content) - min(el.bbox[0] for el in right_content)
        if left_span_x < page_w * 0.16 or right_span_x < page_w * 0.16:
            continue

        crossing_els = [
            el
            for el in active_els
            if el.bbox[0] < gx and el.bbox[2] > gx
        ]
        # Full-width banners/titles/dividers plus paired horizontal table rules that bracket
        # a multi-column table across gx belong to 1-col bands, NOT 2-col prose columns.
        cross_intervals = [
            (el.bbox[1], el.bbox[3])
            for el in crossing_els
            if (el.bbox[2] - el.bbox[0]) > page_w * 0.24
        ]
        cross_strokes = sorted(
            (
                el
                for el in crossing_els
                if (el.bbox[3] - el.bbox[1]) <= 4.0 and (el.bbox[2] - el.bbox[0]) >= page_w * 0.24
            ),
            key=lambda st: (st.bbox[1], st.bbox[0]),
        )
        if len(cross_strokes) >= 2:
            grp_y0, grp_y1 = cross_strokes[0].bbox[1], cross_strokes[0].bbox[3]
            for st in cross_strokes[1:]:
                if st.bbox[1] - grp_y1 <= 180.0:
                    grp_y1 = max(grp_y1, st.bbox[3])
                else:
                    if grp_y1 - grp_y0 >= 14.0:
                        cross_intervals.append((grp_y0, grp_y1))
                    grp_y0, grp_y1 = st.bbox[1], st.bbox[3]
            if grp_y1 - grp_y0 >= 14.0:
                cross_intervals.append((grp_y0, grp_y1))

        cross_y = _merge_y_intervals(cross_intervals, pad=2.0)

        def _non_crossed(items):
            kept = []
            for el in items:
                ym = (el.bbox[1] + el.bbox[3]) / 2.0
                if not any(cy0 <= ym <= cy1 for cy0, cy1 in cross_y):
                    kept.append((el.bbox[1], el.bbox[3]))
            return kept

        left_non_crossed = _non_crossed(left_content)
        right_non_crossed = _non_crossed(right_content)
        if len(left_non_crossed) < 2 or len(right_non_crossed) < 2:
            continue
        left_y = _merge_y_intervals(left_non_crossed, pad=2.0)
        right_y = _merge_y_intervals(right_non_crossed, pad=2.0)
        overlap_h = _intervals_overlap_length(left_y, right_y)
        if overlap_h < 28.0:
            continue

        # Reject candidate gutters that slice through narrow/off-center text or borders inside the overlap zone
        ov_y0 = max(left_y[0][0], right_y[0][0])
        ov_y1 = min(left_y[-1][1], right_y[-1][1])
        slices_cell = any(
            ov_y0 <= ((el.bbox[1] + el.bbox[3]) / 2.0) <= ov_y1
            and not any(cy0 <= ((el.bbox[1] + el.bbox[3]) / 2.0) <= cy1 for cy0, cy1 in cross_y)
            for el in crossing_els
        )
        if slices_cell:
            continue

        # Prefer wider clearance between left and right columns near page center
        max_l = max(el.bbox[2] for el in left_els)
        min_r = min(el.bbox[0] for el in right_els)
        corridor_bonus = max(0.0, min(20.0, min_r - max_l))
        score = overlap_h + corridor_bonus * 2.0 - len(crossing_els) * 1.5 - abs(gx - center_x) * 0.35
        if best_score is None or score > best_score:
            best_score = score
            best_split = round(gx, 1)

    return best_split


def _parse_section_preserving_columns(raw_page, **settings):
    """Keep 2-column prose & right/left-column tables separated without row-chaining collapse."""
    from pdf2docx.common.Collection import Collection
    from pdf2docx.layout.Column import Column
    from pdf2docx.layout.Section import Section

    x0_bound, y0_bound, x1_bound, _ = raw_page.working_bbox
    elements = Collection()
    elements.extend(raw_page.blocks)
    elements.extend(raw_page.shapes)
    if not elements:
        return []

    page_w = max(x1_bound - x0_bound, 1.0)
    page_h = max(float(getattr(raw_page, "height", 0.0) or 0.0), 1.0)
    active_els = [
        el
        for el in elements
        if getattr(el, "bbox", None) and not _is_page_background_shape(el, x0_bound, x1_bound, page_h)
    ]
    split_x = _find_dominant_two_column_gutter(active_els, x0_bound, x1_bound, page_h)
    if split_x is None:
        return _PDF2DOCX_ORIG_PARSE_SECTION(raw_page, **settings)

    # Earliest Y where left and right columns actually coexist side-by-side;
    # any centered header line straddling split_x above this belongs to 1-col header, never Col 1.
    left_cands = [el for el in active_els if el.bbox[2] <= split_x - 3.0 and (el.bbox[2] - el.bbox[0]) > 4.0]
    right_cands = [el for el in active_els if el.bbox[0] >= split_x + 3.0 and (el.bbox[2] - el.bbox[0]) > 4.0]
    first_two_col_y = page_h
    for le in left_cands:
        for re_el in right_cands:
            if min(le.bbox[3], re_el.bbox[3]) - max(le.bbox[1], re_el.bbox[1]) >= 4.0:
                first_two_col_y = min(first_two_col_y, min(le.bbox[1], re_el.bbox[1]))

    def _is_spanning_element(el) -> bool:
        x0, _y0, x1, y1 = el.bbox
        w = x1 - x0
        if w > page_w * 0.28 and x0 < split_x - 6.0 and x1 > split_x + 6.0:
            return True
        # Centered author/affiliation/email line straddling center (including narrow wrapped lines above body)
        mid = (x0 + x1) / 2.0
        if abs(mid - split_x) <= 32.0 and x0 < split_x - 4.0 and x1 > split_x + 4.0:
            if w > page_w * 0.18 or y1 <= first_two_col_y + 2.0:
                return True
        return False

    crossing_els = [el for el in active_els if _is_spanning_element(el)]
    non_crossing_els = [el for el in active_els if el not in crossing_els]

    # Build contiguous Y-bands of spanning (1-col) elements so non-crossing elements
    # strictly between two crossing bands form one clean 2-column section.
    crossing_bands = _merge_y_intervals([(el.bbox[1], el.bbox[3]) for el in crossing_els], pad=1.5)

    # Also treat tiny elements trapped vertically inside a crossing band (same line) as part of that 1-col band
    band_buckets: list[tuple[str, float, float, list]] = []
    for by0, by1 in crossing_bands:
        band_els = [el for el in crossing_els if el.bbox[1] >= by0 - 2.0 and el.bbox[3] <= by1 + 2.0]
        band_buckets.append(("cross", by0, by1, band_els))

    between_buckets: list[list] = [[] for _ in range(len(band_buckets) + 1)]
    for el in sorted(non_crossing_els, key=lambda e: (e.bbox[1], e.bbox[0])):
        ym = (el.bbox[1] + el.bbox[3]) / 2.0
        placed = False
        for bi, (_kind, by0, by1, b_els) in enumerate(band_buckets):
            if by0 <= ym <= by1:
                b_els.append(el)
                placed = True
                break
            if ym < by0:
                between_buckets[bi].append(el)
                placed = True
                break
        if not placed:
            between_buckets[-1].append(el)

    ordered_groups: list[tuple[int, Collection]] = []
    for bi in range(len(band_buckets) + 1):
        if between_buckets[bi]:
            col_els = Collection(between_buckets[bi])
            left_els = [el for el in col_els if (el.bbox[0] + el.bbox[2]) / 2.0 < split_x]
            right_els = [el for el in col_els if (el.bbox[0] + el.bbox[2]) / 2.0 >= split_x]
            if left_els and right_els:
                ordered_groups.append((2, col_els))
            else:
                # Single-sided block inside 2-col corridor (e.g., narrow column continuing at page edge)
                ordered_groups.append((2 if (right_els and not left_els) else 1, col_els))
        if bi < len(band_buckets) and band_buckets[bi][3]:
            ordered_groups.append((1, Collection(band_buckets[bi][3])))

    sections = []
    y_ref = y0_bound
    min_sec_h = float(settings.get("min_section_height", 20.0))

    for num_col, sec_elements in ordered_groups:
        if not sec_elements:
            continue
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
                y_ref = max(c1.bbox[3], c2.bbox[3])
                continue
            elif right_els and (right_els.bbox[3] - right_els.bbox[1]) >= min_sec_h:
                c1 = Column().update_bbox((x0_bound, right_els.bbox[1], split_x, right_els.bbox[1] + 1.0))
                c2 = Column().update_bbox((split_x, right_els.bbox[1], x1_bound, right_els.bbox[3]))
                c2.add_elements(right_els)
                sec = Section(space=0, columns=[c1, c2])
                sec.before_space = round(max(right_els.bbox[1] - y_ref, 0.0), 1)
                sections.append(sec)
                y_ref = c2.bbox[3]
                continue

        if sections and sections[-1].num_cols == 1:
            column = sections[-1][0]
            column.union_bbox(sec_elements)
            column.add_elements(sec_elements)
            y_ref = column.bbox[3]
        else:
            sec = raw_page._create_section(1, sec_elements, (x0_bound, x1_bound), y_ref)
            if sec:
                sec.before_space = round(max(float(getattr(sec, "before_space", 0.0) or 0.0), 0.0), 1)
                sections.append(sec)
                y_ref = sec[-1].bbox[3]

    return sections


def _split_line_at_wide_gaps(line) -> list:
    """Split a horizontal pdf2docx Line whenever PyMuPDF glued two columns/cells across a wide gap."""
    from pdf2docx.image.ImageSpan import ImageSpan
    from pdf2docx.text.Line import Line
    from pdf2docx.text.TextSpan import TextSpan

    if not getattr(line, "is_horizontal_text", True) or not getattr(line, "spans", None):
        return [line]
    spans = list(line.spans)
    if any(isinstance(sp, ImageSpan) for sp in spans):
        return [line]

    segments: list[list[TextSpan]] = [[]]

    def _finish_span_clone(orig_span: TextSpan, chars_subset: list) -> TextSpan:
        raw_sp = orig_span.store()
        raw_sp.pop("chars", None)
        raw_sp["text"] = ""
        cloned = TextSpan(raw_sp)
        cloned.chars = list(chars_subset)
        if cloned.chars:
            cloned.update_bbox(cloned.cal_bbox())
        return cloned

    for sp in spans:
        if not isinstance(sp, TextSpan):
            segments[-1].append(sp)
            continue
        chars = list(getattr(sp, "chars", None) or [])
        ref_sz = max(float(getattr(sp, "size", 10.0) or 10.0), 6.0)
        split_thresh = max(19.0, ref_sz * 2.0)

        if segments[-1]:
            prev_sp = segments[-1][-1]
            if isinstance(prev_sp, TextSpan) and (float(sp.bbox[0]) - float(prev_sp.bbox[2])) >= split_thresh:
                segments.append([])

        if len(chars) < 2:
            if (sp.text or "").strip():
                segments[-1].append(sp)
            continue

        # Walk non-space char runs inside a single TextSpan to split on wide visual jumps
        nonspace_chunks: list[list] = [[]]
        last_vis_char = None
        for ch in chars:
            if ch.c.isspace():
                if nonspace_chunks[-1]:
                    nonspace_chunks[-1].append(ch)
                continue
            if last_vis_char is not None:
                gap = float(ch.bbox[0]) - float(last_vis_char.bbox[2])
                if gap >= split_thresh:
                    # Trim trailing whitespace from previous chunk before splitting
                    while nonspace_chunks[-1] and nonspace_chunks[-1][-1].c.isspace():
                        nonspace_chunks[-1].pop()
                    if nonspace_chunks[-1]:
                        nonspace_chunks.append([])
            nonspace_chunks[-1].append(ch)
            last_vis_char = ch

        while nonspace_chunks and not nonspace_chunks[-1]:
            nonspace_chunks.pop()
        if not nonspace_chunks:
            continue
        if len(nonspace_chunks) == 1:
            segments[-1].append(sp)
        else:
            for ci, ch_group in enumerate(nonspace_chunks):
                if ci > 0 and segments[-1]:
                    segments.append([])
                cloned = _finish_span_clone(sp, ch_group)
                if cloned.text.strip():
                    segments[-1].append(cloned)

    non_empty_segs = [seg for seg in segments if seg]
    if len(non_empty_segs) <= 1:
        return [line]

    result_lines = []
    for seg in non_empty_segs:
        new_ln = Line()
        new_ln.wmode = getattr(line, "wmode", 0)
        new_ln.dir = list(getattr(line, "dir", [1.0, 0.0]))
        for s in seg:
            new_ln.spans.append(s)
        new_ln.update_bbox(new_ln.spans.bbox)
        result_lines.append(new_ln)
    return result_lines


def _append_space_to_text_span(span, bbox: tuple[float, float, float, float] | None = None) -> None:
    from pdf2docx.text.Char import Char

    txt = span.text
    if txt.endswith((" ", "\t", "\u00a0")):
        return
    if span.chars:
        last_bbox = span.chars[-1].bbox
        sp_bbox = bbox or (last_bbox[2], last_bbox[1], last_bbox[2] + 2.0, last_bbox[3])
        span.chars.append(Char({"c": " ", "bbox": sp_bbox}))
    else:
        span._text = txt + " "


def _is_unicode_word_or_end_punct(ch: str) -> bool:
    if not ch or ch.isspace():
        return False
    return ch.isalnum() or (ch in ",.;:!?)]}/\"'\u2019\u201d%")


def _is_unicode_word_or_start_punct(ch: str) -> bool:
    if not ch or ch.isspace():
        return False
    return ch.isalnum() or (ch in "([{\"'`\u2018\u201c/+-~")


def _install_pdf2docx_section_hook() -> None:
    global _PDF2DOCX_ORIG_PARSE_SECTION, _PDF2DOCX_ORIG_ADJUST_LAST_WORD, _PDF2DOCX_ORIG_PARSE_LINE_BREAK, _PDF2DOCX_ORIG_SPANS_RESTORE, _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_ALIGNMENT, _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_HSPACE, _PDF2DOCX_ORIG_LINE_MAKE_DOCX, _PDF2DOCX_ORIG_BLOCKS_CLEAN_UP, _PDF2DOCX_ORIG_JOIN_LINES_VERT, _PDF2DOCX_ORIG_CREATE_SECTION, _PDF2DOCX_ORIG_IS_SIMPLE_STRUCTURE, _PDF2DOCX_ORIG_INNER_BORDERS, _PDF2DOCX_ORIG_COLLECT_STREAM_LINES
    with _PDF2DOCX_HOOK_LOCK:
        if _PDF2DOCX_ORIG_PARSE_SECTION is None:
            from pdf2docx.page.RawPage import RawPage

            _PDF2DOCX_ORIG_PARSE_SECTION = RawPage.parse_section
            _PDF2DOCX_ORIG_CREATE_SECTION = RawPage._create_section

            def _dispatch_parse_section(self, **settings):
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    return _parse_section_preserving_columns(self, **settings)
                return _PDF2DOCX_ORIG_PARSE_SECTION(self, **settings)

            def _dispatch_create_section(num_col: int, elements, h_range: tuple, y_ref: float):
                sec = _PDF2DOCX_ORIG_CREATE_SECTION(num_col, elements, h_range, y_ref)
                if sec is not None and float(getattr(sec, "before_space", 0.0) or 0.0) < 0.0:
                    sec.before_space = 0.0
                return sec

            RawPage.parse_section = _dispatch_parse_section
            RawPage._create_section = staticmethod(_dispatch_create_section)

        if _PDF2DOCX_ORIG_BLOCKS_CLEAN_UP is None:
            from pdf2docx.layout.Blocks import Blocks
            from pdf2docx.text.Line import Line as _Line
            from pdf2docx.text.TextBlock import TextBlock as _TB

            _PDF2DOCX_ORIG_BLOCKS_CLEAN_UP = Blocks.clean_up
            _PDF2DOCX_ORIG_JOIN_LINES_VERT = Blocks._join_lines_vertically

            def _dispatch_blocks_clean_up(self, float_image_ignorable_gap: float, line_overlap_threshold: float):
                res = _PDF2DOCX_ORIG_BLOCKS_CLEAN_UP(self, float_image_ignorable_gap, line_overlap_threshold)
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False) and self._instances:
                    expanded = []
                    changed_split = False
                    for item in self._instances:
                        if isinstance(item, _Line):
                            parts = _split_line_at_wide_gaps(item)
                            if len(parts) > 1:
                                changed_split = True
                            expanded.extend(parts)
                        else:
                            expanded.append(item)
                    if changed_split:
                        self.reset(expanded)
                return res

            def _dispatch_join_lines_vertically(self, max_line_spacing_ratio: float):
                if not getattr(_PDF2DOCX_TLS, "preserve_two_columns", False) or not self._instances:
                    return _PDF2DOCX_ORIG_JOIN_LINES_VERT(self, max_line_spacing_ratio)

                idx0, idx1 = (1, 3) if self.is_horizontal_text else (0, 2)

                def _v_bdy(blk):
                    b = blk.bbox
                    return b[idx0], b[idx1]

                def _line_h(line):
                    span = max(line.spans, key=lambda s: len(s.text))
                    h = span.bbox.height if line.is_horizontal_text else span.bbox.width
                    return round(h, 2)

                # Ignore negative horizontal-same-row overlaps (<-2pt) when computing vertical line spacing!
                distances = []
                row_tops_bottoms = []
                for blk in self._instances:
                    if not isinstance(blk, _Line):
                        continue
                    y0, y1 = _v_bdy(blk)
                    if row_tops_bottoms and blk.in_same_row(row_tops_bottoms[-1][2]):
                        prev_y0, prev_y1, prev_ln = row_tops_bottoms[-1]
                        row_tops_bottoms[-1] = (min(prev_y0, y0), max(prev_y1, y1), prev_ln)
                    else:
                        row_tops_bottoms.append((y0, y1, blk))

                for k in range(1, len(row_tops_bottoms)):
                    d = round(row_tops_bottoms[k][0] - row_tops_bottoms[k - 1][1], 2)
                    if d >= -2.5:
                        distances.append(d)

                ref_dis = max(distances, key=distances.count) if distances else 0.0

                blocks = []
                lines = []

                def close_tb():
                    if not lines:
                        return
                    tb = _TB()
                    tb.add(lines)
                    blocks.append(tb)
                    lines.clear()

                for blk in self._instances:
                    if blk.__class__.__name__ == "TableBlock":
                        close_tb()
                        blocks.append(blk)
                    else:
                        ref_line = lines[-1] if lines else None
                        if not ref_line or ref_line.in_same_row(blk):
                            start_new = False
                        elif blk.image_spans or ref_line.image_spans:
                            start_new = True
                        else:
                            # Compare vertical gap against the physical row's vertical baseline range
                            cur_row_lines = [ln for ln in lines if ln.in_same_row(ref_line)]
                            row_y1 = max(_v_bdy(ln)[1] for ln in cur_row_lines)
                            v_dist = round(_v_bdy(blk)[0] - row_y1, 2)

                            def _row_meta(r_lines):
                                txt_parts = []
                                bold_chars = 0
                                italic_chars = 0
                                total_chars = 0
                                has_math_font = False
                                for rl in r_lines:
                                    for sp in getattr(rl, "spans", []):
                                        t = (getattr(sp, "text", "") or "").strip()
                                        if not t:
                                            continue
                                        txt_parts.append(t)
                                        n_ch = len(t)
                                        total_chars += n_ch
                                        fn = (getattr(sp, "font", "") or "").lower()
                                        flags = int(getattr(sp, "flags", 0) or 0)
                                        if (flags & 16) or "bold" in fn or "cmbx" in fn:
                                            bold_chars += n_ch
                                        if (flags & 2) or "italic" in fn or "oblique" in fn or "cmti" in fn:
                                            italic_chars += n_ch
                                        if "math" in fn or "symbol" in fn or "cmmi" in fn or "cmsy" in fn:
                                            has_math_font = True
                                full_t = " ".join(txt_parts).strip()
                                all_bold = total_chars > 0 and bold_chars >= total_chars * 0.85
                                all_italic = total_chars > 0 and italic_chars >= total_chars * 0.85
                                return full_t, all_bold, all_italic, has_math_font

                            cur_t, cur_bold, cur_ital, cur_math = _row_meta(cur_row_lines)
                            nxt_t, nxt_bold, nxt_ital, nxt_math = _row_meta([blk])
                            cur_lh = _line_h(ref_line)
                            nxt_lh = _line_h(blk)

                            caption_start = bool(re.match(r"^(?:Fig\.?|Figure|TABLE|Hình|Bảng)\s*[\dIVX]+[\.\:]?\s*", nxt_t, re.I))
                            cur_was_caption = any(
                                re.match(r"^(?:Fig\.?|Figure|TABLE|Hình|Bảng)\s*[\dIVX]+", " ".join(getattr(ln, "text", "").split()), re.I)
                                for ln in lines[:2]
                            ) and cur_ital
                            bracket_ref_start = bool(
                                re.match(r"^\[\d{1,3}\]\s+[A-ZÀ-Ỹ\"\(]", nxt_t)
                                and re.search(r"[\.!\?:\)\"”]\s*$", cur_t)
                            )
                            num_paren_item_start = bool(re.match(r"^\d{1,3}\)\s*[A-ZÀ-Ỹ\"\(]", nxt_t))
                            nxt_item_start = bool(
                                bracket_ref_start
                                or num_paren_item_start
                                or re.match(r"^(?:[A-Z]\.(?=[A-ZÀ-Ỹ][a-zà-ỹ]{1,}|\s+[A-ZÀ-Ỹ])|[IVX]+\.\s+[A-Z0-9]|[•\-–]\s+)", nxt_t)
                            )
                            cur_is_heading = bool(
                                re.match(r"^(?:[IVX]+\.\s+[A-Z0-9]|[A-Z]\.\s+[A-Z]|TABLE\s+[IVX\d]+)", cur_t)
                                or (len(cur_t) >= 4 and cur_t.isupper() and any(ch.isalpha() for ch in cur_t))
                            )
                            nxt_is_heading_cont = bool(
                                (nxt_bold and cur_bold)
                                or (cur_t.isupper() and nxt_t.isupper() and any(ch.isalpha() for ch in nxt_t))
                            )
                            math_start = bool(
                                cur_t.endswith(":")
                                and (nxt_math or ("=" in nxt_t and any(op in nxt_t for op in ("(", "∑", "√", "‖", "/"))) or re.search(r"\(\d+\)\s*$", nxt_t))
                            )
                            affiliation_break = bool(
                                not cur_ital
                                and nxt_ital
                                and re.match(r"^(?:[¹²³⁴⁵\*]|[1-5](?=[A-ZÀ-Ỹ]))", nxt_t)
                            )
                            heading_break = (
                                caption_start
                                or (cur_was_caption and not nxt_ital)
                                or nxt_item_start
                                or affiliation_break
                                or math_start
                                or (cur_math and not nxt_math and not nxt_t.startswith(("where", "with", "‖")))
                                or (cur_is_heading and not nxt_is_heading_cont)
                            )

                            same_heading_style = (
                                abs(cur_lh - nxt_lh) <= 2.0
                                and (
                                    (cur_bold and nxt_bold)
                                    or (cur_ital and nxt_ital)
                                    or (cur_t.isupper() and nxt_t.isupper())
                                )
                            )
                            allowed_gap = max(ref_dis + 1.2, cur_lh * 0.34) if same_heading_style else (ref_dis + 1.2)
                            if heading_break:
                                start_new = True
                            elif v_dist <= allowed_gap and (ref_dis <= max_line_spacing_ratio * cur_lh or same_heading_style):
                                start_new = False
                            else:
                                start_new = True
                        if start_new:
                            close_tb()
                        lines.append(blk)

                close_tb()
                return blocks

            Blocks.clean_up = _dispatch_blocks_clean_up
            Blocks._join_lines_vertically = _dispatch_join_lines_vertically

        if _PDF2DOCX_ORIG_COLLECT_STREAM_LINES is None:
            from pdf2docx.common import constants as _csl_const
            from pdf2docx.common.share import rgb_value as _csl_rgb_value
            from pdf2docx.layout.Blocks import Blocks as _CSLBlocks
            from pdf2docx.table.Cell import Cell as _CSLCell
            from pdf2docx.text.Line import Line as _CSLLine
            from pdf2docx.text.Lines import Lines as _CSLLines

            _PDF2DOCX_ORIG_COLLECT_STREAM_LINES = _CSLBlocks.collect_stream_lines

            def _dispatch_collect_stream_lines(self, potential_shadings: list, line_separate_threshold: float, **kwargs):
                if not getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    return _PDF2DOCX_ORIG_COLLECT_STREAM_LINES(
                        self, potential_shadings, line_separate_threshold, **kwargs
                    )

                rows = self.group_by_rows(text_direction=not self.is_mix_text)
                if not rows:
                    return []

                def sub_line(block):
                    return block if isinstance(block, _CSLLine) else _CSLLine().update_bbox(block.outer_bbox)

                white_rgb = _csl_rgb_value([1, 1, 1])
                shadings_exclude_white = [
                    shape for shape in potential_shadings if not shape.is_determined and shape.color != white_rgb
                ]

                def contained_in_shadings(block):
                    return any(sh.contains(block, threshold=_csl_const.FACTOR_MOST) for sh in shadings_exclude_white)

                cell_layout = isinstance(self.parent, _CSLCell)
                flow_flags = [
                    r.is_flow_layout(line_separate_threshold, cell_layout=cell_layout)
                    for r in rows
                ]

                res = []
                table_lines = []

                def close_table():
                    if not table_lines:
                        return
                    res.append(_CSLLines(table_lines))
                    table_lines.clear()

                ref_pos = rows[0].bbox.y1
                num_rows = len(rows)
                for idx, row in enumerate(rows):
                    bbox = row.bbox
                    if bbox.y0 - ref_pos >= 50:
                        close_table()

                    is_flow = flow_flags[idx]
                    if is_flow:
                        # Keep narrow wrapped single-cell continuation lines (e.g. 'MB)', '2GB RAM',
                        # '(1 loop)', '(5 loops)', 'faces (1.73-1.74 MB)') inside the active table
                        # instead of splitting the table in half!
                        keep_in_table = False
                        if table_lines and len(row) == 1:
                            tbl_x0 = min(ln.bbox.x0 for ln in table_lines)
                            tbl_x1 = max(ln.bbox.x1 for ln in table_lines)
                            tbl_w = max(tbl_x1 - tbl_x0, 1.0)
                            row_w = max(bbox.x1 - bbox.x0, 0.0)
                            v_gap = bbox.y0 - ref_pos
                            inside_x = bbox.x0 >= tbl_x0 - 8.0 and bbox.x1 <= tbl_x1 + 8.0
                            is_narrow_cell = row_w <= tbl_w * 0.58 and inside_x and v_gap <= 16.0
                            if is_narrow_cell:
                                row_txt = " ".join(getattr(b, "text", "").strip() for b in row).strip()
                                # Look ahead up to 2 narrow lines to see if the table immediately resumes
                                resumes_table = False
                                for nxt_i in range(idx + 1, min(num_rows, idx + 4)):
                                    if rows[nxt_i].bbox.y0 - rows[nxt_i - 1].bbox.y1 > 22.0:
                                        break
                                    if not flow_flags[nxt_i]:
                                        resumes_table = True
                                        break
                                    if len(rows[nxt_i]) > 1 or (rows[nxt_i].bbox.x1 - rows[nxt_i].bbox.x0) > tbl_w * 0.58:
                                        break
                                # Or a clear wrapped continuation tail of the last table row (e.g. 'MB)', '(429)', 'view)')
                                prev_cells_txt = [
                                    getattr(ln, "text", "").strip()
                                    for ln in table_lines
                                    if abs(ln.bbox.y1 - ref_pos) <= 18.0
                                    and min(ln.bbox.x1, bbox.x1) - max(ln.bbox.x0, bbox.x0) >= -8.0
                                ]
                                prev_col_open = any(
                                    t.endswith(("-", ",", "/")) or t.count("(") > t.count(")")
                                    for t in prev_cells_txt
                                )
                                looks_like_tail = bool(
                                    re.match(
                                        r"^(?:[a-zà-ỹ\)\]]|view\)|[KMGT]?B\)|loops\)|\(1 loop\)|\(1-IP|\(4-view\)|\(429\)|\(VRAM|\(Autofallback|2GB\b|API\b|Internet\b|Size\b)",
                                        row_txt,
                                    )
                                )
                                if resumes_table or (v_gap <= 10.0 and (prev_col_open or looks_like_tail)):
                                    keep_in_table = True

                        if keep_in_table:
                            table_lines.extend([sub_line(block) for block in row])
                        else:
                            close_table()
                    else:
                        table_lines.extend([sub_line(block) for block in row])

                    for block in row:
                        if contained_in_shadings(block):
                            table_lines.append(sub_line(block))

                    ref_pos = bbox.y1

                close_table()
                return res

            _CSLBlocks.collect_stream_lines = _dispatch_collect_stream_lines

        if _PDF2DOCX_ORIG_SPANS_RESTORE is None:
            from pdf2docx.image.ImageSpan import ImageSpan
            from pdf2docx.text.Spans import Spans
            from pdf2docx.text.TextSpan import TextSpan

            _PDF2DOCX_ORIG_SPANS_RESTORE = Spans.restore

            def _dispatch_spans_restore(self, raws: list):
                if not getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    return _PDF2DOCX_ORIG_SPANS_RESTORE(self, raws)

                pending_space = False
                for raw_span in raws:
                    if "image" in raw_span:
                        span = ImageSpan(raw_span)
                        self.append(span)
                        pending_space = False
                        continue
                    span = TextSpan(raw_span)
                    if not span.text.strip() and not span.style:
                        if self._instances and isinstance(self._instances[-1], TextSpan):
                            pending_space = True
                        continue
                    if pending_space and self._instances and isinstance(self._instances[-1], TextSpan):
                        if not span.text.startswith((" ", "\t", "\u00a0")):
                            _append_space_to_text_span(self._instances[-1])
                        pending_space = False
                    elif self._instances and isinstance(self._instances[-1], TextSpan):
                        prev = self._instances[-1]
                        prev_txt = prev.text
                        cur_txt = span.text
                        if (
                            prev_txt
                            and cur_txt
                            and not prev_txt[-1].isspace()
                            and not cur_txt[0].isspace()
                        ):
                            gap = float(span.bbox[0]) - float(prev.bbox[2])
                            ref_sz = min(float(getattr(prev, "size", 10.0) or 10.0), float(getattr(span, "size", 10.0) or 10.0))
                            if gap >= max(0.8, ref_sz * 0.13) and _is_unicode_word_or_end_punct(prev_txt[-1]):
                                _append_space_to_text_span(prev)
                    self.append(span)
                return self

            Spans.restore = _dispatch_spans_restore

        if _PDF2DOCX_ORIG_LINE_MAKE_DOCX is None:
            from pdf2docx.text.Line import Line
            from pdf2docx.text.TextSpan import TextSpan as _TS

            _PDF2DOCX_ORIG_LINE_MAKE_DOCX = Line.make_docx

            def _dispatch_line_make_docx(self, p):
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False) and getattr(self, "spans", None):
                    spans_list = list(self.spans)
                    for si in range(len(spans_list) - 1):
                        s1 = spans_list[si]
                        s2 = spans_list[si + 1]
                        if not isinstance(s1, _TS) or not isinstance(s2, _TS):
                            continue
                        t1 = s1.text
                        t2 = s2.text
                        if not t1 or not t2 or t1[-1].isspace() or t2[0].isspace():
                            continue
                        gap = float(s2.bbox[0]) - float(s1.bbox[2])
                        min_sz = min(float(getattr(s1, "size", 10.0) or 10.0), float(getattr(s2, "size", 10.0) or 10.0))
                        if gap >= max(0.8, min_sz * 0.13) and not t1.endswith("-"):
                            _append_space_to_text_span(s1)
                return _PDF2DOCX_ORIG_LINE_MAKE_DOCX(self, p)

            Line.make_docx = _dispatch_line_make_docx

        if _PDF2DOCX_ORIG_ADJUST_LAST_WORD is None:
            from pdf2docx.text.Lines import Lines
            from pdf2docx.text.TextSpan import TextSpan

            _PDF2DOCX_ORIG_ADJUST_LAST_WORD = Lines.adjust_last_word
            _PDF2DOCX_ORIG_PARSE_LINE_BREAK = Lines.parse_line_break

            def _dispatch_adjust_last_word(self, delete_end_line_hyphen: bool):
                if not getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    return _PDF2DOCX_ORIG_ADJUST_LAST_WORD(self, delete_end_line_hyphen)

                for i, line in enumerate(self._instances[:-1]):
                    nxt_line = self._instances[i + 1]
                    if not getattr(line, "spans", None) or not getattr(nxt_line, "spans", None):
                        continue
                    end_span = line.spans[-1]
                    start_span = nxt_line.spans[0]
                    if not isinstance(end_span, TextSpan) or not isinstance(start_span, TextSpan):
                        continue
                    end_chars = end_span.chars
                    start_chars = start_span.chars
                    if not end_chars or not start_chars:
                        continue

                    same_row = line.in_same_row(nxt_line)
                    if delete_end_line_hyphen and not same_row:
                        _hyphen_chars = ("-", "\u2010", "\u2011", "\u00ad")
                        while len(end_chars) >= 2 and end_chars[-1].c == " " and end_chars[-2].c in _hyphen_chars:
                            end_chars[-1].c = ""
                            end_chars.pop()
                        end_c = end_chars[-1].c if end_chars else ""
                        nxt_c = next((ch.c for ch in start_chars if ch.c != " "), "")
                        prev_c = ""
                        if len(end_chars) >= 2:
                            prev_c = end_chars[-2].c[-1:] if end_chars[-2].c else ""
                        else:
                            raw_line_txt = "".join(
                                ch.c
                                for sp in line.spans
                                if isinstance(sp, TextSpan)
                                for ch in sp.chars
                            ).rstrip()
                            if len(raw_line_txt) >= 2:
                                prev_c = raw_line_txt[-2]
                        if end_c and end_c[-1] in _hyphen_chars and nxt_c and nxt_c[0].islower():
                            setattr(line, "_fly_hyphen_joined", True)
                            if not prev_c.isdigit():
                                end_chars[-1].c = ""
                            while start_chars and start_chars[0].c == " ":
                                start_chars[0].c = ""
                                start_chars.pop(0)
                            if hasattr(nxt_line, "tab_stop"):
                                nxt_line.tab_stop = 0
                            continue

                    end_c = end_chars[-1].c if end_chars else ""
                    nxt_c = start_chars[0].c if start_chars else ""
                    if end_c and nxt_c and not end_c[-1].isspace() and not nxt_c[0].isspace():
                        if same_row:
                            gap = float(nxt_line.bbox[0]) - float(line.bbox[2])
                            min_sz = min(float(getattr(end_span, "size", 10.0) or 10.0), float(getattr(start_span, "size", 10.0) or 10.0))
                            if gap >= max(0.8, min_sz * 0.12) and not getattr(nxt_line, "tab_stop", 0):
                                end_chars[-1].c += " "
                        elif _is_unicode_word_or_end_punct(end_c[-1]) and _is_unicode_word_or_start_punct(nxt_c[0]):
                            tail_txt = (getattr(line, "text", "") or "").rstrip()
                            last_tok = tail_txt.rsplit(None, 1)[-1] if tail_txt else ""
                            is_split_url = (
                                last_tok.endswith(("/", "=", "&", "?", "#", "_"))
                                and ("://" in last_tok or "www." in last_tok or last_tok.count("/") >= 2)
                            )
                            if not is_split_url:
                                end_chars[-1].c += " "

                return None

            def _dispatch_parse_line_break(self, bbox, line_break_width_ratio: float, line_break_free_space_ratio: float):
                res = _PDF2DOCX_ORIG_PARSE_LINE_BREAK(
                    self, bbox, line_break_width_ratio, line_break_free_space_ratio
                )
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    from pdf2docx.common.share import TextAlignment

                    block = self.parent
                    is_justify = getattr(block, "alignment", None) == TextAlignment.JUSTIFY
                    rows = self.group_by_physical_rows()
                    block_txt = " ".join(ln.text.strip() for ln in self._instances if getattr(ln, "text", None))
                    is_bib_ref = bool(re.match(r"^\[\d{1,3}\]\s*", block_txt))
                    for r_idx, row in enumerate(rows[:-1]):
                        end_line = row[-1]
                        if getattr(end_line, "_fly_hyphen_joined", False):
                            end_line.line_break = 0
                            continue
                        nxt_txt = rows[r_idx + 1][0].text.strip() if rows[r_idx + 1] else ""
                        cur_txt = end_line.text.strip()
                        # Never keep <w:br/> inside JUSTIFY before URLs, lowercase continuations, or bib items
                        if is_justify and (
                            re.search(r"(https?://|arxiv:|doi:)", nxt_txt, re.I)
                            or re.search(r"(Available:|DOI:)$", cur_txt, re.I)
                            or (nxt_txt and nxt_txt[0].islower())
                            or is_bib_ref
                        ):
                            end_line.line_break = 0
                return res

            Lines.adjust_last_word = _dispatch_adjust_last_word
            Lines.parse_line_break = _dispatch_parse_line_break

        if _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_ALIGNMENT is None:
            from pdf2docx.common.share import TextAlignment
            from pdf2docx.text.TextBlock import TextBlock

            _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_ALIGNMENT = TextBlock._parse_alignment
            _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_HSPACE = TextBlock.parse_horizontal_spacing

            def _looks_like_stretched_flow_block(block, rows: list, idx0: int, idx1: int, f: float) -> bool:
                if not rows:
                    return False
                block_w = abs(block.bbox[idx1] - block.bbox[idx0])
                first_txt = " ".join(ln.text.strip() for ln in rows[0]) if rows[0] else ""
                is_bib_or_numbered = bool(re.match(r"^(\[\d{1,3}\]|\d{1,3}[\)\.])", first_txt))
                max_row_gap = max(
                    (
                        (r[k].bbox[idx0] - r[k - 1].bbox[idx1]) * f
                        for r in rows
                        if len(r) > 1
                        for k in range(1, len(r))
                    ),
                    default=0.0,
                )
                if len(rows) == 1:
                    r0 = rows[0]
                    # A single stretched/justified title, heading, or continuation line shouldn't inject <w:tab/>
                    # unless a rightmost tag like "(1)" or "(2)" is intentionally pushed to the far right margin.
                    if len(r0) >= 2 and max_row_gap < max(36.0, block_w * 0.16):
                        last_txt = (r0[-1].text or "").strip()
                        if not re.fullmatch(r"\(\d{1,3}\)", last_txt):
                            return True
                    return False

                full_rows = sum(
                    1
                    for r in rows
                    if len(r) == 1 and abs(r[0].bbox[idx1] - r[0].bbox[idx0]) >= block_w * 0.70
                )
                has_multi_word_justified_row = any(len(r) >= 3 for r in rows)
                if (full_rows >= 1 or is_bib_or_numbered or has_multi_word_justified_row) and max_row_gap < max(36.0, block_w * 0.22):
                    return True
                return False

            def _dispatch_parse_alignment(
                self,
                bbox,
                text_direction_param: tuple,
                line_separate_threshold: float,
                lines_left_aligned_threshold: float,
                lines_right_aligned_threshold: float,
                lines_center_aligned_threshold: float,
            ):
                if not getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    return _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_ALIGNMENT(
                        self,
                        bbox,
                        text_direction_param,
                        line_separate_threshold,
                        lines_left_aligned_threshold,
                        lines_right_aligned_threshold,
                        lines_center_aligned_threshold,
                    )

                idx0, idx1, f = text_direction_param
                rows = self.lines.group_by_physical_rows()
                is_stretched = _looks_like_stretched_flow_block(self, rows, idx0, idx1, f)
                eff_sep = max(line_separate_threshold, 42.0) if is_stretched else line_separate_threshold

                # Allow centered titles/headings even when Line 1 spans near full page width
                # while a subsequent line is symmetrically centered inside left/right margins.
                row_mids = [((r[0].bbox[idx0] + r[-1].bbox[idx1]) / 2.0) for r in rows if r]
                parent_mid = (bbox[idx0] + bbox[idx1]) / 2.0
                d_left_blk = (self.bbox[idx0] - bbox[idx0]) * f
                d_right_blk = (bbox[idx1] - self.bbox[idx1]) * f
                has_centered_shorter_line = (
                    len(rows) >= 2
                    and any(
                        r
                        and (r[0].bbox[idx0] - self.bbox[idx0]) * f >= 12.0
                        and (self.bbox[idx1] - r[-1].bbox[idx1]) * f >= 12.0
                        and abs(
                            (r[0].bbox[idx0] - self.bbox[idx0]) * f
                            - (self.bbox[idx1] - r[-1].bbox[idx1]) * f
                        ) <= 20.0
                        for r in rows
                    )
                )
                looks_centered = (
                    bool(row_mids)
                    and len(rows) <= 4
                    and (max(row_mids) - min(row_mids)) <= 10.0
                    and (
                        (
                            max(abs(m - parent_mid) for m in row_mids) <= 20.0
                            and d_left_blk >= 16.0
                            and d_right_blk >= 16.0
                        )
                        or (
                            has_centered_shorter_line
                            and max(abs(m - parent_mid) for m in row_mids) <= 42.0
                        )
                    )
                )
                eff_center_thresh = max(lines_center_aligned_threshold, 20.5) if looks_centered else lines_center_aligned_threshold

                align = _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_ALIGNMENT(
                    self,
                    bbox,
                    text_direction_param,
                    eff_sep,
                    lines_left_aligned_threshold,
                    lines_right_aligned_threshold,
                    eff_center_thresh,
                )
                txt = self.text.strip()
                if looks_centered and not re.match(r"^(?:\[\d{1,3}\]|\d{1,3}\)|[•\-–])", txt):
                    align = TextAlignment.CENTER
                    self.left_space = 0.0
                    self.right_space = 0.0
                elif align == TextAlignment.NONE and is_stretched:
                    block_w = max(abs(self.bbox[idx1] - self.bbox[idx0]), 1.0)
                    wide_lines = sum(
                        1 for r in rows if r and abs(r[-1].bbox[idx1] - r[0].bbox[idx0]) >= block_w * 0.72
                    )
                    has_url = bool(re.search(r"(https?://|Available:|DOI:|arXiv:)", txt, re.I))
                    if len(rows) >= 3 and wide_lines >= 2 and not has_url:
                        align = TextAlignment.JUSTIFY
                    else:
                        align = TextAlignment.LEFT

                # pdf2docx ignores hanging indents on 2-line list/reference blocks (only handles len(rows)>=3).
                # Restore exact hanging indent whenever line 2 is visibly indented right of the [N] / 1) marker.
                if len(rows) == 2 and re.match(r"^(?:\[\d{1,3}\]|\d{1,3}\)|[•\-–])", txt):
                    hang = (rows[0][0].bbox[idx0] - rows[1][0].bbox[idx0]) * f
                    if -38.0 <= hang <= -4.0:
                        self.left_space = max(0.0, round((rows[0][0].bbox[idx0] - bbox[idx0]) * f, 1))
                        self.first_line_space = round(hang, 1)
                        if align in (TextAlignment.NONE, TextAlignment.CENTER, TextAlignment.RIGHT):
                            align = TextAlignment.LEFT

                # Bibliography items [N] must never accidentally become centered paragraphs
                if align == TextAlignment.CENTER and re.match(r"^\[\d{1,3}\]", txt):
                    align = TextAlignment.LEFT
                # Switch stretched reference entries with embedded URLs from JUSTIFY -> LEFT
                # so short lines right before a wrapped URL don't stretch giant word gaps.
                if align == TextAlignment.JUSTIFY:
                    if re.match(r"^\[\d{1,3}\]", txt) and re.search(r"(https?://|Available:|DOI:|arXiv:)", txt, re.I):
                        align = TextAlignment.LEFT
                return align

            def _dispatch_parse_hspace(
                self,
                bbox,
                line_separate_threshold: float,
                line_break_width_ratio: float,
                line_break_free_space_ratio: float,
                lines_left_aligned_threshold: float,
                lines_right_aligned_threshold: float,
                lines_center_aligned_threshold: float,
            ):
                if getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    idx0, idx1, f = (0, 2, 1.0) if self.is_horizontal_text else (3, 1, -1.0)
                    rows = self.lines.group_by_physical_rows()
                    if _looks_like_stretched_flow_block(self, rows, idx0, idx1, f):
                        line_separate_threshold = max(line_separate_threshold, 42.0)
                return _PDF2DOCX_ORIG_TEXTBLOCK_PARSE_HSPACE(
                    self,
                    bbox,
                    line_separate_threshold,
                    line_break_width_ratio,
                    line_break_free_space_ratio,
                    lines_left_aligned_threshold,
                    lines_right_aligned_threshold,
                    lines_center_aligned_threshold,
                )

            TextBlock._parse_alignment = _dispatch_parse_alignment
            TextBlock.parse_horizontal_spacing = _dispatch_parse_hspace

        if _PDF2DOCX_ORIG_IS_SIMPLE_STRUCTURE is None:
            from pdf2docx.table.TablesConstructor import TablesConstructor

            _PDF2DOCX_ORIG_IS_SIMPLE_STRUCTURE = TablesConstructor._is_simple_structure

            def _dispatch_is_simple_structure(lines):
                if _PDF2DOCX_ORIG_IS_SIMPLE_STRUCTURE(lines):
                    return True
                if not getattr(_PDF2DOCX_TLS, "preserve_two_columns", False):
                    return False
                phys_rows = lines.group_by_physical_rows()
                cols = lines.group_by_columns()
                row_gaps = [
                    float(r[k].bbox[0]) - float(r[k - 1].bbox[2])
                    for r in phys_rows
                    if len(r) > 1
                    for k in range(1, len(r))
                ]
                # A single borderless, unshaded row is stretched/justified text unless it is
                # a compact <=3-col header row with wide column corridors (>=25pt).
                if len(phys_rows) <= 1:
                    if len(cols) >= 4 or not row_gaps or max(row_gaps) < 25.0:
                        return True
                    return False
                if len(phys_rows) <= 3 and len(cols) >= 4:
                    if row_gaps and max(row_gaps) < 22.0:
                        return True
                return False

            TablesConstructor._is_simple_structure = staticmethod(_dispatch_is_simple_structure)

        if _PDF2DOCX_ORIG_INNER_BORDERS is None:
            from pdf2docx.common import constants as _p2d_const
            from pdf2docx.table.Border import Border as _P2DBorder, Borders as _P2DBorders
            from pdf2docx.table.TablesConstructor import TablesConstructor

            _PDF2DOCX_ORIG_INNER_BORDERS = TablesConstructor._inner_borders

            def _is_phys_row_bold(row_lines) -> bool:
                bold_c = 0
                tot_c = 0
                for ln in row_lines:
                    for sp in getattr(ln, "spans", []):
                        t = (getattr(sp, "text", "") or "").strip()
                        if not t:
                            continue
                        n = len(t)
                        tot_c += n
                        fn = (getattr(sp, "font", "") or "").lower()
                        flags = int(getattr(sp, "flags", 0) or 0)
                        if (flags & 16) or "bold" in fn or "cmbx" in fn:
                            bold_c += n
                return tot_c > 0 and bold_c >= tot_c * 0.80

            def _dispatch_inner_borders(lines, outer_borders: tuple):
                if not getattr(_PDF2DOCX_TLS, "preserve_two_columns", False) or not lines:
                    return _PDF2DOCX_ORIG_INNER_BORDERS(lines, outer_borders)

                cols_lines = lines.group_by_columns()
                col_num = len(cols_lines)
                if col_num < 3:
                    return _PDF2DOCX_ORIG_INNER_BORDERS(lines, outer_borders)

                # Step 1: Cluster wrapped physical lines into atomic cell blocks per column
                # using bimodal gap analysis + bold-header barrier + syntactic continuation glue.
                col_cells: list[list[tuple[float, float, bool, str]]] = []
                for col_lns in cols_lines:
                    phys = sorted(
                        col_lns.group_by_rows(factor=_p2d_const.FACTOR_A_FEW),
                        key=lambda rl: rl.bbox.y0,
                    )
                    if not phys:
                        col_cells.append([])
                        continue
                    heights = sorted(max(float(rl.bbox.y1 - rl.bbox.y0), 6.0) for rl in phys)
                    med_h = heights[len(heights) // 2]
                    gaps = [round(float(phys[k].bbox.y0 - phys[k - 1].bbox.y1), 2) for k in range(1, len(phys))]
                    valid_g = sorted(g for g in gaps if g >= -2.0)

                    wrap_thresh = min(4.2, med_h * 0.42)
                    if len(valid_g) >= 2 and valid_g[-1] >= valid_g[0] + 2.2 and valid_g[0] <= max(4.5, med_h * 0.48):
                        best_jump = 0.0
                        best_mid = wrap_thresh
                        for m in range(len(valid_g) - 1):
                            if valid_g[m] <= max(4.5, med_h * 0.48):
                                jump = valid_g[m + 1] - valid_g[m]
                                if jump >= 1.6 and jump > best_jump:
                                    best_jump = jump
                                    best_mid = (valid_g[m] + valid_g[m + 1]) / 2.0
                        if best_jump >= 1.6:
                            wrap_thresh = best_mid

                    cells: list[tuple[float, float, bool, str]] = []
                    cur_y0 = float(phys[0].bbox.y0)
                    cur_y1 = float(phys[0].bbox.y1)
                    cur_bold = _is_phys_row_bold(phys[0])
                    cur_txt = " ".join(getattr(ln, "text", "").strip() for ln in phys[0]).strip()

                    for rl in phys[1:]:
                        r_y0 = float(rl.bbox.y0)
                        r_y1 = float(rl.bbox.y1)
                        r_bold = _is_phys_row_bold(rl)
                        r_txt = " ".join(getattr(ln, "text", "").strip() for ln in rl).strip()
                        g = r_y0 - cur_y1

                        header_to_body = cur_bold and not r_bold
                        both_bold_header = cur_bold and r_bold and len(cells) == 0 and g <= med_h * 0.95
                        syntactic_cont = (
                            not header_to_body
                            and g <= med_h * 1.25
                            and (
                                cur_txt.endswith(("-", ",", "/"))
                                or cur_txt.count("(") > cur_txt.count(")")
                                or bool(
                                    re.match(
                                        r"^(?:[a-zà-ỹ\)\]]|view\)|[KMGT]?B\)|loops\)|\(1 loop\)|\(1-IP|\(4-view\)|\(429\)|\(VRAM|\(Autofallback|\(ms\)|\(%)",
                                        r_txt,
                                    )
                                )
                            )
                        )
                        if both_bold_header or (not header_to_body and g <= wrap_thresh) or syntactic_cont:
                            cur_y1 = max(cur_y1, r_y1)
                            cur_txt = (cur_txt + " " + r_txt).strip()
                        else:
                            cells.append((cur_y0, cur_y1, cur_bold, cur_txt))
                            cur_y0, cur_y1, cur_bold, cur_txt = r_y0, r_y1, r_bold, r_txt

                    cells.append((cur_y0, cur_y1, cur_bold, cur_txt))
                    col_cells.append(cells)

                # Step 2: Synchronize logical row bands globally across ALL columns so no column
                # can collapse into a single vertically-merged cell or drift out of alignment.
                all_intervals = [(c[0], c[1]) for col in col_cells for c in col]
                if not all_intervals:
                    return _PDF2DOCX_ORIG_INNER_BORDERS(lines, outer_borders)

                raw_bands = _merge_y_intervals(all_intervals, pad=-0.3)
                refined_bands: list[tuple[float, float]] = []
                for by0, by1 in raw_bands:
                    # Check whether any column has >=2 distinct logical cells inside this merged band
                    per_col_in = [
                        [c for c in col if c[0] >= by0 - 1.0 and c[1] <= by1 + 1.0]
                        for col in col_cells
                    ]
                    multi_cols = [in_c for in_c in per_col_in if len(in_c) >= 2]
                    if not multi_cols:
                        refined_bands.append((by0, by1))
                        continue

                    # Pick candidate cut points between consecutive cells of the richest column in this band
                    anchor_cells = max(multi_cols, key=len)
                    cuts: list[float] = []
                    for k in range(len(anchor_cells) - 1):
                        gap_lo = anchor_cells[k][1]
                        gap_hi = anchor_cells[k + 1][0]
                        mid_y = (gap_lo + gap_hi) / 2.0
                        # Only accept cut if it does not slice deeply through the middle of another column's cell
                        deep_cuts = sum(
                            1
                            for col in per_col_in
                            for c in col
                            if (c[0] + 2.0) < mid_y < (c[1] - 2.0)
                        )
                        if deep_cuts == 0:
                            cuts.append(mid_y)

                    if not cuts:
                        refined_bands.append((by0, by1))
                    else:
                        prev_y = by0
                        for cy in cuts:
                            sub_in = [c for col in per_col_in for c in col if (c[0] + c[1]) / 2.0 >= prev_y - 0.5 and (c[0] + c[1]) / 2.0 < cy]
                            if sub_in:
                                refined_bands.append((min(c[0] for c in sub_in), max(c[1] for c in sub_in)))
                            prev_y = cy
                        tail_in = [c for col in per_col_in for c in col if (c[0] + c[1]) / 2.0 >= prev_y - 0.5]
                        if tail_in:
                            refined_bands.append((min(c[0] for c in tail_in), max(c[1] for c in tail_in)))

                if not refined_bands:
                    return _PDF2DOCX_ORIG_INNER_BORDERS(lines, outer_borders)

                # Step 3: Emit full-width synchronized horizontal borders (LEFT -> RIGHT)
                # and vertical column dividers (TOP -> BOTTOM) without noisy sub-line recursion.
                TOP, BOTTOM, LEFT, RIGHT = outer_borders
                for border in outer_borders:
                    border.is_reference = False

                borders = _P2DBorders()
                for i in range(col_num - 1):
                    vx0 = float(cols_lines[i].bbox.x1)
                    vx1 = float(cols_lines[i + 1].bbox.x0)
                    v_lo, v_hi = (vx0, vx1) if vx0 <= vx1 else ((vx0 + vx1) / 2.0, (vx0 + vx1) / 2.0)
                    borders.append(
                        _P2DBorder(
                            border_type="VI",
                            border_range=(v_lo, v_hi),
                            borders=(TOP, BOTTOM),
                            reference=False,
                        )
                    )

                for r in range(len(refined_bands) - 1):
                    hy0 = float(refined_bands[r][1])
                    hy1 = float(refined_bands[r + 1][0])
                    if hy0 > hy1:
                        mid = (hy0 + hy1) / 2.0
                        hy0 = hy1 = mid
                    borders.append(
                        _P2DBorder(
                            border_type="HI",
                            border_range=(hy0, hy1),
                            borders=(LEFT, RIGHT),
                            reference=False,
                        )
                    )

                return borders

            TablesConstructor._inner_borders = staticmethod(_dispatch_inner_borders)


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
    cleaned = _HYPHEN_WRAP_RE.sub(r"\1\2", cleaned)
    return cleaned


def _normalize_marker_spacing_in_paragraph(paragraph) -> bool:
    """Restore a space after list/reference markers like [8]Khronos, 1)Room, A.Local."""
    from docx.text.run import Run

    runs = [Run(r_el, paragraph) for r_el in paragraph._p.xpath(".//w:r")]
    first_nonempty = next((r for r in runs if r.text and r.text.strip()), None)
    if first_nonempty is None:
        return False

    changed = False
    txt = first_nonempty.text
    fixed = _MARKER_SPACE_RE.sub(r"\1 ", txt)
    fixed = _SECTION_DOT_SPACE_RE.sub(r"\1 ", fixed)
    if fixed != txt:
        first_nonempty.text = fixed
        changed = True
    elif re.fullmatch(r"(\[\d{1,3}\]|\d{1,3}\)|[A-Z]\.)", txt.strip()):
        idx = runs.index(first_nonempty)
        for nxt in runs[idx + 1 :]:
            if nxt.text:
                if not txt.endswith(" ") and not nxt.text[0].isspace():
                    first_nonempty.text = txt + " "
                    changed = True
                break
    return changed


def _merge_cross_run_hyphens(runs: list) -> bool:
    changed = False
    idx = 0
    while idx < len(runs) - 1:
        cur_txt = runs[idx].text or ""
        if not cur_txt:
            idx += 1
            continue
        m_left = re.search(r"([A-Za-zÀ-ỹ]{2,})-(?:\u00ad|\s)*$", cur_txt)
        if not m_left:
            idx += 1
            continue

        # Look ahead past optional empty <w:br/> runs emitted by line breaks
        nxt_idx = idx + 1
        bridge_br_runs = []
        while nxt_idx < len(runs) and not (runs[nxt_idx].text or ""):
            if runs[nxt_idx]._r.find(qn("w:br")) is not None:
                bridge_br_runs.append(runs[nxt_idx])
                nxt_idx += 1
                continue
            break
        if nxt_idx >= len(runs):
            break

        nxt_txt = runs[nxt_idx].text or ""
        m_right = re.match(r"^\s*([a-zà-ỹ]{2,})", nxt_txt)
        if (
            m_right
            and (bridge_br_runs or nxt_txt[0].isspace())
            and m_right.group(1) not in {"and", "or", "to", "for", "of", "in"}
        ):
            prefix_before_hyphen = cur_txt[: m_left.end(1)]
            runs[idx].text = cur_txt[: m_left.start(1)] + prefix_before_hyphen
            runs[nxt_idx].text = nxt_txt[m_right.start(1) :]
            for br_run in bridge_br_runs:
                for br_el in list(br_run._r.findall(qn("w:br"))):
                    br_run._r.remove(br_el)
                parent = br_run._r.getparent()
                if parent is not None and len(br_run._r) == 0:
                    parent.remove(br_run._r)
            changed = True
            idx = nxt_idx
            continue
        idx += 1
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


_REAL_LINK_TOKEN_RE = re.compile(
    r"(?:https?://|www\.|ftp://|mailto:|doi:\s*10\.|10\.\d{4,}/|arxiv:\s*\d|\S+@\S+\.\S+)",
    re.I,
)


def _unwrap_accidental_prose_hyperlinks(paragraph) -> bool:
    """Unwrap non-URL prose words accidentally caught inside a PDF URI rect next to an actual URL."""
    p_el = paragraph._p
    hl_els = [el for el in p_el if el.tag == qn("w:hyperlink")]
    if not hl_els:
        return False

    para_txt = "".join(t.text or "" for t in p_el.xpath(".//w:t")).strip()
    has_real_url_in_para = bool(_REAL_LINK_TOKEN_RE.search(para_txt))
    rid_texts: dict[str, list[str]] = {}
    for hl in hl_els:
        rid = hl.get(qn("r:id")) or ""
        t = "".join(t_el.text or "" for t_el in hl.xpath(".//w:t")).strip()
        rid_texts.setdefault(rid, []).append(t)

    changed = False
    for hl in hl_els:
        rid = hl.get(qn("r:id")) or ""
        h_txt = "".join(t_el.text or "" for t_el in hl.xpath(".//w:t")).strip()
        if not h_txt or _REAL_LINK_TOKEN_RE.search(h_txt):
            continue
        same_rid_has_real_url = any(_REAL_LINK_TOKEN_RE.search(t) for t in rid_texts.get(rid, []))
        is_bib_or_has_other_url = has_real_url_in_para and (
            same_rid_has_real_url or bool(re.match(r"^\[\d{1,3}\]", para_txt))
        )
        if not is_bib_or_has_other_url:
            continue

        # Demote accidental <w:hyperlink> back to normal plain <w:r> runs without underline/Hyperlink style
        pos = list(p_el).index(hl)
        p_el.remove(hl)
        offset = 0
        for child in list(hl):
            if child.tag != qn("w:r"):
                continue
            hl.remove(child)
            r_pr = child.find(qn("w:rPr"))
            if r_pr is not None:
                for tag in ("w:rStyle", "w:u"):
                    el = r_pr.find(qn(tag))
                    if el is not None:
                        r_pr.remove(el)
            p_el.insert(pos + offset, child)
            offset += 1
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

                if _unwrap_accidental_prose_hyperlinks(p):
                    changed = True

                if _normalize_marker_spacing_in_paragraph(p):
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

                # Clean up leftover stray <w:br/> inside justified prose or bib paragraphs
                # that force short lines to stretch giant gaps across the column.
                p_txt = "".join(p._p.itertext()).strip()
                if p.alignment == WD_ALIGN_PARAGRAPH.JUSTIFY and len(p_txt) >= 60:
                    br_runs = [r for r in _all_paragraph_runs(p) if r._r.find(qn("w:br")) is not None]
                    if br_runs and not any(
                        tok in p_txt for tok in ("1)", "2)", "3)", "4)", "•", "— ")
                    ):
                        for br_run in br_runs:
                            for br_el in list(br_run._r.findall(qn("w:br"))):
                                if (br_el.get(qn("w:type")) or "textWrapping") == "textWrapping":
                                    br_run._r.remove(br_el)
                                    changed = True
                            if len(br_run._r) == 0:
                                br_run._r.getparent().remove(br_run._r)
                            elif not (br_run.text or ""):
                                br_run.text = " "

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

        def _compact_table_margins(tbl) -> None:
            nonlocal changed
            tbl_pr = tbl._tbl.find(qn("w:tblPr"))
            if tbl_pr is None:
                return
            cell_mar = tbl_pr.find(qn("w:tblCellMar"))
            if cell_mar is None:
                cell_mar = OxmlElement("w:tblCellMar")
                tbl_pr.append(cell_mar)
            targets = {"top": "20", "left": "36", "bottom": "20", "right": "36"}
            for side, val in targets.items():
                el = cell_mar.find(qn(f"w:{side}"))
                if el is None:
                    el = OxmlElement(f"w:{side}")
                    cell_mar.append(el)
                if el.get(qn("w:w")) != val or el.get(qn("w:type")) != "dxa":
                    el.set(qn("w:w"), val)
                    el.set(qn("w:type"), "dxa")
                    changed = True

        def _row_has_border_divider(row_above, row_below) -> bool:
            above_tcs = row_above._tr.findall(qn("w:tc"))
            below_tcs = row_below._tr.findall(qn("w:tc"))
            if len(above_tcs) != len(below_tcs):
                return True
            for tc_a, tc_b in zip(above_tcs, below_tcs):
                pr_a = tc_a.find(qn("w:tcPr"))
                pr_b = tc_b.find(qn("w:tcPr"))
                gs_a = pr_a.find(qn("w:gridSpan")) if pr_a is not None else None
                gs_b = pr_b.find(qn("w:gridSpan")) if pr_b is not None else None
                if (gs_a.get(qn("w:val")) if gs_a is not None else "1") != (gs_b.get(qn("w:val")) if gs_b is not None else "1"):
                    return True
                # Only treat a NEW vMerge restart on row_below as starting a distinct block
                vm_b = pr_b.find(qn("w:vMerge")) if pr_b is not None else None
                if vm_b is not None and (vm_b.get(qn("w:val")) or "").lower() == "restart":
                    return True
                for tr_side, tc in (("w:bottom", tc_a), ("w:top", tc_b)):
                    tc_pr = tc.find(qn("w:tcPr"))
                    borders = tc_pr.find(qn("w:tcBorders")) if tc_pr is not None else None
                    if borders is not None:
                        b_el = borders.find(qn(tr_side))
                        if b_el is not None:
                            b_val = (b_el.get(qn("w:val")) or "").lower()
                            if b_val not in ("", "none", "nil"):
                                return True
            return False

        def _row_looks_like_header(row) -> bool:
            bold_runs = 0
            total_runs = 0
            for c in row.cells:
                for p in c.paragraphs:
                    for r in _all_paragraph_runs(p):
                        if r.text and r.text.strip():
                            total_runs += 1
                            if r.bold:
                                bold_runs += 1
            return total_runs > 0 and bold_runs == total_runs

        def _merge_wrapped_table_rows(tbl) -> None:
            nonlocal changed
            rows = list(tbl.rows)
            if len(rows) < 2 or len(tbl.columns) < 2:
                return
            merged_indices = True
            while merged_indices:
                merged_indices = False
                rows = list(tbl.rows)
                for r_idx in range(1, len(rows)):
                    r_prev = rows[r_idx - 1]
                    r_cur = rows[r_idx]
                    prev_cells = list(r_prev.cells)
                    cur_cells = list(r_cur.cells)
                    if len(prev_cells) != len(cur_cells):
                        continue
                    tr_cur_xml = r_cur._tr.xml
                    tr_prev_xml = r_prev._tr.xml
                    if any(tok in tr_cur_xml or tok in tr_prev_xml for tok in ("graphicData", "pict", "<w:tbl")):
                        continue
                    if _row_has_border_divider(r_prev, r_cur):
                        continue

                    p_texts = [" ".join(c_p.text.strip() for c_p in c.paragraphs if c_p.text.strip()) for c in prev_cells]
                    c_texts = [" ".join(c_p.text.strip() for c_p in c.paragraphs if c_p.text.strip()) for c in cur_cells]
                    shared_vmerge_cols = [i for i in range(len(cur_cells)) if prev_cells[i]._tc is cur_cells[i]._tc]
                    non_empty_cur = [i for i, t in enumerate(c_texts) if t and prev_cells[i]._tc is not cur_cells[i]._tc]
                    non_empty_prev = [i for i, t in enumerate(p_texts) if t]
                    if not non_empty_cur or not non_empty_prev:
                        continue
                    # Never merge a fuller data row upward into a sparse fragment row (e.g. 'MB)' + next row).
                    if len(non_empty_prev) < len(non_empty_cur):
                        continue

                    all_start_cont = all(
                        bool(re.match(r"^([a-zà-ỹ\)\]]|\d+\)|view\)|[KMGT]?B\)|\(\d|\(1-)", c_texts[i]))
                        for i in non_empty_cur
                    )
                    single_sparse_paren = (
                        len(non_empty_cur) == 1
                        and len(non_empty_prev) >= 3
                        and bool(p_texts[non_empty_cur[0]])
                        and c_texts[non_empty_cur[0]].startswith("(")
                    )
                    any_hyphen_comma_or_lower = any(
                        p_texts[i].endswith(("-", ",", "/"))
                        or p_texts[i].endswith("(")
                        or (c_texts[i] and c_texts[i][0].islower())
                        for i in non_empty_cur
                        if p_texts[i]
                    )
                    sparse_wrap = len(non_empty_cur) <= max(1, len(cur_cells) // 2) and len(non_empty_cur) < len(non_empty_prev)
                    full_width_hyphen_wrap = (
                        len(non_empty_cur) <= len(non_empty_prev)
                        and any_hyphen_comma_or_lower
                        and all(p_texts[i] for i in non_empty_cur)
                        and all(len(c_texts[i]) <= 40 for i in non_empty_cur)
                    )
                    # If pdf2docx emitted w:vMerge on a column between r_prev and r_cur, they are literally one wrapped row!
                    vmerge_subrow = bool(shared_vmerge_cols) and not _row_looks_like_header(r_prev) and all(
                        p_texts[i] for i in non_empty_cur
                    )
                    if len(rows) == 2 and not (single_sparse_paren or full_width_hyphen_wrap or vmerge_subrow):
                        continue
                    continuation_ok = (
                        vmerge_subrow
                        or single_sparse_paren
                        or (sparse_wrap and (all_start_cont or any_hyphen_comma_or_lower) and not _row_looks_like_header(r_prev))
                        or (full_width_hyphen_wrap and not _row_looks_like_header(r_prev))
                    )
                    if not continuation_ok:
                        continue

                    def _append_styled_cell_text(target_p, src_cell, text_to_add: str) -> None:
                        src_rpr = None
                        for sp in src_cell.paragraphs:
                            for sr in _all_paragraph_runs(sp):
                                if sr.text and sr.text.strip():
                                    r_pr_el = sr._r.find(qn("w:rPr"))
                                    if r_pr_el is not None:
                                        src_rpr = copy.deepcopy(r_pr_el)
                                        break
                            if src_rpr is not None:
                                break
                        new_run = target_p.add_run(text_to_add)
                        if src_rpr is not None:
                            old_rpr = new_run._r.find(qn("w:rPr"))
                            if old_rpr is not None:
                                new_run._r.remove(old_rpr)
                            new_run._r.insert(0, src_rpr)

                    for ci in non_empty_cur:
                        prev_cell = prev_cells[ci]
                        src_cell = cur_cells[ci]
                        cur_text = c_texts[ci]
                        target_p = prev_cell.paragraphs[-1] if prev_cell.paragraphs else prev_cell.add_paragraph()
                        p_runs = _all_paragraph_runs(target_p)
                        last_run = next((r for r in reversed(p_runs) if r.text), None)
                        prev_s = p_texts[ci]
                        if last_run is not None and re.search(r"[A-Za-zÀ-ỹ]{2}-$", prev_s) and cur_text and cur_text[0].islower() and not re.search(r"\d-$", prev_s):
                            last_run.text = re.sub(r"-$", "", last_run.text) + cur_text
                        elif last_run is not None and re.search(r"\d-$", prev_s):
                            last_run.text += cur_text
                        elif last_run is not None:
                            sep = "" if last_run.text.endswith(" ") else " "
                            last_run.text += sep + cur_text
                        else:
                            _append_styled_cell_text(target_p, src_cell, cur_text)

                    parent_tbl = tbl._tbl
                    parent_tbl.remove(r_cur._tr)
                    changed = True
                    merged_indices = True
                    break

        def _rebalance_table_header_widths(tbl) -> None:
            nonlocal changed
            rows = list(tbl.rows)
            if not rows or len(tbl.columns) < 3:
                return
            tbl_grid = tbl._tbl.find(qn("w:tblGrid"))
            if tbl_grid is None:
                return
            grid_cols = tbl_grid.findall(qn("w:gridCol"))
            if len(grid_cols) != len(tbl.columns):
                return
            widths = [int(gc.get(qn("w:w")) or 0) for gc in grid_cols]
            if any(w <= 0 for w in widths):
                return

            first_tcs = rows[0]._tr.findall(qn("w:tc"))
            if len(first_tcs) != len(widths):
                return

            req_twips = [0] * len(widths)
            for j, cell in enumerate(rows[0].cells):
                txt = " ".join(p.text.strip() for p in cell.paragraphs if p.text.strip())
                # Join hyphenated header wraps (e.g. 'Through- put') before measuring unbroken token width
                txt_joined = re.sub(r"([A-Za-zÀ-ỹ]{2,})-\s+([a-zà-ỹ]{2,})", r"\1\2", txt)
                tokens = [tok for tok in txt_joined.split() if tok]
                if not tokens:
                    continue
                longest = max(tokens, key=len)
                cell_sizes = [
                    r.font.size.pt
                    for p in cell.paragraphs
                    for r in _all_paragraph_runs(p)
                    if r.text and r.text.strip() and r.font.size is not None
                ]
                est_pt = max(cell_sizes) if cell_sizes else 9.0
                try:
                    tok_pt = fitz.get_text_length(longest, fontname="tibo", fontsize=max(est_pt, 9.0))
                except Exception:
                    tok_pt = len(longest) * 5.2
                # 72 twips left+right padding + 148 twips browser/Word font-metric safety buffer
                req_twips[j] = int(round(tok_pt * 20)) + 220

            adjusted = list(widths)
            for j in range(len(adjusted)):
                deficit = req_twips[j] - adjusted[j]
                if deficit <= 0 or deficit > 640:
                    continue
                # Borrow excess width only from wider columns that still retain generous margin
                donors = sorted(
                    range(len(adjusted)),
                    key=lambda d: adjusted[d] - max(req_twips[d], 480),
                    reverse=True,
                )
                for d in donors:
                    if d == j or deficit <= 0:
                        continue
                    spare = adjusted[d] - max(req_twips[d] + 100, 480)
                    if spare <= 40:
                        continue
                    take = min(deficit, spare)
                    adjusted[d] -= take
                    adjusted[j] += take
                    deficit -= take

            if adjusted == widths:
                return
            for gc, new_w in zip(grid_cols, adjusted):
                gc.set(qn("w:w"), str(new_w))
            for r in rows:
                tcs = r._tr.findall(qn("w:tc"))
                if len(tcs) != len(adjusted):
                    continue
                for tc, new_w in zip(tcs, adjusted):
                    tc_pr = tc.find(qn("w:tcPr"))
                    if tc_pr is None:
                        continue
                    tc_w = tc_pr.find(qn("w:tcW"))
                    if tc_w is not None and tc_w.get(qn("w:type")) in (None, "dxa"):
                        tc_w.set(qn("w:w"), str(new_w))
            changed = True

        def _merge_wrapped_cell_paragraphs(cell) -> None:
            nonlocal changed
            while True:
                paras = list(cell.paragraphs)
                if len(paras) < 2:
                    break
                merged_any = False
                for idx in range(len(paras) - 1):
                    p_prev, p_cur = paras[idx], paras[idx + 1]
                    if (
                        "graphicData" in p_prev._p.xml
                        or "pict" in p_prev._p.xml
                        or "graphicData" in p_cur._p.xml
                        or "pict" in p_cur._p.xml
                        or p_cur._p.xpath(".//w:hyperlink")
                    ):
                        continue
                    t_prev = p_prev.text.strip()
                    t_cur = p_cur.text.strip()
                    if not t_prev or not t_cur:
                        continue
                    should_join = (
                        t_prev.endswith("-")
                        or t_prev.count("(") > t_prev.count(")")
                        or t_prev.endswith((",", "/", ";", ":"))
                        or bool(re.match(r"^(?:\((?:\d+\s*(?:loop|loops|view|views|img|IP)|429|ms|%|VRAM|Autofallback|CPU|GPU|x86)|[KMGT]?B\)|view\)|loops\)|faces\))", t_cur, re.IGNORECASE))
                        or (t_cur[0].islower() and not re.match(r"^(?:[a-z]\)|[ivx]+\.)", t_cur))
                    )
                    if not should_join:
                        continue
                    p_runs = _all_paragraph_runs(p_prev)
                    last_run = next((r for r in reversed(p_runs) if r.text), None)
                    if last_run is not None and re.search(r"[A-Za-zÀ-ỹ]{2}-$", t_prev) and t_cur[0].islower() and not re.search(r"\d-$", t_prev):
                        last_run.text = re.sub(r"-\s*$", "", last_run.text) + t_cur
                    elif last_run is not None and re.search(r"\d-$", t_prev):
                        last_run.text = last_run.text.rstrip() + t_cur
                    elif last_run is not None:
                        sep = "" if last_run.text.endswith(" ") else " "
                        last_run.text += sep + t_cur
                    else:
                        continue
                    parent = p_cur._p.getparent()
                    if parent is not None:
                        parent.remove(p_cur._p)
                        changed = True
                        merged_any = True
                        break
                if not merged_any:
                    break

        def _process_tables(tables) -> None:
            nonlocal changed
            for tbl in list(tables):
                if _is_empty_ghost_table(tbl):
                    parent = tbl._tbl.getparent()
                    if parent is not None:
                        parent.remove(tbl._tbl)
                        changed = True
                    continue
                _compact_table_margins(tbl)
                _merge_wrapped_table_rows(tbl)
                _rebalance_table_header_widths(tbl)
                # Fold an immediately following tiny orphan wrap (e.g. 'MB)' or 'view)') into an unclosed cell of the last row
                nxt_sib = tbl._tbl.getnext()
                if nxt_sib is not None and nxt_sib.tag == qn("w:p") and tbl.rows:
                    sib_txt = "".join(t_el.text or "" for t_el in nxt_sib.xpath(".//w:t")).strip()
                    sib_has_media = ("graphicData" in nxt_sib.xml) or ("pict" in nxt_sib.xml)
                    if not sib_has_media and sib_txt and len(sib_txt) <= 22 and re.match(r"^(?:[KMGT]?B\)|[a-zà-ỹ\)\]]{2,}|view\)|loops\)|faces\))\.?$", sib_txt):
                        last_cells = list(tbl.rows[-1].cells)
                        for lc in reversed(last_cells):
                            lc_txt = " ".join(c_p.text.strip() for c_p in lc.paragraphs if c_p.text.strip())
                            if lc_txt and (lc_txt.count("(") > lc_txt.count(")") or lc_txt.endswith("-")):
                                target_p = lc.paragraphs[-1] if lc.paragraphs else lc.add_paragraph()
                                p_runs = _all_paragraph_runs(target_p)
                                last_run = next((r for r in reversed(p_runs) if r.text), None)
                                if last_run is not None and re.search(r"[A-Za-zÀ-ỹ]{2}-$", lc_txt) and sib_txt[0].islower():
                                    last_run.text = re.sub(r"-$", "", last_run.text) + sib_txt
                                elif last_run is not None and re.search(r"\d-$", lc_txt):
                                    last_run.text += sib_txt
                                elif last_run is not None:
                                    sep = "" if last_run.text.endswith(" ") else " "
                                    last_run.text += sep + sib_txt
                                else:
                                    sib_rpr = None
                                    for sr_el in nxt_sib.xpath(".//w:r"):
                                        r_pr_el = sr_el.find(qn("w:rPr"))
                                        if r_pr_el is not None:
                                            sib_rpr = copy.deepcopy(r_pr_el)
                                            break
                                    new_run = target_p.add_run(sib_txt)
                                    if sib_rpr is not None:
                                        old_rpr = new_run._r.find(qn("w:rPr"))
                                        if old_rpr is not None:
                                            new_run._r.remove(old_rpr)
                                        new_run._r.insert(0, sib_rpr)
                                sib_parent = nxt_sib.getparent()
                                if sib_parent is not None:
                                    sib_parent.remove(nxt_sib)
                                changed = True
                                break
                for row in tbl.rows:
                    if row.height_rule == WD_ROW_HEIGHT.EXACTLY:
                        row.height_rule = WD_ROW_HEIGHT.AT_LEAST
                        changed = True
                    tr_xml = row._tr.xml
                    row_has_media = ("graphicData" in tr_xml) or ("pict" in tr_xml) or bool(row._tr.xpath("./w:tc//w:tbl"))
                    row_text_len = len("".join(t_el.text or "" for c in row.cells for t_el in c._tc.xpath(".//w:t")).strip())
                    if not row_has_media and row_text_len <= 80 and row.height and row.height > Pt(34):
                        row.height = Pt(22)
                        changed = True
                    seen_tc_ids: set[int] = set()
                    for cell in row.cells:
                        tc_id = id(cell._tc)
                        if tc_id in seen_tc_ids:
                            continue
                        seen_tc_ids.add(tc_id)
                        _merge_wrapped_cell_paragraphs(cell)
                        _process_paragraphs(cell.paragraphs, compress_large_gaps=False)
                        if cell.tables:
                            _process_tables(cell.tables)

        def _normalize_reference_list_paragraphs(paragraphs) -> None:
            """Unify left margin and hanging indent across consecutive [N] bibliography entries."""
            nonlocal changed
            bib_groups: list[list] = []
            cur_group: list = []
            for p in paragraphs:
                txt = "".join(t_el.text or "" for t_el in p._p.xpath(".//w:t")).strip()
                if re.match(r"^\[\d{1,3}\]\s+\S", txt):
                    cur_group.append(p)
                else:
                    if len(cur_group) >= 2:
                        bib_groups.append(cur_group)
                    cur_group = []
            if len(cur_group) >= 2:
                bib_groups.append(cur_group)

            for grp in bib_groups:
                hanging_lefts = []
                hanging_firsts = []
                base_lefts = []
                for p in grp:
                    pf = p.paragraph_format
                    li = pf.left_indent.pt if pf.left_indent is not None else 0.0
                    fi = pf.first_line_indent.pt if pf.first_line_indent is not None else 0.0
                    if fi <= -4.0 and li >= 6.0:
                        hanging_lefts.append(li)
                        hanging_firsts.append(fi)
                        base_lefts.append(max(0.0, li + fi))
                    else:
                        base_lefts.append(max(0.0, li))

                if not hanging_firsts:
                    continue
                hanging_lefts.sort()
                hanging_firsts.sort()
                base_lefts.sort()
                target_base = base_lefts[len(base_lefts) // 2]
                target_hang = hanging_firsts[len(hanging_firsts) // 2]
                target_left = round(target_base - target_hang, 1)
                target_first = round(target_hang, 1)

                for p in grp:
                    pf = p.paragraph_format
                    cur_li = pf.left_indent.pt if pf.left_indent is not None else 0.0
                    cur_fi = pf.first_line_indent.pt if pf.first_line_indent is not None else 0.0
                    if abs(cur_li - target_left) > 1.0 or abs(cur_fi - target_first) > 1.0:
                        pf.left_indent = Pt(target_left)
                        pf.first_line_indent = Pt(target_first)
                        changed = True
                    if pf.right_indent is not None and Pt(0) < pf.right_indent <= Pt(12):
                        pf.right_indent = Pt(0)
                        changed = True

        compress_gaps = len(doc.paragraphs) >= 6
        _process_paragraphs(doc.paragraphs, compress_large_gaps=compress_gaps)
        _normalize_reference_list_paragraphs(doc.paragraphs)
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
                finally:
                    if num_pages > 12:
                        try:
                            page.sections.reset()
                        except Exception:
                            pass
                        if idx % 15 == 0:
                            gc.collect()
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
