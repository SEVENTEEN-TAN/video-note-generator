from __future__ import annotations

import hashlib
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient

from backend.app import main, note_regeneration, processor, review_finalization
from backend.app.frame_candidates import write_frame_candidate_index
from backend.app.job_store import JobStore
from backend.app.main import app
from backend.app.models import (
    Chapter,
    FrameCandidate,
    FrameCandidateIndex,
    JobStatus,
    KeyMoment,
    NoteDraft,
    NoteStyle,
    NoteVersion,
    NoteVersionIndex,
)
from backend.app.note_chunks import NoteChunkIndex, NoteChunkMeta, chunk_index_path, chunks_dir
from backend.app.note_versions import write_note_version_index
from backend.app.processor import create_zip
from backend.app.review_finalization import (
    FINALIZATION_MANIFEST_PATH,
    NOTE_REVIEW_PENDING_MARKER,
    complete_review_finalization,
    finalize_reviewed_note,
    mark_note_review_pending,
)
from backend.app.review_drafts import build_review_draft, load_review_draft, update_review_draft_paragraph
from backend.app.review_quality import build_quality_report


def seed_review_job(job_dir: Path) -> None:
    (job_dir / "note.md").write_text(
        "\n".join(
            [
                "# Demo",
                "",
                "### Intro",
                "",
                "`00:00:00 - 00:01:00`",
                "",
                "![old](frames/frame_001.jpg)",
                "",
                "> 关键帧：`00:00:10`：old",
                "",
                "Intro detail.",
                "",
                "### Advanced",
                "",
                "`00:01:00 - 00:02:00`",
                "",
                "Advanced detail.",
            ]
        ),
        encoding="utf-8-sig",
    )
    (job_dir / "frames").mkdir()
    (job_dir / "frames" / "frame_001.jpg").write_bytes(b"old")
    (job_dir / "review" / "frame_candidates" / "chapter_001").mkdir(parents=True)
    (job_dir / "review" / "frame_candidates" / "chapter_001" / "candidate_001.jpg").write_bytes(b"new-one")
    (job_dir / "review" / "frame_candidates" / "chapter_002").mkdir(parents=True)
    (job_dir / "review" / "frame_candidates" / "chapter_002" / "candidate_001.jpg").write_bytes(b"new-two")
    write_frame_candidate_index(
        job_dir,
        FrameCandidateIndex(
            candidates=[
                FrameCandidate(
                    id="chapter_001_candidate_001",
                    chapter_index=0,
                    time=15,
                    path="review/frame_candidates/chapter_001/candidate_001.jpg",
                    reason="Selected intro frame",
                    source="chapter_fallback",
                    hash="a",
                    similarity=0,
                    selected=True,
                ),
                FrameCandidate(
                    id="chapter_002_candidate_001",
                    chapter_index=1,
                    time=75,
                    path="review/frame_candidates/chapter_002/candidate_001.jpg",
                    reason="Selected advanced frame",
                    source="chapter_fallback",
                    hash="b",
                    similarity=0,
                    selected=True,
                ),
            ]
        ),
    )


def test_finalize_reviewed_note_applies_selected_frames_and_completes_after_publication(tmp_path) -> None:
    seed_review_job(tmp_path)
    mark_note_review_pending(tmp_path)

    finalize_reviewed_note(tmp_path)

    assert (tmp_path / NOTE_REVIEW_PENDING_MARKER).exists()
    assert (tmp_path / FINALIZATION_MANIFEST_PATH).exists()
    assert (tmp_path / "frames" / "frame_001.jpg").read_bytes() == b"new-one"
    assert (tmp_path / "frames" / "frame_002.jpg").read_bytes() == b"new-two"
    note_text = (tmp_path / "note.md").read_text(encoding="utf-8-sig")
    assert "![Selected intro frame](frames/frame_001.jpg)" in note_text
    assert "![Selected advanced frame](frames/frame_002.jpg)" in note_text
    assert "![old](frames/frame_001.jpg)" not in note_text

    complete_review_finalization(tmp_path)

    assert not (tmp_path / NOTE_REVIEW_PENDING_MARKER).exists()
    assert not (tmp_path / "review" / "finalization_staging").exists()


