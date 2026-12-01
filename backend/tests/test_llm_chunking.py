from backend.app import llm
import pytest

from backend.app.llm import (
    build_chunk_prompt,
    build_reduce_prompt,
    build_transcript_prompt,
    chunk_segments,
    estimate_prompt_tokens,
    parse_note_draft,
)
from backend.app.models import Chapter, JobConfig, KeyMoment, NoteDraft, NoteLanguage, NoteStyle, TranscriptSegment, TranscriptionMode
from backend.app.task_debug_log import TaskDebugLog


def test_chunk_segments_splits_without_dropping_segments() -> None:
    segments = [TranscriptSegment(start=index, end=index + 1, text="x" * 100) for index in range(5)]
    chunks = chunk_segments(segments, max_chars=260)
    flattened = [segment for chunk in chunks for segment in chunk]
    assert flattened == segments
    assert len(chunks) > 1


def test_chunk_segments_prefers_large_time_gap() -> None:
    segments = [
        TranscriptSegment(start=0, end=5, text="a" * 80),
        TranscriptSegment(start=6, end=10, text="b" * 80),
        TranscriptSegment(start=120, end=125, text="c" * 80),
    ]

    chunks = chunk_segments(segments, max_chars=300)

    assert len(chunks) == 2
    assert [segment.text[0] for segment in chunks[0]] == ["a", "b"]
    assert [segment.text[0] for segment in chunks[1]] == ["c"]


def test_estimate_prompt_tokens_is_monotonic() -> None:
    short = estimate_prompt_tokens("hello")
    long = estimate_prompt_tokens("hello " * 100)

    assert short >= 1
    assert long > short


def test_note_token_budgets_follow_configured_context_window() -> None:
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_context_window_tokens=256000,
        note_max_output_tokens=32768,
        note_language=NoteLanguage.zh,
        original_filename="long.mp4",
    )

    assert llm.note_context_safety_reserve_tokens(config) == 8192
    assert llm.note_input_budget_tokens(config) == 215040
    assert llm.note_chunk_transcript_budget_tokens(config) == 150528


def test_generate_note_draft_uses_configured_output_limit(monkeypatch) -> None:
    calls: list[dict] = []

    def fake_call_note_model(_config, _messages, **kwargs):
        calls.append(kwargs)
        return NoteDraft(title="Demo", summary="ok")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_context_window_tokens=256000,
        note_max_output_tokens=32768,
        note_language=NoteLanguage.zh,
        original_filename="demo.mp4",
    )

    llm.generate_note_draft(
        config,
        duration=1,
        segments=[TranscriptSegment(start=0, end=1, text="简短字幕")],
    )

    assert calls[0]["max_tokens"] == 32768


def test_generate_note_draft_uses_context_window_to_choose_chunking(monkeypatch) -> None:
    modes: list[str] = []

    def fake_chunked(*_args, **_kwargs):
        modes.append("chunked")
        return NoteDraft(title="Chunked")

    def fake_direct(*_args, **_kwargs):
        modes.append("direct")
        return NoteDraft(title="Direct")

    monkeypatch.setattr(llm, "generate_chunked_note_draft", fake_chunked)
    monkeypatch.setattr(llm, "call_note_model", fake_direct)
    segments = [TranscriptSegment(start=0, end=1, text="中" * 10000)]
    common = {
        "transcription_mode": TranscriptionMode.local_faster_whisper,
        "note_api_key": "note-key",
        "note_language": NoteLanguage.zh,
        "original_filename": "long.mp4",
    }

    llm.generate_note_draft(
        JobConfig(**common, note_context_window_tokens=8192, note_max_output_tokens=2048),
        duration=1,
        segments=segments,
    )
    llm.generate_note_draft(
        JobConfig(**common, note_context_window_tokens=256000, note_max_output_tokens=32768),
        duration=1,
        segments=segments,
    )

    assert modes == ["chunked", "direct"]


def test_note_style_and_extras_are_injected_into_prompts() -> None:
    segments = [TranscriptSegment(start=0, end=4, text="Explain the project goals and next steps.")]

    transcript_prompt = build_transcript_prompt(
        "lesson.mp4",
        4.0,
        "en",
        6,
        segments,
        note_style="academic",
        extras="Emphasize definitions and source caveats.",
    )
    chunk_prompt = build_chunk_prompt(
        "lesson.mp4",
        4.0,
        "en",
        6,
        1,
        2,
        segments,
        note_style="task_oriented",
        extras="Prioritize next steps.",
    )

    assert "Note style: academic." in transcript_prompt
    assert "Extra user instructions: Emphasize definitions and source caveats." in transcript_prompt
    assert "Note style: task_oriented." in chunk_prompt
    assert "Extra user instructions: Prioritize next steps." in chunk_prompt
    assert "JSON timestamp fields start_time, end_time, and time must be numeric seconds" in transcript_prompt
    assert "JSON timestamp fields start_time, end_time, and time must be numeric seconds" in chunk_prompt
    assert "Return only valid JSON with this shape:" in transcript_prompt


def test_transcript_prompts_expose_stable_segment_ids() -> None:
    segments = [
        TranscriptSegment(start=1.25, end=3.5, text="Segment anchored content."),
    ]

    prompt = build_transcript_prompt("lesson.mp4", 4.0, "en", 3, segments)

    segment_id = llm.transcript_segment_id(segments[0])
    assert f"[{segment_id}]" in prompt
    assert '"start_segment_id"' in prompt
    assert '"segment_id"' in prompt
    assert "Segment IDs are authoritative" in prompt


def test_note_prompts_keep_chapter_evidence_and_technical_corrections_distinct() -> None:
    segments = [TranscriptSegment(start=1.0, end=4.0, text="Technical demonstration.")]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="lesson.mp4",
    )
    partials = [NoteDraft(title="Chunk", summary="Technical demonstration.")]
    prompts = (
        build_transcript_prompt("lesson.mp4", 5.0, "en", 3, segments),
        build_chunk_prompt("lesson.mp4", 5.0, "en", 3, 1, 2, segments),
        build_reduce_prompt(config, 5.0, partials),
    )

    for prompt in prompts:
        assert "Keep quote_times fully inside" in prompt
        assert "Omit unsupported references" in prompt
    assert "label the correction" in llm.NOTE_SYSTEM_PROMPT
    assert "as a supplement" in llm.NOTE_SYSTEM_PROMPT
    assert "Merge only adjacent chapters" in prompts[-1]
    assert "distinct from source claims" in prompts[-1]


