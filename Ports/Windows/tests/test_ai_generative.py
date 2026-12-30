"""Generative helpers (ports of App.swift generativeDisco / fit-to-scale / quantize / slice-to-MIDI)."""
from __future__ import annotations

import random

import numpy as np
import pytest

from lemmingsstudio.ai import generative as G
from lemmingsstudio.core.model import AudioClip, Clip, ClipNote, InstrumentKind, Project, Track
from lemmingsstudio.core.theory import ScaleLibrary


def test_generative_disco_c_major():
    p = Project()
    clip = Clip("Riff", 0, 4)
    notes = G.generative_disco(clip, p)
    assert clip.notes is notes
    # per beat: bass + octave offbeat; odd beats add 3 chord stabs
    assert len(notes) == 4 * 2 + 2 * 3
    assert (notes[0].pitch, notes[0].start, notes[0].length, notes[0].velocity) == (48, 0.0, 0.45, 0.9)
    assert (notes[1].pitch, notes[1].start) == (60, 0.75)
    stabs = sorted(n.pitch for n in notes if n.start == 1.0 and n.length == 0.25)
    assert stabs == [60, 64, 67]
    # min length is 4 beats; longer clips extend
    assert len(G.generative_disco(Clip("x", 0, 2), p)) == 14
    assert max(n.start for n in G.generative_disco(Clip("x", 0, 8), p)) == pytest.approx(7.75)


def test_fit_notes_to_scale():
    p = Project()
    p.key_root = 9
    p.scale = ScaleLibrary.naturalMinor
    src = [ClipNote(61, 0, 1), ClipNote(60, 1, 1), ClipNote(66, 2, 1)]
    out = G.fit_notes_to_scale(src, p)
    assert [n.pitch for n in out] == [60, 60, 65]
    assert [n.pitch for n in src] == [61, 60, 66]  # originals untouched
    p.key_snap_enabled = False
    assert [n.pitch for n in G.fit_notes_to_scale(src, p)] == [61, 60, 66]


def test_quantize_helpers():
    notes = [ClipNote(60, 0.13, 0.1), ClipNote(60, 0.375, 0.6)]
    g = G.quantize_notes(notes, 0.25)
    assert g == 0.25
    assert [(n.start, n.length) for n in notes] == [(0.25, 0.25), (0.5, 0.5)]  # .125/.375 round half up
    assert G.quantize_notes([], 0.0) == G.MIN_QUANTIZE_GRID
    n2 = [ClipNote(60, 1.1, 0.3)]
    G.quantize_note_starts(n2, 0.5)
    assert (n2[0].start, n2[0].length) == (1.0, 0.3)
    assert G.quantize_recorded_note(0.37, 0.05, 0.25) == (0.25, 0.25)
    assert G.quantize_recorded_note(0.37, 0.01, 0) == (0.37, 0.03125)
    assert G.snapped_beat(1.3, 0.25) == 1.25 and G.snapped_beat(1.3, 0.25, enabled=False) == 1.3


def test_humanize_is_seeded_and_clamped():
    a = [ClipNote(60, 0.0, 1, 0.95), ClipNote(60, 1.0, 1, 0.1)]
    b = [n.copy() for n in a]
    G.humanize_notes(a, 0.05, rng=random.Random(7))
    G.humanize_notes(b, 0.05, rng=random.Random(7))
    assert [(n.start, n.velocity) for n in a] == [(n.start, n.velocity) for n in b]
    for n in a:
        assert n.start >= 0 and 0.1 <= n.velocity <= 1.0
    assert abs(a[1].start - 1.0) <= 0.05


def click_track(sr: float, tempo: float, beats: int, amp: float = 0.9) -> np.ndarray:
    x = np.zeros(int(sr * beats * 60 / tempo) + 100, dtype=np.float32)
    for b in range(beats):
        i = int(round(b * 60 / tempo * sr))
        x[i:i + 20] = amp * np.exp(-np.arange(20) / 5.0)
    return x


def test_slice_audio_to_midi_on_clicks():
    sr, tempo = 44100.0, 120.0
    x = click_track(sr, tempo, 4)
    notes = G.slice_audio_to_midi(x, sr, tempo)
    assert len(notes) == 4
    hop_beats = int(sr * 0.035) / sr * tempo / 60
    for k, n in enumerate(notes):
        assert abs(n.start - k) <= hop_beats + 1e-9
        assert n.pitch == 60 + min(24, int(np.float32(0.9) * np.float32(24)))
        assert n.length == 0.22 and n.velocity == pytest.approx(0.9)
    # silence / quiet audio / empty
    assert G.slice_audio_to_midi(np.zeros(44100), sr, tempo) == []
    assert G.slice_audio_to_midi(click_track(sr, tempo, 4, amp=0.1), sr, tempo) == []
    assert G.slice_audio_to_midi([], sr, tempo) == []


def test_slice_min_gap():
    sr, tempo = 1000.0, 60.0  # 35-sample hops, 1 beat = 1000 samples
    x = np.zeros(2000, dtype=np.float32)
    x[[0, 100, 300]] = 1.0  # 0.1 and 0.3 beats: only 0 and 0.3 (gap >= .25) survive
    notes = G.slice_audio_to_midi(x, sr, tempo)
    assert [n.start for n in notes] == [0.0, pytest.approx(0.28)]
    assert notes[0].pitch == 84 and notes[0].velocity == 1.0


def test_slice_audio_clip_creates_track():
    p = Project()
    p.tempo = 120.0
    ac = AudioClip(2.0, click_track(44100.0, 120.0, 4), 44100.0)
    ac.display_name = "Loop"
    res = G.slice_audio_clip_to_midi(ac, p)
    assert res is not None
    t, clip = res
    assert t in p.tracks and t.name == "Slices · Loop" and t.kind is InstrumentKind.sequencer
    assert clip.name == "Slice MIDI · Loop" and clip.start_beat == 2.0 and len(clip.notes) == 4
    target = Track("Target", InstrumentKind.drums)
    t2, _ = G.slice_audio_clip_to_midi(ac, p, target)
    assert t2 is target and target not in p.tracks
    assert G.slice_audio_clip_to_midi(AudioClip(0, np.zeros(100), 44100.0), p) is None