def test_finalize_reviewed_note_uses_human_review_draft_body(tmp_path) -> None:
    seed_review_job(tmp_path)
    (tmp_path / "transcript.json").write_text(
        '{"text":"MCP supports 3 tools.","segments":[{"start":0,"end":60,"text":"MCP supports 3 tools."}]}',
        encoding="utf-8",
    )
    draft = build_review_draft(tmp_path)
    update_review_draft_paragraph(
        tmp_path,
        draft.paragraphs[0].id,
        body="Human approved intro with 9 tools and GPT-9.",
        selected_frame_ids=["chapter_001_candidate_001"],
        status="approved",
    )
    mark_note_review_pending(tmp_path)

    finalize_reviewed_note(tmp_path)
    complete_review_finalization(tmp_path)

    note_text = (tmp_path / "note.md").read_text(encoding="utf-8-sig")
    assert "Human approved intro with 9 tools and GPT-9." in note_text
    assert "Intro detail." not in note_text
    assert "![Selected intro frame](frames/frame_001.jpg)" in note_text
    finalized_draft = load_review_draft(tmp_path)
    assert finalized_draft is not None
    assert finalized_draft.finalized_note_sha256 == hashlib.sha256(note_text.encode("utf-8")).hexdigest()
    report = build_quality_report(tmp_path)
    assert any(
        issue.type == "unsupported_numeric_evidence" and "9" in issue.message
        for issue in report.issues
    )
    assert any(
        issue.type == "unsupported_technical_identifier" and "GPT-9" in issue.message
        for issue in report.issues
    )


def test_finalize_reviewed_note_preserves_global_sections_after_edited_chapters(tmp_path) -> None:
    seed_review_job(tmp_path)
    (tmp_path / "transcript.json").write_text(
        '{"segments":[{"start":0,"end":60,"text":"Intro detail."},'
        '{"start":60,"end":120,"text":"Advanced detail."}]}',
        encoding="utf-8",
    )
    global_sections = (
        "\n\n## Key takeaways\n\nKeep the central result.\n\n"
        "## Action items\n\n- [ ] Review the example.\n\n"
        "## Appendix\n\n[Source subtitles](subtitles.md)\n"
    )
    note_path = tmp_path / "note.md"
    note_path.write_text(note_path.read_text(encoding="utf-8-sig") + global_sections, encoding="utf-8-sig")
    draft = build_review_draft(tmp_path)
    update_review_draft_paragraph(
        tmp_path,
        draft.paragraphs[-1].id,
        body="Human approved advanced detail.",
        selected_frame_ids=["chapter_002_candidate_001"],
        status="approved",
    )
    mark_note_review_pending(tmp_path)

    finalize_reviewed_note(tmp_path)
    complete_review_finalization(tmp_path)

    final_note = note_path.read_text(encoding="utf-8-sig")
    assert "Human approved advanced detail." in final_note
    assert "Advanced detail." not in final_note
    assert global_sections.strip() in final_note


def test_finalize_reviewed_note_resumes_after_note_commit_is_interrupted(tmp_path, monkeypatch) -> None:
    seed_review_job(tmp_path)
    mark_note_review_pending(tmp_path)
    original_sync = review_finalization._sync_active_note_version
    calls = 0

    def fail_once(job_dir, final_note):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("simulated interruption")
        return original_sync(job_dir, final_note)

    monkeypatch.setattr(review_finalization, "_sync_active_note_version", fail_once)

    with pytest.raises(RuntimeError, match="simulated interruption"):
        finalize_reviewed_note(tmp_path)

    assert (tmp_path / NOTE_REVIEW_PENDING_MARKER).exists()
    manifest = (tmp_path / FINALIZATION_MANIFEST_PATH).read_text(encoding="utf-8")
    assert '"status": "prepared"' in manifest
    assert "![Selected intro frame](frames/frame_001.jpg)" in (tmp_path / "note.md").read_text(encoding="utf-8-sig")

    finalize_reviewed_note(tmp_path)
    complete_review_finalization(tmp_path)

    assert calls == 2
    assert not (tmp_path / NOTE_REVIEW_PENDING_MARKER).exists()
    assert (tmp_path / "frames" / "frame_001.jpg").read_bytes() == b"new-one"


def test_new_review_preparation_discards_stale_finalization_transaction(tmp_path) -> None:
    seed_review_job(tmp_path)
    mark_note_review_pending(tmp_path)
    finalize_reviewed_note(tmp_path)

    assert (tmp_path / FINALIZATION_MANIFEST_PATH).exists()
    assert (tmp_path / "review" / "finalization_staging").exists()

    mark_note_review_pending(tmp_path)

    assert not (tmp_path / FINALIZATION_MANIFEST_PATH).exists()
    assert not (tmp_path / "review" / "finalization_staging").exists()
    assert (tmp_path / NOTE_REVIEW_PENDING_MARKER).exists()


