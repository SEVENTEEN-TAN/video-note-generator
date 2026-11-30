from __future__ import annotations

import re


_CLOCK = r"(\d{1,3})[:：]([0-5]\d)[:：]([0-5]\d)"
_QUOTE_TIME = re.compile(rf"{_CLOCK}(?:\s*[-–—]\s*{_CLOCK})?")


def clamp_seconds(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def seconds_to_hhmmss(seconds: float) -> str:
    seconds = max(0, seconds)
    total_seconds = int(seconds)
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    secs = total_seconds % 60
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def seconds_to_srt(seconds: float) -> str:
    seconds = max(0, seconds)
    total_ms = int(round(seconds * 1000))
    hours = total_ms // 3_600_000
    minutes = (total_ms % 3_600_000) // 60_000
    secs = (total_ms % 60_000) // 1000
    millis = total_ms % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def seconds_to_vtt(seconds: float) -> str:
    return seconds_to_srt(seconds).replace(",", ".")


def parse_note_quote_time(value: str) -> tuple[int, int] | None:
    match = _QUOTE_TIME.fullmatch(value.strip().strip("`").strip())
    if match is None:
        return None
    hours, minutes, seconds, end_hours, end_minutes, end_seconds = match.groups()
    start = int(hours) * 3600 + int(minutes) * 60 + int(seconds)
    end = start if end_hours is None else int(end_hours) * 3600 + int(end_minutes) * 60 + int(end_seconds)
    return start, end


def quote_time_in_chapter(quote: tuple[int, int], start: float, end: float) -> bool:
    # Notes display chapter boundaries rounded down to the whole second.
    return int(start) <= quote[0] <= quote[1] <= int(end)

