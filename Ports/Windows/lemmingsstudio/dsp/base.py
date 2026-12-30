"""Base contracts for DSP nodes (port of the Automatable / AudioEffect / Instrument
protocols). Every effect and instrument exposes `automatable_params` + get/set so
automation lanes, MIDI learn and the AI agents can drive them uniformly.
"""
from __future__ import annotations

import math

import numpy as np

from ..core.automation import ParamInfo


def db_to_gain(db: float) -> float:
    return float(10.0 ** (db / 20.0))


def clamp(x: float, lo: float, hi: float) -> float:
    return min(max(x, lo), hi)


def biquad_coeffs(kind: str, freq: float, q: float, gain_db: float, sr: float) -> np.ndarray:
    """RBJ cookbook coefficients → [b0,b1,b2,a1,a2] (a0-normalised). Mirrors Biquad.update."""
    A = 10.0 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * min(max(freq, 20.0), sr * 0.49) / sr
    cw = math.cos(w0)
    sw = math.sin(w0)
    alpha = sw / (2.0 * max(q, 0.05))
    if kind == "peaking":
        b0, b1, b2 = 1 + alpha * A, -2 * cw, 1 - alpha * A
        a0, a1, a2 = 1 + alpha / A, -2 * cw, 1 - alpha / A
    elif kind == "lowShelf":
        s = 2 * math.sqrt(A) * alpha
        b0 = A * ((A + 1) - (A - 1) * cw + s)
        b1 = 2 * A * ((A - 1) - (A + 1) * cw)
        b2 = A * ((A + 1) - (A - 1) * cw - s)
        a0 = (A + 1) + (A - 1) * cw + s
        a1 = -2 * ((A - 1) + (A + 1) * cw)
        a2 = (A + 1) + (A - 1) * cw - s
    elif kind == "highShelf":
        s = 2 * math.sqrt(A) * alpha
        b0 = A * ((A + 1) + (A - 1) * cw + s)
        b1 = -2 * A * ((A - 1) + (A + 1) * cw)
        b2 = A * ((A + 1) + (A - 1) * cw - s)
        a0 = (A + 1) - (A - 1) * cw + s
        a1 = 2 * ((A - 1) - (A + 1) * cw)
        a2 = (A + 1) - (A - 1) * cw - s
    elif kind == "lowpass":
        b0, b1, b2 = (1 - cw) / 2, 1 - cw, (1 - cw) / 2
        a0, a1, a2 = 1 + alpha, -2 * cw, 1 - alpha
    elif kind == "highpass":
        b0, b1, b2 = (1 + cw) / 2, -(1 + cw), (1 + cw) / 2
        a0, a1, a2 = 1 + alpha, -2 * cw, 1 - alpha
    else:
        raise ValueError(kind)
    return np.array([b0 / a0, b1 / a0, b2 / a0, a1 / a0, a2 / a0], dtype=np.float64)


class Automatable:
    """Anything with tweakable parameters."""

    @property
    def automatable_params(self) -> list[ParamInfo]:
        return []

    def set_param(self, pid: str, value: float) -> None:  # pragma: no cover - interface
        pass

    def get_param(self, pid: str) -> float:  # pragma: no cover - interface
        return 0.0

    def param_info(self, pid: str) -> ParamInfo | None:
        for p in self.automatable_params:
            if p.id == pid:
                return p
        return None


class AudioEffect(Automatable):
    """Stereo in-place effect. `process(L, R, n)` mutates float32 arrays."""

    kind = None  # DeviceKind
    sidechain_capable = False
    tempo_aware = False

    def __init__(self):
        self.bypassed = False
        self.sr = 44100.0

    def set_sample_rate(self, sr: float) -> None:
        self.sr = float(sr)

    def set_tempo(self, bpm: float) -> None:
        pass

    def reset(self) -> None:
        pass

    def process(self, L: np.ndarray, R: np.ndarray, n: int) -> None:  # pragma: no cover
        raise NotImplementedError

    def process_sidechain(self, L, R, scL, scR, n) -> None:
        self.process(L, R, n)

    # Snapshot of visible meters for analyzer devices etc.
    def meter_values(self) -> dict[str, float]:
        return {}


class Instrument(Automatable):
    """Mono-rendering instrument. `render(out, n)` overwrites `out[:n]`."""

    name = "Instrument"

    def render(self, out: np.ndarray, n: int) -> None:  # pragma: no cover
        out[:n] = 0.0

    def render_stereo(self, L: np.ndarray, R: np.ndarray, n: int) -> bool:
        """Return True when the instrument filled L/R directly (hosted plug-ins)."""
        return False

    def note_on(self, note: int, velocity: float, channel: int = 0) -> None:
        pass

    def note_off(self, note: int, channel: int = 0) -> None:
        pass

    def all_notes_off(self) -> None:
        pass

    def pitch_bend(self, value: float, channel: int = 0, range_semitones: int = 2) -> None:
        pass

    def pressure(self, value: float, note: int | None = None, channel: int = 0) -> None:
        pass

    def timbre(self, value: float, channel: int = 0) -> None:
        pass


class SilenceInstrument(Instrument):
    name = "Audio"

    def render(self, out, n):
        out[:n] = 0.0
