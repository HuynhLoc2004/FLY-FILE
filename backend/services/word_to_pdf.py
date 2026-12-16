"""Word (.docx / .doc) to PDF conversion.

Priority order (100% offline, no external AI API limits):
1. Headless LibreOffice Writer (Linux / Docker / Windows if installed):
   highest layout fidelity for multi-page documents, headers/footers, tables,
   multi-column sections, page breaks, and legacy .doc files.
2. Microsoft Word COM automation (Windows hosts with Office installed):
   exact Word pagination and formatting for both .docx and .doc.
3. Direct python-docx XML → HTML → WeasyPrint / xhtml2pdf fallback:
   preserves page size, margins, page breaks, fonts, spacing, alignment,
   multi-column sections, inline images, and real table borders/widths when
   neither LibreOffice nor Microsoft Word is available.
"""

from __future__ import annotations

import base64
import html as html_lib
import io
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Callable

from bs4 import BeautifulSoup
from docx import Document
from docx.oxml.ns import qn
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from xhtml2pdf import default as pisa_default
from xhtml2pdf import pisa

logger = logging.getLogger(__name__)
_FONT_LOCK = threading.Lock()

ProgressCallback = Callable[[int, str, int | None, int | None], None]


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


def _detect_word_extension(word_bytes: bytes, filename: str = "") -> str:
    lower_name = (filename or "").lower()
    if lower_name.endswith(".doc") and not lower_name.endswith(".docx"):
        return ".doc"
    if word_bytes.startswith(b"\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1"):
        return ".doc"
    return ".docx"


def _unicode_font_path() -> Path | None:
    """Find a font that contains Vietnamese glyphs on local and Linux hosts."""
    configured = os.getenv("PDF_FONT_PATH")
    candidates = [
        Path(configured) if configured else None,
        Path(__file__).resolve().parent.parent / "assets" / "fonts" / "NotoSans-Regular.ttf",
        Path(r"C:\Windows\Fonts\arial.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
    ]
    return next((path for path in candidates if path and path.is_file()), None)


def _maximum_table_columns(body_html: str) -> int:
    soup = BeautifulSoup(body_html, "html.parser")
    maximum = 0
    for row in soup.select("table tr"):
        columns = 0
        for cell in row.find_all(["td", "th"], recursive=False):
            try:
                columns += max(1, int(cell.get("colspan", 1)))
            except (TypeError, ValueError):
                columns += 1
        maximum = max(maximum, columns)
    return maximum


def _register_unicode_font() -> bool:
    """Register the TTF directly, avoiding xhtml2pdf's lossy base-14 fallback."""
    font = _unicode_font_path()
    if font is None:
        return False
    with _FONT_LOCK:
        if "FlyUnicode" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("FlyUnicode", str(font)))
            pdfmetrics.registerFontFamily(
                "FlyUnicode",
                normal="FlyUnicode",
                bold="FlyUnicode",
                italic="FlyUnicode",
                boldItalic="FlyUnicode",
            )
        pisa_default.DEFAULT_FONT["flyunicode"] = "FlyUnicode"
    return True


def _convert_via_libreoffice(word_bytes: bytes, ext: str = ".docx") -> bytes | None:
    """High-fidelity Word to PDF conversion via headless LibreOffice."""
    win_lo = Path(r"C:\Program Files\LibreOffice\program\soffice.exe")
    lo_bin = (
        shutil.which("libreoffice")
        or shutil.which("soffice")
        or (str(win_lo) if os.name == "nt" and win_lo.is_file() else None)
    )
    if not lo_bin:
        return None

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        doc_path = tmp_path / f"document{ext}"
        user_dir = tmp_path / "lo_profile"
        user_dir.mkdir(parents=True, exist_ok=True)
        doc_path.write_bytes(word_bytes)

        cmd = [
            str(lo_bin),
            "--headless",
            "--invisible",
            "--nodefault",
            "--nofirststartwizard",
            "--norestore",
            f"-env:UserInstallation=file://{user_dir.as_posix()}",
            "--convert-to",
            "pdf",
            "--outdir",
            str(tmp_path),
            str(doc_path),
        ]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
            pdf_path = tmp_path / "document.pdf"
            if pdf_path.is_file():
                data = pdf_path.read_bytes()
                if data.startswith(b"%PDF-"):
                    return data
            logger.warning(
                "LibreOffice failed (code %s): %s",
                res.returncode,
                res.stderr.decode("utf-8", errors="ignore"),
            )
        except Exception as exc:
            logger.warning("LibreOffice execution error: %s", exc)
    return None


