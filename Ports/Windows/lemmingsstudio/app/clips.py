"""Clip editing, piano roll, import and warp actions (AppState port)."""
from __future__ import annotations

import math
import re
import shutil
import tempfile
import uuid
from pathlib import Path

import numpy as np

from ..audio import fileio
from ..core.model import AudioClip, Clip, ClipNote, GenerativeFill, InstrumentKind, Track, WarpMode
from ..dsp.warp import warp_clip
from .base import ArrangementClipboard, DetailDeck, UndoableEdit, UndoContext, Workspace

_BPM_RE = re.compile(r"([0-9]{2,3})(?:\s|-|_)?bpm")


def tempo_hint(path: str | None, samples: np.ndarray | None, sr: float) -> float | None:
    """Filename → WAV INFO → onset detection (TempoDetector port; fallback if integrations missing)."""
    try:
        from ..integrations.tempo_detect import detect_tempo_hint
        return detect_tempo_hint(path, samples, sr)
    except Exception:
        pass
    if path:
        m = _BPM_RE.search(Path(path).name.lower())
        if m and 50 <= int(m.group(1)) <= 220:
            return float(m.group(1))
        if path.lower().endswith((".wav", ".wave")):
            bpm = fileio.read_wav_info_bpm(path)
            if bpm:
                return bpm
    return None


