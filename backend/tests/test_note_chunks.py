from threading import Barrier

import pytest

from backend.app import llm, note_chunks
from backend.app.models import Chapter, JobConfig, NoteDraft, NoteLanguage, TranscriptSegment, TranscriptionMode
from backend.app.task_debug_log import TaskDebugLog


def note_config(language=NoteLanguage.en) -> JobConfig:
    return JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="test-key",
        note_language=language,
        original_filename="lesson.mp4",
    )


def test_split_retry_persists_every_leaf_with_its_transcript_range(tmp_path, monkeypatch) -> None:
    def fake_call(_config, _messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context in {"note-chunk-1-of-2", "note-chunk-1-of-2-left", "note-chunk-1-of-2-left-left"}:
            raise llm.LLMError("content_policy_violation")
        return NoteDraft(title=context, summary="Generated successfully")

    monkeypatch.setattr(llm, "call_note_model", fake_call)
    monkeypatch.setattr(llm, "MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY", 3)
    segments = [TranscriptSegment(start=i, end=i + 1, text=f"line {i}") for i in range(12)]
    segments.append(TranscriptSegment(start=100, end=101, text="later original chunk"))

    _, results = llm.generate_chunked_note_draft_with_chunks(
        note_config(), 101, segments, "system", debug_log=TaskDebugLog(tmp_path)
    )
    index = note_chunks.save_note_chunks(tmp_path, segments, results)

    assert [segment for result in results for segment in result.segments] == segments
    assert [(meta.segment_start, meta.segment_end) for meta in index.chunks] == [(0, 2), (3, 5), (6, 11), (12, 12)]
    assert [(meta.start_time, meta.end_time) for meta in index.chunks] == [(0, 3), (3, 6), (6, 12), (100, 101)]
    assert [meta.status for meta in index.chunks] == ["skipped", "succeeded", "succeeded", "succeeded"]
    assert [meta.total for meta in index.chunks] == [4, 4, 4, 4]
    assert [draft.title for draft in note_chunks.load_all_chunk_drafts(tmp_path, index)] == [
        "Transcript chunk 1 of 2", "note-chunk-1-of-2-left-right", "note-chunk-1-of-2-right", "note-chunk-2-of-2"
    ]


@pytest.mark.parametrize("language", [NoteLanguage.zh, NoteLanguage.en])
def test_skipped_status_does_not_depend_on_fallback_language(tmp_path, monkeypatch, language) -> None:
    def rejected_call(*_args, **_kwargs):
        raise llm.LLMError("content_policy_violation")

    monkeypatch.setattr(llm, "call_note_model", rejected_call)
    segments = [TranscriptSegment(start=0, end=1, text="字幕内容")]
    _, results = llm.generate_chunked_note_draft_with_chunks(note_config(language), 1, segments, "system")
    note_chunks.save_note_chunks(tmp_path, segments, results)

    assert note_chunks.load_note_chunk_index(tmp_path).chunks[0].status == "skipped"


def test_successful_summary_cannot_mark_a_chunk_skipped(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(llm, "call_note_model", lambda *_args, **_kwargs: llm.parse_note_draft(
        '{"title":"Lesson","summary":"An optional exercise was skipped during the lecture.","status":"skipped"}'
    ))
    segments = [TranscriptSegment(start=0, end=1, text="An optional exercise was skipped during the lecture.")]
    _, results = llm.generate_chunked_note_draft_with_chunks(note_config(), 1, segments, "system")
    note_chunks.save_note_chunks(tmp_path, segments, results)

    assert note_chunks.load_note_chunk_index(tmp_path).chunks[0].status == "succeeded"
    assert "status" not in note_chunks.load_chunk_draft(tmp_path, "chunk_001").model_dump()


def test_regeneration_uses_persisted_split_boundaries(tmp_path, monkeypatch) -> None:
    segments = [TranscriptSegment(start=i, end=i + 1, text=f"line {i}") for i in range(9)]
    note_chunks.save_note_chunks(
        tmp_path, segments, [
            llm.NoteChunkResult(segments[:3], NoteDraft(title="First")),
            llm.NoteChunkResult(segments[3:6], NoteDraft(title="Second")),
            llm.NoteChunkResult(segments[6:], NoteDraft(title="Third")),
        ],
    )

    def fake_call(_config, messages, **_kwargs):
        prompt = messages[-1]["content"]
        transcript = prompt.split("Transcript with timestamps:\n", 1)[1].split("Return only valid JSON", 1)[0]
        return NoteDraft(title="Updated", summary=transcript)

    monkeypatch.setattr(note_chunks, "call_note_model", fake_call)
    # Keep the reducer signature while avoiding any external AI request.
    monkeypatch.setattr(note_chunks, "reduce_note_drafts", lambda config, _duration, drafts, _system: llm.merge_partial_note_drafts(config, drafts))
    note_chunks.regenerate_chunk_and_reduce(tmp_path, note_config(), 9, segments, "chunk_002", "system")

    updated = note_chunks.load_chunk_draft(tmp_path, "chunk_002")
    assert "line 3" in updated.summary and "line 5" in updated.summary
    assert "line 2" not in updated.summary and "line 6" not in updated.summary
    index = note_chunks.load_note_chunk_index(tmp_path)
    assert [(meta.segment_start, meta.segment_end) for meta in index.chunks] == [(0, 2), (3, 5), (6, 8)]


def test_regeneration_rejects_truncated_transcript_before_changing_saved_chunks(tmp_path, monkeypatch) -> None:
    segments = [TranscriptSegment(start=i, end=i + 1, text=f"line {i}") for i in range(3)]
    note_chunks.save_note_chunks(tmp_path, segments, [llm.NoteChunkResult(segments, NoteDraft(title="Original"))])
    monkeypatch.setattr(note_chunks, "call_note_model", lambda *_args, **_kwargs: NoteDraft(title="Wrong range"))
    monkeypatch.setattr(note_chunks, "reduce_note_drafts", lambda config, _duration, drafts, _system: llm.merge_partial_note_drafts(config, drafts))
    draft_path = note_chunks.chunks_dir(tmp_path) / "chunk_001.json"
    original_draft = draft_path.read_bytes()
    original_index = note_chunks.chunk_index_path(tmp_path).read_bytes()

    with pytest.raises(ValueError, match="boundaries"):
        note_chunks.regenerate_chunk_and_reduce(tmp_path, note_config(), 3, segments[:1], "chunk_001", "system")

    assert draft_path.read_bytes() == original_draft
    assert note_chunks.chunk_index_path(tmp_path).read_bytes() == original_index


def test_regeneration_preserves_saved_chunk_on_provider_failure(tmp_path, monkeypatch) -> None:
    segments = [TranscriptSegment(start=0, end=1, text="Original explanation")]
    note_chunks.save_note_chunks(tmp_path, segments, [
        llm.NoteChunkResult(segments, NoteDraft(title="Original")),
    ])

    def unavailable(*_args, **_kwargs):
        raise llm.LLMRequestError("provider unavailable")

    monkeypatch.setattr(note_chunks, "call_note_model", unavailable)
    with pytest.raises(llm.LLMRequestError, match="provider unavailable"):
        note_chunks.regenerate_chunk_and_reduce(tmp_path, note_config(), 1, segments, "chunk_001", "system")

    assert note_chunks.load_chunk_draft(tmp_path, "chunk_001").title == "Original"
    assert note_chunks.load_note_chunk_index(tmp_path).chunks[0].status == "succeeded"


def test_parallel_chunks_keep_transcript_order_and_recover_omitted_chapters(tmp_path, monkeypatch) -> None:
    parallel = Barrier(3, timeout=5)
    segments = [TranscriptSegment(start=i * 60, end=i * 60 + 1, text=f"Point {i}") for i in range(4)]

    def fake_call(_config, messages, **kwargs):
        context = kwargs["debug_context"]
        if context == "note-reduce":
            return NoteDraft(title="Synthesis", chapters=[Chapter(title="First only", start_time=0, end_time=1)])
        index = int(context.split("-")[2]) - 1
        segment = segments[index]
        if index:
            assert "Adjacent context for continuity" in messages[-1]["content"]
            parallel.wait()
        return NoteDraft(title=f"Part {index}", chapters=[
            Chapter(title=f"Chapter {index}", start_time=segment.start, end_time=segment.end),
        ])

    monkeypatch.setattr(llm, "call_note_model", fake_call)
    draft, leaves = llm.generate_chunked_note_draft_with_chunks(
        note_config(), 181, segments, "system", debug_log=TaskDebugLog(tmp_path)
    )

    assert [leaf.segments[0] for leaf in leaves] == segments
    assert [chapter.title for chapter in draft.chapters] == [f"Chapter {index}" for index in range(4)]
