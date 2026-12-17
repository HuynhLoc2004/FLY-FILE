import { useEffect, useState, useRef } from 'react';
import { parseAsync, renderDocument } from 'docx-preview';
import {
  FileText, Download, RefreshCw, Loader2,
  AlertCircle, UploadCloud, CheckCircle2, Eye,
} from 'lucide-react';
import { formatErrorMessage } from '../config/api';
import { FREE_SIZE_LIMIT_HINT, validateUploadFiles } from '../config/limits';
import { runQueuedConversionJob } from '../utils/conversionJob';
import ProcessingModal from './ProcessingModal';

const DOCX_CONTENT_TYPE = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document';

/**
 * docx-preview's default `ignoreLastRenderedPageBreak: true` turns every OOXML
 * section break (including continuous 1-col / 2-col transitions) into a full
 * blank-looking page card. Turning it off, translating only actual non-continuous
 * section boundaries into page breaks, and pairing `nextColumn` 2-col sections
 * keeps multi-column sections side-by-side on the same page cleanly.
 */
function prepareDocxPagesForPreview(parsedDoc) {
  const children = parsedDoc?.documentPart?.body?.children;
  const bodyProps = parsedDoc?.documentPart?.body?.props;
  if (!Array.isArray(children) || !children.length) return;

  const hasExplicitPageBreak = (paragraph) =>
    Array.isArray(paragraph?.children) &&
    paragraph.children.some(
      (run) =>
        Array.isArray(run?.children) &&
        run.children.some((item) => item?.type === 'break' && item.break === 'page')
    );

  const intervals = [];
  let startIdx = 0;
  children.forEach((el, idx) => {
    if (el?.type === 'paragraph' && el.sectionProps) {
      intervals.push({
        startIdx,
        endIdx: idx,
        endParagraph: el,
        props: el.sectionProps,
      });
      startIdx = idx + 1;
    }
  });
  if (startIdx < children.length) {
    intervals.push({
      startIdx,
      endIdx: children.length - 1,
      endParagraph: null,
      props: bodyProps,
    });
  }

  let pairCounter = 0;
  for (let i = 0; i < intervals.length; i += 1) {
    const cur = intervals[i];
    const next = i + 1 < intervals.length ? intervals[i + 1] : null;
    if (!cur.endParagraph || !next || cur.endIdx >= children.length - 1) continue;

    const nextType = next.props?.type;
    const startsNewPage = nextType !== 'continuous' && nextType !== 'nextColumn';
    if (startsNewPage && !hasExplicitPageBreak(cur.endParagraph)) {
      if (!Array.isArray(cur.endParagraph.children)) {
        cur.endParagraph.children = [];
      }
      cur.endParagraph.children.push({
        type: 'run',
        children: [{ type: 'break', break: 'page' }],
      });
    } else if (
      nextType === 'nextColumn' &&
      cur.props?.columns?.numberOfColumns === 2 &&
      next.props?.columns?.numberOfColumns === 2 &&
      !hasExplicitPageBreak(cur.endParagraph)
    ) {
      pairCounter += 1;
      const pairId = String(pairCounter);
      const rawCols = cur.props.columns.columns;
      const weights = rawCols
        ?.map((col) => parseFloat(col?.width))
        .filter((val) => Number.isFinite(val) && val > 0);
      const templateCols =
        weights?.length === 2
          ? `minmax(0, ${weights[0]}fr) minmax(0, ${weights[1]}fr)`
          : '';
      const colGap = cur.props.columns.space || '0pt';

      const tagInterval = (iv, side) => {
        for (let j = iv.startIdx; j <= iv.endIdx; j += 1) {
          const node = children[j];
          if (!node) continue;
          node.cssStyle = {
            ...(node.cssStyle || {}),
            '$data-fly-col': side,
            '$data-fly-col-pair': pairId,
            ...(side === 'left' && templateCols ? { '$data-fly-cols': templateCols } : {}),
            ...(side === 'left' ? { '$data-fly-col-gap': colGap } : {}),
          };
        }
      };

      tagInterval(cur, 'left');
      tagInterval(next, 'right');
    }
  }
}