def _convert_via_windows_word(word_bytes: bytes, ext: str = ".docx") -> bytes | None:
    """High-fidelity Word to PDF conversion via Microsoft Word COM on Windows."""
    if os.name != "nt":
        return None

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        doc_path = tmp_path / f"document{ext}"
        pdf_path = tmp_path / "document.pdf"
        doc_path.write_bytes(word_bytes)

        in_str = str(doc_path.resolve()).replace("'", "''")
        out_str = str(pdf_path.resolve()).replace("'", "''")

        ps_script = f"""
$ErrorActionPreference = "Stop"
$w = New-Object -ComObject Word.Application
$w.Visible = $false
$w.DisplayAlerts = 0
$doc = $null
try {{
    $doc = $w.Documents.Open('{in_str}', $false, $true, $false)
    $doc.ExportAsFixedFormat('{out_str}', 17)
}} finally {{
    if ($doc -ne $null) {{
        try {{ $doc.Close($false) }} catch {{}}
        [void][System.Runtime.Interopservices.Marshal]::ReleaseComObject($doc)
    }}
    if ($w -ne $null) {{
        try {{
            if ($w.NormalTemplate -ne $null) {{ $w.NormalTemplate.Saved = $true }}
        }} catch {{}}
        try {{ $w.Quit([ref]0) }} catch {{ try {{ $w.Quit() }} catch {{}} }}
        [void][System.Runtime.Interopservices.Marshal]::ReleaseComObject($w)
    }}
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
}}
"""
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
            )
            if pdf_path.is_file() and pdf_path.stat().st_size > 0:
                data = pdf_path.read_bytes()
                if data.startswith(b"%PDF-"):
                    return data
            if res.stderr:
                logger.info(
                    "Windows Word COM exited with %s: %s",
                    res.returncode,
                    res.stderr.decode("utf-8", errors="ignore")[:300],
                )
        except Exception as exc:
            logger.info("Windows Word COM unavailable: %s", exc)
    return None


# ── Pure-Python XML → HTML fallback preserving DOCX geometry & styles ────────

def _emu_to_pt(val: int | None, default: float) -> float:
    if val is None:
        return default
    return round(val / 12700.0, 2)


