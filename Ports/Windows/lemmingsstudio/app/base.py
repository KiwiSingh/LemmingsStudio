"""AppState core: signals, settings, selection, status, undo, transport, project I/O.

Port of the `@Observable final class AppState` core in App/App.swift. Observation
is done with Qt signals: UI widgets connect to the coarse-grained signals below
and re-read state. Model objects are mutated on the Qt main thread only; worker
threads post results back with `self.post(fn)`.
"""
from __future__ import annotations

import logging
import math
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, Signal, Slot

from .. import PROJECT_EXTENSION
from ..audio.engine import AudioEngine, PlaybackScope
from ..audio.stream import AudioOutput
from ..core import paths, project_io
from ..core.automation import TempoMap
from ..core.model import (AudioClip, Clip, ClipNote, InstrumentKind, Project, Track, TRACK_PALETTE, WarpMode)
from ..core.settings import Settings
from ..core.theory import ScaleLibrary
from ..dsp.warp import warp_clip

log = logging.getLogger(__name__)

COLORS = {"blue": "#3b82f6", "orange": "#f97316", "green": "#22c55e", "pink": "#ec4899", "purple": "#a855f7",
          "teal": "#14b8a6", "red": "#ef4444", "yellow": "#eab308"}


class Workspace(str, Enum):
    session = "Session"
    arrangement = "Arrangement"
    pianoRoll = "Piano Roll"
    step = "Step Sequencer"
    devices = "Devices"
    automation = "Automation"
    mixer = "Mixer"


class InspectorTab(str, Enum):
    circle = "Circle of 5ths"
    chords = "Chords"
    describe = "Sound Agent"
    ai = "AI Producer"
    plugins = "Instruments"
    midi = "MIDI"
    studio = "Studio"
    splice = "Splice"


class DetailDeck(str, Enum):
    devices = "Devices"
    clip = "Clip"
    mix = "Mix"
    automation = "Automation"


class GeneratorLaunchMode(str, Enum):
    midiClip = "MIDI Clip"
    stepSequence = "Step Sequence"
    deviceOnly = "Device Only"


class UndoContext(str, Enum):
    general = "general"
    pianoRoll = "pianoRoll"


@dataclass
class UndoableEdit:
    name: str
    undo: Callable[[], None]
    redo: Callable[[], None]
    context: UndoContext = UndoContext.general


@dataclass
class ArrangementClipboard:
    midi: Clip | None = None
    audio: AudioClip | None = None


class _Dispatcher(QObject):
    call = Signal(object)

    def __init__(self):
        super().__init__()
        self.call.connect(self._run)

    @Slot(object)
    def _run(self, fn):
        try:
            fn()
        except Exception:
            log.exception("posted callback failed")


