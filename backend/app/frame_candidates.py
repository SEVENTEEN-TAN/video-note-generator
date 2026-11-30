from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable
from uuid import uuid4

from .atomic_io import atomic_replace_directory, atomic_write_json, atomic_write_text
from .ffmpeg_tools import extract_frame, extract_frames
from .frame_quality import analyze_frame_candidate, analyze_frame_candidates
from .frame_stability import (
    FrameStabilityRequest,
    FrameStabilitySelection,
    select_stable_frame_times,
)

_DEFAULT_ANALYZE_FRAME_CANDIDATE = analyze_frame_candidate
from .job_paths import read_job_metadata
from .models import FrameCandidate, FrameCandidateChapterContext, FrameCandidateIndex, NoteDraft, TranscriptPayload
from .note_versions import get_note_version, load_note_version_draft, load_note_version_index
from .transcript_corrections import TranscriptCorrectionError, load_preferred_transcript_payload


FRAME_CANDIDATES_INDEX = Path("review") / "frame_candidates.json"
FRAME_CANDIDATES_CACHE = Path("review") / "frame_candidates.cache.json"
TIME_RANGE_PATTERN = re.compile(r"`?(\d{2}:\d{2}:\d{2})\s+-\s+(\d{2}:\d{2}:\d{2})`?")
KEY_FRAME_PATTERN = re.compile(r"关键帧：`?(\d{2}:\d{2}:\d{2})`?：?(.+)?")
HEADING_PATTERN = re.compile(r"^###\s+(.+?)\s*$")
HASH_DUPLICATE_DISTANCE = 6
CROSS_VIEW_HASH_DUPLICATE_DISTANCE = 5
NEAR_DUPLICATE_WINDOW_SECONDS = 60
HASH_BITS = 64
VISUAL_COMPARISON = re.compile(r"(?:原图|效果|结果|对比|准确率|噪声|重[构建]|还原|图表|曲线|result|output|comparison)", re.IGNORECASE)
VISUAL_REFERENCE = re.compile(r"(?:这[张幅]图|第[一二三四两1234][行列]|(?:中间|上面|下面|最后)(?:这?一)?[行列]|左右两边|图中|显示|展示|show|plot)", re.IGNORECASE)
CODE_DEMONSTRATION = re.compile(r"(?:加[一两]行|这[一几]?行代码|这里.{0,8}(?:改成|替换)|add a line|replace this line)", re.IGNORECASE)
FORMULA_VISUAL_CUE = re.compile(r"(?:公式|散度|损失函数|目标函数|推导|方程|KL|ELBO|MSE|BCE|交叉熵|正则|重参数|formula|equation|loss|divergence)", re.IGNORECASE)
DIAGRAM_VISUAL_CUE = re.compile(r"(?:结构图|流程图|架构图|原理图|示意图|框图|网络结构|潜[在空]间|encoder|decoder|diagram|flowchart|architecture|pipeline)", re.IGNORECASE)
CORE_CODE_VISUAL_CUE = re.compile(r"(?:核心代码|关键代码|代码实现|ImageFolder|DataLoader|Sequential|requires_grad|named_parameters|forward|def |class )", re.IGNORECASE)
LOW_VALUE_VISUAL_CUE = re.compile(r"(?:开场|调试声音|上次课回顾|答疑|提问|预告|引子|环境搭建|导入模块|greeting|intro|q&a|recap)", re.IGNORECASE)
UNSUITABLE_DEFAULT_FRAME_FLAGS = {
    "black_frame", "white_frame", "transition_frame", "outside_chapter", "anchor_mismatch",
}
NOTE_FRAME_BLOCK_PATTERN = re.compile(
    r"!\[[^\]]*\]\(([^)]+)\)\s*(?:\r?\n\s*)+>\s*关键帧：`?(\d{2}:\d{2}:\d{2})`?",
    re.MULTILINE,
)


@dataclass(frozen=True)
class CandidateChapter:
    index: int
    title: str
    start_time: float
    end_time: float
    key_times: list[tuple[float, str]]
    note_excerpt: str = ""
    quote_ranges: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class CandidateSeed:
    time: float
    reason: str
    source: str
    relevance: float = 0.0


@dataclass(frozen=True)
class CandidatePlan:
    chapter: CandidateChapter
    candidate_number: int
    candidate_id: str
    relative_frame: Path
    seed: CandidateSeed
    stability: FrameStabilitySelection


