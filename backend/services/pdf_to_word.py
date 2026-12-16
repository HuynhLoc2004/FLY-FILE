"""
PDF → Word (DOCX) Converter.
- Hỗ trợ tài liệu nhiều trang tổng quát bằng pdf2docx (giữ cột, bảng, lề, header/footer, ảnh)
  kèm báo cáo tiến độ từng trang cho SSE queue.
- Tự động nhận diện trang scan để chạy OCR offline (Tesseract vie+eng → RapidOCR fallback),
  không phụ thuộc AI API bên ngoài.
- Bộ fallback nội bộ tôn trọng ngắt trang, cỡ chữ thực, bảng biểu và bố cục trái/phải.
"""

from __future__ import annotations

import gc
import io
import logging
import os
import re
from typing import Callable
import unicodedata

import fitz  # PyMuPDF
from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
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


def _span_text_with_spacing(spans: list[dict]) -> list[dict]:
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
        result.append({
            "text": text,
            "bold": bool(span.get("flags", 0) & 16),
            "italic": bool(span.get("flags", 0) & 2),
            "size": round(float(span.get("size") or 11), 1),
            "color": None if raw_color == 0 else f"#{raw_color:06X}",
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
                line_runs = _span_text_with_spacing(ln["spans"])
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
            })

    for rdata in all_runs:
        run = p.add_run(rdata["text"])
        run.font.name = "Times New Roman"
        run.font.size = Pt(rdata["size"])
        run.bold = rdata["bold"]
        run.italic = rdata["italic"]
        color_hex = rdata.get("color")
        if color_hex and len(color_hex) == 7 and color_hex.startswith("#"):
            try:
                r = int(color_hex[1:3], 16)
                g = int(color_hex[3:5], 16)
                b = int(color_hex[5:7], 16)
                run.font.color.rgb = RGBColor(r, g, b)
            except ValueError:
                pass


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

def _normalize_docx_bytes_unicode(docx_bytes: bytes) -> bytes:
    """Compose combining Vietnamese marks (NFD → NFC) without changing layout XML."""
    try:
        doc = Document(io.BytesIO(docx_bytes))
        changed = False

        def _norm_paragraphs(paragraphs) -> None:
            nonlocal changed
            for p in paragraphs:
                for run in p.runs:
                    if run.text:
                        cleaned = _clean_text(run.text)
                        if cleaned != run.text:
                            run.text = cleaned
                            changed = True

        def _norm_tables(tables) -> None:
            for tbl in tables:
                for row in tbl.rows:
                    for cell in row.cells:
                        _norm_paragraphs(cell.paragraphs)
                        if cell.tables:
                            _norm_tables(cell.tables)

        _norm_paragraphs(doc.paragraphs)
        _norm_tables(doc.tables)
        for sec in doc.sections:
            for hf in (sec.header, sec.footer, sec.first_page_header, sec.first_page_footer):
                if hf is not None:
                    _norm_paragraphs(hf.paragraphs)
                    _norm_tables(hf.tables)

        if not changed:
            return docx_bytes
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()
    except Exception:
        logger.debug("Skipping DOCX Unicode normalization pass", exc_info=True)
        return docx_bytes


def _convert_with_pdf2docx(
    pdf_bytes: bytes,
    total_pages: int,
    progress_callback: ProgressCallback | None = None,
) -> bytes | None:
    """Convert multi-page native PDF via pdf2docx with per-page progress updates."""
    from pdf2docx import Converter

    _emit_progress(
        progress_callback,
        12,
        f"Đang phân tích cấu trúc tài liệu ({total_pages} trang)...",
        None,
        total_pages,
    )

    cv = Converter(stream=pdf_bytes)
    try:
        settings = dict(cv.default_settings)
        settings["multi_processing"] = False
        settings["ignore_page_error"] = True

        cv.load_pages()
        cv.parse_document(**settings)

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
                page.parse(**settings)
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
        return _normalize_docx_bytes_unicode(data)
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
