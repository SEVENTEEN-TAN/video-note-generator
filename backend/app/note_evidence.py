from __future__ import annotations

import hashlib
import re
import unicodedata
from pathlib import Path

from pydantic import BaseModel, Field

from .llm import anchor_note_draft_to_segments, transcript_segment_id
from .models import Chapter, NoteDraft, NoteVersionIndex, ReviewDraft, TranscriptPayload, TranscriptSegment
from .time_utils import parse_note_quote_time, quote_time_in_chapter
from .transcript_corrections import load_preferred_transcript_payload


EVIDENCE_FILENAME = "evidence.json"
VIDEO_TIMECODE_PATTERN = re.compile(
    r"(?<![\d:：])\d{1,3}[:：][0-5]\d[:：][0-5]\d(?:[.,，．]\d{1,3})?(?![\d:：])"
)
NUMERIC_CLAIM_PATTERN = re.compile(
    r"(?<![\d][.,])(?<![A-Za-z0-9_])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
    r"(?:\s*(?:%|％|倍|个|年|月|日|小时|分钟|秒|元|美元|万元|亿元|GB|MB|TB|KB))?"
    r"(?![A-Za-z0-9_]|\.\d)",
    re.IGNORECASE,
)
CHINESE_NUMERAL_PATTERN = re.compile(
    r"(?:百分之)?[零〇一二两三四五六七八九十百千万]+(?:点[零〇一二三四五六七八九]+)?"
    r"(?:%|％|倍|个|年|月|日|小时|分钟|秒|元|美元|万元|亿元)?"
)
_CHINESE_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CHINESE_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
TECHNICAL_IDENTIFIER_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"[A-Za-z]+[-_.+]\d+(?:[.-]\d+)*[A-Za-z0-9]*"
    r"|[A-Za-z]*\d+[A-Za-z][A-Za-z0-9-]*"
    r"|[A-Z]{2,}"
    r")(?![A-Za-z0-9_])"
)
EVIDENCE_ASCII_TOKEN_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z][A-Za-z0-9_.-]*(?![A-Za-z0-9_])"
)
INLINE_ACRONYM_DEF_PATTERN = re.compile(
    r"([\u4e00-\u9fffA-Za-z][\u4e00-\u9fffA-Za-z0-9\s/-]{1,28}?)\s*[（(]\s*([A-Z][A-Za-z0-9_-]{1,15})\s*[）)]"
)
BILINGUAL_TECHNICAL_ALIASES: dict[str, tuple[str, ...]] = {
    "ae": ("autoencoder", "auto-encoder", "自编码器", "自编码"),
    "dae": ("denoisingautoencoder", "denoising", "降噪自编码器", "去噪自编码器", "降噪自编码", "去噪自编码"),
    "vae": ("variationalautoencoder", "variational", "变分自编码器", "变分自编码"),
    "bce": ("binarycrossentropy", "二元交叉熵", "二分类交叉熵", "交叉熵"),
    "mse": ("meansquarederror", "均方误差", "平方误差"),
    "kl": ("kullback", "散度", "相对熵"),
    "elbo": ("evidencelowerbound", "证据下界", "变分下界"),
    "cnn": ("convolutional", "卷积神经网络", "卷积网络"),
    "rnn": ("recurrent", "循环神经网络"),
    "dnn": ("deepneural", "深度神经网络", "全连接"),
    "mlp": ("multilayerperceptron", "多层感知机"),
    "gan": ("generativeadversarial", "生成对抗网络"),
    "llm": ("largelanguagemodel", "大模型", "大语言模型"),
    "nlp": ("naturallanguage", "自然语言处理"),
    "sgd": ("stochasticgradient", "随机梯度下降"),
    "api": ("接口", "方法", "函数"),
    "gpu": ("显卡", "图形处理器", "cuda"),
    "cpu": ("处理器",),
    "conv2d": ("卷积层", "二维卷积", "卷积"),
    "convtranspose2d": ("反卷积", "转置卷积", "上采样"),
    "mnist": ("手写数字", "mlist", "m-list", "amnist"),
    "covid-19": ("covid", "新冠", "肺炎"),
    "prml": ("patternrecognition", "bishop"),
    "unet": ("u-net", "u型", "u形"),
    "clip": ("提示词", "图文对齐"),
}


