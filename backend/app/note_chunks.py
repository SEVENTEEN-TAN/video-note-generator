from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field

from .atomic_io import atomic_write_json
from .llm import (
    NoteChunkResult,
    anchor_note_draft_to_segments,
    build_adjacent_transcript_context,
    build_chunk_prompt,
    build_compact_segment_aliases,
    call_note_model,
    expand_segment_aliases,
    generate_note_draft,
    reduce_note_drafts,
    _build_prior_context,
)
from .models import NoteDraft, NoteGenerationConfig, TranscriptSegment


CHUNKS_DIR_NAME = "note_chunks"
CHUNK_INDEX_NAME = "index.json"


class NoteChunkMeta(BaseModel):
    id: str
    index: int
    total: int
    label: str
    start_time: float
    end_time: float
    segment_start: int
    segment_end: int
    status: str = "succeeded"
    title: str = ""


class NoteChunkIndex(BaseModel):
    chunks: list[NoteChunkMeta] = Field(default_factory=list)
    total_segments: int = 0


def chunks_dir(job_dir: Path) -> Path:
    return job_dir / CHUNKS_DIR_NAME


def chunk_index_path(job_dir: Path) -> Path:
    return chunks_dir(job_dir) / CHUNK_INDEX_NAME


def save_note_chunks(
    job_dir: Path,
    segments: list[TranscriptSegment],
    results: list[NoteChunkResult],
) -> NoteChunkIndex:
    """Persist chunk metadata and individual drafts after generation."""
    out_dir = chunks_dir(job_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Track segment index boundaries
    seg_offset = 0
    metas: list[NoteChunkMeta] = []
    for index, result in enumerate(results, start=1):
        chunk_segs, draft = result.segments, result.draft
        chunk_id = f"chunk_{index:03d}"
        meta = NoteChunkMeta(
            id=chunk_id,
            index=index,
            total=len(results),
            label=f"Chunk {index}/{len(results)}",
            start_time=chunk_segs[0].start if chunk_segs else 0,
            end_time=chunk_segs[-1].end if chunk_segs else 0,
            segment_start=seg_offset,
            segment_end=seg_offset + len(chunk_segs) - 1,
            status=result.status,
            title=(draft.title or "").strip(),
        )
        metas.append(meta)
        draft_path = out_dir / f"{chunk_id}.json"
        atomic_write_json(draft_path, draft.model_dump(mode="json"))
        seg_offset += len(chunk_segs)

    index = NoteChunkIndex(chunks=metas, total_segments=len(segments))
    atomic_write_json(chunk_index_path(job_dir), index.model_dump(mode="json"))
    return index


def load_note_chunk_index(job_dir: Path) -> NoteChunkIndex | None:
    path = chunk_index_path(job_dir)
    if not path.exists():
        return None
    try:
        return NoteChunkIndex.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return None


def load_chunk_draft(job_dir: Path, chunk_id: str) -> NoteDraft | None:
    path = chunks_dir(job_dir) / f"{chunk_id}.json"
    if not path.exists():
        return None
    return NoteDraft.model_validate(json.loads(path.read_text(encoding="utf-8")))


def load_all_chunk_drafts(job_dir: Path, index: NoteChunkIndex) -> list[NoteDraft]:
    drafts: list[NoteDraft] = []
    for meta in index.chunks:
        draft = load_chunk_draft(job_dir, meta.id)
        if draft:
            drafts.append(draft)
    return drafts


def regenerate_chunk_and_reduce(
    job_dir: Path,
    config: NoteGenerationConfig,
    duration: float | None,
    segments: list[TranscriptSegment],
    chunk_id: str,
    system_prompt: str,
) -> NoteDraft:
    """Regenerate one chunk, save it, then re-reduce all chunks."""
    index = load_note_chunk_index(job_dir)
    if not index:
        raise ValueError("Note chunk index not found.")

    meta = next((m for m in index.chunks if m.id == chunk_id), None)
    if not meta:
        raise ValueError(f"Chunk '{chunk_id}' not found.")

    # Retry leaves can differ from the original split; use the saved boundaries.
    if any(not (0 <= item.segment_start <= item.segment_end < len(segments)) for item in index.chunks):
        raise ValueError("Note chunk boundaries do not match the transcript.")
    chunk_lists = [segments[item.segment_start:item.segment_end + 1] for item in index.chunks]
    target_chunk = chunk_lists[meta.index - 1]
    adjacent_context = build_adjacent_transcript_context(chunk_lists, meta.index - 1)

    # Build prior context from earlier chunks
    prior_drafts: list[NoteDraft] = []
    for earlier in index.chunks:
        if earlier.index >= meta.index:
            break
        draft = load_chunk_draft(job_dir, earlier.id)
        if draft:
            prior_drafts.append(draft)
    prior_context = _build_prior_context(prior_drafts)

    # Generate new draft for this chunk
    canonical_to_alias, alias_to_canonical = build_compact_segment_aliases(target_chunk)
    chunk_prompt = build_chunk_prompt(
        config.original_filename,
        duration,
        config.note_language.value,
        config.frame_limit,
        meta.index,
        meta.total,
        target_chunk,
        note_style=config.note_style.value,
        extras=config.extras,
        prior_context=prior_context,
        adjacent_context=adjacent_context,
        segment_aliases=canonical_to_alias,
    )
    new_draft = call_note_model(
        config,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": chunk_prompt},
        ],
        max_tokens=config.note_max_output_tokens,
    )
    new_draft = expand_segment_aliases(new_draft, alias_to_canonical)
    new_draft = anchor_note_draft_to_segments(new_draft, target_chunk, duration)
    all_drafts = [
        new_draft if item.id == chunk_id else load_chunk_draft(job_dir, item.id)
        for item in index.chunks
    ]
    if any(draft is None for draft in all_drafts):
        raise ValueError("A saved note chunk is missing. Regenerate the full note first.")
    drafts = [draft for draft in all_drafts if draft is not None]
    reduced = drafts[0] if len(drafts) == 1 else reduce_note_drafts(config, duration, drafts, system_prompt)

    # Save the new draft
    draft_path = chunks_dir(job_dir) / f"{chunk_id}.json"
    atomic_write_json(draft_path, new_draft.model_dump(mode="json"))

    # Update index
    meta.status = "succeeded"
    meta.title = (new_draft.title or "").strip()
    atomic_write_json(chunk_index_path(job_dir), index.model_dump(mode="json"))

    return anchor_note_draft_to_segments(reduced, segments, duration)