def build_frame_candidate_index(
    job_dir: Path,
    video_path: Path,
    *,
    duration: float | None,
    candidates_per_chapter: int = 3,
    is_cancelled: Callable[[], bool] | None = None,
) -> FrameCandidateIndex:
    note_text = (job_dir / "note.md").read_text(encoding="utf-8-sig")
    note_draft = load_note_version_draft(job_dir)
    frame_limit = review_frame_limit(job_dir)
    matched_only = note_draft is not None and note_draft.visual_anchors is not None
    cache_key = _frame_candidate_cache_key(
        video_path,
        note_text,
        note_draft,
        duration,
        candidates_per_chapter,
        frame_limit,
    )
    cached = _load_compatible_frame_candidate_index(job_dir, cache_key)
    if cached is not None:
        return cached
    chapters = _candidate_chapters(note_text, note_draft, duration)
    transcript = _load_transcript(job_dir)
    final_root = job_dir / "review" / "frame_candidates"
    temporary_root = final_root.with_name(f".frame_candidates.{uuid4().hex}.tmp")
    candidates: list[FrameCandidate] = []
    temporary_root.mkdir(parents=True)
    try:
        prior_frames: list[tuple[FrameCandidate, str]] = []
        content_hashes: dict[str, str] = {}
        crop_hashes: dict[str, tuple[str, ...]] = {}
        relevance: dict[str, float] = {}
        reusable_note_frames = _reusable_note_frames(job_dir, note_text, note_draft)
        plans = _candidate_plans(
            video_path,
            chapters,
            duration,
            candidates_per_chapter,
            is_cancelled,
            matched_only=matched_only,
            transcript=transcript,
        )
        batched_times: dict[Path, float] = {}
        if is_cancelled is not None and "is_cancelled" in inspect.signature(extract_frame).parameters:
            batch_requests: list[tuple[Path, float]] = []
            for plan in plans:
                reusable = reusable_note_frames.get(round(plan.stability.selected_time, 3))
                if reusable is not None and abs(plan.stability.selected_time - plan.seed.time) < 0.25:
                    continue
                batch_requests.append(
                    (
                        temporary_root / plan.relative_frame,
                        plan.stability.selected_time,
                    )
                )
            batched_times = extract_frames(
                video_path,
                batch_requests,
                duration,
                is_cancelled=is_cancelled,
            )
        materialized_plans: list[tuple[CandidatePlan, str, Path, float]] = []
        for plan in plans:
            if is_cancelled and is_cancelled():
                raise RuntimeError("Frame candidate extraction was cancelled.")
            rel_path = (Path("review") / "frame_candidates" / plan.relative_frame).as_posix()
            output_path = temporary_root / plan.relative_frame
            reusable = reusable_note_frames.get(round(plan.stability.selected_time, 3))
            if (
                reusable is not None
                and reusable.exists()
                and abs(plan.stability.selected_time - plan.seed.time) < 0.25
            ):
                _materialize_reused_frame(reusable, output_path)
                actual_time = plan.stability.selected_time
            elif output_path in batched_times:
                actual_time = batched_times[output_path]
            else:
                actual_time = _extract_frame_with_cancellation(
                    video_path,
                    output_path,
                    plan.stability.selected_time,
                    duration,
                    is_cancelled,
                )
            materialized_plans.append((plan, rel_path, output_path, actual_time))

        batched_quality: dict[Path, tuple[str, object]] = {}
        if analyze_frame_candidate is _DEFAULT_ANALYZE_FRAME_CANDIDATE and materialized_plans:
            batched_quality = analyze_frame_candidates([item[2] for item in materialized_plans])

        for plan, rel_path, output_path, actual_time in materialized_plans:
            if output_path in batched_quality:
                hash_value, visual_quality = batched_quality[output_path]
            else:
                hash_value, visual_quality = analyze_frame_candidate(output_path)
            content_hash = hashlib.sha256(output_path.read_bytes()).hexdigest()
            content_hashes[plan.candidate_id] = content_hash
            crop_hashes[plan.candidate_id] = tuple(getattr(visual_quality, "slide_crop_hashes", ()) or ())
            relevance[plan.candidate_id] = plan.seed.relevance
            risk_flags = list(visual_quality.risk_flags)
            subtitle_excerpt = _subtitle_excerpt_around_time(transcript, actual_time)
            if plan.stability.available and plan.stability.transition_score >= 0.55:
                risk_flags.append("transition_frame")
            if plan.chapter.end_time > plan.chapter.start_time and not (
                plan.chapter.start_time <= actual_time <= plan.chapter.end_time
            ):
                risk_flags.append("outside_chapter")
            if plan.seed.source == "note_key_moment" and abs(actual_time - plan.seed.time) > 1.1:
                risk_flags.append("anchor_mismatch")
            candidate = FrameCandidate(
                id=plan.candidate_id,
                chapter_index=plan.chapter.index,
                time=actual_time,
                anchor_time=plan.seed.time,
                time_offset=round(actual_time - plan.seed.time, 3),
                path=rel_path,
                reason=plan.seed.reason,
                note_excerpt=plan.seed.reason,
                subtitle_excerpt=subtitle_excerpt,
                source=plan.seed.source,
                hash=hash_value,
                similarity=0.0,
                quality_score=visual_quality.score,
                brightness=visual_quality.brightness,
                contrast=visual_quality.contrast,
                sharpness=visual_quality.sharpness,
                dark_ratio=visual_quality.dark_ratio,
                bright_ratio=visual_quality.bright_ratio,
                stability_score=plan.stability.stability_score,
                transition_score=plan.stability.transition_score,
                scene_sample_count=plan.stability.sample_count,
                risk_flags=risk_flags,
            )
            duplicate_of, similarity = _nearest_duplicate(
                candidate, content_hash, prior_frames, crop_hashes=crop_hashes,
            )
            if duplicate_of:
                candidate = candidate.model_copy(update={
                    "duplicate_of": duplicate_of,
                    "similarity": similarity,
                    "risk_flags": [*risk_flags, "duplicate_frame"],
                })
            candidates.append(candidate)
            prior_frames.append((candidate, content_hash))
        candidates = _select_default_candidates(
            candidates,
            frame_limit,
            content_hashes,
            matched_only=matched_only,
            relevance=relevance,
            crop_hashes=crop_hashes,
        )
        result = FrameCandidateIndex(
            candidates=candidates,
            chapter_contexts=_chapter_contexts(job_dir, chapters, _candidate_times_by_chapter(candidates)),
        )
        atomic_replace_directory(temporary_root, final_root)
    finally:
        shutil.rmtree(temporary_root, ignore_errors=True)
    write_frame_candidate_index(job_dir, result)
    _write_frame_candidate_cache(job_dir, cache_key)
    return result


