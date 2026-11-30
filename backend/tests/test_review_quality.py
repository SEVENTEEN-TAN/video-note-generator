from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import main, review_quality
from backend.app.frame_quality import analyze_grayscale_pixels
from backend.app.job_store import JobStore
from backend.app.main import app
from backend.app.processor import ZIP_DIRTY_MARKER
from backend.app.frame_candidates import write_frame_candidate_index
from backend.app.models import (
    ChapterQualityReport,
    FrameCandidate,
    FrameCandidateIndex,
    QualityIssue,
    QualityReport,
    QualityScores,
)
from backend.app.review_drafts import build_review_draft, load_review_draft, update_review_draft_paragraph, write_review_draft
from backend.app.review_quality import build_quality_report, load_quality_report, write_quality_report


def test_quality_report_models_serialize_expected_shape() -> None:
    report = QualityReport(
        status="review_recommended",
        scores=QualityScores(coverage=0.75, structure=1.0, frames=0.5, stability=0.8),
        issues=[
            QualityIssue(
                severity="warning",
                type="low_chapter_coverage",
                message="Chapter note is short compared with transcript coverage.",
                chapter_index=0,
                frame_ids=[],
            )
        ],
        chapter_reports=[
            ChapterQualityReport(
                chapter_index=0,
                title="Intro",
                start_time=0,
                end_time=60,
                transcript_chars=1200,
                note_chars=180,
                selected_frame_count=0,
                issues=["low_chapter_coverage"],
            )
        ],
    )

    payload = report.model_dump(mode="json")

    assert payload["status"] == "review_recommended"
    assert payload["scores"]["coverage"] == 0.75
    assert payload["issues"][0]["type"] == "low_chapter_coverage"
    assert payload["chapter_reports"][0]["title"] == "Intro"


def write_transcript(job_dir: Path) -> None:
    payload = {
        "text": " ".join(["intro"] * 1000),
        "segments": [
            {"start": 0.0, "end": 30.0, "text": " ".join(["intro"] * 180)},
            {"start": 30.0, "end": 60.0, "text": " ".join(["intro"] * 180)},
            {"start": 60.0, "end": 120.0, "text": " ".join(["advanced"] * 220)},
        ],
    }
    (job_dir / "transcript.json").write_text(json.dumps(payload), encoding="utf-8")


def test_build_quality_report_flags_low_coverage_and_missing_frames(tmp_path) -> None:
    write_transcript(tmp_path)
    (tmp_path / "note.md").write_text(
        "\n".join(
            [
                "# Course",
                "",
                "## 分章节笔记",
                "",
                "### Intro",
                "",
                "`00:00:00 - 00:01:00`",
                "",
                "Short note.",
                "",
                "### Advanced",
                "",
                "`00:01:00 - 00:02:00`",
                "",
                "![same](frames/frame_001.jpg)",
                "",
                "Detailed explanation " * 80,
                "",
                "参考时间：",
                "- `00:01:05 - 00:01:20`",
            ]
        ),
        encoding="utf-8-sig",
    )

    report = build_quality_report(tmp_path)

    assert report.status == "review_recommended"
    assert any(issue.type == "low_chapter_coverage" for issue in report.issues)
    assert any(issue.type == "missing_chapter_frame" for issue in report.issues)
    intro = report.chapter_reports[0]
    assert intro.title == "Intro"
    assert "low_chapter_coverage" in intro.issues
    assert "missing_chapter_frame" in intro.issues


def test_build_quality_report_flags_duplicate_frame_references(tmp_path) -> None:
    write_transcript(tmp_path)
    (tmp_path / "note.md").write_text(
        "\n".join(
            [
                "# Course",
                "",
                "### First",
                "",
                "`00:00:00 - 00:01:00`",
                "",
                "![one](frames/frame_001.jpg)",
                "",
                "![two](frames/frame_001.jpg)",
                "",
                "A detailed enough section " * 80,
            ]
        ),
        encoding="utf-8-sig",
    )

    report = build_quality_report(tmp_path)

    duplicate_issues = [issue for issue in report.issues if issue.type == "duplicate_frame_reference"]
    assert len(duplicate_issues) == 1
    assert duplicate_issues[0].frame_ids == ["frames/frame_001.jpg"]
    assert report.scores.frames < 1


