import io
import json
from pathlib import Path
import unittest

import fitz
from docx import Document
from fastapi.testclient import TestClient

from main import app

FONT_PATH = Path(__file__).resolve().parent / "assets" / "fonts" / "NotoSans-Regular.ttf"


def _build_pdf(pages: int = 3) -> bytes:
    doc = fitz.open()
    for idx in range(1, pages + 1):
        page = doc.new_page(width=595, height=842)
        page.insert_font(fontname="noto", fontfile=str(FONT_PATH))
        page.insert_text((50, 60), f"Tài liệu kiểm thử trang {idx}", fontname="noto", fontsize=13)
    data = doc.tobytes()
    doc.close()
    return data


def _build_docx(pages: int = 2) -> bytes:
    doc = Document()
    for idx in range(1, pages + 1):
        if idx > 1:
            doc.add_page_break()
        doc.add_paragraph(f"Tài liệu Word trang {idx}: Tiếng Việt chuẩn Unicode")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _parse_sse_stream(raw_lines) -> list[tuple[str, dict]]:
    events = []
    current_event = None
    current_data = []
    for raw_line in raw_lines:
        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
        if line == "":
            if current_event and current_data:
                events.append((current_event, json.loads("\n".join(current_data))))
            current_event = None
            current_data = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            current_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            current_data.append(line.split(":", 1)[1].strip())
    if current_event and current_data:
        events.append((current_event, json.loads("\n".join(current_data))))
    return events


class ConversionQueueSseTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_pdf_to_word_queue_and_sse_flow(self):
        pdf_bytes = _build_pdf(pages=3)
        res = self.client.post(
            "/api/pdf-to-word/jobs",
            files={"file": ("hop_dong_3_trang.pdf", pdf_bytes, "application/pdf")},
        )
        self.assertEqual(res.status_code, 202)
        job = res.json()
        job_id = job["job_id"]

        with self.client.stream("GET", f"/api/jobs/{job_id}/events") as sse_res:
            self.assertEqual(sse_res.status_code, 200)
            self.assertIn("text/event-stream", sse_res.headers["content-type"])
            events = _parse_sse_stream(sse_res.iter_lines())

        event_names = [name for name, _ in events]
        self.assertIn("completed", event_names)
        self.assertEqual(events[-1][1]["progress"], 100)

        status_res = self.client.get(f"/api/jobs/{job_id}")
        self.assertEqual(status_res.status_code, 200)
        self.assertEqual(status_res.json()["status"], "completed")

        dl_res = self.client.get(f"/api/jobs/{job_id}/download")
        self.assertEqual(dl_res.status_code, 200)
        self.assertEqual(dl_res.headers.get("content-length"), str(len(dl_res.content)))
        doc = Document(io.BytesIO(dl_res.content))
        joined = "\n".join(p.text for p in doc.paragraphs if p.text)
        for idx in (1, 2, 3):
            self.assertIn(f"Tài liệu kiểm thử trang {idx}", joined)

    def test_word_to_pdf_queue_and_sse_flow(self):
        docx_bytes = _build_docx(pages=2)
        res = self.client.post(
            "/api/word-to-pdf/jobs",
            files={
                "file": (
                    "ho_so.docx",
                    docx_bytes,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
        )
        self.assertEqual(res.status_code, 202)
        job_id = res.json()["job_id"]

        with self.client.stream("GET", f"/api/jobs/{job_id}/events") as sse_res:
            self.assertEqual(sse_res.status_code, 200)
            events = _parse_sse_stream(sse_res.iter_lines())

        self.assertEqual(events[-1][0], "completed")

        dl_res = self.client.get(f"/api/jobs/{job_id}/download")
        self.assertEqual(dl_res.status_code, 200)
        self.assertTrue(dl_res.content.startswith(b"%PDF-"))
        pdf = fitz.open(stream=dl_res.content, filetype="pdf")
        self.assertEqual(len(pdf), 2)
        self.assertIn("Tài liệu Word trang 1", pdf[0].get_text())
        self.assertIn("Tài liệu Word trang 2", pdf[1].get_text())
        pdf.close()

    def test_invalid_upload_and_missing_job_errors(self):
        bad_res = self.client.post(
            "/api/pdf-to-word/jobs",
            files={"file": ("not_pdf.txt", b"hello", "text/plain")},
        )
        self.assertEqual(bad_res.status_code, 400)

        missing_res = self.client.get("/api/jobs/nonexistent-job-id")
        self.assertEqual(missing_res.status_code, 404)

    def test_build_info_exposes_max_file_size_limit_and_413_rejects_oversized_upload(self):
        import main as app_main

        info_res = self.client.get("/api/build-info")
        self.assertEqual(info_res.status_code, 200)
        self.assertEqual(info_res.json().get("max_file_size_mb"), app_main.MAX_FREE_FILE_SIZE_MB)
        self.assertEqual(app_main.MAX_FREE_FILE_SIZE_MB, 20)

        oversized_pdf = b"%PDF-1.4\n" + (b"0" * 2048)
        with __import__("unittest.mock").mock.patch.object(app_main, "MAX_FREE_FILE_SIZE_BYTES", 512):
            res_pdf = self.client.post(
                "/api/pdf-to-word/jobs",
                files={"file": ("too_big.pdf", oversized_pdf, "application/pdf")},
            )
            self.assertEqual(res_pdf.status_code, 413)

            res_word = self.client.post(
                "/api/word-to-pdf/jobs",
                files={
                    "file": (
                        "too_big.docx",
                        oversized_pdf,
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    )
                },
            )
            self.assertEqual(res_word.status_code, 413)

            res_compress = self.client.post(
                "/api/compress",
                files={"file": ("too_big.pdf", oversized_pdf, "application/pdf")},
            )
            self.assertEqual(res_compress.status_code, 413)


if __name__ == "__main__":
    unittest.main()
