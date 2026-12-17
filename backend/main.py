from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel
import asyncio, io, json, os, logging, traceback

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
except ImportError:
    # Production installs python-dotenv from requirements.txt. Keeping startup
    # compatible makes diagnostics possible in an older local virtualenv too.
    pass

from services.pdf_merger import merge_pdfs
from services.pdf_compressor import compress_pdf
from services.pdf_page_merger import merge_pages_by_manifest
from services.pdf_to_word import convert_pdf_bytes_to_docx_bytes, parse_pdf_to_blocks, build_docx_from_blocks
from services.word_to_pdf import convert_word_bytes_to_pdf_bytes
from services.job_queue import conversion_queue
from services.translation import build_docx_from_translation
from services.translation.html_extractor import pdf_to_html_pages

def _parse_max_file_size_mb() -> int:
    raw = os.environ.get("MAX_FREE_FILE_SIZE_MB", "20").strip()
    try:
        return max(1, min(100, int(raw)))
    except ValueError:
        return 20


MAX_FREE_FILE_SIZE_MB = _parse_max_file_size_mb()
MAX_FREE_FILE_SIZE_BYTES = MAX_FREE_FILE_SIZE_MB * 1024 * 1024


def _oversized_upload_detail(label: str, size_bytes: int | None = None) -> str:
    size_part = f" ({size_bytes / (1024 * 1024):.1f} MB)" if size_bytes is not None else ""
    return (
        f"{label}{size_part} vượt quá giới hạn miễn phí tối đa {MAX_FREE_FILE_SIZE_MB} MB. "
        "Vui lòng giảm dung lượng file (gói mở rộng dung lượng sẽ được bổ sung sau)."
    )


async def _read_validated_upload(file: UploadFile, label: str = "File tải lên") -> bytes:
    """Read an UploadFile in chunks and enforce MAX_FREE_FILE_SIZE_MB early."""
    declared_size = getattr(file, "size", None)
    if declared_size is not None and declared_size > MAX_FREE_FILE_SIZE_BYTES:
        raise HTTPException(status_code=413, detail=_oversized_upload_detail(label, declared_size))

    chunks: list[bytes] = []
    total = 0
    chunk_size = 1024 * 1024
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_FREE_FILE_SIZE_BYTES:
            raise HTTPException(status_code=413, detail=_oversized_upload_detail(label))
        chunks.append(chunk)
    return b"".join(chunks)


async def _read_validated_batch_uploads(files: list[UploadFile]) -> list[bytes]:
    """Read multiple uploads while enforcing per-file and total free-tier size limits."""
    contents: list[bytes] = []
    running_total = 0
    for f in files:
        data = await _read_validated_upload(f, f"File '{f.filename or 'tài liệu'}'")
        running_total += len(data)
        if running_total > MAX_FREE_FILE_SIZE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=_oversized_upload_detail("Tổng dung lượng các file", running_total),
            )
        contents.append(data)
    return contents

import urllib.parse
def make_safe_filename_header(filename: str) -> str:
    quoted = urllib.parse.quote(filename or "document")
    return f"attachment; filename*=UTF-8''{quoted}"

app = FastAPI(title="Fly FILE API", description="SmartPDF-powered backend for Fly FILE")
logger = logging.getLogger(__name__)

@app.get("/")
async def root():
    return {
        "service": "Fly FILE API",
        "status": "ok",
        "health": "/health",
        "docs": "/docs"
    }

@app.get("/health")
async def health_check():
    return {"status": "ok"}

@app.get("/api/build-info")
async def build_info():
    return {
        "status": "ok",
        "service": "Fly FILE API",
        "version": "v2.7.0",
        "deployment": "production",
        "max_file_size_mb": MAX_FREE_FILE_SIZE_MB,
        "features": [
            "queued-sse-conversion",
            "multi-page-pdf-to-word",
            "row-anchor-table-reconstruction",
            "offline-ocr-vie-eng",
            "libreoffice-word-to-pdf",
            "direct-xml-word-fallback",
            "free-tier-upload-limit",
        ]
    }

