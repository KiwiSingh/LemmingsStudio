"""Offline tempo hint for imported loops.

Port of ``TempoDetector`` in ``Sources/LemmingsStudio/Integration/BootstrapSupport.swift``:
filename metadata ("128bpm", "_90 BPM_") → WAV LIST/INFO IBPM/TBPM/"BPM " →
simple onset-energy estimate. Constants match Swift exactly.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Sequence

import numpy as np

from ..audio.fileio import read_wav_info_bpm

FILENAME_BPM_PATTERN = re.compile(r"([0-9]{2,3})(?:\s|-|_)?bpm")
FILENAME_BPM_RANGE = (50.0, 220.0)
ONSET_THRESHOLD = 1.6      # peak must exceed mean envelope × 1.6
ONSET_MIN_GAP_HOPS = 3     # peaks must be > 3 hops apart
ONSET_FOLD_RANGE = (70.0, 180.0)
ONSET_ACCEPT_RANGE = (60.0, 200.0)


def bpm_from_filename(name: str) -> float | None:
    """First ``NN[ -_]bpm`` match in the lowercased name, accepted in 50…220."""
    m = FILENAME_BPM_PATTERN.search(name.lower())
    if not m:
        return None
    bpm = float(m.group(1))
    lo, hi = FILENAME_BPM_RANGE
    return bpm if lo <= bpm <= hi else None


def bpm_from_wav_info(path: str | Path) -> float | None:
    """IBPM/TBPM/"BPM " in a WAV LIST/INFO chunk (40…300), ``.wav`` only."""
    p = Path(path)
    if p.suffix.lower() != ".wav":
        return None
    return read_wav_info_bpm(str(p))


def bpm_from_onsets(samples: Sequence[float] | np.ndarray, sample_rate: float) -> float | None:
    """Swift ``bpmFromOnsets``: mean-|x| envelope per hop, peak picking, median interval.

    ``samples`` is mono; a 2-D (frames × channels) array is averaged to mono first.
    """
    x = np.asarray(samples, dtype=np.float32)
    if x.ndim == 2:
        x = x.mean(axis=1, dtype=np.float32)
    if sample_rate <= 0 or x.size <= int(sample_rate * 2):
        return None
    hop = max(256, int(sample_rate / 100))
    a = np.abs(x)
    n_full = a.size // hop
    env_parts = [a[:n_full * hop].reshape(n_full, hop).mean(axis=1, dtype=np.float32)]
    if a.size % hop:
        env_parts.append(np.array([a[n_full * hop:].mean(dtype=np.float32)], dtype=np.float32))
    env = np.concatenate(env_parts).astype(np.float32)
    if env.size <= 8:
        return None
    mean = np.float32(env.sum(dtype=np.float32) / np.float32(env.size))
    thresh = mean * np.float32(ONSET_THRESHOLD)
    peaks: list[int] = []
    for k in range(1, env.size - 1):
        if env[k] > thresh and env[k] > env[k - 1] and env[k] >= env[k + 1]:
            if not peaks or k - peaks[-1] > ONSET_MIN_GAP_HOPS:
                peaks.append(k)
    if len(peaks) < 4:
        return None
    diffs = sorted(b - a_ for a_, b in zip(peaks, peaks[1:]) if b - a_ > 0)
    if not diffs:
        return None
    median = diffs[len(diffs) // 2]
    bpm = 60.0 / (float(median * hop) / sample_rate)
    while bpm < ONSET_FOLD_RANGE[0]:
        bpm *= 2
    while bpm > ONSET_FOLD_RANGE[1]:
        bpm /= 2
    lo, hi = ONSET_ACCEPT_RANGE
    return float(math.floor(bpm + 0.5)) if lo <= bpm <= hi else None  # Swift .rounded()


def detect_tempo_hint(path: str | Path, samples: Sequence[float] | np.ndarray | None,
                      sample_rate: float) -> float | None:
    """Filename → WAV INFO → onsets (Swift ``detectTempoHint(from:samples:sampleRate:)``)."""
    p = Path(path)
    bpm = bpm_from_filename(p.name)
    if bpm is not None:
        return bpm
    bpm = bpm_from_wav_info(p)
    if bpm is not None:
        return bpm
    if samples is None:
        return None
    return bpm_from_onsets(samples, sample_rate)
