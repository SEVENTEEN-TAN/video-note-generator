from __future__ import annotations

import hashlib
import math
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .ffmpeg_tools import require_ffmpeg


SAMPLE_WIDTH = 96
SAMPLE_HEIGHT = 54
HASH_WIDTH = 8
DARK_PIXEL = 18
BRIGHT_PIXEL = 238


@dataclass(frozen=True)
class FrameVisualQuality:
    available: bool
    score: float
    brightness: float | None
    contrast: float | None
    sharpness: float | None
    dark_ratio: float | None
    bright_ratio: float | None
    risk_flags: tuple[str, ...]


def _is_supported_image(path: Path) -> bool:
    try:
        with path.open("rb") as stream:
            header = stream.read(12)
    except OSError:
        header = b""
    return (
        header.startswith(b"\xff\xd8\xff")
        or header.startswith(b"\x89PNG\r\n\x1a\n")
        or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")
    )


def analyze_frame_visual_quality(path: Path) -> FrameVisualQuality:
    if not _is_supported_image(path):
        return _unavailable_quality()
    pixels = _read_grayscale_pixels(path, SAMPLE_WIDTH, SAMPLE_HEIGHT)
    if len(pixels) != SAMPLE_WIDTH * SAMPLE_HEIGHT:
        return _unavailable_quality()
    return analyze_grayscale_pixels(pixels, SAMPLE_WIDTH, SAMPLE_HEIGHT)


def analyze_frame_candidate(path: Path) -> tuple[str, FrameVisualQuality]:
    if not _is_supported_image(path):
        return _average_hash(path, b""), _unavailable_quality()

    width = HASH_WIDTH + SAMPLE_WIDTH
    # Both samples need the original image. A single decode keeps both resizes identical.
    filters = (
        f"split[h][q];[h]scale={HASH_WIDTH}:{HASH_WIDTH},format=gray,pad={HASH_WIDTH}:{SAMPLE_HEIGHT}[hp];"
        f"[q]scale={SAMPLE_WIDTH}:{SAMPLE_HEIGHT},format=gray[qs];[hp][qs]hstack"
    )
    pixels = _decode_grayscale_frame(path, filters)
    if len(pixels) != width * SAMPLE_HEIGHT:
        hash_pixels = _read_grayscale_pixels(path, HASH_WIDTH, HASH_WIDTH)
        return _average_hash(path, hash_pixels), analyze_frame_visual_quality(path)

    rows = [pixels[start : start + width] for start in range(0, len(pixels), width)]
    hash_pixels = b"".join(row[:HASH_WIDTH] for row in rows[:HASH_WIDTH])
    quality_pixels = b"".join(row[HASH_WIDTH:] for row in rows)
    quality = analyze_grayscale_pixels(quality_pixels, SAMPLE_WIDTH, SAMPLE_HEIGHT)
    return _average_hash(path, hash_pixels), quality


def analyze_frame_candidates(paths: list[Path], *, batch_size: int = 24) -> dict[Path, tuple[str, FrameVisualQuality]]:
    """Batch-decode candidate images in fewer FFmpeg invocations."""
    results: dict[Path, tuple[str, FrameVisualQuality]] = {}
    supported: list[Path] = []
    for path in paths:
        if not _is_supported_image(path):
            results[path] = (_average_hash(path, b""), _unavailable_quality())
        else:
            supported.append(path)
    if not supported:
        return results
    if len(supported) == 1:
        results[supported[0]] = analyze_frame_candidate(supported[0])
        return results

    tile_width = HASH_WIDTH + SAMPLE_WIDTH
    tile_bytes = tile_width * SAMPLE_HEIGHT
    ffmpeg_path = require_ffmpeg()
    for start in range(0, len(supported), max(1, batch_size)):
        batch = supported[start : start + max(1, batch_size)]
        if len(batch) == 1:
            results[batch[0]] = analyze_frame_candidate(batch[0])
            continue
        command = [ffmpeg_path, "-hide_banner", "-loglevel", "error"]
        filter_parts: list[str] = []
        outputs: list[str] = []
        for idx, path in enumerate(batch):
            command.extend(["-i", str(path)])
            filter_parts.append(
                f"[{idx}:v]split[h{idx}][q{idx}];"
                f"[h{idx}]scale={HASH_WIDTH}:{HASH_WIDTH},format=gray,pad={HASH_WIDTH}:{SAMPLE_HEIGHT}[hp{idx}];"
                f"[q{idx}]scale={SAMPLE_WIDTH}:{SAMPLE_HEIGHT},format=gray[qs{idx}];"
                f"[hp{idx}][qs{idx}]hstack[o{idx}]"
            )
            outputs.append(f"[o{idx}]")
        filter_parts.append(f"{''.join(outputs)}vstack=inputs={len(batch)}[out]")
        command.extend([
            "-filter_complex", ";".join(filter_parts),
            "-map", "[out]",
            "-frames:v", "1",
            "-f", "rawvideo",
            "pipe:1",
        ])
        kwargs: dict[str, object] = {"capture_output": True}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            completed = subprocess.run(command, **kwargs)
            payload = completed.stdout if completed.returncode == 0 else b""
        except OSError:
            payload = b""
        if len(payload) != tile_bytes * len(batch):
            for path in batch:
                results[path] = analyze_frame_candidate(path)
            continue
        for idx, path in enumerate(batch):
            tile = payload[idx * tile_bytes : (idx + 1) * tile_bytes]
            rows = [tile[offset : offset + tile_width] for offset in range(0, tile_bytes, tile_width)]
            hash_pixels = b"".join(row[:HASH_WIDTH] for row in rows[:HASH_WIDTH])
            quality_pixels = b"".join(row[HASH_WIDTH:] for row in rows)
            results[path] = (
                _average_hash(path, hash_pixels),
                analyze_grayscale_pixels(quality_pixels, SAMPLE_WIDTH, SAMPLE_HEIGHT),
            )
    return results