def test_segment_ids_disambiguate_equal_timestamps_with_different_text() -> None:
    first = TranscriptSegment(start=1.25, end=3.5, text="First interpretation.")
    second = TranscriptSegment(start=1.25, end=3.5, text="Second interpretation.")

    assert llm.transcript_segment_id(first) != llm.transcript_segment_id(second)
    assert llm.transcript_segment_id(first) == llm.transcript_segment_id(first.model_copy())


def test_chunk_segments_budgets_rendered_transcript_lines() -> None:
    segments = [
        TranscriptSegment(start=index, end=index + 1, text="内容" * 20)
        for index in range(5)
    ]
    max_chars = 240

    chunks = chunk_segments(segments, max_chars=max_chars)

    assert [segment for chunk in chunks for segment in chunk] == segments
    assert all(
        sum(len(llm.render_transcript_line(segment)) + 1 for segment in chunk) <= max_chars
        for chunk in chunks
    )


def test_anchor_note_draft_uses_segment_ids_and_remaps_chapter_indexes() -> None:
    segments = [
        TranscriptSegment(start=0, end=5, text="Opening"),
        TranscriptSegment(start=10, end=15, text="Middle"),
        TranscriptSegment(start=20, end=25, text="Closing"),
    ]
    opening_id = llm.transcript_segment_id(segments[0])
    middle_id = llm.transcript_segment_id(segments[1])
    draft = NoteDraft(
        title="Anchored",
        chapters=[
            Chapter(
                title="Middle",
                start_time=999,
                end_time=999,
                start_segment_id=middle_id,
                end_segment_id=middle_id,
            ),
            Chapter(
                title="Opening",
                start_time=999,
                end_time=999,
                start_segment_id=opening_id,
                end_segment_id=opening_id,
            ),
        ],
        key_moments=[
            KeyMoment(
                time=999,
                segment_id=middle_id,
                reason="Middle frame",
                chapter_index=0,
            )
        ],
    )

    anchored = llm.anchor_note_draft_to_segments(draft, segments, duration=25)

    assert [chapter.title for chapter in anchored.chapters] == ["Opening", "Middle"]
    assert anchored.chapters[0].start_time == 0
    assert anchored.chapters[0].end_time == 5
    assert anchored.chapters[1].start_time == 10
    assert anchored.chapters[1].end_time == 15
    assert anchored.key_moments[0].time == 12.5
    assert anchored.key_moments[0].segment_id == middle_id
    assert anchored.key_moments[0].chapter_index == 1


def test_anchor_note_draft_snaps_gap_times_to_nearest_segment() -> None:
    segments = [
        TranscriptSegment(start=0, end=5, text="Opening"),
        TranscriptSegment(start=10, end=14, text="Next"),
    ]
    draft = NoteDraft(
        title="Snapped",
        chapters=[Chapter(title="Next", start_time=8, end_time=9)],
        key_moments=[KeyMoment(time=8, reason="Gap frame", chapter_index=0)],
    )

    anchored = llm.anchor_note_draft_to_segments(draft, segments, duration=14)

    assert anchored.chapters[0].start_time == 10
    assert anchored.chapters[0].end_time == 14
    assert anchored.key_moments[0].time == 12
    assert anchored.key_moments[0].segment_id == llm.transcript_segment_id(segments[1])
    assert anchored.key_moments[0].chapter_index == 0


def test_anchor_note_draft_orders_reversed_segment_references_consistently() -> None:
    segments = [
        TranscriptSegment(start=0, end=5, text="Opening"),
        TranscriptSegment(start=10, end=15, text="Closing"),
    ]
    opening_id = llm.transcript_segment_id(segments[0])
    closing_id = llm.transcript_segment_id(segments[1])
    draft = NoteDraft(
        title="Reversed",
        chapters=[
            Chapter(
                title="Whole chapter",
                start_time=10,
                end_time=5,
                start_segment_id=closing_id,
                end_segment_id=opening_id,
            )
        ],
    )

    anchored = llm.anchor_note_draft_to_segments(draft, segments, duration=15)

    chapter = anchored.chapters[0]
    assert chapter.start_time == 0
    assert chapter.end_time == 15
    assert chapter.start_segment_id == opening_id
    assert chapter.end_segment_id == closing_id


def test_anchor_note_draft_preserves_valid_time_inside_explicit_segment() -> None:
    segment = TranscriptSegment(start=10, end=20, text="Demonstration")
    segment_id = llm.transcript_segment_id(segment)
    draft = NoteDraft(
        title="Precise frame",
        key_moments=[KeyMoment(time=11.25, segment_id=segment_id, reason="Exact moment")],
    )

    anchored = llm.anchor_note_draft_to_segments(draft, [segment], duration=20)

    assert anchored.key_moments[0].time == 11.25


def test_generate_note_draft_anchors_model_output_to_transcript_segments(monkeypatch) -> None:
    segments = [
        TranscriptSegment(start=2, end=6, text="Opening statement"),
        TranscriptSegment(start=12, end=18, text="Main demonstration"),
    ]
    opening_id = llm.transcript_segment_id(segments[0])
    demonstration_id = llm.transcript_segment_id(segments[1])

    def fake_call_note_model(_config, _messages, **_kwargs):
        return NoteDraft(
            title="Anchored generation",
            chapters=[
                Chapter(
                    title="Demonstration",
                    start_time=999,
                    end_time=999,
                    start_segment_id=demonstration_id,
                    end_segment_id=demonstration_id,
                ),
                Chapter(
                    title="Opening",
                    start_time=999,
                    end_time=999,
                    start_segment_id=opening_id,
                    end_segment_id=opening_id,
                ),
            ],
            key_moments=[
                KeyMoment(
                    time=999,
                    segment_id=demonstration_id,
                    reason="Show the demonstration",
                    chapter_index=0,
                )
            ],
        )

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="lesson.mp4",
    )

    draft = llm.generate_note_draft(config, duration=20, segments=segments)

    assert [chapter.title for chapter in draft.chapters] == ["Opening", "Demonstration"]
    assert draft.chapters[0].start_time == 2
    assert draft.chapters[0].end_time == 6
    assert draft.chapters[1].start_time == 12
    assert draft.chapters[1].end_time == 18
    assert draft.key_moments[0].time == 15
    assert draft.key_moments[0].chapter_index == 1


def test_chunk_prompt_can_include_adjacent_context_for_targeted_regeneration() -> None:
    prompt = build_chunk_prompt(
        "lesson.mp4",
        30.0,
        "zh",
        6,
        2,
        3,
        [TranscriptSegment(start=10, end=20, text="target paragraph content")],
        adjacent_context="Previous chunk: setup.\nNext chunk: consequence.",
    )

    assert "Adjacent context for continuity" in prompt
    assert "Previous chunk: setup." in prompt
    assert "Next chunk: consequence." in prompt
    assert "Use adjacent context only to keep continuity" in prompt


