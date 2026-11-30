from __future__ import annotations

from backend.app.frame_quality import analyze_frame_candidate, analyze_grayscale_pixels


def test_analyze_candidate_uses_one_decode_for_hash_and_quality(tmp_path, monkeypatch) -> None:
    image = tmp_path / "lecture.jpg"
    image.write_bytes(b"\xff\xd8\xff")
    calls = []
    quality_pixels = bytes([248] * (96 * 54))

    def decode(path, filters):
        calls.append((path, filters))
        return b"".join(
            bytes([0, 0, 0, 0, 255, 255, 255, 255]) + quality_pixels[row * 96 : (row + 1) * 96]
            for row in range(54)
        )

    monkeypatch.setattr("backend.app.frame_quality._decode_grayscale_frame", decode)

    image_hash, quality = analyze_frame_candidate(image)

    assert len(calls) == 1
    assert image_hash == "0f0f0f0f0f0f0f0f"
    assert quality == analyze_grayscale_pixels(quality_pixels, 96, 54)


def test_black_frame_is_flagged_and_receives_low_score() -> None:
    quality = analyze_grayscale_pixels(bytes([0] * 25), width=5, height=5)

    assert "black_frame" in quality.risk_flags
    assert "low_contrast" in quality.risk_flags
    assert quality.score == 0


def test_white_frame_is_flagged_and_receives_low_score() -> None:
    quality = analyze_grayscale_pixels(bytes([255] * 25), width=5, height=5)

    assert "white_frame" in quality.risk_flags
    assert "blurry_frame" in quality.risk_flags
    assert quality.score == 0


def test_checkerboard_frame_has_high_contrast_and_sharpness() -> None:
    pixels = bytes(
        255 if (row + column) % 2 else 0
        for row in range(8)
        for column in range(8)
    )

    quality = analyze_grayscale_pixels(pixels, width=8, height=8)

    assert quality.contrast is not None and quality.contrast > 0.45
    assert quality.sharpness is not None and quality.sharpness > 0.9
    assert "blurry_frame" not in quality.risk_flags
    assert "low_contrast" not in quality.risk_flags
    assert quality.score > 0.8


def test_invalid_pixel_dimensions_are_rejected() -> None:
    try:
        analyze_grayscale_pixels(bytes([0] * 10), width=5, height=5)
    except ValueError as exc:
        assert "dimensions" in str(exc)
    else:
        raise AssertionError("Expected invalid grayscale dimensions to fail.")


def test_white_slide_with_visible_content_is_not_a_blank_frame() -> None:
    pixels = bytes(0 if pixel % 23 == 0 else 255 for pixel in range(96 * 54))
    quality = analyze_grayscale_pixels(pixels, width=96, height=54)

    assert quality.bright_ratio is not None and quality.bright_ratio > 0.90
    assert "white_frame" not in quality.risk_flags
    assert "overexposed" not in quality.risk_flags


def test_bright_or_dark_background_with_text_keeps_local_detail() -> None:
    width, height = 96, 54
    for background, foreground in ((250, 180), (15, 85)):
        pixels = bytes(
            foreground if 12 <= row < 44 and row % 7 < 2 and 10 <= column < 83 and column % 6 < 3
            else background
            for row in range(height)
            for column in range(width)
        )

        quality = analyze_grayscale_pixels(pixels, width, height)

        assert quality.contrast is not None and quality.contrast < 0.10
        assert not quality.risk_flags


def test_bright_blank_slide_with_one_cursor_still_flags_white_frame() -> None:
    width, height = 96, 54
    pixels = bytearray([255] * (width * height))
    pixels[20 * width + 20] = 0

    quality = analyze_grayscale_pixels(bytes(pixels), width, height)

    assert "white_frame" in quality.risk_flags
    assert quality.score == 0


def test_white_slide_and_dark_ide_with_detail_avoid_exposure_balance_penalty() -> None:
    width, height = 96, 54
    for background, foreground in ((250, 20), (18, 220)):
        pixels = bytes(
            foreground if 8 <= row < 48 and row % 5 < 2 and 6 <= column < 90 and column % 4 < 2
            else background
            for row in range(height)
            for column in range(width)
        )
        quality = analyze_grayscale_pixels(pixels, width, height)
        assert not quality.risk_flags
        assert quality.score >= 0.70


def test_analyze_frame_candidates_batches_multiple_paths_into_one_ffmpeg_decode(tmp_path, monkeypatch) -> None:
    from backend.app.frame_quality import analyze_frame_candidates

    first = tmp_path / "a.jpg"
    second = tmp_path / "b.jpg"
    first.write_bytes(b"\xff\xd8\xff")
    second.write_bytes(b"\xff\xd8\xff")
    commands = []

    tile_a = b"".join(bytes([0, 0, 0, 0, 255, 255, 255, 255]) + bytes([200] * 96) for _ in range(54))
    tile_b = b"".join(bytes([255, 255, 255, 255, 0, 0, 0, 0]) + bytes([40] * 96) for _ in range(54))

    def fake_run(command, **_kwargs):
        commands.append(command)
        return type("Completed", (), {"returncode": 0, "stdout": tile_a + tile_b})()

    monkeypatch.setattr("backend.app.frame_quality.require_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr("backend.app.frame_quality.subprocess.run", fake_run)

    results = analyze_frame_candidates([first, second])

    assert len(commands) == 1
    assert str(first) in commands[0] and str(second) in commands[0]
    assert results[first][0] == "0f0f0f0f0f0f0f0f"
    assert results[second][0] == "f0f0f0f0f0f0f0f0"
    assert results[first][1].available is True
    assert results[second][1].available is True


def test_white_formula_slide_gets_local_contrast_boost_and_slide_crop_hashes() -> None:
    width, height = 96, 54
    # Sparse dark formula lines centered on a clean white slide (high bright_ratio, low global std dev)
    pixels = bytes(
        20 if 18 <= row < 36 and row % 4 == 0 and 20 <= column < 76 and column % 3 == 0
        else 252
        for row in range(height)
        for column in range(width)
    )
    quality = analyze_grayscale_pixels(pixels, width, height)

    assert not quality.risk_flags
    assert quality.bright_ratio is not None and quality.bright_ratio >= 0.85
    assert quality.score >= 0.72
    assert len(quality.slide_crop_hashes) == 2
    assert all(len(h) == 16 for h in quality.slide_crop_hashes)


