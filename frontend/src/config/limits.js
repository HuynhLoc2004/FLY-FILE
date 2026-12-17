// Free-tier upload cap (configurable / expandable per user plan later).
export const MAX_FREE_FILE_SIZE_MB = 20;
export const MAX_FREE_FILE_SIZE_BYTES = MAX_FREE_FILE_SIZE_MB * 1024 * 1024;
export const FREE_SIZE_LIMIT_HINT = `Tối đa ${MAX_FREE_FILE_SIZE_MB} MB (gói miễn phí)`;

export function formatFileSizeLimitError(fileName, fileBytes) {
  const actualMb = (fileBytes / (1024 * 1024)).toFixed(1);
  return `File "${fileName}" (${actualMb} MB) vượt quá giới hạn miễn phí tối đa ${MAX_FREE_FILE_SIZE_MB} MB. Vui lòng giảm dung lượng file hoặc chờ gói mở rộng dung lượng.`;
}

export function validateUploadFiles(fileOrFiles, { checkTotal = false } = {}) {
  const list = Array.isArray(fileOrFiles) ? fileOrFiles : [fileOrFiles].filter(Boolean);
  for (const f of list) {
    if (f && typeof f.size === 'number' && f.size > MAX_FREE_FILE_SIZE_BYTES) {
      return formatFileSizeLimitError(f.name || 'tài liệu', f.size);
    }
  }
  if (checkTotal && list.length > 1) {
    const totalBytes = list.reduce((sum, f) => sum + (f?.size || 0), 0);
    if (totalBytes > MAX_FREE_FILE_SIZE_BYTES) {
      const totalMb = (totalBytes / (1024 * 1024)).toFixed(1);
      return `Tổng dung lượng các file (${totalMb} MB) vượt quá giới hạn miễn phí tối đa ${MAX_FREE_FILE_SIZE_MB} MB. Vui lòng tách bớt file hoặc chờ gói mở rộng dung lượng.`;
    }
  }
  return '';
}