def test_note_style_and_extras_are_injected_into_reduce_prompt() -> None:
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        note_style=NoteStyle.meeting_minutes,
        extras="Capture decisions explicitly.",
        original_filename="meeting.mp4",
    )

    prompt = build_reduce_prompt(config, 4.0, [NoteDraft(title="Chunk", summary="Summary")])

    assert "Note style: meeting_minutes." in prompt
    assert "Extra user instructions: Capture decisions explicitly." in prompt
    assert "JSON timestamp fields start_time, end_time, and time must be numeric seconds" in prompt
    assert "Return only valid JSON with this shape:" in prompt


def test_generate_note_draft_uses_chunked_path_for_long_transcript(monkeypatch) -> None:
    calls: list[int] = []

    def fake_generate_chunked_note_draft(config, duration, segments, system_prompt):
        calls.append(len(segments))
        return NoteDraft(
            title="长视频笔记",
            summary="summary",
            chapters=[],
            key_moments=[],
            key_takeaways=[],
            action_items=[],
            markdown_body="",
        )

    monkeypatch.setattr(llm, "generate_chunked_note_draft", fake_generate_chunked_note_draft)

    segments = [TranscriptSegment(start=index, end=index + 1, text="内容" * 500) for index in range(40)]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_context_window_tokens=32768,
        note_max_output_tokens=8192,
        note_language=NoteLanguage.zh,
        original_filename="long.mp4",
    )

    draft = llm.generate_note_draft(config, duration=3600, segments=segments)

    assert draft.title == "长视频笔记"
    assert calls == [40]


def test_reduce_prompt_compacts_when_full_reduce_is_too_large(monkeypatch) -> None:
    captured_prompts: list[str] = []

    def fake_call_note_model(config, messages, max_tokens=3000):
        captured_prompts.append(messages[-1]["content"])
        return NoteDraft(
            title="merged",
            summary="summary",
            chapters=[],
            key_moments=[],
            key_takeaways=[],
            action_items=[],
            markdown_body="",
        )

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)

    partials = [
        NoteDraft(
            title=f"part-{index}",
            summary="s" * 5000,
            chapters=[],
            key_moments=[],
            key_takeaways=["k" * 5000],
            action_items=[],
            markdown_body="m" * 5000,
        )
        for index in range(8)
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_context_window_tokens=32768,
        note_max_output_tokens=8192,
        note_language=NoteLanguage.zh,
        original_filename="long.mp4",
    )

    llm.reduce_note_drafts(config, duration=3600, partials=partials, system_prompt="system")

    assert captured_prompts
    assert "m" * 100 not in captured_prompts[-1]


def test_compact_note_draft_preserves_bounded_markdown_excerpt() -> None:
    draft = NoteDraft(
        title="Skipped",
        summary="Skipped summary",
        markdown_body="## Transcript excerpt\n- [00:00:10 - 00:00:12] Important skipped content.\n" + "tail " * 500,
    )

    compact = llm.compact_note_draft(draft)

    assert "markdown_body" in compact
    assert "Important skipped content" in compact["markdown_body"]
    assert len(compact["markdown_body"]) <= 1000


def test_compact_note_draft_preserves_bounded_quote_times() -> None:
    draft = NoteDraft(
        title="Chunk",
        summary="Summary",
        chapters=[
            Chapter(
                title="Evidence",
                start_time=0,
                end_time=120,
                quote_times=[
                    "00:00:01 - 00:00:05",
                    "00:00:06 - 00:00:10",
                    "00:00:11 - 00:00:15",
                    "00:00:16 - 00:00:20",
                    "00:00:21 - 00:00:25",
                ],
            )
        ],
    )

    compact = llm.compact_note_draft(draft)

    quote_times = compact["chapters"][0]["quote_times"]
    assert quote_times == [
        "00:00:01 - 00:00:05",
        "00:00:06 - 00:00:10",
        "00:00:11 - 00:00:15",
    ]


def test_reduce_note_drafts_falls_back_to_deterministic_merge_when_model_reduce_fails(tmp_path, monkeypatch) -> None:
    calls: list[str] = []

    def fake_call_note_model(config, messages, **kwargs):
        calls.append(kwargs.get("debug_context", ""))
        raise llm.LLMError("Model returned invalid note JSON: truncated")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)

    partials = [
        NoteDraft(
            title="Chunk one",
            summary="Opening summary.",
            chapters=[Chapter(title="Opening", start_time=0, end_time=10, bullets=["First point"], detail="First detail")],
            key_moments=[KeyMoment(time=1, reason="Opening frame", chapter_index=0)],
            key_takeaways=["Shared takeaway", "First takeaway"],
            action_items=["Review the opening"],
        ),
        NoteDraft(
            title="Chunk two",
            summary="Closing summary.",
            chapters=[Chapter(title="Closing", start_time=11, end_time=20, bullets=["Second point"], detail="Second detail")],
            key_moments=[KeyMoment(time=12, reason="Closing frame", chapter_index=0)],
            key_takeaways=["Shared takeaway", "Second takeaway"],
            action_items=["Review the opening", "Review the closing"],
        ),
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
        frame_limit=2,
    )
    debug_log = TaskDebugLog(tmp_path)

    draft = llm.reduce_note_drafts(config, duration=20, partials=partials, system_prompt="system", debug_log=debug_log)

    assert calls == ["note-reduce"]
    assert draft.title == "Chunk one"
    assert "Opening summary." in draft.summary
    assert "Closing summary." in draft.summary
    assert [chapter.title for chapter in draft.chapters] == ["Opening", "Closing"]
    assert [moment.time for moment in draft.key_moments] == [1, 12]
    assert draft.recommended_frame_count == 2
    assert draft.key_takeaways == ["Shared takeaway", "First takeaway", "Second takeaway"]
    assert draft.action_items == ["Review the opening", "Review the closing"]

    log_text = (tmp_path / "debug.log").read_text(encoding="utf-8")
    assert "reduce_note_drafts" in log_text
    assert "fallback" in log_text


def test_reduce_note_drafts_deterministic_merge_respects_frame_limit_24(monkeypatch) -> None:
    def fake_call_note_model(config, messages, **kwargs):
        raise llm.LLMError("Model returned invalid note JSON: truncated")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)

    partials = [
        NoteDraft(
            title=f"Chunk {chunk}",
            summary=f"Summary {chunk}.",
            key_moments=[
                KeyMoment(time=chunk * 10 + index, reason=f"moment {chunk}-{index}", chapter_index=0)
                for index in range(9)
            ],
        )
        for chunk in range(2)
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
        frame_limit=24,
    )

    draft = llm.reduce_note_drafts(config, duration=20, partials=partials, system_prompt="system")

    assert len(draft.key_moments) == 18
    assert draft.recommended_frame_count == 18


