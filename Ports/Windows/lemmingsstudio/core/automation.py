"""Parameter contracts, automation lanes and the tempo map.

Ports Audio/Automation.swift and Audio/Tempo.swift.
"""
from __future__ import annotations

import bisect
import math
import uuid
from dataclasses import dataclass, field

DEVICE_ON_PARAM = "__device_on__"


@dataclass(frozen=True)
class ParamInfo:
    id: str
    name: str
    min: float
    max: float
    unit: str = ""
    is_log: bool = False

    def denormalize(self, t: float) -> float:
        c = min(max(t, 0.0), 1.0)
        if self.is_log and self.min > 0:
            return self.min * (self.max / self.min) ** c
        return self.min + (self.max - self.min) * c

    def normalize(self, v: float) -> float:
        if self.is_log and self.min > 0 and v > 0:
            return math.log(v / self.min) / math.log(self.max / self.min)
        span = self.max - self.min
        return (v - self.min) / span if span else 0.0

    def clamp(self, v: float) -> float:
        return min(max(v, self.min), self.max)

    def format(self, v: float) -> str:
        if self.unit == "Hz":
            return f"{v/1000:.2f} kHz" if v >= 1000 else f"{v:.0f} Hz"
        if self.unit in ("ms",):
            return f"{v:.1f} ms"
        if self.unit == "dB":
            return f"{v:+.1f} dB"
        if self.unit == "s":
            return f"{v*1000:.0f} ms" if v < 1 else f"{v:.2f} s"
        if self.unit:
            return f"{v:.2f} {self.unit}"
        return f"{v:.2f}"


def P(id: str, name: str, lo: float, hi: float, unit: str = "", is_log: bool = False) -> ParamInfo:
    return ParamInfo(id, name, float(lo), float(hi), unit, is_log)


@dataclass
class AutomationPoint:
    beat: float
    value: float


class AutomationLane:
    """Breakpoint envelope for one parameter on one node of one track."""

    def __init__(self, node_id: str, param_id: str, points: list[AutomationPoint] | None = None, enabled: bool = True):
        self.id = uuid.uuid4()
        self.node_id = node_id
        self.param_id = param_id
        self.points: list[AutomationPoint] = sorted(points or [], key=lambda p: p.beat)
        self.enabled = enabled

    def add_point(self, beat: float, value: float) -> AutomationPoint:
        p = AutomationPoint(beat, value)
        self.points.append(p)
        self.points.sort(key=lambda q: q.beat)
        return p

    def sort(self) -> None:
        self.points.sort(key=lambda q: q.beat)

    def value_at(self, beat: float) -> float | None:
        pts = self.points
        if not pts:
            return None
        if beat <= pts[0].beat:
            return pts[0].value
        if beat >= pts[-1].beat:
            return pts[-1].value
        for i in range(1, len(pts)):
            a, b = pts[i - 1], pts[i]
            if a.beat <= beat <= b.beat:
                span = b.beat - a.beat
                t = (beat - a.beat) / span if span > 0 else 0.0
                return a.value + (b.value - a.value) * t
        return pts[-1].value


@dataclass
class TempoPoint:
    beat: float
    bpm: float


class TempoMap:
    """Piecewise-linear tempo curve with a precomputed beat→seconds table (1/16 beat)."""

    STEP = 0.0625

    def __init__(self, points: list[TempoPoint], length_beats: float):
        self.points: list[TempoPoint] = []
        self.length_beats = 1.0
        self._beat_grid: list[float] = []
        self._sec_at_beat: list[float] = []
        self.set_points(points, length_beats)

    def set_points(self, points: list[TempoPoint], length_beats: float) -> None:
        self.points = sorted(points, key=lambda p: p.beat)
        self.length_beats = max(length_beats, 1.0)
        self._rebuild()

    def bpm_at(self, beat: float) -> float:
        pts = self.points
        if not pts:
            return 120.0
        if beat <= pts[0].beat:
            return pts[0].bpm
        if beat >= pts[-1].beat:
            return pts[-1].bpm
        for i in range(1, len(pts)):
            a, b = pts[i - 1], pts[i]
            if a.beat <= beat <= b.beat:
                span = b.beat - a.beat
                t = (beat - a.beat) / span if span > 0 else 0.0
                return a.bpm + (b.bpm - a.bpm) * t
        return pts[-1].bpm

    def _rebuild(self) -> None:
        step = self.STEP
        grid = [0.0]
        secs = [0.0]
        sec = 0.0
        beat = 0.0
        while beat < self.length_beats:
            bpm_mid = self.bpm_at(beat + step / 2)
            sec += (60.0 / max(bpm_mid, 1.0)) * step
            beat += step
            grid.append(beat)
            secs.append(sec)
        self._beat_grid = grid
        self._sec_at_beat = secs

    def beat_at_seconds(self, seconds: float) -> float:
        secs = self._sec_at_beat
        if not secs or seconds <= 0:
            return 0.0
        last = secs[-1]
        if seconds >= last:
            tail = self.points[-1].bpm if self.points else 120.0
            return self._beat_grid[-1] + (seconds - last) * tail / 60.0
        hi = bisect.bisect_right(secs, seconds)
        lo = max(0, hi - 1)
        hi = min(hi, len(secs) - 1)
        s0, s1 = secs[lo], secs[hi]
        t = (seconds - s0) / (s1 - s0) if s1 > s0 else 0.0
        return self._beat_grid[lo] + (self._beat_grid[hi] - self._beat_grid[lo]) * t

    def seconds_at_beat(self, beat: float) -> float:
        if beat <= 0:
            return 0.0
        idx = beat / self.STEP
        i = int(idx)
        if i + 1 >= len(self._sec_at_beat):
            tail = self.points[-1].bpm if self.points else 120.0
            return self._sec_at_beat[-1] + (beat - self._beat_grid[-1]) * 60.0 / tail
        frac = idx - i
        return self._sec_at_beat[i] + (self._sec_at_beat[i + 1] - self._sec_at_beat[i]) * frac
