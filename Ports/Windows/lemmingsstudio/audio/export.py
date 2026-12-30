"""Offline render, export, bounce/freeze, stems. Port of Audio/Export.swift.

Offline renders run on a *separate* AudioEngine instance built from the same
project, so exporting never interrupts realtime playback and never mutates the
user's solo/length state (macOS temporarily changed both).
"""
from __future__ import annotations

import math
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

import numpy as np

from ..core.model import AudioClip, Project, Track
from . import fileio
from .engine import AudioEngine, PlaybackScope


class ExportFormat(str, Enum):
    wav = "WAV"
    aiff = "AIFF"
    flac = "FLAC"
    mp3 = "MP3"
    aac = "AAC (m4a)"

    @property
    def ext(self) -> str:
        return {"WAV": "wav", "AIFF": "aiff", "FLAC": "flac", "MP3": "mp3", "AAC (m4a)": "m4a"}[self.value]

    @property
    def needs_ffmpeg(self) -> bool:
        return self in (ExportFormat.mp3, ExportFormat.aac)


@dataclass
class ExportOptions:
    format: ExportFormat = ExportFormat.wav
    bit_depth: str = "24"          # "16" | "24" | "32f"
    mp3_kbps: int = 320
    flac_level: int = 5
    include_metronome: bool = False
    normalize: bool = False
    tail_seconds: float = 1.0


@dataclass
class ExportReport:
    path: Path
    peak: float
    clipped: bool
    frames: int

    @property
    def peak_dbfs(self) -> float:
        return 20.0 * math.log10(self.peak) if self.peak > 1e-6 else -120.0

    def status(self) -> str:
        clip = "⚠️ Clipping detected" if self.clipped else "✓ No clipping"
        return f"Exported → {self.path.name} · Peak {self.peak_dbfs:.1f} dBFS · {clip}"


class CancelledError(Exception):
    pass


def safe_name(s: str) -> str:
    out = re.sub(r"[^A-Za-z0-9_-]", "-", s or "Untitled")
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-") or "Untitled"


def project_length_seconds(project: Project, engine: AudioEngine) -> float:
    tm = engine.transport.tempo_map
    if tm is not None:
        lo, hi = 0.0, 6000.0
        for _ in range(40):
            mid = (lo + hi) / 2
            if tm.beat_at_seconds(mid) < project.length_beats:
                lo = mid
            else:
                hi = mid
        return hi
    return project.length_beats * 60.0 / project.tempo


def make_offline_engine(project: Project, sample_rate: float, live: AudioEngine | None = None) -> AudioEngine:
    if live is not None:
        live.snapshot_plugin_states()
    eng = AudioEngine(sample_rate)
    if live is not None:
        eng.external_effect_factory = live.external_effect_factory
        eng.external_instrument_factory = live.external_instrument_factory
        eng.master_volume = live.master_volume
        eng.playback_scope = live.playback_scope
    eng.attach(project)
    return eng


def render_stereo(project: Project, sample_rate: float, *, live: AudioEngine | None = None,
                  include_metronome: bool = False, scope: PlaybackScope | None = None,
                  solo_track: Track | None = None, length_beats: float | None = None, tail_seconds: float = 1.0,
                  progress: Callable[[float], None] | None = None,
                  cancel: threading.Event | None = None) -> tuple[np.ndarray, float, bool]:
    eng = make_offline_engine(project, sample_rate, live)
    eng.metronome_enabled = include_metronome
    if scope is not None:
        eng.playback_scope = scope
    if solo_track is not None:
        eng.solo_override = solo_track.id
    if length_beats is not None:
        secs = length_beats * 60.0 / project.tempo if eng.transport.tempo_map is None else None
        if secs is None:
            saved = project.length_bars
            project.length_bars = max(1, int(math.ceil(length_beats / project.beats_per_bar)))
            secs = project_length_seconds(project, eng)
            project.length_bars = saved
    else:
        secs = project_length_seconds(project, eng)
    total = int(secs * sample_rate) + int(sample_rate * tail_seconds)
    # Plug-in delay compensation: the mix reaches master `pdc` samples after the
    # timeline, so render that much extra and drop the leading pre-roll.
    with eng.lock:
        pdc = eng.compute_latencies()
    out = np.zeros((total + pdc, 2), dtype=np.float32)
    eng.transport.tempo = project.tempo
    eng.transport.stop(0.0)
    eng.all_notes_off()
    eng.transport.play()
    eng.transport.anchor_sample_time = 0.0
    eng.sample_clock = 0.0
    block = 4096
    pos = 0
    full = total + pdc
    if progress:
        progress(0.0)
    while pos < full:
        if cancel is not None and cancel.is_set():
            raise CancelledError("Export cancelled")
        n = min(block, full - pos)
        L, R = eng.render(n)
        out[pos:pos + n, 0] = L
        out[pos:pos + n, 1] = R
        pos += n
        if progress:
            progress(min(0.92, pos / max(1, full) * 0.92))
    out = out[pdc:]
    peak = float(np.max(np.abs(out))) if total else 0.0
    clipped = bool(peak >= 0.999)
    return out, peak, clipped