def test_generate_chunked_note_draft_falls_back_when_one_chunk_model_call_fails(tmp_path, monkeypatch) -> None:
    reduce_prompts: list[str] = []

    def fake_call_note_model(config, messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context == "note-chunk-2-of-3":
            raise llm.LLMError("Model returned invalid note JSON: truncated")
        if context == "note-reduce":
            reduce_prompts.append(messages[-1]["content"])
            return NoteDraft(title="merged", summary="merged summary")
        return NoteDraft(
            title=context,
            summary=f"summary for {context}",
            chapters=[Chapter(title=context, start_time=0, end_time=1)],
            key_moments=[KeyMoment(time=0, reason=context, chapter_index=0)],
        )

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "note_chunk_transcript_budget_tokens", lambda _config: 12)

    segments = [
        TranscriptSegment(start=0, end=1, text="first chunk content"),
        TranscriptSegment(start=2, end=3, text="second chunk content that must survive fallback"),
        TranscriptSegment(start=4, end=5, text="third chunk content"),
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )
    debug_log = TaskDebugLog(tmp_path)

    draft = llm.generate_chunked_note_draft(config, duration=5, segments=segments, system_prompt="system", debug_log=debug_log)

    assert draft.title == "merged"
    assert reduce_prompts
    assert "was skipped" in reduce_prompts[0]
    log_text = (tmp_path / "debug.log").read_text(encoding="utf-8")
    assert "generate_chunked_note_draft" in log_text
    assert "fallback" in log_text
    assert "note-chunk-2-of-3" in log_text


def test_chunked_note_generation_carries_prior_takeaways_and_actions(tmp_path, monkeypatch) -> None:
    chunk_prompts: dict[str, str] = {}

    def fake_call_note_model(config, messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context == "note-chunk-1-of-2":
            return NoteDraft(
                title="Chunk one",
                summary="Earlier summary.",
                key_takeaways=["Important earlier concept"],
                action_items=["Review the earlier derivation"],
            )
        if context == "note-chunk-2-of-2":
            chunk_prompts[context] = messages[-1]["content"]
            return NoteDraft(title="Chunk two", summary="Later summary.")
        if context == "note-reduce":
            return NoteDraft(title="Merged", summary="Merged summary.")
        raise AssertionError(f"unexpected context {context}")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "note_chunk_transcript_budget_tokens", lambda _config: 12)

    segments = [
        TranscriptSegment(start=0, end=1, text="first chunk content"),
        TranscriptSegment(start=2, end=3, text="second chunk content"),
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )

    llm.generate_chunked_note_draft(
        config,
        duration=5,
        segments=segments,
        system_prompt="system",
        debug_log=TaskDebugLog(tmp_path),
    )

    prompt = chunk_prompts["note-chunk-2-of-2"]
    assert "Prior context (summaries, takeaways, and actions from earlier chunks)" in prompt
    assert "Earlier summary." in prompt
    assert "Important earlier concept" in prompt
    assert "Review the earlier derivation" in prompt


def test_prior_context_is_bounded_and_keeps_recent_chunks() -> None:
    drafts = [
        NoteDraft(
            title=f"Chunk {index}",
            summary=f"summary {index} " + ("x" * 300),
            key_takeaways=[f"takeaway {index} " + ("y" * 180)],
            action_items=[f"action {index} " + ("z" * 180)],
        )
        for index in range(60)
    ]

    context = llm._build_prior_context(drafts)

    assert len(context) <= llm.MAX_PRIOR_CONTEXT_CHARS
    assert "Chunk 59" in context
    assert "takeaway 59" in context
    assert "action 59" in context
    assert "Chunk 0" not in context


def test_prior_context_truncates_pathologically_long_titles() -> None:
    draft = NoteDraft(
        title="Chunk with useful prefix " + ("title overflow " * 500),
        summary="recent summary",
    )

    context = llm._build_prior_context([draft])

    assert len(context) <= llm.MAX_PRIOR_CONTEXT_CHARS
    assert "Chunk with useful prefix" in context
    assert "title overflow " * 20 not in context
    assert "recent summary" in context


def test_generate_chunked_note_draft_uses_note_language_for_skipped_chunk_fallback(tmp_path, monkeypatch) -> None:
    reduce_prompts: list[str] = []

    def fake_call_note_model(config, messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context == "note-reduce":
            reduce_prompts.append(messages[-1]["content"])
            return NoteDraft(title="merged", summary="merged summary")
        raise llm.LLMError("content_policy_violation")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)

    segments = [TranscriptSegment(start=10, end=20, text="这一小段触发了模型拒绝。")]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_context_window_tokens=32768,
        note_max_output_tokens=8192,
        note_language=NoteLanguage.zh,
        original_filename="long.mp4",
    )

    draft = llm.generate_chunked_note_draft(
        config,
        duration=20,
        segments=segments,
        system_prompt="system",
        debug_log=TaskDebugLog(tmp_path),
    )

    assert draft.title == "merged"
    assert reduce_prompts
    assert "已跳过" in reduce_prompts[0]
    assert "was skipped" not in reduce_prompts[0]


def test_skipped_chunk_fallback_preserves_transcript_excerpt() -> None:
    segments = [
        TranscriptSegment(start=10, end=12, text="First important sentence from the skipped chunk."),
        TranscriptSegment(start=13, end=15, text="Second important sentence that should remain visible."),
    ]

    draft = llm.fallback_note_draft_from_chunk(2, 5, segments, NoteLanguage.en.value)

    assert "00:00:10 - 00:00:15" in draft.summary
    assert "First important sentence" in draft.markdown_body
    assert "Second important sentence" in draft.markdown_body


def test_skipped_chunk_fallback_includes_failure_reason() -> None:
    segments = [
        TranscriptSegment(start=10, end=12, text="First important sentence from the skipped chunk."),
    ]

    draft = llm.fallback_note_draft_from_chunk(
        2,
        5,
        segments,
        NoteLanguage.en.value,
        failure_reason="Error code: 400 - content_policy_violation with a very long provider payload " + "x" * 400,
    )

    assert "Reason: Error code: 400 - content_policy_violation" in draft.summary
    assert len(draft.summary) < 360


