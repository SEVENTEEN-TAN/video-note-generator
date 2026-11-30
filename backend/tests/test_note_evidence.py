from __future__ import annotations

import json

from backend.app.llm import transcript_segment_id
from backend.app.models import Chapter, KeyMoment, NoteDraft, TranscriptSegment
from backend.app.note_evidence import (
    _extract_numeric_claims,
    _extract_technical_identifiers,
    audit_active_note_evidence,
    audit_claim_text,
    audit_review_draft_evidence,
    build_note_evidence_index,
    reconcile_note_replay,
)
from backend.app.note_versions import create_note_version_from_draft, load_note_version_draft
from backend.app.models import JobConfig, NoteLanguage, TranscriptionMode
from backend.app.review_drafts import build_review_draft


def write_transcript(job_dir, segments: list[TranscriptSegment]) -> None:
    (job_dir / "transcript.json").write_text(
        json.dumps(
            {
                "text": " ".join(segment.text for segment in segments),
                "segments": [segment.model_dump(mode="json") for segment in segments],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def fake_extract_frame(_video, output, timestamp, _duration) -> float:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"jpg")
    return timestamp


def note_config() -> JobConfig:
    return JobConfig(
        transcription_mode=TranscriptionMode.local_faster_whisper,
        transcription_model="small",
        note_api_key="secret",
        note_model="gpt-5.5",
        note_language=NoteLanguage.en,
        original_filename="input.mp4",
    )


def test_evidence_index_expands_chapter_segment_range(tmp_path) -> None:
    segments = [
        TranscriptSegment(start=0, end=5, text="Opening"),
        TranscriptSegment(start=5, end=10, text="Middle"),
        TranscriptSegment(start=10, end=15, text="Closing"),
    ]
    write_transcript(tmp_path, segments)
    draft = NoteDraft(
        title="Evidence",
        chapters=[
            Chapter(
                title="Whole",
                start_time=0,
                end_time=15,
                start_segment_id=transcript_segment_id(segments[0]),
                end_segment_id=transcript_segment_id(segments[2]),
            )
        ],
        key_moments=[
            KeyMoment(
                time=7,
                reason="Middle",
                segment_id=transcript_segment_id(segments[1]),
            )
        ],
    )

    evidence = build_note_evidence_index(tmp_path, draft)

    assert evidence.chapters[0].reference_valid is True
    assert evidence.chapters[0].segment_ids == [transcript_segment_id(segment) for segment in segments]
    assert evidence.key_moments[0].reference_valid is True


def test_version_exports_rebased_replay_with_verified_chapter_boundaries(tmp_path, monkeypatch) -> None:
    segments = [
        TranscriptSegment(start=0, end=10, text="Freeze the pretrained layers."),
        TranscriptSegment(start=10, end=15, text="Only train the new classifier."),
        TranscriptSegment(start=15, end=20, text="Print the trainable parameters."),
        TranscriptSegment(start=20, end=25, text="Start the data transformations."),
        TranscriptSegment(start=25, end=30, text="Load the two folders with image folder."),
        TranscriptSegment(start=30, end=40, text="Assign class indices and batches."),
        TranscriptSegment(start=40, end=43, text="Use cross entropy for training."),
        TranscriptSegment(start=43, end=49, text="Calculate the evaluation accuracy."),
        TranscriptSegment(start=49, end=55, text="End the training loop."),
    ]
    write_transcript(tmp_path, segments)
    segment_ids = [transcript_segment_id(segment) for segment in segments]
    draft = NoteDraft(
        title="A course",
        chapters=[
            Chapter(title="Transfer learning", start_segment_id=segment_ids[0], end_segment_id=segment_ids[1]),
            Chapter(
                title="ImageFolder setup", start_segment_id=segment_ids[1], end_segment_id=segment_ids[3],
                quote_times=["00:00:26 - 00:00:28", "00:00:32 - 00:00:34"],
            ),
            Chapter(
                title="Training loop", start_segment_id=segment_ids[3], end_segment_id=segment_ids[-1],
                quote_times=["00:00:40 - 00:00:42", "00:00:44 - 00:00:46", "00:05:00 - 00:05:01"],
            ),
        ],
        key_moments=[
            KeyMoment(time=16, reason="Trainable layers", chapter_index=1, segment_id=segment_ids[2]),
            KeyMoment(time=26, reason="ImageFolder", chapter_index=2, segment_id=segment_ids[4]),
        ],
    )
    monkeypatch.setattr("backend.app.note_versions.extract_frame", fake_extract_frame)
    version = create_note_version_from_draft(
        job_dir=tmp_path, video_path=tmp_path / "input.mp4", draft=draft, duration=55, config=note_config(),
    )

    stored = load_note_version_draft(tmp_path, version.id)
    assert stored is not None
    assert [(chapter.start_time, chapter.end_time) for chapter in stored.chapters] == [(0, 20), (20, 40), (40, 55)]
    assert [moment.chapter_index for moment in stored.visual_anchors] == [0, 1]
    assert stored.chapters[1].quote_times == draft.chapters[1].quote_times
    assert stored.chapters[2].quote_times == draft.chapters[2].quote_times[:2]
    note = (tmp_path / version.note_path).read_text(encoding="utf-8-sig")
    assert "`00:00:20 - 00:00:40`" in note
    assert "`00:00:26 - 00:00:28`" in note
    assert "00:05:00" not in note
    assert audit_review_draft_evidence(tmp_path, build_review_draft(tmp_path)).out_of_chapter_quote_times == {}

    unrelated = draft.chapters[1].model_copy(update={"title": "Checkpoint storage"})
    proposed = draft.model_copy(update={"chapters": [draft.chapters[0], unrelated, draft.chapters[2]]})
    unchanged = reconcile_note_replay(proposed, segments, 55)
    assert unchanged.chapters[1].start_segment_id == segment_ids[1]
    assert unchanged.chapters[1].quote_times == []


def test_legacy_review_keeps_chapter_range_and_flags_cross_chapter_reference(tmp_path) -> None:
    (tmp_path / "note.md").write_text(
        "# Course\n\n### Data pipeline\n\n`00:00:10 - 00:00:20`\n\n"
        "Practice with ImageFolder.\n\n参考时间：\n"
        "- `00:00:18 - 00:00:20`\n- `00:00:30 - 00:00:32`\n",
        encoding="utf-8",
    )
    draft = build_review_draft(tmp_path)

    assert draft.paragraphs[0].start_time == 10
    assert draft.paragraphs[0].end_time == 20
    assert "`00:00:18 - 00:00:20`" in draft.paragraphs[0].body
    assert audit_review_draft_evidence(tmp_path, draft).out_of_chapter_quote_times == {0: ["00:00:30 - 00:00:32"]}


def test_evidence_audit_flags_claims_missing_from_bound_transcript(tmp_path, monkeypatch) -> None:
    segments = [
        TranscriptSegment(start=0, end=10, text="MCP supports 3 tools in this demonstration."),
    ]
    write_transcript(tmp_path, segments)
    video_path = tmp_path / "source_video" / "input.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    segment_id = transcript_segment_id(segments[0])
    draft = NoteDraft(
        title="Evidence",
        chapters=[
            Chapter(
                title="MCP 2026",
                start_time=0,
                end_time=10,
                start_segment_id=segment_id,
                end_segment_id=segment_id,
                bullets=["The demo uses 9 tools and GPT-9."],
            )
        ],
        key_moments=[KeyMoment(time=5, reason="Demo", segment_id=segment_id)],
    )
    monkeypatch.setattr("backend.app.note_versions.extract_frame", fake_extract_frame)
    create_note_version_from_draft(
        job_dir=tmp_path,
        video_path=video_path,
        draft=draft,
        duration=10,
        config=note_config(),
        version_id="note_001",
    )

    audit = audit_active_note_evidence(tmp_path)

    assert audit is not None
    assert "9" in audit.unsupported_numeric_claims[0]
    assert "2026" in audit.unsupported_numeric_claims[0]
    assert "GPT-9" in audit.unsupported_technical_identifiers[0]
    assert audit.invalid_chapter_references == []


def test_evidence_claim_extractors_keep_versioned_identifiers_and_exact_numbers() -> None:
    assert _extract_technical_identifiers("MCP, GPT-9 and Claude-3.5") == [
        "MCP",
        "GPT-9",
        "Claude-3.5",
    ]
    assert _extract_numeric_claims("19 tools") == ["19"]


def test_numeric_evidence_matches_values_attached_to_chinese_words() -> None:
    numbers, _ = audit_claim_text(
        "加噪强度为0.3，内存32GB，层数为16。代码中出现Conv2d和x0.4。",
        "乘上0.3以后开始训练，内存32 GB。",
    )

    assert numbers == ["16"]


def test_evidence_audit_does_not_support_number_by_substring(tmp_path, monkeypatch) -> None:
    segments = [TranscriptSegment(start=0, end=10, text="The demo uses 19 tools.")]
    write_transcript(tmp_path, segments)
    video_path = tmp_path / "source_video" / "input.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    segment_id = transcript_segment_id(segments[0])
    draft = NoteDraft(
        title="Evidence",
        chapters=[
            Chapter(
                title="Demo",
                start_time=0,
                end_time=10,
                start_segment_id=segment_id,
                end_segment_id=segment_id,
                bullets=["The demo uses 9 tools."],
            )
        ],
    )
    monkeypatch.setattr("backend.app.note_versions.extract_frame", fake_extract_frame)
    create_note_version_from_draft(
        job_dir=tmp_path,
        video_path=video_path,
        draft=draft,
        duration=10,
        config=note_config(),
        version_id="note_001",
    )

    audit = audit_active_note_evidence(tmp_path)

    assert audit is not None
    assert audit.unsupported_numeric_claims == {0: ["9"]}


def test_evidence_audit_detects_transcript_change_and_recomputes_references(tmp_path, monkeypatch) -> None:
    segments = [TranscriptSegment(start=0, end=10, text="MCP supports 3 tools.")]
    write_transcript(tmp_path, segments)
    video_path = tmp_path / "source_video" / "input.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    segment_id = transcript_segment_id(segments[0])
    draft = NoteDraft(
        title="Evidence",
        chapters=[
            Chapter(
                title="MCP",
                start_time=0,
                end_time=10,
                start_segment_id=segment_id,
                end_segment_id=segment_id,
            )
        ],
        key_moments=[KeyMoment(time=5, reason="Demo", segment_id=segment_id)],
    )
    monkeypatch.setattr("backend.app.note_versions.extract_frame", fake_extract_frame)
    create_note_version_from_draft(
        job_dir=tmp_path,
        video_path=video_path,
        draft=draft,
        duration=10,
        config=note_config(),
        version_id="note_001",
    )
    write_transcript(
        tmp_path,
        [TranscriptSegment(start=0, end=10, text="MCP supports 4 tools.")],
    )

    audit = audit_active_note_evidence(tmp_path)

    assert audit is not None
    assert audit.transcript_changed is True
    assert audit.invalid_chapter_references == [0]
    assert audit.invalid_key_moment_references == [0]


def test_evidence_loader_ignores_path_outside_job_directory(tmp_path, monkeypatch) -> None:
    segments = [TranscriptSegment(start=0, end=10, text="MCP supports 3 tools.")]
    write_transcript(tmp_path, segments)
    video_path = tmp_path / "source_video" / "input.mp4"
    video_path.parent.mkdir(parents=True)
    video_path.write_bytes(b"video")
    segment_id = transcript_segment_id(segments[0])
    draft = NoteDraft(
        title="Evidence",
        chapters=[
            Chapter(
                title="MCP",
                start_time=0,
                end_time=10,
                start_segment_id=segment_id,
                end_segment_id=segment_id,
            )
        ],
    )
    monkeypatch.setattr("backend.app.note_versions.extract_frame", fake_extract_frame)
    create_note_version_from_draft(
        job_dir=tmp_path,
        video_path=video_path,
        draft=draft,
        duration=10,
        config=note_config(),
        version_id="note_001",
    )
    index_path = tmp_path / "note_versions" / "versions.json"
    payload = json.loads(index_path.read_text(encoding="utf-8"))
    payload["versions"][0]["evidence_path"] = "../outside.json"
    index_path.write_text(json.dumps(payload), encoding="utf-8")

    assert audit_active_note_evidence(tmp_path) is None


def test_numeric_audit_ignores_reference_timecodes_and_preserves_claims() -> None:
    note = (
        "A latent dimension of 128 and error rate of 3.5%.\n"
        "Reference times: `00:00:36 - 00:01:19`, `01：19：25.240`."
    )

    numbers, _identifiers = audit_claim_text(note, "A latent dimension of 64, error rate of 3.5%.")

    assert numbers == ["128"]


def test_evidence_audit_normalizes_chinese_spoken_numerals_and_interval_brackets() -> None:
    note = "隐藏层维度 512，输入范围 [-1,1]，加噪比例 0.3，分成 2 个部分，共 3 个阶段，缺失数值 99。"
    evidence = "隐藏层五百一十二维，范围负一到一，乘以零点三，分为两个部分，一共三个阶段。"

    numbers, _identifiers = audit_claim_text(note, evidence)

    assert numbers == ["99"]


def test_evidence_audit_matches_chinese_adjacent_lowercase_identifiers_and_skips_greek_math() -> None:
    note = r"计算 KL 散度与 VAE 损失，参数为 $\mu_1$ 和 $\sigma_1$，调用 Conv2d，以及不存在的 MagicNet-9。"
    evidence = "我们算kl散度，然后用vae做生成，再调一下conv2d层。"

    _numbers, identifiers = audit_claim_text(note, evidence)

    assert identifiers == ["MagicNet-9"]


def test_evidence_audit_supports_bilingual_acronyms_and_inline_definitions() -> None:
    note = (
        "对比标准 AE 与降噪自编码器（DAE），使用 BCE 损失与 ELBO 目标，"
        "并在大模型（LLM）场景类比；补充虚构模型 GPT-9 与未知缩写 XYZQ。"
    )
    evidence = (
        "我们对比一下标准自编码器和去噪自编码器，这里可以用二元交叉熵和变分下界，"
        "就像大模型生成一样。"
    )

    _numbers, identifiers = audit_claim_text(note, evidence)

    assert identifiers == ["GPT-9", "XYZQ"]


