"""Recording, MIDI input/learn/overdub, drum pads, plug-in scanning, user library,
autosave/recovery (AppState port).

Threading: MIDI events arrive on the MIDI dispatcher thread and are posted to
the Qt thread before touching the model; the recorder is polled from the UI
clock (~30 Hz).
"""
from __future__ import annotations

import logging
import math
import time
import uuid
from pathlib import Path

from PySide6.QtCore import QTimer

from ..core import paths
from ..core.automation import AutomationPoint
from ..core.model import AudioInputMonitorMode, Clip, ClipNote, InstrumentKind, Track
from .base import DetailDeck, UndoableEdit

log = logging.getLogger(__name__)


class IOActions:
    def init_io(self):
        from ..audio.recording import AudioRecorder
        from ..midi.mapping import MIDILearnSession, MIDIMappingStore
        from ..midi.mpe import MPESettings
        s = self.settings
        self.recorder = AudioRecorder(lambda: self.project.tempo, lambda: self.engine.current_beat,
                                      lambda: self.engine.sample_rate)
        self.recorder.on_diagnostic = lambda msg: self.post(lambda: self._recorder_diag(msg))
        self.midi_overdub_recording = False
        self._count_in_timer: QTimer | None = None
        self._recording_notes: dict[str, tuple] = {}
        self._live_note_counts: dict[str, int] = {}
        self._step_record_starts: dict[uuid.UUID, float] = {}
        # MIDI
        self.midi_map = MIDIMappingStore.load(s)
        self.midi_learn = MIDILearnSession(self.midi_map)
        self.pending_midi_learn = None
        self.midi_learn_status = "MIDI learn idle"
        self.midi_source_names: list[str] = []
        self.midi_monitor_lines: list[str] = []
        self.mpe = MPESettings.from_settings(s)
        self.mpe_status = "Pitch bend centered"
        self.drum_pad_learn_mode = False
        self.drum_pad_learn_voice = None
        self.drum_pad_last_hit = "No pad hit yet"
        self._midi = None
        # Plug-ins
        from ..plugins import scanner
        try:
            self.discovered_plugins = scanner.load_cached(s)
        except Exception:
            self.discovered_plugins = []
        self.plugin_scan_status = (f"{len(self.discovered_plugins)} cached plug-in(s)" if self.discovered_plugins
                                   else "Not scanned")
        self._editor_sessions: dict = {}
        # Library
        self.user_library_items = []
        self.user_library_status = "Choose a User Library folder to scan one-shots, loops, and MIDIs."
        self.user_library_scanning = False
        self.user_library_preview_status = "Preview ready. Drag samples/MIDI into Arrangement or onto a track."
        self._library_scanner = None
        self._audio_preview = None
        self._midi_preview = None
        # Recovery
        self._recovery = None
        self._last_autosave = time.monotonic()
        try:
            from ..core.recovery import ProjectRecoveryService
            self._recovery = ProjectRecoveryService()
        except Exception:
            log.exception("recovery service unavailable")

    # ------------------------------------------------------------------ lifecycle

    def start_io(self):
        self.setup_midi()
        if self.settings.str("userLibraryFolder"):
            self.scan_user_library()

    def on_tick(self):
        rec = self.recorder
        if rec.is_recording:
            try:
                if rec.poll():
                    self.content_changed.emit()
            except Exception:
                log.exception("recorder poll failed")
        if self._count_in_timer is None and self.is_playing:
            pass
        self._maybe_autosave()

    def _recorder_diag(self, msg: str):
        self.recorder_status = msg or ""
        self.status_changed.emit(self.status_message)

    def _is_recording(self) -> bool:
        return self.recorder.is_recording or self.midi_overdub_recording

    @property
    def is_recording(self) -> bool:
        return self._is_recording()

    @property
    def count_in_pending(self) -> bool:
        return self._count_in_timer is not None

    # ------------------------------------------------------------------ recording transport

    def _record_targets(self) -> list[Track]:
        armed = [t for t in self.project.tracks if t.armed]
        if armed:
            return armed
        return [self.selected_track] if self.selected_track else []

    def toggle_record(self):
        if self._count_in_timer is not None:
            self._count_in_timer.stop()
            self._count_in_timer = None
            self.engine.stop_count_in_click()
            beat = self.engine.current_beat
            with self.engine.lock:
                self.engine.transport.stop(beat)
            self.engine.all_notes_off()
            self._live_note_counts.clear()
            self.record_status = "Count-in cancelled"
            self.set_status(self.record_status)
            self.recording_changed.emit()
            self.transport_changed.emit()
            return
        if self._is_recording():
            self._stop_recording()
            return
        targets = self._record_targets()
        if not targets:
            self.set_status("Arm or select a track before recording")
            return
        if not self.output.is_running:
            self.start_audio()
        if self.count_in_enabled and self.metronome_enabled and not self.is_playing:
            beats = max(1, self.count_in_beats)
            secs = beats * 60.0 / max(20.0, self.project.tempo)
            self.engine.start_count_in_click(beats, self.project.tempo)
            self.engine.all_notes_off()
            self.record_status = f"Count-in: {beats} beats…"
            self.set_status(self.record_status)
            t = QTimer(self)
            t.setSingleShot(True)
            t.timeout.connect(lambda: self._count_in_done(targets))
            t.start(int(secs * 1000))
            self._count_in_timer = t
            self.recording_changed.emit()
            self.transport_changed.emit()
        else:
            self._begin_recording(targets)

    def _count_in_done(self, targets):
        self._count_in_timer = None
        self.engine.stop_count_in_click()
        self._begin_recording(targets)

    def _begin_recording(self, targets: list[Track]):
        with self.engine.lock:
            self.engine.transport.tempo = self.project.tempo
            if not self.engine.transport.is_playing:
                self.engine.transport.play()
        warning = ""
        audio_targets = [t for t in targets if t.kind is InstrumentKind.audio]
        if audio_targets:
            t = audio_targets[0]
            monitor = t.audio_input_monitor_mode is not AudioInputMonitorMode.off
            clip = self.recorder.start(t, monitor)
            if clip is None:
                warning = self.recorder.last_error or "Could not start recording"
            elif self.recorder.last_error:
                warning = self.recorder.last_error
        midi_targets = [t for t in targets if t.kind is not InstrumentKind.audio]
        if midi_targets:
            self.midi_overdub_recording = True
            beat = self.engine.current_beat
            for t in midi_targets:
                if t.kind.is_step_editable and t.use_step_sequencer:
                    self._step_record_starts[t.id] = beat
            self._prepare_overdub_clips(midi_targets)
        names = ", ".join(t.name for t in targets)
        self.record_status = f"Recording / overdubbing on {names}" + (f" — {warning}" if warning else "")
        self.set_status(self.record_status)
        self.recording_changed.emit()
        self.transport_changed.emit()
        self.content_changed.emit()

    def _stop_recording(self):
        stop_beat = self.engine.current_beat
        committed = None
        if self.recorder.is_recording:
            track = getattr(self.recorder, "_active_track", None)
            track = track or next((t for t in self.project.tracks if t.armed and t.kind is InstrumentKind.audio), None)
            if track is not None:
                committed = self.recorder.stop(track)
            else:
                self.recorder.cancel()
            if committed is not None:
                self.select_arrangement_clip(track, committed)
                self.register_undo(UndoableEdit(
                    "Record Audio Clip",
                    lambda: track.audio_clips.remove(committed) if committed in track.audio_clips else None,
                    lambda: track.audio_clips.append(committed) if committed not in track.audio_clips else None))
        self._finalize_step_recordings(stop_beat)
        self.midi_overdub_recording = False
        self._recording_notes.clear()
        self.engine.all_notes_off()
        with self.engine.lock:
            self.engine.transport.stop(stop_beat)
        err = self.recorder.last_error if committed is None and self.recorder.last_error else ""
        self.record_status = err or f"Record stopped at beat {stop_beat:.2f}"
        self.set_status(self.record_status)
        self.engine.rebuild()
        self.recording_changed.emit()
        self.transport_changed.emit()
        self.content_changed.emit()

    def stop_transport(self):
        if self._count_in_timer is not None:
            self._count_in_timer.stop()
            self._count_in_timer = None
            self.engine.stop_count_in_click()
        if self._is_recording():
            self._stop_recording()
            return
        super().stop_transport()

    def _finalize_step_recordings(self, stop_beat: float):
        for tid, start in list(self._step_record_starts.items()):
            t = self.project.track(tid)
            if t is not None and t.kind.is_step_editable:
                self.create_arrangement_clip_from_step_pattern(t, "Recorded Step Sequence", start,
                                                               max(stop_beat, start + 0.03125), True, True)
        self._step_record_starts.clear()

    # ------------------------------------------------------------------ MIDI overdub

    def _clip_for_overdub(self, track: Track, beat: float) -> Clip | None:
        sel = self.selected_clip
        if sel is not None and sel in track.clips and sel.is_active and beat >= sel.start_beat:
            return sel
        for c in track.clips:
            if c.is_active and c.start_beat <= beat < c.end_beat:
                return c
        prior = [c for c in track.clips if c.is_active and c.start_beat <= beat]
        return max(prior, key=lambda c: c.start_beat) if prior else None

    def _prepare_overdub_clips(self, targets: list[Track]):
        beat = self.engine.current_beat
        bar = float(self.project.beats_per_bar)
        for t in targets:
            if t.kind.is_step_editable and t.use_step_sequencer:
                continue
            if self._clip_for_overdub(t, beat) is None:
                self.create_midi_clip(t, math.floor(beat / bar) * bar, bar, open_piano_roll=False)

    def _grow_clip(self, clip: Clip, beat: float):
        required = max(0.25, beat - clip.start_beat)
        if required > clip.length_beats:
            snap = self.grid_subdivision_beats if self.snap_to_grid_enabled else 0.03125
            clip.length_beats = math.ceil(required / snap) * snap
        self.ensure_arrangement_length(beat)

    def _overdub_note_on(self, track: Track, note: int, velocity: float, channel: int):
        if track.kind.is_step_editable and track.use_step_sequencer:
            return
        beat = self.engine.current_beat
        clip = self._clip_for_overdub(track, beat)
        if clip is None:
            bar = float(self.project.beats_per_bar)
            clip = self.create_midi_clip(track, math.floor(beat / bar) * bar, bar, open_piano_roll=False)
            if clip is None:
                return
        self._grow_clip(clip, beat + 0.03125)
        self._recording_notes[f"{track.id}-{channel}-{note}"] = (clip, beat, note, velocity)

    def _overdub_note_off(self, track: Track, note: int, channel: int):
        rec = self._recording_notes.pop(f"{track.id}-{channel}-{note}", None)
        if rec is None:
            return
        clip, start_beat, pitch, vel = rec
        now = self.engine.current_beat
        end = max(now, start_beat + 0.03125)
        rel = max(0.0, start_beat - clip.start_beat)
        ln = max(0.03125, end - start_beat)
        if self.record_quantization_enabled:
            g = max(0.03125, self.record_quantization_beats)
            rel = round(rel / g) * g
            ln = max(g, round(ln / g) * g)
        clip.notes.append(ClipNote(pitch, rel, ln, vel))
        self._grow_clip(clip, clip.start_beat + rel + ln)
        self.notify_content()

    # ------------------------------------------------------------------ MIDI input

    def setup_midi(self):
        from ..midi.input import MIDIInputManager
        if self._midi is None:
            try:
                self._midi = MIDIInputManager(name_filter=self.settings.get("midiInputFilter") or None)
            except Exception as exc:
                self.midi_learn_status = f"MIDI unavailable: {exc}"
                return
            self._midi.set_listener(lambda ev: self.post(lambda: self.handle_midi(ev)))
            self._midi.learn_control = lambda d: self.post(lambda: self._midi_learn_control(d))
            self._midi.on_debug_event = lambda line: self.post(self._midi_monitor_changed)
            self._midi.on_sources_changed = lambda names: self.post(lambda: self._midi_sources(names))
            self._midi.enabled = self.settings.bool("midiInputEnabled")
            try:
                self._midi.start()
            except Exception as exc:
                self.midi_learn_status = f"MIDI start failed: {exc}"
        else:
            self._midi.refresh()
        self.midi_source_names = list(self._midi.source_names)
        self.midi_changed.emit()

    def _midi_sources(self, names):
        self.midi_source_names = list(names)
        self.midi_changed.emit()

    def _midi_monitor_changed(self):
        if self._midi is not None and self.settings.bool("midiMonitorEnabled"):
            self.midi_monitor_lines = list(self._midi.monitor.lines())
            self.midi_changed.emit()

    def set_midi_enabled(self, on: bool):
        self.settings.set("midiInputEnabled", on)
        if self._midi is not None:
            self._midi.enabled = on
        self.midi_changed.emit()

    def _midi_target_track(self) -> Track | None:
        return next((t for t in self.project.tracks if t.armed), None) or self.selected_track or (
            self.project.tracks[0] if self.project.tracks else None)

    def _routed_note(self, note: int, track: Track) -> int:
        if track.kind.is_step_editable:
            from ..midi import drumpads
            preset = drumpads.DrumPadPreset.from_raw(self.settings.str("drumPadPreset"))
            routed, status = drumpads.routed_note(note, preset, drumpads.custom_text_from_settings(self.settings),
                                                  self.settings.int("drumPadTranspose"))
            self.drum_pad_last_hit = status
            return routed
        return self.project.snap(note)

    def handle_midi(self, ev):
        from ..midi.input import ChannelPressure, ControlChange, NoteOff, NoteOn, PitchBend, PolyPressure
        track = self._midi_target_track()
        if track is None or not self.mpe.accepts(ev.channel):
            return
        if isinstance(ev, NoteOn):
            if self.drum_pad_learn_mode and self.drum_pad_learn_voice is not None:
                self.learn_drum_pad(ev.note, self.drum_pad_learn_voice)
                self.drum_pad_learn_mode = False
            note = self._routed_note(ev.note, track)
            key = f"{track.id}:{ev.channel}:{note}"
            count = self._live_note_counts.get(key, 0) + 1
            self._live_note_counts[key] = count
            self.engine.send_note(track, note, ev.velocity, True, ev.channel)
            if count == 1 and self.midi_overdub_recording and track.kind is not InstrumentKind.audio:
                self._overdub_note_on(track, note, ev.velocity, ev.channel)
        elif isinstance(ev, NoteOff):
            note = self._routed_note(ev.note, track)
            key = f"{track.id}:{ev.channel}:{note}"
            count = max(0, self._live_note_counts.get(key, 0) - 1)
            self._live_note_counts[key] = count
            if count == 0:
                self.engine.send_note(track, note, 0.0, False, ev.channel)
                if self.midi_overdub_recording:
                    self._overdub_note_off(track, note, ev.channel)
        elif isinstance(ev, ControlChange):
            if ev.number == 74 and self.mpe.map_cc74_to_timbre:
                self.engine.send_timbre(track, ev.value, ev.channel)
                self.mpe_status = f"CC74 timbre ch {ev.channel + 1}: {ev.value:.2f}"
            self._apply_mappings("cc", ev.number, ev.value, ev.channel)
        elif isinstance(ev, PitchBend):
            self._apply_mappings("pb", None, ev.value, ev.channel)
            if self.mpe.mode.value != "Off":
                self.engine.send_pitch_bend(track, ev.value, ev.channel, self.mpe.bend_range_semitones)
                self.mpe_status = f"Pitch bend ch {ev.channel + 1}: {ev.value * self.mpe.bend_range_semitones * 100:.0f} cents"
        elif isinstance(ev, ChannelPressure) and self.mpe.pressure_enabled:
            self.engine.send_pressure(track, ev.value, None, ev.channel)
        elif isinstance(ev, PolyPressure) and self.mpe.pressure_enabled:
            self.engine.send_pressure(track, ev.value, ev.note, ev.channel)

    def _resolve_mapping_node(self, mapping):
        track = next((t for t in self.project.tracks if t.name == mapping.track_name), None) or self.selected_track
        if track is None:
            return None
        node = self.engine.live_node(track, mapping.node_id)
        return (track, node) if node is not None else None

    def _apply_mappings(self, kind: str, number, value: float, channel: int):
        from ..midi.mapping import apply_cc, apply_pitch_bend

        def resolve(m):
            r = self._resolve_mapping_node(m)
            return r[1] if r else None

        hits = apply_cc(self.midi_map, number, value, channel, resolve) if kind == "cc" else \
            apply_pitch_bend(self.midi_map, value, channel, resolve)
        if not hits:
            return
        for mapping, node, v in hits:
            r = self._resolve_mapping_node(mapping)
            if r is None:
                continue
            track = r[0]
            dev = next((d for d in track.devices if d.node_id == mapping.node_id), None)
            if dev is not None:
                dev.params[mapping.param_id] = float(v)
            if self._is_recording():
                lane = track.lane(mapping.node_id, mapping.param_id)
                lane.add_point(self.engine.current_beat, float(v))
                self.set_status(f"Wrote automation: {track.name} · {mapping.param_id}")
        self.devices_changed.emit()

    # ------------------------------------------------------------------ MIDI learn

    def begin_midi_learn(self, track: Track, node_id: str, param_id: str, param_name: str):
        self.midi_learn_status = self.midi_learn.begin(track.id, track.name, node_id, param_id, param_name)
        self.pending_midi_learn = (track.id, node_id, param_id)
        self.set_status(self.midi_learn_status)
        self.midi_changed.emit()

    def cancel_midi_learn(self):
        self.midi_learn_status = self.midi_learn.cancel()
        self.pending_midi_learn = None
        self.set_status(self.midi_learn_status)
        self.midi_changed.emit()

    def _midi_learn_control(self, descriptor):
        if self.pending_midi_learn is None:
            return
        status = self.midi_learn.complete(descriptor)
        if status:
            self.midi_learn_status = status
            self.pending_midi_learn = None
            self.midi_map.save(self.settings)
            self.set_status(status)
            self.midi_changed.emit()

    def remove_midi_mapping(self, mapping):
        self.midi_map.remove(mapping.id)
        self.midi_map.save(self.settings)
        self.midi_changed.emit()

    # ------------------------------------------------------------------ drum pads

    def learn_drum_pad(self, note: int, voice):
        from ..midi import drumpads
        text, preset, status = drumpads.learn(note, voice, drumpads.custom_text_from_settings(self.settings),
                                              self.settings.int("drumPadTranspose"))
        self.settings.update({"drumPadCustomMapText": text, "drumPadPreset": preset.value})
        self.drum_pad_last_hit = status
        self.midi_changed.emit()

    def trigger_drum_pad(self, voice):
        track = self.selected_track if self.selected_track and self.selected_track.kind.is_step_editable else \
            next((t for t in self.project.tracks if t.kind.is_step_editable), None)
        if track is None:
            self.set_status("Add a drum track to preview pads")
            return
        self.preview_note(track, voice.midi_note, 0.08)
        self.drum_pad_last_hit = f"Pad → {voice.label}"
        self.midi_changed.emit()

    # ------------------------------------------------------------------ plug-ins

    def scan_plugins(self):
        from ..plugins import scanner
        self.plugin_scan_status = "Scanning plug-in folders…"
        self.plugins_changed.emit()

        def work():
            return scanner.scan_and_cache(self.settings)

        def done(plugins):
            from ..core.model import PluginRole
            self.discovered_plugins = plugins
            inst = sum(1 for p in plugins if p.role is not PluginRole.effect)
            fx = len(plugins) - inst
            self.plugin_scan_status = f"Found {len(plugins)} plugin(s): {inst} instruments/unknown, {fx} effects"
            self.set_status(self.plugin_scan_status)
            self.plugins_changed.emit()

        self.run_background("Plug-in scan", work, done)

    def open_plugin_editor(self, track: Track, slot):
        from ..plugins import editor
        node = self.live_plugin_for_slot(track, slot)
        if node is None:
            if slot.path:
                ok, msg = editor.launch_external_host(slot.path)
                self.set_status(msg)
            else:
                self.set_status(f"{slot.name} is not loaded in the engine (VST3 hosting unavailable?)")
            return None

        def on_state(data):
            slot.state = data
            self.post(self.mark_dirty)

        def on_closed(*_):
            self.post(lambda: self._editor_sessions.pop(slot.id, None))

        session, status = editor.open_editor(node, slot=slot, on_state=on_state, on_closed=on_closed)
        if session is not None:
            self._editor_sessions[slot.id] = session
        self.set_status(status)
        return session

    # ------------------------------------------------------------------ user library

    def choose_user_library(self, folder: str):
        self.settings.set("userLibraryFolder", folder)
        self.scan_user_library()

    def scan_user_library(self):
        from ..integrations.library import UserLibraryScanner
        root = self.settings.str("userLibraryFolder")
        if not root:
            return
        if self._library_scanner is not None:
            self._library_scanner.cancel()

        def on_update(items, status, in_progress):
            def apply():
                if items is not None:
                    self.user_library_items = list(items)
                self.user_library_status = status
                self.user_library_scanning = in_progress
                self.library_changed.emit()
            self.post(apply)

        self._library_scanner = UserLibraryScanner(on_update, paths.CACHE / "UserLibraryIndex.json")
        self._library_scanner.scan(root)

    def preview_library_item(self, item):
        from ..integrations.library import AudioPreviewPlayer, MIDIPreviewScheduler, UserLibraryMediaKind
        self.stop_library_preview()
        status_cb = lambda s: self.post(lambda: self._lib_preview_status(s))  # noqa: E731
        if item.kind is UserLibraryMediaKind.midi:
            track = self.selected_track if self.selected_track and self.selected_track.kind is not InstrumentKind.audio \
                else next((t for t in self.project.tracks if t.kind is not InstrumentKind.audio), None)
            if track is None:
                return
            self._midi_preview = MIDIPreviewScheduler(
                lambda p, v: self.engine.send_note(track, p, v, True),
                lambda p: self.engine.send_note(track, p, 0.0, False), status_cb)
            self._lib_preview_status(self._midi_preview.start_file(item.path, self.project.tempo, track.name))
        else:
            self._audio_preview = AudioPreviewPlayer(status_cb)
            self._audio_preview.play(item.path)
        self.user_library_previewing = item.id

    def stop_library_preview(self):
        for p in (self._audio_preview, self._midi_preview):
            if p is not None:
                try:
                    p.stop()
                except Exception:
                    pass
        self._audio_preview = self._midi_preview = None
        self.user_library_previewing = None

    def _lib_preview_status(self, s):
        self.user_library_preview_status = s
        self.library_changed.emit()

    # ------------------------------------------------------------------ autosave / recovery

    def _maybe_autosave(self):
        if self._recovery is None or not self.dirty:
            return
        interval = max(15, self.settings.int("autosaveIntervalSeconds") or 60)
        if time.monotonic() - self._last_autosave < interval:
            return
        self._last_autosave = time.monotonic()
        from ..core.project_io import encode_project
        try:
            text = encode_project(self.project)
        except Exception:
            log.exception("autosave encode failed")
            return
        name = self.project_display_name
        path = self.current_project_path
        rec = self._recovery
        self.run_background("Autosave", lambda: rec.autosave_text(text, name, path), lambda _: None,
                            lambda e: log.warning("autosave failed: %s", e))

    def on_project_saved(self, path: Path):
        if self._recovery is not None:
            try:
                self._recovery.delete_recovery(path, self.project_display_name)
            except TypeError:
                try:
                    self._recovery.delete_recovery(path)
                except Exception:
                    pass
            except Exception:
                pass

    def find_recovery(self):
        if self._recovery is None:
            return None
        try:
            return self._recovery.find_newest_recovery()
        except Exception:
            return None

    def recover_project(self, recovery) -> bool:
        from ..core import project_io
        path = getattr(recovery, "recovery_path", None) or getattr(recovery, "path", None)
        try:
            p = project_io.load_project(path)
        except Exception as exc:
            self.set_status(f"⚠️ Recovery failed: {exc}")
            return False
        original = getattr(recovery, "original_project_path", None)
        self._install_project(p, Path(original) if original else None, f"Recovered ‘{p.name}’ from autosave")
        self.dirty = True
        return True

    # ------------------------------------------------------------------ shell helpers (Windows UI)

    def set_drum_pad_preset(self, preset_value: str):
        self.settings.set("drumPadPreset", preset_value)
        self.midi_changed.emit()

    def set_drum_pad_transpose(self, semis: int):
        self.settings.set("drumPadTranspose", max(-48, min(48, int(semis))))
        self.midi_changed.emit()

    def set_drum_pad_learn(self, on: bool, voice=None):
        self.drum_pad_learn_mode = bool(on)
        if voice is not None:
            self.drum_pad_learn_voice = voice
        self.drum_pad_last_hit = (f"Hit a pad to learn {voice.label}…" if on and voice is not None
                                  else self.drum_pad_last_hit)
        self.midi_changed.emit()

    def set_mpe_settings(self, mpe):
        self.mpe = mpe
        self.settings.update(mpe.to_settings())
        self.midi_changed.emit()

    def clear_midi_monitor(self):
        self.midi_monitor_lines = []
        try:
            if self._midi is not None and hasattr(self._midi.monitor, "clear"):
                self._midi.monitor.clear()
        except Exception:
            pass
        self.midi_changed.emit()