def test_finalize_reviewed_note_requires_pending_marker(tmp_path) -> None:
    seed_review_job(tmp_path)

    with pytest.raises(PermissionError):
        finalize_reviewed_note(tmp_path)


def test_finalize_reviewed_note_rejects_review_draft_after_source_changes(tmp_path) -> None:
    seed_review_job(tmp_path)
    build_review_draft(tmp_path)
    (tmp_path / "note.md").write_text("# Changed after review began", encoding="utf-8")
    mark_note_review_pending(tmp_path)

    with pytest.raises(ValueError, match="changed after the review draft was created"):
        finalize_reviewed_note(tmp_path)


def test_finalize_reviewed_note_rejects_review_draft_after_transcript_changes(tmp_path) -> None:
    seed_review_job(tmp_path)
    (tmp_path / "transcript.json").write_text(
        '{"text":"MCP supports 3 tools.","segments":[{"start":0,"end":120,"text":"MCP supports 3 tools."}]}',
        encoding="utf-8",
    )
    build_review_draft(tmp_path)
    (tmp_path / "transcript.corrected.json").write_text(
        '{"text":"MCP supports 4 tools.","segments":[{"start":0,"end":120,"text":"MCP supports 4 tools."}]}',
        encoding="utf-8",
    )
    mark_note_review_pending(tmp_path)

    with pytest.raises(ValueError, match="transcript changed"):
        finalize_reviewed_note(tmp_path)

    assert (tmp_path / NOTE_REVIEW_PENDING_MARKER).exists()
    assert (tmp_path / "frames" / "frame_001.jpg").read_bytes() == b"old"


def test_create_zip_includes_review_reports(tmp_path) -> None:
    (tmp_path / "note.md").write_text("# Demo", encoding="utf-8")
    (tmp_path / "review").mkdir()
    (tmp_path / "review" / "quality_report.json").write_text("{}", encoding="utf-8")
    (tmp_path / "review" / "quality_report.md").write_text("# Quality Report", encoding="utf-8")
    (tmp_path / "review" / "frame_candidates.json").write_text('{"candidates":[]}', encoding="utf-8")
    (tmp_path / "review" / "review_draft.json").write_text('{"paragraphs":[]}', encoding="utf-8")

    zip_path = create_zip(tmp_path)

    with ZipFile(zip_path) as archive:
        names = set(archive.namelist())

    assert "review/quality_report.json" in names
    assert "review/quality_report.md" in names
    assert "review/frame_candidates.json" in names
    assert "review/review_draft.json" in names