class ChapterEvidence(BaseModel):
    chapter_index: int
    title: str
    start_segment_id: str | None = None
    end_segment_id: str | None = None
    segment_ids: list[str] = Field(default_factory=list)
    reference_valid: bool = False


class KeyMomentEvidence(BaseModel):
    moment_index: int
    segment_id: str | None = None
    reference_valid: bool = False


class NoteEvidenceIndex(BaseModel):
    schema_version: int = 1
    transcript_sha256: str
    transcript_segment_count: int
    chapters: list[ChapterEvidence] = Field(default_factory=list)
    key_moments: list[KeyMomentEvidence] = Field(default_factory=list)


class EvidenceAudit(BaseModel):
    transcript_changed: bool = False
    invalid_chapter_references: list[int] = Field(default_factory=list)
    invalid_key_moment_references: list[int] = Field(default_factory=list)
    unsupported_numeric_claims: dict[int, list[str]] = Field(default_factory=dict)
    unsupported_technical_identifiers: dict[int, list[str]] = Field(default_factory=dict)
    out_of_chapter_quote_times: dict[int, list[str]] = Field(default_factory=dict)


def load_note_transcript(job_dir: Path) -> TranscriptPayload:
    try:
        return TranscriptPayload.model_validate(load_preferred_transcript_payload(job_dir))
    except (FileNotFoundError, OSError, ValueError):
        return TranscriptPayload()


def reconcile_note_replay(
    draft: NoteDraft,
    segments: list[TranscriptSegment],
    duration: float | None = None,
) -> NoteDraft:
    """Resolve chapter and frame anchors, then retain verifiable local replay links."""

    if segments and any(chapter.start_segment_id or chapter.end_segment_id for chapter in draft.chapters):
        draft = _anchor_replay(draft, segments, duration)
        repaired_chapters = _repair_shifted_chapters(draft.chapters, segments)
        if repaired_chapters != draft.chapters:
            draft = _anchor_replay(draft.model_copy(update={"chapters": repaired_chapters}), segments, duration)

    chapters = []
    for chapter in draft.chapters:
        quotes = []
        seen = set()
        for value in chapter.quote_times:
            quote = parse_note_quote_time(value)
            if (
                quote is not None
                and quote not in seen
                and quote_time_in_chapter(quote, chapter.start_time, chapter.end_time)
                and (not segments or any(_segment_supports_quote(segment, quote) for segment in segments))
            ):
                quotes.append(value.strip().strip("`").strip())
                seen.add(quote)
        chapters.append(chapter.model_copy(update={"quote_times": quotes}))
    return draft.model_copy(update={"chapters": chapters})


def _anchor_replay(draft: NoteDraft, segments: list[TranscriptSegment], duration: float | None) -> NoteDraft:
    if not draft.visual_anchors:
        return anchor_note_draft_to_segments(draft, segments, duration)
    moment_count = len(draft.key_moments)
    combined = draft.model_copy(update={"key_moments": [*draft.key_moments, *draft.visual_anchors]})
    anchored = anchor_note_draft_to_segments(combined, segments, duration)
    return anchored.model_copy(update={
        "key_moments": anchored.key_moments[:moment_count],
        "visual_anchors": anchored.key_moments[moment_count:],
    })


