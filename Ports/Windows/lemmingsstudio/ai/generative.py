"""Deterministic MIDI generators / transforms from App.swift.

Ports (all pure model operations, no engine / UI):

* :func:`generative_disco`        — ``AppState.generativeDisco(on:)`` (App.swift ~5125)
* :func:`fit_notes_to_scale`      — ``AppState.fitSelectedClipToScale`` (App.swift ~5111)
* :func:`quantize_notes`          — ``AppState.quantizeSelectedClip`` (App.swift ~5043)
* :func:`quantize_note_starts`    — the AI producer ``quantize`` op (Agents.swift)
* :func:`quantize_recorded_note`  — overdub note-off quantization (App.swift ~4961)
* :func:`snapped_beat`            — ``AppState.snappedBeat`` (App.swift ~5038)
* :func:`humanize_notes`          — the AI producer ``humanize`` op (Agents.swift)
* :func:`slice_audio_to_midi` / :func:`slice_audio_clip_to_midi`
                                  — ``AppState.sliceAudioClipToMIDI`` (App.swift ~6009)

Functions that replace a clip's notes return the new list so the app layer can
record undo (Swift ``replaceMIDINotes(..., undoName:)``) and call ``engine.rebuild()``.
"""
from __future__ import annotations

import math
import random
from typing import Iterable, Optional, Sequence

import numpy as np

from ..core.model import AudioClip, Clip, ClipNote, InstrumentKind, Project, Track

#: Smallest grid Swift allows for clip/record quantization (1/128 note).
MIN_QUANTIZE_GRID = 0.03125

#: ``sliceAudioClipToMIDI`` constants (App.swift).
SLICE_HOP_SECONDS = 0.035
SLICE_THRESHOLD = 0.18
SLICE_MIN_GAP_BEATS = 0.25
SLICE_NOTE_LENGTH = 0.22
SLICE_BASE_PITCH = 60
SLICE_PITCH_RANGE = 24


def _swift_round(x: float) -> float:
    """Swift ``Double.rounded()`` (half away from zero)."""
    return math.copysign(math.floor(abs(x) + 0.5), x)


# MARK: - Generative Disco


def generative_disco_notes(length_beats: float, project: Project) -> list[ClipNote]:
    """Disco riff for a clip of ``length_beats`` (octave-bass offbeat + chord stabs on beats 2/4)."""
    root = project.key.root
    scale = project.key.scale.notes(root, 48, 84)
    bass = next((n for n in scale if n >= 48), 48)
    chord = [scale[idx] for idx in (0, 2, 4) if idx < len(scale)][:3]
    notes: list[ClipNote] = []
    length = max(4.0, float(length_beats))
    beat = 0.0
    while beat < length:
        notes.append(ClipNote(bass, beat, 0.45, 0.9))
        notes.append(ClipNote(bass + 12, beat + 0.75, 0.18, 0.55))
        if int(beat) % 2 == 1:
            for p in chord:
                notes.append(ClipNote(p + 12, beat, 0.25, 0.72))
        beat += 1.0
    return notes


def generative_disco(clip: Clip, project: Project) -> list[ClipNote]:
    """Port of ``generativeDisco(on:)``: REPLACES ``clip.notes`` and returns them.

    Caller should set status ``"Generated disco riff in ‘<name>’"`` and rebuild the engine.
    """
    notes = generative_disco_notes(clip.length_beats, project)
    clip.notes = notes
    return notes


# MARK: - Fit to scale


def fit_notes_to_scale(notes: Iterable[ClipNote], project: Project) -> list[ClipNote]:
    """Port of ``fitSelectedClipToScale``: copies of ``notes`` with ``project.snap(pitch)``.

    Like Swift, respects ``project.key_snap_enabled`` (no-op when key snap is off).
    Undo name in Swift: ``"Fit ‘<clip>’ to <key.display_name>"``.
    """
    out: list[ClipNote] = []
    for n in notes:
        c = n.copy()
        c.pitch = project.snap(n.pitch)
        out.append(c)
    return out


def fit_clip_to_scale(clip: Clip, project: Project) -> list[ClipNote]:
    """Convenience: replace ``clip.notes`` with :func:`fit_notes_to_scale` and return them."""
    clip.notes = fit_notes_to_scale(clip.notes, project)
    return clip.notes


# MARK: - Quantize


def quantize_notes(notes: Iterable[ClipNote], grid: float) -> float:
    """Port of ``quantizeSelectedClip`` (in place): snap start AND length to ``grid``.

    ``grid`` is clamped to >= 1/32 beat; returns the effective grid (for the status line
    ``"Quantized ‘<clip>’ to <grid> beat grid"``).
    """
    g = max(MIN_QUANTIZE_GRID, float(grid))
    for n in notes:
        n.start = _swift_round(n.start / g) * g
        n.length = max(g, _swift_round(n.length / g) * g)
    return g


