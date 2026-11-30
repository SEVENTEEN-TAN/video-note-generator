from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import main
from backend.app.frame_candidates import (
    build_frame_candidate_index,
    load_frame_candidate_index,
    reject_frame_candidate,
    select_frame_candidate,
    write_frame_candidate_index,
)
from backend.app.frame_quality import FrameVisualQuality
from backend.app.frame_stability import FrameStabilitySelection
from backend.app.job_store import JobStore
from backend.app.main import app
from backend.app.models import (
    Chapter,
    FrameCandidate,
    FrameCandidateIndex,
    KeyMoment,
    NoteDraft,
    NoteStyle,
    NoteVersion,
    NoteVersionIndex,
)
from backend.app.note_versions import write_note_version_index


def test_frame_candidate_models_serialize_expected_shape() -> None:
    index = FrameCandidateIndex(
        candidates=[
            FrameCandidate(
                id="chapter_001_candidate_001",
                chapter_index=0,
                time=12.5,
                path="review/frame_candidates/chapter_001/candidate_001.jpg",
                reason="Opening concept slide",
                source="chapter_fallback",
                hash="010101",
                duplicate_of=None,
                similarity=0.0,
                risk_flags=[],
                selected=True,
                rejected=False,
            )
        ]
    )

    payload = index.model_dump(mode="json")

    assert payload["candidates"][0]["id"] == "chapter_001_candidate_001"
    assert payload["candidates"][0]["selected"] is True
    assert payload["candidates"][0]["risk_flags"] == []
    assert payload["candidates"][0]["stability_score"] == 0.5


def test_frame_candidate_uses_stable_time_near_semantic_anchor(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    extracted: list[float] = []

    def fake_stability(_video_path, requests, _duration, *, is_cancelled=None):
        return {
            request.key: FrameStabilitySelection(
                anchor_time=request.anchor_time,
                selected_time=request.anchor_time + 0.5,
                stability_score=0.9,
                transition_score=0.1,
                sample_count=5,
                available=True,
            )
            for request in requests
        }

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        extracted.append(timestamp)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.select_stable_frame_times", fake_stability)
    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=1)

    first = index.candidates[0]
    assert extracted[0] == 20.5
    assert first.anchor_time == 20
    assert first.time == 20.5
    assert first.time_offset == 0.5
    assert first.stability_score == 0.9
    assert first.transition_score == 0.1
    assert first.scene_sample_count == 5


def write_candidate_job(job_dir: Path) -> Path:
    (job_dir / "metadata.json").write_text(json.dumps({"duration_seconds": 120}), encoding="utf-8")
    (job_dir / "transcript.json").write_text(
        json.dumps(
            {
                "text": "Intro transcript. Advanced transcript.",
                "segments": [
                    {"start": 0, "end": 60, "text": "Intro transcript."},
                    {"start": 60, "end": 120, "text": "Advanced transcript."},
                ],
            }
        ),
        encoding="utf-8",
    )
    (job_dir / "note.md").write_text(
        "\n".join(
            [
                "# Demo",
                "",
                "### Intro",
                "",
                "`00:00:00 - 00:01:00`",
                "",
                "> 关键帧：`00:00:20`：Intro slide",
                "",
                "Intro details",
                "",
                "### Advanced",
                "",
                "`00:01:00 - 00:02:00`",
                "",
                "Advanced details",
            ]
        ),
        encoding="utf-8-sig",
    )
    video_path = job_dir / "source_video" / "input.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    return video_path


