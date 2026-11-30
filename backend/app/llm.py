from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from typing import Literal

from openai import BadRequestError, OpenAI, OpenAIError

from .ai_protocols import AIProtocolError, request_json_text
from .models import (
    AIProtocol,
    Chapter,
    KeyMoment,
    NoteDraft,
    NoteGenerationConfig,
    NoteLanguage,
    NoteStyle,
    TranscriptSegment,
)
from .resource_scheduler import (
    NOTE_CHUNK_WORKERS,
    ProcessingResource,
    ResourceWaitCancelled,
    processing_resources,
)
from .task_debug_log import TaskDebugLog
from .time_utils import seconds_to_hhmmss


class LLMError(RuntimeError):
    pass


class LLMRequestError(LLMError):
    """A provider or transport failure that transcript splitting cannot fix."""


@dataclass
class NoteChunkResult:
    segments: list[TranscriptSegment]
    draft: NoteDraft
    status: Literal["succeeded", "skipped"] = "succeeded"


def _is_content_policy_rejection(exc: BadRequestError) -> bool:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and error.get("code") == "content_policy_violation":
            return True
        if body.get("code") == "content_policy_violation":
            return True
    return "content_policy_violation" in str(exc)


def _is_response_format_unsupported(exc: BadRequestError) -> bool:
    body = getattr(exc, "body", None)
    parts = [str(exc)]
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            parts.extend(str(error.get(field) or "") for field in ("code", "message", "type"))
        parts.extend(str(body.get(field) or "") for field in ("code", "message", "type"))
    normalized = " ".join(parts).casefold()
    return "response_format" in normalized and any(
        marker in normalized
        for marker in ("not support", "unsupported", "unknown parameter", "invalid parameter", "unrecognized")
    )


def _log_note_api_error(debug_log: TaskDebugLog, debug_context: str, attempt: int, exc: OpenAIError) -> None:
    response = getattr(exc, "response", None)
    debug_log.event(
        "note_model_call",
        "api_error",
        context=debug_context,
        attempt=attempt,
        exception_type=type(exc).__name__,
        exception_message=str(exc),
        status_code=getattr(response, "status_code", None),
        body=getattr(exc, "body", None),
    )


MAX_SINGLE_PROMPT_CHARS = 24_000
MAX_CHUNK_TRANSCRIPT_CHARS = 12_000
MAX_REDUCE_PROMPT_CHARS = 24_000
LARGE_TRANSCRIPT_GAP_SECONDS = 45
MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY = 6
MAX_FALLBACK_LIST_ITEMS = 24
MAX_COMPACT_MARKDOWN_LINES = 8
MAX_COMPACT_MARKDOWN_LINE_CHARS = 90
MAX_PRIOR_CONTEXT_CHARS = 4_000
MAX_PRIOR_CONTEXT_TITLE_CHARS = 120
NOTE_SYSTEM_PROMPT = (
    "You are a professional video content editor, course note writer, and knowledge management expert. "
    "Ground course claims in the provided evidence. For technical topics, preserve the meaning of formulas, "
    "including signs, units, and conditions. Check formulas against the stated definitions and objectives. "
    "If you can demonstrate a source error, label the correction and explain it briefly in the chapter detail. "
    "Preserve the actual implementation steps, and say when the lesson only outlines them. "
    "Label any essential, confidently known clarification as a supplement in the note language. "
    "Never present corrections, supplements, or missing code as content taught in the lesson. "
    "Return strict JSON only. Preserve timestamps for chapter navigation and frame extraction."
)
NOTE_MODEL_TIMEOUT_SECONDS = 180.0
NOTE_CHUNK_MAX_TOKENS = 8_192
NOTE_REDUCE_MAX_TOKENS = 8_192
MAX_TRUNCATION_RETRY_TOKENS = 32_768
MIN_CONTEXT_SAFETY_RESERVE_TOKENS = 2_048
MAX_CONTEXT_SAFETY_RESERVE_TOKENS = 8_192
JSON_WRAPPER_KEYS = ("note", "draft", "data", "result", "output")