def _average_hash(path: Path, pixels: bytes) -> str:
    if len(pixels) == HASH_WIDTH * HASH_WIDTH:
        average = sum(pixels) / len(pixels)
        bits = "".join("1" if pixel >= average else "0" for pixel in pixels)
        return f"{int(bits, 2):016x}"
    data = path.read_bytes()
    return hashlib.blake2b(data, digest_size=8).hexdigest() if data else ""


def analyze_grayscale_pixels(pixels: bytes, width: int, height: int) -> FrameVisualQuality:
    expected = width * height
    if width < 3 or height < 3 or len(pixels) != expected:
        raise ValueError("Grayscale sample dimensions do not match the pixel payload.")

    count = len(pixels)
    pixel_counts = Counter(pixels)
    mean = sum(pixel * occurrences for pixel, occurrences in pixel_counts.items()) / count
    variance = sum((pixel - mean) ** 2 * occurrences for pixel, occurrences in pixel_counts.items()) / count
    brightness = mean / 255.0
    contrast = math.sqrt(variance) / 255.0
    dark_ratio = sum(occurrences for pixel, occurrences in pixel_counts.items() if pixel <= DARK_PIXEL) / count
    bright_ratio = sum(occurrences for pixel, occurrences in pixel_counts.items() if pixel >= BRIGHT_PIXEL) / count
    sharpness, detail_ratio = _laplacian_metrics(pixels, width, height)

    flags: list[str] = []
    # Sparse text and diagrams can be legible on an otherwise uniform background.
    # Requiring edges across multiple pixels keeps a lone cursor or a border from masking a blank slide.
    if detail_ratio < 0.05:
        if contrast < 0.055 and (brightness <= 0.07 or dark_ratio >= 0.90):
            flags.append("black_frame")
        elif contrast < 0.10 and (brightness < 0.18 or dark_ratio >= 0.65):
            flags.append("underexposed")
        if contrast < 0.055 and (brightness >= 0.95 or bright_ratio >= 0.90):
            flags.append("white_frame")
        elif contrast < 0.10 and (brightness > 0.88 or bright_ratio >= 0.65):
            flags.append("overexposed")
        if contrast < 0.055:
            flags.append("low_contrast")
    if sharpness < 0.075:
        flags.append("blurry_frame")

    penalty = 0.0
    penalty += 0.65 if "black_frame" in flags or "white_frame" in flags else 0.0
    penalty += 0.20 if "underexposed" in flags or "overexposed" in flags else 0.0
    penalty += 0.18 if "low_contrast" in flags else 0.0
    penalty += 0.27 if "blurry_frame" in flags else 0.0
    exposure_balance = max(0.0, 1.0 - abs(brightness - 0.5) * 1.6)
    # Legible light-background slides (formulas/diagrams) and dark-theme code IDEs carry
    # crisp edge detail without mid-gray photo brightness; avoid penalizing them in ranking.
    if detail_ratio >= 0.05 and not any(
        flag in flags for flag in ("black_frame", "white_frame", "underexposed", "overexposed")
    ):
        exposure_balance = max(exposure_balance, 0.85)
    base_score = 0.45 * min(1.0, sharpness / 0.30) + 0.30 * min(1.0, contrast / 0.22) + 0.25 * exposure_balance
    score = max(0.0, min(1.0, base_score - penalty))

    return FrameVisualQuality(
        available=True,
        score=round(score, 3),
        brightness=round(brightness, 3),
        contrast=round(contrast, 3),
        sharpness=round(sharpness, 3),
        dark_ratio=round(dark_ratio, 3),
        bright_ratio=round(bright_ratio, 3),
        risk_flags=tuple(flags),
    )


def _laplacian_metrics(pixels: bytes, width: int, height: int) -> tuple[float, float]:
    energy = 0
    detail_pixels = 0
    for row in range(1, height - 1):
        offset = row * width
        for column in range(1, width - 1):
            index = offset + column
            laplacian = (
                4 * pixels[index]
                - pixels[index - 1]
                - pixels[index + 1]
                - pixels[index - width]
                - pixels[index + width]
            )
            energy += laplacian * laplacian
            detail_pixels += abs(laplacian) >= 32
    count = (width - 2) * (height - 2)
    sharpness = min(1.0, math.sqrt(energy / count) / 255.0)
    return sharpness, detail_pixels / count


def _unavailable_quality() -> FrameVisualQuality:
    return FrameVisualQuality(
        available=False,
        score=0.5,
        brightness=None,
        contrast=None,
        sharpness=None,
        dark_ratio=None,
        bright_ratio=None,
        risk_flags=(),
    )


def _read_grayscale_pixels(path: Path, width: int, height: int) -> bytes:
    return _decode_grayscale_frame(path, f"scale={width}:{height},format=gray")[: width * height]


def _decode_grayscale_frame(path: Path, filters: str) -> bytes:
    ffmpeg_path = require_ffmpeg()
    command = [
        ffmpeg_path,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(path),
        "-vf",
        filters,
        "-frames:v",
        "1",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    kwargs: dict[str, object] = {"capture_output": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        completed = subprocess.run(command, **kwargs)
    except OSError:
        return b""
    if completed.returncode != 0:
        return b""
    return completed.stdout