def test_parse_note_draft_strips_replacement_characters() -> None:
    draft = parse_note_draft(
        '{"title":"展��AI大��型","summary":"sum","chapters":[],"key_moments":[{"time":12.0,"reason":"展��AI大��型课程官网","chapter_index":0}],"key_takeaways":[],"action_items":[],"markdown_body":"展��AI大��型"}'
    )

    assert "�" not in draft.title
    assert "�" not in draft.key_moments[0].reason
    assert "�" not in draft.markdown_body


def test_parse_note_draft_ignores_trailing_text_with_braces() -> None:
    draft = parse_note_draft(
        'Here is the note JSON:\n{"title":"Demo","summary":"Summary","chapters":[],"key_moments":[]}\nDo not render {debug} in the final note.'
    )

    assert draft.title == "Demo"
    assert draft.summary == "Summary"


def test_parse_note_draft_skips_non_note_json_candidates() -> None:
    draft = parse_note_draft(
        'Example object: {"not_a_note": true}\nActual note:\n{"title":"Actual","summary":"Useful","chapters":[],"key_moments":[]}'
    )

    assert draft.title == "Actual"
    assert draft.summary == "Useful"


def test_parse_note_draft_accepts_provider_wrapped_note_json() -> None:
    draft = parse_note_draft(
        '{"note":{"title":"Wrapped","summary":"Useful","chapters":[],"key_moments":[]}}'
    )

    assert draft.title == "Wrapped"
    assert draft.summary == "Useful"


def test_parse_note_draft_accepts_provider_wrapped_note_json_string() -> None:
    draft = parse_note_draft(
        '{"output":"{\\"title\\":\\"String Wrapped\\",\\"summary\\":\\"Useful\\",\\"chapters\\":[],\\"key_moments\\":[]}"}'
    )

    assert draft.title == "String Wrapped"
    assert draft.summary == "Useful"


def test_parse_note_draft_accepts_provider_wrapped_note_json_array() -> None:
    draft = parse_note_draft(
        '{"data":[{"title":"Array In Wrapper","summary":"Useful","chapters":[],"key_moments":[]}]}'
    )

    assert draft.title == "Array In Wrapper"
    assert draft.summary == "Useful"


def test_parse_note_draft_accepts_embedded_provider_wrapped_note_json_string() -> None:
    draft = parse_note_draft(
        'Here is the note:\n{"output":"{\\"title\\":\\"Embedded Wrapped\\",\\"summary\\":\\"Useful\\",\\"chapters\\":[],\\"key_moments\\":[]}"}'
    )

    assert draft.title == "Embedded Wrapped"
    assert draft.summary == "Useful"


def test_parse_note_draft_accepts_single_item_array() -> None:
    draft = parse_note_draft(
        '[{"title":"Array Wrapped","summary":"Useful","chapters":[],"key_moments":[]}]'
    )

    assert draft.title == "Array Wrapped"
    assert draft.summary == "Useful"


def test_parse_note_draft_defaults_missing_summary_from_model() -> None:
    draft = parse_note_draft('{"title":"Sparse","chapters":[],"key_moments":[]}')

    assert draft.title == "Sparse"
    assert draft.summary == ""


def test_parse_note_draft_accepts_hhmmss_timestamps_from_model() -> None:
    draft = parse_note_draft(
        '{"title":"DenseNet","summary":"sum","chapters":[{"title":"Dense block","start_time":"02:36:59","end_time":"02:47:30"}],"key_moments":[{"time":"02:37:48","reason":"skip connection","chapter_index":0}],"recommended_frame_count":2}'
    )

    assert draft.chapters[0].start_time == 9419
    assert draft.chapters[0].end_time == 10050
    assert draft.key_moments[0].time == 9468


def test_parse_note_draft_accepts_mmss_timestamps_from_model() -> None:
    draft = parse_note_draft(
        '{"title":"CNN","summary":"sum","chapters":[{"title":"Convolution","start_time":"24:45","end_time":"26:01"}],"key_moments":[{"time":"25:18.5","reason":"local connection","chapter_index":0}],"recommended_frame_count":2}'
    )

    assert draft.chapters[0].start_time == 1485
    assert draft.chapters[0].end_time == 1561
    assert draft.key_moments[0].time == 1518.5


def test_parse_note_draft_accepts_chapter_time_ranges_from_model() -> None:
    draft = parse_note_draft(
        '{"title":"CNN","summary":"sum","chapters":[{"title":"Convolution","start_time":"24:45 - 26:01","end_time":"24:45 - 26:01"}],"key_moments":[],"recommended_frame_count":2}'
    )

    assert draft.chapters[0].start_time == 1485
    assert draft.chapters[0].end_time == 1561


def test_parse_note_draft_accepts_key_moment_time_ranges_from_model() -> None:
    draft = parse_note_draft(
        '{"title":"CNN","summary":"sum","chapters":[],"key_moments":[{"time":"24:45 - 26:01","reason":"local connection","chapter_index":0}],"recommended_frame_count":2}'
    )

    assert draft.key_moments[0].time == 1485


def test_parse_note_draft_accepts_fullwidth_colon_timestamps_from_model() -> None:
    draft = parse_note_draft(
        '{"title":"CNN","summary":"sum","chapters":[{"title":"Convolution","start_time":"24：45","end_time":"24：45 - 26：01"}],"key_moments":[{"time":"25：18.5","reason":"local connection","chapter_index":0}],"recommended_frame_count":2}'
    )

    assert draft.chapters[0].start_time == 1485
    assert draft.chapters[0].end_time == 1561
    assert draft.key_moments[0].time == 1518.5


def test_parse_note_draft_treats_null_default_fields_as_empty() -> None:
    draft = parse_note_draft(
        '{"title":"CNN","summary":"sum","chapters":[{"title":"Convolution","start_time":0,"end_time":10,"bullets":null,"detail":null,"quote_times":null}],"key_moments":null,"key_takeaways":null,"action_items":null,"markdown_body":null}'
    )

    assert draft.chapters[0].bullets == []
    assert draft.chapters[0].detail == ""
    assert draft.chapters[0].quote_times == []
    assert draft.key_moments == []
    assert draft.key_takeaways == []
    assert draft.action_items == []
    assert draft.markdown_body == ""
    assert draft.recommended_frame_count == 1


def test_parse_note_draft_wraps_string_list_fields() -> None:
    draft = parse_note_draft(
        '{"title":"CNN","summary":"sum","chapters":[{"title":"Convolution","start_time":0,"end_time":10,"bullets":"single bullet","quote_times":"00:00:01 - 00:00:02"}],"key_moments":[],"key_takeaways":"single takeaway","action_items":"single action"}'
    )

    assert draft.chapters[0].bullets == ["single bullet"]
    assert draft.chapters[0].quote_times == ["00:00:01 - 00:00:02"]
    assert draft.key_takeaways == ["single takeaway"]
    assert draft.action_items == ["single action"]