def test_build_quality_report_flags_selected_candidate_visual_risk(tmp_path) -> None:
    write_transcript(tmp_path)
    (tmp_path / "note.md").write_text(
        "\n".join(
            [
                "# Course",
                "",
                "### First",
                "",
                "`00:00:00 - 00:01:00`",
                "",
                "![one](frames/frame_001.jpg)",
                "",
                "A detailed enough section " * 80,
            ]
        ),
        encoding="utf-8-sig",
    )
    write_frame_candidate_index(
        tmp_path,
        FrameCandidateIndex(
            candidates=[
                FrameCandidate(
                    id="chapter_001_candidate_001",
                    chapter_index=0,
                    time=20,
                    path="review/frame_candidates/chapter_001/candidate_001.jpg",
                    reason="Dark frame",
                    source="chapter_fallback",
                    hash="0",
                    similarity=0,
                    quality_score=0.05,
                    brightness=0.01,
                    contrast=0.01,
                    sharpness=0.01,
                    dark_ratio=0.99,
                    bright_ratio=0,
                    risk_flags=["black_frame", "low_contrast", "blurry_frame"],
                    selected=True,
                )
            ]
        ),
    )

    report = build_quality_report(tmp_path)

    visual_issues = [issue for issue in report.issues if issue.type == "selected_frame_visual_risk"]
    assert len(visual_issues) == 1
    assert visual_issues[0].severity == "error"
    assert visual_issues[0].frame_ids == ["chapter_001_candidate_001"]
    assert report.status == "needs_attention"
    assert report.scores.frames < 1


def test_build_quality_report_treats_selected_transition_frame_as_error(tmp_path) -> None:
    write_transcript(tmp_path)
    (tmp_path / "note.md").write_text(
        "# Demo\n\n### First\n\n`00:00:00 - 00:01:00`\n\n" + ("Detailed section. " * 80),
        encoding="utf-8-sig",
    )
    write_frame_candidate_index(
        tmp_path,
        FrameCandidateIndex(
            candidates=[
                FrameCandidate(
                    id="transition-candidate",
                    chapter_index=0,
                    time=20,
                    anchor_time=19.5,
                    time_offset=0.5,
                    path="review/frame_candidates/chapter_001/candidate_001.jpg",
                    reason="Transition frame",
                    source="chapter_fallback",
                    hash="0",
                    similarity=0,
                    quality_score=0.8,
                    stability_score=0.2,
                    transition_score=0.8,
                    scene_sample_count=5,
                    risk_flags=["transition_frame"],
                    selected=True,
                )
            ]
        ),
    )

    report = build_quality_report(tmp_path)

    issue = next(issue for issue in report.issues if issue.type == "selected_frame_visual_risk")
    assert issue.severity == "error"
    assert "疑似转场" in issue.message


