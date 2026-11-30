import { AlertTriangle } from "lucide-react";
import { useState } from "react";

import type { QualityReport } from "./types";

const severityRank = { error: 0, warning: 1, info: 2 };

export function QualityStatusControl({ report, disabled, onRefresh }: {
  report: QualityReport | null;
  disabled: boolean;
  onRefresh: () => Promise<void>;
}) {
  const [refreshing, setRefreshing] = useState(false);

  async function recheckQuality() {
    setRefreshing(true);
    try {
      await onRefresh();
    } finally {
      setRefreshing(false);
    }
  }

  if (!report) {
    return (
      <button className="small-button" disabled={disabled || refreshing} onClick={recheckQuality} type="button">
        {refreshing ? "检查中…" : "重新检查质量"}
      </button>
    );
  }

  const actionableIssues = report.issues
    .filter((issue) => issue.type !== "missing_chapter_frame")
    .sort((left, right) => severityRank[left.severity] - severityRank[right.severity]);
  const hasFrames = report.chapter_reports.some((chapter) => chapter.selected_frame_count > 0);
  return (
    <div className="quality-status-control">
      <button className={`quality-status ${report.status}`} type="button">
        {formatQualityStatus(report.status)}
      </button>
      <div className="quality-popover" role="region" aria-label="质量检查详情">
        <div className="quality-popover-head">
          <strong>质量复核</strong>
          <span>以下为自动规则评分。请逐项核对内容和配图。</span>
          <button className="small-button" disabled={disabled || refreshing} onClick={recheckQuality} type="button">
            {refreshing ? "检查中…" : "重新检查"}
          </button>
        </div>
        <div className="quality-score-grid">
          <QualityScore label="篇幅" value={report.scores.coverage} />
          <QualityScore label="结构" value={report.scores.structure} />
          <QualityScore label="配图" value={hasFrames ? report.scores.frames : null} />
          <QualityScore label="生成过程" value={report.scores.stability} />
          <QualityScore label="字幕证据" value={report.scores.evidence} />
        </div>
        {actionableIssues.length > 0 ? (
          <>
            <p className="quality-more">共 {actionableIssues.length} 条提示</p>
            <div className="quality-issues" tabIndex={0} aria-label="全部质量提示">
              {actionableIssues.map((issue, index) => (
                <div
                  className={`quality-issue ${issue.severity}`}
                  key={`${issue.type}-${issue.chapter_index ?? "global"}-${index}`}
                >
                  <AlertTriangle size={14} />
                  <span>
                    {issue.chapter_index !== null && issue.chapter_index !== undefined
                      ? `第 ${issue.chapter_index + 1} 章 · `
                      : ""}
                    {formatQualityIssueType(issue.type)}：{issue.message}
                  </span>
                </div>
              ))}
            </div>
          </>
        ) : (
          <p className="quality-empty">没有发现可测量的覆盖、配图或证据风险。</p>
        )}
      </div>
    </div>
  );
}

function QualityScore({ label, value }: { label: string; value: number | null }) {
  return (
    <div>
      <span>{label}</span>
      <strong>{value === null ? "未选" : `${Math.round(value * 100)}%`}</strong>
    </div>
  );
}

function formatQualityStatus(status: QualityReport["status"]) {
  if (status === "ready") {
    return "检查通过";
  }
  if (status === "needs_attention") {
    return "需要处理";
  }
  return "建议复核";
}

function formatQualityIssueType(type: string) {
  const labels: Record<string, string> = {
    low_chapter_coverage: "章节覆盖偏薄",
    missing_chapter_frame: "章节缺少配图",
    missing_timestamp_reference: "缺少引用时间",
    duplicate_frame_reference: "重复配图",
    selected_frame_visual_risk: "已选配图提醒",
    stale_evidence_transcript: "证据对应的字幕已变化",
    invalid_chapter_evidence_reference: "章节证据引用失效",
    invalid_key_moment_evidence_reference: "关键帧证据引用失效",
    out_of_chapter_quote_time: "回看时间超出本章",
    unsupported_numeric_evidence: "数字待核对",
    unsupported_technical_identifier: "技术标识缺少字幕证据",
    generation_instability: "生成记录"
  };
  return labels[type] ?? type;
}