def test_parse_note_draft_wraps_single_object_note_lists() -> None:
    draft = parse_note_draft(
        '{"title":"CNN","summary":"sum","chapters":{"title":"Only chapter","start_time":0,"end_time":10},"key_moments":{"time":3,"reason":"single frame","chapter_index":0}}'
    )

    assert len(draft.chapters) == 1
    assert draft.chapters[0].title == "Only chapter"
    assert len(draft.key_moments) == 1
    assert draft.key_moments[0].reason == "single frame"


def test_parse_note_draft_defaults_missing_chapter_times_from_model() -> None:
    draft = parse_note_draft(
        '{"title":"Opening","summary":"sum","chapters":[{"title":"Course opening"}],"key_moments":[]}'
    )

    assert draft.chapters[0].start_time == 0
    assert draft.chapters[0].end_time == 0


def test_parse_note_draft_treats_zero_recommended_frame_count_as_missing() -> None:
    draft = parse_note_draft(
        '{"title":"Ending","summary":"sum","chapters":[],"key_moments":[],"recommended_frame_count":0}'
    )

    assert draft.recommended_frame_count == 1


def test_parse_note_draft_accepts_recommended_frame_count_up_to_product_limit() -> None:
    draft = parse_note_draft(
        '{"title":"Frames","summary":"sum","chapters":[],"key_moments":[],"recommended_frame_count":24}'
    )

    assert draft.recommended_frame_count == 24


def test_parse_note_draft_fallback_frame_count_uses_product_limit() -> None:
    moments = ",".join(
        f'{{"time":{index},"reason":"moment {index}","chapter_index":0}}'
        for index in range(18)
    )

    draft = parse_note_draft(
        f'{{"title":"Frames","summary":"sum","chapters":[],"key_moments":[{moments}]}}'
    )

    assert draft.recommended_frame_count == 18


def test_parse_note_draft_treats_empty_recommended_frame_count_strings_as_missing() -> None:
    zero_string = parse_note_draft(
        '{"title":"Ending","summary":"sum","chapters":[],"key_moments":[{"time":2,"reason":"frame"}],"recommended_frame_count":"0"}'
    )
    blank_string = parse_note_draft(
        '{"title":"Ending","summary":"sum","chapters":[],"key_moments":[],"recommended_frame_count":""}'
    )

    assert zero_string.recommended_frame_count == 1
    assert blank_string.recommended_frame_count == 1


def test_parse_note_draft_accepts_text_recommended_frame_count() -> None:
    draft = parse_note_draft(
        '{"title":"Frames","summary":"sum","chapters":[],"key_moments":[],"recommended_frame_count":"about 6 frames"}'
    )

    assert draft.recommended_frame_count == 6


def test_generate_chunked_note_draft_binary_splits_on_moderation_failure(tmp_path, monkeypatch) -> None:
    """When a chunk fails, it should binary-split and retry each half."""
    call_log: list[tuple[str, list[TranscriptSegment]]] = []

    def fake_call_note_model(config, messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context == "note-reduce":
            return NoteDraft(title="merged", summary="merged")
        # Inspect the prompt to figure out which segments were passed.
        prompt_text = messages[-1]["content"]
        # Fail only the first call to a large chunk; succeed on the split halves.
        if "trigger moderation" in prompt_text:
            call_log.append((context, []))
            raise llm.LLMError("Error code: 400 - content_policy_violation")
        call_log.append((context, []))
        return NoteDraft(
            title=context,
            summary=f"summary for {context}",
            chapters=[Chapter(title=context, start_time=0, end_time=1)],
            key_moments=[KeyMoment(time=0, reason=context, chapter_index=0)],
        )

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "MAX_CHUNK_TRANSCRIPT_CHARS", 2000)
    monkeypatch.setattr(llm, "MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY", 3)

    segments = [
        TranscriptSegment(start=i, end=i + 1, text="trigger moderation" if i == 0 else f"clean line {i}")
        for i in range(12)
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )
    debug_log = TaskDebugLog(tmp_path)

    draft = llm.generate_chunked_note_draft(
        config,
        duration=12,
        segments=segments,
        system_prompt="system",
        debug_log=debug_log,
    )

    assert draft.title == "merged"
    # The initial chunk call should have happened, plus retry calls.
    assert len(call_log) >= 2
    log_text = (tmp_path / "debug.log").read_text(encoding="utf-8")
    assert "binary_split_retry" in log_text


def test_generate_chunked_note_draft_does_not_split_provider_request_errors(tmp_path, monkeypatch) -> None:
    contexts: list[str] = []

    def fake_call_note_model(config, messages, **kwargs):
        contexts.append(kwargs.get("debug_context", ""))
        raise llm.LLMRequestError("AI request failed: 404 Not Found")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "MAX_CHUNK_TRANSCRIPT_CHARS", 2000)
    monkeypatch.setattr(llm, "MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY", 3)

    segments = [TranscriptSegment(start=i, end=i + 1, text=f"line {i}") for i in range(12)]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )
    debug_log = TaskDebugLog(tmp_path)

    with pytest.raises(llm.LLMRequestError, match="404 Not Found"):
        llm.generate_chunked_note_draft(
            config,
            duration=12,
            segments=segments,
            system_prompt="system",
            debug_log=debug_log,
        )

    assert contexts == ["note-chunk-1-of-1"]
    log_path = tmp_path / "debug.log"
    assert not log_path.exists() or "binary_split_retry" not in log_path.read_text(encoding="utf-8")


def test_generate_chunked_note_draft_uses_distinct_debug_contexts_for_split_retries(tmp_path, monkeypatch) -> None:
    contexts: list[str] = []

    def fake_call_note_model(config, messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context == "note-reduce":
            return NoteDraft(title="merged", summary="merged")
        contexts.append(context)
        if "trigger moderation" in messages[-1]["content"]:
            raise llm.LLMError("content_policy_violation")
        return NoteDraft(title=context, summary=context)

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "MAX_CHUNK_TRANSCRIPT_CHARS", 2000)
    monkeypatch.setattr(llm, "MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY", 3)

    segments = [
        TranscriptSegment(start=i, end=i + 1, text="trigger moderation" if i == 0 else f"clean line {i}")
        for i in range(6)
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )

    llm.generate_chunked_note_draft(config, duration=6, segments=segments, system_prompt="system", debug_log=TaskDebugLog(tmp_path))

    assert contexts[0] == "note-chunk-1-of-1"
    assert "note-chunk-1-of-1-left" in contexts
    assert "note-chunk-1-of-1-right" in contexts
    assert len(set(contexts)) == len(contexts)