def quantize_note_starts(notes: Iterable[ClipNote], grid: float = 0.25) -> None:
    """AI ``quantize`` op: snap note starts only (lengths untouched). ``grid <= 0`` is a no-op."""
    if grid <= 0:
        return
    for n in notes:
        n.start = _swift_round(n.start / grid) * grid


def quantize_recorded_note(start: float, length: float, grid: float) -> tuple[float, float]:
    """Overdub note-off quantization (``grid <= 0`` = quantization off)."""
    start = max(0.0, start)
    length = max(MIN_QUANTIZE_GRID, length)
    if grid > 0:
        start = _swift_round(start / grid) * grid
        length = max(grid, _swift_round(length / grid) * grid)
    return start, length


def snapped_beat(beat: float, grid: float, enabled: bool = True) -> float:
    """Port of ``snappedBeat``: round ``beat`` to the grid when snapping is enabled."""
    if not enabled or grid <= 0:
        return beat
    return _swift_round(beat / grid) * grid


def humanize_notes(notes: Sequence[ClipNote], amount: float = 0.02, rng: Optional[random.Random] = None) -> None:
    """AI ``humanize`` op (in place): start ±``amount`` beats, velocity ±0.1 clamped to [0.1, 1]."""
    r = rng or random.Random()
    a = abs(amount)
    for n in notes:
        n.start = max(0.0, n.start + r.uniform(-a, a))
        n.velocity = min(1.0, max(0.1, n.velocity + r.uniform(-0.1, 0.1)))


# MARK: - Slice audio to MIDI


def slice_audio_to_midi(samples: Sequence[float] | np.ndarray, sr: float, tempo: float) -> list[ClipNote]:
    """Transient slicer from ``sliceAudioClipToMIDI``.

    Scans 35 ms hops; a hop whose absolute peak exceeds 0.18 and lies at least
    0.25 beats after the previous hit becomes a note at the hop start:
    pitch ``60 + min(24, int(peak * 24))``, length 0.22 beats,
    velocity ``clamp(peak, 0.25, 1)``. Returns ``[]`` for silence / no transients.
    """
    x = np.abs(np.asarray(samples, dtype=np.float32).reshape(-1))
    if x.size == 0 or sr <= 0:
        return []
    hop = max(1, int(sr * SLICE_HOP_SECONDS))
    n_hops = (x.size + hop - 1) // hop
    padded = np.zeros(n_hops * hop, dtype=np.float32)
    padded[: x.size] = x
    peaks = padded.reshape(n_hops, hop).max(axis=1)
    thr = np.float32(SLICE_THRESHOLD)
    notes: list[ClipNote] = []
    last_beat = -999.0
    for h in np.nonzero(peaks > thr)[0]:
        i = int(h) * hop
        beat = (i / sr) * tempo / 60.0
        if beat - last_beat >= SLICE_MIN_GAP_BEATS:
            peak = peaks[h]
            pitch = SLICE_BASE_PITCH + min(SLICE_PITCH_RANGE, int(peak * np.float32(SLICE_PITCH_RANGE)))
            notes.append(ClipNote(pitch, beat, SLICE_NOTE_LENGTH, float(min(1.0, max(0.25, float(peak))))))
            last_beat = beat
    return notes


def slice_audio_clip_to_midi(clip: AudioClip, project: Project,
                             target_track: Optional[Track] = None) -> Optional[tuple[Track, Clip]]:
    """Model half of ``sliceAudioClipToMIDI``.

    Creates (and appends) a ``"Slices · <name>"`` sequencer track when
    ``target_track`` is None, adds a ``"Slice MIDI · <name>"`` clip and returns
    ``(track, clip)``; returns None if there is no audio or no transients
    (Swift status: "No audio to slice." / "Slice to MIDI found no clear transients.").
    The caller selects the clip, switches to the piano roll and rebuilds.
    """
    samples = clip.active_samples
    if len(samples) == 0:
        return None
    notes = slice_audio_to_midi(samples, clip.sample_rate, project.tempo)
    if not notes:
        return None
    t = target_track
    if t is None:
        t = Track(f"Slices · {clip.display_name}", InstrumentKind.sequencer, color="#a855f7")
        project.tracks.append(t)
    midi = Clip(f"Slice MIDI · {clip.display_name}", clip.start_beat,
                max(1.0, clip.arrangement_length_beats(project.tempo)), notes, t.color)
    t.clips.append(midi)
    return t, midi