def write_structured_note_draft(job_dir: Path, draft: NoteDraft) -> None:
    version_id = "note_001"
    version_dir = job_dir / "note_versions" / version_id
    (version_dir / "frames").mkdir(parents=True, exist_ok=True)
    (version_dir / "draft.json").write_text(draft.model_dump_json(indent=2), encoding="utf-8")
    write_note_version_index(
        job_dir,
        NoteVersionIndex(
            active_version_id=version_id,
            selected_version_ids=[version_id],
            versions=[
                NoteVersion(
                    id=version_id,
                    label="Structured",
                    note_style=NoteStyle.detailed,
                    note_language="zh",
                    note_model="test",
                    note_base_url="https://example.test/v1",
                    frame_limit=3,
                    note_path=f"note_versions/{version_id}/note.md",
                    frame_dir=f"note_versions/{version_id}/frames",
                    draft_path=f"note_versions/{version_id}/draft.json",
                )
            ],
        ),
    )


def test_frame_candidates_prefer_structured_draft_over_markdown_shape(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    write_structured_note_draft(
        tmp_path,
        NoteDraft(
            title="Structured note",
            chapters=[
                Chapter(
                    title="Structured chapter",
                    start_time=10,
                    end_time=50,
                    bullets=["Structured body"],
                )
            ],
            key_moments=[
                KeyMoment(
                    time=22.25,
                    reason="Structured key moment",
                    chapter_index=0,
                )
            ],
        ),
    )

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=1)

    assert len(index.candidates) == 1
    assert index.candidates[0].anchor_time == 22.25
    assert index.candidates[0].reason == "Structured key moment"
    assert index.chapter_contexts[0].title == "Structured chapter"
    assert index.chapter_contexts[0].start_time == 10
    assert index.chapter_contexts[0].end_time == 50
    assert index.chapter_contexts[0].note_excerpt == "Structured body"


def test_build_frame_candidate_index_selects_non_duplicate_defaults(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    extracted: list[float] = []

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        extracted.append(timestamp)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    hashes = [
        "0000000000000000",
        "0000000000000000",
        "1111111111111111",
        "2222222222222222",
        "2222222222222222",
        "3333333333333333",
    ]

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)
    qualities = iter([0.3, 0.9, 0.8, 0.2, 0.95, 0.7])
    monkeypatch.setattr(
        "backend.app.frame_candidates.analyze_frame_candidate",
        lambda _path: (hashes.pop(0), FrameVisualQuality(
            available=True,
            score=next(qualities),
            brightness=0.5,
            contrast=0.2,
            sharpness=0.2,
            dark_ratio=0,
            bright_ratio=0,
            risk_flags=(),
        )),
    )

    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=3)

    assert len(index.candidates) == 6
    assert extracted
    assert index.candidates[0].selected is False
    assert index.candidates[1].selected is False
    assert index.candidates[1].duplicate_of == index.candidates[0].id
    assert "duplicate_frame" in index.candidates[1].risk_flags
    assert index.candidates[2].selected is True
    assert index.candidates[5].selected is True
    assert [candidate.selected for candidate in index.candidates if candidate.chapter_index == 0].count(True) == 1
    assert [candidate.selected for candidate in index.candidates if candidate.chapter_index == 1].count(True) == 1


def test_frame_candidate_default_selection_avoids_severe_visual_risk(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    qualities = iter(
        [
            FrameVisualQuality(True, 0.95, 0.01, 0.01, 0.01, 0.99, 0, ("black_frame",)),
            FrameVisualQuality(True, 0.65, 0.5, 0.2, 0.2, 0, 0, ()),
            FrameVisualQuality(True, 0.45, 0.5, 0.2, 0.2, 0, 0, ()),
            FrameVisualQuality(True, 0.55, 0.5, 0.2, 0.2, 0, 0, ()),
        ]
    )
    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)
    monkeypatch.setattr("backend.app.frame_candidates.analyze_frame_candidate", lambda path: (path.name, next(qualities)))

    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=2)

    first_chapter = [candidate for candidate in index.candidates if candidate.chapter_index == 0]
    assert "black_frame" in first_chapter[0].risk_flags
    assert first_chapter[0].selected is False
    assert first_chapter[1].selected is True


