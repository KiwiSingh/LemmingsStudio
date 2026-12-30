"""Warp modes (port of Audio/Warp.swift): OLA for Beat, phase vocoder for Complex,
phase-locked vocoder for Complex Pro. Computed offline and cached on the clip."""
from __future__ import annotations

import numpy as np

from ..core.model import AudioClip, WarpMode


def warp_clip(clip: AudioClip, project_tempo: float) -> None:
    if not clip.warp_enabled or clip.original_tempo <= 0:
        clip.warped_samples = None
        clip.invalidate_peaks()
        return
    ratio = clip.original_tempo / project_tempo
    if abs(ratio - 1) < 1e-3:
        clip.warped_samples = clip.samples
    else:
        clip.warped_samples = stretch(clip.samples, ratio, clip.warp_mode)
    clip.invalidate_peaks()


def stretch(x: np.ndarray, ratio: float, mode: WarpMode) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    if len(x) <= 4096 or ratio <= 0:
        return x
    if mode is WarpMode.beat:
        return _ola(x, ratio)
    return _phase_vocoder(x, ratio, locked=mode is WarpMode.complexPro)


def _hann(n: int) -> np.ndarray:
    return (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(n) / (n - 1))).astype(np.float32)


def _ola(x: np.ndarray, ratio: float) -> np.ndarray:
    frame, hop_a = 2048, 512
    hop_s = max(1, int(hop_a * ratio))
    win = _hann(frame)
    out_len = int(len(x) * ratio) + frame
    out = np.zeros(out_len, dtype=np.float32)
    norm = np.zeros(out_len, dtype=np.float32)
    a = s = 0
    while a + frame < len(x):
        out[s:s + frame] += x[a:a + frame] * win
        norm[s:s + frame] += win
        a += hop_a
        s += hop_s
    mask = norm > 1e-6
    out[mask] /= norm[mask]
    return out


def _phase_lock(freq: np.ndarray, mag: np.ndarray) -> None:
    bins = len(mag)
    k = 1
    while k < bins - 1:
        if mag[k] > mag[k - 1] and mag[k] >= mag[k + 1]:
            lo = k - 1
            while lo > 0 and mag[lo] >= mag[lo - 1]:
                lo -= 1
            hi = k + 1
            while hi < bins - 1 and mag[hi] >= mag[hi + 1]:
                hi += 1
            freq[lo:min(hi, bins - 1) + 1] = freq[k]
            k = hi + 1
        else:
            k += 1


def _phase_vocoder(x: np.ndarray, ratio: float, locked: bool) -> np.ndarray:
    N, hop_a = 2048, 512
    hop_s = max(1, int(hop_a * ratio))
    win = _hann(N).astype(np.float64)
    bins = N // 2 + 1
    out_len = int(len(x) * ratio) + N
    out = np.zeros(out_len, dtype=np.float64)
    norm = np.zeros(out_len, dtype=np.float64)
    last_phase = np.zeros(bins)
    sum_phase = np.zeros(bins)
    expct = 2.0 * np.pi * hop_a / N
    k_idx = np.arange(bins)
    a = s = 0
    xd = x.astype(np.float64)
    while a + N <= len(x):
        spec = np.fft.rfft(xd[a:a + N] * win)
        mag = np.abs(spec)
        phase = np.angle(spec)
        delta = phase - last_phase
        last_phase = phase
        delta -= k_idx * expct
        delta = (delta + np.pi) % (2 * np.pi) - np.pi
        freq = k_idx * expct + delta
        if locked:
            _phase_lock(freq, mag)
        sum_phase += freq * hop_s / hop_a
        frame = np.fft.irfft(mag * np.exp(1j * sum_phase), n=N)
        out[s:s + N] += frame * win
        norm[s:s + N] += win * win
        a += hop_a
        s += hop_s
    mask = norm > 1e-6
    out[mask] /= norm[mask]
    return out.astype(np.float32)