def write_file(stereo: np.ndarray, sr: float, path: Path, opts: ExportOptions, project: Project,
               progress: Callable[[float], None] | None = None) -> Path:
    info = {"INAM": project.name or path.stem, "IBPM": str(int(round(project.tempo))),
            "IKEY": project.key.display_name,
            "ICMT": f"Tempo={project.tempo:.3f} BPM; Key={project.key.display_name}"}
    fmt = opts.format
    if opts.normalize:
        peak = float(np.max(np.abs(stereo))) if len(stereo) else 0.0
        if peak > 1e-6:
            stereo = stereo * min(1.0 / peak * 0.98, 16.0)
    if fmt is ExportFormat.wav:
        sub = {"16": "PCM_16", "24": "PCM_24", "32f": "FLOAT"}.get(opts.bit_depth, "PCM_24")
        fileio.write_wav(str(path), stereo, sr, sub, info)
    elif fmt is ExportFormat.aiff:
        import soundfile as sf
        sub = "PCM_16" if opts.bit_depth == "16" else "PCM_24"
        sf.write(str(path), np.clip(stereo, -1, 1), int(sr), subtype=sub, format="AIFF")
    elif fmt is ExportFormat.flac:
        import soundfile as sf
        sub = "PCM_16" if opts.bit_depth == "16" else "PCM_24"
        sf.write(str(path), np.clip(stereo, -1, 1), int(sr), subtype=sub, format="FLAC")
    else:
        with tempfile.TemporaryDirectory(prefix="lemmings_export_") as td:
            tmp = Path(td) / "mix.wav"
            fileio.write_wav(str(tmp), stereo, sr, "FLOAT")
            bpm = str(int(round(project.tempo)))
            key = project.key.display_name
            meta = ["-metadata", f"title={project.name}", "-metadata", f"TBPM={bpm}", "-metadata", f"BPM={bpm}",
                    "-metadata", f"initial_key={key}"]
            if fmt is ExportFormat.mp3:
                fileio.transcode_with_ffmpeg(str(tmp), str(path),
                                             ["-codec:a", "libmp3lame", "-b:a", f"{opts.mp3_kbps}k", *meta])
            else:
                fileio.transcode_with_ffmpeg(str(tmp), str(path), ["-codec:a", "aac", "-b:a", "256k", *meta])
    if progress:
        progress(1.0)
    return path


def export_project(project: Project, path: Path, opts: ExportOptions, sample_rate: float, *,
                   live: AudioEngine | None = None, scope: PlaybackScope | None = PlaybackScope.arrangement,
                   progress: Callable[[float], None] | None = None,
                   cancel: threading.Event | None = None) -> ExportReport:
    path = Path(path)
    if opts.format.needs_ffmpeg and not fileio.find_ffmpeg():
        raise RuntimeError(fileio.FFMPEG_MISSING)
    stereo, peak, clipped = render_stereo(project, sample_rate, live=live, include_metronome=opts.include_metronome,
                                          scope=scope, tail_seconds=opts.tail_seconds, progress=progress,
                                          cancel=cancel)
    write_file(stereo, sample_rate, path, opts, project,
               progress=(lambda p: progress(0.92 + p * 0.08)) if progress else None)
    return ExportReport(path, peak, clipped, len(stereo))


def export_stems(project: Project, folder: Path, opts: ExportOptions, sample_rate: float, *,
                 live: AudioEngine | None = None, progress: Callable[[float], None] | None = None,
                 cancel: threading.Event | None = None) -> list[ExportReport]:
    """One file per track, rendered in isolation (bridge-style `{track}-Stem.wav`)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    reports = []
    tracks = list(project.tracks)
    for i, t in enumerate(tracks):
        def sub(p, i=i):
            if progress:
                progress((i + p) / max(1, len(tracks)))
        stereo, peak, clipped = render_stereo(project, sample_rate, live=live, include_metronome=False,
                                              scope=PlaybackScope.arrangement, solo_track=t,
                                              tail_seconds=opts.tail_seconds, progress=sub, cancel=cancel)
        path = folder / f"{safe_name(t.name)}-Stem.{opts.format.ext}"
        write_file(stereo, sample_rate, path, opts, project)
        reports.append(ExportReport(path, peak, clipped, len(stereo)))
    return reports


def track_content_end_beat(track: Track, project: Project) -> float:
    end = track.content_end_beat(project.tempo)
    if track.use_step_sequencer and track.kind.is_step_editable:
        end = max(end, track.step_pattern.step_count / max(1, track.step_pattern.steps_per_beat))
    return max(float(project.beats_per_bar), end)


def bounce_track(project: Project, track: Track, sample_rate: float, *, live: AudioEngine | None = None,
                 progress: Callable[[float], None] | None = None) -> AudioClip:
    """Render one track in isolation (no metronome, Arrangement scope) to a mono clip at beat 0."""
    end = track_content_end_beat(track, project)
    bars = max(1, int(math.ceil(end / max(1, project.beats_per_bar))))
    stereo, _, _ = render_stereo(project, sample_rate, live=live, include_metronome=False,
                                 scope=PlaybackScope.arrangement, solo_track=track,
                                 length_beats=bars * project.beats_per_bar, progress=progress)
    mono = ((stereo[:, 0] + stereo[:, 1]) * 0.5).astype(np.float32)
    clip = AudioClip(0.0, mono, sample_rate)
    clip.display_name = f"Frozen {track.name}"
    clip.loop_enabled = False
    clip.original_tempo = project.tempo
    return clip
