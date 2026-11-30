from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .atomic_io import atomic_write_json
from .llm import LLMError, call_json_model
from .models import (
    NoteGenerationConfig,
    TranscriptCorrectionPreview,
    TranscriptCorrectionSegment,
    TranscriptSegment,
)
from .subtitles import transcript_segments_from_payload, write_subtitle_files
from .time_utils import seconds_to_hhmmss


TRANSCRIPT_ORIGINAL = "transcript.json"
TRANSCRIPT_CORRECTED_PENDING = "transcript.corrected.pending.json"
TRANSCRIPT_CORRECTED = "transcript.corrected.json"


class TranscriptCorrectionError(RuntimeError):
    pass


MAX_CORRECTED_TEXT_CHARS = 600
MAX_CORRECTION_EXPANSION_RATIO = 3.0
MAX_CORRECTION_EXPANSION_CHARS = 80
CORRECTION_WRAPPER_KEYS = ("data", "result", "output", "corrections")


def load_original_segments(job_dir: Path) -> list[TranscriptSegment]:
    transcript_path = job_dir / TRANSCRIPT_ORIGINAL
    if not transcript_path.exists():
        raise FileNotFoundError("Transcript is not ready. Run the full job first.")
    try:
        payload = json.loads(transcript_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscriptCorrectionError(f"Transcript cannot be read: {exc}") from exc
    segments = transcript_segments_from_payload(payload)
    if not segments:
        raise TranscriptCorrectionError("Transcript has no usable segments.")
    return segments


def load_preferred_transcript_payload(job_dir: Path) -> dict:
    corrected_path = job_dir / TRANSCRIPT_CORRECTED
    transcript_path = corrected_path if corrected_path.exists() else job_dir / TRANSCRIPT_ORIGINAL
    if not transcript_path.exists():
        raise FileNotFoundError("Cannot regenerate notes because transcript.json is missing.")
    try:
        return json.loads(transcript_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscriptCorrectionError(f"Transcript cannot be read: {exc}") from exc


def correct_transcript_segments(
    config: NoteGenerationConfig,
    segments: list[TranscriptSegment],
    instructions: str = "",
) -> list[dict]:
    transcript_lines = [
        f"{index}. [{seconds_to_hhmmss(segment.start)} - {seconds_to_hhmmss(segment.end)}] {segment.text}"
        for index, segment in enumerate(segments)
    ]
    extra = instructions.strip()
    user_prompt = f"""
You are correcting speech-to-text transcript terminology.

Rules:
- Return strict JSON only.
- Preserve the number of segments exactly.
- Preserve every index exactly.
- Do not change timestamps.
- Only correct segment text.
- Fix proper nouns, product names, English terms, acronyms, obvious homophones, and typos.
- Do not summarize, expand, or add facts.
- If unsure, keep the original text.

Additional user terminology guidance:
{extra or "None"}

Input segments:
{chr(10).join(transcript_lines)}

Return JSON in this shape:
{{
  "segments": [
    {{"index": 0, "text": "corrected text"}}
  ]
}}
""".strip()
    payload = call_json_model(
        config,
        [
            {
                "role": "system",
                "content": "You correct transcript text conservatively and return strict JSON.",
            },
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=4000,
    )
    corrections = _find_correction_segments(payload)
    if corrections is None:
        raise TranscriptCorrectionError("Model correction response is missing segments.")
    return corrections


def _find_correction_segments(payload: dict) -> list[dict] | None:
    candidates = [payload]
    for candidate in candidates:
        segments = candidate.get("segments")
        if isinstance(segments, list):
            return segments
        for key in CORRECTION_WRAPPER_KEYS:
            nested = candidate.get(key)
            if key == "corrections" and isinstance(nested, list):
                return nested
            if isinstance(nested, dict):
                candidates.append(nested)
            elif isinstance(nested, str):
                nested_payload = _parse_json_object(nested)
                if nested_payload is not None:
                    candidates.append(nested_payload)
    return None


def _parse_json_object(text: str) -> dict | None:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def build_correction_preview(
    original_segments: list[TranscriptSegment],
    corrected_segments: list[TranscriptSegment],
) -> TranscriptCorrectionPreview:
    if len(original_segments) != len(corrected_segments):
        raise TranscriptCorrectionError("Model correction segment count does not match the transcript.")
    preview_segments: list[TranscriptCorrectionSegment] = []
    for index, (original, corrected) in enumerate(zip(original_segments, corrected_segments)):
        corrected_text = corrected.text.strip() or original.text
        changed = original.text.strip() != corrected_text
        preview_segments.append(
            TranscriptCorrectionSegment(
                index=index,
                start=original.start,
                end=original.end,
                original_text=original.text,
                corrected_text=corrected_text,
                changed=changed,
            )
        )
    return TranscriptCorrectionPreview(
        changed_count=sum(1 for segment in preview_segments if segment.changed),
        segments=preview_segments,
    )


def create_transcript_correction(
    job_dir: Path,
    config: NoteGenerationConfig,
    instructions: str = "",
) -> TranscriptCorrectionPreview:
    original_segments = load_original_segments(job_dir)
    corrections = correct_transcript_segments(config, original_segments, instructions)
    corrected_segments = normalize_corrections(original_segments, corrections)
    payload = transcript_payload_from_segments(corrected_segments)
    payload["source_sha256"] = _source_fingerprint(original_segments)
    preview = build_correction_preview(original_segments, corrected_segments)
    atomic_write_json(job_dir / TRANSCRIPT_CORRECTED_PENDING, payload)
    return preview


def apply_pending_transcript_correction(job_dir: Path) -> TranscriptCorrectionPreview:
    pending_path = job_dir / TRANSCRIPT_CORRECTED_PENDING
    if not pending_path.exists():
        raise FileNotFoundError("No pending transcript correction is available.")
    try:
        pending_payload = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise TranscriptCorrectionError(f"Pending transcript correction cannot be read: {exc}") from exc
    original_segments = load_original_segments(job_dir)
    source_sha256 = pending_payload.get("source_sha256") if isinstance(pending_payload, dict) else None
    if source_sha256 and source_sha256 != _source_fingerprint(original_segments):
        raise TranscriptCorrectionError("The transcript changed. Generate a new correction preview.")
    corrected_segments = transcript_segments_from_payload(pending_payload)
    preview = build_correction_preview(original_segments, corrected_segments)
    if any(
        (original.start, original.end) != (corrected.start, corrected.end)
        for original, corrected in zip(original_segments, corrected_segments)
    ):
        raise TranscriptCorrectionError("The transcript timestamps changed. Generate a new correction preview.")
    atomic_write_json(job_dir / TRANSCRIPT_CORRECTED, transcript_payload_from_segments(corrected_segments))
    write_subtitle_files(corrected_segments, job_dir)
    return preview


def _source_fingerprint(segments: list[TranscriptSegment]) -> str:
    payload = transcript_payload_from_segments(segments)
    canonical = json.dumps(payload["segments"], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_corrections(
    original_segments: list[TranscriptSegment],
    corrections: list[dict],
) -> list[TranscriptSegment]:
    if len(corrections) != len(original_segments):
        raise TranscriptCorrectionError("Model correction segment count does not match the transcript.")
    by_index: dict[int, Any] = {}
    for item in corrections:
        if not isinstance(item, dict) or "index" not in item:
            raise TranscriptCorrectionError("Model correction response has an invalid segment.")
        try:
            index = int(item["index"])
        except (TypeError, ValueError) as exc:
            raise TranscriptCorrectionError("Model correction response has an invalid segment index.") from exc
        if index in by_index:
            raise TranscriptCorrectionError("Model correction response contains duplicate segment indexes.")
        by_index[index] = item
    corrected: list[TranscriptSegment] = []
    for index, original in enumerate(original_segments):
        item = by_index.get(index)
        if item is None:
            raise TranscriptCorrectionError("Model correction response is missing a segment index.")
        corrected_text = str(item.get("text", "")).strip() or original.text
        validate_corrected_text(original.text, corrected_text)
        corrected.append(TranscriptSegment(start=original.start, end=original.end, text=corrected_text))
    return corrected


def validate_corrected_text(original_text: str, corrected_text: str) -> None:
    if "\n" in corrected_text or "\r" in corrected_text:
        raise TranscriptCorrectionError("Model correction response must keep each segment on one line.")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", corrected_text):
        raise TranscriptCorrectionError("Model correction response contains control characters.")
    if len(corrected_text) > MAX_CORRECTED_TEXT_CHARS:
        raise TranscriptCorrectionError("Model correction response is too long for a subtitle segment.")
    original_len = max(len(original_text.strip()), 1)
    expansion_limit = max(
        int(original_len * MAX_CORRECTION_EXPANSION_RATIO),
        original_len + MAX_CORRECTION_EXPANSION_CHARS,
    )
    if len(corrected_text) > expansion_limit:
        raise TranscriptCorrectionError("Model correction appears to expand the subtitle instead of correcting it.")


def transcript_payload_from_segments(segments: list[TranscriptSegment]) -> dict:
    return {
        "text": " ".join(segment.text for segment in segments).strip(),
        "segments": [
            {
                "start": segment.start,
                "end": segment.end,
                "text": segment.text,
            }
            for segment in segments
        ],
    }
