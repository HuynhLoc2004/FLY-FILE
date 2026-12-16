import { API_URL, apiFetch } from '../config/api';

const parseJsonSafe = (text) => {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
};

const readErrorDetail = async (response, fallbackMsg) => {
  const raw = await response.text().catch(() => '');
  const parsed = parseJsonSafe(raw);
  return parsed?.detail || raw || fallbackMsg;
};

/**
 * Enqueue a conversion job and stream real-time progress via SSE,
 * with automatic status polling fallback if EventSource is interrupted.
 */
export async function runQueuedConversionJob({
  enqueuePath,
  file,
  expectedMimeSubstring = '',
  onProgress,
  signal,
}) {
  const formData = new FormData();
  formData.append('file', file);

  onProgress?.({
    progress: 3,
    message: 'Đang tải file lên hàng đợi xử lý...',
  });

  const enqueueRes = await apiFetch(
    `${API_URL}${enqueuePath}`,
    { method: 'POST', body: formData, signal },
    2,
    2500,
    45000
  );

  if (!enqueueRes.ok) {
    throw new Error(
      await readErrorDetail(enqueueRes, `Không thể khởi tạo tác vụ (HTTP ${enqueueRes.status})`)
    );
  }

  const jobMeta = await enqueueRes.json();
  const jobId = jobMeta.job_id;
  const eventsUrl = `${API_URL}${jobMeta.events_url || `/api/jobs/${jobId}/events`}`;
  const statusUrl = `${API_URL}${jobMeta.status_url || `/api/jobs/${jobId}`}`;
  const downloadUrl = `${API_URL}${jobMeta.download_url || `/api/jobs/${jobId}/download`}`;

  onProgress?.({
    progress: Math.min(95, Math.max(5, Number(jobMeta.progress) || 5)),
    message: jobMeta.message || 'Đang xếp hàng xử lý...',
    queuePosition: jobMeta.queue_position,
    currentPage: jobMeta.current_page,
    totalPages: jobMeta.total_pages,
  });

  await waitForJobCompletion({
    eventsUrl,
    statusUrl,
    onProgress,
    signal,
  });

  onProgress?.({
    progress: 97,
    message: 'Đã xử lý xong, đang tải file kết quả...',
  });

  const downloadRes = await apiFetch(
    downloadUrl,
    { method: 'GET', signal },
    2,
    2000,
    45000
  );
  if (!downloadRes.ok) {
    throw new Error(
      await readErrorDetail(downloadRes, `Không thể tải kết quả (HTTP ${downloadRes.status})`)
    );
  }

  const blob = await downloadRes.blob();
  const contentType = (downloadRes.headers.get('content-type') || blob.type || '').toLowerCase();
  if (!blob.size || (expectedMimeSubstring && !contentType.includes(expectedMimeSubstring.toLowerCase()))) {
    throw new Error('Máy chủ không trả về file kết quả hợp lệ. Vui lòng thử lại.');
  }

  return blob;
}

function waitForJobCompletion({ eventsUrl, statusUrl, onProgress, signal }) {
  return new Promise((resolve, reject) => {
    let settled = false;
    let eventSource = null;
    let pollTimer = null;
    let sseErrors = 0;

    const cleanup = () => {
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
      if (signal) {
        signal.removeEventListener('abort', onAbort);
      }
    };

    const finishOk = () => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve();
    };

    const finishErr = (message) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error(message || 'Chuyển đổi thất bại.'));
    };

    const onAbort = () => {
      finishErr('Tác vụ chuyển đổi đã bị hủy.');
    };

    if (signal?.aborted) {
      onAbort();
      return;
    }
    signal?.addEventListener('abort', onAbort, { once: true });

    const applySnapshot = (snap) => {
      if (!snap || settled) return;
      if (snap.status === 'completed') {
        onProgress?.({
          progress: 97,
          message: 'Đã xử lý xong, đang tải file kết quả...',
          queuePosition: 0,
          currentPage: snap.current_page,
          totalPages: snap.total_pages,
        });
        finishOk();
        return;
      }
      if (snap.status === 'failed') {
        finishErr(snap.error || snap.message);
        return;
      }
      onProgress?.({
        progress: Math.min(96, Math.max(0, Number(snap.progress ?? 0))),
        message: snap.message || 'Đang xử lý...',
        queuePosition: snap.queue_position,
        currentPage: snap.current_page,
        totalPages: snap.total_pages,
      });
    };

    const startPollingFallback = () => {
      if (settled || pollTimer) return;
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
      const pollOnce = async () => {
        if (settled) return;
        try {
          const res = await apiFetch(statusUrl, { method: 'GET', signal }, 1, 1500, 12000);
          if (!res.ok) {
            finishErr(await readErrorDetail(res, `Mất trạng thái tác vụ (HTTP ${res.status})`));
            return;
          }
          const snap = await res.json();
          applySnapshot(snap);
        } catch (err) {
          if (signal?.aborted) return;
          finishErr(err?.message || 'Mất kết nối khi theo dõi tiến trình.');
        }
      };
      pollOnce();
      pollTimer = setInterval(pollOnce, 1800);
    };

    if (typeof EventSource === 'undefined') {
      startPollingFallback();
      return;
    }

    try {
      eventSource = new EventSource(eventsUrl);

      const handleEvent = (evt) => {
        sseErrors = 0;
        const payload = parseJsonSafe(evt.data);
        if (payload) applySnapshot(payload);
      };

      eventSource.addEventListener('state', handleEvent);
      eventSource.addEventListener('progress', handleEvent);
      eventSource.addEventListener('completed', handleEvent);
      eventSource.addEventListener('failed', (evt) => {
        const payload = parseJsonSafe(evt.data);
        finishErr(payload?.error || payload?.message || 'Chuyển đổi thất bại.');
      });

      eventSource.onerror = () => {
        if (settled) return;
        sseErrors += 1;
        // Browser EventSource retries automatically once; if SSE still fails
        // (e.g., proxy blocked streaming), switch seamlessly to status polling.
        if (sseErrors >= 2 || eventSource?.readyState === EventSource.CLOSED) {
          startPollingFallback();
        }
      };
    } catch {
      startPollingFallback();
    }
  });
}