def estimate_prompt_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for char in text if ord(char) < 128)
    non_ascii_chars = len(text) - ascii_chars
    return max(1, (ascii_chars + 3) // 4 + non_ascii_chars)


def note_context_safety_reserve_tokens(config: NoteGenerationConfig) -> int:
    return max(
        MIN_CONTEXT_SAFETY_RESERVE_TOKENS,
        min(MAX_CONTEXT_SAFETY_RESERVE_TOKENS, config.note_context_window_tokens // 16),
    )


def note_input_budget_tokens(config: NoteGenerationConfig) -> int:
    return max(
        1_024,
        config.note_context_window_tokens
        - config.note_max_output_tokens
        - note_context_safety_reserve_tokens(config),
    )


def note_chunk_transcript_budget_tokens(config: NoteGenerationConfig) -> int:
    return max(1_024, int(note_input_budget_tokens(config) * 0.70))


NOTE_SCHEMA_DESCRIPTION = """
Return only valid JSON with this shape:
{
  "title": "specific video title",
  "summary": "concise summary",
  "chapters": [
    {
      "title": "chapter title",
      "start_time": 0.0,
      "end_time": 42.0,
      "start_segment_id": "SEG_000000000_000005000_a1b2c3d4",
      "end_segment_id": "SEG_000037000_000042000_e5f6a7b8",
      "bullets": ["point"],
      "detail": "short explanatory paragraph",
      "quote_times": ["00:00:03 - 00:00:08"]
    }
  ],
  "key_moments": [
    {
      "time": 12.0,
      "segment_id": "SEG_000010000_000015000_1a2b3c4d",
      "reason": "specific learning point this screenshot could illustrate, in the note language",
      "chapter_index": 0
    }
  ],
  "recommended_frame_count": 6,
  "key_takeaways": ["takeaway"],
  "action_items": ["action item"],
  "markdown_body": "optional additional markdown, no image paths"
}
"""

TIMESTAMP_FIELD_INSTRUCTION = (
    "JSON timestamp fields start_time, end_time, and time must be numeric seconds from video start, "
    'for example 9419.0, not "02:36:59". Use display ranges like "00:00:03 - 00:00:08" only in quote_times. '
    "Copy start_segment_id, end_segment_id, and segment_id exactly from the transcript segment labels. "
    "Segment IDs are authoritative; timestamps are compatibility hints. "
    "Anchor each chapter to the span that actually teaches its topic. Keep quote_times fully inside that "
    "chapter's span and choose ranges that directly support its teaching points. Omit unsupported references."
)


VISUAL_ANCHOR_INSTRUCTION = (
    "Tie each key moment to a specific point in its chapter. "
    "Prefer subtitle cues where a formula, diagram, completed code step, or result is being shown or explained. "
    "Use the segment closest to that cue and name the learning point in the reason. "
    "The transcript alone cannot verify the screen, so do not claim that a screenshot contains particular details. "
    "Leave chapters without useful visual cues unillustrated. Return an empty key_moments list if none qualify."
)


NOTE_STYLE_INSTRUCTIONS = {
    NoteStyle.minimal.value: "Be concise. Prefer short chapters, brief bullets, and only essential takeaways.",
    NoteStyle.detailed.value: "Produce a thorough professional note with clear chapters, useful detail, and concrete takeaways.",
    NoteStyle.tutorial.value: (
        "Explain ideas as a learning path. Include definitions, steps, examples, and practice-oriented action items "
        "when supported by the transcript."
    ),
    NoteStyle.academic.value: (
        "Use precise terminology, careful structure, and evidence-aware phrasing. Distinguish claims, methods, "
        "and conclusions when present."
    ),
    NoteStyle.task_oriented.value: (
        "Emphasize decisions, next steps, checklists, owners, risks, and practical action items when supported "
        "by the transcript."
    ),
    NoteStyle.meeting_minutes.value: (
        "Format the content like meeting minutes. Emphasize agenda topics, decisions, discussion points, and "
        "follow-up actions."
    ),
}


def build_style_guidance(note_style: str, extras: str = "") -> str:
    instruction = NOTE_STYLE_INSTRUCTIONS.get(note_style, NOTE_STYLE_INSTRUCTIONS[NoteStyle.detailed.value])
    lines = [f"Note style: {note_style}. {instruction}"]
    extras = extras.strip()
    if extras:
        lines.append(f"Extra user instructions: {extras}")
        lines.append(
            "Apply extra user instructions only when they do not conflict with transcript facts, timestamp rules, "
            "the JSON schema, or image path rules."
        )
    return "\n".join(lines)


def build_transcript_prompt(
    original_filename: str,
    duration: float | None,
    note_language: str,
    frame_limit: int,
    segments: list[TranscriptSegment],
    note_style: str = NoteStyle.detailed.value,
    extras: str = "",
) -> str:
    language_instruction = {
        "zh": "Output the final note content in Simplified Chinese.",
        "en": "Output the final note content in English.",
        "follow": "Use the primary language of the transcript.",
    }[note_language]
    duration_text = seconds_to_hhmmss(duration or 0) if duration else "unknown"
    style_guidance = build_style_guidance(note_style, extras)
    transcript_lines = render_transcript_lines(segments)
    return f"""
Video filename: {original_filename}
Video duration: {duration_text}
Target note language: {note_language}. {language_instruction}
{style_guidance}
Maximum candidate visual cues: {max(3, frame_limit)}

Transcript with timestamps:
{chr(10).join(transcript_lines)}

Create a professional video note grounded in the transcript.
{VISUAL_ANCHOR_INSTRUCTION}
Also estimate a sensible recommended_frame_count between 1 and {frame_limit}.
Prefer fewer high-signal frames over repetitive frames.
Keep key_moments length <= {frame_limit}.
{TIMESTAMP_FIELD_INSTRUCTION}
{NOTE_SCHEMA_DESCRIPTION}
""".strip()


def render_transcript_lines(segments: list[TranscriptSegment]) -> list[str]:
    return [render_transcript_line(segment) for segment in segments]


def render_transcript_line(segment: TranscriptSegment) -> str:
    return (
        f"[{transcript_segment_id(segment)}]"
        f"[{seconds_to_hhmmss(segment.start)} - {seconds_to_hhmmss(segment.end)}] {segment.text}"
    )


def transcript_segment_id(segment: TranscriptSegment) -> str:
    start_ms = max(0, round(segment.start * 1000))
    end_ms = max(start_ms, round(segment.end * 1000))
    normalized_text = " ".join(segment.text.split())
    text_hash = hashlib.blake2s(normalized_text.encode("utf-8"), digest_size=4).hexdigest()
    return f"SEG_{start_ms:09d}_{end_ms:09d}_{text_hash}"


def anchor_note_draft_to_segments(
    draft: NoteDraft,
    segments: list[TranscriptSegment],
    duration: float | None,
) -> NoteDraft:
    """Resolve model-provided times against the authoritative transcript timeline."""

    ordered_segments = sorted(segments, key=lambda segment: (segment.start, segment.end))
    if not ordered_segments:
        return draft
    segment_by_id = {transcript_segment_id(segment): segment for segment in ordered_segments}
    transcript_end = max(segment.end for segment in ordered_segments)
    timeline_end = float(duration) if duration is not None and duration > 0 else transcript_end
    timeline_end = max(0.0, timeline_end)

    anchored_chapters: list[tuple[int, Chapter]] = []
    for original_index, chapter in enumerate(draft.chapters):
        start_segment = segment_by_id.get(str(chapter.start_segment_id or ""))
        if start_segment is None:
            start_segment = _nearest_transcript_segment(ordered_segments, chapter.start_time)
        end_segment = segment_by_id.get(str(chapter.end_segment_id or ""))
        if end_segment is None:
            end_segment = _nearest_transcript_segment(ordered_segments, chapter.end_time)
        if (end_segment.start, end_segment.end) < (start_segment.start, start_segment.end):
            start_segment, end_segment = end_segment, start_segment

        start_time = _clamp_timeline_time(start_segment.start, timeline_end)
        end_time = _clamp_timeline_time(end_segment.end, timeline_end)
        if end_time < start_time:
            end_time = _clamp_timeline_time(max(start_time, start_segment.end), timeline_end)
        anchored_chapters.append(
            (
                original_index,
                chapter.model_copy(
                    update={
                        "start_time": start_time,
                        "end_time": end_time,
                        "start_segment_id": transcript_segment_id(start_segment),
                        "end_segment_id": transcript_segment_id(end_segment),
                    }
                ),
            )
        )

    anchored_chapters.sort(key=lambda item: (item[1].start_time, item[1].end_time, item[0]))
    chapter_index_map = {
        original_index: anchored_index
        for anchored_index, (original_index, _chapter) in enumerate(anchored_chapters)
    }
    chapters = [chapter for _original_index, chapter in anchored_chapters]

    moments: list[KeyMoment] = []
    for moment in draft.key_moments:
        segment = segment_by_id.get(str(moment.segment_id or ""))
        if segment is not None:
            timestamp = (
                moment.time
                if segment.start <= moment.time <= segment.end
                else segment.start + ((segment.end - segment.start) / 2)
            )
        else:
            segment = _segment_for_model_time(ordered_segments, moment.time)
            if segment.start <= moment.time <= segment.end:
                timestamp = moment.time
            else:
                timestamp = segment.start + ((segment.end - segment.start) / 2)
        timestamp = _clamp_timeline_time(timestamp, timeline_end)

        chapter_index = chapter_index_map.get(moment.chapter_index) if moment.chapter_index is not None else None
        containing_chapter = next(
            (
                index
                for index, chapter in enumerate(chapters)
                if chapter.start_time <= timestamp <= chapter.end_time
            ),
            None,
        )
        if chapter_index is None or not (
            chapters[chapter_index].start_time <= timestamp <= chapters[chapter_index].end_time
        ):
            chapter_index = containing_chapter

        moments.append(
            moment.model_copy(
                update={
                    "time": timestamp,
                    "segment_id": transcript_segment_id(segment),
                    "chapter_index": chapter_index,
                }
            )
        )

    return draft.model_copy(update={"chapters": chapters, "key_moments": moments})


def _nearest_transcript_segment(
    segments: list[TranscriptSegment],
    timestamp: float,
) -> TranscriptSegment:
    return min(
        segments,
        key=lambda segment: min(
            abs(timestamp - segment.start),
            abs(timestamp - segment.end),
            abs(timestamp - ((segment.start + segment.end) / 2)),
        ),
    )


def _segment_for_model_time(
    segments: list[TranscriptSegment],
    timestamp: float,
) -> TranscriptSegment:
    containing = next(
        (segment for segment in segments if segment.start <= timestamp <= segment.end),
        None,
    )
    return containing or _nearest_transcript_segment(segments, timestamp)


def _clamp_timeline_time(timestamp: float, timeline_end: float) -> float:
    if timeline_end <= 0:
        return max(0.0, timestamp)
    return max(0.0, min(timeline_end, timestamp))


def chunk_segments(
    segments: list[TranscriptSegment],
    max_chars: int = MAX_CHUNK_TRANSCRIPT_CHARS,
    max_tokens: int | None = None,
) -> list[list[TranscriptSegment]]:
    chunks: list[list[TranscriptSegment]] = []
    current: list[TranscriptSegment] = []
    current_chars = 0
    current_tokens = 0
    for segment in segments:
        rendered_line = render_transcript_line(segment)
        line_chars = len(rendered_line) + 1
        line_tokens = estimate_prompt_tokens(rendered_line) + 1
        has_large_gap = bool(current and segment.start - current[-1].end >= LARGE_TRANSCRIPT_GAP_SECONDS)
        would_exceed_chars = current_chars + line_chars > max_chars
        would_exceed_tokens = max_tokens is not None and current_tokens + line_tokens > max_tokens
        would_exceed = bool(current and (would_exceed_chars or would_exceed_tokens))
        if has_large_gap or would_exceed:
            chunks.append(current)
            current = []
            current_chars = 0
            current_tokens = 0
        current.append(segment)
        current_chars += line_chars
        current_tokens += line_tokens
    if current:
        chunks.append(current)
    return chunks


def extract_json(text: str) -> dict:
    for candidate in _json_dict_candidates(text):
        return candidate
    raise ValueError("Model did not return a JSON object.")


def _normalize_json_text(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text, flags=re.IGNORECASE).strip()
        text = re.sub(r"```$", "", text).strip()
    return text


def _json_dict_candidates(text: str):
    text = _normalize_json_text(text)
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        original_error = exc
    else:
        yield from _json_value_dict_candidates(value)
        return

    found = False
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _end = decoder.raw_decode(text[match.start() :])
        except json.JSONDecodeError:
            continue
        yielded = False
        for candidate in _json_value_dict_candidates(value):
            found = True
            yielded = True
            yield candidate
        if yielded:
            continue
    if not found:
        raise original_error


def _json_value_dict_candidates(value):
    if isinstance(value, dict):
        yield value
        yield from _wrapped_json_dict_candidates(value)
    elif isinstance(value, list):
        for item in value:
            yield from _json_value_dict_candidates(item)


def _wrapped_json_dict_candidates(value: dict):
    for key in JSON_WRAPPER_KEYS:
        nested = value.get(key)
        if isinstance(nested, dict):
            yield nested
            yield from _wrapped_json_dict_candidates(nested)
        elif isinstance(nested, list):
            yield from _json_value_dict_candidates(nested)
        elif isinstance(nested, str):
            yield from _json_dict_candidates(nested)


def _sanitize_text(value: str) -> str:
    return re.sub(r"�+", "", value).strip()


def sanitize_note_draft(draft: NoteDraft) -> NoteDraft:
    return draft.model_copy(
        update={
            "title": _sanitize_text(draft.title),
            "summary": _sanitize_text(draft.summary),
            "chapters": [
                chapter.model_copy(
                    update={
                        "title": _sanitize_text(chapter.title),
                        "bullets": [_sanitize_text(bullet) for bullet in chapter.bullets],
                        "detail": _sanitize_text(chapter.detail),
                        "quote_times": [_sanitize_text(item) for item in chapter.quote_times],
                    }
                )
                for chapter in draft.chapters
            ],
            "key_moments": [
                moment.model_copy(update={"reason": _sanitize_text(moment.reason)})
                for moment in draft.key_moments
            ],
            "key_takeaways": [_sanitize_text(item) for item in draft.key_takeaways],
            "action_items": [_sanitize_text(item) for item in draft.action_items],
            "markdown_body": _sanitize_text(draft.markdown_body),
        }
    )


def parse_note_draft(text: str) -> NoteDraft:
    try:
        last_error: Exception | None = None
        for candidate in _json_dict_candidates(text):
            try:
                return _validate_note_draft(candidate)
            except Exception as exc:
                last_error = exc
        if last_error:
            raise last_error
        raise ValueError("Model did not return a JSON object.")
    except Exception as exc:
        raise LLMError(f"Model returned invalid note JSON: {exc}") from exc


def _validate_note_draft(payload: dict) -> NoteDraft:
    draft = sanitize_note_draft(NoteDraft.model_validate(payload))
    if draft.recommended_frame_count is not None:
        return draft
    fallback = min(max(len(draft.key_moments), 1), 24)
    return draft.model_copy(update={"recommended_frame_count": fallback})


def make_client(api_key: str, base_url: str) -> OpenAI:
    base_url = base_url.strip()
    if base_url:
        return OpenAI(
            api_key=api_key,
            base_url=base_url,
            timeout=NOTE_MODEL_TIMEOUT_SECONDS,
            max_retries=0,
        )
    return OpenAI(api_key=api_key, timeout=NOTE_MODEL_TIMEOUT_SECONDS, max_retries=0)


def _response_usage_value(response: object, field: str) -> int | None:
    usage = getattr(response, "usage", None)
    value = usage.get(field) if isinstance(usage, dict) else getattr(usage, field, None)
    return value if isinstance(value, int) else None


def _reasoning_tokens(response: object) -> int | None:
    usage = getattr(response, "usage", None)
    details = usage.get("completion_tokens_details") if isinstance(usage, dict) else getattr(
        usage, "completion_tokens_details", None
    )
    value = details.get("reasoning_tokens") if isinstance(details, dict) else getattr(details, "reasoning_tokens", None)
    return value if isinstance(value, int) else None


def _safe_debug_context(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-")
    return safe or "note"


def _find_json_decode_error(exc: BaseException) -> json.JSONDecodeError | None:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, json.JSONDecodeError):
            return current
        current = current.__cause__ or current.__context__
    return None


def _json_error_details(text: str, exc: BaseException) -> dict:
    decode_error = _find_json_decode_error(exc)
    if not decode_error:
        return {}
    start = max(0, decode_error.pos - 300)
    end = min(len(text), decode_error.pos + 300)
    return {
        "json_error_message": decode_error.msg,
        "json_error_line": decode_error.lineno,
        "json_error_column": decode_error.colno,
        "json_error_char": decode_error.pos,
        "error_context": text[start:end],
    }


def _json_retry_instruction(text: str, exc: BaseException) -> str:
    instruction = (
        "The previous answer was not valid against the requested JSON shape. "
        "Return corrected strict JSON only, with no markdown fence."
    )
    details = _json_error_details(text, exc)
    if not details:
        return instruction
    error_context = str(details.get("error_context") or "").strip()
    context_suffix = f" Near: {error_context[:500]}" if error_context else ""
    return (
        f"{instruction} JSON parse error: {details['json_error_message']} "
        f"at line {details['json_error_line']}, column {details['json_error_column']}."
        f"{context_suffix}"
    )


def call_note_model(
    config: NoteGenerationConfig,
    messages: list[dict],
    max_tokens: int | None = None,
    debug_log: TaskDebugLog | None = None,
    debug_context: str = "note",
) -> NoteDraft:
    resolved_max_tokens = (
        min(max_tokens, config.note_max_output_tokens)
        if max_tokens is not None
        else config.note_max_output_tokens
    )
    if config.note_api_protocol != AIProtocol.openai_chat_completions:
        return _call_non_chat_note_model(config, messages, resolved_max_tokens, debug_log, debug_context)
    client = make_client(config.note_api_key, config.note_base_url)
    last_error: Exception | None = None
    working_messages = list(messages)
    use_response_format = True
    attempt_max_tokens = resolved_max_tokens
    for attempt in range(1, 3):
        if debug_log:
            debug_log.event(
                "note_model_call",
                "requesting",
                context=debug_context,
                attempt=attempt,
                note_base_url=config.note_base_url,
                note_model=config.note_model,
                message_count=len(working_messages),
                message_chars=sum(len(str(message.get("content") or "")) for message in working_messages),
                max_tokens=attempt_max_tokens,
                context_window_tokens=config.note_context_window_tokens,
                input_budget_tokens=note_input_budget_tokens(config),
                thinking_disabled=not config.note_thinking_enabled,
            )
        while True:
            request_kwargs = {
                "model": config.note_model,
                "messages": working_messages,
                "temperature": 0.2,
                "max_tokens": attempt_max_tokens,
            }
            if use_response_format:
                request_kwargs["response_format"] = {"type": "json_object"}
            if not config.note_thinking_enabled:
                request_kwargs["reasoning_effort"] = "none"
            try:
                response = client.chat.completions.create(**request_kwargs)
                break
            except BadRequestError as exc:
                if debug_log:
                    _log_note_api_error(debug_log, debug_context, attempt, exc)
                if _is_content_policy_rejection(exc):
                    raise LLMError(str(exc)) from exc
                if use_response_format and _is_response_format_unsupported(exc):
                    use_response_format = False
                    if debug_log:
                        debug_log.event(
                            "note_model_call",
                            "response_format_fallback",
                            context=debug_context,
                            attempt=attempt,
                            reason=str(exc),
                        )
                    continue
                raise
            except OpenAIError as exc:
                if debug_log:
                    _log_note_api_error(debug_log, debug_context, attempt, exc)
                raise
        choice = response.choices[0]
        message = choice.message
        text = message.content or ""
        reasoning_content = getattr(message, "reasoning_content", None) or ""
        finish_reason = getattr(choice, "finish_reason", None)
        response_file = ""
        if debug_log:
            response_file = f"{_safe_debug_context(debug_context)}-model-response-attempt-{attempt}.txt"
            debug_log.write_debug_text(response_file, text)
            debug_log.event(
                "note_model_call",
                "response_received",
                context=debug_context,
                attempt=attempt,
                response_file=f"debug/{response_file}",
                response_length=len(text),
                reasoning_content_length=len(str(reasoning_content)),
                finish_reason=finish_reason,
                prompt_tokens=_response_usage_value(response, "prompt_tokens"),
                completion_tokens=_response_usage_value(response, "completion_tokens"),
                reasoning_tokens=_reasoning_tokens(response),
            )
        if isinstance(finish_reason, str) and finish_reason.casefold() == "content_filter":
            raise LLMError("Model response was filtered by content policy (finish_reason=content_filter).")
        try:
            return parse_note_draft(text)
        except LLMError as exc:
            last_error = exc
            if debug_log:
                debug_log.event(
                    "note_model_call",
                    "invalid_json",
                    context=debug_context,
                    attempt=attempt,
                    response_file=f"debug/{response_file}" if response_file else "",
                    response_length=len(text),
                    error=str(exc),
                    **_json_error_details(text, exc),
                )
            working_messages.append({"role": "assistant", "content": text})
            working_messages.append(
                {
                    "role": "user",
                    "content": _json_retry_instruction(text, exc),
                }
            )
            if isinstance(finish_reason, str) and finish_reason.casefold() == "length" and attempt < 2:
                next_max_tokens = max(
                    attempt_max_tokens,
                    min(
                        attempt_max_tokens * 2,
                        MAX_TRUNCATION_RETRY_TOKENS,
                        config.note_max_output_tokens,
                    ),
                )
                if next_max_tokens > attempt_max_tokens:
                    if debug_log:
                        debug_log.event(
                            "note_model_call",
                            "truncation_retry",
                            context=debug_context,
                            attempt=attempt,
                            previous_max_tokens=attempt_max_tokens,
                            next_max_tokens=next_max_tokens,
                        )
                    attempt_max_tokens = next_max_tokens
    if debug_log:
        debug_log.event("note_model_call", "failed", context=debug_context, error=str(last_error or "unknown"))
    raise LLMError(str(last_error) if last_error else "The model did not return a valid note draft.")


def _call_non_chat_note_model(
    config: NoteGenerationConfig,
    messages: list[dict],
    max_tokens: int,
    debug_log: TaskDebugLog | None,
    debug_context: str,
) -> NoteDraft:
    last_error: Exception | None = None
    working_messages = list(messages)
    for attempt in range(1, 3):
        if debug_log:
            debug_log.event(
                "note_model_call",
                "requesting",
                context=debug_context,
                attempt=attempt,
                note_api_protocol=config.note_api_protocol.value,
                note_base_url=config.note_base_url,
                note_model=config.note_model,
                message_count=len(working_messages),
                max_tokens=max_tokens,
            )
        try:
            text = request_json_text(
                protocol=config.note_api_protocol,
                api_key=config.note_api_key,
                base_url=config.note_base_url,
                model=config.note_model,
                messages=working_messages,
                max_tokens=max_tokens,
                thinking_enabled=config.note_thinking_enabled,
            )
        except AIProtocolError as exc:
            if debug_log:
                debug_log.event(
                    "note_model_call",
                    "api_error",
                    context=debug_context,
                    attempt=attempt,
                    exception_type=type(exc).__name__,
                    exception_message=str(exc),
                )
            raise LLMRequestError(str(exc)) from exc
        response_file = ""
        if debug_log:
            response_file = f"{_safe_debug_context(debug_context)}-model-response-attempt-{attempt}.txt"
            debug_log.write_debug_text(response_file, text)
            debug_log.event(
                "note_model_call",
                "response_received",
                context=debug_context,
                attempt=attempt,
                response_file=f"debug/{response_file}",
                response_length=len(text),
            )
        try:
            return parse_note_draft(text)
        except LLMError as exc:
            last_error = exc
            working_messages.append({"role": "assistant", "content": text})
            working_messages.append({"role": "user", "content": _json_retry_instruction(text, exc)})
    raise LLMError(str(last_error) if last_error else "The model did not return a valid note draft.")


def call_json_model(config: NoteGenerationConfig, messages: list[dict], max_tokens: int | None = None) -> dict:
    max_tokens = min(max_tokens, config.note_max_output_tokens) if max_tokens is not None else config.note_max_output_tokens
    if config.note_api_protocol != AIProtocol.openai_chat_completions:
        try:
            text = request_json_text(
                protocol=config.note_api_protocol,
                api_key=config.note_api_key,
                base_url=config.note_base_url,
                model=config.note_model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=0.1,
                thinking_enabled=config.note_thinking_enabled,
            )
            return extract_json(text)
        except AIProtocolError as exc:
            raise LLMError(str(exc)) from exc
        except Exception as exc:
            raise LLMError(f"Model returned invalid correction JSON: {exc}") from exc
    client = make_client(config.note_api_key, config.note_base_url)
    request_kwargs = {
        "model": config.note_model,
        "messages": messages,
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    if not config.note_thinking_enabled:
        request_kwargs["reasoning_effort"] = "none"
    try:
        response = client.chat.completions.create(**request_kwargs)
    except BadRequestError as exc:
        if not _is_response_format_unsupported(exc):
            raise
        request_kwargs.pop("response_format", None)
        response = client.chat.completions.create(**request_kwargs)
    text = response.choices[0].message.content or ""
    try:
        return extract_json(text)
    except Exception as exc:
        raise LLMError(f"Model returned invalid correction JSON: {exc}") from exc


def generate_note_draft(
    config: NoteGenerationConfig,
    duration: float | None,
    segments: list[TranscriptSegment],
    debug_log: TaskDebugLog | None = None,
) -> NoteDraft:
    system_prompt = NOTE_SYSTEM_PROMPT
    user_prompt = build_transcript_prompt(
        config.original_filename,
        duration,
        config.note_language.value,
        config.frame_limit,
        segments,
        note_style=config.note_style.value,
        extras=config.extras,
    )
    prompt_tokens = estimate_prompt_tokens(system_prompt) + estimate_prompt_tokens(user_prompt)
    if prompt_tokens > note_input_budget_tokens(config):
        if debug_log:
            return generate_chunked_note_draft(config, duration, segments, system_prompt, debug_log=debug_log)
        return generate_chunked_note_draft(config, duration, segments, system_prompt)

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    if debug_log:
        draft = call_note_model(
            config,
            messages,
            max_tokens=config.note_max_output_tokens,
            debug_log=debug_log,
            debug_context="note",
        )
    else:
        draft = call_note_model(config, messages, max_tokens=config.note_max_output_tokens)
    return anchor_note_draft_to_segments(draft, segments, duration)


def generate_chunked_note_draft(
    config: NoteGenerationConfig,
    duration: float | None,
    segments: list[TranscriptSegment],
    system_prompt: str,
    debug_log: TaskDebugLog | None = None,
) -> NoteDraft:
    draft, _results = generate_chunked_note_draft_with_chunks(
        config, duration, segments, system_prompt, debug_log=debug_log
    )
    return draft



def generate_chunked_note_draft_with_chunks(
    config: NoteGenerationConfig,
    duration: float | None,
    segments: list[TranscriptSegment],
    system_prompt: str,
    debug_log: TaskDebugLog | None = None,
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[NoteDraft, list[NoteChunkResult]]:
    """Return the final draft and every retry leaf with its source and status."""
    chunk_token_budget = note_chunk_transcript_budget_tokens(config)
    chunks = chunk_segments(segments, max_chars=chunk_token_budget * 4, max_tokens=chunk_token_budget)
    def check_cancelled() -> None:
        if is_cancelled and is_cancelled():
            raise LLMError("Note generation was cancelled.")

    def generate_chunk(index: int, prior_context: str) -> list[NoteChunkResult]:
        try:
            with processing_resources.acquire(ProcessingResource.note_map, is_cancelled=is_cancelled):
                check_cancelled()
                return _transcribe_note_chunk_with_retry(
                    config=config,
                    duration=duration,
                    system_prompt=system_prompt,
                    chunk=chunks[index],
                    chunk_index=index + 1,
                    chunk_count=len(chunks),
                    prior_context=prior_context,
                    adjacent_context=build_adjacent_transcript_context(chunks, index),
                    debug_log=debug_log,
                    is_cancelled=is_cancelled,
                )
        except ResourceWaitCancelled as exc:
            raise LLMError("Note generation was cancelled.") from exc

    check_cancelled()
    results = generate_chunk(0, "") if chunks else []
    if len(chunks) > 1:
        with ThreadPoolExecutor(max_workers=NOTE_CHUNK_WORKERS) as pool:
            for start in range(1, len(chunks), NOTE_CHUNK_WORKERS):
                check_cancelled()
                prior_context = _build_prior_context([result.draft for result in results])
                batch = [
                    pool.submit(copy_context().run, generate_chunk, index, prior_context)
                    for index in range(start, min(start + NOTE_CHUNK_WORKERS, len(chunks)))
                ]
                for future in batch:
                    results.extend(future.result())
    check_cancelled()
    for result in results:
        result.draft = anchor_note_draft_to_segments(result.draft, result.segments, duration)
    chunk_drafts = [result.draft for result in results]
    if len(chunk_drafts) == 1 and results[0].status == "succeeded":
        return chunk_drafts[0], results
    if debug_log:
        reduced = reduce_note_drafts(config, duration, chunk_drafts, system_prompt, debug_log=debug_log)
    else:
        reduced = reduce_note_drafts(config, duration, chunk_drafts, system_prompt)
    return anchor_note_draft_to_segments(reduced, segments, duration), results


def _build_prior_context(completed_drafts: list[NoteDraft]) -> str:
    """Build a compact summary of earlier chunk outputs for context continuity."""
    if not completed_drafts:
        return ""
    lines: list[str] = []
    for draft in completed_drafts:
        title = (draft.title or "").strip()[:MAX_PRIOR_CONTEXT_TITLE_CHARS]
        summary = (draft.summary or "").strip()
        parts: list[str] = []
        if summary:
            parts.append(f"summary: {summary[:200]}")
        takeaways = [item.strip()[:120] for item in draft.key_takeaways[:3] if item.strip()]
        if takeaways:
            parts.append(f"takeaways: {'; '.join(takeaways)}")
        action_items = [item.strip()[:120] for item in draft.action_items[:3] if item.strip()]
        if action_items:
            parts.append(f"actions: {'; '.join(action_items)}")
        if parts:
            lines.append(f"- {title or 'Previous chunk'}: {' | '.join(parts)}")
    selected: list[str] = []
    total = 0
    for line in reversed(lines):
        extra = len(line) + (1 if selected else 0)
        if selected and total + extra > MAX_PRIOR_CONTEXT_CHARS:
            break
        selected.append(line)
        total += extra
    selected.reverse()
    return "\n".join(selected)


def _transcribe_note_chunk_with_retry(
    *,
    config: NoteGenerationConfig,
    duration: float | None,
    system_prompt: str,
    chunk: list[TranscriptSegment],
    chunk_index: int,
    chunk_count: int,
    prior_context: str = "",
    adjacent_context: str = "",
    debug_log: TaskDebugLog | None = None,
    debug_suffix: str = "",
    is_cancelled: Callable[[], bool] | None = None,
) -> list[NoteChunkResult]:
    """Transcribe one chunk; on failure, binary-split and retry each half.

    Content moderation rejections are often triggered by a few sentences.
    Splitting the chunk into halves lets the clean half through while
    keeping the offending half isolated.
    """
    if is_cancelled and is_cancelled():
        raise LLMError("Note generation was cancelled.")
    debug_context = f"note-chunk-{chunk_index}-of-{chunk_count}{debug_suffix}"
    kwargs: dict[str, object] = {"max_tokens": config.note_max_output_tokens}
    if debug_log:
        kwargs["debug_log"] = debug_log
        kwargs["debug_context"] = debug_context
    try:
        chunk_prompt = build_chunk_prompt(
            config.original_filename,
            duration,
            config.note_language.value,
            config.frame_limit,
            chunk_index,
            chunk_count,
            chunk,
            note_style=config.note_style.value,
            extras=config.extras,
            prior_context=prior_context,
            adjacent_context=adjacent_context,
        )
        return [
            NoteChunkResult(
                segments=chunk,
                draft=call_note_model(
                    config,
                    [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": chunk_prompt},
                    ],
                    **kwargs,
                ),
            )
        ]
    except LLMRequestError:
        raise
    except LLMError as exc:
        if len(chunk) >= MIN_CHUNK_SEGMENTS_FOR_BINARY_RETRY * 2:
            if debug_log:
                debug_log.event(
                    "generate_chunked_note_draft",
                    "binary_split_retry",
                    context=debug_context,
                    segment_count=len(chunk),
                    error=str(exc),
                )
            midpoint = len(chunk) // 2
            left = chunk[:midpoint]
            right = chunk[midpoint:]
            results: list[NoteChunkResult] = []
            left_results = _transcribe_note_chunk_with_retry(
                config=config,
                duration=duration,
                system_prompt=system_prompt,
                chunk=left,
                chunk_index=chunk_index,
                chunk_count=chunk_count,
                prior_context=prior_context,
                adjacent_context=adjacent_context,
                debug_log=debug_log,
                debug_suffix=f"{debug_suffix}-left",
                is_cancelled=is_cancelled,
            )
            results.extend(left_results)
            right_prior_context = "\n".join(
                item for item in (prior_context, _build_prior_context([result.draft for result in left_results])) if item
            )
            results.extend(
                _transcribe_note_chunk_with_retry(
                    config=config,
                    duration=duration,
                    system_prompt=system_prompt,
                    chunk=right,
                    chunk_index=chunk_index,
                    chunk_count=chunk_count,
                    prior_context=right_prior_context,
                adjacent_context=adjacent_context,
                    debug_log=debug_log,
                    debug_suffix=f"{debug_suffix}-right",
                    is_cancelled=is_cancelled,
                )
            )
            return results
        if debug_log:
            debug_log.event(
                "generate_chunked_note_draft",
                "fallback_to_skipped_chunk",
                context=debug_context,
                chunk_index=chunk_index,
                segment_count=len(chunk),
                error=str(exc),
            )
        return [
            NoteChunkResult(
                segments=chunk,
                draft=fallback_note_draft_from_chunk(
                    chunk_index,
                    chunk_count,
                    chunk,
                    config.note_language.value,
                    failure_reason=str(exc),
                ),
                status="skipped",
            )
        ]


def fallback_note_draft_from_chunk(
    chunk_index: int,
    chunk_count: int,
    segments: list[TranscriptSegment],
    note_language: str = NoteLanguage.en.value,
    failure_reason: str = "",
) -> NoteDraft:
    use_chinese = note_language == NoteLanguage.zh.value or (
        note_language == NoteLanguage.follow.value and any(re.search(r"[\u4e00-\u9fff]", segment.text) for segment in segments)
    )
    title = f"转写分块 {chunk_index}/{chunk_count}" if use_chinese else f"Transcript chunk {chunk_index} of {chunk_count}"
    if not segments:
        return NoteDraft(title=title, summary="")

    start_time = segments[0].start
    end_time = segments[-1].end
    time_range = f"{seconds_to_hhmmss(start_time)} - {seconds_to_hhmmss(end_time)}"
    reason = _summarize_fallback_failure_reason(failure_reason)
    if use_chinese:
        summary = f"分块 {chunk_index}/{chunk_count}（{time_range}）已跳过，因为笔记模型拒绝了这段内容。"
        if reason:
            summary += f"原因：{reason}。"
    else:
        summary = f"Chunk {chunk_index}/{chunk_count} ({time_range}) was skipped because the note model rejected it."
        if reason:
            summary += f" Reason: {reason}."
    markdown_body = _fallback_transcript_excerpt(segments, use_chinese=use_chinese)
    return NoteDraft(
        title=title,
        summary=summary,
        chapters=[],
        key_moments=[],
        recommended_frame_count=1,
        key_takeaways=[],
        action_items=[],
        markdown_body=markdown_body,
    )


def _summarize_fallback_failure_reason(reason: str) -> str:
    reason = re.sub(r"\s+", " ", _sanitize_text(reason)).strip()
    if len(reason) > 180:
        return f"{reason[:177]}..."
    return reason


def _fallback_transcript_excerpt(segments: list[TranscriptSegment], *, use_chinese: bool) -> str:
    heading = "## 原转录摘录" if use_chinese else "## Transcript excerpt"
    lines = []
    for segment in segments[:6]:
        text = _sanitize_text(segment.text)
        if len(text) > 180:
            text = f"{text[:177]}..."
        lines.append(f"- [{seconds_to_hhmmss(segment.start)} - {seconds_to_hhmmss(segment.end)}] {text}")
    if len(segments) > 6:
        remaining = len(segments) - 6
        lines.append(f"- ... 还有 {remaining} 段转录未展开" if use_chinese else f"- ... {remaining} more transcript segments omitted")
    return "\n".join([heading, *lines])


def reduce_note_drafts(
    config: NoteGenerationConfig,
    duration: float | None,
    partials: list[NoteDraft],
    system_prompt: str,
    debug_log: TaskDebugLog | None = None,
) -> NoteDraft:
    reduce_prompt = build_reduce_prompt(config, duration, partials)
    input_budget = note_input_budget_tokens(config)
    compact = estimate_prompt_tokens(system_prompt) + estimate_prompt_tokens(reduce_prompt) > input_budget
    if compact:
        reduce_prompt = build_reduce_prompt(config, duration, partials, compact=True)
    if estimate_prompt_tokens(system_prompt) + estimate_prompt_tokens(reduce_prompt) > input_budget:
        if debug_log:
            debug_log.event(
                "reduce_note_drafts",
                "fallback_to_deterministic_merge",
                partial_count=len(partials),
                error="Compact reduce prompt exceeds configured model context window.",
            )
        return merge_partial_note_drafts(config, partials)
    kwargs = {"max_tokens": config.note_max_output_tokens}
    if debug_log:
        kwargs["debug_log"] = debug_log
        kwargs["debug_context"] = "note-reduce"
    try:
        reduced = call_note_model(
            config,
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": reduce_prompt},
            ],
            **kwargs,
        )
    except LLMError as exc:
        if debug_log:
            debug_log.event(
                "reduce_note_drafts",
                "fallback_to_deterministic_merge",
                partial_count=len(partials),
                error=str(exc),
            )
        return merge_partial_note_drafts(config, partials)

    source_chapters = [chapter for draft in partials for chapter in draft.chapters]
    missing_coverage = any(
        not any(
            final.start_time <= (source.start_time + source.end_time) / 2 <= final.end_time
            for final in reduced.chapters
        )
        for source in source_chapters
    )
    if compact or missing_coverage:
        if debug_log:
            debug_log.event(
                "reduce_note_drafts", "preserving_source_chapters",
                compact=compact, missing_coverage=missing_coverage,
            )
        source = merge_partial_note_drafts(config, partials)
        reduced = reduced.model_copy(update={
            "chapters": source.chapters,
            "key_moments": source.key_moments,
            "recommended_frame_count": source.recommended_frame_count,
            "markdown_body": source.markdown_body or reduced.markdown_body,
        })
    else:
        key_moments = {
            (moment.segment_id or round(moment.time, 3)): moment for moment in reduced.key_moments
        }
        for partial in partials:
            for moment in partial.key_moments:
                key = moment.segment_id or round(moment.time, 3)
                key_moments[key] = moment.model_copy(update={"chapter_index": None})
        reduced = reduced.model_copy(update={"key_moments": list(key_moments.values())})
    return reduced


def merge_partial_note_drafts(config: NoteGenerationConfig, partials: list[NoteDraft]) -> NoteDraft:
    frame_limit = max(1, min(config.frame_limit, 24))
    if not partials:
        return NoteDraft(
            title=config.original_filename,
            summary="",
            recommended_frame_count=1,
        )

    chapters = []
    key_moments = []
    summaries: list[str] = []
    takeaways: list[str] = []
    action_items: list[str] = []
    markdown_parts: list[str] = []

    for draft in partials:
        if draft.summary.strip():
            summaries.append(draft.summary.strip())
        chapter_offset = len(chapters)
        chapters.extend(draft.chapters)
        for moment in draft.key_moments:
            chapter_index = moment.chapter_index
            if chapter_index is not None:
                chapter_index += chapter_offset
            key_moments.append(moment.model_copy(update={"chapter_index": chapter_index}))
        takeaways.extend(draft.key_takeaways)
        action_items.extend(draft.action_items)
        if draft.markdown_body.strip():
            markdown_parts.append(draft.markdown_body.strip())

    title = next((draft.title.strip() for draft in partials if draft.title.strip()), config.original_filename)
    summary = "\n\n".join(_dedupe_text(summaries))
    recommended_frame_count = min(max(len(key_moments), 1), frame_limit)
    return NoteDraft(
        title=title,
        summary=summary,
        chapters=chapters,
        key_moments=key_moments,
        recommended_frame_count=recommended_frame_count,
        key_takeaways=_dedupe_text(takeaways, MAX_FALLBACK_LIST_ITEMS),
        action_items=_dedupe_text(action_items, MAX_FALLBACK_LIST_ITEMS),
        markdown_body="\n\n".join(_dedupe_text(markdown_parts)),
    )


def _dedupe_text(items: list[str], limit: int | None = None) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        cleaned = item.strip()
        if not cleaned:
            continue
        fingerprint = re.sub(r"\s+", " ", cleaned).casefold()
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        result.append(cleaned)
        if limit is not None and len(result) >= limit:
            break
    return result


def build_adjacent_transcript_context(chunks: list[list[TranscriptSegment]], index: int) -> str:
    parts: list[str] = []
    if index > 0:
        tail = render_transcript_lines(chunks[index - 1][-4:])
        parts.append("Previous chunk:\n" + "\n".join(tail)[-1200:])
    if index + 1 < len(chunks):
        head = render_transcript_lines(chunks[index + 1][:4])
        parts.append("Next chunk:\n" + "\n".join(head)[:1200])
    return "\n\n".join(parts)


def build_chunk_prompt(
    original_filename: str,
    duration: float | None,
    note_language: str,
    frame_limit: int,
    chunk_index: int,
    chunk_count: int,
    segments: list[TranscriptSegment],
    note_style: str = NoteStyle.detailed.value,
    extras: str = "",
    prior_context: str = "",
    adjacent_context: str = "",
) -> str:
    transcript = "\n".join(render_transcript_lines(segments))
    duration_text = seconds_to_hhmmss(duration or 0) if duration else "unknown"
    style_guidance = build_style_guidance(note_style, extras)
    per_chunk_moments = max(3, frame_limit) if chunk_count == 1 else 3
    context_block = (
        f"\nPrior context (summaries, takeaways, and actions from earlier chunks):\n{prior_context}\n"
        if prior_context
        else ""
    )
    adjacent_context_block = (
        f"\nAdjacent context for continuity:\n{adjacent_context}\n"
        if adjacent_context
        else ""
    )
    return f"""
Video filename: {original_filename}
Video duration: {duration_text}
Transcript chunk: {chunk_index} of {chunk_count}
Target note language: {note_language}
{style_guidance}
{context_block}
{adjacent_context_block}

Create professional notes for only this transcript chunk, following the requested level of detail.
Do not repeat content already covered in prior context. Build on it instead.
Use adjacent context only to keep continuity. Base chapter boundaries, quotes, and visual cues on this chunk.
Choose at most {per_chunk_moments} key moments.
{VISUAL_ANCHOR_INSTRUCTION}
{TIMESTAMP_FIELD_INSTRUCTION}

Transcript with timestamps:
{transcript}

{NOTE_SCHEMA_DESCRIPTION}
""".strip()


def build_reduce_prompt(
    config: NoteGenerationConfig,
    duration: float | None,
    chunk_drafts: list[NoteDraft],
    compact: bool = False,
) -> str:
    duration_text = seconds_to_hhmmss(duration or 0) if duration else "unknown"
    if compact:
        partials = [compact_note_draft(draft) for draft in chunk_drafts]
    else:
        partials = [draft.model_dump() for draft in chunk_drafts]
    style_guidance = build_style_guidance(config.note_style.value, config.extras)
    return f"""
Video filename: {config.original_filename}
Video duration: {duration_text}
Target note language: {config.note_language.value}
{style_guidance}
Maximum final key moments: {config.frame_limit}

The full transcript was processed in chunks to avoid wasting tokens. Merge these partial notes into one coherent final video note.
Remove duplicate points. Merge only adjacent chapters that teach the same topic. Keep their teaching span,
quotes, and visual cues together and preserve only the strongest cues.
Cover the beginning, middle, and end. Preserve technical details and keep any labeled corrections or supplements
distinct from source claims.
{TIMESTAMP_FIELD_INSTRUCTION}

Partial notes JSON:
{json.dumps(partials, ensure_ascii=False)}

{NOTE_SCHEMA_DESCRIPTION}
""".strip()


def compact_note_draft(draft: NoteDraft) -> dict:
    return {
        "title": draft.title[:120],
        "summary": draft.summary[:800],
        "chapters": [
            {
                "title": chapter.title[:120],
                "start_time": chapter.start_time,
                "end_time": chapter.end_time,
                "start_segment_id": chapter.start_segment_id,
                "end_segment_id": chapter.end_segment_id,
                "bullets": [bullet[:220] for bullet in chapter.bullets[:5]],
                "detail": chapter.detail[:500],
                "quote_times": [quote_time[:80] for quote_time in chapter.quote_times[:3]],
            }
            for chapter in draft.chapters[:10]
        ],
        "key_moments": [
            {
                "time": moment.time,
                "segment_id": moment.segment_id,
                "reason": moment.reason[:160],
                "chapter_index": moment.chapter_index,
            }
            for moment in draft.key_moments[:5]
        ],
        "key_takeaways": [item[:220] for item in draft.key_takeaways[:8]],
        "action_items": [item[:220] for item in draft.action_items[:8]],
        "markdown_body": _compact_markdown_body(draft.markdown_body),
    }


def _compact_markdown_body(markdown_body: str) -> str:
    compact_lines = []
    for line in markdown_body.splitlines()[:MAX_COMPACT_MARKDOWN_LINES]:
        stripped = line.strip()
        if len(stripped) > MAX_COMPACT_MARKDOWN_LINE_CHARS:
            stripped = f"{stripped[: MAX_COMPACT_MARKDOWN_LINE_CHARS - 3]}..."
        if stripped:
            compact_lines.append(stripped)
    return "\n".join(compact_lines)