class ClipActions:
    # ------------------------------------------------------------------ MIDI clips

    def create_midi_clip(self, track: Track, start_beat: float, length_beats: float | None = None,
                         open_piano_roll: bool = False, name: str | None = None, record_undo: bool = True) -> Clip | None:
        if track.kind is InstrumentKind.audio:
            self.set_status("Audio tracks hold audio clips — pick an instrument track for MIDI.")
            return None
        length = length_beats or float(self.project.beats_per_bar)
        clip = Clip(name or f"{track.name} Clip", max(0.0, start_beat), max(0.25, length), [], track.color)
        clip.loop_length_beats = clip.length_beats
        track.clips.append(clip)
        self.selected_track_id = track.id
        self.selected_clip_id = clip.id
        self.selected_audio_clip_id = None
        self.piano_roll_clip_id = clip.id
        self.selected_arrangement_clip_keys = {f"midi:{clip.id}"}
        self.detail_deck = DetailDeck.clip
        self.ensure_arrangement_length(clip.end_beat)
        if record_undo:
            def undo():
                if clip in track.clips:
                    track.clips.remove(clip)
                if self.selected_clip_id == clip.id:
                    self.selected_clip_id = None

            def redo():
                if clip not in track.clips:
                    track.clips.append(clip)
            self.register_undo(UndoableEdit("Create MIDI Clip", undo, redo))
        if open_piano_roll:
            self.workspace = Workspace.pianoRoll
        self.set_status(f"Created MIDI clip on {track.name}")
        self.engine.rebuild()
        self.notify_content()
        self.selection_changed.emit()
        self.piano_roll_changed.emit()
        return clip

    def new_clip_after_last(self, track: Track):
        end = max([c.end_beat for c in track.clips] + [0.0])
        self.create_midi_clip(track, self.snap_arrangement_beat(end, "up"), self.project.beats_per_bar * 4.0)

    def open_in_piano_roll(self, clip: Clip):
        t, _ = self.find_clip(clip.id)
        self.piano_roll_clip_id = clip.id
        self.selected_clip_id = clip.id
        if t:
            self.selected_track_id = t.id
        self.workspace = Workspace.pianoRoll
        self.piano_roll_changed.emit()
        self.selection_changed.emit()

    def duplicate_midi_clip(self, clip: Clip):
        t, _ = self.find_clip(clip.id)
        if t is None:
            return
        c = clip.copy()
        c.name = f"{clip.name} copy"
        c.start_beat = clip.end_beat
        t.clips.append(c)
        self.select_arrangement_clip(t, c)
        self.ensure_arrangement_length(c.end_beat)
        self.register_undo(UndoableEdit("Duplicate MIDI Clip", lambda: t.clips.remove(c) if c in t.clips else None,
                                        lambda: t.clips.append(c) if c not in t.clips else None))
        self.set_status(f"Duplicated ‘{clip.name}’")
        self.engine.rebuild()
        self.notify_content()

    def duplicate_audio_clip(self, clip: AudioClip):
        t, _ = self.find_audio_clip(clip.id)
        if t is None:
            return
        c = clip.copy()
        c.display_name = f"{clip.display_name} copy"
        c.start_beat = clip.start_beat + clip.arrangement_length_beats(self.project.tempo)
        t.audio_clips.append(c)
        self.select_arrangement_clip(t, c)
        self.register_undo(UndoableEdit("Duplicate Audio Clip",
                                        lambda: t.audio_clips.remove(c) if c in t.audio_clips else None,
                                        lambda: t.audio_clips.append(c) if c not in t.audio_clips else None))
        self.set_status(f"Duplicated ‘{clip.display_name}’")
        self.engine.rebuild()
        self.notify_content()

    def delete_midi_clip(self, clip: Clip):
        t, _ = self.find_clip(clip.id)
        if t is None:
            return
        idx = t.clips.index(clip)
        t.clips.remove(clip)
        if self.selected_clip_id == clip.id:
            self.selected_clip_id = None
        if self.piano_roll_clip_id == clip.id:
            self.piano_roll_clip_id = None
        self.selected_arrangement_clip_keys.discard(f"midi:{clip.id}")
        self.register_undo(UndoableEdit("Delete MIDI Clip", lambda: t.clips.insert(min(idx, len(t.clips)), clip),
                                        lambda: t.clips.remove(clip) if clip in t.clips else None))
        self.set_status(f"Deleted MIDI clip ‘{clip.name}’")
        self.engine.rebuild()
        self.notify_content()
        self.selection_changed.emit()

    def delete_audio_clip(self, clip: AudioClip):
        t, _ = self.find_audio_clip(clip.id)
        if t is None:
            return
        idx = t.audio_clips.index(clip)
        t.audio_clips.remove(clip)
        if self.selected_audio_clip_id == clip.id:
            self.selected_audio_clip_id = None
        self.selected_arrangement_clip_keys.discard(f"audio:{clip.id}")
        self.register_undo(UndoableEdit("Delete Audio Clip",
                                        lambda: t.audio_clips.insert(min(idx, len(t.audio_clips)), clip),
                                        lambda: t.audio_clips.remove(clip) if clip in t.audio_clips else None))
        self.set_status(f"Deleted audio clip ‘{clip.display_name}’")
        self.engine.rebuild()
        self.notify_content()
        self.selection_changed.emit()

    def delete_selected_clip(self):
        keys = list(self.selected_arrangement_clip_keys)
        if len(keys) > 1:
            for k in keys:
                kind, cid = k.split(":", 1)
                if kind == "audio":
                    c = self.find_audio_clip(uuid.UUID(cid))[1]
                    if c:
                        self.delete_audio_clip(c)
                else:
                    c = self.find_clip(uuid.UUID(cid))[1]
                    if c:
                        self.delete_midi_clip(c)
            return
        if self.selected_audio_clip:
            self.delete_audio_clip(self.selected_audio_clip)
        elif self.selected_clip:
            self.delete_midi_clip(self.selected_clip)

    def delete_selected_item(self):
        """Delete key priority: piano-roll notes → clip → multi-track → track."""
        if self.workspace is Workspace.pianoRoll and self.delete_selected_piano_roll_notes():
            return
        if self.selected_audio_clip or self.selected_clip or len(self.selected_arrangement_clip_keys) > 1:
            self.delete_selected_clip()
            return
        if len(self.selected_track_ids) > 1:
            self.delete_selected_tracks()
            return
        if self.selected_track:
            self.delete_track(self.selected_track)

    def toggle_clip_active(self, clip: Clip | AudioClip | None = None):
        clip = clip or self.selected_audio_clip or self.selected_clip
        if clip is None:
            return
        clip.is_active = not clip.is_active
        self.set_status(("Activated " if clip.is_active else "Deactivated ") +
                        ("audio clip" if isinstance(clip, AudioClip) else "MIDI clip"))
        self.notify_content()

    def set_clip_start(self, clip, beat: float):
        clip.start_beat = max(0.0, beat)
        self.ensure_arrangement_length(clip.start_beat + (clip.length_beats if isinstance(clip, Clip)
                                                         else clip.arrangement_length_beats(self.project.tempo)))
        self.notify_content()

    def move_midi_clip(self, clip_id: uuid.UUID, target: Track):
        source, clip = self.find_clip(clip_id)
        if source is None:
            return
        idx = source.clips.index(clip)
        old_kind = target.kind
        source.clips.remove(clip)
        clip.is_active = True
        if target.kind is InstrumentKind.audio:
            target.kind = InstrumentKind.analog
        target.clips.append(clip)
        self.select_arrangement_clip(target, clip)

        def undo():
            if clip in target.clips:
                target.clips.remove(clip)
            target.kind = old_kind
            source.clips.insert(min(idx, len(source.clips)), clip)

        def redo():
            for t in self.project.tracks:
                if clip in t.clips:
                    t.clips.remove(clip)
            if target.kind is InstrumentKind.audio:
                target.kind = InstrumentKind.analog
            target.clips.append(clip)

        self.register_undo(UndoableEdit("Move MIDI Clip", undo, redo))
        self.set_status(f"Moved MIDI clip to ‘{target.name}’")
        self.engine.rebuild()
        self.notify_structure()
        self.notify_content()

    def move_audio_clip(self, clip_id: uuid.UUID, target: Track):
        source, clip = self.find_audio_clip(clip_id)
        if source is None:
            return
        idx = source.audio_clips.index(clip)
        old_kind = target.kind
        source.audio_clips.remove(clip)
        clip.is_active = True
        target.kind = InstrumentKind.audio
        target.audio_clips.append(clip)
        self.select_arrangement_clip(target, clip)

        def undo():
            if clip in target.audio_clips:
                target.audio_clips.remove(clip)
            target.kind = old_kind
            source.audio_clips.insert(min(idx, len(source.audio_clips)), clip)

        def redo():
            for t in self.project.tracks:
                if clip in t.audio_clips:
                    t.audio_clips.remove(clip)
            target.kind = InstrumentKind.audio
            target.audio_clips.append(clip)

        self.register_undo(UndoableEdit("Move Audio Clip", undo, redo))
        self.set_status(f"Moved audio clip to ‘{target.name}’")
        self.engine.rebuild()
        self.notify_structure()
        self.notify_content()

    def move_selected_clip_to(self, target: Track):
        if self.selected_audio_clip_id:
            self.move_audio_clip(self.selected_audio_clip_id, target)
        elif self.selected_clip_id:
            self.move_midi_clip(self.selected_clip_id, target)

    # ------------------------------------------------------------------ split / copy / paste

    def split_selected_clip_at_playhead(self):
        if self.selected_audio_clip:
            self.split_audio_clip_at_playhead(self.selected_audio_clip)
        elif self.selected_clip:
            self.split_midi_clip_at_playhead(self.selected_clip)
        else:
            self.set_status("Select a clip to split")

    def split_midi_clip_at_playhead(self, clip: Clip):
        t, _ = self.find_clip(clip.id)
        cut = self.engine.current_beat - clip.start_beat
        if t is None or not (0.05 < cut < clip.length_beats - 0.05):
            self.set_status("Playhead is outside selected MIDI clip")
            return
        before_notes = [n.copy() for n in clip.notes]
        before_len = clip.length_beats
        right = Clip(f"{clip.name} B", clip.start_beat + cut, clip.length_beats - cut,
                     [ClipNote(n.pitch, n.start - cut, n.length, n.velocity) for n in clip.notes if n.start >= cut],
                     clip.color)
        right.loop_enabled = clip.loop_enabled
        right.loop_length_beats = min(clip.loop_length_beats, right.length_beats)
        clip.notes = [n for n in clip.notes if n.start < cut]
        clip.length_beats = cut
        left_notes = list(clip.notes)
        t.clips.append(right)
        self.select_arrangement_clip(t, right)

        def undo():
            if right in t.clips:
                t.clips.remove(right)
            clip.notes = [n.copy() for n in before_notes]
            clip.length_beats = before_len

        def redo():
            clip.notes = list(left_notes)
            clip.length_beats = cut
            if right not in t.clips:
                t.clips.append(right)

        self.register_undo(UndoableEdit("Split MIDI Clip", undo, redo))
        self.set_status("Split MIDI clip at playhead")
        self.engine.rebuild()
        self.notify_content()

    def split_audio_clip_at_playhead(self, clip: AudioClip):
        t, _ = self.find_audio_clip(clip.id)
        total = clip.arrangement_length_beats(self.project.tempo)
        cut = self.engine.current_beat - clip.start_beat
        if t is None or not (0.05 < cut < total - 0.05):
            self.set_status("Playhead is outside selected audio clip")
            return
        orig, orig_len = clip.samples, clip.length_beats_override
        cut_sample = max(1, min(len(orig) - 1, int(cut / total * len(orig))))
        right = clip.copy()
        right.samples = orig[cut_sample:].copy()
        right.display_name = clip.display_name + " B"
        right.start_beat = self.engine.current_beat
        right.length_beats_override = total - cut
        clip.samples = orig[:cut_sample].copy()
        clip.length_beats_override = cut
        for c in (clip, right):
            c.invalidate_peaks()
            if c.warp_enabled:
                warp_clip(c, self.project.tempo)
        t.audio_clips.append(right)
        self.select_arrangement_clip(t, right)

        def undo():
            if right in t.audio_clips:
                t.audio_clips.remove(right)
            clip.samples, clip.length_beats_override = orig, orig_len
            clip.invalidate_peaks()
            warp_clip(clip, self.project.tempo)

        def redo():
            clip.samples, clip.length_beats_override = orig[:cut_sample].copy(), cut
            clip.invalidate_peaks()
            warp_clip(clip, self.project.tempo)
            if right not in t.audio_clips:
                t.audio_clips.append(right)

        self.register_undo(UndoableEdit("Split Audio Clip", undo, redo))
        self.set_status("Split audio clip at playhead")
        self.engine.rebuild()
        self.notify_content()

    def copy_selected_clip(self):
        if self.selected_audio_clip:
            self._clipboard = ArrangementClipboard(audio=self.selected_audio_clip.copy())
            self.set_status(f"Copied audio clip ‘{self.selected_audio_clip.display_name}’")
        elif self.selected_clip:
            self._clipboard = ArrangementClipboard(midi=self.selected_clip.copy())
            self.set_status(f"Copied MIDI clip ‘{self.selected_clip.name}’")
        else:
            self.set_status("Select a clip to copy")

    @property
    def can_paste_clip(self) -> bool:
        return self._clipboard is not None

    def paste_clip(self, beat: float | None = None, target: Track | None = None):
        item = self._clipboard
        if item is None:
            return
        target = target or self.selected_track or (self.project.tracks[0] if self.project.tracks else None)
        if target is None:
            return
        at = max(0.0, self.engine.current_beat if beat is None else beat)
        if item.midi is not None:
            old_kind = target.kind
            if target.kind is InstrumentKind.audio:
                target.kind = InstrumentKind.analog
            c = item.midi.copy()
            c.name = c.name if c.name.endswith("copy") else c.name + " copy"
            c.start_beat = at
            c.color = target.color
            target.clips.append(c)
            self.select_arrangement_clip(target, c)

            def undo():
                if c in target.clips:
                    target.clips.remove(c)
                target.kind = old_kind

            def redo():
                if c not in target.clips:
                    target.clips.append(c)
                if target.kind is InstrumentKind.audio:
                    target.kind = InstrumentKind.analog
            self.register_undo(UndoableEdit("Paste MIDI Clip", undo, redo))
            self.set_status(f"Pasted MIDI clip on ‘{target.name}’")
        else:
            old_kind = target.kind
            target.kind = InstrumentKind.audio
            c = item.audio.copy()
            c.display_name = c.display_name if c.display_name.endswith("copy") else c.display_name + " copy"
            c.start_beat = at
            target.audio_clips.append(c)
            self.select_arrangement_clip(target, c)

            def undo():
                if c in target.audio_clips:
                    target.audio_clips.remove(c)
                target.kind = old_kind

            def redo():
                if c not in target.audio_clips:
                    target.audio_clips.append(c)
                target.kind = InstrumentKind.audio
            self.register_undo(UndoableEdit("Paste Audio Clip", undo, redo))
            self.set_status(f"Pasted audio clip on ‘{target.name}’")
        self.ensure_arrangement_length(at + 4)
        self.engine.rebuild()
        self.notify_structure()
        self.notify_content()

    # ------------------------------------------------------------------ resize / loop

    @staticmethod
    def loop_fill_notes(clip: Clip, unit: float, new_length: float) -> list[ClipNote]:
        """Tile notes in [0, unit) across [0, new_length) as half-open repeats (Arrangement edge-loop)."""
        base = [n for n in clip.notes if n.start < unit - 1e-9]
        out: list[ClipNote] = []
        k = 0
        while k * unit < new_length - 1e-9:
            off = k * unit
            for n in base:
                s = n.start + off
                if s >= new_length - 1e-9:
                    continue
                ln = min(n.length, unit - n.start, new_length - s)
                if ln >= 0.001:
                    out.append(ClipNote(n.pitch, s, ln, n.velocity))
            k += 1
        return out

    def resize_midi_clip(self, clip: Clip, new_length: float, loop_unit: float | None, track: Track):
        new_length = max(0.25, new_length)
        if clip.loop_enabled and track.loop_drag_enabled and new_length > clip.length_beats and loop_unit:
            unit = clip.loop_length_beats if 1 / 32 < clip.loop_length_beats <= loop_unit + 1e-9 else loop_unit
            clip.notes = self.loop_fill_notes(clip, unit, new_length)
            clip.loop_length_beats = unit
        clip.length_beats = new_length
        self.ensure_arrangement_length(clip.end_beat)
        self.notify_content()

    def trim_midi_clip_left(self, clip: Clip, new_start: float):
        end = clip.end_beat
        clip.start_beat = max(0.0, min(new_start, end - 0.25))
        clip.length_beats = end - clip.start_beat
        self.notify_content()

    def resize_audio_clip(self, clip: AudioClip, new_length: float, track: Track, original_length: float):
        clip.length_beats_override = max(0.25, new_length)
        if clip.loop_enabled and track.loop_drag_enabled:
            clip.loop_length_beats = original_length
        self.ensure_arrangement_length(clip.start_beat + clip.length_beats_override)
        self.notify_content()

    def trim_audio_clip_left(self, clip: AudioClip, new_start: float, base_start: float, base_trim: float,
                             base_len: float):
        tempo = self.project.tempo
        full = len(clip.active_samples) / clip.sample_rate * tempo / 60.0
        delta = new_start - base_start
        delta = max(-base_trim, min(delta, base_len - 0.25))
        clip.start_beat = max(0.0, base_start + delta)
        clip.trim_start_beats = max(0.0, min(full - 0.25, base_trim + delta))
        clip.length_beats_override = max(0.25, base_len - delta)
        self.notify_content()

    # --- geometry undo for interactive drags (arrangement move / resize / trim) ---

    _GEOMETRY_ATTRS = ("start_beat", "length_beats", "loop_length_beats", "length_beats_override", "trim_start_beats")

    def clip_geometry(self, clip) -> dict:
        snap = {a: getattr(clip, a) for a in self._GEOMETRY_ATTRS if hasattr(clip, a)}
        if isinstance(clip, Clip):
            snap["notes"] = list(clip.notes)
        return snap

    def _apply_geometry(self, clip, snap: dict):
        for k, v in snap.items():
            setattr(clip, k, list(v) if k == "notes" else v)
        self.engine.rebuild()
        self.notify_content()

    def commit_clip_geometry(self, clip, before: dict, name: str = "Edit Clip") -> bool:
        """Register one undo step for a finished interactive clip drag (the live edit already happened)."""
        after = self.clip_geometry(clip)
        if after == before:
            return False
        self.register_undo(UndoableEdit(name, lambda: self._apply_geometry(clip, before),
                                        lambda: self._apply_geometry(clip, after)))
        self.notify_content()
        return True

    def set_clip_loop_enabled(self, clip, on: bool):
        clip.loop_enabled = bool(on)
        self.set_status(("Enabled" if on else "Disabled") + " clip edge-loop")
        self.engine.rebuild()
        self.notify_content()

    def consolidate_loop(self, clip: Clip):
        t, _ = self.find_clip(clip.id)
        bar = float(self.project.beats_per_bar)
        length = max(clip.length_beats, bar)
        unit = clip.loop_length_beats if 1 / 32 < clip.loop_length_beats <= clip.length_beats else clip.length_beats
        clip.notes = self.loop_fill_notes(clip, unit, length)
        clip.length_beats = length
        self.set_status(f"Consolidated/looped ‘{clip.name}’")
        self.notify_content()

    # ------------------------------------------------------------------ piano roll

    def piano_roll_clip(self) -> Clip | None:
        c = self.find_clip(self.piano_roll_clip_id)[1]
        if c is None and self.selected_clip:
            return self.selected_clip
        if c is None and self.selected_track and self.selected_track.clips:
            return self.selected_track.clips[0]
        return c

    def replace_midi_notes(self, clip_id: uuid.UUID, notes: list[ClipNote], undo_name: str,
                           context: UndoContext = UndoContext.pianoRoll):
        _, clip = self.find_clip(clip_id)
        if clip is None:
            return
        before = [n.copy() for n in clip.notes]
        sig = lambda ns: sorted((n.pitch, round(n.start, 6), round(n.length, 6), round(n.velocity, 4)) for n in ns)  # noqa
        if sig(before) == sig(notes):
            return
        after = list(notes)
        clip.notes = after

        def undo():
            clip.notes = [n.copy() for n in before]
            self.piano_roll_selected_note_ids = {n.id for n in clip.notes}
            self.piano_roll_changed.emit()

        def redo():
            clip.notes = list(after)
            self.piano_roll_selected_note_ids = {n.id for n in clip.notes}
            self.piano_roll_changed.emit()

        self.register_undo(UndoableEdit(undo_name, undo, redo, context))
        self.notify_content()
        self.piano_roll_changed.emit()

    def add_piano_roll_note(self, clip: Clip, pitch: int, start: float, length: float = 0.25, velocity: float = 0.9):
        note = ClipNote(self.project.snap(pitch), start, length, velocity)
        self.replace_midi_notes(clip.id, list(clip.notes) + [note], "Add Piano Roll Note")
        self.piano_roll_selected_note_ids = {note.id}
        t, _ = self.find_clip(clip.id)
        if t is not None:
            self.preview_note(t, note.pitch, 0.25)
        return note

    def edit_piano_roll_notes(self, clip: Clip, new_notes: list[ClipNote], name: str = "Edit Piano Roll Notes"):
        self.replace_midi_notes(clip.id, new_notes, name)

    def set_piano_roll_selection(self, ids) -> None:
        self.piano_roll_selected_note_ids = set(ids)
        self.piano_roll_changed.emit()

    def delete_selected_piano_roll_notes(self) -> bool:
        clip = self.piano_roll_clip()
        sel = self.piano_roll_selected_note_ids
        if clip is None or not sel:
            return False
        after = [n for n in clip.notes if n.id not in sel]
        if len(after) == len(clip.notes):
            return False
        self.replace_midi_notes(clip.id, after, "Delete Piano Roll Note" if len(sel) == 1 else "Delete Piano Roll Notes")
        self.piano_roll_selected_note_ids = set()
        self.piano_roll_changed.emit()
        return True

    def fit_clip_to_scale(self, clip: Clip | None = None, selected_only: bool = False):
        clip = clip or self.piano_roll_clip() or self.selected_clip
        if clip is None:
            self.set_status("Select a MIDI clip to fit to scale.")
            return
        sel = self.piano_roll_selected_note_ids if selected_only else None
        after = []
        for n in clip.notes:
            c = n.copy()
            c.id = n.id
            if sel is None or n.id in sel:
                c.pitch = self.project.key.snap(n.pitch)
            after.append(c)
        name = "Fit Selected Notes to Scale" if selected_only else f"Fit ‘{clip.name}’ to {self.project.key.display_name}"
        self.replace_midi_notes(clip.id, after, name)

    def quantize_clip(self, clip: Clip | None = None, grid: float | None = None):
        clip = clip or self.selected_clip
        if clip is None:
            self.set_status("Select a MIDI clip to quantize")
            return
        g = max(0.03125, grid or self.record_quantization_beats)
        for n in clip.notes:
            n.start = round(n.start / g) * g
            n.length = max(g, round(n.length / g) * g)
        self.set_status(f"Quantized ‘{clip.name}’ to {g:g} beat grid")
        self.notify_content()

    def generative_fill(self, clip: Clip | None = None):
        clip = clip or self.selected_clip
        if clip is None:
            self.set_status("Select a MIDI clip for Generative Fill")
            return
        until = max(clip.length_beats, self.project.length_beats - clip.start_beat)
        clip.notes = GenerativeFill().fill(clip, self.project, until)
        far = max([n.start + n.length for n in clip.notes] + [clip.length_beats])
        clip.length_beats = math.ceil(far)
        self.set_status(f"Generative fill → ‘{clip.name}’ ({len(clip.notes)} notes)")
        self.engine.rebuild()
        self.notify_content()

    def generative_disco(self, clip: Clip | None = None):
        clip = clip or self.piano_roll_clip() or self.selected_clip
        if clip is None:
            self.set_status("Select a MIDI clip for Generative Disco.")
            return
        key = self.project.key
        scale = key.scale.notes(key.root, 48, 84)
        bass = next((n for n in scale if n >= 48), 48)
        chord = [scale[i] for i in (0, 2, 4) if i < len(scale)][:3]
        notes = []
        length = max(4.0, clip.length_beats)
        beat = 0.0
        while beat < length:
            notes.append(ClipNote(bass, beat, 0.45, 0.9))
            notes.append(ClipNote(bass + 12, beat + 0.75, 0.18, 0.55))
            if int(beat) % 2 == 1:
                for p in chord:
                    notes.append(ClipNote(p + 12, beat, 0.25, 0.72))
            beat += 1.0
        clip.notes = notes
        self.set_status(f"Generated disco riff in ‘{clip.name}’")
        self.engine.rebuild()
        self.notify_content()

    def preview_note(self, track: Track, pitch: int, seconds: float = 0.25, velocity: float = 0.9):
        from PySide6.QtCore import QTimer
        self.engine.send_note(track, pitch, velocity, True)
        QTimer.singleShot(int(seconds * 1000), lambda: self.engine.send_note(track, pitch, 0.0, False))

    # ------------------------------------------------------------------ warp / tempo / gain

    def set_warp(self, clip: AudioClip, enabled: bool | None = None, mode: WarpMode | None = None,
                 original_tempo: float | None = None):
        if enabled is not None:
            clip.warp_enabled = enabled
        if mode is not None:
            clip.warp_mode = mode
            clip.warp_enabled = True
        if original_tempo is not None:
            clip.original_tempo = original_tempo
        warp_clip(clip, self.project.tempo)
        self.set_status(f"Warp {'on' if clip.warp_enabled else 'off'} · {clip.warp_mode.value} at "
                        f"{clip.original_tempo:.0f} BPM")
        self.notify_content()

    def set_clip_tempo(self, clip: AudioClip, bpm: float, enable_warp: bool = True):
        clip.original_tempo = max(40.0, min(300.0, bpm))
        clip.manual_tempo_override = True
        if enable_warp:
            clip.warp_enabled = True
        warp_clip(clip, self.project.tempo)
        self.set_status(f"Clip tempo → {clip.original_tempo:.1f} BPM")
        self.notify_content()

    def reset_clip_tempo_to_detected(self, clip: AudioClip):
        if clip.detected_tempo:
            clip.original_tempo = clip.detected_tempo
            clip.manual_tempo_override = False
            warp_clip(clip, self.project.tempo)
            self.notify_content()

    def set_clip_gain(self, clip: AudioClip, db: float):
        clip.gain_db = max(-36.0, min(24.0, db))
        self.notify_content()

    def set_clip_pitch(self, clip: AudioClip, semis: int | None = None, cents: float | None = None):
        if semis is not None:
            clip.pitch_semitones = max(-48, min(48, int(semis)))
        if cents is not None:
            clip.pitch_cents = max(-100.0, min(100.0, float(cents)))
        self.notify_content()

    # ------------------------------------------------------------------ import

    def import_media_file(self, path: str, target: Track | None = None, force_new_track: bool = False,
                          at_beat: float | None = None):
        ext = Path(path).suffix.lower().lstrip(".")
        if ext in fileio.MIDI_EXTENSIONS:
            return self.import_midi_file(path, target, force_new_track, at_beat)
        if ext in fileio.AUDIO_EXTENSIONS or ext in fileio.VIDEO_EXTENSIONS:
            return self.import_audio_file(path, target=target, force_new_track=force_new_track)
        self.set_status(f"Unsupported file type: .{ext}")
        return None

    def import_audio_file(self, path: str, name: str | None = None, original_tempo: float | None = None,
                          target: Track | None = None, force_new_track: bool = False, on_done=None,
                          at_beat: float | None = None):
        """Decode off the UI thread, then insert the clip (undoable 'Import Audio Clip').
        `at_beat` places the clip at an explicit beat (e.g. a Session scene slot)."""
        self.set_status(f"Importing {Path(path).name}…")

        def work():
            data, sr = fileio.read_audio_mono(path)
            hint = original_tempo or tempo_hint(path, data, sr)
            return data, sr, hint

        def done(res):
            data, sr, hint = res
            if target is not None and not force_new_track and target.kind is InstrumentKind.audio:
                dest = target
            elif not force_new_track and self.selected_track and self.selected_track.kind is InstrumentKind.audio:
                dest = self.selected_track
            else:
                dest = self.make_track(name or Path(path).stem, InstrumentKind.audio)
                self.project.tracks.append(dest)
            tempo = self.project.tempo
            natural = max([c.start_beat + len(c.samples) / c.sample_rate * tempo / 60.0 for c in dest.audio_clips],
                          default=self.engine.current_beat)
            if at_beat is not None:
                natural = at_beat
            clip = AudioClip(max(0.0, self.snap_arrangement_beat(natural)), data, sr)
            clip.display_name = name or Path(path).stem
            clip.source_url = str(path)
            clip.detected_tempo = hint
            if hint and hint > 0:
                clip.original_tempo = hint
                clip.warp_enabled = self.auto_warp_imported_audio and abs(hint - tempo) > 0.01
                clip.warp_mode = self.default_warp_mode
                warp_clip(clip, tempo)
            clip.loop_length_beats = clip.arrangement_length_beats(tempo)
            if dest.name in ("Splice", "Audio"):
                dest.name = clip.display_name
            dest.audio_clips.append(clip)
            self.select_arrangement_clip(dest, clip)
            self.ensure_arrangement_length(clip.start_beat + clip.arrangement_length_beats(tempo))
            self.register_undo(UndoableEdit("Import Audio Clip",
                                            lambda: dest.audio_clips.remove(clip) if clip in dest.audio_clips else None,
                                            lambda: dest.audio_clips.append(clip) if clip not in dest.audio_clips else None))
            self.set_status(f"Imported audio clip ‘{clip.display_name}’" +
                            (f" — detected {int(hint)} BPM" if hint else ""))
            self.engine.rebuild()
            self.notify_structure()
            self.notify_content()
            if on_done:
                on_done(clip)

        self.run_background("Import", work, done, lambda e: self.set_status(f"⚠️ Import failed: {e}"))

    def import_midi_file(self, path: str, target: Track | None = None, force_new_track: bool = False,
                         at_beat: float | None = None) -> Clip | None:
        try:
            notes, total = fileio.read_midi_notes(path)
        except Exception as exc:
            self.set_status(f"⚠️ MIDI import failed: {exc}")
            return None
        if target is not None and not force_new_track and target.kind is not InstrumentKind.audio:
            dest = target
        elif not force_new_track and self.selected_track and self.selected_track.kind is not InstrumentKind.audio:
            dest = self.selected_track
        else:
            dest = self.make_track(Path(path).stem, InstrumentKind.analog)
            self.project.tracks.append(dest)
        bar = float(self.project.beats_per_bar)
        start = self.snap_arrangement_beat(self.engine.current_beat if at_beat is None else at_beat)
        length = self.snap_arrangement_beat(max(bar, total), "up")
        cn = [ClipNote(p, s, l, v) for p, s, l, v in notes] or [ClipNote(60, 0, 1, 0.85)]
        clip = Clip(Path(path).stem, start, length, cn, dest.color)
        clip.loop_length_beats = length
        dest.clips.append(clip)
        self.select_arrangement_clip(dest, clip)
        self.ensure_arrangement_length(clip.end_beat)
        self.set_status(f"Imported MIDI ‘{clip.name}’ ({len(cn)} notes)")
        self.engine.rebuild()
        self.notify_structure()
        self.notify_content()
        return clip

    def export_clip_midi(self, clip: Clip, path: str):
        fileio.write_midi_notes(path, [(n.pitch, n.start, n.length, n.velocity) for n in clip.notes],
                                self.project.tempo)
        self.set_status(f"Exported MIDI → {Path(path).name}")

    def slice_audio_clip_to_midi(self, clip: AudioClip):
        samples = clip.active_samples
        if len(samples) == 0:
            self.set_status("No audio to slice.")
            return
        try:
            from ..ai.generative import slice_audio_to_midi
            notes = slice_audio_to_midi(samples, clip.sample_rate, self.project.tempo)
        except Exception:
            notes = self._slice_fallback(samples, clip.sample_rate)
        t = self.make_track(f"Slices · {clip.display_name}", InstrumentKind.sequencer)
        self.project.tracks.append(t)
        length = max(1.0, clip.arrangement_length_beats(self.project.tempo))
        c = Clip(f"Slices · {clip.display_name}", clip.start_beat, length, notes, t.color)
        t.clips.append(c)
        self.engine.rebuild()
        self.open_in_piano_roll(c)
        self.set_status(f"Sliced ‘{clip.display_name}’ into {len(notes)} MIDI hits")
        self.notify_structure()

    def _slice_fallback(self, samples, sr):
        hop = max(1, int(sr * 0.035))
        tempo = self.project.tempo
        notes, last = [], -1e9
        for i in range(0, len(samples) - hop, hop):
            peak = float(np.max(np.abs(samples[i:i + hop])))
            beat = i / sr * tempo / 60.0
            if peak > 0.18 and beat - last >= 0.25:
                notes.append(ClipNote(int(60 + min(1.0, peak) * 24), beat, 0.22, min(1.0, peak + 0.3)))
                last = beat
        return notes

    # ------------------------------------------------------------------ shell helpers (Windows UI)

    def insert_chord_progression(self, chords, track: Track | None = None, start_beat: float = 0.0,
                                 beats_per_chord: float = 2.0) -> Clip | None:
        """Chord generator 'Insert as clip': one chord every `beats_per_chord` beats (undoable)."""
        track = track or self.selected_track
        if track is None or track.kind is InstrumentKind.audio or not chords:
            self.set_status("Select an instrument track to insert a chord progression.")
            return None
        clip = Clip("Chords", max(0.0, start_beat), len(chords) * beats_per_chord, [], track.color)
        clip.loop_length_beats = clip.length_beats
        for i, chord in enumerate(chords):
            for n in chord.midi_notes(4):
                clip.notes.append(ClipNote(self.project.snap(n), i * beats_per_chord, beats_per_chord * 0.9, 0.85))
        track.clips.append(clip)
        self.register_undo(UndoableEdit("Insert Chord Progression",
                                        lambda: track.clips.remove(clip) if clip in track.clips else None,
                                        lambda: track.clips.append(clip) if clip not in track.clips else None))
        self.ensure_arrangement_length(clip.end_beat)
        self.selected_clip_id = clip.id
        self.piano_roll_clip_id = clip.id
        self.set_status(f"Inserted chord progression on ‘{track.name}’")
        self.engine.rebuild()
        self.notify_content()
        self.selection_changed.emit()
        return clip

    def generate_on_track(self, track: Track) -> Clip | None:
        """Clip deck 'Generate': step tracks get their groove printed to a clip, other
        instrument tracks get a 4-bar generative fill clip after the last clip."""
        if track.kind is InstrumentKind.audio:
            return None
        if track.kind.is_step_editable:
            from ..dsp.instruments import BHANGRA_GROOVES, groove
            from .tracks import load_bhangra_groove, load_drum_groove
            from ..core.model import DrumGenre
            if track.kind in (InstrumentKind.bhangraArchitect, InstrumentKind.bhangraDhol,
                              InstrumentKind.indianPercussion):
                load_bhangra_groove(track.step_pattern, BHANGRA_GROOVES[0])
            elif track.kind is InstrumentKind.guaracha2C:
                load_drum_groove(track.step_pattern, groove(DrumGenre.guaracha))
            else:
                load_drum_groove(track.step_pattern, groove(track.drum_genre))
            track.sync_layer_cells_from_pattern()
            return self.create_arrangement_clip_from_step_pattern(track, "Generated Groove")
        start = max([c.end_beat for c in track.clips] + [0.0])
        clip = Clip("Generated", start, self.project.beats_per_bar * 4.0, [], track.color)
        clip.notes = GenerativeFill().fill(clip, self.project, clip.length_beats)
        clip.loop_length_beats = clip.length_beats
        track.clips.append(clip)
        self.register_undo(UndoableEdit("Generate Clip",
                                        lambda: track.clips.remove(clip) if clip in track.clips else None,
                                        lambda: track.clips.append(clip) if clip not in track.clips else None))
        self.ensure_arrangement_length(clip.end_beat)
        self.set_status(f"Generated a 4-bar clip on ‘{track.name}’")
        self.engine.rebuild()
        self.notify_content()
        return clip

    def reset_clip_gain_pitch(self, clip: AudioClip):
        clip.gain_db = 0.0
        clip.pitch_semitones = 0
        clip.pitch_cents = 0.0
        self.set_status("Reset audio clip gain/pitch")
        if not self.is_playing:
            self.engine.rebuild()
        self.notify_content()

    def import_audio_to_scene(self, path: str, track: Track, scene: int):
        """Session view: drop an audio file on an audio track's scene slot."""
        beat = scene * self.project.beats_per_bar * 4.0
        ext = Path(path).suffix.lower().lstrip(".")
        if ext in fileio.MIDI_EXTENSIONS:
            return self.import_midi_file(path, track, False, beat)
        return self.import_audio_file(path, target=track, at_beat=beat)