# CORS configuration
# When allow_credentials=True, browsers reject wildcard "*" origins.
# Using allow_origin_regex allows any HTTP/HTTPS origin (localhost, Vercel preview/production domains)
# while properly returning the caller's origin header.
cors_origins_env = os.environ.get("CORS_ORIGINS", "").strip()
if cors_origins_env and cors_origins_env != "*":
    allowed_origins = [orig.strip() for orig in cors_origins_env.split(",") if orig.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^https?://.*",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

@app.post("/api/merge")
async def api_merge(
    files: list[UploadFile] = File(...),
    rotations: str = Form(default="[]"),   # JSON array of ints, one per file
    output_name: str = Form(default=""),
):
    try:
        file_contents = await _read_validated_batch_uploads(files)
        rot_list = json.loads(rotations) if rotations else []
        merged_pdf = merge_pdfs(file_contents, rot_list if rot_list else None)
        base = output_name.strip() or (files[0].filename or "merged").rsplit(".", 1)[0]
        out_name = f"{base}_merged.pdf"
        return StreamingResponse(
            io.BytesIO(merged_pdf),
            media_type="application/pdf",
            headers={"Content-Disposition": make_safe_filename_header(out_name)}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/merge-pages")
async def api_merge_pages(
    files: list[UploadFile] = File(...),
    manifest: str = Form(...),
    output_name: str = Form(default=""),
):
    """Merge specific pages in a custom order.
    manifest JSON: [{ "file_index": 0, "page": 1, "rotation": 0 }, ...]
    """
    try:
        manifest_data = json.loads(manifest)
        file_contents = await _read_validated_batch_uploads(files)
        merged_pdf = merge_pages_by_manifest(file_contents, manifest_data)
        base = output_name.strip() or (files[0].filename or "merged").rsplit(".", 1)[0]
        out_name = f"{base}_merged.pdf"
        return StreamingResponse(
            io.BytesIO(merged_pdf),
            media_type="application/pdf",
            headers={"Content-Disposition": make_safe_filename_header(out_name)}
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/compress")
async def api_compress(
    file: UploadFile = File(...),
    level: str = Form("medium")
):
    try:
        # Validate file type - only PDF allowed
        filename = file.filename or ""
        if not filename.lower().endswith('.pdf'):
            raise HTTPException(
                status_code=400,
                detail=f"File không hợp lệ: '{filename}'. Công cụ Nén PDF chỉ hỗ trợ file PDF (.pdf)."
            )
        
        content = await _read_validated_upload(file, "File PDF")
        compressed = compress_pdf(content, level=level)
        return StreamingResponse(
            io.BytesIO(compressed),
            media_type="application/pdf",
            headers={"Content-Disposition": make_safe_filename_header(f"compressed_{file.filename}")}
        )
    except HTTPException:
        raise
    except Exception:
        import traceback
        tb = traceback.format_exc()
        raise HTTPException(status_code=500, detail=tb)

@app.post("/api/translate-pdf/html")
async def api_translate_pdf_html(
    file: UploadFile = File(...),
    pages: str | None = Form(None),
):
    """
    HTML-based translation pipeline:
    - Text PDFs: PDF → structured HTML → Gemini translates preserving all tags/styles
    - Scanned/image PDFs: render page → PNG → Gemini Vision (reads layout visually, no OCR errors)
    Paired pages (e.g. tax slip page1+page2) are sent as a combined image to Gemini.
    """
    import base64
    import fitz  # PyMuPDF
    import re as _re
    from services.translation.html_translator import (
        TranslationConfigurationError,
        TranslationProviderError,
        get_gemini_api_key,
        translate_html_pages,
        translate_pdf_page_to_html,
    )

    def _extract_pages_as_pdf_b64(pdf_bytes: bytes, *page_nums: int) -> str:
        """Extract one or more pages from a PDF and return as base64 PDF bytes."""
        src = fitz.open(stream=pdf_bytes, filetype="pdf")
        out = fitz.open()
        for page_num in page_nums:
            out.insert_pdf(src, from_page=page_num - 1, to_page=page_num - 1)
        return base64.b64encode(out.tobytes()).decode()

    try:
        # Fail once with an actionable message instead of returning one red
        # "Translation failed" placeholder for every page.
        get_gemini_api_key()
        content = await _read_validated_upload(file, "File PDF")
        all_doc_pages = pdf_to_html_pages(content)
        total_doc_pages = len(all_doc_pages)

        # Filter pages if requested by user/frontend chunking
        pages_list = all_doc_pages
        if isinstance(pages, str) and pages.strip():
            selected_nums = set()
            for part in pages.replace(" ", "").split(","):
                if "-" in part:
                    s_str, e_str = part.split("-", 1)
                    s_num = int(s_str) if s_str.isdigit() else 1
                    e_num = int(e_str) if e_str.isdigit() else total_doc_pages
                    for num in range(max(1, s_num), min(total_doc_pages, e_num) + 1):
                        selected_nums.add(num)
                elif part.isdigit():
                    p_num = int(part)
                    if 1 <= p_num <= total_doc_pages:
                        selected_nums.add(p_num)
            if selected_nums:
                pages_list = [p for p in all_doc_pages if p["page_num"] in selected_nums]

        from bs4 import BeautifulSoup

        # Translate all usable structured pages in bounded multi-page batches.
        structured_pages = []
        for p in pages_list:
            source_text = BeautifulSoup(p.get("html", ""), "html.parser").get_text(" ", strip=True)
            if source_text:
                structured_pages.append(p)
        translated_by_page = {}
        try:
            page_batch_size = max(1, min(int(os.environ.get("TRANSLATION_PAGE_BATCH_SIZE", "8")), 20))
        except ValueError:
            page_batch_size = 8
        for start in range(0, len(structured_pages), page_batch_size):
            page_batch = structured_pages[start:start + page_batch_size]
            try:
                batch_results = await run_in_threadpool(
                    translate_html_pages,
                    [p["html"] for p in page_batch],
                )
                translated_by_page.update(
                    (p["page_num"], translated)
                    for p, translated in zip(page_batch, batch_results)
                )
            except TranslationProviderError as batch_error:
                logger.warning(
                    "Structured translation batch pages %s-%s failed: %s; retrying page by page",
                    page_batch[0]["page_num"], page_batch[-1]["page_num"], batch_error,
                )
                for source_page in page_batch:
                    try:
                        page_result = await run_in_threadpool(
                            translate_html_pages, [source_page["html"]]
                        )
                        translated_by_page[source_page["page_num"]] = page_result[0]
                    except TranslationProviderError as page_error:
                        logger.warning(
                            "Structured translation failed on page %s: %s",
                            source_page["page_num"], page_error,
                        )

        translated_pages = []
        failed_pages = []
        for p in pages_list:
            translated_html = translated_by_page.get(p["page_num"])
            if translated_html is None:
                # Only pages whose OCR/text extraction genuinely failed use
                # vision fallback. Never silently return an empty white page.
                b64 = _extract_pages_as_pdf_b64(content, p["page_num"])
                try:
                    translated_html = await run_in_threadpool(translate_pdf_page_to_html, b64)
                    if not BeautifulSoup(translated_html, "html.parser").get_text(" ", strip=True):
                        raise TranslationProviderError("Gemini trả về trang trống")
                except TranslationProviderError as page_error:
                    logger.warning("Vision translation failed on page %s: %s", p["page_num"], page_error)
                    failed_pages.append(p["page_num"])
                    source_html = p.get("html", "")
                    translated_html = (
                        '<div class="translation-page-warning" style="margin-bottom:12px;padding:8px 14px;'
                        'border-radius:8px;background:#fef2f2;border:1px solid #fecaca;color:#991b1b;'
                        'font-family:Arial,sans-serif;font-size:12px;line-height:1.4;text-align:center">'
                        f'Không thể dịch trang {p["page_num"]} tự động qua Gemini. '
                        'Bố cục gốc được giữ nguyên đầy đủ để bạn có thể xem và chỉnh sửa trực tiếp.'
                        '</div>'
                        + source_html
                    )

            assets = p.get("preserved_assets", [])
            if assets:
                asset_tags = []
                page_width = max(float(p.get("width") or 1), 1)
                max_asset_height = 1.0
                for asset in assets:
                    x0, y0, x1, y1 = asset["bbox"]
                    max_asset_height = max(max_asset_height, y1 - y0)
                    asset_tags.append(
                        f'<img src="{asset["data_uri"]}" '
                        f'alt="{"QR Code" if asset.get("kind") == "qr" else "Original stamp or signature"}" '
                        'data-preserved-asset="true" '
                        f'style="position:absolute;left:{x0/page_width*100:.3f}%;'
                        f'top:0;width:{(x1-x0)/page_width*100:.3f}%;height:auto;z-index:2"/>'
                    )
                soup = BeautifulSoup(translated_html, "html.parser")
                flow_page = soup.select_one(".pdf-flow-page")
                asset_row = BeautifulSoup(
                    f'<div class="preserved-assets-row" style="position:relative;width:100%;'
                    f'height:{max_asset_height:.2f}pt;margin-top:8pt">'
                    + "".join(asset_tags) + "</div>", "html.parser",
                )
                (flow_page or soup).append(asset_row.div)
                translated_html = str(soup)

            public_page = {key: value for key, value in p.items()
                           if key not in {"html", "image_b64", "preserved_assets"}}
            translated_pages.append({
                **public_page,
                "translated_html": translated_html,
                "group_id": p["page_num"],
                "is_group_lead": True,
                "group_pages": [p["page_num"]],
            })

        return {
            "original_filename": file.filename or "document.pdf",
            "total_pages": len(translated_pages),
            "total_doc_pages": total_doc_pages,
            "mode": "html",
            "pages": translated_pages,
            "failed_pages": failed_pages,
        }
    except TranslationConfigurationError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except TranslationProviderError as e:
        logger.error("/api/translate-pdf/html provider failed", exc_info=True)
        raise HTTPException(status_code=502, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        logger.error("/api/translate-pdf/html failed")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=f"translate_html_failed: {str(e)}")


class DownloadEditedRequest(BaseModel):
    result: dict


def _html_to_pdf_bytes(html: str) -> bytes:
    """Render HTML to PDF, with a portable fallback for missing native libs."""
    import sys

    weasyprint_error = None
    if sys.platform != "win32":
        try:
            from weasyprint import HTML as WeasyHTML
            return WeasyHTML(string=html, base_url=os.path.dirname(__file__)).write_pdf()
        except Exception as exc:
            weasyprint_error = exc
            logger.warning("WeasyPrint unavailable; falling back to xhtml2pdf: %s", exc)

    try:
        from xhtml2pdf import pisa
        from bs4 import BeautifulSoup

        # xhtml2pdf cannot size absolutely-positioned images with percentages.
        # Convert preserved QR coordinates to the printable A4 content box.
        soup = BeautifulSoup(html, "html.parser")
        for image in soup.find_all("img", attrs={"data-preserved-asset": "true"}):
            declarations = {}
            for declaration in image.get("style", "").split(";"):
                name, separator, value = declaration.partition(":")
                if separator:
                    declarations[name.strip()] = value.strip()
            for property_name, reference_points in (("left", 450), ("width", 450), ("top", 730)):
                value = declarations.get(property_name, "")
                if value.endswith("%"):
                    declarations[property_name] = f"{float(value[:-1]) / 100 * reference_points:.2f}pt"
            image["style"] = ";".join(f"{name}:{value}" for name, value in declarations.items())
        portable_html = str(soup)

        output = io.BytesIO()
        status = pisa.CreatePDF(
            src=io.BytesIO(portable_html.encode("utf-8")),
            dest=output,
        )
        if status.err:
            raise RuntimeError(f"xhtml2pdf reported {status.err} rendering error(s)")
        pdf_bytes = output.getvalue()
        if not pdf_bytes.startswith(b"%PDF"):
            raise RuntimeError("PDF renderer returned invalid data")
        return pdf_bytes
    except Exception as exc:
        if weasyprint_error is not None:
            raise RuntimeError(
                f"Không thể tạo PDF (WeasyPrint: {weasyprint_error}; xhtml2pdf: {exc})"
            ) from exc
        raise RuntimeError(f"Không thể tạo PDF: {exc}") from exc


@app.post("/api/translate-pdf/download-pdf")
async def api_translate_pdf_download_pdf(request: DownloadEditedRequest):
    """Convert translated HTML pages to a downloadable A4 PDF."""
    try:
        result = request.result
        pages = result.get("pages", [])

        if not pages:
            raise HTTPException(status_code=400, detail="Bản dịch không có trang để tạo PDF.")

        page_divs = []
        for page in pages:
            html = page.get("translated_html", "")
            page_divs.append(f'<div class="doc-page">{html}</div>')

        full_html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  @page {{
    size: A4;
    margin: 18mm 20mm 18mm 22mm;
  }}
  body {{
    font-family: 'Times New Roman', Times, serif;
    font-size: 10pt;
    line-height: 1.5;
    color: #000;
    margin: 0;
    padding: 0;
  }}
  .doc-page {{
    page-break-after: always;
  }}
  .doc-page:last-child {{
    page-break-after: avoid;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    table-layout: fixed;
    font-size: 9pt;
    margin-bottom: 6px;
  }}
  td, th {{
    vertical-align: top;
    word-wrap: break-word;
    padding: 3px 5px;
  }}
  p {{
    margin-top: 0;
    margin-bottom: 6px;
  }}
</style>
</head>
<body>{pages_content}</body>
</html>""".format(pages_content="".join(page_divs))

        pdf_bytes = await run_in_threadpool(_html_to_pdf_bytes, full_html)

        base_name = (result.get("original_filename") or "document").rsplit(".", 1)[0]
        out_filename = f"{base_name}_translated.pdf"

        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": make_safe_filename_header(out_filename)},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/translate-pdf/download-edited-docx")
async def api_translate_pdf_download_edited_docx(request: DownloadEditedRequest):
    try:
        result = request.result
        logger.info(f"download-edited-docx: mode={result.get('mode')}, pages={len(result.get('pages',[]))}")
        docx_bytes = build_docx_from_translation(result)
        out_filename = "translated_edited.docx"
        if "original_filename" in result:
            base_name = result["original_filename"].rsplit(".", 1)[0]
            out_filename = f"{base_name}_translated.docx"

        return StreamingResponse(
            io.BytesIO(docx_bytes),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": make_safe_filename_header(out_filename)}
        )
    except Exception as e:
        logger.error(f"download-edited-docx failed: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))




DOCX_MIME_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _format_sse_event(event_name: str, payload: dict) -> str:
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _enqueue_response(job) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content={
            **job.snapshot(),
            "events_url": f"/api/jobs/{job.job_id}/events",
            "status_url": f"/api/jobs/{job.job_id}",
            "download_url": f"/api/jobs/{job.job_id}/download",
        },
    )


@app.post("/api/pdf-to-word/jobs")
async def api_pdf_to_word_enqueue(file: UploadFile = File(...)):
    filename = file.filename or "document.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Vui lòng chọn file có định dạng PDF.")
    content = await _read_validated_upload(file, "File PDF")
    if not content:
        raise HTTPException(status_code=400, detail="File PDF trống.")
    if not content.lstrip().startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="File tải lên không phải là PDF hợp lệ.")

    base_name = filename.rsplit(".", 1)[0]

    def _run(progress_cb):
        docx_bytes = convert_pdf_bytes_to_docx_bytes(content, progress_callback=progress_cb)
        return docx_bytes, DOCX_MIME_TYPE, f"{base_name}.docx"

    job = conversion_queue.enqueue("pdf-to-word", filename, _run)
    return _enqueue_response(job)


@app.post("/api/word-to-pdf/jobs")
async def api_word_to_pdf_enqueue(file: UploadFile = File(...)):
    filename = file.filename or "document.docx"
    lower_name = filename.lower()
    if not (lower_name.endswith(".docx") or lower_name.endswith(".doc")):
        raise HTTPException(status_code=400, detail="Vui lòng chọn file Word định dạng .docx hoặc .doc.")
    content = await _read_validated_upload(file, "File Word")
    if not content:
        raise HTTPException(status_code=400, detail="File Word trống.")

    base_name = filename.rsplit(".", 1)[0]

    def _run(progress_cb):
        pdf_bytes = convert_word_bytes_to_pdf_bytes(
            content,
            filename=filename,
            progress_callback=progress_cb,
        )
        return pdf_bytes, "application/pdf", f"{base_name}.pdf"

    job = conversion_queue.enqueue("word-to-pdf", filename, _run)
    return _enqueue_response(job)


@app.get("/api/jobs/{job_id}")
async def api_get_conversion_job(job_id: str):
    job = conversion_queue.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ chuyển đổi hoặc tác vụ đã hết hạn.")
    return job.snapshot()


@app.get("/api/jobs/{job_id}/events")
async def api_stream_conversion_job_events(job_id: str, request: Request):
    loop = asyncio.get_running_loop()
    initial_snapshot, async_q = conversion_queue.subscribe(job_id, loop)
    if initial_snapshot is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy tác vụ chuyển đổi hoặc tác vụ đã hết hạn.")

    async def event_stream():
        try:
            yield _format_sse_event("state", initial_snapshot)
            if initial_snapshot["status"] in ("completed", "failed"):
                yield _format_sse_event(initial_snapshot["status"], initial_snapshot)
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    event_name, payload = await asyncio.wait_for(async_q.get(), timeout=12.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue

                yield _format_sse_event(event_name, payload)
                if event_name in ("completed", "failed"):
                    break
        finally:
            conversion_queue.unsubscribe(job_id, async_q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/jobs/{job_id}/download")
async def api_download_conversion_job(job_id: str):
    job = conversion_queue.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Không tìm thấy file kết quả hoặc tác vụ đã hết hạn.")
    if job.status == "failed":
        raise HTTPException(status_code=400, detail=job.error or "Tác vụ chuyển đổi thất bại.")
    if job.status != "completed" or job.result_bytes is None:
        raise HTTPException(status_code=409, detail="Tài liệu đang được chuyển đổi, vui lòng chờ hoàn tất.")

    return Response(
        content=job.result_bytes,
        media_type=job.media_type,
        headers={
            "Content-Disposition": make_safe_filename_header(job.output_filename),
            "Content-Length": str(len(job.result_bytes)),
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/pdf-to-word")
async def api_pdf_to_word(file: UploadFile = File(...)):
    try:
        content = await _read_validated_upload(file, "File PDF")
        if not (file.filename or "").lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Vui lòng chọn file có định dạng PDF.")
        if not content:
            raise HTTPException(status_code=400, detail="File PDF trống.")

        # PDF parsing and OCR are CPU-bound; keep FastAPI's event loop free so
        # other requests remain usable during a large conversion.
        converted_docx = await run_in_threadpool(convert_pdf_bytes_to_docx_bytes, content)
        base_name = (file.filename or "converted").rsplit(".", 1)[0]
        return StreamingResponse(
            io.BytesIO(converted_docx),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": make_safe_filename_header(f"{base_name}.docx")}
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("PDF to Word conversion failed for %s", file.filename)
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/pdf-to-word/parse")
async def api_pdf_to_word_parse(file: UploadFile = File(...)):
    try:
        content = await _read_validated_upload(file, "File PDF")
        parsed_blocks = parse_pdf_to_blocks(content)
        parsed_blocks["original_filename"] = file.filename or "document.pdf"
        return parsed_blocks
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class DownloadEditedWordRequest(BaseModel):
    blocks_data: dict
    original_filename: str = "document.pdf"


@app.post("/api/pdf-to-word/download-edited")
async def api_pdf_to_word_download_edited(request: DownloadEditedWordRequest):
    try:
        docx_bytes = build_docx_from_blocks(request.blocks_data)
        base_name = request.original_filename.rsplit(".", 1)[0]
        out_filename = f"{base_name}.docx"
        return StreamingResponse(
            io.BytesIO(docx_bytes),
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": make_safe_filename_header(out_filename)}
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Split PDF ─────────────────────────────────────────────────────────────────
@app.post("/api/remove-pages")
async def api_remove_pages(
    file: UploadFile = File(...),
    removed_pages: str = Form(...),
    page_rotations: str = Form(default="{}"),
    fine_rotations: str = Form(default="{}"),
    insertion_manifest: str = Form(default="[]"),
    insert_files: list[UploadFile] | None = File(default=None),
):
    """Remove pages and optionally insert one-page PDFs at those positions."""
    try:
        import fitz

        filename = file.filename or "document.pdf"
        if not filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file PDF.")

        try:
            requested_pages = json.loads(removed_pages or "[]")
            rotations = json.loads(page_rotations or "{}")
            requested_fine_rotations = json.loads(fine_rotations or "{}")
            requested_insertions = json.loads(insertion_manifest or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="Danh sách trang không hợp lệ.")
        if (not isinstance(requested_pages, list) or not isinstance(rotations, dict)
                or not isinstance(requested_fine_rotations, dict)
                or not isinstance(requested_insertions, list)):
            raise HTTPException(status_code=400, detail="Danh sách trang không hợp lệ.")

        content = await _read_validated_upload(file, "File PDF")
        insertion_uploads = insert_files or []
        insertion_docs = []
        for upload in insertion_uploads:
            if not (upload.filename or "").lower().endswith(".pdf"):
                raise HTTPException(status_code=400, detail="Trang chèn mới phải là file PDF.")
            insertion_data = await _read_validated_upload(upload, "Trang chèn mới")
            insertion_doc = fitz.open(stream=insertion_data, filetype="pdf")
            if insertion_doc.page_count != 1:
                insertion_doc.close()
                raise HTTPException(status_code=400, detail="Mỗi file chèn phải có đúng 1 trang PDF.")
            insertion_docs.append(insertion_doc)

        try:
            source = fitz.open(stream=content, filetype="pdf")
        except Exception:
            for insertion_doc in insertion_docs:
                insertion_doc.close()
            raise
        try:
            total = source.page_count
            try:
                removed = {int(page) for page in requested_pages}
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Số trang cần cắt không hợp lệ.")

            if any(page < 1 or page > total for page in removed):
                raise HTTPException(status_code=400, detail="Trang cần cắt nằm ngoài file PDF.")
            try:
                precise_rotations = {
                    int(page): float(angle)
                    for page, angle in requested_fine_rotations.items()
                    if abs(float(angle)) >= 0.01
                }
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Góc nắn thẳng không hợp lệ.")
            if any(page < 1 or page > total or abs(angle) > 15
                   for page, angle in precise_rotations.items()):
                raise HTTPException(status_code=400, detail="Góc nắn thẳng phải nằm trong khoảng -15° đến 15°.")
            insertions = {}
            try:
                for entry in requested_insertions:
                    position = int(entry["position"])
                    file_index = int(entry["file_index"])
                    if position not in removed or not 0 <= file_index < len(insertion_docs):
                        raise ValueError
                    insertions[position] = file_index
            except (KeyError, TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Vị trí chèn trang không hợp lệ.")

            if len(removed) >= total and not insertions:
                raise HTTPException(status_code=400, detail="Phải giữ lại ít nhất một trang.")
            if not removed and not precise_rotations and not any(int(value) % 360 for value in rotations.values()):
                raise HTTPException(status_code=400, detail="Chưa có thay đổi nào để xuất file.")

            result = fitz.open()
            try:
                for original_page in range(1, total + 1):
                    if original_page in removed:
                        if original_page in insertions:
                            replacement = insertion_docs[insertions[original_page]]
                            result.insert_pdf(replacement, from_page=0, to_page=0)
                    else:
                        extra_rotation = int(rotations.get(str(original_page), 0)) % 360
                        precise_rotation = precise_rotations.get(original_page, 0)
                        if precise_rotation:
                            # show_pdf_page reuses the source PDF page as vector/image
                            # content. It does not rasterize or recompress embedded images.
                            source_page = source[original_page - 1]
                            output_page = result.new_page(
                                width=source_page.rect.width,
                                height=source_page.rect.height,
                            )
                            output_page.show_pdf_page(
                                output_page.rect,
                                source,
                                original_page - 1,
                                rotate=precise_rotation + extra_rotation,
                                keep_proportion=True,
                            )
                        else:
                            result.insert_pdf(source, from_page=original_page - 1, to_page=original_page - 1)
                        if extra_rotation and not precise_rotation:
                            output_page = result[result.page_count - 1]
                            output_page.set_rotation((output_page.rotation + extra_rotation) % 360)
                output = result.tobytes()
            finally:
                result.close()
        finally:
            source.close()
            for insertion_doc in insertion_docs:
                insertion_doc.close()

        base = filename.rsplit(".", 1)[0]
        return StreamingResponse(
            io.BytesIO(output),
            media_type="application/pdf",
            headers={"Content-Disposition": make_safe_filename_header(f"{base}_da_cat_trang.pdf")},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/extract-pages")
async def api_extract_pages(
    file: UploadFile = File(...),
    pages: str = Form(...),
):
    """Export selected 1-indexed source pages as a separate PDF."""
    try:
        import fitz

        filename = file.filename or "document.pdf"
        if not filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file PDF.")
        try:
            requested = [int(page) for page in json.loads(pages or "[]")]
        except (TypeError, ValueError, json.JSONDecodeError):
            raise HTTPException(status_code=400, detail="Danh sách trang không hợp lệ.")
        if not requested:
            raise HTTPException(status_code=400, detail="Chưa chọn trang cần xuất.")

        source_data = await _read_validated_upload(file, "File PDF")
        source = fitz.open(stream=source_data, filetype="pdf")
        try:
            if any(page < 1 or page > source.page_count for page in requested):
                raise HTTPException(status_code=400, detail="Trang cần xuất nằm ngoài file PDF.")
            result = fitz.open()
            try:
                for page in dict.fromkeys(requested):
                    result.insert_pdf(source, from_page=page - 1, to_page=page - 1)
                output = result.tobytes()
            finally:
                result.close()
        finally:
            source.close()

        base = filename.rsplit(".", 1)[0]
        return StreamingResponse(
            io.BytesIO(output),
            media_type="application/pdf",
            headers={"Content-Disposition": make_safe_filename_header(f"{base}_trang_da_cat.pdf")},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/split")
async def api_split(
    file: UploadFile = File(...),
    ranges: str = Form(...),  # e.g. "1-3,4,5-7" or "1,2,3"
    page_rotations: str = Form(default="{}"),  # JSON object: {"1": 90, "3": 180}
):
    """
    Split a PDF by page ranges. ranges = comma-separated items like "1-3,4,5-7".
    Returns a ZIP containing one PDF per range.
    """
    try:
        import fitz, zipfile
        content = await _read_validated_upload(file, "File PDF")
        doc = fitz.open(stream=content, filetype="pdf")
        total = doc.page_count
        rotations = json.loads(page_rotations or "{}")

        # Parse ranges
        segments = []
        for part in ranges.split(","):
            part = part.strip()
            if not part:
                continue
            if "-" in part:
                a, b = part.split("-", 1)
                start, end = int(a.strip()) - 1, int(b.strip()) - 1
            else:
                start = end = int(part) - 1
            start = max(0, min(start, total - 1))
            end   = max(0, min(end,   total - 1))
            segments.append((start, end))

        if not segments:
            raise HTTPException(status_code=400, detail="Không có range hợp lệ")

        base = (file.filename or "document").rsplit(".", 1)[0]
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, (s, e) in enumerate(segments, 1):
                new_doc = fitz.open()
                new_doc.insert_pdf(doc, from_page=s, to_page=e)
                for offset, source_page_index in enumerate(range(s, e + 1)):
                    extra_rotation = int(rotations.get(str(source_page_index + 1), 0)) % 360
                    if extra_rotation:
                        page = new_doc[offset]
                        page.set_rotation((page.rotation + extra_rotation) % 360)
                pdf_bytes = new_doc.tobytes()
                new_doc.close()
                label = f"trang_{s+1}" if s == e else f"trang_{s+1}-{e+1}"
                zf.writestr(f"{base}_{label}.pdf", pdf_bytes)
        doc.close()
        zip_buf.seek(0)
        return StreamingResponse(
            zip_buf,
            media_type="application/zip",
            headers={"Content-Disposition": make_safe_filename_header(f"{base}_split.zip")},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── PDF → Images ──────────────────────────────────────────────────────────────
@app.post("/api/pdf-to-images")
async def api_pdf_to_images(
    file: UploadFile = File(...),
    dpi: int = Form(150),
    fmt: str = Form("png"),   # "png" or "jpg"
):
    try:
        content = await _read_validated_upload(file, "File PDF")
        doc = __import__("fitz").open(stream=content, filetype="pdf")
        zoom = dpi / 72
        mat = __import__("fitz").Matrix(zoom, zoom)
        images = []
        for i, page in enumerate(doc):
            pix = page.get_pixmap(matrix=mat, alpha=False)
            img_bytes = pix.tobytes("png" if fmt == "png" else "jpeg")
            import base64
            images.append({
                "page": i + 1,
                "data": base64.b64encode(img_bytes).decode(),
                "mime": "image/png" if fmt == "png" else "image/jpeg",
                "ext": fmt,
            })
        doc.close()
        return {"total": len(images), "images": images}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Images / PDF → PDF ────────────────────────────────────────────────────────
@app.post("/api/images-to-pdf")
async def api_images_to_pdf(files: list[UploadFile] = File(...)):
    try:
        from PIL import Image as PILImage
        batch_data = await _read_validated_batch_uploads(files)
        pages = []
        for data in batch_data:
            img = PILImage.open(io.BytesIO(data))
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            pages.append(img)
        if not pages:
            raise HTTPException(status_code=400, detail="Không có ảnh hợp lệ")
        buf = io.BytesIO()
        pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:])
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=converted.pdf"},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Word → PDF ────────────────────────────────────────────────────────────────
@app.post("/api/word-to-pdf")
async def api_word_to_pdf(file: UploadFile = File(...)):
    """Convert DOCX/DOC to PDF preserving layout, fonts, and multi-page structure."""
    try:
        content = await _read_validated_upload(file, "File Word")
        filename = file.filename or "document.docx"
        lower_name = filename.lower()
        if not (lower_name.endswith(".docx") or lower_name.endswith(".doc")):
            raise HTTPException(status_code=400, detail="Vui lòng chọn file Word định dạng .docx hoặc .doc.")
        pdf_bytes = await run_in_threadpool(convert_word_bytes_to_pdf_bytes, content, filename)

        base = filename.rsplit(".", 1)[0]
        return StreamingResponse(
            io.BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": make_safe_filename_header(f"{base}.pdf")},
        )
    except HTTPException:
        raise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.exception("Word to PDF conversion failed for %s", file.filename)
        raise HTTPException(status_code=500, detail=str(e))


# ── Image format conversion (JPG ↔ PNG, etc.) ─────────────────────────────────
@app.post("/api/convert-image")
async def api_convert_image(
    file: UploadFile = File(...),
    to_format: str = Form("png"),   # "png", "jpg", "webp"
):
    try:
        from PIL import Image as PILImage
        content = await _read_validated_upload(file, "File ảnh")
        img = PILImage.open(io.BytesIO(content)).convert("RGB")
        out = io.BytesIO()
        fmt_map = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "webp": "WEBP"}
        pil_fmt = fmt_map.get(to_format.lower(), "PNG")
        img.save(out, format=pil_fmt, quality=95)
        out.seek(0)
        mime = "image/png" if pil_fmt == "PNG" else ("image/webp" if pil_fmt == "WEBP" else "image/jpeg")
        base = (file.filename or "image").rsplit(".", 1)[0]
        ext = "png" if pil_fmt == "PNG" else ("webp" if pil_fmt == "WEBP" else "jpg")
        return StreamingResponse(
            out, media_type=mime,
            headers={"Content-Disposition": make_safe_filename_header(f"{base}.{ext}")},
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