def _twips_to_pt(val: str | int | None, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        return round(int(val) / 20.0, 2)
    except (TypeError, ValueError):
        return default


def _extract_section_meta(sect_pr, fallback: dict | None = None) -> dict:
    base = dict(fallback or {
        "width_pt": 595.28,
        "height_pt": 841.89,
        "top_pt": 54.0,
        "bottom_pt": 54.0,
        "left_pt": 54.0,
        "right_pt": 54.0,
        "cols": 1,
        "col_gap_pt": 18.0,
        "break_type": "nextPage",
    })
    if sect_pr is None:
        return base

    pg_sz = sect_pr.find(qn("w:pgSz"))
    if pg_sz is not None:
        w = pg_sz.get(qn("w:w"))
        h = pg_sz.get(qn("w:h"))
        orient = pg_sz.get(qn("w:orient"))
        w_pt = _twips_to_pt(w, base["width_pt"])
        h_pt = _twips_to_pt(h, base["height_pt"])
        if orient == "landscape" and w_pt < h_pt:
            w_pt, h_pt = h_pt, w_pt
        base["width_pt"] = w_pt
        base["height_pt"] = h_pt

    pg_mar = sect_pr.find(qn("w:pgMar"))
    if pg_mar is not None:
        base["top_pt"] = _twips_to_pt(pg_mar.get(qn("w:top")), base["top_pt"])
        base["bottom_pt"] = _twips_to_pt(pg_mar.get(qn("w:bottom")), base["bottom_pt"])
        base["left_pt"] = _twips_to_pt(pg_mar.get(qn("w:left")), base["left_pt"])
        base["right_pt"] = _twips_to_pt(pg_mar.get(qn("w:right")), base["right_pt"])

    cols_el = sect_pr.find(qn("w:cols"))
    if cols_el is not None:
        try:
            base["cols"] = max(1, int(cols_el.get(qn("w:num") or "1")))
        except (TypeError, ValueError):
            base["cols"] = 1
        base["col_gap_pt"] = max(6.0, _twips_to_pt(cols_el.get(qn("w:space")), 18.0))
    else:
        base["cols"] = 1

    type_el = sect_pr.find(qn("w:type"))
    base["break_type"] = type_el.get(qn("w:val")) if type_el is not None else "nextPage"
    return base


def _resolve_style_prop(style_obj, attr_chain: Callable):
    seen = set()
    cur = style_obj
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        val = attr_chain(cur)
        if val is not None:
            return val
        cur = getattr(cur, "base_style", None)
    return None


def _paragraph_align_css(p_el, style_obj) -> str | None:
    jc = p_el.xpath("./w:pPr/w:jc/@w:val")
    val = jc[0] if jc else None
    if not val and style_obj is not None:
        val = _resolve_style_prop(
            style_obj,
            lambda s: (
                s.element.xpath("./w:pPr/w:jc/@w:val")[0]
                if s.element.xpath("./w:pPr/w:jc/@w:val")
                else None
            ),
        )
    mapping = {
        "center": "center",
        "right": "right",
        "end": "right",
        "both": "justify",
        "distribute": "justify",
        "left": "left",
        "start": "left",
    }
    return mapping.get(val) if val else None


def _resolve_hyperlink_href(doc: Document, hyperlink_el) -> str | None:
    r_id = hyperlink_el.get(qn("r:id"))
    if r_id and r_id in doc.part.rels:
        rel = doc.part.rels[r_id]
        target = str(getattr(rel, "target_ref", "") or "").strip()
        if target:
            return target
    anchor = (hyperlink_el.get(qn("w:anchor")) or "").strip()
    if anchor:
        return f"#{anchor}"
    return None


def _hyperlink_to_html(doc: Document, hyperlink_el, default_pt: float | None = None) -> tuple[str, bool]:
    href = _resolve_hyperlink_href(doc, hyperlink_el)
    inner_parts: list[str] = []
    has_pb = False
    for sub_r in hyperlink_el.findall(qn("w:r")):
        r_html, r_pb = _run_to_html(doc, sub_r, default_pt=default_pt, inside_hyperlink=bool(href))
        if r_html:
            inner_parts.append(r_html)
        if r_pb:
            has_pb = True
    inner_html = "".join(inner_parts)
    if not inner_html:
        return "", has_pb
    if href:
        safe_href = html_lib.escape(href, quote=True)
        return (
            f'<a href="{safe_href}" style="color:#0563c1;text-decoration:underline">{inner_html}</a>',
            has_pb,
        )
    return inner_html, has_pb


def _run_to_html(
    doc: Document,
    r_el,
    default_pt: float | None = None,
    inside_hyperlink: bool = False,
) -> tuple[str, bool]:
    """Convert one <w:r> element into HTML + flag if it emitted an explicit page break."""
    has_page_break = bool(r_el.xpath("./w:br[@w:type='page']"))
    parts: list[str] = []

    r_pr = r_el.find(qn("w:rPr"))
    bold = False
    italic = False
    underline = False
    strike = False
    font_size_pt: float | None = default_pt
    color_hex: str | None = None

    if r_pr is not None:
        b_el = r_pr.find(qn("w:b"))
        if b_el is not None and b_el.get(qn("w:val")) not in ("0", "false"):
            bold = True
        i_el = r_pr.find(qn("w:i"))
        if i_el is not None and i_el.get(qn("w:val")) not in ("0", "false"):
            italic = True
        u_el = r_pr.find(qn("w:u"))
        if u_el is not None and u_el.get(qn("w:val")) not in ("none", "0", "false"):
            underline = True
        s_el = r_pr.find(qn("w:strike"))
        if s_el is not None and s_el.get(qn("w:val")) not in ("0", "false"):
            strike = True
        sz_el = r_pr.find(qn("w:sz"))
        if sz_el is not None and sz_el.get(qn("w:val")):
            try:
                font_size_pt = round(int(sz_el.get(qn("w:val"))) / 2.0, 1)
            except (TypeError, ValueError):
                pass
        c_el = r_pr.find(qn("w:color"))
        if c_el is not None:
            raw_c = (c_el.get(qn("w:val")) or "").strip()
            if re.fullmatch(r"[0-9A-Fa-f]{6}", raw_c) and raw_c.upper() != "AUTO":
                color_hex = f"#{raw_c}"
        w_el = r_pr.find(qn("w:w"))
        if w_el is not None and w_el.get(qn("w:val")):
            try:
                scale_val = int(w_el.get(qn("w:val")))
                if 80 <= scale_val <= 97 and font_size_pt:
                    font_size_pt = round(font_size_pt * max(0.94, scale_val / 100.0), 1)
            except (TypeError, ValueError):
                pass

    # Handle inline images inside <w:drawing>
    for blip in r_el.xpath(".//a:blip"):
        r_embed = blip.get(qn("r:embed"))
        if not r_embed or r_embed not in doc.part.related_parts:
            continue
        try:
            img_part = doc.part.related_parts[r_embed]
            img_bytes = img_part.blob
            mime = img_part.content_type or "image/png"
            b64 = base64.b64encode(img_bytes).decode("ascii")
            extents = r_el.xpath(".//wp:extent")
            width_attr = ""
            if extents:
                cx = extents[0].get("cx")
                if cx and cx.isdigit():
                    width_pt = _emu_to_pt(int(cx), 200.0)
                    width_attr = f' style="width:{width_pt:.1f}pt;max-width:100%;height:auto;"'
            parts.append(f'<img src="data:{mime};base64,{b64}"{width_attr}/>')
        except Exception:
            logger.debug("Failed extracting inline image from DOCX", exc_info=True)

    text_chunks: list[str] = []
    for child in r_el:
        tag = child.tag
        if tag == qn("w:t"):
            if child.text:
                text_chunks.append(html_lib.escape(child.text, quote=False))
        elif tag == qn("w:tab"):
            text_chunks.append("&emsp;&emsp;")
        elif tag == qn("w:br"):
            if child.get(qn("w:type")) != "page":
                text_chunks.append("<br/>")
        elif tag == qn("w:cr"):
            text_chunks.append("<br/>")
        elif tag == qn("w:hyperlink"):
            # Defensive fallback for malformed DOCXs that nest <w:hyperlink> inside <w:r>
            hl_html, hl_pb = _hyperlink_to_html(doc, child, default_pt=font_size_pt or default_pt)
            if hl_html:
                parts.append(hl_html)
            if hl_pb:
                has_page_break = True

    text_html = "".join(text_chunks)
    if text_html:
        styles: list[str] = []
        if font_size_pt:
            styles.append(f"font-size:{font_size_pt:.1f}pt")
        if bold:
            styles.append("font-weight:bold")
        if italic:
            styles.append("font-style:italic")
        if underline and strike:
            styles.append("text-decoration:underline line-through")
        elif underline and not inside_hyperlink:
            styles.append("text-decoration:underline")
        elif strike:
            styles.append("text-decoration:line-through")
        if color_hex:
            styles.append(f"color:{color_hex}")
        if styles:
            parts.append(f'<span style="{";".join(styles)}">{text_html}</span>')
        else:
            parts.append(text_html)

    return "".join(parts), has_page_break


def _paragraph_to_html(doc: Document, p_el, style_map: dict, in_table: bool = False) -> tuple[str, bool]:
    p_pr = p_el.find(qn("w:pPr"))
    style_id = None
    if p_pr is not None:
        ps = p_pr.find(qn("w:pStyle"))
        if ps is not None:
            style_id = ps.get(qn("w:val"))
    style_obj = style_map.get(style_id)

    page_break_before = bool(p_pr is not None and p_pr.find(qn("w:pageBreakBefore")) is not None)

    default_pt = None
    if style_obj is not None:
        default_pt = _resolve_style_prop(
            style_obj,
            lambda s: round(s.font.size.pt, 1) if getattr(s.font, "size", None) else None,
        )

    p_styles: list[str] = []
    align = _paragraph_align_css(p_el, style_obj)
    if align:
        p_styles.append(f"text-align:{align}")

    if p_pr is not None:
        sp = p_pr.find(qn("w:spacing"))
        if sp is not None:
            sb = sp.get(qn("w:before"))
            sa = sp.get(qn("w:after"))
            line = sp.get(qn("w:line"))
            line_rule = sp.get(qn("w:lineRule")) or "auto"
            if sb is not None:
                p_styles.append(f"margin-top:{_twips_to_pt(sb, 0.0):.1f}pt")
            else:
                p_styles.append("margin-top:0")
            if sa is not None:
                p_styles.append(f"margin-bottom:{_twips_to_pt(sa, 0.0):.1f}pt")
            else:
                p_styles.append(f"margin-bottom:{'1pt' if in_table else '3pt'}")
            if line and line.isdigit():
                if line_rule == "auto":
                    ratio = max(1.0, min(2.5, int(line) / 240.0))
                    p_styles.append(f"line-height:{ratio:.2f}")
                else:
                    p_styles.append(f"line-height:{_twips_to_pt(line, 12.0):.1f}pt")
        else:
            p_styles.append(f"margin:0 0 {'1pt' if in_table else '3pt'} 0")

        ind = p_pr.find(qn("w:ind"))
        if ind is not None:
            left_i = ind.get(qn("w:left")) or ind.get(qn("w:start"))
            first_i = ind.get(qn("w:firstLine"))
            hanging_i = ind.get(qn("w:hanging"))
            if left_i:
                p_styles.append(f"margin-left:{_twips_to_pt(left_i, 0.0):.1f}pt")
            if first_i:
                p_styles.append(f"text-indent:{_twips_to_pt(first_i, 0.0):.1f}pt")
            elif hanging_i:
                p_styles.append(f"text-indent:-{_twips_to_pt(hanging_i, 0.0):.1f}pt")
    else:
        p_styles.append(f"margin:0 0 {'1pt' if in_table else '3pt'} 0")

    if page_break_before:
        p_styles.append("page-break-before:always")

    is_list_item = bool(p_pr is not None and p_pr.find(qn("w:numPr")) is not None)
    inner_parts: list[str] = []
    if is_list_item:
        inner_parts.append("• ")

    trailing_page_break = False
    for child in p_el:
        if child.tag == qn("w:r"):
            r_html, r_pb = _run_to_html(doc, child, default_pt=default_pt)
            if r_html:
                inner_parts.append(r_html)
            if r_pb:
                trailing_page_break = True
        elif child.tag == qn("w:hyperlink"):
            hl_html, hl_pb = _hyperlink_to_html(doc, child, default_pt=default_pt)
            if hl_html:
                inner_parts.append(hl_html)
            if hl_pb:
                trailing_page_break = True
        elif child.tag == qn("w:bookmarkStart"):
            bm_name = (child.get(qn("w:name")) or "").strip()
            if bm_name and not bm_name.startswith("_"):
                inner_parts.append(f'<a id="{html_lib.escape(bm_name, quote=True)}"></a>')

    content = "".join(inner_parts)
    if not content and trailing_page_break:
        return '<div class="docx-page-break"></div>', False
    if not content:
        content = "&nbsp;"

    style_attr = f' style="{";".join(p_styles)}"' if p_styles else ""
    p_html = f"<p{style_attr}>{content}</p>"
    if trailing_page_break:
        p_html += '<div class="docx-page-break"></div>'
    return p_html, False


def _border_is_visible(border_el) -> bool:
    if border_el is None:
        return False
    val = (border_el.get(qn("w:val")) or "").lower()
    return val not in ("", "none", "nil")


def _table_border_defaults(tbl_el, style_map: dict) -> dict[str, bool]:
    """Detect whether the table actually has visible borders instead of forcing black grids."""
    visible = {k: False for k in ("top", "bottom", "left", "right", "insideH", "insideV")}
    tbl_pr = tbl_el.find(qn("w:tblPr"))
    if tbl_pr is None:
        return visible

    tbl_style_el = tbl_pr.find(qn("w:tblStyle"))
    style_name = (tbl_style_el.get(qn("w:val")) or "").lower() if tbl_style_el is not None else ""
    if "grid" in style_name or "tablegrid" in style_name:
        visible = {k: True for k in visible}

    if style_name and style_name in style_map:
        st_borders = style_map[style_name].element.find(qn("w:tblBorders"))
        if st_borders is not None:
            for side in visible:
                el = st_borders.find(qn(f"w:{side}"))
                if el is not None:
                    visible[side] = _border_is_visible(el)

    tbl_borders = tbl_pr.find(qn("w:tblBorders"))
    if tbl_borders is not None:
        for side in visible:
            el = tbl_borders.find(qn(f"w:{side}"))
            if el is not None:
                visible[side] = _border_is_visible(el)

    return visible


def _table_to_html(doc: Document, tbl_el, style_map: dict) -> str:
    grid_cols = tbl_el.xpath("./w:tblGrid/w:gridCol/@w:w")
    col_widths_twips = []
    for w in grid_cols:
        try:
            col_widths_twips.append(max(1, int(w)))
        except (TypeError, ValueError):
            col_widths_twips.append(1000)
    total_twips = sum(col_widths_twips) if col_widths_twips else 0

    table_borders = _table_border_defaults(tbl_el, style_map)
    rows = tbl_el.findall(qn("w:tr"))
    if not rows:
        return ""

    # Pre-scan vertical merges (vMerge) so rowspans are accurate.
    num_rows = len(rows)
    grid_cells: list[list[dict | None]] = []
    for r_idx, tr in enumerate(rows):
        row_entries: list[dict | None] = []
        for tc in tr.findall(qn("w:tc")):
            tc_pr = tc.find(qn("w:tcPr"))
            colspan = 1
            if tc_pr is not None:
                gs = tc_pr.find(qn("w:gridSpan"))
                if gs is not None and gs.get(qn("w:val")):
                    try:
                        colspan = max(1, int(gs.get(qn("w:val"))))
                    except (TypeError, ValueError):
                        colspan = 1
            vm = tc_pr.find(qn("w:vMerge")) if tc_pr is not None else None
            vm_state = None
            if vm is not None:
                vm_state = "restart" if vm.get(qn("w:val")) == "restart" else "continue"
            row_entries.append({
                "tc": tc,
                "colspan": colspan,
                "rowspan": 1,
                "vm_state": vm_state,
                "skip": vm_state == "continue",
                "col_idx": len(row_entries),
            })
            for _ in range(colspan - 1):
                row_entries.append(None)
        grid_cells.append(row_entries)

    # Resolve rowspans upwards
    max_cols = max((len(r) for r in grid_cells), default=0)
    for c_idx in range(max_cols):
        active_master = None
        for r_idx in range(num_rows):
            if c_idx >= len(grid_cells[r_idx]):
                active_master = None
                continue
            entry = grid_cells[r_idx][c_idx]
            if entry is None:
                continue
            if entry["vm_state"] == "continue" and active_master is not None:
                active_master["rowspan"] += 1
                entry["skip"] = True
            else:
                active_master = entry

    rows_html: list[str] = []
    for r_idx, row_entries in enumerate(grid_cells):
        cells_html: list[str] = []
        for c_idx, entry in enumerate(row_entries):
            if entry is None or entry["skip"]:
                continue
            tc = entry["tc"]
            tc_pr = tc.find(qn("w:tcPr"))

            cell_styles: list[str] = ["vertical-align:top", "overflow-wrap:anywhere", "word-break:break-word"]
            if total_twips > 0 and c_idx < len(col_widths_twips):
                span_w = sum(col_widths_twips[c_idx:c_idx + entry["colspan"]])
                pct = max(2.0, min(100.0, span_w / total_twips * 100.0))
                cell_styles.append(f"width:{pct:.2f}%")

            # Per-cell borders override table defaults
            side_map = {
                "top": ("top", "insideH"),
                "bottom": ("bottom", "insideH"),
                "left": ("left", "insideV"),
                "right": ("right", "insideV"),
            }
            tc_borders = tc_pr.find(qn("w:tcBorders")) if tc_pr is not None else None
            for css_side, (edge_key, inner_key) in side_map.items():
                is_edge = (
                    (css_side == "top" and r_idx == 0)
                    or (css_side == "bottom" and r_idx + entry["rowspan"] >= num_rows)
                    or (css_side == "left" and c_idx == 0)
                    or (css_side == "right" and c_idx + entry["colspan"] >= max_cols)
                )
                vis = table_borders[edge_key if is_edge else inner_key]
                if tc_borders is not None:
                    b_el = tc_borders.find(qn(f"w:{css_side}"))
                    if b_el is not None:
                        vis = _border_is_visible(b_el)
                cell_styles.append(f"border-{css_side}:{'1px solid #222' if vis else 'none'}")

            if tc_pr is not None:
                shd = tc_pr.find(qn("w:shd"))
                if shd is not None:
                    fill = (shd.get(qn("w:fill")) or "").strip()
                    if re.fullmatch(r"[0-9A-Fa-f]{6}", fill) and fill.upper() != "FFFFFF":
                        cell_styles.append(f"background-color:#{fill}")
                va = tc_pr.find(qn("w:vAlign"))
                if va is not None and va.get(qn("w:val")) in ("center", "bottom"):
                    vval = "middle" if va.get(qn("w:val")) == "center" else "bottom"
                    cell_styles[0] = f"vertical-align:{vval}"

            cell_inner: list[str] = []
            for child in tc:
                if child.tag == qn("w:p"):
                    p_html, _ = _paragraph_to_html(doc, child, style_map, in_table=True)
                    cell_inner.append(p_html)
                elif child.tag == qn("w:tbl"):
                    cell_inner.append(_table_to_html(doc, child, style_map))

            attrs = []
            if entry["colspan"] > 1:
                attrs.append(f'colspan="{entry["colspan"]}"')
            if entry["rowspan"] > 1:
                attrs.append(f'rowspan="{entry["rowspan"]}"')
            attr_str = (" " + " ".join(attrs)) if attrs else ""
            cells_html.append(f'<td{attr_str} style="{";".join(cell_styles)}">{"".join(cell_inner)}</td>')

        rows_html.append(f'<tr style="page-break-inside:avoid">{"".join(cells_html)}</tr>')

    return (
        '<table style="width:100%;border-collapse:collapse;table-layout:fixed;margin:0 0 6pt 0">'
        + "".join(rows_html)
        + "</table>"
    )


def _docx_to_html_enhanced(word_bytes: bytes) -> tuple[str, dict]:
    """Convert DOCX XML directly to structured HTML keeping page geometry, margins, tables & columns."""
    doc = Document(io.BytesIO(word_bytes))
    style_map = {}
    for s in doc.styles:
        if getattr(s, "style_id", None):
            style_map[s.style_id] = s
            style_map.setdefault(s.style_id.lower(), s)
        if getattr(s, "name", None):
            style_map.setdefault(s.name.lower(), s)

    body_el = doc.element.body
    body_sect_pr = body_el.find(qn("w:sectPr"))
    default_meta = _extract_section_meta(body_sect_pr)

    # Collect section-by-section content preserving exact order of paragraphs & tables.
    sections: list[tuple[dict, list[str]]] = []
    current_fragments: list[str] = []

    for child in body_el:
        tag = child.tag
        if tag == qn("w:sectPr"):
            continue

        if tag == qn("w:p"):
            p_html, _ = _paragraph_to_html(doc, child, style_map)
            current_fragments.append(p_html)

            p_pr = child.find(qn("w:pPr"))
            inline_sect = p_pr.find(qn("w:sectPr")) if p_pr is not None else None
            if inline_sect is not None:
                sec_meta = _extract_section_meta(inline_sect, default_meta)
                sections.append((sec_meta, current_fragments))
                current_fragments = []
        elif tag == qn("w:tbl"):
            current_fragments.append(_table_to_html(doc, child, style_map))

    if current_fragments or not sections:
        sections.append((default_meta, current_fragments))

    section_html_parts: list[str] = []
    for idx, (meta, frags) in enumerate(sections):
        cols = meta["cols"]
        classes = [f"docx-section", f"cols-{cols}"]
        extra_style = ""
        if idx > 0 and meta.get("break_type") != "continuous":
            extra_style = ' style="page-break-before:always"'
        if cols > 1:
            extra_style = (
                f' style="{"page-break-before:always;" if (idx > 0 and meta.get("break_type") != "continuous") else ""}'
                f'column-count:{cols};-webkit-column-count:{cols};column-gap:{meta["col_gap_pt"]:.1f}pt;"'
            )
        section_html_parts.append(
            f'<div class="{" ".join(classes)}"{extra_style}>{"".join(frags)}</div>'
        )

    return "".join(section_html_parts), default_meta


def _html_document(body_html: str, page_meta: dict | None = None) -> str:
    max_columns = _maximum_table_columns(body_html)
    is_wide = max_columns >= 8
    is_extra_wide = max_columns >= 12

    if is_extra_wide:
        page_size = "A3 landscape"
        page_margin = "8mm"
        table_font_size = "6.5pt"
        cell_padding = "1.5pt"
    elif is_wide:
        page_size = "A4 landscape"
        page_margin = "10mm"
        table_font_size = "7pt"
        cell_padding = "2pt"
    elif page_meta:
        page_size = f'{page_meta["width_pt"]:.1f}pt {page_meta["height_pt"]:.1f}pt'
        page_margin = (
            f'{page_meta["top_pt"]:.1f}pt {page_meta["right_pt"]:.1f}pt '
            f'{page_meta["bottom_pt"]:.1f}pt {page_meta["left_pt"]:.1f}pt'
        )
        table_font_size = "9.5pt"
        cell_padding = "3pt 4pt"
    else:
        page_size = "A4 portrait"
        page_margin = "15mm 15mm 15mm 15mm"
        table_font_size = "9.5pt"
        cell_padding = "3pt 4pt"

    family = '"DejaVu Sans", "Liberation Sans", Arial, sans-serif'
    if _unicode_font_path():
        family = '"FlyUnicode", "DejaVu Sans", "Liberation Sans", Arial, sans-serif'

    css = (
        f"@page{{size:{page_size};margin:{page_margin};}}"
        + f"html,body{{font-family:{family};font-size:10.5pt;line-height:1.25;color:#000;}}"
        + "body{margin:0;padding:0;}"
        + f"h1,h2,h3,h4,h5,h6{{font-family:{family};page-break-after:avoid;margin:8pt 0 4pt;}}"
        + f"table{{width:100%;border-collapse:collapse;margin:0 0 6pt;font-size:{table_font_size};}}"
        + f"td,th{{padding:{cell_padding};}}"
        + "tr{page-break-inside:avoid;}img{max-width:100%;height:auto;}"
        + "ul,ol{margin:0 0 4pt 14pt;padding:0;}li{margin-bottom:1.5pt;}"
        + ".docx-page-break{page-break-before:always;height:0;margin:0;padding:0;}"
        + ".docx-section{width:100%;}"
        + ".docx-section.cols-2{column-count:2;-webkit-column-count:2;column-gap:16pt;text-align:justify;}"
        + ".docx-section.cols-3{column-count:3;-webkit-column-count:3;column-gap:12pt;text-align:justify;}"
    )
    return (
        '<!DOCTYPE html><html lang="vi"><head><meta charset="UTF-8">'
        f"<style>{css}</style></head><body>{body_html}</body></html>"
    )


def _convert_via_html(word_bytes: bytes) -> bytes:
    """Render DOCX bytes via direct XML → HTML → WeasyPrint / xhtml2pdf."""
    body_html, page_meta = _docx_to_html_enhanced(word_bytes)
    document_html = _html_document(body_html, page_meta=page_meta)

    try:
        from weasyprint import HTML as WeasyHTML
        return WeasyHTML(string=document_html).write_pdf()
    except Exception as exc:
        logger.warning("WeasyPrint conversion failed: %s; falling back to xhtml2pdf", exc)

    if not _register_unicode_font():
        raise RuntimeError(
            "Máy chủ chưa có font Unicode. Hãy cài DejaVu Sans hoặc cấu hình PDF_FONT_PATH."
        )
    output = io.BytesIO()
    status = pisa.CreatePDF(
        src=io.BytesIO(document_html.encode("utf-8")),
        dest=output,
    )
    if status.err:
        raise RuntimeError(f"Không thể tạo PDF (mã lỗi {status.err}).")
    return output.getvalue()


def convert_word_bytes_to_pdf_bytes(
    word_bytes: bytes,
    filename: str = "document.docx",
    progress_callback: ProgressCallback | None = None,
) -> bytes:
    if not word_bytes:
        raise ValueError("File Word trống.")

    ext = _detect_word_extension(word_bytes, filename)
    _emit_progress(progress_callback, 12, "Đang kiểm tra tài liệu Word...", None, None)

    # 1. Native headless LibreOffice conversion (Linux / Docker / installed on Windows)
    _emit_progress(progress_callback, 30, "Đang chuyển đổi tài liệu Word sang PDF (giữ nguyên bố cục)...", None, None)
    lo_result = _convert_via_libreoffice(word_bytes, ext=ext)
    if lo_result:
        _emit_progress(progress_callback, 95, "Đang hoàn tất file PDF...", None, None)
        return lo_result

    # 2. Native Microsoft Word COM automation (Windows hosts with Office installed)
    win_result = _convert_via_windows_word(word_bytes, ext=ext)
    if win_result:
        _emit_progress(progress_callback, 95, "Đang hoàn tất file PDF...", None, None)
        return win_result

    if ext == ".doc":
        raise ValueError(
            "File .doc cũ cần LibreOffice hoặc Microsoft Word trên máy chủ để chuyển đổi giữ nguyên bố cục. "
            "Vui lòng lưu lại thành .docx hoặc dùng bản deploy Docker."
        )

    # 3. Direct XML → HTML → WeasyPrint / xhtml2pdf fallback
    _emit_progress(progress_callback, 55, "Đang dựng cấu trúc trang, bảng biểu và font Unicode...", None, None)
    pdf_bytes = _convert_via_html(word_bytes)
    _emit_progress(progress_callback, 95, "Đang hoàn tất file PDF...", None, None)
    return pdf_bytes
