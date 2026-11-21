"""Converting media time to SMPTE timecode (non-drop and drop-frame)."""
from __future__ import annotations

import re
from fractions import Fraction
from typing import Optional

_TC_RE = re.compile(r"^(\d{1,2}):(\d\d):(\d\d)([:;.,])(\d\d)$")


def _fps(rate: str) -> Optional[Fraction]:
    try:
        f = Fraction(rate)
    except (ValueError, ZeroDivisionError):
        return None
    return f if f > 0 else None


class Timecode:
    """Maps seconds from the start of the file onto the file's timecode."""

    def __init__(self, start: str, rate: str):
        m = _TC_RE.match(start.strip())
        fps = _fps(rate)
        if not m or fps is None:
            raise ValueError(f"unusable timecode {start!r} at {rate!r}")
        h, mi, s, sep, f = m.groups()
        self.fps = fps
        self.nominal = round(fps)
        # drop-frame is signalled with ';' (or '.'/','), and only exists for 29.97/59.94
        self.drop = sep in ";.," and self.nominal in (30, 60) and fps.denominator != 1
        self.start_frames = self._to_frames(int(h), int(mi), int(s), int(f))

    def _dropped_per_minute(self) -> int:
        return 2 * (self.nominal // 30)

    def _to_frames(self, h: int, m: int, s: int, f: int) -> int:
        n = self.nominal
        frames = ((h * 60 + m) * 60 + s) * n + f
        if self.drop:
            total_minutes = h * 60 + m
            frames -= self._dropped_per_minute() * (total_minutes - total_minutes // 10)
        return frames

    def _from_frames(self, frames: int) -> str:
        n = self.nominal
        if self.drop:
            d = self._dropped_per_minute()
            per_10min = n * 600 - d * 9
            per_min = n * 60 - d
            tens, rem = divmod(frames, per_10min)
            frames += d * 9 * tens
            if rem > d:
                frames += d * ((rem - d) // per_min)
        f = frames % n
        s = (frames // n) % 60
        m = (frames // (n * 60)) % 60
        h = (frames // (n * 3600)) % 24
        sep = ";" if self.drop else ":"
        return f"{h:02d}:{m:02d}:{s:02d}{sep}{f:02d}"

    def at(self, seconds: float) -> str:
        return self._from_frames(self.start_frames + int(seconds * self.fps + 1e-6))


def make_timecode(start: str, rate: str) -> Optional[Timecode]:
    if not start or not rate:
        return None
    try:
        return Timecode(start, rate)
    except ValueError:
        return None