def test_generate_chunked_note_draft_passes_left_split_summary_to_right_split(tmp_path, monkeypatch) -> None:
    right_prompts: list[str] = []

    def fake_call_note_model(config, messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context == "note-reduce":
            return NoteDraft(title="merged", summary="merged")
        if context == "note-chunk-1-of-1":
            raise llm.LLMError("content_policy_violation")
        if context == "note-chunk-1-of-1-right":
            right_prompts.append(messages[-1]["content"])
            return NoteDraft(title="Right half", summary="Right half summary.")
        return NoteDraft(title="Left half", summary="Left half summary.")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "MAX_CHUNK_TRANSCRIPT_CHARS", 2000)
    monkeypatch.setattr(llm, "MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY", 3)

    segments = [
        TranscriptSegment(start=i, end=i + 1, text=f"line {i}")
        for i in range(6)
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )

    llm.generate_chunked_note_draft(config, duration=6, segments=segments, system_prompt="system", debug_log=TaskDebugLog(tmp_path))

    assert right_prompts
    assert "Left half summary." in right_prompts[0]


def test_generate_chunked_note_draft_skips_after_minimum_size(tmp_path, monkeypatch) -> None:
    """When a chunk is too small to split, it should skip instead of retrying."""
    def fake_call_note_model(config, messages, **kwargs):
        context = kwargs.get("debug_context", "")
        if context == "note-reduce":
            return NoteDraft(title="merged", summary="merged")
        raise llm.LLMError("content_policy_violation")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "MAX_CHUNK_TRANSCRIPT_CHARS", 200)
    monkeypatch.setattr(llm, "MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY", 3)

    segments = [
        TranscriptSegment(start=i, end=i + 1, text=f"line {i}")
        for i in range(4)
    ]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )
    debug_log = TaskDebugLog(tmp_path)

    draft = llm.generate_chunked_note_draft(
        config,
        duration=4,
        segments=segments,
        system_prompt="system",
        debug_log=debug_log,
    )

    assert draft.title == "merged"
    log_text = (tmp_path / "debug.log").read_text(encoding="utf-8")
    assert "fallback_to_skipped_chunk" in log_text
    assert "binary_split_retry" not in log_text


def test_bigmodel_thinking_disabled_passes_zhipu_extra_body() -> None:
    from backend.app.ai_protocols import chat_thinking_kwargs

    bigmodel = chat_thinking_kwargs("https://open.bigmodel.cn/api/coding/paas/v4", "glm-5.4", False)
    assert bigmodel["reasoning_effort"] == "none"
    assert bigmodel["extra_body"] == {"thinking": {"type": "disabled"}}

    openai = chat_thinking_kwargs("https://api.openai.com/v1", "gpt-5.4", False)
    assert openai == {"reasoning_effort": "none"}
    assert chat_thinking_kwargs("https://open.bigmodel.cn/api/coding/paas/v4", "glm-5.4", True) == {}


def test_compact_segment_aliases_roundtrip_and_strip_stray_prose_refs() -> None:
    segments = [
        TranscriptSegment(start=10, end=14, text="介绍自编码器结构"),
        TranscriptSegment(start=14, end=18, text="展示损失函数推导"),
    ]
    canonical_to_alias, alias_to_canonical = llm.build_compact_segment_aliases(segments)
    canonical_0 = llm.transcript_segment_id(segments[0])
    canonical_1 = llm.transcript_segment_id(segments[1])
    assert canonical_to_alias[canonical_0] == "S1"
    assert canonical_to_alias[canonical_1] == "S2"

    prompt = build_transcript_prompt(
        "lesson.mp4",
        20.0,
        "zh",
        4,
        segments,
        segment_aliases=canonical_to_alias,
    )
    assert "[S1 00:00:10] 介绍自编码器结构" in prompt
    assert canonical_0 not in prompt

    draft = NoteDraft(
        title="课程笔记（S1-S2）",
        summary="核心内容总结 (S1, S2)。",
        chapters=[
            Chapter(
                title="自编码器原理 (S1-S2)",
                start_time=10,
                end_time=18,
                start_segment_id="S1",
                end_segment_id="S2",
                bullets=["推导过程（S2）", "保留非别名符号 (S123456)"],
                detail="详细说明（S1-S2，S2）与实现。",
            )
        ],
        key_moments=[KeyMoment(time=16, segment_id="S2", reason="损失函数公式 (S2)", chapter_index=0)],
        key_takeaways=["关键结论（S1）"],
        action_items=["复现代码 (S2)"],
    )

    expanded = llm.expand_segment_aliases(draft, alias_to_canonical)
    assert expanded.title == "课程笔记"
    assert expanded.summary == "核心内容总结。"
    assert expanded.chapters[0].title == "自编码器原理"
    assert expanded.chapters[0].start_segment_id == canonical_0
    assert expanded.chapters[0].end_segment_id == canonical_1
    assert expanded.chapters[0].bullets[0] == "推导过程"
    assert "(S123456)" in expanded.chapters[0].bullets[1]
    assert "S1" not in expanded.chapters[0].detail
    assert expanded.key_moments[0].segment_id == canonical_1
    assert expanded.key_moments[0].reason == "损失函数公式"
    assert expanded.key_takeaways == ["关键结论"]
    assert expanded.action_items == ["复现代码"]


def test_chunk_segments_absorbs_tiny_trailing_tail_chunk() -> None:
    segments = [
        TranscriptSegment(start=index * 2, end=index * 2 + 1, text=f"seg {index}")
        for index in range(22)
    ]

    chunks = chunk_segments(segments, max_chars=20000, max_tokens=20000, max_segments=20)

    assert len(chunks) == 1
    assert len(chunks[0]) == 22


def test_call_note_model_retries_transient_rate_limit_with_backoff(monkeypatch) -> None:
    import httpx
    from openai import RateLimitError

    attempts = {"count": 0}
    sleeps: list[float] = []

    class FakeCompletions:
        def create(self, **_kwargs):
            attempts["count"] += 1
            if attempts["count"] < 3:
                response = httpx.Response(
                    429,
                    headers={"Retry-After": "0.1"},
                    request=httpx.Request("POST", "https://open.bigmodel.cn/api/coding/paas/v4/chat/completions"),
                )
                raise RateLimitError("rate limited", response=response, body={"error": {"code": "1302"}})
            return type(
                "Resp",
                (),
                {
                    "choices": [
                        type(
                            "Choice",
                            (),
                            {
                                "message": type(
                                    "Msg",
                                    (),
                                    {"content": '{"title":"OK","summary":"Done","chapters":[],"key_moments":[]}'},
                                )()
                            },
                        )()
                    ]
                },
            )()

    class FakeClient:
        chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(llm, "make_client", lambda *_args, **_kwargs: FakeClient())
    monkeypatch.setattr(llm, "_sleep_with_cancellation", lambda seconds, _is_cancelled=None: sleeps.append(seconds))

    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_base_url="https://open.bigmodel.cn/api/coding/paas/v4",
        note_model="glm-5.4",
        note_language=NoteLanguage.zh,
        original_filename="demo.mp4",
    )

    draft = llm.call_note_model(config, [{"role": "user", "content": "hello"}])

    assert draft.title == "OK"
    assert attempts["count"] == 3
    assert len(sleeps) == 2
    assert all(delay > 0 for delay in sleeps)