def review_frame_limit(job_dir: Path, version_id: str | None = None) -> int:
    index = load_note_version_index(job_dir)
    resolved = version_id or index.active_version_id
    version = get_note_version(index, resolved) if resolved else None
    if version is not None:
        return version.frame_limit
    return int(read_job_metadata(job_dir).get("frame_limit") or 6)


def resolve_review_frame_selection(
    index: FrameCandidateIndex | None, chapter_index: int, selected_ids: list[str]
) -> list[FrameCandidate]:
    candidates = {
        candidate.id: candidate
        for candidate in (index.candidates if index else [])
        if candidate.chapter_index == chapter_index
    }
    if len(set(selected_ids)) != len(selected_ids):
        raise ValueError("同一张关键帧只能选择一次。")
    if any(candidate_id not in candidates for candidate_id in selected_ids):
        raise ValueError("只能选择当前章节的候选帧，请刷新复核资料。")
    return [candidates[candidate_id] for candidate_id in selected_ids]


def _frame_candidate_cache_key(
    video_path: Path,
    note_text: str,
    note_draft: NoteDraft | None,
    duration: float | None,
    candidates_per_chapter: int,
    frame_limit: int,
) -> dict:
    stat = video_path.stat()
    return {
        "version": 11,
        "video_size": stat.st_size,
        "video_mtime_ns": stat.st_mtime_ns,
        "note_hash": hashlib.sha256(note_text.encode("utf-8")).hexdigest(),
        "draft_hash": (
            hashlib.sha256(note_draft.model_dump_json().encode("utf-8")).hexdigest()
            if note_draft is not None
            else None
        ),
        "duration": duration,
        "candidates_per_chapter": candidates_per_chapter,
        "frame_limit": frame_limit,
    }


def _candidate_plans(
    video_path: Path,
    chapters: list[CandidateChapter],
    duration: float | None,
    candidates_per_chapter: int,
    is_cancelled: Callable[[], bool] | None,
    *,
    matched_only: bool = False,
    transcript: TranscriptPayload | None = None,
) -> list[CandidatePlan]:
    raw: list[tuple[CandidateChapter, int, str, Path, CandidateSeed]] = []
    stability_requests: list[FrameStabilityRequest] = []
    for chapter in chapters:
        for candidate_number, seed in enumerate(
            _candidate_seeds(chapter, candidates_per_chapter, transcript if matched_only else None),
            start=1,
        ):
            candidate_id = f"chapter_{chapter.index + 1:03d}_candidate_{candidate_number:03d}"
            relative_frame = (
                Path(f"chapter_{chapter.index + 1:03d}")
                / f"candidate_{candidate_number:03d}.jpg"
            )
            raw.append((chapter, candidate_number, candidate_id, relative_frame, seed))
            stability_requests.append(
                FrameStabilityRequest(
                    key=candidate_id,
                    anchor_time=seed.time,
                    lower_bound=chapter.start_time,
                    upper_bound=chapter.end_time if chapter.end_time > chapter.start_time else None,
                )
            )
    selections = select_stable_frame_times(
        video_path,
        stability_requests,
        duration,
        is_cancelled=is_cancelled,
    )
    return [
        CandidatePlan(
            chapter=chapter,
            candidate_number=candidate_number,
            candidate_id=candidate_id,
            relative_frame=relative_frame,
            seed=seed,
            stability=selections[candidate_id],
        )
        for chapter, candidate_number, candidate_id, relative_frame, seed in raw
    ]