def test_frame_candidates_reuse_existing_note_frame_at_same_time(tmp_path, monkeypatch) -> None:
    (tmp_path / "metadata.json").write_text(json.dumps({"duration_seconds": 60}), encoding="utf-8")
    existing_frame = tmp_path / "frames" / "frame_001.jpg"
    existing_frame.parent.mkdir(parents=True)
    existing_frame.write_bytes(b"already extracted")
    (tmp_path / "note.md").write_text(
        "\n".join(
            [
                "# Demo",
                "",
                "### Intro",
                "",
                "`00:00:00 - 00:01:00`",
                "",
                "![Intro](frames/frame_001.jpg)",
                "",
                "> 关键帧：`00:00:20`，Intro slide",
            ]
        ),
        encoding="utf-8-sig",
    )
    video_path = tmp_path / "source_video" / "input.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    monkeypatch.setattr(
        "backend.app.frame_candidates.extract_frame",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("matching note frame must be reused")),
    )

    index = build_frame_candidate_index(tmp_path, video_path, duration=60, candidates_per_chapter=1)

    candidate_path = tmp_path / index.candidates[0].path
    assert candidate_path.read_bytes() == b"already extracted"
    assert index.candidates[0].time == 20


def test_compatible_frame_candidate_build_reuses_saved_index(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    extracted: list[float] = []

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        extracted.append(timestamp)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    first = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=2)
    first_count = len(extracted)
    second = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=2)

    assert first_count > 0
    assert len(extracted) == first_count
    assert second == first


def test_frame_candidate_failure_leaves_no_partial_candidate_directory(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    calls = 0

    def failing_extract(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        nonlocal calls
        calls += 1
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(b"partial")
        if calls == 2:
            raise RuntimeError("candidate failed")
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", failing_extract)

    with pytest.raises(RuntimeError, match="candidate failed"):
        build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=2)

    review_dir = tmp_path / "review"
    assert not (review_dir / "frame_candidates").exists()
    assert not list(review_dir.glob(".frame_candidates.*.tmp"))


def test_pipeline_frame_candidates_batch_uncached_times(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    batch_calls: list[list[tuple[Path, float]]] = []

    def real_signature_extract(_video, _output, _timestamp, _duration, *, is_cancelled=None):
        raise AssertionError("successful batch must avoid per-frame FFmpeg")

    def fake_extract_frames(_video, requests, _duration, *, is_cancelled=None):
        batch_calls.append(requests)
        for path, timestamp in requests:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f"batch-{timestamp}".encode())
        return dict(requests)

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", real_signature_extract)
    monkeypatch.setattr("backend.app.frame_candidates.extract_frames", fake_extract_frames)

    index = build_frame_candidate_index(
        tmp_path,
        video_path,
        duration=120,
        candidates_per_chapter=2,
        is_cancelled=lambda: False,
    )

    assert len(batch_calls) == 1
    assert len(batch_calls[0]) == len(index.candidates)


def test_frame_candidate_index_persists_and_mutations_update_choices(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=2)
    write_frame_candidate_index(tmp_path, index)

    loaded = load_frame_candidate_index(tmp_path)
    assert loaded is not None
    assert len(loaded.candidates) == 4

    second_id = loaded.candidates[1].id
    selected = select_frame_candidate(tmp_path, second_id)
    selected_candidates = [candidate for candidate in selected.candidates if candidate.chapter_index == 0 and candidate.selected]
    assert [candidate.id for candidate in selected_candidates] == [loaded.candidates[0].id, second_id]

    unselected = select_frame_candidate(tmp_path, second_id)
    toggled_candidate = next(candidate for candidate in unselected.candidates if candidate.id == second_id)
    assert toggled_candidate.selected is False
    assert toggled_candidate.rejected is False

    select_frame_candidate(tmp_path, second_id)
    rejected = reject_frame_candidate(tmp_path, second_id)
    rejected_candidate = next(candidate for candidate in rejected.candidates if candidate.id == second_id)
    assert rejected_candidate.selected is False
    assert rejected_candidate.rejected is True


def test_select_frame_candidate_respects_global_frame_limit(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)
    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=2)
    write_frame_candidate_index(tmp_path, index)

    with pytest.raises(ValueError, match="frame limit"):
        select_frame_candidate(tmp_path, index.candidates[1].id, frame_limit=1)