def test_quality_report_uses_human_review_body_and_selected_frames(tmp_path) -> None:
    (tmp_path / "transcript.json").write_text(
        json.dumps(
            {
                "text": "MCP supports 3 tools.",
                "segments": [
                    {"start": 0, "end": 10, "text": "MCP supports 3 tools."},
                ],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "note.md").write_text(
        "\n".join(
            [
                "# Demo",
                "",
                "### Evidence",
                "",
                "`00:00:00 - 00:00:10`",
                "",
                "MCP supports 3 tools.",
            ]
        ),
        encoding="utf-8-sig",
    )
    write_frame_candidate_index(
        tmp_path,
        FrameCandidateIndex(
            candidates=[
                FrameCandidate(
                    id="chapter_001_candidate_001",
                    chapter_index=0,
                    time=5,
                    path="review/frame_candidates/chapter_001/candidate_001.jpg",
                    reason="Black frame",
                    source="chapter_fallback",
                    hash="0",
                    similarity=0,
                    quality_score=0.05,
                    risk_flags=["black_frame"],
                    selected=True,
                )
            ]
        ),
    )
    draft = build_review_draft(tmp_path)
    update_review_draft_paragraph(
        tmp_path,
        draft.paragraphs[0].id,
        body="MCP supports 9 tools through GPT-9.",
        selected_frame_ids=[],
        status="edited",
    )

    report = build_quality_report(tmp_path)

    assert any(
        issue.type == "unsupported_numeric_evidence" and "9" in issue.message
        for issue in report.issues
    )
    assert any(
        issue.type == "unsupported_technical_identifier" and "GPT-9" in issue.message
        for issue in report.issues
    )
    assert any(issue.type == "missing_chapter_frame" for issue in report.issues)
    assert not any(issue.type == "selected_frame_visual_risk" for issue in report.issues)


def test_quality_report_and_review_evidence_use_corrected_transcript(tmp_path) -> None:
    (tmp_path / "transcript.json").write_text(
        '{"text":"MCP supports 3 tools.","segments":[{"start":0,"end":10,"text":"MCP supports 3 tools."}]}',
        encoding="utf-8",
    )
    (tmp_path / "transcript.corrected.json").write_text(
        '{"text":"MCP supports 4 tools.","segments":[{"start":0,"end":10,"text":"MCP supports 4 tools."}]}',
        encoding="utf-8",
    )
    (tmp_path / "note.md").write_text(
        "# Demo\n\n### Evidence\n\n`00:00:00 - 00:00:10`\n\nMCP supports 4 tools.\n",
        encoding="utf-8-sig",
    )

    draft = build_review_draft(tmp_path)
    report = build_quality_report(tmp_path)

    assert draft.paragraphs[0].subtitle_segments[0].text == "MCP supports 4 tools."
    assert draft.paragraphs[0].unsupported_numeric_claims == []
    assert not any(issue.type == "unsupported_numeric_evidence" for issue in report.issues)


def test_quality_report_flags_review_evidence_when_transcript_changes(tmp_path) -> None:
    (tmp_path / "transcript.json").write_text(
        '{"text":"MCP supports 3 tools.","segments":[{"start":0,"end":10,"text":"MCP supports 3 tools."}]}',
        encoding="utf-8",
    )
    (tmp_path / "note.md").write_text(
        "# Demo\n\n### Evidence\n\n`00:00:00 - 00:00:10`\n\nMCP supports 3 tools.\n",
        encoding="utf-8-sig",
    )
    build_review_draft(tmp_path)
    (tmp_path / "transcript.corrected.json").write_text(
        '{"text":"MCP supports 4 tools.","segments":[{"start":0,"end":10,"text":"MCP supports 4 tools."}]}',
        encoding="utf-8",
    )

    report = build_quality_report(tmp_path)

    assert any(issue.type == "stale_evidence_transcript" for issue in report.issues)
    assert any(issue.type == "invalid_chapter_evidence_reference" for issue in report.issues)
    assert report.status == "needs_attention"


def test_build_quality_report_uses_debug_log_for_stability(tmp_path) -> None:
    write_transcript(tmp_path)
    (tmp_path / "note.md").write_text(
        "\n".join(
            [
                "# Course",
                "",
                "### Stable Enough",
                "",
                "`00:00:00 - 00:02:00`",
                "",
                "![frame](frames/frame_001.jpg)",
                "",
                "A detailed enough section " * 120,
            ]
        ),
        encoding="utf-8-sig",
    )
    events = [
        {"stage": "note_model_call", "message": "invalid_json", "details": {"context": "note-reduce"}},
        {"stage": "generate_chunked_note_draft", "message": "fallback_to_transcript_chunk", "details": {}},
        {"stage": "note_model_call", "message": "response_received", "details": {"finish_reason": "length"}},
        {"stage": "reduce_note_drafts", "message": "fallback_to_deterministic_merge", "details": {}},
    ]
    (tmp_path / "debug.log").write_text(
        "\n".join(json.dumps(event) for event in events) + "\n",
        encoding="utf-8",
    )

    report = build_quality_report(tmp_path)

    assert report.scores.stability == 0.75
    issue = next(issue for issue in report.issues if issue.type == "generation_instability")
    assert "4 条" in issue.message


def test_write_quality_report_persists_json_and_markdown(tmp_path) -> None:
    write_transcript(tmp_path)
    (tmp_path / "note.md").write_text(
        "\n".join(
            [
                "# Course",
                "",
                "### Chapter",
                "",
                "`00:00:00 - 00:02:00`",
                "",
                "![frame](frames/frame_001.jpg)",
                "",
                "A detailed enough section " * 120,
            ]
        ),
        encoding="utf-8-sig",
    )

    report = build_quality_report(tmp_path)
    paths = write_quality_report(tmp_path, report)

    assert paths.json_path == tmp_path / "review" / "quality_report.json"
    assert paths.markdown_path == tmp_path / "review" / "quality_report.md"
    assert "Quality Report" in paths.markdown_path.read_text(encoding="utf-8")
    saved = json.loads(paths.json_path.read_text(encoding="utf-8"))
    assert saved["status"] in {"ready", "review_recommended", "needs_attention"}


def test_quality_report_endpoint_generates_and_returns_report(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(main, "OUTPUTS_ROOT", tmp_path)
    monkeypatch.setattr(main, "store", JobStore(tmp_path))
    job_id = "quality-job"
    job_dir = tmp_path / job_id
    job_dir.mkdir()
    write_transcript(job_dir)
    (job_dir / "note.md").write_text(
        "\n".join(
            [
                "# Course",
                "",
                "### Chapter",
                "",
                "`00:00:00 - 00:02:00`",
                "",
                "![frame](frames/frame_001.jpg)",
                "",
                "A detailed enough section " * 120,
            ]
        ),
        encoding="utf-8-sig",
    )
    write_quality_report(job_dir, build_quality_report(job_dir))

    response = TestClient(app).get(f"/api/jobs/{job_id}/quality-report")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] in {"ready", "review_recommended", "needs_attention"}
    assert (job_dir / "review" / "quality_report.json").exists()
    assert (job_dir / "review" / "quality_report.md").exists()


def test_quality_report_get_does_not_generate_missing_report(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(main, "OUTPUTS_ROOT", tmp_path)
    monkeypatch.setattr(main, "store", JobStore(tmp_path))
    job_dir = tmp_path / "missing-quality-job"
    job_dir.mkdir()
    write_transcript(job_dir)
    (job_dir / "note.md").write_text("# Course", encoding="utf-8-sig")

    response = TestClient(app).get("/api/jobs/missing-quality-job/quality-report")

    assert response.status_code == 404
    assert not (job_dir / "review" / "quality_report.json").exists()


def test_quality_report_endpoint_rejects_job_without_note(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(main, "OUTPUTS_ROOT", tmp_path)
    monkeypatch.setattr(main, "store", JobStore(tmp_path))
    job_dir = tmp_path / "no-note-job"
    job_dir.mkdir()
    write_transcript(job_dir)

    response = TestClient(app).get("/api/jobs/no-note-job/quality-report")

    assert response.status_code == 400
    assert "note.md" in response.json()["detail"]


def test_recheck_fixes_old_timestamp_warnings_without_regenerating_note(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(main, "OUTPUTS_ROOT", tmp_path)
    monkeypatch.setattr(main, "store", JobStore(tmp_path))
    job_dir = tmp_path / "recheck-job"
    job_dir.mkdir()
    write_transcript(job_dir)
    note_path = job_dir / "note.md"
    note_path.write_text(
        "# Course\n\n### Chapter\n\n`00:00:00 - 00:01:00`\n\n"
        "A latent dimension of 128.\n",
        encoding="utf-8-sig",
    )
    original_note = note_path.read_bytes()
    frames = [
        FrameCandidate(
            id=f"frame-{index}", chapter_index=0, time=30 + index, path=f"frames/{index}.jpg",
            reason="Bright slide", source="chapter_fallback", hash=str(index), similarity=0,
            risk_flags=["overexposed"], selected=True,
        )
        for index in range(3)
    ]
    write_frame_candidate_index(job_dir, FrameCandidateIndex(candidates=frames))
    draft = build_review_draft(job_dir)
    paragraph = draft.paragraphs[0].model_copy(update={
        "body": "A latent dimension of 128.\n\nReference: `00:00:36 - 00:01:19`",
        "unsupported_numeric_claims": ["128", "00", "36", "01", "19"],
        "status": "edited",
    })
    write_review_draft(job_dir, draft.model_copy(update={"paragraphs": [paragraph]}))
    write_quality_report(job_dir, build_quality_report(job_dir).model_copy(update={"status": "needs_attention"}))
    (job_dir / "download.zip").write_bytes(b"previous export")

    response = TestClient(app).post("/api/jobs/recheck-job/review-assets/prepare")

    assert response.status_code == 200
    report = load_quality_report(job_dir)
    assert report.status == "review_recommended"
    assert report.scores.frames == 0.4
    assert all(issue.severity != "error" for issue in report.issues)
    assert all("画面偏亮" in issue.message for issue in report.issues if issue.type == "selected_frame_visual_risk")
    saved_paragraph = load_review_draft(job_dir).paragraphs[0]
    assert saved_paragraph.unsupported_numeric_claims == ["128"]
    assert saved_paragraph.body == paragraph.body
    assert saved_paragraph.selected_frame_ids == paragraph.selected_frame_ids
    assert note_path.read_bytes() == original_note
    assert (job_dir / ZIP_DIRTY_MARKER).is_file()


def test_quality_rechecks_old_exposure_warning_using_exported_frame(tmp_path, monkeypatch) -> None:
    write_transcript(tmp_path)
    asset = tmp_path / "frames" / "frame_001.jpg"
    asset.parent.mkdir()
    asset.touch()
    (tmp_path / "note.md").write_text(
        "### Chapter\n\n`00:00:00 - 00:01:00`\n\n"
        "![Slide](frames/frame_001.jpg)\n\n> 关键帧：`00:00:30`\n",
        encoding="utf-8",
    )
    candidate = FrameCandidate(
        id="selected-slide", chapter_index=0, time=30.75, path="review/frame_candidates/missing.jpg",
        reason="Bright slide", source="chapter_fallback", hash="slide", similarity=0,
        risk_flags=["overexposed", "transition_frame"], selected=True,
    )
    write_frame_candidate_index(tmp_path, FrameCandidateIndex(candidates=[candidate]))
    inspected = []
    original_analyze = review_quality.analyze_frame_visual_quality

    def analyze(path: Path):
        inspected.append(path)
        if path == asset:
            return analyze_grayscale_pixels(bytes([0, 255] * 12 + [0]), 5, 5)
        return original_analyze(path)

    monkeypatch.setattr(review_quality, "analyze_frame_visual_quality", analyze)

    report = build_quality_report(tmp_path)

    assert inspected == [tmp_path / candidate.path, asset]
    issue = next(issue for issue in report.issues if issue.type == "selected_frame_visual_risk")
    assert "偏亮" not in issue.message
    assert "转场" in issue.message


def test_review_quality_reports_out_of_chapter_replay_times(tmp_path) -> None:
    write_transcript(tmp_path)
    note_path = tmp_path / "note.md"
    note_path.write_text(
        "### Chapter\n\n`00:00:00 - 00:01:00`\n\n"
        "Lesson details.\n\n参考时间：\n- `00:00:20 - 00:00:25`\n- `00:01:20 - 00:01:25`\n",
        encoding="utf-8",
    )
    markdown_report = build_quality_report(tmp_path)
    write_review_draft(tmp_path, build_review_draft(tmp_path))
    draft_report = build_quality_report(tmp_path)

    for report in (markdown_report, draft_report):
        misplaced = [issue for issue in report.issues if issue.type == "out_of_chapter_quote_time"]
        assert len(misplaced) == 1
        assert misplaced[0].chapter_index == 0
        assert misplaced[0].severity == "warning"
        assert "00:01:20 - 00:01:25" in misplaced[0].message
        assert "00:00:20" not in misplaced[0].message
        assert report.scores.evidence == 0.92


def test_multi_chapter_evidence_scoring_scales_proportionally_for_long_courses() -> None:
    from backend.app.review_quality import NoteSection, _score_report

    sections = [
        NoteSection(index=i, title=f"Ch {i}", start_time=i * 60, end_time=(i + 1) * 60, body="ok", image_paths=[], has_reference_times=True)
        for i in range(16)
    ]
    chapters = [
        ChapterQualityReport(
            chapter_index=i, title=f"Ch {i}", start_time=i * 60, end_time=(i + 1) * 60,
            transcript_chars=1000, note_chars=500, selected_frame_count=1, issues=[],
        )
        for i in range(16)
    ]
    issues = [
        QualityIssue(severity="warning", type="unsupported_numeric_evidence", message="minor", chapter_index=2),
        QualityIssue(severity="warning", type="unsupported_numeric_evidence", message="minor", chapter_index=9),
        QualityIssue(severity="info", type="unsupported_technical_identifier", message="abbr", chapter_index=13),
    ]

    scores = _score_report(sections, chapters, issues)

    assert scores.evidence >= 0.90