def _repair_shifted_chapters(chapters: list[Chapter], segments: list[TranscriptSegment]) -> list[Chapter]:
    # Only split a following chapter when the misplaced chapter has independent
    # topic evidence in its lead-in and the three original ranges share edges.
    repaired = list(chapters)
    ordered_segments = sorted(segments, key=lambda segment: (segment.start, segment.end))
    segment_ids = [transcript_segment_id(segment) for segment in ordered_segments]
    index_by_id = {segment_id: index for index, segment_id in enumerate(segment_ids)}
    for index in range(1, len(chapters) - 1):
        previous, current, following = repaired[index - 1 : index + 2]
        if previous.end_segment_id != current.start_segment_id or current.end_segment_id != following.start_segment_id:
            continue
        first = index_by_id.get(current.start_segment_id or "")
        edge = index_by_id.get(following.start_segment_id or "")
        last = index_by_id.get(following.end_segment_id or "")
        if first is None or edge is None or last is None or not first < edge < last:
            continue
        displaced = _parse_distinct_quotes(current)
        following_quotes = [
            quote for quote in _parse_distinct_quotes(following)
            if quote_time_in_chapter(quote, following.start_time, following.end_time)
        ]
        if len(displaced) < 2 or len(following_quotes) < 2:
            continue
        if any(
            quote_time_in_chapter(quote, current.start_time, current.end_time)
            or not quote_time_in_chapter(quote, following.start_time, following.end_time)
            for quote in displaced
        ):
            continue
        next_quote = following_quotes[0]
        if max(quote[1] for quote in displaced) >= next_quote[0]:
            continue
        split = next((
            position for position in range(edge + 1, last + 1)
            if _segment_supports_quote(ordered_segments[position], next_quote)
        ), None)
        if split is None or not all(
            any(_segment_supports_quote(segment, quote) for segment in ordered_segments[edge:split])
            for quote in displaced
        ):
            continue
        old_evidence = _compact_topic_text(" ".join(segment.text for segment in ordered_segments[first:edge]))
        moved_evidence = _compact_topic_text(" ".join(
            segment.text for segment in ordered_segments[edge:split]
            if any(_segment_supports_quote(segment, quote) for quote in displaced)
        ))
        neighbor_titles = _compact_topic_text(f"{previous.title} {following.title}")
        title_terms = {_compact_topic_text(term) for term in re.findall(r"[A-Za-z][A-Za-z0-9_]{3,}", current.title)}
        if not any(term in moved_evidence and term not in old_evidence and term not in neighbor_titles for term in title_terms):
            continue
        repaired[index - 1] = previous.model_copy(update={"end_segment_id": segment_ids[edge - 1]})
        repaired[index] = current.model_copy(update={
            "start_segment_id": segment_ids[edge], "end_segment_id": segment_ids[split - 1],
        })
        repaired[index + 1] = following.model_copy(update={"start_segment_id": segment_ids[split]})
    return repaired


def _parse_distinct_quotes(chapter: Chapter) -> list[tuple[int, int]]:
    return sorted({quote for value in chapter.quote_times if (quote := parse_note_quote_time(value)) is not None})


def _compact_topic_text(text: str) -> str:
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", unicodedata.normalize("NFKC", text).casefold())


def _segment_supports_quote(segment: TranscriptSegment, quote: tuple[int, int]) -> bool:
    return segment.start < quote[1] + 1 and segment.end > quote[0]


def build_note_evidence_index(
    job_dir: Path, draft: NoteDraft, *, transcript: TranscriptPayload | None = None,
) -> NoteEvidenceIndex:
    if transcript is None:
        transcript = load_note_transcript(job_dir)
    segments = sorted(transcript.segments, key=lambda segment: (segment.start, segment.end, segment.text))
    segment_ids = [transcript_segment_id(segment) for segment in segments]
    index_by_id = {segment_id: index for index, segment_id in enumerate(segment_ids)}
    chapters: list[ChapterEvidence] = []
    for chapter_index, chapter in enumerate(draft.chapters):
        start_index = index_by_id.get(str(chapter.start_segment_id or ""))
        end_index = index_by_id.get(str(chapter.end_segment_id or ""))
        reference_valid = start_index is not None and end_index is not None
        if reference_valid:
            lower, upper = sorted((start_index, end_index))
            covered_ids = segment_ids[lower : upper + 1]
        else:
            covered_ids = [
                segment_id
                for segment_id, segment in zip(segment_ids, segments)
                if segment.end >= chapter.start_time and segment.start <= chapter.end_time
            ]
        chapters.append(
            ChapterEvidence(
                chapter_index=chapter_index,
                title=chapter.title,
                start_segment_id=chapter.start_segment_id,
                end_segment_id=chapter.end_segment_id,
                segment_ids=covered_ids,
                reference_valid=reference_valid,
            )
        )

    key_moments = [
        KeyMomentEvidence(
            moment_index=index,
            segment_id=moment.segment_id,
            reference_valid=str(moment.segment_id or "") in index_by_id,
        )
        for index, moment in enumerate(draft.key_moments)
    ]
    return NoteEvidenceIndex(
        transcript_sha256=transcript_fingerprint(transcript),
        transcript_segment_count=len(segments),
        chapters=chapters,
        key_moments=key_moments,
    )