class AppStateBase(QObject):
    # --- coarse observation signals -------------------------------------------------
    project_changed = Signal()        # structure: tracks/returns/groups/kind/name/reorder; full refresh
    content_changed = Signal()        # clips, notes, automation, step cells → repaint editors
    devices_changed = Signal()        # device chains / params
    mixer_changed = Signal()          # volume/pan/mute/solo/sends
    selection_changed = Signal()
    transport_changed = Signal()      # play/stop/record/tempo/position jumps/metronome
    status_changed = Signal(str)
    workspace_changed = Signal(str)
    deck_changed = Signal(str)
    inspector_changed = Signal(str)
    theme_changed = Signal(str)
    settings_changed = Signal()
    undo_changed = Signal()
    export_changed = Signal()         # export/stem/freeze progress
    library_changed = Signal()
    plugins_changed = Signal()
    midi_changed = Signal()           # ports, monitor, learn, mappings
    assistant_changed = Signal()      # AI producer / sound agent logs
    chat_changed = Signal()
    splice_changed = Signal()
    voice_changed = Signal()
    recording_changed = Signal()
    piano_roll_changed = Signal()     # open clip / note selection in piano roll
    request_open_plugin_editor = Signal(object, object)  # (track, slot)
    request_project_setup = Signal()

    def __init__(self, settings: Settings | None = None, engine: AudioEngine | None = None,
                 start_audio: bool = True):
        super().__init__()
        paths.ensure_dirs()
        self.settings = settings or Settings()
        s = self.settings
        self._dispatcher = _Dispatcher()
        self.engine = engine or AudioEngine(s.float("preferredSampleRate"))
        self.output = AudioOutput(self.engine)
        self.project = Project()
        self.current_project_path: Path | None = None
        self.project_document_status = "Unsaved project"
        self.dirty = False

        # Selection
        self.selected_track_id: uuid.UUID | None = None
        self.selected_track_ids: set[uuid.UUID] = set()
        self._selection_anchor: uuid.UUID | None = None
        self.selected_clip_id: uuid.UUID | None = None
        self.selected_audio_clip_id: uuid.UUID | None = None
        self.selected_audio_clip_track_id: uuid.UUID | None = None
        self.selected_arrangement_clip_keys: set[str] = set()
        self.selected_mixer_device_track_id: uuid.UUID | None = None
        self.selected_mixer_device_ids: set[uuid.UUID] = set()
        self.piano_roll_clip_id: uuid.UUID | None = None
        self.piano_roll_selected_note_ids: set[uuid.UUID] = set()
        self.selected_sequencer_layer_id: uuid.UUID | None = None

        # Shell
        try:
            self._workspace = Workspace(s.str("LemmingsStudio.ActiveWorkspace"))
        except ValueError:
            self._workspace = Workspace.session
        self._detail_deck = DetailDeck.devices
        self._inspector = InspectorTab.circle
        self.visual_theme = s.str("visualTheme")
        self.show_splash = True
        self.show_project_setup = not s.bool("hasSeenProjectSetup")
        self.project_setup_status = "Choose project audio format before recording or importing media."

        # DAW behaviour prefs
        self.metronome_enabled = s.bool("metronomeEnabled")
        self.count_in_enabled = s.bool("countInEnabled")
        self.count_in_beats = s.int("countInBeats") or 4
        self.snap_to_grid_enabled = s.bool("snapToGridEnabled")
        self.grid_subdivision_beats = s.float("gridSubdivisionBeats") or 0.25
        self.record_quantization_enabled = s.bool("recordQuantizationEnabled")
        self.record_quantization_beats = s.float("recordQuantizationBeats") or 0.25
        self.auto_warp_imported_audio = s.bool("autoWarpImportedAudio")
        try:
            self.default_warp_mode = WarpMode(s.str("defaultWarpMode"))
        except ValueError:
            self.default_warp_mode = WarpMode.beat
        self.multi_arm_enabled = s.bool("multiArmEnabled")
        self.multi_solo_enabled = s.bool("multiSoloEnabled")
        self.multi_mute_enabled = s.bool("multiMuteEnabled")
        self.launch_fullscreen = s.bool("launchFullscreenEnabled")
        self.tap_tempo_status = "Tap tempo"
        self._tap_times: list[float] = []
        self.pending_tempo_text: str | None = None
        self.waveform_gain = 2.0
        self.px_per_beat = 28.0
        self.session_scene_count = 8

        # Status strings
        self.edit_status = "Ready"
        self.record_status = "Record stopped"
        self.recorder_status = ""
        self.beta_install_status = "Ready for beta checks"

        # Undo
        self._undo: list[UndoableEdit] = []
        self._redo: list[UndoableEdit] = []
        self.focused_undo_context = UndoContext.general

        # Clipboard
        self._clipboard: ArrangementClipboard | None = None

        # Export / stems / freeze progress
        self.export_status = ""
        self.export_progress = 0.0
        self.export_active = False
        self.export_did_clip = False
        self.export_peak_dbfs = -120.0
        self._export_cancel: threading.Event | None = None

        self.engine.metronome_enabled = self.metronome_enabled
        self.engine.master_volume = s.float("masterVolume")
        self.seed_demo_project()
        self.engine.attach(self.project)
        self.apply_playback_scope_for_workspace()

        self._clock = QTimer(self)
        self._clock.setInterval(33)
        self._clock.timeout.connect(self._tick)
        self._clock.start()
        self._audio_started = False
        if start_audio:
            QTimer.singleShot(0, self.start_audio)

    # ------------------------------------------------------------------ threading

    def post(self, fn: Callable[[], None]) -> None:
        """Run `fn` on the Qt main thread (safe from any thread)."""
        self._dispatcher.call.emit(fn)

    def run_background(self, name: str, work: Callable[[], Any], on_done: Callable[[Any], None] | None = None,
                       on_error: Callable[[BaseException], None] | None = None) -> threading.Thread:
        def runner():
            try:
                result = work()
            except BaseException as exc:  # noqa: BLE001
                log.error("%s failed: %s\n%s", name, exc, traceback.format_exc())
                if on_error:
                    self.post(lambda: on_error(exc))
                else:
                    self.post(lambda: self.set_status(f"⚠️ {name} failed: {exc}"))
                return
            if on_done:
                self.post(lambda: on_done(result))

        t = threading.Thread(target=runner, name=f"Lemmings-{name}", daemon=True)
        t.start()
        return t

    # ------------------------------------------------------------------ audio lifecycle

    def start_audio(self):
        s = self.settings
        msg = self.output.start(s.str("audioOutputDevice"), s.float("preferredSampleRate"),
                                s.int("preferredBufferSize"))
        self._audio_started = self.output.is_running
        self.set_status(msg)

    def restart_audio(self):
        self.start_audio()

    def shutdown(self):
        self.output.stop()

    # ------------------------------------------------------------------ status / dirty

    def set_status(self, text: str) -> None:
        self.edit_status = text
        self.status_changed.emit(text)

    @property
    def status_message(self) -> str:
        for s in (self.recorder_status, self.edit_status, self.record_status):
            if s:
                return s
        return "Ready"

    def mark_dirty(self) -> None:
        self.dirty = True

    def notify_structure(self) -> None:
        self.mark_dirty()
        self.project_changed.emit()

    def notify_content(self) -> None:
        self.mark_dirty()
        self.content_changed.emit()

    def notify_devices(self, track: Track | None = None) -> None:
        self.mark_dirty()
        self.devices_changed.emit()

    def notify_mixer(self) -> None:
        self.mark_dirty()
        self.mixer_changed.emit()

    # ------------------------------------------------------------------ shell

    @property
    def workspace(self) -> Workspace:
        return self._workspace

    @workspace.setter
    def workspace(self, w: Workspace) -> None:
        if w is self._workspace:
            return
        self._workspace = w
        self.settings.set("LemmingsStudio.ActiveWorkspace", w.value)
        self.apply_playback_scope_for_workspace()
        self.workspace_changed.emit(w.value)

    @property
    def detail_deck(self) -> DetailDeck:
        return self._detail_deck

    @detail_deck.setter
    def detail_deck(self, d: DetailDeck) -> None:
        if d is not self._detail_deck:
            self._detail_deck = d
            self.deck_changed.emit(d.value)

    @property
    def inspector(self) -> InspectorTab:
        return self._inspector

    @inspector.setter
    def inspector(self, t: InspectorTab) -> None:
        if t is not self._inspector:
            self._inspector = t
            self.inspector_changed.emit(t.value)

    def cycle_workspace(self, reverse: bool = False) -> None:
        ws = list(Workspace)
        i = ws.index(self.workspace)
        self.workspace = ws[(i + (-1 if reverse else 1)) % len(ws)]
        self.set_status(f"View: {self.workspace.value}")

    def apply_playback_scope_for_workspace(self) -> None:
        scope = {Workspace.step: PlaybackScope.stepSequencer, Workspace.pianoRoll: PlaybackScope.pianoRoll}.get(
            self._workspace, PlaybackScope.arrangement)
        if scope is not self.engine.playback_scope:
            self.engine.playback_scope = scope
            self.engine.all_notes_off()

    def set_theme(self, name: str) -> None:
        self.visual_theme = name
        self.settings.set("visualTheme", name)
        self.theme_changed.emit(name)

    @property
    def project_display_name(self) -> str:
        name = self.project.name.strip()
        if name:
            return name
        return self.current_project_path.stem if self.current_project_path else "Untitled"

    @property
    def window_title(self) -> str:
        return f"{self.project_display_name} — LemmingsStudio"

    # ------------------------------------------------------------------ selection

    @property
    def selected_track(self) -> Track | None:
        return self.project.track(self.selected_track_id)

    @property
    def selected_tracks(self) -> list[Track]:
        return [t for t in self.project.tracks if t.id in self.selected_track_ids]

    def select_track(self, track: Track | None, extending: bool = False) -> None:
        if track is None:
            self.selected_track_id = None
            self.selected_track_ids = set()
        elif extending and self._selection_anchor is not None:
            ids = [t.id for t in self.project.tracks]
            try:
                a, b = ids.index(self._selection_anchor), ids.index(track.id)
            except ValueError:
                a = b = ids.index(track.id)
            lo, hi = min(a, b), max(a, b)
            self.selected_track_ids = set(ids[lo:hi + 1])
            self.selected_track_id = track.id
        else:
            self.selected_track_id = track.id
            self.selected_track_ids = {track.id}
            self._selection_anchor = track.id
        self.selection_changed.emit()

    def find_clip(self, clip_id: uuid.UUID | None) -> tuple[Track, Clip] | tuple[None, None]:
        if clip_id is None:
            return None, None
        for t in self.project.tracks:
            for c in t.clips:
                if c.id == clip_id:
                    return t, c
        return None, None

    def find_audio_clip(self, clip_id: uuid.UUID | None) -> tuple[Track, AudioClip] | tuple[None, None]:
        if clip_id is None:
            return None, None
        for t in self.project.tracks:
            for c in t.audio_clips:
                if c.id == clip_id:
                    return t, c
        return None, None

    @property
    def selected_clip(self) -> Clip | None:
        return self.find_clip(self.selected_clip_id)[1]

    @property
    def selected_audio_clip(self) -> AudioClip | None:
        return self.find_audio_clip(self.selected_audio_clip_id)[1]

    def select_arrangement_clip(self, track: Track, clip: Clip | AudioClip, additive: bool = False) -> None:
        key = ("audio:" if isinstance(clip, AudioClip) else "midi:") + str(clip.id)
        if additive:
            if key in self.selected_arrangement_clip_keys:
                self.selected_arrangement_clip_keys.discard(key)
            else:
                self.selected_arrangement_clip_keys.add(key)
        else:
            self.selected_arrangement_clip_keys = {key}
        self.selected_track_id = track.id
        self.selected_track_ids = {track.id}
        if isinstance(clip, AudioClip):
            self.selected_audio_clip_id = clip.id
            self.selected_audio_clip_track_id = track.id
            self.selected_clip_id = None
            self.detail_deck = DetailDeck.clip
        else:
            self.selected_clip_id = clip.id
            self.selected_audio_clip_id = None
            self.piano_roll_clip_id = clip.id
        self.selection_changed.emit()

    def is_arrangement_clip_selected(self, clip) -> bool:
        key = ("audio:" if isinstance(clip, AudioClip) else "midi:") + str(clip.id)
        return key in self.selected_arrangement_clip_keys

    def replace_arrangement_clip_selection(self, keys: set[str]) -> None:
        self.selected_arrangement_clip_keys = set(keys)
        first = sorted(keys)[0] if keys else None
        if first:
            kind, cid = first.split(":", 1)
            cid = uuid.UUID(cid)
            if kind == "audio":
                t, c = self.find_audio_clip(cid)
                self.selected_audio_clip_id = cid
                self.selected_audio_clip_track_id = t.id if t else None
                self.selected_clip_id = None
            else:
                t, c = self.find_clip(cid)
                self.selected_clip_id = cid
                self.selected_audio_clip_id = None
            if t:
                self.selected_track_id = t.id
        self.selection_changed.emit()

    def clear_arrangement_clip_selection(self) -> None:
        self.selected_arrangement_clip_keys = set()
        self.selected_clip_id = None
        self.selected_audio_clip_id = None
        self.selection_changed.emit()

    # ------------------------------------------------------------------ undo

    def register_undo(self, edit: UndoableEdit) -> None:
        self._undo.append(edit)
        self._redo.clear()
        self.mark_dirty()
        self.undo_changed.emit()

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    def focus_piano_roll_undo_context(self):
        self.focused_undo_context = UndoContext.pianoRoll

    def focus_general_undo_context(self):
        self.focused_undo_context = UndoContext.general

    def _pick(self, stack: list[UndoableEdit]) -> int | None:
        if not stack:
            return None
        if self.focused_undo_context is not UndoContext.general:
            for i in range(len(stack) - 1, -1, -1):
                if stack[i].context is self.focused_undo_context:
                    return i
            return None
        return len(stack) - 1

    def undo(self) -> None:
        i = self._pick(self._undo)
        if i is None:
            self.set_status("Nothing to undo")
            return
        edit = self._undo.pop(i)
        edit.undo()
        self._redo.append(edit)
        self.set_status(f"Undid: {edit.name}")
        self._after_undo_redo()

    def redo(self) -> None:
        i = self._pick(self._redo)
        if i is None:
            self.set_status("Nothing to redo")
            return
        edit = self._redo.pop(i)
        edit.redo()
        self._undo.append(edit)
        self.set_status(f"Redid: {edit.name}")
        self._after_undo_redo()

    def _after_undo_redo(self):
        self.engine.rebuild()
        self.mark_dirty()
        self.undo_changed.emit()
        self.project_changed.emit()
        self.content_changed.emit()
        self.devices_changed.emit()

    # ------------------------------------------------------------------ transport

    @property
    def transport_beat(self) -> float:
        return self.engine.current_beat

    @property
    def is_playing(self) -> bool:
        return self.engine.transport.is_playing

    @property
    def audible_tempo(self) -> float:
        tm = self.engine.transport.tempo_map
        if self.project.tempo_automation_enabled and tm is not None:
            return max(20.0, min(300.0, tm.bpm_at(self.engine.current_beat)))
        return self.project.tempo

    def toggle_play(self):
        t = self.engine.transport
        if t.is_playing:
            beat = self.engine.current_beat
            with self.engine.lock:
                t.stop(beat)
            self.engine.all_notes_off()
            self.record_status = "Recording paused" if self._is_recording() else f"Stopped at beat {beat:.2f}"
        else:
            if not self.output.is_running and not self._audio_started:
                self.start_audio()
            with self.engine.lock:
                t.tempo = self.project.tempo
                t.play()
            self.record_status = "Recording / overdubbing" if self._is_recording() else "Playing"
        self.transport_changed.emit()
        self.status_changed.emit(self.status_message)

    def _is_recording(self) -> bool:
        return False

    def stop_transport(self):
        beat = self.engine.current_beat
        with self.engine.lock:
            self.engine.transport.stop(beat)
        self.engine.all_notes_off()
        self.set_status(f"Stopped at beat {beat:.2f}")
        self.transport_changed.emit()

    def return_to_start(self):
        self.scrub(0.0)

    def scrub(self, beat: float):
        beat = max(0.0, min(self.project.length_beats, beat))
        self.engine.set_current_beat(beat)
        self.engine.all_notes_off()
        self.transport_changed.emit()

    def toggle_metronome(self):
        self.set_metronome(not self.metronome_enabled)

    def set_metronome(self, on: bool):
        self.metronome_enabled = on
        self.engine.metronome_enabled = on
        self.settings.set("metronomeEnabled", on)
        self.set_status("Metronome on" if on else "Metronome off")
        self.transport_changed.emit()

    def toggle_count_in(self):
        self.count_in_enabled = not self.count_in_enabled
        self.settings.set("countInEnabled", self.count_in_enabled)
        self.transport_changed.emit()

    def toggle_record_quantization(self):
        self.record_quantization_enabled = not self.record_quantization_enabled
        self.settings.set("recordQuantizationEnabled", self.record_quantization_enabled)
        self.set_status("Record quantize on" if self.record_quantization_enabled else "Record quantize off")
        self.transport_changed.emit()

    def set_project_tempo(self, tempo: float):
        tempo = max(20.0, min(300.0, float(tempo)))
        if not math.isfinite(tempo):
            return
        beat = self.engine.current_beat
        self.project.tempo = tempo
        with self.engine.lock:
            self.engine.transport.tempo = tempo
            if self.engine.transport.is_playing:
                self.engine.transport.set_beat(beat)
        self.rebuild_tempo_map()
        self.mark_dirty()
        self.transport_changed.emit()
        self.content_changed.emit()

    def note_tempo_editor_draft(self, text: str | None):
        self.pending_tempo_text = text

    def commit_pending_project_metadata_edits(self):
        if self.pending_tempo_text is not None:
            txt = self.pending_tempo_text.replace(",", ".").strip()
            self.pending_tempo_text = None
            try:
                self.set_project_tempo(float(txt))
            except ValueError:
                pass

    def tap_tempo(self):
        now = time.monotonic()
        self._tap_times = [t for t in self._tap_times if now - t < 3.0] + [now]
        if len(self._tap_times) < 2:
            self.tap_tempo_status = "Tap again"
        else:
            ivals = [b - a for a, b in zip(self._tap_times, self._tap_times[1:]) if 0.12 < b - a < 2.0]
            if ivals:
                bpm = 60.0 / (sum(ivals) / len(ivals))
                self.set_project_tempo(bpm)
                self.tap_tempo_status = f"Tap: {int(round(self.project.tempo))} BPM"
        self.set_status(self.tap_tempo_status)

    def rebuild_tempo_map(self):
        with self.engine.lock:
            self.engine.transport.tempo = self.project.tempo
            self.engine.rebuild_tempo_map()
        for t in self.project.tracks:
            for c in t.audio_clips:
                if c.warp_enabled:
                    warp_clip(c, self.project.tempo)

    def apply_project_key(self, root: int, scale):
        self.project.key_root = int(root) % 12
        self.project.scale = scale
        self.engine.rebuild()
        self.mark_dirty()
        self.transport_changed.emit()
        self.content_changed.emit()

    def set_key_snap(self, on: bool):
        self.project.key_snap_enabled = on
        self.mark_dirty()
        self.transport_changed.emit()

    # ------------------------------------------------------------------ snapping helpers

    @property
    def arrangement_snap_unit(self) -> float:
        return self.grid_subdivision_beats if self.snap_to_grid_enabled else 0.03125

    def snap_arrangement_beat(self, beat: float, rule: str = "nearest") -> float:
        u = max(1e-6, self.arrangement_snap_unit)
        x = beat / u
        if rule == "down":
            v = math.floor(x + 1e-9)
        elif rule == "up":
            v = math.ceil(x - 1e-9)
        else:
            v = round(x)
        return max(0.0, v * u)

    def snapped_beat(self, beat: float) -> float:
        return self.snap_arrangement_beat(beat, "nearest")

    def ensure_arrangement_length(self, covers_beat: float):
        bar = max(1, self.project.beats_per_bar)
        if covers_beat > self.project.length_beats - bar:
            self.project.length_bars = max(self.project.length_bars, int(math.ceil((covers_beat + bar) / bar)))

    def set_snap_enabled(self, on: bool):
        self.snap_to_grid_enabled = on
        self.settings.set("snapToGridEnabled", on)
        self.settings_changed.emit()

    def set_grid(self, beats: float):
        self.grid_subdivision_beats = beats
        self.settings.set("gridSubdivisionBeats", beats)
        self.settings_changed.emit()

    # ------------------------------------------------------------------ project lifecycle

    def make_track(self, name: str, kind: InstrumentKind, color: str | None = None) -> Track:
        return Track(name, kind, color or TRACK_PALETTE[len(self.project.tracks) % len(TRACK_PALETTE)])

    def seed_demo_project(self):
        p = Project()
        lead = Track("Instrument 1", InstrumentKind.analog, COLORS["blue"])
        drums = Track("Drum Machine", InstrumentKind.drums, COLORS["purple"])
        seq = Track("Sequencer 1", InstrumentKind.sequencer, COLORS["orange"])
        seq.use_step_sequencer = True
        audio = Track("Audio 1", InstrumentKind.audio, COLORS["green"])
        p.tracks = [lead, drums, seq, audio]
        p.key_root = 0
        p.scale = ScaleLibrary.major
        self.project = p
        self.selected_track_id = lead.id
        self.selected_track_ids = {lead.id}

    def _install_project(self, project: Project, path: Path | None, status: str):
        self.engine.all_notes_off()
        with self.engine.lock:
            self.engine.transport.stop(0.0)
        self.project = project
        self.current_project_path = path
        self.selected_track_id = project.tracks[0].id if project.tracks else None
        self.selected_track_ids = {self.selected_track_id} if self.selected_track_id else set()
        self.selected_clip_id = None
        self.selected_audio_clip_id = None
        self.selected_arrangement_clip_keys = set()
        self.piano_roll_clip_id = None
        self._undo.clear()
        self._redo.clear()
        for t in project.tracks:
            for c in t.audio_clips:
                if c.warp_enabled:
                    warp_clip(c, project.tempo)
        self.engine.attach(project)
        self.rebuild_tempo_map()
        self.project_document_status = status
        self.dirty = False
        self.undo_changed.emit()
        self.project_changed.emit()
        self.content_changed.emit()
        self.devices_changed.emit()
        self.mixer_changed.emit()
        self.selection_changed.emit()
        self.transport_changed.emit()
        self.set_status(status)

    def new_project(self):
        p = Project()
        p.name = "Untitled"
        p.tempo = 124.0
        p.length_bars = 32
        p.tracks = [Track("Drum Machine", InstrumentKind.drums, COLORS["orange"]),
                    Track("Sub Bass", InstrumentKind.analog, COLORS["blue"])]
        self._install_project(p, None, "New unsaved project")
        self.show_project_setup = True
        self.request_project_setup.emit()

    def load_project(self, path: str | Path):
        path = Path(path)
        try:
            p = project_io.load_project(path)
        except Exception as exc:
            self.set_status(f"⚠️ Open failed: {exc}")
            return False
        if not p.name.strip() or p.name == "Untitled":
            p.name = path.stem
        self._install_project(p, path, f"Loaded → {path.name}")
        self._remember_recent(path)
        return True

    def save_project(self, path: str | Path | None = None) -> bool:
        self.commit_pending_project_metadata_edits()
        target = Path(path) if path else self.current_project_path
        if target is None:
            return False
        if target.suffix.lower() != PROJECT_EXTENSION:
            target = target.with_suffix(PROJECT_EXTENSION)
        self.project.name = target.stem
        try:
            self.engine.snapshot_plugin_states()
            project_io.save_project(self.project, target)
        except Exception as exc:
            self.set_status(f"⚠️ Save failed: {exc}")
            return False
        self.current_project_path = target
        self.dirty = False
        self.project_document_status = f"Saved → {target.name}"
        self._remember_recent(target)
        self.on_project_saved(target)
        self.set_status(self.project_document_status)
        self.project_changed.emit()
        return True

    def on_project_saved(self, path: Path):
        """Hook (recovery cleanup etc.)."""

    def _remember_recent(self, path: Path):
        rec = [p for p in self.settings.get("recentProjects") or [] if p != str(path)]
        rec.insert(0, str(path))
        self.settings.set("recentProjects", rec[:10])

    def confirm_project_setup(self, sample_rate: float, bit_depth, channel_format, swing: float = 0.0,
                              custom_channels: int = 16):
        p = self.project
        p.sample_rate = float(sample_rate)
        p.bit_depth = bit_depth
        p.channel_format = channel_format
        p.swing_amount = swing
        p.custom_channel_count = custom_channels
        self.settings.update({"preferredSampleRate": float(sample_rate), "hasSeenProjectSetup": True})
        self.show_project_setup = False
        if abs(self.engine.sample_rate - sample_rate) > 1:
            self.restart_audio()
        self.project_setup_status = (f"Project format: {sample_rate / 1000:g} kHz · {bit_depth.value} · "
                                     f"{channel_format.value}")
        self.set_status(self.project_setup_status)

    # ------------------------------------------------------------------ preferences (Settings dialog)

    _PREF_ATTRS = {
        "metronomeEnabled": "metronome_enabled", "countInEnabled": "count_in_enabled",
        "countInBeats": "count_in_beats", "snapToGridEnabled": "snap_to_grid_enabled",
        "gridSubdivisionBeats": "grid_subdivision_beats", "recordQuantizationEnabled": "record_quantization_enabled",
        "recordQuantizationBeats": "record_quantization_beats", "autoWarpImportedAudio": "auto_warp_imported_audio",
        "multiArmEnabled": "multi_arm_enabled", "multiSoloEnabled": "multi_solo_enabled",
        "multiMuteEnabled": "multi_mute_enabled", "launchFullscreenEnabled": "launch_fullscreen",
    }

    def apply_preferences(self, values: dict[str, Any]) -> None:
        """Persist Settings-dialog values and apply them live to the matching attributes."""
        self.settings.update(values)
        for key, value in values.items():
            attr = self._PREF_ATTRS.get(key)
            if attr is not None:
                setattr(self, attr, value)
            elif key == "defaultWarpMode":
                try:
                    self.default_warp_mode = WarpMode(value)
                except ValueError:
                    pass
            elif key == "masterVolume":
                self.engine.master_volume = float(value)
        if "metronomeEnabled" in values:
            self.engine.metronome_enabled = bool(values["metronomeEnabled"])
        self.settings_changed.emit()
        self.transport_changed.emit()

    # ------------------------------------------------------------------ periodic UI clock

    def _tick(self):
        self.on_tick()

    def on_tick(self):
        """Called ~30x/s on the UI thread (recording polling, playhead, autosave)."""
