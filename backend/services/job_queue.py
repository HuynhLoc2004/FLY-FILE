"""In-process bounded job queue with Server-Sent Events (SSE) progress streaming.

Heavy conversions (multi-page PDF <-> Word, LibreOffice, OCR) run asynchronously
in a bounded worker pool so HTTP requests never time out and concurrent uploads
do not exhaust server memory.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import gc
import logging
import os
import queue
import threading
import time
from typing import Any, Callable
import uuid

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, str, int | None, int | None], None]
JobRunner = Callable[[ProgressCallback], tuple[bytes, str, str]]


@dataclass
class ConversionJob:
    job_id: str
    job_type: str
    filename: str
    runner: JobRunner = field(repr=False)
    status: str = "queued"  # queued | processing | completed | failed
    progress: int = 0
    message: str = "Đang xếp hàng xử lý..."
    current_page: int | None = None
    total_pages: int | None = None
    queue_position: int = 1
    result_bytes: bytes | None = field(default=None, repr=False)
    media_type: str = "application/octet-stream"
    output_filename: str = "converted"
    error: str | None = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: float | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "job_type": self.job_type,
            "filename": self.filename,
            "status": self.status,
            "progress": self.progress,
            "message": self.message,
            "current_page": self.current_page,
            "total_pages": self.total_pages,
            "queue_position": self.queue_position,
            "output_filename": self.output_filename if self.status == "completed" else None,
            "size": len(self.result_bytes) if self.result_bytes is not None else None,
            "error": self.error,
        }


class ConversionJobQueue:
    """Thread-safe FIFO job queue with asyncio-bridged SSE notifications."""

    def __init__(
        self,
        max_workers: int | None = None,
        ttl_seconds: int = 1800,
        max_retained: int | None = None,
        max_retained_bytes: int = 48 * 1024 * 1024,
    ):
        env_workers = os.environ.get("CONVERSION_QUEUE_WORKERS", "1")
        try:
            configured_workers = int(env_workers)
        except ValueError:
            configured_workers = 1
        env_retained = os.environ.get("CONVERSION_QUEUE_MAX_RETAINED", "16")
        try:
            configured_retained = int(env_retained)
        except ValueError:
            configured_retained = 16
        self.max_workers = max(1, max_workers or configured_workers)
        self.ttl_seconds = max(60, ttl_seconds)
        self.max_retained = max(4, max_retained or configured_retained)
        self.max_retained_bytes = max(8 * 1024 * 1024, max_retained_bytes)

        self._lock = threading.Lock()
        self._jobs: dict[str, ConversionJob] = {}
        self._pending_ids: list[str] = []
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._workers_started = False

    def _ensure_workers(self) -> None:
        if self._workers_started:
            return
        for idx in range(self.max_workers):
            thread = threading.Thread(
                target=self._worker_loop,
                name=f"conversion-worker-{idx + 1}",
                daemon=True,
            )
            thread.start()
        self._workers_started = True

    def _cleanup_expired_locked(self) -> None:
        now = time.time()
        expired = [
            jid
            for jid, job in self._jobs.items()
            if job.completed_at is not None and (now - job.completed_at) > self.ttl_seconds
        ]
        for jid in expired:
            self._jobs.pop(jid, None)
            self._subscribers.pop(jid, None)

        if len(self._jobs) > self.max_retained:
            finished = sorted(
                (j for j in self._jobs.values() if j.completed_at is not None),
                key=lambda j: j.completed_at or 0.0,
            )
            excess = len(self._jobs) - self.max_retained
            for job in finished[:excess]:
                self._jobs.pop(job.job_id, None)
                self._subscribers.pop(job.job_id, None)

        # Guard bounded RAM on Render Free Tier (512 MB) by evicting oldest cached payloads first
        total_bytes = sum(len(j.result_bytes) for j in self._jobs.values() if j.result_bytes is not None)
        if total_bytes > self.max_retained_bytes:
            finished = sorted(
                (j for j in self._jobs.values() if j.completed_at is not None and j.result_bytes is not None),
                key=lambda j: j.completed_at or 0.0,
            )
            for job in finished[:-1]:
                if total_bytes <= self.max_retained_bytes:
                    break
                total_bytes -= len(job.result_bytes)
                self._jobs.pop(job.job_id, None)
                self._subscribers.pop(job.job_id, None)

    def _refresh_queue_positions_locked(self) -> list[dict[str, Any]]:
        updated_snapshots: list[dict[str, Any]] = []
        for idx, jid in enumerate(self._pending_ids, start=1):
            job = self._jobs.get(jid)
            if job and job.status == "queued" and job.queue_position != idx:
                job.queue_position = idx
                job.message = (
                    "Đang chuẩn bị xử lý..."
                    if idx == 1
                    else f"Đang chờ trong hàng đợi (vị trí #{idx})..."
                )
                job.updated_at = time.time()
                updated_snapshots.append(job.snapshot())
        return updated_snapshots

    def _notify_subscribers(self, job_id: str, event_name: str, payload: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._subscribers.get(job_id, []))
        for loop, async_q in listeners:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(async_q.put_nowait, (event_name, payload))
            except RuntimeError:
                pass

    def enqueue(self, job_type: str, filename: str, runner: JobRunner) -> ConversionJob:
        with self._lock:
            self._ensure_workers()
            self._cleanup_expired_locked()
            job_id = uuid.uuid4().hex
            position = len(self._pending_ids) + 1
            initial_msg = (
                "Đang chuẩn bị xử lý..."
                if position == 1
                else f"Đang chờ trong hàng đợi (vị trí #{position})..."
            )
            job = ConversionJob(
                job_id=job_id,
                job_type=job_type,
                filename=filename,
                runner=runner,
                queue_position=position,
                message=initial_msg,
            )
            self._jobs[job_id] = job
            self._pending_ids.append(job_id)
            self._queue.put(job_id)
            return job

    def get_job(self, job_id: str) -> ConversionJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def subscribe(self, job_id: str, loop: asyncio.AbstractEventLoop) -> tuple[dict[str, Any] | None, asyncio.Queue]:
        async_q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None, async_q
            snap = job.snapshot()
            if job.status not in ("completed", "failed"):
                self._subscribers.setdefault(job_id, []).append((loop, async_q))
            return snap, async_q

    def unsubscribe(self, job_id: str, async_q: asyncio.Queue) -> None:
        with self._lock:
            listeners = self._subscribers.get(job_id)
            if not listeners:
                return
            self._subscribers[job_id] = [item for item in listeners if item[1] is not async_q]
            if not self._subscribers[job_id]:
                self._subscribers.pop(job_id, None)

    def _update_progress(
        self,
        job_id: str,
        progress: int,
        message: str,
        current_page: int | None = None,
        total_pages: int | None = None,
    ) -> None:
        clamped = max(0, min(99, int(progress)))
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status in ("completed", "failed"):
                return
            job.status = "processing"
            job.progress = max(job.progress, clamped)
            job.message = message
            if current_page is not None:
                job.current_page = current_page
            if total_pages is not None:
                job.total_pages = total_pages
            job.updated_at = time.time()
            snap = job.snapshot()
        self._notify_subscribers(job_id, "progress", snap)

    def _worker_loop(self) -> None:
        while True:
            job_id = self._queue.get()
            if job_id is None:
                self._queue.task_done()
                break

            queued_updates: list[dict[str, Any]] = []
            with self._lock:
                job = self._jobs.get(job_id)
                if job_id in self._pending_ids:
                    self._pending_ids.remove(job_id)
                if job is None:
                    self._queue.task_done()
                    continue
                job.status = "processing"
                job.queue_position = 0
                job.progress = max(job.progress, 5)
                job.message = "Đang bắt đầu chuyển đổi..."
                job.updated_at = time.time()
                start_snap = job.snapshot()
                queued_updates = self._refresh_queue_positions_locked()

            for pending_snap in queued_updates:
                self._notify_subscribers(pending_snap["job_id"], "progress", pending_snap)
            self._notify_subscribers(job_id, "progress", start_snap)

            def _progress_cb(
                pct: int,
                msg: str,
                cur_page: int | None = None,
                tot_pages: int | None = None,
            ) -> None:
                self._update_progress(job_id, pct, msg, cur_page, tot_pages)

            try:
                result_bytes, media_type, output_filename = job.runner(_progress_cb)
                with self._lock:
                    job.result_bytes = result_bytes
                    job.media_type = media_type
                    job.output_filename = output_filename
                    job.status = "completed"
                    job.progress = 100
                    job.message = "Hoàn thành chuyển đổi!"
                    job.completed_at = time.time()
                    job.updated_at = job.completed_at
                    done_snap = job.snapshot()
                self._notify_subscribers(job_id, "completed", done_snap)
            except Exception as exc:
                logger.exception("Conversion job %s (%s) failed", job_id, job.filename)
                with self._lock:
                    job.status = "failed"
                    job.error = str(exc) or "Chuyển đổi thất bại."
                    job.message = job.error
                    job.completed_at = time.time()
                    job.updated_at = job.completed_at
                    err_snap = job.snapshot()
                self._notify_subscribers(job_id, "failed", err_snap)
            finally:
                with self._lock:
                    self._subscribers.pop(job_id, None)
                self._queue.task_done()
                gc.collect()


conversion_queue = ConversionJobQueue()
