"""Tests for lemmingsstudio.integrations.tempo_detect."""
from __future__ import annotations

import struct

import numpy as np

from lemmingsstudio.integrations import tempo_detect as T


def click_track(bpm: float, sr: int = 44100, seconds: float = 8.0) -> np.ndarray:
    x = np.zeros(int(sr * seconds), dtype=np.float32)
    step = int(round(sr * 60.0 / bpm))
    for start in range(0, x.size, step):
        x[start:start + 200] = 0.9
    return x


def test_filename():
    assert T.bpm_from_filename("Loop_128bpm.wav") == 128
    assert T.bpm_from_filename("drums 90 BPM.wav") == 90
    assert T.bpm_from_filename("beat-174-bpm.wav") == 174
    assert T.bpm_from_filename("x_300bpm.wav") is None
    assert T.bpm_from_filename("no tempo.wav") is None


def test_onsets_120():
    assert T.bpm_from_onsets(click_track(120), 44100) == 120
    assert T.bpm_from_onsets(click_track(100), 44100) == 100


def test_onsets_rejects_short_or_silent():
    assert T.bpm_from_onsets(np.zeros(44100), 44100) is None
    assert T.bpm_from_onsets(np.zeros(44100 * 3, dtype=np.float32), 44100) is None


def _wav_with_info(path, bpm_text: bytes):
    data = b"\x00\x00" * 100
    fmt = struct.pack("<HHIIHH", 1, 1, 44100, 88200, 2, 16)
    sub = b"IBPM" + struct.pack("<I", len(bpm_text)) + bpm_text + (b"\x00" if len(bpm_text) % 2 else b"")
    lst = b"INFO" + sub
    body = (b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
            + b"LIST" + struct.pack("<I", len(lst)) + lst)
    path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)


def test_detect_priority(tmp_path):
    p = tmp_path / "groove.wav"
    _wav_with_info(p, b"97\x00")
    assert T.detect_tempo_hint(p, click_track(120), 44100) == 97
    named = tmp_path / "groove_140bpm.wav"
    _wav_with_info(named, b"97\x00")
    assert T.detect_tempo_hint(named, None, 44100) == 140
    plain = tmp_path / "plain.aif"
    assert T.detect_tempo_hint(plain, click_track(120), 44100) == 120
