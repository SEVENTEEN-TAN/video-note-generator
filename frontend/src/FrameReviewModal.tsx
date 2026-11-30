import { Camera, CheckCircle2, ChevronLeft, ChevronRight, Loader2, RefreshCw, X, ZoomIn } from "lucide-react";
import { useEffect, useState } from "react";

import { formatSecondsRange } from "./format";
import type {
  FrameCandidate,
  FrameCandidateIndex,
  NoteChunkIndex,
  NoteChunkMeta,
  ReviewDraft,
  ReviewDraftParagraph,
  ReviewDraftParagraphStatus
} from "./types";

type SelectedFrameOption = { id: string; chapterId: string; label: string; path: string };
type FramePreview = {
  candidate: FrameCandidate;
  chapterCandidates: FrameCandidate[];
  select?: () => void;
  selectLabel: string;
};
type ReviewFilter = "all" | "with_frame" | "without_frame" | "attention";

type FrameReviewModalProps = {
  canFinalize?: boolean;
  capturingChapterIndex?: number | null;
  error: string;
  frameLimit: number;
  contextByChapter: Map<number, FrameCandidateIndex["chapter_contexts"][number]>;
  groups: [number, FrameCandidate[]][];
  isBusy: boolean;
  isFinalizing?: boolean;
  jobId: string;
  noteChunks: NoteChunkIndex | null;
  onCaptureFrame?: (chapterIndex: number, timestamp: number, reason?: string) => void;
  onClose: () => void;
  onFinalize?: () => void;
  onRegenerateNote: () => void;
  onRegenerateChunk: (chunkId: string) => void;
  onSaveParagraph: (
    paragraphId: string,
    body: string,
    selectedFrameIds: string[],
    status: ReviewDraftParagraphStatus,
    replaceFrameId?: string
  ) => void;
  regeneratingChunkId: string;
  reviewDraft: ReviewDraft;
  savingParagraphId: string;
};