def test_call_note_model_disables_thinking_on_retry_when_reasoning_exhausts_budget(tmp_path, monkeypatch) -> None:
    calls: list[dict] = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return type(
                    "Resp",
                    (),
                    {
                        "usage": type(
                            "Usage",
                            (),
                            {
                                "prompt_tokens": 19418,
                                "completion_tokens": 8192,
                                "completion_tokens_details": type("Details", (), {"reasoning_tokens": 8191})(),
                            },
                        )(),
                        "choices": [
                            type(
                                "Choice",
                                (),
                                {
                                    "finish_reason": "length",
                                    "message": type(
                                        "Msg",
                                        (),
                                        {"content": "", "reasoning_content": "thought " * 2000},
                                    )(),
                                },
                            )()
                        ],
                    },
                )()
            return type(
                "Resp",
                (),
                {
                    "usage": type("Usage", (), {"prompt_tokens": 19418, "completion_tokens": 1200})(),
                    "choices": [
                        type(
                            "Choice",
                            (),
                            {
                                "finish_reason": "stop",
                                "message": type(
                                    "Msg",
                                    (),
                                    {"content": '{"title":"Recovered","summary":"Fast JSON","chapters":[],"key_moments":[]}'},
                                )(),
                            },
                        )()
                    ],
                },
            )()

    class FakeClient:
        chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(llm, "make_client", lambda *_args, **_kwargs: FakeClient())
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_base_url="https://open.bigmodel.cn/api/coding/paas/v4",
        note_model="glm-5.4",
        note_thinking_enabled=True,
        note_max_output_tokens=8192,
        note_language=NoteLanguage.zh,
        original_filename="demo.mp4",
    )
    debug_log = TaskDebugLog(tmp_path)

    draft = llm.call_note_model(config, [{"role": "user", "content": "chunk"}], debug_log=debug_log)

    assert draft.title == "Recovered"
    assert len(calls) == 2
    assert "max_tokens" not in calls[0]
    assert "extra_body" not in calls[0]
    assert calls[1]["max_tokens"] == 8192
    assert calls[1]["extra_body"] == {"thinking": {"type": "disabled"}}
    assert len(calls[1]["messages"]) == 1  # No empty assistant turn injected
    assert "reasoning_budget_exhausted_fallback" in (tmp_path / "debug.log").read_text(encoding="utf-8")


def test_binary_split_retry_stops_at_max_split_depth(tmp_path, monkeypatch) -> None:
    contexts: list[str] = []

    def fake_call_note_model(_config, _messages, **kwargs):
        ctx = kwargs.get("debug_context", "")
        if ctx == "note-reduce":
            return NoteDraft(title="merged", summary="ok")
        contexts.append(ctx)
        raise llm.LLMError("Model returned invalid note JSON: empty")

    monkeypatch.setattr(llm, "call_note_model", fake_call_note_model)
    monkeypatch.setattr(llm, "MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY", 2)

    segments = [TranscriptSegment(start=i, end=i + 1, text=f"seg {i}") for i in range(64)]
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.en,
        original_filename="long.mp4",
    )

    llm.generate_chunked_note_draft(config, duration=64, segments=segments, system_prompt="system", debug_log=TaskDebugLog(tmp_path))

    # Depth 0 (1) + depth 1 (2) + depth 2 (4) = 7 calls max, never recursing to depth 3+
    assert len(contexts) == 7
    assert not any(ctx.count("-left") + ctx.count("-right") > 2 for ctx in contexts)


def test_call_note_model_streams_chunks_and_caps_timeout_retries(monkeypatch) -> None:
    import httpx
    from openai import APITimeoutError

    calls: list[dict] = []

    class FakeStream:
        def __init__(self, chunks):
            self._chunks = chunks
            self.closed = False

        def __iter__(self):
            return iter(self._chunks)

        def close(self):
            self.closed = True

    stream_obj = FakeStream([
        type("Chunk", (), {"usage": None, "choices": [type("C", (), {"finish_reason": None, "delta": type("D", (), {"content": '{"title":"Streamed",', "reasoning_content": ""})()})()]})(),
        type("Chunk", (), {"usage": None, "choices": [type("C", (), {"finish_reason": "stop", "delta": type("D", (), {"content": '"summary":"Fast","chapters":[],"key_moments":[]}', "reasoning_content": ""})()})()]})(),
        type("Chunk", (), {"usage": type("U", (), {"prompt_tokens": 100, "completion_tokens": 25})(), "choices": []})(),
    ])

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append(kwargs)
            return stream_obj

    monkeypatch.setattr(llm, "make_client", lambda *_args, **_kwargs: type("Client", (), {"chat": type("Chat", (), {"completions": FakeCompletions()})()})())
    config = JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        note_api_key="note-key",
        note_language=NoteLanguage.zh,
        original_filename="demo.mp4",
    )

    draft = llm.call_note_model(config, [{"role": "user", "content": "hello"}])

    assert draft.title == "Streamed"
    assert calls[0]["stream"] is True
    assert stream_obj.closed is True

    # Verify APITimeoutError retries at most MAX_TIMEOUT_RETRIES (1), not 4
    timeout_attempts = {"count": 0}

    class TimeoutCompletions:
        def create(self, **_kwargs):
            timeout_attempts["count"] += 1
            raise APITimeoutError(request=httpx.Request("POST", "https://example.test/v1/chat/completions"))

    monkeypatch.setattr(llm, "make_client", lambda *_args, **_kwargs: type("Client", (), {"chat": type("Chat", (), {"completions": TimeoutCompletions()})()})())
    monkeypatch.setattr(llm, "_sleep_with_cancellation", lambda *_args, **_kwargs: None)

    with pytest.raises(APITimeoutError):
        llm.call_note_model(config, [{"role": "user", "content": "hello"}])

    assert timeout_attempts["count"] == 2