const PdfToWordWorkspace = () => {
  const [file, setFile]               = useState(null);
  const [status, setStatus]           = useState('idle'); // idle|loading|done|error
  const [progress, setProgress]       = useState(0);
  const [loadingStep, setLoadingStep] = useState('');
  const [errorMsg, setErrorMsg]       = useState('');
  const [resultBlob, setResultBlob]   = useState(null);
  const [resultName, setResultName]   = useState('');
  const [dragging, setDragging]       = useState(false);
  const [previewStatus, setPreviewStatus] = useState('idle'); // idle|loading|ready|error
  const [previewError, setPreviewError] = useState('');
  const inputRef = useRef(null);
  const previewRef = useRef(null);
  const abortControllerRef = useRef(null);
  const doneTimerRef = useRef(null);

  useEffect(() => () => {
    if (doneTimerRef.current) window.clearTimeout(doneTimerRef.current);
    abortControllerRef.current?.abort();
  }, []);

  useEffect(() => {
    if (status !== 'done' || !resultBlob || !previewRef.current) return undefined;

    document.querySelector('.main-content')?.scrollTo({ top: 0, behavior: 'auto' });

    let cancelled = false;
    const container = previewRef.current;
    container.innerHTML = '';
    setPreviewStatus('loading');
    setPreviewError('');

    const previewOptions = {
      className: 'docx',
      inWrapper: true,
      breakPages: true,
      ignoreLastRenderedPageBreak: false,
      ignoreWidth: false,
      ignoreHeight: false,
      ignoreFonts: false,
      renderHeaders: true,
      renderFooters: true,
      useBase64URL: true,
    };

    parseAsync(resultBlob, previewOptions)
      .then((parsedDoc) => {
        if (cancelled) return undefined;
        prepareDocxPagesForPreview(parsedDoc);
        return renderDocument(parsedDoc, container, container, previewOptions);
      })
      .then(() => {
        if (cancelled) return;
        container.querySelectorAll('section.docx').forEach((sec) => {
          const articles = Array.from(sec.children).filter((el) => el.tagName === 'ARTICLE');
          for (let idx = 0; idx < articles.length - 1; idx += 1) {
            const leftArt = articles[idx];
            const rightArt = articles[idx + 1];
            const leftTag = leftArt.querySelector('[data-fly-col="left"]');
            const rightTag = rightArt.querySelector('[data-fly-col="right"]');
            if (
              leftTag &&
              rightTag &&
              leftTag.getAttribute('data-fly-col-pair') === rightTag.getAttribute('data-fly-col-pair')
            ) {
              const wrapper = document.createElement('div');
              wrapper.className = 'docx-two-col-pair';
              const colsAttr = leftTag.getAttribute('data-fly-cols');
              const gapAttr = leftTag.getAttribute('data-fly-col-gap');
              if (colsAttr) wrapper.style.gridTemplateColumns = colsAttr;
              if (gapAttr) wrapper.style.columnGap = gapAttr;
              sec.insertBefore(wrapper, leftArt);
              wrapper.appendChild(leftArt);
              wrapper.appendChild(rightArt);
              idx += 1;
            }
          }

          const hasText = Boolean(sec.textContent?.replace(/\u00a0/g, '').trim());
          const hasVisual = Boolean(sec.querySelector('img, svg, canvas, table'));
          if (!hasText && !hasVisual) {
            sec.remove();
          }
        });
        container.querySelectorAll('a[href]').forEach((anchor) => {
          const href = anchor.getAttribute('href') || '';
          if (/^(https?:|mailto:|tel:)/i.test(href)) {
            anchor.setAttribute('target', '_blank');
            anchor.setAttribute('rel', 'noopener noreferrer');
          }
        });
        setPreviewStatus('ready');
      })
      .catch((error) => {
        if (cancelled) return;
        container.innerHTML = '';
        setPreviewError(error?.message || 'Không thể hiển thị bản xem trước.');
        setPreviewStatus('error');
      });

    return () => {
      cancelled = true;
      container.innerHTML = '';
    };
  }, [status, resultBlob]);

  const formatSize = (b) => {
    if (!b) return '0 B';
    const k = 1024, s = ['B','KB','MB','GB'];
    const i = Math.floor(Math.log(b) / Math.log(k));
    return (b / Math.pow(k, i)).toFixed(1) + ' ' + s[i];
  };

  const isPdf = (f) => f && f.name.toLowerCase().endsWith('.pdf');

  // ── convert ─────────────────────────────────────────────────────────────────
  const convert = async (f) => {
    if (!f || !isPdf(f)) return;
    const sizeErr = validateUploadFiles(f);
    if (sizeErr) {
      setFile(f);
      setErrorMsg(sizeErr);
      setStatus('error');
      return;
    }
    abortControllerRef.current?.abort();
    const controller = new AbortController();
    abortControllerRef.current = controller;

    setFile(f);
    setStatus('loading');
    setProgress(2);
    setLoadingStep('Đang tải file lên hàng đợi xử lý...');
    setErrorMsg('');

    try {
      const blob = await runQueuedConversionJob({
        enqueuePath: '/api/pdf-to-word/jobs',
        file: f,
        expectedMimeSubstring: DOCX_CONTENT_TYPE,
        signal: controller.signal,
        onProgress: ({ progress: pct, message }) => {
          setProgress(pct);
          if (message) setLoadingStep(message);
        },
      });
      setResultBlob(blob);
      setResultName(f.name.replace(/\.pdf$/i, '') + '.docx');
      setProgress(100);
      setLoadingStep('Hoàn thành 100%!');
      if (doneTimerRef.current) window.clearTimeout(doneTimerRef.current);
      doneTimerRef.current = window.setTimeout(() => setStatus('done'), 120);
    } catch (err) {
      if (controller.signal.aborted) return;
      setErrorMsg(formatErrorMessage(err));
      setStatus('error');
    }
  };

  // ── file pick handlers ───────────────────────────────────────────────────────
  const handleDrop = (e) => {
    e.preventDefault();
    setDragging(false);
    const f = e.dataTransfer.files?.[0];
    if (!f) return;
    if (!isPdf(f)) { alert('Vui lòng chọn file PDF'); return; }
    convert(f);
  };

  const handleChange = (e) => {
    const f = e.target.files?.[0];
    if (f) convert(f);
  };

  const reset = () => {
    setFile(null);
    setStatus('idle');
    setResultBlob(null);
    setResultName('');
    setErrorMsg('');
    setProgress(0);
    setPreviewStatus('idle');
    setPreviewError('');
    if (inputRef.current) inputRef.current.value = '';
  };

  const download = () => {
    if (!resultBlob) return;
    const a = document.createElement('a');
    const objectUrl = URL.createObjectURL(resultBlob);
    a.href = objectUrl;
    a.download = resultName;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
  };

  // ── idle: dropzone ───────────────────────────────────────────────────────────
  if (status === 'idle') return (
    <div
      className={`dropzone${dragging ? ' active' : ''}`}
      onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
      onDragLeave={(e) => { if (e.currentTarget.contains(e.relatedTarget)) return; setDragging(false); }}
      onDrop={handleDrop}
      onClick={() => inputRef.current?.click()}
      style={{ cursor: 'pointer' }}
    >
      <input ref={inputRef} type="file" accept=".pdf" hidden onChange={handleChange} />
      <UploadCloud className="dropzone-icon" size={60} />
      <button className="dropzone-btn" onClick={(e) => { e.stopPropagation(); inputRef.current?.click(); }}>
        Chọn file PDF
      </button>
      <div className="dropzone-hint">hoặc kéo thả file PDF vào đây · {FREE_SIZE_LIMIT_HINT}</div>
      <div className="dropzone-formats">
        Định dạng hỗ trợ:&nbsp;
        <span className="format-badge ml-1" style={{ background: '#fee2e2', color: '#ef4444' }}>PDF</span>
      </div>
    </div>
  );

  // ── loading ──────────────────────────────────────────────────────────────────
  if (status === 'loading') return (
    <ProcessingModal
      isOpen={true}
      progress={progress}
      title="Đang chuyển đổi PDF sang Word..."
      fileName={file?.name}
      stepText={loadingStep}
    />
  );

  // ── error ────────────────────────────────────────────────────────────────────
  if (status === 'error') return (
    <div style={{ maxWidth: 500, margin: '80px auto', padding: 36, background: '#fff', borderRadius: 12, boxShadow: '0 4px 20px rgba(0,0,0,0.08)', textAlign: 'center' }}>
      <AlertCircle size={48} style={{ color: '#e53e3e', margin: '0 auto 16px' }} />
      <h3 style={{ fontSize: 18, fontWeight: 600, color: '#e53e3e', marginBottom: 8 }}>Chuyển đổi thất bại</h3>
      <p style={{ fontSize: 13, color: '#4a5568', marginBottom: 24 }}>{errorMsg}</p>
      <div style={{ display: 'flex', gap: 12, justifyContent: 'center' }}>
        <button className="btn btn-primary" style={{ display: 'flex', alignItems: 'center', gap: 6 }} onClick={() => convert(file)}>
          <RefreshCw size={15} /> Thử lại
        </button>
        <button className="btn btn-outline" onClick={reset}>Chọn file khác</button>
      </div>
    </div>
  );

  // ── done ─────────────────────────────────────────────────────────────────────
  return (
    <div className="pdf-word-result-workspace">
      <div className="pdf-word-result-heading">
        <div className="pdf-word-success-icon"><CheckCircle2 size={30} /></div>
        <div>
          <h3>Chuyển đổi thành công!</h3>
          <p>{file?.name}</p>
        </div>
      </div>

      <div className="pdf-word-result-grid">
        <aside className="pdf-word-result-sidebar">
          <div className="pdf-word-file-card">
            <div className="pdf-word-file-icon">
              <FileText size={24} />
            </div>
            <div className="pdf-word-file-meta">
              <strong>{resultName}</strong>
              <span>Microsoft Word (.docx) · {formatSize(resultBlob?.size)}</span>
            </div>
          </div>

          <div className="pdf-word-result-note">
            <Eye size={17} />
            <p>Bản xem trước giúp kiểm tra nhanh nội dung. File tải xuống vẫn giữ định dạng DOCX để chỉnh sửa trong Word.</p>
          </div>

          <div className="pdf-word-result-actions">
            <button className="btn btn-primary" onClick={download}>
              <Download size={16} /> Tải file Word
            </button>
            <button className="btn btn-outline" onClick={reset}>
              <RefreshCw size={14} /> Chuyển file khác
            </button>
          </div>
        </aside>

        <section className="pdf-word-preview-panel">
          <header className="pdf-word-preview-header">
            <div>
              <Eye size={18} />
              <strong>Xem trước tài liệu Word</strong>
            </div>
            <span>{previewStatus === 'ready' ? 'Đã tải xong' : 'DOCX preview'}</span>
          </header>

          <div className="pdf-word-preview-viewport">
            {previewStatus === 'loading' && (
              <div className="pdf-word-preview-state">
                <Loader2 size={28} className="pdf-word-preview-spinner" />
                <span>Đang tạo bản xem trước...</span>
              </div>
            )}
            {previewStatus === 'error' && (
              <div className="pdf-word-preview-state pdf-word-preview-error">
                <AlertCircle size={28} />
                <strong>Không thể xem trước tài liệu</strong>
                <span>{previewError}</span>
                <small>Bạn vẫn có thể tải file Word bằng nút bên trái.</small>
              </div>
            )}
            <div
              ref={previewRef}
              className={`docx-preview-wrapper pdf-word-preview-content${previewStatus === 'ready' ? ' is-ready' : ''}`}
            />
          </div>
        </section>
      </div>
    </div>
  );
};

export default PdfToWordWorkspace;