export function FrameReviewModal({
  canFinalize = false,
  capturingChapterIndex = null,
  contextByChapter,
  error,
  frameLimit,
  groups,
  isBusy,
  isFinalizing = false,
  jobId,
  noteChunks,
  onCaptureFrame,
  onClose,
  onFinalize,
  onRegenerateNote,
  onRegenerateChunk,
  onSaveParagraph,
  regeneratingChunkId,
  reviewDraft,
  savingParagraphId
}: FrameReviewModalProps) {
  const chunks = noteChunks?.chunks ?? [];
  const candidatesByChapter = new Map(groups);
  const selectedFrames: SelectedFrameOption[] = reviewDraft.paragraphs.flatMap((paragraph) =>
    paragraph.selected_frame_ids.map((id) => {
      const candidate = candidatesByChapter.get(paragraph.chapter_index)?.find((frame) => frame.id === id);
      return {
        id,
        chapterId: paragraph.id,
        label: candidate ? `${paragraph.title} · ${formatCandidateTime(candidate.time)}` : paragraph.title,
        path: candidate?.path ?? ""
      };
    })
  );
  const [preview, setPreview] = useState<FramePreview | null>(null);
  const [filter, setFilter] = useState<ReviewFilter>("all");
  const previewCandidate = preview?.candidate;

  useEffect(() => {
    if (!preview || !previewCandidate) {
      return;
    }
    function handleLightboxKey(event: KeyboardEvent) {
      if (!preview || !previewCandidate) {
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        setPreview(null);
      } else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
        const list = preview.chapterCandidates;
        if (list.length <= 1) {
          return;
        }
        event.preventDefault();
        const currentIndex = list.findIndex((item) => item.id === previewCandidate.id);
        const delta = event.key === "ArrowRight" ? 1 : -1;
        const nextIndex = (currentIndex + delta + list.length) % list.length;
        const nextCandidate = list[nextIndex];
        setPreview((current) => (current ? { ...current, candidate: nextCandidate, select: undefined } : null));
      } else if (event.key === "Enter" && preview.select && !isBusy) {
        event.preventDefault();
        preview.select();
        setPreview(null);
      }
    }
    window.addEventListener("keydown", handleLightboxKey, true);
    return () => window.removeEventListener("keydown", handleLightboxKey, true);
  }, [isBusy, preview, previewCandidate]);

  const attentionCount = reviewDraft.paragraphs.filter((paragraph) => paragraphNeedsAttention(paragraph, candidatesByChapter)).length;
  const visibleParagraphs = reviewDraft.paragraphs.filter((paragraph) => {
    if (filter === "with_frame") {
      return paragraph.selected_frame_ids.length > 0;
    }
    if (filter === "without_frame") {
      return paragraph.selected_frame_ids.length === 0;
    }
    if (filter === "attention") {
      return paragraphNeedsAttention(paragraph, candidatesByChapter);
    }
    return true;
  });

  return (
    <div className="modal-backdrop" onMouseDown={onClose}>
      <section
        aria-label="核对笔记与配图"
        aria-modal="true"
        className="frame-review-modal"
        onMouseDown={(event) => event.stopPropagation()}
        role="dialog"
      >
        <div className="modal-header">
          <div>
            <h2>核对笔记与配图</h2>
          </div>
          <div className="frame-review-header-actions">
            <span className="mini-badge ok">{selectedFrames.length} / {frameLimit} 张</span>
            <button className="icon-button" onClick={onClose} title="关闭配图审核" type="button">
              <X size={18} />
            </button>
          </div>
        </div>

        <div className="review-navigation">
          <label>
            跳到章节
            <select
              defaultValue=""
              onChange={(event) => {
                const targetId = event.currentTarget.value;
                setFilter("all");
                requestAnimationFrame(() => {
                  const section = document.getElementById(`review-${targetId}`);
                  section?.scrollIntoView({ block: "start" });
                });
                event.currentTarget.value = "";
              }}
            >
              <option value="" disabled>选择章节</option>
              {reviewDraft.paragraphs.map((paragraph) => (
                <option key={paragraph.id} value={paragraph.id}>
                  {paragraph.chapter_index + 1}. {paragraph.title} · {paragraph.selected_frame_ids.length ? "有图" : "未选图"}
                </option>
              ))}
            </select>
          </label>
          <div className="review-filter-pills" role="group" aria-label="章节筛选">
            <button className={filter === "all" ? "small-button strong" : "small-button"} onClick={() => setFilter("all")} type="button">
              全部 ({reviewDraft.paragraphs.length})
            </button>
            <button className={filter === "with_frame" ? "small-button strong" : "small-button"} onClick={() => setFilter("with_frame")} type="button">
              已选图 ({reviewDraft.paragraphs.filter((p) => p.selected_frame_ids.length > 0).length})
            </button>
            <button className={filter === "without_frame" ? "small-button strong" : "small-button"} onClick={() => setFilter("without_frame")} type="button">
              未选图 ({reviewDraft.paragraphs.filter((p) => p.selected_frame_ids.length === 0).length})
            </button>
            {attentionCount > 0 && (
              <button className={filter === "attention" ? "small-button strong" : "small-button"} onClick={() => setFilter("attention")} type="button">
                待核对 ({attentionCount})
              </button>
            )}
          </div>
          {error && <p className="inline-error" role="alert">{error}</p>}
        </div>
        <div className="modal-body frame-review-body">
          <div className="frame-candidate-groups">
            {visibleParagraphs.map((paragraph) => {
              const candidates = candidatesByChapter.get(paragraph.chapter_index) ?? [];
              const context = contextByChapter.get(paragraph.chapter_index);
              const chunk =
                chunks.find((item) =>
                  rangesOverlap(paragraph.start_time, paragraph.end_time, item.start_time, item.end_time)
                ) ?? findChunkForChapterContext(context, chunks);
              const isRegeneratingThisChunk = Boolean(chunk ? regeneratingChunkId === chunk.id : isBusy);
              return (
                <ReviewParagraphEditor
                  candidates={candidates}
                  frameLimit={frameLimit}
                  selectedFrames={selectedFrames}
                  isBusy={isBusy}
                  isCapturing={capturingChapterIndex === paragraph.chapter_index}
                  isRegenerating={isRegeneratingThisChunk}
                  isSaving={savingParagraphId === paragraph.id}
                  jobId={jobId}
                  key={paragraph.id}
                  onCaptureFrame={onCaptureFrame}
                  onPreviewCandidate={setPreview}
                  onRegenerate={() => {
                    chunk ? onRegenerateChunk(chunk.id) : onRegenerateNote();
                  }}
                  onSave={onSaveParagraph}
                  paragraph={paragraph}
                />
              );
            })}
          </div>
        </div>

        <div className="modal-footer">
          {canFinalize && onFinalize ? (
            <button className="small-button strong" disabled={isBusy || isFinalizing} onClick={onFinalize} type="button">
              {isFinalizing ? <Loader2 className="spin" size={14} /> : <CheckCircle2 size={14} />}
              确认定稿
            </button>
          ) : (
            <span className="hint-text">已定稿 · 替换配图或编辑正文后可直接重新定稿</span>
          )}
          <button className="small-button" onClick={onClose} type="button">
            完成
          </button>
        </div>
      </section>
      {preview && previewCandidate && (
        <div className="frame-image-preview-backdrop" onMouseDown={(event) => {
          event.stopPropagation();
          if (event.target === event.currentTarget) {
            setPreview(null);
          }
        }}>
          <section aria-label="候选配图预览" className="frame-image-preview" role="dialog">
            <div className="frame-image-preview-head">
              <div>
                <strong>{formatCandidateTime(previewCandidate.time)}</strong>
                <span>{previewCandidate.reason}</span>
              </div>
              <div className="frame-candidate-group-actions">
                {preview.chapterCandidates.length > 1 && (
                  <>
                    <button
                      aria-label="上一张候选图"
                      className="icon-button"
                      onClick={() => {
                        const list = preview.chapterCandidates;
                        const idx = list.findIndex((item) => item.id === previewCandidate.id);
                        const prev = list[(idx - 1 + list.length) % list.length];
                        setPreview((current) => (current ? { ...current, candidate: prev, select: undefined } : null));
                      }}
                      title="上一张 (←)"
                      type="button"
                    >
                      <ChevronLeft size={16} />
                    </button>
                    <button
                      aria-label="下一张候选图"
                      className="icon-button"
                      onClick={() => {
                        const list = preview.chapterCandidates;
                        const idx = list.findIndex((item) => item.id === previewCandidate.id);
                        const next = list[(idx + 1) % list.length];
                        setPreview((current) => (current ? { ...current, candidate: next, select: undefined } : null));
                      }}
                      title="下一张 (→)"
                      type="button"
                    >
                      <ChevronRight size={16} />
                    </button>
                  </>
                )}
                {preview.select && (
                  <button
                    className="small-button strong"
                    disabled={isBusy}
                    onClick={() => {
                      preview.select?.();
                      setPreview(null);
                    }}
                    type="button"
                  >
                    {preview.selectLabel}
                  </button>
                )}
                <button className="icon-button" onClick={() => setPreview(null)} title="关闭预览 (Esc)" type="button">
                  <X size={18} />
                </button>
              </div>
            </div>
            <div className="frame-image-preview-body">
              <img alt={previewCandidate.reason} src={`/api/jobs/${jobId}/assets/${previewCandidate.path}`} />
              <div className="frame-image-preview-reference">
                <div>
                  <strong>笔记依据</strong>
                  <p>{previewCandidate.note_excerpt || previewCandidate.reason || "暂无笔记依据。"}</p>
                </div>
                <div>
                  <strong>附近字幕</strong>
                  <p>{previewCandidate.subtitle_excerpt || "暂无该时间点附近字幕。"}</p>
                </div>
              </div>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}

function ReviewParagraphEditor({
  candidates,
  frameLimit,
  selectedFrames,
  isBusy,
  isCapturing,
  isRegenerating,
  isSaving,
  jobId,
  onCaptureFrame,
  onPreviewCandidate,
  onRegenerate,
  onSave,
  paragraph
}: {
  candidates: FrameCandidate[];
  frameLimit: number;
  selectedFrames: SelectedFrameOption[];
  isBusy: boolean;
  isCapturing: boolean;
  isRegenerating: boolean;
  isSaving: boolean;
  jobId: string;
  onCaptureFrame?: (chapterIndex: number, timestamp: number, reason?: string) => void;
  onPreviewCandidate: (preview: FramePreview) => void;
  onRegenerate: () => void;
  onSave: (
    paragraphId: string,
    body: string,
    selectedFrameIds: string[],
    status: ReviewDraftParagraphStatus,
    replaceFrameId?: string
  ) => void;
  paragraph: ReviewDraftParagraph;
}) {
  const [body, setBody] = useState(paragraph.body);
  const [selectedFrameIds, setSelectedFrameIds] = useState(paragraph.selected_frame_ids);
  const [replaceFrameId, setReplaceFrameId] = useState("");
  const [customTimeInput, setCustomTimeInput] = useState("");
  const savedSelection = paragraph.selected_frame_ids.join("|");

  useEffect(() => setBody(paragraph.body), [paragraph.body, paragraph.id]);
  useEffect(() => {
    setSelectedFrameIds(savedSelection ? savedSelection.split("|") : []);
    setReplaceFrameId("");
  }, [paragraph.id, savedSelection]);

  const selectedSet = new Set(selectedFrameIds);
  const hasChanges =
    body.trim() !== paragraph.body.trim() ||
    selectedFrameIds.join("|") !== savedSelection;
  const otherSelectedFrames = selectedFrames.filter((frame) => frame.chapterId !== paragraph.id);
  const overflow = Math.max(0, otherSelectedFrames.length + selectedFrameIds.length - frameLimit);
  const needsReplacement = overflow > 0 && selectedFrameIds.length > paragraph.selected_frame_ids.length;
  const canReplace = overflow === 1 && otherSelectedFrames.some((frame) => frame.id === replaceFrameId);
  const baseNudgeTime =
    candidates.find((item) => selectedSet.has(item.id))?.time ??
    candidates[0]?.time ??
    (paragraph.start_time + paragraph.end_time) / 2;

  function toggleFrame(candidateId: string) {
    setSelectedFrameIds((current) =>
      current.includes(candidateId) ? current.filter((id) => id !== candidateId) : [...current, candidateId]
    );
  }

  function applyChapterFrame(candidateId: string) {
    const nextIds = [candidateId];
    setSelectedFrameIds(nextIds);
    const wouldOverflow = Math.max(0, otherSelectedFrames.length + nextIds.length - frameLimit);
    if (wouldOverflow === 0) {
      onSave(paragraph.id, body, nextIds, "edited");
    }
  }

  function triggerCustomCapture(targetSeconds: number | null) {
    if (!onCaptureFrame || targetSeconds === null || Number.isNaN(targetSeconds)) {
      return;
    }
    const clamped = Math.max(0, targetSeconds);
    onCaptureFrame(paragraph.chapter_index, clamped, `手动微调截取 · ${formatCandidateTime(clamped)}`);
  }

  return (
    <section className="frame-candidate-group review-paragraph-group" id={`review-${paragraph.id}`} tabIndex={-1}>
      <div className="frame-candidate-group-head">
        <div className="frame-candidate-title-line">
          <strong>{paragraph.title || `第 ${paragraph.chapter_index + 1} 段`}</strong>
          <span>{formatSecondsRange(paragraph.start_time, paragraph.end_time)}</span>
          <span className={`mini-badge ${paragraph.status === "approved" ? "ok" : ""}`}>
            {formatReviewParagraphStatus(paragraph.status)}
          </span>
        </div>
        <div className="frame-candidate-group-actions">
          <button className="small-button" disabled={isBusy || isRegenerating} onClick={onRegenerate} type="button">
            {isRegenerating ? <Loader2 className="spin" size={14} /> : <RefreshCw size={14} />}
            重新生成本段文字
          </button>
          <button
            className="small-button strong"
            disabled={isBusy || isSaving || (needsReplacement && !canReplace) || (!hasChanges && paragraph.status === "approved")}
            onClick={() => onSave(
              paragraph.id, body, selectedFrameIds, hasChanges ? "edited" : "approved",
              needsReplacement ? replaceFrameId : undefined
            )}
            type="button"
          >
            {isSaving ? <Loader2 className="spin" size={14} /> : <CheckCircle2 size={14} />}
            保存本段
          </button>
          {hasChanges && <span>有未保存修改</span>}
        </div>
      </div>

      <div className="review-paragraph-layout" aria-label="段落审稿">
        <label className="frame-candidate-reference-panel review-paragraph-editor">
          <strong>文案编辑</strong>
          <textarea value={body} onChange={(event) => setBody(event.target.value)} />
        </label>
        <details className="frame-candidate-reference-panel review-subtitle-evidence">
          <summary>字幕依据</summary>
          {!paragraph.evidence_reference_valid && (
            <p className="inline-error">该段字幕证据引用已失效，请重新生成笔记或复核稿。</p>
          )}
          {paragraph.unsupported_numeric_claims.length > 0 && (
            <p className="inline-error">
              字幕中未找到这些数字：{paragraph.unsupported_numeric_claims.join("、")}
            </p>
          )}
          {paragraph.unsupported_technical_identifiers.length > 0 && (
            <p className="field-hint">
              字幕中未找到这些技术标识：{paragraph.unsupported_technical_identifiers.join("、")}
            </p>
          )}
          <textarea
            aria-label="字幕依据内容"
            className="review-subtitle-textarea"
            readOnly
            value={formatReviewSubtitleEvidence(paragraph.subtitle_segments)}
          />
        </details>

        <div className="review-frame-column">
          <div className="review-frame-column-head">
            <strong>配图 · {candidates.length} 张候选</strong>
            {onCaptureFrame && (
              <div className="frame-nudge-controls" aria-label="微调抽帧">
                {[-10, -5, 5, 10].map((delta) => (
                  <button
                    className="mini-nudge-button"
                    disabled={isBusy || isCapturing}
                    key={delta}
                    onClick={() => triggerCustomCapture(baseNudgeTime + delta)}
                    title={`在 ${formatCandidateTime(Math.max(0, baseNudgeTime + delta))} 处补抽一帧`}
                    type="button"
                  >
                    {delta > 0 ? `+${delta}s` : `${delta}s`}
                  </button>
                ))}
                <input
                  aria-label="自定义抽帧时间"
                  className="mini-time-input"
                  disabled={isBusy || isCapturing}
                  onChange={(event) => setCustomTimeInput(event.target.value)}
                  placeholder={formatCandidateTime(baseNudgeTime)}
                  type="text"
                  value={customTimeInput}
                />
                <button
                  className="mini-nudge-button strong"
                  disabled={isBusy || isCapturing || parseTimestampInput(customTimeInput) === null}
                  onClick={() => {
                    triggerCustomCapture(parseTimestampInput(customTimeInput));
                    setCustomTimeInput("");
                  }}
                  title="按输入时间点补抽一帧"
                  type="button"
                >
                  {isCapturing ? <Loader2 className="spin" size={12} /> : <Camera size={12} />}
                  抽帧
                </button>
              </div>
            )}
          </div>
          {needsReplacement && (
            overflow === 1 && otherSelectedFrames.length > 0 ? (
              <div className="review-replacement-panel">
                <label className="review-replacement">
                  已达上限，替换哪张图？
                  <select disabled={isBusy} value={replaceFrameId} onChange={(event) => setReplaceFrameId(event.target.value)}>
                    <option value="">选择已选图片</option>
                    {otherSelectedFrames.map((frame) => <option key={frame.id} value={frame.id}>{frame.label}</option>)}
                  </select>
                </label>
                <div className="quick-swap-list" aria-label="一键跨章换图">
                  {otherSelectedFrames.map((frame) => (
                    <button
                      className="quick-swap-chip"
                      disabled={isBusy || isSaving}
                      key={frame.id}
                      onClick={() => onSave(paragraph.id, body, selectedFrameIds, "edited", frame.id)}
                      title={`一键移除「${frame.label}」并保存当前选图`}
                      type="button"
                    >
                      {frame.path && <img alt="" src={`/api/jobs/${jobId}/assets/${frame.path}`} />}
                      <span>换掉：{frame.label}</span>
                    </button>
                  ))}
                </div>
              </div>
            ) : <p className="field-hint">请减少选图后再保存。</p>
          )}
          {candidates.length === 0 ? (
            <p className="frame-candidate-empty">本段暂无候选配图。</p>
          ) : (
            <div className="frame-candidate-strip review-frame-list">
              {candidates.map((candidate) => {
                const isSelected = selectedSet.has(candidate.id);
                const canSetAsChapterFrame = !isSelected && selectedFrameIds.length <= 1;
                const willInstantSave = Math.max(0, otherSelectedFrames.length + 1 - frameLimit) === 0;
                const selectLabel = selectedFrameIds.length
                  ? (willInstantSave ? "一键替换配图" : "替换本章配图")
                  : (willInstantSave ? "一键选为配图" : "选为本章配图");
                const select = () => applyChapterFrame(candidate.id);
                return (
                  <article
                    className={`frame-candidate-card ${isSelected ? "selected" : ""} ${candidate.rejected ? "rejected" : ""}`}
                    key={candidate.id}
                  >
                    <div className="frame-image-wrap">
                      <label className="frame-candidate-check">
                        <input
                          aria-label={`选用 ${formatCandidateTime(candidate.time)} ${candidate.reason}`}
                          checked={isSelected}
                          disabled={isBusy || isSaving}
                          onChange={() => toggleFrame(candidate.id)}
                          type="checkbox"
                        />
                      </label>
                      <img alt={candidate.reason} loading="lazy" src={`/api/jobs/${jobId}/assets/${candidate.path}`} />
                      <button
                        aria-label={`放大预览 ${formatCandidateTime(candidate.time)}`}
                        className="frame-candidate-zoom"
                        onClick={() => onPreviewCandidate({
                          candidate,
                          chapterCandidates: candidates,
                          select: canSetAsChapterFrame ? select : undefined,
                          selectLabel
                        })}
                        title="放大预览"
                        type="button"
                      >
                        <ZoomIn size={15} />
                      </button>
                    </div>
                    <div className="frame-candidate-body">
                      <div className="review-frame-caption">{candidate.reason}</div>
                      {canSetAsChapterFrame && (
                        <button className="small-button" disabled={isBusy || isSaving} onClick={select} type="button">
                          {selectLabel}
                        </button>
                      )}
                      <div className="frame-candidate-meta">
                        <span>{formatCandidateTime(candidate.time)}</span>
                        <span className="mini-badge">{formatCandidateSource(candidate.source)}</span>
                        <span className={candidate.quality_score < 0.5 ? "mini-badge warn" : "mini-badge"}>
                          画质 {Math.round(candidate.quality_score * 100)}%
                        </span>
                        {candidate.scene_sample_count > 0 && (
                          <span className={candidate.stability_score < 0.5 ? "mini-badge warn" : "mini-badge"}>
                            稳定 {Math.round(candidate.stability_score * 100)}%
                          </span>
                        )}
                        {Math.abs(candidate.time_offset) >= 0.1 && (
                          <span className="mini-badge">
                            锚点{candidate.time_offset > 0 ? "+" : ""}
                            {candidate.time_offset.toFixed(1)}s
                          </span>
                        )}
                        {candidate.similarity > 0 && (
                          <span className="mini-badge">相似度 {Math.round(candidate.similarity * 100)}%</span>
                        )}
                        {isSelected && <span className="mini-badge ok">已选</span>}
                        {candidate.rejected && <span className="mini-badge warn">已拒绝</span>}
                        {candidate.risk_flags.map((flag) => (
                          <span className="mini-badge warn" key={flag}>
                            {formatCandidateRisk(flag)}
                          </span>
                        ))}
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </section>
  );
}

function paragraphNeedsAttention(
  paragraph: ReviewDraftParagraph,
  candidatesByChapter: Map<number, FrameCandidate[]>
): boolean {
  if (!paragraph.evidence_reference_valid || paragraph.unsupported_numeric_claims.length > 0) {
    return true;
  }
  const selectedIds = new Set(paragraph.selected_frame_ids);
  const candidates = candidatesByChapter.get(paragraph.chapter_index) ?? [];
  return candidates.some((candidate) => selectedIds.has(candidate.id) && candidate.risk_flags.length > 0);
}

function parseTimestampInput(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) {
    return null;
  }
  if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
    return Number(trimmed);
  }
  const parts = trimmed.split(":").map((part) => Number(part));
  if (parts.some((value) => Number.isNaN(value) || value < 0)) {
    return null;
  }
  if (parts.length === 2) {
    return parts[0] * 60 + parts[1];
  }
  if (parts.length === 3) {
    return parts[0] * 3600 + parts[1] * 60 + parts[2];
  }
  return null;
}

function findChunkForChapterContext(
  context: FrameCandidateIndex["chapter_contexts"][number] | undefined,
  chunks: NoteChunkMeta[]
) {
  if (!context || chunks.length === 0) {
    return null;
  }
  const midpoint = (context.start_time + context.end_time) / 2;
  return (
    chunks.find((chunk) =>
      rangesOverlap(context.start_time, context.end_time, chunk.start_time, chunk.end_time)
    ) ??
    chunks.find((chunk) => chunk.start_time <= midpoint && midpoint <= chunk.end_time) ??
    null
  );
}

function rangesOverlap(leftStart: number, leftEnd: number, rightStart: number, rightEnd: number) {
  return Math.max(leftStart, rightStart) <= Math.min(leftEnd, rightEnd);
}

function formatCandidateTime(value: number) {
  const seconds = Math.max(0, Math.floor(value));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  const remainingSeconds = seconds % 60;
  return [hours, minutes, remainingSeconds].map((part) => String(part).padStart(2, "0")).join(":");
}

function formatCandidateSource(source: FrameCandidate["source"]) {
  return source === "note_key_moment" ? "字幕定位" : "章节抽样";
}

function formatCandidateRisk(flag: string) {
  const labels: Record<string, string> = {
    duplicate_frame: "重复风险",
    outside_chapter: "超出章节时间",
    anchor_mismatch: "偏离字幕定位",
    black_frame: "黑屏风险",
    white_frame: "白屏风险",
    underexposed: "画面偏暗",
    overexposed: "画面过曝",
    low_contrast: "对比度低",
    blurry_frame: "可能模糊",
    transition_frame: "转场风险"
  };
  return labels[flag] ?? flag;
}

function formatReviewParagraphStatus(status: ReviewDraftParagraphStatus) {
  if (status === "approved") {
    return "已确认";
  }
  if (status === "edited") {
    return "已修改";
  }
  return "待审核";
}

function formatReviewSubtitleEvidence(segments: ReviewDraftParagraph["subtitle_segments"]) {
  if (segments.length === 0) {
    return "暂无可用字幕片段。";
  }
  return segments.map((segment) => `${formatSecondsRange(segment.start, segment.end)}  ${segment.text}`).join("\n");
}