def test_finalize_endpoint_writes_zip_and_returns_succeeded_state(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "finalize-job"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    seed_review_job(job_dir)
    (job_dir / "transcript.json").write_text(
        '{"text":"hello","segments":[{"start":0,"end":1,"text":"hello"}]}',
        encoding="utf-8",
    )
    mark_note_review_pending(job_dir)
    store = JobStore(outputs_root)
    store.create(job_id)
    store.update(job_id, status=main.JobStatus.awaiting_note_review, step="等待复核笔记", progress=92)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", store)

    response = TestClient(app).post(f"/api/jobs/{job_id}/finalize")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "succeeded"
    assert (job_dir / "download.zip").exists()
    assert (job_dir / "review" / "quality_report.json").exists()
    assert not (job_dir / NOTE_REVIEW_PENDING_MARKER).exists()


def test_finalize_endpoint_can_retry_after_zip_publication_fails(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "retry-finalize-job"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    seed_review_job(job_dir)
    (job_dir / "transcript.json").write_text(
        '{"text":"hello","segments":[{"start":0,"end":1,"text":"hello"}]}',
        encoding="utf-8",
    )
    mark_note_review_pending(job_dir)
    store = JobStore(outputs_root)
    store.create(job_id)
    store.update(job_id, status=main.JobStatus.awaiting_note_review, step="等待复核笔记", progress=92)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", store)
    real_create_zip = main.create_zip
    attempts = 0

    def fail_once(job_dir):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("simulated zip failure")
        return real_create_zip(job_dir)

    monkeypatch.setattr(main, "create_zip", fail_once)

    first = TestClient(app, raise_server_exceptions=False).post(f"/api/jobs/{job_id}/finalize")

    assert first.status_code == 500
    assert (job_dir / NOTE_REVIEW_PENDING_MARKER).exists()
    assert (job_dir / FINALIZATION_MANIFEST_PATH).exists()

    edit = TestClient(app).patch(
        f"/api/jobs/{job_id}/review-draft/paragraphs/paragraph_001",
        json={"body": "New text while finalization is pending"},
    )
    assert edit.status_code == 409

    second = TestClient(app).post(f"/api/jobs/{job_id}/finalize")

    assert second.status_code == 200
    assert second.json()["status"] == "succeeded"
    assert attempts == 2
    assert not (job_dir / NOTE_REVIEW_PENDING_MARKER).exists()
    assert (job_dir / "download.zip").exists()


def test_finalize_endpoint_rejects_job_without_pending_review(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "not-pending-finalize"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    seed_review_job(job_dir)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", JobStore(outputs_root))

    response = TestClient(app).post(f"/api/jobs/{job_id}/finalize")

    assert response.status_code == 409


def test_finalize_endpoint_rejects_a_version_that_is_not_active(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "wrong-version-finalize"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    versions = [
        NoteVersion(
            id=version_id,
            label=version_id,
            note_style=NoteStyle.detailed,
            note_language="zh",
            note_model="test",
            note_base_url="https://example.test/v1",
            frame_limit=1,
            note_path=f"note_versions/{version_id}/note.md",
            frame_dir=f"note_versions/{version_id}/frames",
        )
        for version_id in ("note_001", "note_002")
    ]
    write_note_version_index(
        job_dir,
        NoteVersionIndex(
            active_version_id="note_001",
            selected_version_ids=[version.id for version in versions],
            versions=versions,
        ),
    )
    mark_note_review_pending(job_dir)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", JobStore(outputs_root))

    response = TestClient(app).post(f"/api/jobs/{job_id}/finalize?version_id=note_002")

    assert response.status_code == 409
    assert "no longer active" in response.json()["detail"]
    assert (job_dir / NOTE_REVIEW_PENDING_MARKER).exists()


def seed_note_chunk_index(job_dir: Path) -> None:
    chunks_dir(job_dir).mkdir(parents=True, exist_ok=True)
    index = NoteChunkIndex(
        total_segments=1,
        chunks=[
            NoteChunkMeta(
                id="chunk_001",
                index=1,
                total=1,
                label="Chunk 1/1",
                start_time=0,
                end_time=1,
                segment_start=0,
                segment_end=0,
                status="succeeded",
                title="Old chunk",
            )
        ],
    )
    chunk_index_path(job_dir).write_text(index.model_dump_json(), encoding="utf-8")
    (chunks_dir(job_dir) / "chunk_001.json").write_text(
        NoteDraft(title="Old", summary="old").model_dump_json(),
        encoding="utf-8",
    )


def test_regenerate_note_chunk_returns_to_note_review(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "chunk-review-job"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "source_video").mkdir()
    (job_dir / "source_video" / "input.mp4").write_bytes(b"video")
    (job_dir / "metadata.json").write_text(
        '{"original_filename":"input.mp4","duration_seconds":10}',
        encoding="utf-8",
    )
    (job_dir / "transcript.json").write_text(
        '{"text":"hello","segments":[{"start":0,"end":1,"text":"hello"}]}',
        encoding="utf-8",
    )
    (job_dir / "note.md").write_text("# Old", encoding="utf-8-sig")
    (job_dir / "download.zip").write_bytes(b"stale zip")
    mark_note_review_pending(job_dir)
    seed_note_chunk_index(job_dir)

    def fake_regenerate_chunk_and_reduce(*_args, **_kwargs) -> NoteDraft:
        return NoteDraft(
            title="Regenerated chunk",
            summary="summary",
            chapters=[Chapter(title="Opening", start_time=0, end_time=1, detail="New detail")],
            key_moments=[KeyMoment(time=0.5, reason="New frame", chapter_index=0)],
        )

    def fake_create_note_version_from_draft(
        *, job_dir, video_path, draft, duration, config, version_id=None, is_cancelled=None
    ):
        (job_dir / "note.md").write_text(
            "# Regenerated chunk\n\n### Opening\n\n`00:00:00 - 00:00:01`\n\nNew detail\n",
            encoding="utf-8-sig",
        )
        frames_dir = job_dir / "frames"
        frames_dir.mkdir(exist_ok=True)
        (frames_dir / "frame_001.jpg").write_bytes(b"jpg")

    def fake_build_frame_candidate_index(*_args, **_kwargs):
        return FrameCandidateIndex(candidates=[])

    store = JobStore(outputs_root)
    store.create(job_id)
    store.update(job_id, status=JobStatus.awaiting_note_review, step="等待复核笔记", progress=92)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(note_regeneration, "regenerate_chunk_and_reduce", fake_regenerate_chunk_and_reduce)
    monkeypatch.setattr(note_regeneration, "create_note_version_from_draft", fake_create_note_version_from_draft)
    monkeypatch.setattr(processor, "build_frame_candidate_index", fake_build_frame_candidate_index)

    response = TestClient(app).post(
        f"/api/jobs/{job_id}/note-chunks/chunk_001/regenerate",
        data={
            "note_api_key": "key",
            "note_base_url": "https://api.openai.com/v1",
            "note_model": "gpt-5.5",
            "note_language": "zh",
            "note_style": "detailed",
            "frame_limit": "1",
        },
    )

    assert response.status_code == 200
    state = store.get(job_id)
    assert state is not None
    assert state.status == JobStatus.awaiting_note_review
    assert (job_dir / ".note-review.pending").exists()
    assert (job_dir / "review" / "quality_report.json").exists()
    assert (job_dir / "review" / "frame_candidates.json").exists()
    assert not (job_dir / "download.zip").exists()


def test_regenerate_note_chunk_rejects_unconfirmed_subtitles(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "chunk-unconfirmed-job"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    (job_dir / "subtitles.pending").write_text("1", encoding="utf-8")

    store = JobStore(outputs_root)
    store.create(job_id)
    store.update(job_id, status=JobStatus.awaiting_subtitle_confirmation, step="等待确认字幕", progress=40)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", store)

    response = TestClient(app, raise_server_exceptions=False).post(
        f"/api/jobs/{job_id}/note-chunks/chunk_001/regenerate",
        data={
            "note_api_key": "key",
            "note_base_url": "https://api.openai.com/v1",
            "note_model": "gpt-5.5",
            "note_language": "zh",
            "note_style": "detailed",
            "frame_limit": "1",
        },
    )

    assert response.status_code == 409
    assert "must be confirmed" in response.json()["detail"]


def test_review_can_deliver_text_only_and_rejects_invalid_frame_assignments(tmp_path) -> None:
    seed_review_job(tmp_path)
    (tmp_path / "metadata.json").write_text('{"frame_limit":1}', encoding="utf-8")
    (tmp_path / "transcript.json").write_text(
        '{"segments":[{"start":12,"end":15,"text":"Introduction"},'
        '{"start":72,"end":75,"text":"Further reading"}]}',
        encoding="utf-8",
    )
    draft = build_review_draft(tmp_path)
    first, second = draft.paragraphs
    with pytest.raises(ValueError):
        update_review_draft_paragraph(
            tmp_path, first.id, body=first.body, status="edited",
            selected_frame_ids=second.selected_frame_ids,
        )
    mark_note_review_pending(tmp_path)
    with pytest.raises(ValueError):
        finalize_reviewed_note(tmp_path)

    for paragraph in draft.paragraphs:
        update_review_draft_paragraph(
            tmp_path, paragraph.id, body=paragraph.body, status="approved", selected_frame_ids=[],
        )
    finalize_reviewed_note(tmp_path)
    complete_review_finalization(tmp_path)
    with ZipFile(create_zip(tmp_path)) as archive:
        assert not any(name.startswith("frames/") for name in archive.namelist())
        assert b"Intro detail." in archive.read("note.md")
        assert b"Advanced detail." in archive.read("note.md")



def test_review_api_replaces_other_chapter_frame_in_one_revision(tmp_path, monkeypatch) -> None:
    job_id = "swap-frames"
    job_dir = tmp_path / job_id
    job_dir.mkdir()
    seed_review_job(job_dir)
    (job_dir / "metadata.json").write_text('{"frame_limit":1}', encoding="utf-8")
    initial = build_review_draft(job_dir)
    outgoing, incoming = initial.paragraphs
    new_id = incoming.selected_frame_ids[0]
    old_id = outgoing.selected_frame_ids[0]
    update_review_draft_paragraph(
        job_dir, incoming.id, body=incoming.body, status="edited", selected_frame_ids=[],
    )
    store = JobStore(tmp_path)
    store.create(job_id)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", tmp_path)
    monkeypatch.setattr(main, "store", store)
    client = TestClient(app)
    endpoint = f"/api/jobs/{job_id}/review-draft/paragraphs/{incoming.id}"
    state = store.get(job_id)
    params = {"expected_artifact_revision": state.artifact_revision, "expected_state_revision": state.state_revision}
    payload = {"body": incoming.body, "selected_frame_ids": [new_id], "status": "edited"}

    rejected = client.patch(endpoint, params=params, json={**payload, "replace_frame_id": "stale"})
    assert rejected.status_code == 400
    assert [p.selected_frame_ids for p in load_review_draft(job_dir).paragraphs] == [[old_id], []]

    swapped = client.patch(endpoint, params=params, json={**payload, "replace_frame_id": old_id})
    assert swapped.status_code == 200
    assert [p["selected_frame_ids"] for p in swapped.json()["paragraphs"]] == [[], [new_id]]
    assert [p.body for p in load_review_draft(job_dir).paragraphs] == [outgoing.body, incoming.body]
    assert client.patch(endpoint, params=params, json=payload).status_code == 409


def test_post_finalization_edit_automatically_reopens_review_and_allows_refinalize(tmp_path, monkeypatch) -> None:
    outputs_root = tmp_path / "outputs"
    job_id = "refinalize-job"
    job_dir = outputs_root / job_id
    job_dir.mkdir(parents=True)
    seed_review_job(job_dir)
    (job_dir / "transcript.json").write_text(
        '{"text":"Intro detail. Advanced detail.","segments":['
        '{"start":0,"end":60,"text":"Intro detail."},'
        '{"start":60,"end":120,"text":"Advanced detail."}]}',
        encoding="utf-8",
    )
    build_review_draft(job_dir)
    mark_note_review_pending(job_dir)
    store = JobStore(outputs_root)
    store.create(job_id)
    store.update(job_id, status=main.JobStatus.awaiting_note_review, step="等待复核笔记", progress=92)
    monkeypatch.setattr(main, "OUTPUTS_ROOT", outputs_root)
    monkeypatch.setattr(main, "store", store)
    client = TestClient(app)

    # First finalization succeeds
    first_fin = client.post(f"/api/jobs/{job_id}/finalize")
    assert first_fin.status_code == 200
    assert first_fin.json()["status"] == "succeeded"
    assert not (job_dir / NOTE_REVIEW_PENDING_MARKER).exists()

    # Post-finalization paragraph/frame edit reopens awaiting_note_review cleanly
    draft = load_review_draft(job_dir)
    assert draft is not None
    state = client.get(f"/api/jobs/{job_id}").json()
    patched = client.patch(
        f"/api/jobs/{job_id}/review-draft/paragraphs/{draft.paragraphs[0].id}",
        params={
            "expected_state_revision": state["state_revision"],
            "expected_artifact_revision": state["artifact_revision"],
        },
        json={
            "body": "Refined intro detail after finalization.",
            "selected_frame_ids": [],
            "status": "approved",
        },
    )
    assert patched.status_code == 200
    assert (job_dir / NOTE_REVIEW_PENDING_MARKER).exists()
    reopened_state = client.get(f"/api/jobs/{job_id}").json()
    assert reopened_state["status"] == "awaiting_note_review"

    # Second finalization succeeds and updates note.md + frames + download.zip
    second_fin = client.post(
        f"/api/jobs/{job_id}/finalize",
        params={
            "expected_state_revision": reopened_state["state_revision"],
            "expected_artifact_revision": reopened_state["artifact_revision"],
        },
    )
    assert second_fin.status_code == 200
    assert second_fin.json()["status"] == "succeeded"
    assert not (job_dir / NOTE_REVIEW_PENDING_MARKER).exists()
    final_note = (job_dir / "note.md").read_text(encoding="utf-8-sig")
    assert "Refined intro detail after finalization." in final_note
    assert "![Selected intro frame]" not in final_note
    assert "![Selected advanced frame](frames/frame_001.jpg)" in final_note
    with ZipFile(job_dir / "download.zip") as archive:
        assert "Refined intro detail after finalization." in archive.read("note.md").decode("utf-8-sig")