def _load_compatible_frame_candidate_index(job_dir: Path, cache_key: dict) -> FrameCandidateIndex | None:
    cache_path = job_dir / FRAME_CANDIDATES_CACHE
    index_path = job_dir / FRAME_CANDIDATES_INDEX
    try:
        cached_key = json.loads(cache_path.read_text(encoding="utf-8"))
        if cached_key != cache_key:
            return None
        index = FrameCandidateIndex.model_validate_json(index_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    root = job_dir.resolve()
    for candidate in index.candidates:
        path = (root / candidate.path).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            return None
        if not path.is_file() or path.stat().st_size == 0:
            return None
    return index


def _write_frame_candidate_cache(job_dir: Path, cache_key: dict) -> None:
    path = job_dir / FRAME_CANDIDATES_CACHE
    atomic_write_json(path, cache_key)


def _reusable_note_frames(job_dir: Path, note_text: str, note_draft: NoteDraft | None) -> dict[float, Path]:
    root = job_dir.resolve()
    structured_times = {
        (moment.frame_path, int(moment.time)): moment.time
        for moment in (note_draft.key_moments if note_draft is not None else [])
        if moment.frame_path
    }
    reusable: dict[float, Path] = {}
    for match in NOTE_FRAME_BLOCK_PATTERN.finditer(note_text):
        raw_path, raw_time = match.groups()
        display_time = _hhmmss_to_seconds(raw_time)
        timestamp = structured_times.get((raw_path, int(display_time)), display_time)
        candidate = (root / raw_path.strip()).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file() and candidate.stat().st_size > 0:
            reusable[round(timestamp, 3)] = candidate
    return reusable


def _materialize_reused_frame(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def _extract_frame_with_cancellation(
    video_path: Path,
    output_path: Path,
    timestamp: float,
    duration: float | None,
    is_cancelled: Callable[[], bool] | None,
) -> float:
    if is_cancelled is not None and "is_cancelled" in inspect.signature(extract_frame).parameters:
        return extract_frame(video_path, output_path, timestamp, duration, is_cancelled=is_cancelled)
    return extract_frame(video_path, output_path, timestamp, duration)


def write_frame_candidate_index(job_dir: Path, index: FrameCandidateIndex) -> Path:
    path = job_dir / FRAME_CANDIDATES_INDEX
    atomic_write_text(path, index.model_dump_json(indent=2), encoding="utf-8")
    return path


def load_frame_candidate_index(job_dir: Path) -> FrameCandidateIndex | None:
    path = job_dir / FRAME_CANDIDATES_INDEX
    if not path.exists():
        return None
    try:
        index = FrameCandidateIndex.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return _with_chapter_contexts(job_dir, _with_candidate_references(job_dir, index))


def select_frame_candidate(job_dir: Path, candidate_id: str, frame_limit: int | None = None) -> FrameCandidateIndex:
    index = _require_frame_candidate_index(job_dir)
    target = _require_candidate(index, candidate_id)
    next_selected = not target.selected
    if next_selected and frame_limit is not None:
        selected_count = sum(1 for candidate in index.candidates if candidate.selected and not candidate.rejected)
        if selected_count >= frame_limit:
            raise ValueError(f"Cannot select more frame candidates because frame limit is {frame_limit}.")
    updated: list[FrameCandidate] = []
    for candidate in index.candidates:
        if candidate.id == candidate_id:
            updated.append(candidate.model_copy(update={"selected": next_selected, "rejected": False}))
        else:
            updated.append(candidate)
    new_index = FrameCandidateIndex(candidates=updated, chapter_contexts=index.chapter_contexts)
    write_frame_candidate_index(job_dir, new_index)
    return new_index


def reject_frame_candidate(job_dir: Path, candidate_id: str) -> FrameCandidateIndex:
    index = _require_frame_candidate_index(job_dir)
    _require_candidate(index, candidate_id)
    updated = [
        candidate.model_copy(update={"selected": False, "rejected": True})
        if candidate.id == candidate_id
        else candidate
        for candidate in index.candidates
    ]
    new_index = FrameCandidateIndex(candidates=updated, chapter_contexts=index.chapter_contexts)
    write_frame_candidate_index(job_dir, new_index)
    return new_index


def capture_custom_frame_candidate(
    job_dir: Path,
    video_path: Path,
    *,
    chapter_index: int,
    timestamp: float,
    duration: float | None,
    reason: str = "",
) -> tuple[FrameCandidateIndex, FrameCandidate]:
    """Extract and append a user-requested timestamp candidate for fast manual replacement."""
    index = _require_frame_candidate_index(job_dir)
    existing_ids = {candidate.id for candidate in index.candidates}
    chapter_number = chapter_index + 1
    next_number = 1
    while f"chapter_{chapter_number:03d}_custom_{next_number:03d}" in existing_ids:
        next_number += 1
    candidate_id = f"chapter_{chapter_number:03d}_custom_{next_number:03d}"
    relative_frame = Path(f"chapter_{chapter_number:03d}") / f"custom_{next_number:03d}.jpg"
    rel_path = (Path("review") / "frame_candidates" / relative_frame).as_posix()
    output_path = job_dir / rel_path
    actual_time = extract_frame(video_path, output_path, max(0.0, float(timestamp)), duration)
    hash_value, visual_quality = analyze_frame_candidate(output_path)
    transcript = _load_transcript(job_dir)
    subtitle_excerpt = _subtitle_excerpt_around_time(transcript, actual_time)
    chapter_context = next(
        (ctx for ctx in index.chapter_contexts if ctx.chapter_index == chapter_index),
        None,
    )
    resolved_reason = reason.strip() or (
        f"手动微调截取：{chapter_context.title}" if chapter_context else "手动截取画面"
    )
    risk_flags = list(visual_quality.risk_flags)
    if (
        chapter_context is not None
        and chapter_context.end_time > chapter_context.start_time
        and not (chapter_context.start_time <= actual_time <= chapter_context.end_time)
    ):
        risk_flags.append("outside_chapter")
    new_candidate = FrameCandidate(
        id=candidate_id,
        chapter_index=chapter_index,
        time=actual_time,
        anchor_time=float(timestamp),
        time_offset=round(actual_time - float(timestamp), 3),
        path=rel_path,
        reason=resolved_reason,
        note_excerpt=resolved_reason,
        subtitle_excerpt=subtitle_excerpt,
        source="note_key_moment",
        hash=hash_value,
        similarity=0.0,
        quality_score=visual_quality.score,
        brightness=visual_quality.brightness,
        contrast=visual_quality.contrast,
        sharpness=visual_quality.sharpness,
        dark_ratio=visual_quality.dark_ratio,
        bright_ratio=visual_quality.bright_ratio,
        stability_score=1.0,
        transition_score=0.0,
        scene_sample_count=0,
        risk_flags=risk_flags,
        selected=False,
        rejected=False,
    )
    new_index = FrameCandidateIndex(
        candidates=[*index.candidates, new_candidate],
        chapter_contexts=index.chapter_contexts,
    )
    write_frame_candidate_index(job_dir, new_index)
    return new_index, new_candidate


def _candidate_chapters(
    note_text: str,
    note_draft: NoteDraft | None,
    duration: float | None,
) -> list[CandidateChapter]:
    structured = _candidate_chapters_from_draft(note_draft, duration)
    if structured:
        return structured
    return _parse_candidate_chapters(note_text, duration)


def _candidate_chapters_from_draft(
    note_draft: NoteDraft | None,
    duration: float | None,
) -> list[CandidateChapter]:
    if note_draft is None or not note_draft.chapters:
        return []
    anchors = note_draft.visual_anchors if note_draft.visual_anchors is not None else note_draft.key_moments
    chapters: list[CandidateChapter] = []
    for chapter_index, chapter in enumerate(note_draft.chapters):
        start_time, end_time = _normalized_chapter_range(
            chapter.start_time,
            chapter.end_time,
            duration,
        )
        key_times = [
            (moment.time, moment.reason)
            for moment in anchors
            if start_time <= moment.time <= end_time
            and moment.chapter_index in (None, chapter_index)
        ]
        note_excerpt = " ".join(
            [
                *(bullet.strip() for bullet in chapter.bullets if bullet.strip()),
                chapter.detail.strip(),
            ]
        ).strip()[:260]
        chapters.append(
            CandidateChapter(
                index=chapter_index,
                title=chapter.title.strip() or f"第 {chapter_index + 1} 章",
                start_time=start_time,
                end_time=end_time,
                key_times=key_times,
                note_excerpt=note_excerpt,
                    quote_ranges=tuple(
                        (_hhmmss_to_seconds(match[1]), _hhmmss_to_seconds(match[2]))
                        for quote in chapter.quote_times
                        if (match := TIME_RANGE_PATTERN.fullmatch(quote.strip()))
                    ),
            )
        )
    return chapters


def _normalized_chapter_range(
    start_time: float,
    end_time: float,
    duration: float | None,
) -> tuple[float, float]:
    upper = max(0.0, float(duration)) if duration is not None else None
    start = max(0.0, float(start_time))
    end = max(start, float(end_time))
    if upper is not None:
        start = min(start, upper)
        end = min(max(start, end), upper)
    return start, end


def _parse_candidate_chapters(note_text: str, duration: float | None) -> list[CandidateChapter]:
    lines = note_text.splitlines()
    headings = [(index, match.group(1).strip()) for index, line in enumerate(lines) if (match := HEADING_PATTERN.match(line))]
    chapters: list[CandidateChapter] = []
    for chapter_index, (line_index, title) in enumerate(headings):
        next_line_index = headings[chapter_index + 1][0] if chapter_index + 1 < len(headings) else len(lines)
        body_lines = lines[line_index + 1 : next_line_index]
        start_time, end_time = _find_time_range(body_lines, duration)
        chapters.append(
            CandidateChapter(
                index=chapter_index,
                title=title,
                start_time=start_time,
                end_time=end_time,
                key_times=_find_key_times(body_lines),
                note_excerpt=_note_excerpt_from_lines(body_lines),
            )
        )
    if chapters:
        return chapters
    return [
        CandidateChapter(
            index=0,
            title="全文",
            start_time=0.0,
            end_time=float(duration or 0),
            key_times=[],
            note_excerpt="",
        )
    ]


def _note_excerpt_from_lines(lines: list[str]) -> str:
    excerpt: list[str] = []
    for line in lines:
        stripped = line.strip()
        if (
            stripped
            and not stripped.startswith("!")
            and "关键帧：" not in stripped
            and TIME_RANGE_PATTERN.search(stripped) is None
        ):
            excerpt.append(stripped)
        if len(" ".join(excerpt)) > 220:
            break
    return " ".join(excerpt)[:260]


def _candidate_seeds(
    chapter: CandidateChapter, limit: int, transcript: TranscriptPayload | None = None,
) -> list[CandidateSeed]:
    if limit <= 0:
        return []
    seeds: list[CandidateSeed] = [
        CandidateSeed(
            time=time, reason=reason or f"Key frame: {chapter.title}", source="note_key_moment",
            relevance=(
                _title_match(chapter.title, reason) + _pedagogical_visual_bonus(chapter.title, reason)
                if transcript is not None
                else 0.0
            ),
        )
        for time, reason in chapter.key_times
    ]
    if transcript is not None:
        seeds.extend(_quote_frame_seeds(chapter, transcript))
        seeds.sort(key=lambda seed: seed.relevance, reverse=True)
        limit = min(limit, 2 if seeds else 1)
        ranked: list[CandidateSeed] = []
        for seed in seeds:
            if not any(abs(seed.time - existing.time) < 3.0 for existing in ranked):
                ranked.append(seed)
            if len(ranked) >= limit:
                break
        seeds = ranked
    if chapter.end_time > chapter.start_time:
        span = chapter.end_time - chapter.start_time
        fallback_times = [
            chapter.start_time + span * 0.25,
            chapter.start_time + span * 0.5,
            chapter.start_time + span * 0.75,
        ]
        if limit == 1 and not seeds:
            fallback_times = fallback_times[1:2]
    else:
        fallback_times = [chapter.start_time]
    for timestamp in fallback_times:
        seeds.append(
            CandidateSeed(
                time=timestamp,
                reason=f"Chapter frame: {chapter.title}",
                source="chapter_fallback",
            )
        )

    unique: list[CandidateSeed] = []
    for seed in seeds:
        if any(abs(seed.time - existing.time) < 0.001 for existing in unique):
            continue
        unique.append(seed)
        if len(unique) >= limit:
            break
    return unique


def _pedagogical_visual_bonus(title: str, reason: str) -> float:
    combined = f"{title} {reason}"
    bonus = 0.0
    if FORMULA_VISUAL_CUE.search(combined):
        bonus = max(bonus, 0.22)
    if DIAGRAM_VISUAL_CUE.search(combined):
        bonus = max(bonus, 0.19)
    if VISUAL_COMPARISON.search(reason):
        bonus = max(bonus, 0.17)
    if CORE_CODE_VISUAL_CUE.search(combined):
        bonus = max(bonus, 0.14)
    if LOW_VALUE_VISUAL_CUE.search(title) and bonus == 0.0:
        bonus -= 0.16
    return bonus


def _title_match(title: str, reason: str) -> float:
    compact = re.sub(r"[\W_]", "", reason.casefold())
    words = re.findall(r"[a-z][a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", title.casefold())
    return 0.03 * min(4, sum(re.sub(r"_", "", word) in compact for word in words))


def _quote_frame_seeds(chapter: CandidateChapter, transcript: TranscriptPayload) -> list[CandidateSeed]:
    seeds: list[CandidateSeed] = []
    code_names = re.findall(r"(?<![a-z0-9_])[a-z][a-z0-9]*_[a-z0-9_]+", chapter.note_excerpt.casefold())
    chapter_apis = re.findall(r"(?<![A-Za-z])(?:[A-Z][a-z0-9]+){2,}(?![A-Za-z])", chapter.title)
    for start, end in chapter.quote_ranges:
        if not chapter.start_time <= start < end <= chapter.end_time + 1:
            continue
        text = _subtitle_excerpt_for_range(transcript, max(chapter.start_time, start - 4), end + 4)
        compact_text = re.sub(r"[\W_]", "", text.casefold())
        mentioned_api = next((name for name in chapter_apis if name.casefold() in compact_text), None)
        progress = (start - chapter.start_time) / max(1.0, chapter.end_time - chapter.start_time)
        if VISUAL_COMPARISON.search(text) and VISUAL_REFERENCE.search(text):
            reason, relevance = "实验结果对照", 0.48
        elif FORMULA_VISUAL_CUE.search(text) and (VISUAL_REFERENCE.search(text) or FORMULA_VISUAL_CUE.search(chapter.title)):
            reason, relevance = f"{chapter.title} 核心公式", 0.34
        elif DIAGRAM_VISUAL_CUE.search(text) and VISUAL_REFERENCE.search(text):
            reason, relevance = f"{chapter.title} 原理结构图", 0.30
        elif CODE_DEMONSTRATION.search(text):
            reason, relevance = "代码改动位置", 0.20
        elif mentioned_api:
            reason, relevance = f"{mentioned_api} 代码讲解", 0.14 + 0.08 * progress
        elif not chapter.key_times and any(name.replace("_", "") in compact_text for name in code_names):
            reason, relevance = "代码讲解", 0.12 + 0.08 * progress
        else:
            continue
        seeds.append(CandidateSeed(
            time=min(chapter.end_time, end + 1.5), reason=reason,
            source="note_key_moment", relevance=relevance,
        ))
    return seeds


def _chapter_contexts(
    job_dir: Path,
    chapters: list[CandidateChapter],
    candidate_times_by_chapter: dict[int, list[float]] | None = None,
) -> list[FrameCandidateChapterContext]:
    transcript = _load_transcript(job_dir)
    contexts: list[FrameCandidateChapterContext] = []
    for chapter in chapters:
        candidate_times = candidate_times_by_chapter.get(chapter.index, []) if candidate_times_by_chapter else []
        subtitle_excerpt = (
            _subtitle_excerpt_around_time(transcript, candidate_times[0])
            if candidate_times
            else _subtitle_excerpt_for_range(transcript, chapter.start_time, chapter.end_time)
        )
        contexts.append(
            FrameCandidateChapterContext(
                chapter_index=chapter.index,
                title=chapter.title,
                start_time=chapter.start_time,
                end_time=chapter.end_time,
                note_excerpt=chapter.note_excerpt or _note_excerpt_for_chapter(job_dir, chapter.title),
                subtitle_excerpt=subtitle_excerpt,
            )
        )
    return contexts


def _with_chapter_contexts(job_dir: Path, index: FrameCandidateIndex) -> FrameCandidateIndex:
    if index.chapter_contexts:
        context_chapters = {ctx.chapter_index for ctx in index.chapter_contexts}
        candidate_chapters = {candidate.chapter_index for candidate in index.candidates}
        if candidate_chapters.issubset(context_chapters):
            return index
    chapters = _chapters_for_existing_index(job_dir, index)
    if not chapters:
        return index
    return index.model_copy(
        update={"chapter_contexts": _chapter_contexts(job_dir, chapters, _candidate_times_by_chapter(index.candidates))}
    )


def _with_candidate_references(job_dir: Path, index: FrameCandidateIndex) -> FrameCandidateIndex:
    if all(candidate.note_excerpt and candidate.subtitle_excerpt for candidate in index.candidates):
        return index
    transcript = _load_transcript(job_dir)
    candidates: list[FrameCandidate] = []
    changed = False
    for candidate in index.candidates:
        note_excerpt = candidate.note_excerpt or candidate.reason
        subtitle_excerpt = candidate.subtitle_excerpt or _subtitle_excerpt_around_time(transcript, candidate.time)
        changed = changed or note_excerpt != candidate.note_excerpt or subtitle_excerpt != candidate.subtitle_excerpt
        candidates.append(candidate.model_copy(update={"note_excerpt": note_excerpt, "subtitle_excerpt": subtitle_excerpt}))
    if not changed:
        return index
    return index.model_copy(update={"candidates": candidates})


def _candidate_times_by_chapter(candidates: list[FrameCandidate]) -> dict[int, list[float]]:
    times_by_chapter: dict[int, list[float]] = {}
    for candidate in candidates:
        times_by_chapter.setdefault(candidate.chapter_index, []).append(candidate.time)
    for times in times_by_chapter.values():
        times.sort()
    return times_by_chapter


def _chapters_for_existing_index(job_dir: Path, index: FrameCandidateIndex) -> list[CandidateChapter]:
    duration = _duration_from_metadata(job_dir)
    note_path = job_dir / "note.md"
    if note_path.exists():
        chapters = _candidate_chapters(
            note_path.read_text(encoding="utf-8-sig"),
            load_note_version_draft(job_dir),
            duration,
        )
    else:
        chapters = _candidate_chapters_from_draft(load_note_version_draft(job_dir), duration)
    chapters_by_index = {chapter.index: chapter for chapter in chapters}
    candidate_indexes = sorted({candidate.chapter_index for candidate in index.candidates})
    for chapter_index in candidate_indexes:
        if chapter_index not in chapters_by_index:
            chapters_by_index[chapter_index] = CandidateChapter(
                index=chapter_index,
                title=f"第 {chapter_index + 1} 章",
                start_time=0.0,
                end_time=float(duration or 0),
                key_times=[],
                note_excerpt="",
            )
    return [chapters_by_index[index] for index in sorted(chapters_by_index)]


def _duration_from_metadata(job_dir: Path) -> float | None:
    metadata_path = job_dir / "metadata.json"
    if not metadata_path.exists():
        return None
    try:
        payload = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    duration = payload.get("duration_seconds")
    return float(duration) if isinstance(duration, (int, float)) else None


def _load_transcript(job_dir: Path) -> TranscriptPayload:
    try:
        return TranscriptPayload.model_validate(load_preferred_transcript_payload(job_dir))
    except (OSError, ValueError, TranscriptCorrectionError):
        return TranscriptPayload()


def _note_excerpt_for_chapter(job_dir: Path, title: str) -> str:
    note_path = job_dir / "note.md"
    if not note_path.exists():
        return ""
    lines = note_path.read_text(encoding="utf-8-sig").splitlines()
    in_target = False
    excerpt: list[str] = []
    for line in lines:
        heading = HEADING_PATTERN.match(line)
        if heading:
            if in_target:
                break
            in_target = heading.group(1).strip() == title
            continue
        if in_target:
            stripped = line.strip()
            if stripped and not stripped.startswith("!") and "关键帧：" not in stripped:
                excerpt.append(stripped)
        if len(" ".join(excerpt)) > 220:
            break
    return " ".join(excerpt)[:260]


def _subtitle_excerpt_for_range(transcript: TranscriptPayload, start_time: float, end_time: float) -> str:
    lines = [
        segment.text.strip()
        for segment in transcript.segments
        if segment.text.strip() and segment.end >= start_time and segment.start <= end_time
    ]
    return " ".join(lines)[:260]


def _subtitle_excerpt_around_time(transcript: TranscriptPayload, timestamp: float, window_seconds: float = 30.0) -> str:
    start_time = max(0.0, timestamp - window_seconds)
    end_time = timestamp + window_seconds
    nearby = [
        segment
        for segment in transcript.segments
        if segment.text.strip() and segment.end >= start_time and segment.start <= end_time
    ]
    nearby.sort(key=lambda segment: max(segment.start - timestamp, timestamp - segment.end, 0))
    selected: list[tuple[float, str]] = []
    remaining = 320
    for segment in nearby:
        text = segment.text.strip()
        if remaining < len(text) and selected:
            break
        selected.append((segment.start, text[:remaining]))
        remaining -= len(text) + 1
        if remaining <= 0:
            break
    return " ".join(text for _start, text in sorted(selected))


def _find_time_range(lines: list[str], duration: float | None) -> tuple[float, float]:
    for line in lines[:8]:
        match = TIME_RANGE_PATTERN.fullmatch(line.strip())
        if match:
            return _hhmmss_to_seconds(match.group(1)), _hhmmss_to_seconds(match.group(2))
    return 0.0, float(duration or 0)


def _find_key_times(lines: list[str]) -> list[tuple[float, str]]:
    key_times: list[tuple[float, str]] = []
    for line in lines:
        match = KEY_FRAME_PATTERN.search(line)
        if match:
            key_times.append((_hhmmss_to_seconds(match.group(1)), (match.group(2) or "").strip()))
    return key_times


def _hhmmss_to_seconds(value: str) -> float:
    hours, minutes, seconds = [int(part) for part in value.split(":")]
    return float(hours * 3600 + minutes * 60 + seconds)


def _nearest_duplicate(
    candidate: FrameCandidate,
    content_hash: str,
    prior_frames: list[tuple[FrameCandidate, str]],
    *,
    crop_hashes: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str | None, float]:
    cand_crops = crop_hashes.get(candidate.id, ()) if crop_hashes else ()
    for prior, prior_content_hash in prior_frames:
        if content_hash and content_hash == prior_content_hash:
            return prior.id, 1.0
        distance = _hamming_distance(candidate.hash, prior.hash)
        if abs(candidate.time - prior.time) <= NEAR_DUPLICATE_WINDOW_SECONDS:
            if distance <= HASH_DUPLICATE_DISTANCE:
                return prior.id, round(1.0 - (distance / HASH_BITS), 2)
        elif distance <= HASH_DUPLICATE_DISTANCE and _same_slide_layout(candidate, prior):
            return prior.id, round(1.0 - (distance / HASH_BITS), 2)
        if crop_hashes and _compatible_cross_view_slides(candidate, prior):
            prior_crops = crop_hashes.get(prior.id, ())
            cross_distances = [
                _hamming_distance(crop_hash, prior.hash)
                for crop_hash in cand_crops
            ] + [
                _hamming_distance(candidate.hash, crop_hash)
                for crop_hash in prior_crops
            ]
            if cross_distances:
                best_cross = min(cross_distances)
                if best_cross <= CROSS_VIEW_HASH_DUPLICATE_DISTANCE:
                    return prior.id, round(1.0 - (best_cross / HASH_BITS), 2)
    return None, 0.0


def _same_slide_layout(left: FrameCandidate, right: FrameCandidate) -> bool:
    # A distant editor frame can share a coarse hash while showing entirely different code.
    return (
        left.bright_ratio is not None and right.bright_ratio is not None
        and min(left.bright_ratio, right.bright_ratio) >= 0.50
        and abs(left.bright_ratio - right.bright_ratio) <= 0.08
        and left.contrast is not None and right.contrast is not None
        and abs(left.contrast - right.contrast) <= 0.03
    )


def _compatible_cross_view_slides(left: FrameCandidate, right: FrameCandidate) -> bool:
    # Match an editor-mode slide (with sidebar/toolbar) against its full-screen slideshow view.
    return (
        left.bright_ratio is not None and right.bright_ratio is not None
        and min(left.bright_ratio, right.bright_ratio) >= 0.45
        and left.contrast is not None and right.contrast is not None
        and abs(left.contrast - right.contrast) <= 0.05
    )


def _select_default_candidates(
    candidates: list[FrameCandidate], frame_limit: int, content_hashes: dict[str, str] | None = None,
    *, matched_only: bool = False, relevance: dict[str, float] | None = None,
    crop_hashes: dict[str, tuple[str, ...]] | None = None,
) -> list[FrameCandidate]:
    selected_ids: set[str] = set()
    selected_chapters: set[int] = set()
    selected_frames: list[tuple[FrameCandidate, str]] = []
    fingerprints = content_hashes or {}
    relevance = relevance or {}
    by_id = {candidate.id: candidate for candidate in candidates}

    def rank(candidate: FrameCandidate) -> tuple[bool, float]:
        prior = by_id.get(candidate.duplicate_of or "")
        return (
            prior is None or prior.chapter_index != candidate.chapter_index,
            _candidate_selection_rank(candidate) + relevance.get(candidate.id, 0.0),
        )

    ranked_candidates = sorted(candidates, key=rank, reverse=True)
    times = [candidate.time for candidate in candidates]
    video_span = (max(times) - min(times)) if len(times) >= 2 else 0.0
    min_spacing = (
        min(360.0, video_span / max(frame_limit * 2.1, 1.0))
        if video_span >= 600.0 and frame_limit >= 3
        else 0.0
    )

    for spacing in (min_spacing, 0.0) if min_spacing > 0 else (0.0,):
        for candidate in ranked_candidates:
            if len(selected_ids) >= frame_limit:
                break
            if (
                candidate.id in selected_ids
                or candidate.rejected
                or candidate.chapter_index in selected_chapters
                or UNSUITABLE_DEFAULT_FRAME_FLAGS.intersection(candidate.risk_flags)
            ):
                continue
            if matched_only and candidate.source != "note_key_moment":
                continue
            if spacing > 0 and any(abs(candidate.time - existing.time) < spacing for existing, _ in selected_frames):
                continue
            content_hash = fingerprints.get(candidate.id, "")
            duplicate_id, _similarity = _nearest_duplicate(
                candidate, content_hash, selected_frames, crop_hashes=crop_hashes,
            )
            if duplicate_id:
                continue
            selected_frames.append((candidate, content_hash))
            selected_ids.add(candidate.id)
            selected_chapters.add(candidate.chapter_index)
    result: list[FrameCandidate] = []
    for candidate in candidates:
        selected = candidate.id in selected_ids
        updates: dict = {"selected": selected}
        if selected and candidate.duplicate_of:
            updates.update(
                duplicate_of=None, similarity=0.0,
                risk_flags=[flag for flag in candidate.risk_flags if flag != "duplicate_frame"],
            )
        elif not selected and not candidate.duplicate_of:
            duplicate_id, similarity = _nearest_duplicate(
                candidate, fingerprints.get(candidate.id, ""), selected_frames, crop_hashes=crop_hashes,
            )
            if duplicate_id:
                updates.update(
                    duplicate_of=duplicate_id, similarity=similarity,
                    risk_flags=[*candidate.risk_flags, "duplicate_frame"],
                )
        result.append(candidate.model_copy(update=updates))
    return result


def _candidate_selection_rank(candidate: FrameCandidate) -> float:
    source_bonus = 0.12 if candidate.source == "note_key_moment" else 0.0
    combined_quality = (
        candidate.quality_score * 0.7
        + candidate.stability_score * 0.3
        - candidate.transition_score * 0.2
    )
    return combined_quality + source_bonus


def _hamming_distance(left: str, right: str) -> int:
    if not all(re.fullmatch(r"[0-9a-f]{16}", value) for value in (left, right)):
        return HASH_BITS
    if left == right:
        return 0
    try:
        return (int(left, 16) ^ int(right, 16)).bit_count()
    except ValueError:
        return HASH_BITS


def _require_frame_candidate_index(job_dir: Path) -> FrameCandidateIndex:
    index = load_frame_candidate_index(job_dir)
    if index is None:
        raise FileNotFoundError("Frame candidates are not available.")
    return index


def _require_candidate(index: FrameCandidateIndex, candidate_id: str) -> FrameCandidate:
    for candidate in index.candidates:
        if candidate.id == candidate_id:
            return candidate
    raise FileNotFoundError(f"Frame candidate not found: {candidate_id}")
