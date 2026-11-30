from __future__ import annotations

import math
import os
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import imageio_ffmpeg

from .time_utils import clamp_seconds
from .transcription_checkpoints import ChunkSpec
from .resource_scheduler import ProcessingResource, ResourceWaitCancelled, processing_resources
from .operation_leases import assert_current_operation_lease


class FFmpegError(RuntimeError):
    pass


class FFmpegCancelled(FFmpegError):
    pass


@dataclass(frozen=True)
class PreparedAudio:
    mp3_path: Path
    chunks: list[ChunkSpec]
    duration: float


def get_ffmpeg_path() -> str | None:
    if getattr(sys, "frozen", False):
        bundled_path = _get_bundled_ffmpeg_path()
        if bundled_path:
            return bundled_path
        return shutil.which("ffmpeg")

    system_path = shutil.which("ffmpeg")
    if system_path:
        return system_path
    return _get_bundled_ffmpeg_path()


def _get_bundled_ffmpeg_path() -> str | None:
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def require_ffmpeg() -> str:
    ffmpeg_path = get_ffmpeg_path()
    if not ffmpeg_path:
        raise FFmpegError("FFmpeg is not available. Install dependencies and restart the backend.")
    return ffmpeg_path


def run_ffmpeg(
    args: list[str],
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    assert_current_operation_lease()
    ffmpeg_path = require_ffmpeg()
    try:
        with processing_resources.acquire(
            ProcessingResource.ffmpeg,
            is_cancelled=is_cancelled,
        ):
            completed = _run_ffmpeg_process_with_startup_retries(
                [ffmpeg_path, *args],
                is_cancelled=is_cancelled,
            )
    except ResourceWaitCancelled as exc:
        raise FFmpegCancelled("FFmpeg operation was cancelled while waiting for local resources.") from exc
    if completed.returncode != 0:
        message = completed.stderr.strip() or completed.stdout.strip() or "FFmpeg command failed."
        raise FFmpegError(message[-2000:])
    assert_current_operation_lease()
    return completed


def probe_duration(video_path: Path) -> float | None:
    ffmpeg_path = require_ffmpeg()
    with processing_resources.acquire(ProcessingResource.ffmpeg):
        completed = _run_ffmpeg_process_with_startup_retries([ffmpeg_path, "-hide_banner", "-i", str(video_path)])
    text = f"{completed.stderr}\n{completed.stdout}"
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def extract_mp3(
    video_path: Path,
    audio_path: Path,
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> None:
    _run_ffmpeg_with_optional_cancellation(
        [
            "-y",
            "-hide_banner",
            "-i",
            str(video_path),
            "-vn",
            "-codec:a",
            "libmp3lame",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
            str(audio_path),
        ],
        is_cancelled,
    )
    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise FFmpegError("MP3 extraction produced no output. The video may not contain an audio track.")


def prepare_audio_artifacts(
    video_path: Path,
    mp3_path: Path,
    asr_dir: Path,
    chunk_seconds: int,
    *,
    duration_seconds: float | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> PreparedAudio:
    """Create the public MP3 and local-ASR FLAC input from one source read."""

    mp3_path.parent.mkdir(parents=True, exist_ok=True)
    chunks_dir = asr_dir / "chunks"
    chunks_dir.mkdir(parents=True, exist_ok=True)
    for old_chunk in chunks_dir.glob("chunk_*.flac"):
        old_chunk.unlink()

    asr_args = [
        "-map",
        "0:a:0",
        "-vn",
        "-codec:a",
        "flac",
        "-ar",
        "16000",
        "-ac",
        "1",
    ]
    if chunk_seconds > 0:
        asr_args.extend(
            [
                "-f",
                "segment",
                "-segment_time",
                str(chunk_seconds),
                "-reset_timestamps",
                "1",
                str(chunks_dir / "chunk_%03d.flac"),
            ]
        )
    else:
        asr_args.append(str(chunks_dir / "chunk_000.flac"))

    _run_ffmpeg_with_optional_cancellation(
        [
            "-y",
            "-hide_banner",
            "-i",
            str(video_path),
            "-map",
            "0:a:0",
            "-vn",
            "-codec:a",
            "libmp3lame",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-b:a",
            "192k",
            str(mp3_path),
            *asr_args,
        ],
        is_cancelled,
    )

    if not mp3_path.exists() or mp3_path.stat().st_size == 0:
        raise FFmpegError("MP3 extraction produced no output. The video may not contain an audio track.")
    chunk_paths = sorted(chunks_dir.glob("chunk_*.flac"), key=_flac_chunk_index)
    if not chunk_paths:
        raise FFmpegError("Local ASR audio preparation produced no FLAC chunks.")
    empty_chunks = [path.name for path in chunk_paths if path.stat().st_size == 0]
    if empty_chunks:
        raise FFmpegError(f"Local ASR audio preparation produced an empty FLAC chunk: {', '.join(empty_chunks)}")

    duration_known = duration_seconds is not None
    duration = max(0.0, float(duration_seconds if duration_known else 0.0))
    chunks: list[ChunkSpec] = []
    for chunk_path in chunk_paths:
        index = _flac_chunk_index(chunk_path)
        if duration_known:
            start = float(index * chunk_seconds) if chunk_seconds > 0 else 0.0
            end = min(duration, start + chunk_seconds) if chunk_seconds > 0 else duration
        else:
            start = float(index * chunk_seconds) if chunk_seconds > 0 else 0.0
            measured = float(
                probe_duration(chunk_path)
                or (duration if len(chunk_paths) == 1 else chunk_seconds)
                or 0.0
            )
            end = start + measured
        chunks.append(ChunkSpec(index=index, start=start, end=max(start, end), path=chunk_path))

    resolved_duration = duration if duration_known else max((chunk.end for chunk in chunks), default=0.0)
    return PreparedAudio(mp3_path=mp3_path, chunks=chunks, duration=resolved_duration)


def load_prepared_audio_artifacts(
    mp3_path: Path,
    asr_dir: Path,
    chunk_seconds: int,
    *,
    duration_seconds: float,
) -> PreparedAudio:
    """Validate and reuse local-ASR artifacts without changing checkpoint signatures."""

    if not mp3_path.exists() or mp3_path.stat().st_size == 0:
        raise FFmpegError("Reusable MP3 audio is missing or empty.")
    chunk_paths = sorted((asr_dir / "chunks").glob("chunk_*.flac"), key=_flac_chunk_index)
    if not chunk_paths:
        raise FFmpegError("Reusable local ASR chunks are missing.")
    indexes = [_flac_chunk_index(path) for path in chunk_paths]
    if indexes != list(range(len(indexes))):
        raise FFmpegError("Reusable local ASR chunks are incomplete or non-contiguous.")
    if chunk_seconds <= 0 and len(chunk_paths) != 1:
        raise FFmpegError("Reusable unchunked local ASR audio must contain exactly one FLAC file.")
    empty_chunks = [path.name for path in chunk_paths if path.stat().st_size == 0]
    if empty_chunks:
        raise FFmpegError(f"Reusable local ASR audio contains an empty FLAC chunk: {', '.join(empty_chunks)}")

    duration = max(0.0, float(duration_seconds))
    expected_chunk_count = 1 if chunk_seconds <= 0 else max(1, math.ceil(duration / chunk_seconds))
    if len(chunk_paths) != expected_chunk_count:
        raise FFmpegError(
            f"Reusable local ASR chunk count does not match the current plan: "
            f"expected {expected_chunk_count}, found {len(chunk_paths)}."
        )
    chunks = []
    for index, chunk_path in enumerate(chunk_paths):
        start = float(index * chunk_seconds) if chunk_seconds > 0 else 0.0
        end = min(duration, start + chunk_seconds) if chunk_seconds > 0 else duration
        chunks.append(ChunkSpec(index=index, start=start, end=max(start, end), path=chunk_path))
    if duration > 0 and chunks[-1].start >= duration:
        raise FFmpegError("Reusable local ASR chunks do not match the current duration or chunk plan.")
    return PreparedAudio(mp3_path=mp3_path, chunks=chunks, duration=duration)


def _flac_chunk_index(path: Path) -> int:
    match = re.fullmatch(r"chunk_(\d+)\.flac", path.name)
    if not match:
        raise FFmpegError(f"Invalid local ASR chunk filename: {path.name}")
    return int(match.group(1))


def split_audio(
    audio_path: Path,
    chunks_dir: Path,
    segment_seconds: int = 600,
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> list[Path]:
    chunks_dir.mkdir(parents=True, exist_ok=True)
    for old_chunk in chunks_dir.glob("chunk_*.mp3"):
        old_chunk.unlink()
    _run_ffmpeg_with_optional_cancellation(
        [
            "-y",
            "-hide_banner",
            "-i",
            str(audio_path),
            "-vn",
            "-codec:a",
            "libmp3lame",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-b:a",
            "64k",
            "-f",
            "segment",
            "-segment_time",
            str(segment_seconds),
            "-reset_timestamps",
            "1",
            str(chunks_dir / "chunk_%03d.mp3"),
        ],
        is_cancelled,
    )
    chunks = sorted(chunks_dir.glob("chunk_*.mp3"))
    if not chunks:
        raise FFmpegError("Audio splitting produced no chunks.")
    return chunks


def extract_frame(
    video_path: Path,
    output_path: Path,
    timestamp: float,
    duration: float | None,
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> float:
    safe_time = max(0, timestamp)
    if duration and duration > 1:
        safe_time = clamp_seconds(safe_time, 0.25, max(0.25, duration - 0.25))
    output_path.parent.mkdir(parents=True, exist_ok=True)

    errors: list[str] = []
    for candidate_time in _frame_seek_candidates(safe_time):
        if output_path.exists():
            output_path.unlink()
        try:
            _run_ffmpeg_with_optional_cancellation(
                [
                    "-y",
                    "-hide_banner",
                    "-ss",
                    f"{candidate_time:.3f}",
                    "-i",
                    str(video_path),
                    "-frames:v",
                    "1",
                    "-q:v",
                    "2",
                    str(output_path),
                ],
                is_cancelled,
            )
        except FFmpegError as exc:
            errors.append(f"{candidate_time:.3f}s: {exc}")
            continue
        if output_path.exists() and output_path.stat().st_size > 0:
            return candidate_time
        errors.append(f"{candidate_time:.3f}s: no output")

    attempted = ", ".join(f"{candidate:.3f}s" for candidate in _frame_seek_candidates(safe_time))
    detail = errors[-1] if errors else "unknown error"
    raise FFmpegError(f"Frame extraction failed after trying {attempted}. Last error: {detail}")


def extract_frames(
    video_path: Path,
    requests: list[tuple[Path, float]],
    duration: float | None,
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> dict[Path, float]:
    """Extract several independent stills with one FFmpeg process when possible."""

    if not requests:
        return {}
    resolved: list[tuple[Path, float]] = []
    args = ["-y", "-hide_banner"]
    for output_path, timestamp in requests:
        safe_time = max(0.0, timestamp)
        if duration and duration > 1:
            safe_time = clamp_seconds(safe_time, 0.25, max(0.25, duration - 0.25))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.unlink(missing_ok=True)
        resolved.append((output_path, safe_time))
        # One input per timestamp keeps -ss before -i, so every seek uses the
        # container index instead of decoding from the beginning of the video.
        args.extend(["-ss", f"{safe_time:.3f}", "-i", str(video_path)])
    for input_index, (output_path, _safe_time) in enumerate(resolved):
        args.extend(["-map", f"{input_index}:v:0", "-frames:v", "1", "-q:v", "2", str(output_path)])
    try:
        _run_ffmpeg_with_optional_cancellation(args, is_cancelled)
        if all(path.exists() and path.stat().st_size > 0 for path, _time in resolved):
            return {path: actual_time for path, actual_time in resolved}
    except FFmpegCancelled:
        raise
    except FFmpegError:
        pass

    results = {}
    for output_path, timestamp in resolved:
        results[output_path] = extract_frame(
            video_path,
            output_path,
            timestamp,
            duration,
            is_cancelled=is_cancelled,
        )
    return results


def _cluster_half_second_timestamps(safe_times: list[float]) -> list[list[float]]:
    """Group evenly spaced 0.5s timestamps into short contiguous decode windows."""
    clusters: list[list[float]] = []
    current: list[float] = []
    for timestamp in safe_times:
        if (
            current
            and abs((timestamp - current[-1]) - 0.5) <= 0.02
            and (timestamp - current[0]) <= 2.55
            and len(current) < 6
        ):
            current.append(timestamp)
        else:
            if current:
                clusters.append(current)
            current = [timestamp]
    if current:
        clusters.append(current)
    return clusters


def extract_grayscale_frames(
    video_path: Path,
    timestamps: list[float],
    duration: float | None,
    *,
    width: int = 64,
    height: int = 36,
    batch_size: int = 24,
    is_cancelled: Callable[[], bool] | None = None,
) -> dict[float, bytes]:
    """Read low-resolution grayscale samples for scene-stability analysis."""

    if width < 3 or height < 3:
        raise ValueError("Grayscale frame dimensions must be at least 3x3.")
    safe_times: list[float] = []
    for timestamp in timestamps:
        safe_time = max(0.0, float(timestamp))
        if duration and duration > 1:
            safe_time = clamp_seconds(safe_time, 0.25, max(0.25, duration - 0.25))
        safe_time = round(safe_time, 3)
        if safe_time not in safe_times:
            safe_times.append(safe_time)
    if not safe_times:
        return {}

    expected_size = width * height
    clusters = _cluster_half_second_timestamps(sorted(safe_times))
    samples: dict[float, bytes] = {}
    missing_times: list[float] = []

    with tempfile.TemporaryDirectory(prefix="video-note-scene-") as temporary:
        temporary_root = Path(temporary)
        for batch_start in range(0, len(clusters), max(1, batch_size)):
            batch = clusters[batch_start : batch_start + max(1, batch_size)]
            args = ["-y", "-hide_banner"]
            outputs: list[tuple[list[float], Path]] = []
            for cluster in batch:
                args.extend(["-ss", f"{cluster[0]:.3f}", "-i", str(video_path)])
            for input_index, cluster in enumerate(batch):
                output_path = temporary_root / f"cluster_{batch_start + input_index:04d}.gray"
                outputs.append((cluster, output_path))
                if len(cluster) > 1:
                    vf = f"fps=2,scale={width}:{height},format=gray"
                else:
                    vf = f"scale={width}:{height},format=gray"
                args.extend(
                    [
                        "-map",
                        f"{input_index}:v:0",
                        "-frames:v",
                        str(len(cluster)),
                        "-vf",
                        vf,
                        "-f",
                        "rawvideo",
                        str(output_path),
                    ]
                )
            _run_ffmpeg_with_optional_cancellation(args, is_cancelled)
            for cluster, output_path in outputs:
                payload = output_path.read_bytes() if output_path.exists() else b""
                if len(payload) >= expected_size * len(cluster):
                    for offset_idx, ts in enumerate(cluster):
                        start_byte = offset_idx * expected_size
                        samples[ts] = payload[start_byte : start_byte + expected_size]
                elif len(cluster) == 1:
                    raise FFmpegError(
                        f"Scene sample at {cluster[0]:.3f}s produced {len(payload)} bytes; "
                        f"expected {expected_size}."
                    )
                else:
                    for offset_idx, ts in enumerate(cluster):
                        start_byte = offset_idx * expected_size
                        if start_byte + expected_size <= len(payload):
                            samples[ts] = payload[start_byte : start_byte + expected_size]
                        else:
                            missing_times.append(ts)

        # Fallback to individual seeks for any tail frames missed by clustered fps decode
        for batch_start in range(0, len(missing_times), max(1, batch_size)):
            batch = missing_times[batch_start : batch_start + max(1, batch_size)]
            args = ["-y", "-hide_banner"]
            fallback_outputs: list[tuple[float, Path]] = []
            for timestamp in batch:
                args.extend(["-ss", f"{timestamp:.3f}", "-i", str(video_path)])
            for input_index, timestamp in enumerate(batch):
                output_path = temporary_root / f"fallback_{batch_start + input_index:04d}.gray"
                fallback_outputs.append((timestamp, output_path))
                args.extend(
                    [
                        "-map",
                        f"{input_index}:v:0",
                        "-frames:v",
                        "1",
                        "-vf",
                        f"scale={width}:{height},format=gray",
                        "-f",
                        "rawvideo",
                        str(output_path),
                    ]
                )
            _run_ffmpeg_with_optional_cancellation(args, is_cancelled)
            for timestamp, output_path in fallback_outputs:
                payload = output_path.read_bytes()
                if len(payload) < expected_size:
                    raise FFmpegError(
                        f"Scene sample at {timestamp:.3f}s produced {len(payload)} bytes; "
                        f"expected {expected_size}."
                    )
                samples[timestamp] = payload[:expected_size]

    return {ts: samples[ts] for ts in safe_times if ts in samples}


def _frame_seek_candidates(safe_time: float) -> list[float]:
    candidates = [safe_time]
    if safe_time > 0:
        candidates.extend([max(0.0, safe_time - 0.5), 0.0])

    unique: list[float] = []
    for candidate in candidates:
        if not any(abs(candidate - existing) < 0.001 for existing in unique):
            unique.append(candidate)
    return unique


def _run_ffmpeg_process_with_startup_retries(
    command: list[str],
    *,
    is_cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[str]:
    completed: subprocess.CompletedProcess[str] | None = None
    for attempt in range(3):
        if is_cancelled and is_cancelled():
            raise FFmpegCancelled("FFmpeg operation was cancelled.")
        completed = (
            _run_cancellable_ffmpeg_process(command, is_cancelled)
            if is_cancelled is not None
            else _run_ffmpeg_process(command)
        )
        if not _is_windows_startup_failure(completed.returncode):
            return completed
        if attempt < 2:
            time.sleep(0.25 * (attempt + 1))
    if completed is None:
        raise FFmpegError("FFmpeg command failed.")
    return completed


def _run_ffmpeg_with_optional_cancellation(
    args: list[str],
    is_cancelled: Callable[[], bool] | None,
) -> subprocess.CompletedProcess[str]:
    if is_cancelled is None:
        return run_ffmpeg(args)
    return run_ffmpeg(args, is_cancelled=is_cancelled)


def _run_cancellable_ffmpeg_process(
    command: list[str],
    is_cancelled: Callable[[], bool],
) -> subprocess.CompletedProcess[str]:
    _suppress_windows_error_dialogs()
    kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)
    while True:
        if is_cancelled():
            if not _terminate_ffmpeg_process(process):
                raise FFmpegError("FFmpeg cancellation was requested, but the process could not be reaped.")
            raise FFmpegCancelled("FFmpeg operation was cancelled.")
        try:
            stdout, stderr = process.communicate(timeout=0.1)
            return subprocess.CompletedProcess(command, process.returncode, stdout=stdout, stderr=stderr)
        except subprocess.TimeoutExpired:
            continue


def _terminate_ffmpeg_process(process: subprocess.Popen) -> bool:
    if process.poll() is not None:
        return True
    pid = getattr(process, "pid", None)
    if isinstance(pid, int) and pid > 0:
        if sys.platform == "win32":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                    check=False,
                )
                process.wait(timeout=2.0)
                return process.poll() is not None
            except (OSError, subprocess.TimeoutExpired):
                pass
        else:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
                process.wait(timeout=1.0)
                return process.poll() is not None
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                    process.wait(timeout=1.0)
                    return process.poll() is not None
                except (OSError, subprocess.TimeoutExpired):
                    pass
    process.terminate()
    try:
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            return False
    return process.poll() is not None


def _run_ffmpeg_process(command: list[str]) -> subprocess.CompletedProcess[str]:
    _suppress_windows_error_dialogs()
    kwargs: dict = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(command, **kwargs)


def _is_windows_startup_failure(returncode: int) -> bool:
    return returncode in {-1073741502, 3221225794}


def _suppress_windows_error_dialogs() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        sem_failcriticalerrors = 0x0001
        sem_nogpfault_errorbox = 0x0002
        sem_noopenfile_errorbox = 0x8000
        ctypes.windll.kernel32.SetErrorMode(
            sem_failcriticalerrors | sem_nogpfault_errorbox | sem_noopenfile_errorbox
        )
    except Exception:
        return