def test_build_frame_candidate_index_includes_chapter_context(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    (tmp_path / "transcript.json").write_text(
        json.dumps(
            {
                "text": "Intro transcript Advanced transcript",
                "segments": [
                    {"start": 5, "end": 8, "text": "Intro transcript"},
                    {"start": 70, "end": 75, "text": "Advanced transcript"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=1)

    assert index.chapter_contexts[0].title == "Intro"
    assert "Intro details" in index.chapter_contexts[0].note_excerpt
    assert "Intro transcript" in index.chapter_contexts[0].subtitle_excerpt


def test_frame_candidate_includes_time_aligned_reference_text(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    (tmp_path / "transcript.json").write_text(
        json.dumps(
            {
                "segments": [
                    {"start": 5, "end": 8, "text": "chapter opening transcript"},
                    {"start": 38, "end": 42, "text": "candidate moment transcript"},
                    {"start": 70, "end": 75, "text": "next chapter transcript"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return 40.0

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    index = build_frame_candidate_index(tmp_path, video_path, duration=120, candidates_per_chapter=1)

    candidate = index.candidates[0]
    assert "candidate moment transcript" in candidate.subtitle_excerpt
    assert "chapter opening transcript" not in candidate.subtitle_excerpt
    assert "Intro slide" in candidate.note_excerpt
    assert "candidate moment transcript" in index.chapter_contexts[0].subtitle_excerpt
    assert "chapter opening transcript" not in index.chapter_contexts[0].subtitle_excerpt


def test_load_legacy_frame_candidate_index_backfills_chapter_context(tmp_path) -> None:
    write_candidate_job(tmp_path)
    (tmp_path / "transcript.json").write_text(
        json.dumps(
            {
                "segments": [
                    {"start": 5, "end": 8, "text": "Intro transcript"},
                    {"start": 70, "end": 75, "text": "Advanced transcript"},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    candidate = FrameCandidate(
        id="chapter_001_candidate_001",
        chapter_index=0,
        time=12.5,
        path="review/frame_candidates/chapter_001/candidate_001.jpg",
        reason="Opening concept slide",
        source="chapter_fallback",
        hash="010101",
        duplicate_of=None,
        similarity=0.0,
        risk_flags=[],
        selected=True,
        rejected=False,
    )
    legacy_payload = {"candidates": [candidate.model_dump(mode="json")]}
    index_path = tmp_path / "review" / "frame_candidates.json"
    index_path.parent.mkdir(parents=True)
    index_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    loaded = load_frame_candidate_index(tmp_path)

    assert loaded is not None
    assert loaded.chapter_contexts[0].title == "Intro"
    assert "Intro details" in loaded.chapter_contexts[0].note_excerpt
    assert "Intro transcript" in loaded.chapter_contexts[0].subtitle_excerpt
    assert loaded.candidates[0].anchor_time is None
    assert loaded.candidates[0].time_offset == 0
    assert loaded.candidates[0].stability_score == 0.5
    assert loaded.candidates[0].scene_sample_count == 0


def test_select_frame_candidate_rejects_missing_candidate(tmp_path) -> None:
    write_frame_candidate_index(tmp_path, FrameCandidateIndex())

    with pytest.raises(FileNotFoundError):
        select_frame_candidate(tmp_path, "missing")


def test_review_assets_prepare_generates_candidates_and_get_is_read_only(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "frame-candidates-job"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    video_path = write_candidate_job(job_dir)

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        assert _video_path == video_path
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", JobStore(outputs_root))
    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    client = TestClient(app)
    missing = client.get(f"/api/jobs/{job_id}/frame-candidates")
    response = client.post(f"/api/jobs/{job_id}/review-assets/prepare")

    assert missing.status_code == 404
    assert response.status_code == 200
    payload = response.json()["frame_candidates"]
    assert len(payload["candidates"]) > 0
    assert (job_dir / "review" / "frame_candidates.json").exists()
    loaded = client.get(f"/api/jobs/{job_id}/frame-candidates")
    assert loaded.status_code == 200
    assert loaded.json() == payload


def test_frame_candidate_select_and_reject_endpoints_persist_choice(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "frame-choice-job"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    write_candidate_job(job_dir)

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", JobStore(outputs_root))
    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    client = TestClient(app)
    first_payload = client.post(f"/api/jobs/{job_id}/review-assets/prepare").json()["frame_candidates"]
    candidate_id = first_payload["candidates"][1]["id"]

    selected = client.post(f"/api/jobs/{job_id}/frame-candidates/{candidate_id}/select")
    assert selected.status_code == 200
    assert next(candidate for candidate in selected.json()["candidates"] if candidate["id"] == candidate_id)["selected"] is True

    rejected = client.post(f"/api/jobs/{job_id}/frame-candidates/{candidate_id}/reject")
    assert rejected.status_code == 200
    candidate = next(candidate for candidate in rejected.json()["candidates"] if candidate["id"] == candidate_id)
    assert candidate["selected"] is False
    assert candidate["rejected"] is True


def test_default_frame_selection_respects_budget_and_only_uses_suitable_distinct_frames() -> None:
    from backend.app.frame_candidates import _select_default_candidates

    def candidate(frame_id, chapter, hash_value, score, flags=()):
        return FrameCandidate(
            id=frame_id, chapter_index=chapter, time=chapter * 10, path=f"{frame_id}.jpg",
            reason="Review frame", source="note_key_moment", hash=hash_value,
            quality_score=score, risk_flags=list(flags), similarity=0.0,
        )

    candidates = [
        candidate("slide-one", 0, "1111111111111111", 0.9),
        candidate("same-slide", 1, "1111111111111111", 0.85),
        candidate("transition", 2, "2222222222222222", 0.95, ("transition_frame",)),
        candidate("slide-two", 2, "3333333333333333", 0.8),
        candidate("slide-three", 3, "aaaaaaaaaaaaaaaa", 0.7),
        candidate("similar-editor-much-later", 8, "1111111111111111", 0.6),
    ]

    assert [frame.id for frame in _select_default_candidates(candidates, 2) if frame.selected] == [
        "slide-one", "slide-two",
    ]
    assert [frame.id for frame in _select_default_candidates(candidates, 6) if frame.selected] == [
        "slide-one", "slide-two", "slide-three", "similar-editor-much-later",
    ]


def test_structured_course_selects_only_candidates_close_to_visual_cues(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    course = NoteDraft(
        title="Course",
        chapters=[
            Chapter(title="Intro", start_time=0, end_time=60),
            Chapter(title="Demonstration", start_time=60, end_time=120),
        ],
        visual_anchors=[KeyMoment(time=80, reason="Demonstration result", chapter_index=1)],
    )
    monkeypatch.setattr("backend.app.frame_candidates.load_note_version_draft", lambda _path: course)

    def fake_extract(_video_path, output_path, timestamp, _duration):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(str(timestamp).encode())
        return 61 if timestamp == 80 else timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract)
    index = build_frame_candidate_index(tmp_path, video_path, duration=120)

    assert len(index.candidates) == 3
    matched = next(frame for frame in index.candidates if frame.source == "note_key_moment")
    assert matched.chapter_index == 1
    assert "anchor_mismatch" in matched.risk_flags
    assert not any(frame.selected for frame in index.candidates)


def test_structured_course_prefers_quoted_visual_result_to_generic_code(tmp_path, monkeypatch) -> None:
    video_path = write_candidate_job(tmp_path)
    write_structured_note_draft(tmp_path, NoteDraft(
        title="Course",
        chapters=[Chapter(
            title="降噪自编码器 DAE", start_time=60, end_time=120,
            quote_times=["00:00:05 - 00:00:08", "00:01:46 - 00:01:48"],
        )],
        visual_anchors=[
            KeyMoment(time=70, reason="普通代码", chapter_index=0),
            KeyMoment(time=80, reason="继续编辑", chapter_index=0),
            KeyMoment(time=90, reason="DAE 加噪实现", chapter_index=0),
        ],
    ))
    (tmp_path / "transcript.json").write_text(json.dumps({"segments": [
        {"start": 5, "end": 8, "text": "第一行是别章的结果"},
        {"start": 106, "end": 110, "text": "中间这一行是噪声，最下面是去噪结果"},
    ]}), encoding="utf-8")

    def fake_extract(_video_path, output_path, timestamp, _duration):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(str(timestamp).encode())
        return timestamp

    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract)

    index = build_frame_candidate_index(tmp_path, video_path, duration=120)

    assert [frame.time for frame in index.candidates if frame.source == "note_key_moment"] == [109.5, 90.0]
    selected = [frame for frame in index.candidates if frame.selected]
    assert [frame.reason for frame in selected] == ["实验结果对照"]
    assert "去噪结果" in selected[0].subtitle_excerpt


def test_distant_matching_slide_layout_prefers_the_stronger_candidate() -> None:
    from backend.app.frame_candidates import _select_default_candidates

    slide = FrameCandidate(
        id="intro", chapter_index=0, time=30, path="intro.jpg", reason="Overview",
        source="note_key_moment", hash="bf3f43c3ffc1c3ff", similarity=0,
        quality_score=0.65, bright_ratio=0.65, contrast=0.11,
    )
    annotated = slide.model_copy(update={
        "id": "annotated", "chapter_index": 1, "time": 600, "quality_score": 0.85,
        "duplicate_of": "intro", "risk_flags": ["duplicate_frame"],
    })
    editor = slide.model_copy(update={"id": "editor", "chapter_index": 2, "time": 900, "bright_ratio": 0.01})

    candidates = _select_default_candidates([slide, annotated, editor], 3)

    assert [frame.id for frame in candidates if frame.selected] == ["annotated", "editor"]
    assert candidates[0].duplicate_of == "annotated"
    assert "duplicate_frame" not in candidates[1].risk_flags


def test_distant_annotated_slide_within_hamming_distance_6_is_deduplicated() -> None:
    from backend.app.frame_candidates import _select_default_candidates

    # Differ in 5 bits (<= HASH_DUPLICATE_DISTANCE=6) on same bright slide layout
    clean_slide = FrameCandidate(
        id="clean", chapter_index=0, time=100, path="clean.jpg", reason="VAE Loss",
        source="note_key_moment", hash="bf3f43c3ffc1c3ff", similarity=0,
        quality_score=0.72, bright_ratio=0.72, contrast=0.14,
    )
    annotated_slide = clean_slide.model_copy(update={
        "id": "annotated", "chapter_index": 3, "time": 900, "hash": "bf3f43c3ffc1c3e0",
        "quality_score": 0.86,
    })

    candidates = _select_default_candidates([clean_slide, annotated_slide], 3)

    assert [frame.id for frame in candidates if frame.selected] == ["annotated"]
    assert candidates[0].duplicate_of == "annotated"
    assert "duplicate_frame" in candidates[0].risk_flags


def test_default_frame_selection_spreads_frames_temporally_on_long_videos() -> None:
    from backend.app.frame_candidates import _select_default_candidates

    candidates = [
        FrameCandidate(
            id="early-1", chapter_index=0, time=100, path="e1.jpg", reason="Early 1",
            source="note_key_moment", hash="1111111111111111", similarity=0.0, quality_score=0.95,
        ),
        FrameCandidate(
            id="early-2", chapter_index=1, time=150, path="e2.jpg", reason="Early 2",
            source="note_key_moment", hash="2222222222222222", similarity=0.0, quality_score=0.94,
        ),
        FrameCandidate(
            id="mid-1", chapter_index=2, time=1200, path="m1.jpg", reason="Mid 1",
            source="note_key_moment", hash="3333333333333333", similarity=0.0, quality_score=0.88,
        ),
        FrameCandidate(
            id="late-1", chapter_index=3, time=2400, path="l1.jpg", reason="Late 1",
            source="note_key_moment", hash="4444444444444444", similarity=0.0, quality_score=0.85,
        ),
    ]

    selected = [frame.id for frame in _select_default_candidates(candidates, 3) if frame.selected]

    assert selected == ["early-1", "mid-1", "late-1"]


def test_capture_custom_frame_candidate_endpoint_adds_and_selects_frame(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "job-custom-frame"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    write_candidate_job(job_dir)
    (job_dir / "metadata.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "status": "succeeded",
                "duration_seconds": 120.0,
                "config": {
                    "transcription_mode": "local_faster_whisper",
                    "original_filename": "input.mp4",
                    "frame_limit": 2,
                },
            }
        ),
        encoding="utf-8",
    )

    def fake_extract_frame(_video_path: Path, output_path: Path, timestamp: float, _duration: float | None) -> float:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(f"jpg-{timestamp}".encode())
        return timestamp

    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", JobStore(outputs_root))
    monkeypatch.setattr("backend.app.frame_candidates.extract_frame", fake_extract_frame)

    client = TestClient(app)
    client.post(f"/api/jobs/{job_id}/review-assets/prepare")

    response = client.post(
        f"/api/jobs/{job_id}/frame-candidates/capture",
        json={"chapter_index": 0, "timestamp": 27.5, "reason": "手动微调截图"},
    )

    assert response.status_code == 200
    payload = response.json()
    custom = [candidate for candidate in payload["candidates"] if "_custom_" in candidate["id"]]
    assert len(custom) == 1
    assert custom[0]["time"] == 27.5
    assert custom[0]["chapter_index"] == 0
    assert custom[0]["reason"] == "手动微调截图"


def test_cross_view_slide_deduplication_matches_editor_crop_to_fullscreen_slide() -> None:
    from backend.app.frame_candidates import _select_default_candidates

    edit_view = FrameCandidate(
        id="vae-edit", chapter_index=8, time=5018, path="edit.jpg", reason="VAE Edit",
        source="note_key_moment", hash="3f3f63c37fc1c100", similarity=0.0,
        quality_score=0.658, bright_ratio=0.652, contrast=0.111,
    )
    fullscreen = FrameCandidate(
        id="vae-full", chapter_index=15, time=8510, path="full.jpg", reason="VAE Full",
        source="note_key_moment", hash="3f85d783ffc5813f", similarity=0.0,
        quality_score=0.710, bright_ratio=0.760, contrast=0.121,
    )
    kl_formula = FrameCandidate(
        id="kl-slide", chapter_index=13, time=7371, path="kl.jpg", reason="KL Formula",
        source="note_key_moment", hash="27e7efbfef81c742", similarity=0.0,
        quality_score=0.680, bright_ratio=0.855, contrast=0.076,
    )
    crop_hashes = {
        "vae-edit": ("3f85d783ffc5813e",),  # 1-bit distance from vae-full's full-frame hash
        "vae-full": ("efff1313ffff0101",),
        "kl-slide": ("07ffef3fc701018f",),
    }

    result = _select_default_candidates([edit_view, kl_formula, fullscreen], 2, crop_hashes=crop_hashes)
    selected = [frame.id for frame in result if frame.selected]

    assert selected == ["kl-slide", "vae-full"]
    edit_after = next(frame for frame in result if frame.id == "vae-edit")
    assert edit_after.duplicate_of == "vae-full"
    assert "duplicate_frame" in edit_after.risk_flags