def load_note_version_evidence(
    job_dir: Path,
    version_id: str | None = None,
) -> tuple[NoteDraft, NoteEvidenceIndex, TranscriptPayload] | None:
    index_path = job_dir / "note_versions" / "versions.json"
    if not index_path.exists():
        return None
    try:
        version_index = NoteVersionIndex.model_validate_json(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    resolved_version_id = version_id or version_index.active_version_id
    if not resolved_version_id or not _safe_version_id(resolved_version_id):
        return None
    version = next((item for item in version_index.versions if item.id == resolved_version_id), None)
    if version is None:
        return None
    try:
        draft_path = _resolve_job_path(
            job_dir,
            version.draft_path or f"note_versions/{resolved_version_id}/draft.json",
        )
        evidence_path = _resolve_job_path(
            job_dir,
            version.evidence_path or f"note_versions/{resolved_version_id}/{EVIDENCE_FILENAME}",
        )
        draft = NoteDraft.model_validate_json(draft_path.read_text(encoding="utf-8"))
        evidence = NoteEvidenceIndex.model_validate_json(evidence_path.read_text(encoding="utf-8"))
        transcript = TranscriptPayload.model_validate(load_preferred_transcript_payload(job_dir))
    except (OSError, ValueError):
        return None
    return draft, evidence, transcript


def load_active_note_evidence(job_dir: Path) -> tuple[NoteDraft, NoteEvidenceIndex, TranscriptPayload] | None:
    return load_note_version_evidence(job_dir)


def audit_active_note_evidence(job_dir: Path) -> EvidenceAudit | None:
    loaded = load_active_note_evidence(job_dir)
    if loaded is None:
        return None
    draft, evidence, transcript = loaded
    segments_by_id = {
        transcript_segment_id(segment): segment
        for segment in transcript.segments
    }
    current_segment_ids = set(segments_by_id)
    transcript_changed = (
        evidence.transcript_sha256 != transcript_fingerprint(transcript)
        or evidence.transcript_segment_count != len(transcript.segments)
    )
    invalid_chapters = [
        chapter.chapter_index
        for chapter in evidence.chapters
        if (
            not chapter.reference_valid
            or str(chapter.start_segment_id or "") not in current_segment_ids
            or str(chapter.end_segment_id or "") not in current_segment_ids
            or any(segment_id not in current_segment_ids for segment_id in chapter.segment_ids)
        )
    ]
    invalid_moments = [
        moment.moment_index
        for moment in evidence.key_moments
        if not moment.reference_valid or str(moment.segment_id or "") not in current_segment_ids
    ]
    unsupported_numbers: dict[int, list[str]] = {}
    unsupported_identifiers: dict[int, list[str]] = {}
    misplaced_quotes: dict[int, list[str]] = {}
    for chapter_evidence in evidence.chapters:
        if chapter_evidence.chapter_index >= len(draft.chapters):
            continue
        chapter = draft.chapters[chapter_evidence.chapter_index]
        outside = _out_of_chapter_quotes(chapter.quote_times, chapter.start_time, chapter.end_time)
        if outside:
            misplaced_quotes[chapter_evidence.chapter_index] = outside
        claim_text = "\n".join([chapter.title, *chapter.bullets, chapter.detail])
        evidence_text = " ".join(
            segments_by_id[segment_id].text
            for segment_id in chapter_evidence.segment_ids
            if segment_id in segments_by_id
        )
        missing_numbers, missing_identifiers = audit_claim_text(claim_text, evidence_text)
        if missing_numbers:
            unsupported_numbers[chapter_evidence.chapter_index] = missing_numbers
        if missing_identifiers:
            unsupported_identifiers[chapter_evidence.chapter_index] = missing_identifiers

    return EvidenceAudit(
        transcript_changed=transcript_changed,
        invalid_chapter_references=invalid_chapters,
        invalid_key_moment_references=invalid_moments,
        unsupported_numeric_claims=unsupported_numbers,
        unsupported_technical_identifiers=unsupported_identifiers,
        out_of_chapter_quote_times=misplaced_quotes,
    )


def audit_review_draft_evidence(job_dir: Path, review_draft: ReviewDraft) -> EvidenceAudit:
    transcript = load_note_transcript(job_dir)
    segments_by_id = {
        transcript_segment_id(segment): segment
        for segment in transcript.segments
    }
    current_segment_ids = set(segments_by_id)
    current_fingerprint = transcript_fingerprint(transcript)
    transcript_changed = bool(
        review_draft.source_transcript_sha256
        and review_draft.source_transcript_sha256 != current_fingerprint
    )
    invalid_chapters: list[int] = []
    unsupported_numbers: dict[int, list[str]] = {}
    unsupported_identifiers: dict[int, list[str]] = {}
    misplaced_quotes: dict[int, list[str]] = {}
    for paragraph in review_draft.paragraphs:
        outside = _out_of_chapter_quotes(
            review_quote_times(paragraph.body), paragraph.start_time, paragraph.end_time,
        )
        if outside:
            misplaced_quotes[paragraph.chapter_index] = outside
        segment_ids = paragraph.evidence_segment_ids or [
            segment.segment_id
            for segment in paragraph.subtitle_segments
            if segment.segment_id
        ]
        reference_valid = bool(segment_ids) and all(
            segment_id in current_segment_ids
            for segment_id in segment_ids
        )
        if not paragraph.evidence_reference_valid or not reference_valid:
            invalid_chapters.append(paragraph.chapter_index)
        evidence_text = " ".join(
            segments_by_id[segment_id].text
            for segment_id in segment_ids
            if segment_id in segments_by_id
        )
        missing_numbers, missing_identifiers = audit_claim_text(
            "\n".join([paragraph.title, paragraph.body]),
            evidence_text,
        )
        if missing_numbers:
            unsupported_numbers[paragraph.chapter_index] = missing_numbers
        if missing_identifiers:
            unsupported_identifiers[paragraph.chapter_index] = missing_identifiers

    invalid_moments: list[int] = []
    loaded = load_note_version_evidence(job_dir, review_draft.note_version_id)
    if loaded is not None:
        _, evidence, _ = loaded
        invalid_moments = [
            moment.moment_index
            for moment in evidence.key_moments
            if not moment.reference_valid or str(moment.segment_id or "") not in current_segment_ids
        ]
    return EvidenceAudit(
        transcript_changed=transcript_changed,
        invalid_chapter_references=sorted(set(invalid_chapters)),
        invalid_key_moment_references=invalid_moments,
        unsupported_numeric_claims=unsupported_numbers,
        unsupported_technical_identifiers=unsupported_identifiers,
        out_of_chapter_quote_times=misplaced_quotes,
    )


def _out_of_chapter_quotes(values: list[str], start: float, end: float) -> list[str]:
    return list(dict.fromkeys(
        value for value in values
        if (quote := parse_note_quote_time(value)) is not None and not quote_time_in_chapter(quote, start, end)
    ))


def review_quote_times(body: str) -> list[str]:
    values: list[str] = []
    in_references = False
    for line in body.splitlines():
        stripped = line.strip()
        if stripped in {"参考时间：", "参考时间:"}:
            in_references = True
        elif in_references and stripped.startswith("- ") and parse_note_quote_time(stripped[2:]) is not None:
            values.append(stripped[2:].strip().strip("`"))
        elif stripped:
            in_references = False
    return values


def audit_claim_text(claim_text: str, evidence_text: str) -> tuple[list[str], list[str]]:
    return (
        _unsupported_numeric_claims(
            _extract_numeric_claims(claim_text),
            _extract_evidence_numeric_claims(evidence_text),
        ),
        _unsupported_technical_identifiers(
            _extract_technical_identifiers(claim_text),
            _extract_evidence_technical_identifiers(evidence_text),
            claim_text=claim_text,
            evidence_text=evidence_text,
        ),
    )


def _extract_evidence_technical_identifiers(text: str) -> list[str]:
    identifiers = _extract_technical_identifiers(text)
    # Chinese ASR transcripts often transcribe acronyms in lowercase (e.g. "vae", "kl", "mse")
    # or directly adjacent to Chinese characters without spaces.
    identifiers.extend(_unique_matches(EVIDENCE_ASCII_TOKEN_PATTERN, text))
    return identifiers


def _unsupported_technical_identifiers(
    claims: list[str],
    evidence_claims: list[str],
    *,
    claim_text: str,
    evidence_text: str,
) -> list[str]:
    normalized_evidence_tokens = {
        _normalize_evidence_text(value)
        for value in evidence_claims
    }
    normalized_evidence_blob = _normalize_evidence_text(evidence_text)
    inline_defs: dict[str, list[str]] = {}
    for term, acronym in INLINE_ACRONYM_DEF_PATTERN.findall(claim_text):
        key = _normalize_evidence_text(acronym)
        norm_term = _normalize_evidence_text(term)
        if key and len(norm_term) >= 2:
            inline_defs.setdefault(key, []).append(norm_term)

    missing: list[str] = []
    for claim in claims:
        normalized = _normalize_evidence_text(claim)
        if normalized in normalized_evidence_tokens:
            continue
        aliases = BILINGUAL_TECHNICAL_ALIASES.get(normalized, ())
        if aliases and any(alias in normalized_evidence_blob for alias in aliases):
            continue
        defined_terms = inline_defs.get(normalized, ())
        if defined_terms and any(term in normalized_evidence_blob for term in defined_terms):
            continue
        missing.append(claim)
    return missing[:8]


def _extract_numeric_claims(text: str) -> list[str]:
    # Video timecodes locate evidence. Their components are not numeric claims.
    return _unique_matches(NUMERIC_CLAIM_PATTERN, VIDEO_TIMECODE_PATTERN.sub(" ", text))


def _parse_chinese_integer(text: str) -> int | None:
    if not text:
        return None
    if all(char in _CHINESE_DIGITS for char in text):
        if len(text) == 1:
            return _CHINESE_DIGITS[text]
        # Spoken digit sequences like "五一二" -> 512 or "二零二五" -> 2025
        value = 0
        for char in text:
            value = value * 10 + _CHINESE_DIGITS[char]
        return value
    total = 0
    section = 0
    current = 0
    has_digit = False
    for char in text:
        if char in _CHINESE_DIGITS:
            current = _CHINESE_DIGITS[char]
            has_digit = True
        elif char in _CHINESE_UNITS:
            unit = _CHINESE_UNITS[char]
            if unit == 10000:
                section = (section + (current if has_digit else 1)) * unit
                total += section
                section = 0
            else:
                if not has_digit and unit == 10:
                    current = 1
                elif not has_digit:
                    return None
                section += current * unit
            current = 0
            has_digit = False
        else:
            return None
    return total + section + current


def _extract_chinese_numeric_equivalents(text: str) -> list[str]:
    values: list[str] = []
    for match in CHINESE_NUMERAL_PATTERN.finditer(text):
        token = match.group(0)
        is_percent = token.startswith("百分之")
        if is_percent:
            token = token[3:]
        unit = ""
        for suffix in ("小时", "分钟", "美元", "万元", "亿元", "%", "％", "倍", "个", "年", "月", "日", "秒", "元"):
            if token.endswith(suffix):
                unit = "%" if suffix == "％" else suffix
                token = token[: -len(suffix)]
                break
        if not token:
            continue
        if "点" in token:
            int_part, frac_part = token.split("点", 1)
            if not frac_part or not all(ch in _CHINESE_DIGITS for ch in frac_part):
                continue
            parsed_int = _parse_chinese_integer(int_part) if int_part else 0
            if parsed_int is None:
                continue
            frac_digits = "".join(str(_CHINESE_DIGITS[ch]) for ch in frac_part)
            num_str = f"{parsed_int}.{frac_digits}"
        else:
            parsed_int = _parse_chinese_integer(token)
            if parsed_int is None:
                continue
            num_str = str(parsed_int)
        if is_percent:
            values.append(f"{num_str}%")
        elif unit:
            values.append(f"{num_str}{unit}")
            if unit == "个":
                values.append(num_str)
        else:
            values.append(num_str)
    return values


def _extract_evidence_numeric_claims(text: str) -> list[str]:
    cleaned = VIDEO_TIMECODE_PATTERN.sub(" ", text)
    claims = _extract_numeric_claims(cleaned)
    claims.extend(_extract_chinese_numeric_equivalents(cleaned))
    return claims


def _numeric_claim_variants(value: str) -> set[str]:
    normalized = _normalize_evidence_text(value)
    variants = {normalized}
    if normalized.endswith("％"):
        variants.add(f"{normalized[:-1]}%")
    # Canonicalize trailing .0 (e.g. "1.0" <-> "1")
    num_match = re.fullmatch(r"(\d+(?:\.\d+)?)(.*)", normalized)
    if num_match:
        num_part, unit_part = num_match.groups()
        if "." in num_part:
            stripped = num_part.rstrip("0").rstrip(".")
            variants.add(f"{stripped}{unit_part}")
        if unit_part == "个":
            variants.add(num_part)
    return variants


def _unsupported_numeric_claims(claims: list[str], evidence_claims: list[str]) -> list[str]:
    normalized_evidence: set[str] = set()
    for value in evidence_claims:
        normalized_evidence.update(_numeric_claim_variants(value))
    missing = [
        claim
        for claim in claims
        if not _numeric_claim_variants(claim).intersection(normalized_evidence)
    ]
    return missing[:8]


_MATH_SUBSCRIPT_IDENTIFIER = re.compile(
    r"^(?:mu|sigma|alpha|beta|gamma|delta|theta|lambda|epsilon|eps|eta|phi|psi|omega|logvar|var)_\d+$",
    re.IGNORECASE,
)


def _extract_technical_identifiers(text: str) -> list[str]:
    return [
        value
        for value in _unique_matches(TECHNICAL_IDENTIFIER_PATTERN, text)
        if not value.isdigit() and not _MATH_SUBSCRIPT_IDENTIFIER.match(value)
    ]


def _unique_matches(pattern: re.Pattern[str], text: str) -> list[str]:
    values: list[str] = []
    seen: set[str] = set()
    for match in pattern.finditer(text):
        value = match.group(0).strip()
        normalized = _normalize_evidence_text(value)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        values.append(value)
    return values


def _unsupported_claims(claims: list[str], evidence_claims: list[str]) -> list[str]:
    normalized_evidence = {
        _normalize_evidence_text(value)
        for value in evidence_claims
    }
    missing = [
        claim
        for claim in claims
        if _normalize_evidence_text(claim) not in normalized_evidence
    ]
    return missing[:8]


def _normalize_evidence_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = re.sub(r"(?<=\d),(?=\d)", "", normalized)
    return re.sub(r"\s+", "", normalized)


def transcript_fingerprint(transcript: TranscriptPayload) -> str:
    ordered = TranscriptPayload(
        text=transcript.text,
        segments=sorted(
            transcript.segments,
            key=lambda segment: (segment.start, segment.end, segment.text),
        ),
    )
    return hashlib.sha256(ordered.model_dump_json().encode("utf-8")).hexdigest()


def _safe_version_id(version_id: str) -> bool:
    return bool(version_id) and version_id not in {".", ".."} and "/" not in version_id and "\\" not in version_id


def _resolve_job_path(job_dir: Path, relative_path: str) -> Path:
    if not relative_path or Path(relative_path).is_absolute():
        raise ValueError("Evidence path must be job-relative.")
    root = job_dir.resolve()
    candidate = (root / relative_path).resolve()
    if candidate == root or root not in candidate.parents:
        raise ValueError("Evidence path escapes the job directory.")
    return candidate
