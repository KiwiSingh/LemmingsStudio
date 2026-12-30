"""Track, mixer, group, generator and step-sequencer actions (AppState port)."""
from __future__ import annotations

import math
import uuid
from pathlib import Path

from ..audio import export as X
from ..core.devices import DeviceKind
from ..core.model import (AudioInputMonitorMode, Clip, ClipNote, DeviceModel, DrumGenre, InstrumentKind, PluginRole,
                          ReturnBus, SendSlot, SequencerLayer, SequencerLayerSource, StepPattern, Track, TrackGroup,
                          TrackOutputMode)
from ..dsp.instruments import BHANGRA_GROOVES, IndianStroke, bhangra_layers, groove, kit_layers
from .base import COLORS, DetailDeck, GeneratorLaunchMode, UndoableEdit, Workspace

GENERATED_TOKENS = ("generated", "groove", "step", "printed", "bhangra", "chaal", "dhamaal", "kaharva", "guaracha",
                    "2c", "bailaton", "dembow")
LATIN = (DrumGenre.reggaeton332, DrumGenre.moombah, DrumGenre.moombahton, DrumGenre.dembow)


def kind_for_genre(genre: DrumGenre) -> InstrumentKind:
    if genre is DrumGenre.guaracha:
        return InstrumentKind.guaracha2C
    if genre in LATIN:
        return InstrumentKind.bailaton
    if genre is DrumGenre.dubstep:
        return InstrumentKind.dubstepWrangler
    return InstrumentKind.drums


def builtin_instrument_kind(dk: DeviceKind) -> InstrumentKind | None:
    K = DeviceKind
    if dk in (K.analog, K.drift, K.operatorSynth, K.poli, K.wavetable, K.meld, K.emit, K.vectorFM, K.vectorGrain,
              K.treeTone, K.collision, K.tension, K.electric):
        return InstrumentKind.analog
    if dk in (K.bass, K.lemmingBass):
        return InstrumentKind.lemmingBass
    return {K.oscillatron: InstrumentKind.oscillatron, K.bhangraArchitect: InstrumentKind.bhangraArchitect,
            K.guaracha2C: InstrumentKind.guaracha2C, K.bailaton: InstrumentKind.bailaton,
            K.dubstepWrangler: InstrumentKind.dubstepWrangler}.get(dk) or (
        InstrumentKind.drums if dk in (K.drumRack, K.impulse, K.dsClap, K.dsClang, K.dsCymbal, K.dsHH, K.dsKick,
                                       K.dsSnare, K.dsTone) else None)


def load_drum_groove(pattern: StepPattern, g) -> None:
    pattern.clear_all()
    for voice, row in g:
        for i, on in enumerate(row):
            if on == 1 and i < pattern.step_count:
                pattern.set_hit(i, voice.midi_note, True)


def load_bhangra_groove(pattern: StepPattern, gr) -> None:
    pattern.clear_all()
    strokes = list(IndianStroke)
    for i, stroke in enumerate(gr.steps):
        if stroke is not None and i < pattern.step_count:
            pattern.set_hit(i, 60 + strokes.index(stroke), True)


def clone_track_deep(track: Track, name: str) -> Track:
    copy = Track(name, track.kind, track.color)
    copy.use_step_sequencer = track.use_step_sequencer
    copy.step_pattern = StepPattern(track.step_pattern.step_count, track.step_pattern.steps_per_beat)
    for i, s in enumerate(track.step_pattern.steps):
        for n in s.active_notes:
            copy.step_pattern.set_hit(i, n, True, s.velocity)
    copy.sequencer_layers = [l.copy() for l in track.sequencer_layers]
    copy.drum_genre = track.drum_genre
    copy.volume, copy.pan, copy.mute = track.volume, track.pan, track.mute
    copy.input_monitor = track.input_monitor
    copy.audio_input_monitor_mode = track.audio_input_monitor_mode
    copy.audio_input_device_uid = track.audio_input_device_uid
    copy.audio_input_device_name = track.audio_input_device_name
    copy.audio_input_channel_index = track.audio_input_channel_index
    copy.loop_drag_enabled = track.loop_drag_enabled
    copy.plugin_target_id = track.plugin_target_id
    copy.external_plugin_slots = list(track.external_plugin_slots)
    copy.devices = [d.copy() for d in track.devices]
    copy.audio_clips = [c.copy() for c in track.audio_clips]
    copy.clips = [c.copy() for c in track.clips]
    copy.sends = [SendSlot(s.return_bus_id, s.amount, s.pre_fader) for s in track.sends]
    copy.stereo_width, copy.pan_mode, copy.output_mode = track.stereo_width, track.pan_mode, track.output_mode
    return copy


class TrackActions:
    # ------------------------------------------------------------------ add / remove / rename

    def add_track(self, kind: InstrumentKind, name: str | None = None, select: bool = True) -> Track:
        t = self.make_track(name or kind.value, kind)
        if kind is InstrumentKind.oscillatron:
            t.devices.append(DeviceModel(DeviceKind.oscillatron))
        elif kind is InstrumentKind.lemmingBass:
            t.devices.append(DeviceModel(DeviceKind.lemmingBass))
        self.project.tracks.append(t)
        self.engine.rebuild()
        if select:
            self.select_track(t)
        self.notify_structure()
        return t

    def rename_track(self, track: Track, name: str):
        name = name.strip()
        if not name:
            return
        old = track.name
        track.name = name
        self.set_status(f"Renamed ‘{old}’ → ‘{name}’")
        self.engine.rebuild()
        self.notify_structure()

    def duplicate_track(self, track: Track):
        if track not in self.project.tracks:
            return
        i = self.project.tracks.index(track)
        copy = clone_track_deep(track, f"{track.name} Copy")
        self.project.tracks.insert(i + 1, copy)
        self.select_track(copy)
        self.set_status(f"Duplicated track ‘{track.name}’")
        self.engine.rebuild()
        self.notify_structure()

    def duplicate_selected_track(self):
        t = self.selected_track
        if t:
            self.duplicate_track(t)

    def delete_track(self, track: Track, record_undo: bool = True):
        if track not in self.project.tracks or len(self.project.tracks) <= 1:
            return
        index = self.project.tracks.index(track)
        self.project.tracks.remove(track)
        if self.selected_track_id == track.id:
            nxt = self.project.tracks[min(index, len(self.project.tracks) - 1)]
            self.select_track(nxt)
        self.set_status(f"Deleted track ‘{track.name}’")
        if record_undo:
            def undo():
                self.project.tracks.insert(min(index, len(self.project.tracks)), track)
                self.select_track(track)

            self.register_undo(UndoableEdit("Delete Track", undo, lambda: self.delete_track(track, False)))
        self.engine.rebuild()
        self.notify_structure()

    def delete_selected_tracks(self):
        targets = self.selected_tracks
        if not targets or len(self.project.tracks) <= len(targets):
            return
        ids = {t.id for t in targets}
        self.project.tracks = [t for t in self.project.tracks if t.id not in ids]
        for g in self.project.groups:
            g.track_ids = [i for i in g.track_ids if i not in ids]
        self.project.groups = [g for g in self.project.groups if g.track_ids]
        self.select_track(self.project.tracks[0])
        self.set_status(f"Deleted {len(targets)} tracks")
        self.engine.rebuild()
        self.notify_structure()

    def move_track(self, track_id: uuid.UUID, before_id: uuid.UUID | None):
        tracks = self.project.tracks
        src = next((t for t in tracks if t.id == track_id), None)
        if src is None or track_id == before_id:
            return
        old = list(tracks)
        tracks.remove(src)
        idx = next((i for i, t in enumerate(tracks) if t.id == before_id), len(tracks))
        tracks.insert(idx, src)
        new = list(tracks)

        def apply(order):
            self.project.tracks[:] = order
            self.engine.rebuild()

        self.register_undo(UndoableEdit("Move Track", lambda: apply(old), lambda: apply(new)))
        self.set_status(f"Moved track ‘{src.name}’")
        self.engine.rebuild()
        self.notify_structure()

    # ------------------------------------------------------------------ mute / solo / arm / monitor

    def _flag_snapshot(self, attr):
        return {t.id: getattr(t, attr) for t in self.project.tracks}

    def _apply_flag_snapshot(self, attr, snap):
        for t in self.project.tracks:
            if t.id in snap:
                setattr(t, attr, snap[t.id])
        self.notify_mixer()

    def _toggle_flag(self, track: Track, attr: str, multi: bool, on_name: str, off_name: str):
        before = self._flag_snapshot(attr)
        if not multi:
            for t in self.project.tracks:
                if t is not track:
                    setattr(t, attr, False)
        setattr(track, attr, not getattr(track, attr))
        after = self._flag_snapshot(attr)
        if before != after:
            self.register_undo(UndoableEdit(on_name if getattr(track, attr) else off_name,
                                            lambda: self._apply_flag_snapshot(attr, before),
                                            lambda: self._apply_flag_snapshot(attr, after)))
        self.notify_mixer()

    def toggle_solo(self, track: Track):
        self._toggle_flag(track, "solo", self.multi_solo_enabled, "Solo Track", "Unsolo Track")

    def toggle_mute(self, track: Track):
        self._toggle_flag(track, "mute", self.multi_mute_enabled, "Mute Track", "Unmute Track")

    def toggle_track_arm(self, track: Track, exclusive: bool | None = None):
        exclusive = (not self.multi_arm_enabled) if exclusive is None else exclusive
        if exclusive:
            for t in self.project.tracks:
                if t is not track:
                    t.armed = False
        track.armed = not track.armed
        self.selected_track_id = track.id
        self.set_status(f"Armed ‘{track.name}’ for recording" if track.armed else f"Disarmed ‘{track.name}’")
        self.notify_mixer()

    def set_audio_input_monitor_mode(self, track: Track, mode: AudioInputMonitorMode):
        track.audio_input_monitor_mode = mode
        track.input_monitor = mode is not AudioInputMonitorMode.off
        txt = {AudioInputMonitorMode.monitorIn: "hardware/direct monitoring; software loopback disabled to avoid echo",
               AudioInputMonitorMode.auto: "input is record-ready; loopback muted while recording",
               AudioInputMonitorMode.off: "monitoring off"}[mode]
        self.set_status(f"{track.name}: {mode.value} — {txt}")
        self.notify_mixer()

    def cycle_monitor_mode(self, track: Track):
        order = [AudioInputMonitorMode.off, AudioInputMonitorMode.auto, AudioInputMonitorMode.monitorIn]
        self.set_audio_input_monitor_mode(track, order[(order.index(track.audio_input_monitor_mode) + 1) % 3])

    # --- editor helpers (arrangement header / step sequencer / compact mixer) ---

    def set_audio_input_device(self, track: Track, uid: str | None):
        dev = self.recorder.device(uid)
        track.audio_input_device_uid = dev.uid
        track.audio_input_device_name = dev.name
        if track.audio_input_channel_index >= max(1, dev.input_channels):
            track.audio_input_channel_index = 0
        self.set_status(f"{track.name}: input → {dev.name}")
        self.notify_mixer()

    def set_audio_input_channel(self, track: Track, index: int):
        track.audio_input_channel_index = max(0, int(index))
        self.set_status(f"{track.name}: input channel {track.audio_input_channel_index + 1}")
        self.notify_mixer()

    def refresh_audio_input_devices(self):
        """Re-enumerate capture devices off the UI thread (PortAudio queries can stall)."""
        def done(_):
            self.set_status(f"Found {len(self.recorder.input_devices)} audio input(s)")
            self.recording_changed.emit()
        self.run_background("Refresh inputs", self.recorder.refresh_input_devices, done)

    def set_track_loop_drag(self, track: Track, on: bool):
        track.loop_drag_enabled = bool(on)
        self.set_status("Right-edge drag loops clips" if on else "Right-edge drag trims/pads clips")
        self.notify_content()

    def set_use_step_sequencer(self, track: Track, on: bool):
        track.use_step_sequencer = bool(on)
        self.engine.reset_step_sequencer_state(track)
        self.engine.rebuild()
        self.notify_content()

    def set_group_volume(self, group: TrackGroup, v: float):
        group.volume = max(0.0, min(1.5, float(v)))
        self.engine.rebuild()
        self.notify_mixer()

    def toggle_group_mute(self, group: TrackGroup):
        group.mute = not group.mute
        self.engine.rebuild()
        self.notify_mixer()

    def toggle_group_solo(self, group: TrackGroup):
        group.solo = not group.solo
        self.engine.rebuild()
        self.notify_mixer()

    def set_bus_volume(self, bus: ReturnBus, v: float):
        bus.volume = max(0.0, min(1.5, float(v)))
        self.notify_mixer()

    def set_bus_pan(self, bus: ReturnBus, v: float):
        bus.pan = max(-1.0, min(1.0, float(v)))
        self.notify_mixer()

    def toggle_bus_mute(self, bus: ReturnBus):
        bus.mute = not bus.mute
        self.engine.rebuild()
        self.notify_mixer()

    def set_volume(self, track: Track, v: float):
        track.volume = max(0.0, min(1.5, float(v)))
        self.notify_mixer()

    def set_pan(self, track: Track, v: float):
        track.pan = max(-1.0, min(1.0, float(v)))
        self.notify_mixer()

    def set_send(self, track: Track, bus: ReturnBus, amount: float):
        for s in track.sends:
            if s.return_bus_id == bus.id:
                s.amount = max(0.0, min(1.0, amount))
                break
        else:
            track.sends.append(SendSlot(bus.id, max(0.0, min(1.0, amount))))
        self.notify_mixer()

    def send_amount(self, track: Track, bus: ReturnBus) -> float:
        for s in track.sends:
            if s.return_bus_id == bus.id:
                return s.amount
        return 0.0

    def set_track_sends_only(self, track: Track, sends_only: bool):
        track.output_mode = TrackOutputMode.sendsOnly if sends_only else TrackOutputMode.master
        self.set_status(f"Set ‘{track.name}’ to Sends Only" if sends_only else f"Set ‘{track.name}’ to Master output")
        self.notify_mixer()

    def set_master_volume(self, v: float):
        self.engine.master_volume = max(0.0, min(1.0, v))
        self.settings.set("masterVolume", self.engine.master_volume, persist=False)
        self.mixer_changed.emit()

    # ------------------------------------------------------------------ returns / groups

    def add_return_bus(self, name: str = "Return"):
        self.project.return_buses.append(ReturnBus(f"{name} {len(self.project.return_buses) + 1}"))
        self.engine.rebuild()
        self.notify_structure()

    def group_selected_tracks(self):
        tracks = self.selected_tracks or ([self.selected_track] if self.selected_track else [])
        if not tracks:
            return
        g = TrackGroup(f"Group {len(self.project.groups) + 1}", [t.id for t in tracks])
        self.project.groups.append(g)
        for t in tracks:
            t.group_id = g.id
        self.selected_track_ids = {t.id for t in tracks}
        self.set_status(f"Grouped {len(tracks)} track" + ("" if len(tracks) == 1 else "s"))
        self.engine.rebuild()
        self.notify_structure()

    def ungroup_selected_tracks(self):
        tracks = self.selected_tracks or ([self.selected_track] if self.selected_track else [])
        affected = {t.group_id for t in tracks if t.group_id}
        for t in tracks:
            t.group_id = None
        ids = {t.id for t in self.project.tracks}
        self.project.groups = [g for g in self.project.groups
                               if g.id not in affected and any(i in ids for i in g.track_ids)]
        self.set_status("Ungrouped selected tracks")
        self.engine.rebuild()
        self.notify_structure()

    def ungroup(self, group: TrackGroup):
        for t in self.project.tracks:
            if t.group_id == group.id:
                t.group_id = None
        if group in self.project.groups:
            self.project.groups.remove(group)
        self.engine.rebuild()
        self.notify_structure()

    # ------------------------------------------------------------------ freeze / bounce

    def toggle_freeze(self, track: Track):
        if track.frozen:
            track.frozen = False
            track.bounced = None
            self.engine.rebuild()
            self.set_status(f"Unfroze {track.name}")
            self.notify_structure()
            return
        self.set_status(f"Freezing {track.name}…")
        self.export_active = True
        self.export_changed.emit()

        def work():
            return X.bounce_track(self.project, track, self.engine.sample_rate, live=self.engine,
                                  progress=lambda p: self.post(lambda: self._set_export_progress(p)))

        def done(clip):
            track.bounced = clip
            track.frozen = True
            self.export_active = False
            self.engine.rebuild()
            self.set_status(f"Froze {track.name} (CPU freed)")
            self.export_changed.emit()
            self.notify_structure()

        def err(exc):
            self.export_active = False
            self.export_changed.emit()
            self.set_status(f"⚠️ Freeze failed: {exc}")

        self.run_background("Freeze", work, done, err)

    def bounce_track_in_place(self, track: Track):
        self.set_status(f"Bouncing {track.name}…")

        def work():
            return X.bounce_track(self.project, track, self.engine.sample_rate, live=self.engine)

        def done(clip):
            track.bounced = clip
            track.frozen = True
            audio = self.make_track(f"{track.name} Bounce", InstrumentKind.audio, track.color)
            c = clip.copy()
            c.display_name = f"{track.name} Bounce"
            audio.audio_clips.append(c)
            audio.volume, audio.pan = track.volume, track.pan
            self.project.tracks.append(audio)
            self.engine.rebuild()
            self.select_track(audio)
            self.set_status(f"Bounced {track.name} → new audio track")
            self.notify_structure()

        self.run_background("Bounce", work, done)

    def _set_export_progress(self, p: float):
        self.export_progress = p
        self.export_changed.emit()

    # ------------------------------------------------------------------ generators

    def create_oscillatron_track(self) -> Track:
        t = self.add_track(InstrumentKind.oscillatron)
        self.ensure_builtin_instrument_device(DeviceKind.oscillatron, t)
        return t

    def create_lemmingbass_track(self) -> Track:
        t = self.add_track(InstrumentKind.lemmingBass)
        self.ensure_builtin_instrument_device(DeviceKind.lemmingBass, t)
        return t

    def create_dubstep_wrangler_track(self) -> Track:
        t = self.add_track(InstrumentKind.dubstepWrangler)
        t.name = "Dubstep Wrangler"
        self._prepare_step_track_for_kit(t)
        t.kind = InstrumentKind.dubstepWrangler
        t.drum_genre = DrumGenre.dubstep
        t.use_step_sequencer = True
        t.sequencer_layers = kit_layers(DrumGenre.dubstep)
        load_drum_groove(t.step_pattern, groove(DrumGenre.dubstep))
        t.devices.append(DeviceModel(DeviceKind.arpeggiator))
        t.sync_layer_cells_from_pattern()
        self.workspace = Workspace.step
        self.detail_deck = DetailDeck.clip
        self.engine.rebuild()
        self.set_status("Dubstep Wrangler ready — half-time drums, wobble sub, and Pattern Arp loaded")
        self.notify_structure()
        return t

    def create_bailaton_track(self, genre: DrumGenre = DrumGenre.dembow) -> Track:
        t = self.add_track(InstrumentKind.bailaton)
        t.name = "Bailaton"
        t.drum_genre = genre
        t.use_step_sequencer = True
        t.sequencer_layers = kit_layers(genre)
        load_drum_groove(t.step_pattern, groove(genre))
        t.sync_layer_cells_from_pattern()
        self.log_assistant("agent: Bailaton ready — ask for dembow, moombah, moombahton, or 3-3-2 reggaeton grooves")
        self.workspace = Workspace.step
        self.detail_deck = DetailDeck.clip
        self.engine.rebuild()
        self.notify_structure()
        return t

    def create_sequencer_track(self, name: str = "Sequencer") -> Track:
        t = self.add_track(InstrumentKind.sequencer)
        t.name = name
        t.kind = InstrumentKind.sequencer
        t.drum_genre = DrumGenre.techHouse
        t.plugin_target_id = None
        t.external_plugin_slots = [s for s in t.external_plugin_slots if s.role is not PluginRole.instrument]
        t.devices = [d for d in t.devices if d.kind is not DeviceKind.arpeggiator]
        t.use_step_sequencer = True
        t.step_pattern.clear_all()
        self._clear_step_sequencer_clips(t)
        t.sequencer_layers = kit_layers(DrumGenre.techHouse)
        load_drum_groove(t.step_pattern, groove(DrumGenre.techHouse))
        t.sync_layer_cells_from_pattern()
        self.engine.reset_step_sequencer_state(t)
        self.workspace = Workspace.step
        self.detail_deck = DetailDeck.clip
        self.set_status("Created multi-layer Sequencer track")
        self.engine.rebuild()
        self.notify_structure()
        return t

    def create_bhangra_architect_track(self) -> Track:
        t = self.add_track(InstrumentKind.bhangraArchitect)
        t.name = "Bhangra Architect"
        t.use_step_sequencer = True
        t.sequencer_layers = bhangra_layers()
        load_bhangra_groove(t.step_pattern, BHANGRA_GROOVES[0])
        self._add_bhangra_hooks(t)
        t.sync_layer_cells_from_pattern()
        self.log_assistant("agent: Bhangra Architect ready — ask for chaal, dholki, tumbi, or modern Punjabi grooves")
        self.engine.rebuild()
        self.notify_structure()
        return t

    def create_2c_track(self) -> Track:
        t = self.add_track(InstrumentKind.guaracha2C)
        t.name = "2C"
        t.use_step_sequencer = True
        t.drum_genre = DrumGenre.guaracha
        t.sequencer_layers = kit_layers(DrumGenre.guaracha)
        load_drum_groove(t.step_pattern, groove(DrumGenre.guaracha))
        t.sync_layer_cells_from_pattern()
        self.log_assistant("agent: 2C ready — ask for guaracha bounce, offbeat bass, zap fills, or club edits")
        self.engine.rebuild()
        self.notify_structure()
        return t

    def _add_bhangra_hooks(self, t: Track):
        for s in (3, 7, 11, 15):
            if s < t.step_pattern.step_count:
                t.step_pattern.set_hit(s, 84, True, 0.72)
        for s in (6, 14):
            if s < t.step_pattern.step_count:
                t.step_pattern.set_hit(s, 86, True, 0.50)

    def launch_generator_device(self, kind: InstrumentKind, mode: GeneratorLaunchMode):
        IK = InstrumentKind
        creators = {IK.bhangraArchitect: self.create_bhangra_architect_track, IK.guaracha2C: self.create_2c_track,
                    IK.bailaton: self.create_bailaton_track, IK.dubstepWrangler: self.create_dubstep_wrangler_track,
                    IK.lemmingBass: self.create_lemmingbass_track, IK.oscillatron: self.create_oscillatron_track}
        if kind in creators:
            target = creators[kind]()
        elif kind in (IK.drums, IK.sequencer):
            target = self.create_sequencer_track("Sequencer" if kind is IK.sequencer else "Drum Machine")
        else:
            target = self.add_track(kind)
        if mode is GeneratorLaunchMode.midiClip:
            if target.kind in (IK.bhangraArchitect, IK.bhangraDhol, IK.indianPercussion):
                load_bhangra_groove(target.step_pattern, BHANGRA_GROOVES[0])
                self._add_bhangra_hooks(target)
                target.sync_layer_cells_from_pattern()
                self.create_arrangement_clip_from_step_pattern(target, "Bhangra Architect Clip")
            elif target.kind is IK.guaracha2C:
                load_drum_groove(target.step_pattern, groove(DrumGenre.guaracha))
                target.sync_layer_cells_from_pattern()
                self.create_arrangement_clip_from_step_pattern(target, "2C Guaracha Clip")
            elif target.kind is IK.dubstepWrangler:
                load_drum_groove(target.step_pattern, groove(DrumGenre.dubstep))
                target.sync_layer_cells_from_pattern()
                self.create_arrangement_clip_from_step_pattern(target, "Dubstep Wrangler Clip")
            elif target.kind is IK.bailaton:
                load_drum_groove(target.step_pattern, groove(target.drum_genre))
                target.sync_layer_cells_from_pattern()
                self.create_arrangement_clip_from_step_pattern(target, "Bailaton Groove Clip")
            elif target.kind.is_step_editable:
                load_drum_groove(target.step_pattern, groove(target.drum_genre))
                target.sync_layer_cells_from_pattern()
                self.create_arrangement_clip_from_step_pattern(target, "Generated Groove")
            else:
                self.create_midi_clip(target, self.engine.current_beat, float(self.project.beats_per_bar * 4),
                                      open_piano_roll=True)
        elif mode is GeneratorLaunchMode.stepSequence:
            target.use_step_sequencer = True
            if target.kind in (IK.bhangraArchitect, IK.bhangraDhol, IK.indianPercussion):
                target.sequencer_layers = bhangra_layers()
                load_bhangra_groove(target.step_pattern, BHANGRA_GROOVES[0])
                self._add_bhangra_hooks(target)
            elif target.kind is IK.guaracha2C:
                target.sequencer_layers = kit_layers(DrumGenre.guaracha)
                load_drum_groove(target.step_pattern, groove(DrumGenre.guaracha))
            elif target.kind is IK.dubstepWrangler:
                target.sequencer_layers = kit_layers(DrumGenre.dubstep)
                load_drum_groove(target.step_pattern, groove(DrumGenre.dubstep))
            elif target.kind is IK.bailaton:
                target.sequencer_layers = kit_layers(target.drum_genre)
                load_drum_groove(target.step_pattern, groove(target.drum_genre))
            target.sync_layer_cells_from_pattern()
            self.workspace = Workspace.step
            self.detail_deck = DetailDeck.clip
        else:
            target.use_step_sequencer = target.kind.is_step_editable
            self.detail_deck = DetailDeck.devices
        self.select_track(target)
        self.set_status(f"Loaded {target.name} as {mode.value}")
        self.engine.rebuild()
        self.notify_structure()
        self.refresh_discord_presence()

    def quick_bhangra_architect_in_arrangement(self):
        t = self.create_bhangra_architect_track()
        load_bhangra_groove(t.step_pattern, BHANGRA_GROOVES[0])
        self._add_bhangra_hooks(t)
        t.sync_layer_cells_from_pattern()
        self.set_project_tempo(BHANGRA_GROOVES[0].bpm)
        self.create_arrangement_clip_from_step_pattern(t, "Bhangra Chaal")
        self.log_assistant("agent: Bhangra Architect generated an editable arrangement chaal clip")

    def quick_2c_in_arrangement(self):
        t = self.create_2c_track()
        load_drum_groove(t.step_pattern, groove(DrumGenre.guaracha))
        self.set_project_tempo(128)
        self.create_arrangement_clip_from_step_pattern(t, "2C Guaracha Groove")
        self.log_assistant("agent: 2C generated an editable guaracha arrangement clip")

    def quick_bailaton_in_arrangement(self, genre: DrumGenre = DrumGenre.dembow):
        t = self.create_bailaton_track(genre)
        self.set_project_tempo(108 if genre in (DrumGenre.moombah, DrumGenre.moombahton) else 96)
        self.create_arrangement_clip_from_step_pattern(t, f"Bailaton {genre.value} Groove")
        self.log_assistant(f"agent: Bailaton generated an editable {genre.value} arrangement clip")

    def quick_drum_kit_in_arrangement(self, genre: DrumGenre = DrumGenre.techHouse):
        t = self.add_track(kind_for_genre(genre))
        t.name = f"{genre.value} Kit"
        self.apply_drum_kit(genre, t, load_groove=True)
        self.create_arrangement_clip_from_step_pattern(t, f"{genre.value} Groove")

    # ------------------------------------------------------------------ step sequencer

    def _is_generated_clip(self, clip: Clip) -> bool:
        low = clip.name.lower()
        return any(tok in low for tok in GENERATED_TOKENS)

    def _clear_step_sequencer_clips(self, t: Track):
        t.clips = [c for c in t.clips if not self._is_generated_clip(c)]

    def _prepare_step_track_for_kit(self, t: Track):
        self.engine.all_notes_off()
        self.engine.reset_step_sequencer_state(t)
        t.plugin_target_id = None
        t.external_plugin_slots = [s for s in t.external_plugin_slots if s.role is not PluginRole.instrument]
        t.step_pattern.clear_all()
        self._clear_step_sequencer_clips(t)
        if self.selected_clip_id and not any(c.id == self.selected_clip_id for c in t.clips):
            self.selected_clip_id = None

    def _rewrite_clip_from_pattern(self, clip: Clip, pattern: StepPattern, name: str):
        step_len = 1.0 / pattern.steps_per_beat
        length = pattern.step_count * step_len
        clip.length_beats = max(length, step_len)
        clip.name = name
        clip.notes = [ClipNote(n, i * step_len, max(0.08, step_len * 0.92), s.velocity)
                      for i, s in enumerate(pattern.steps) for n in s.active_notes]
        self.project.length_bars = max(self.project.length_bars,
                                       int(math.ceil(clip.end_beat / self.project.beats_per_bar)))

    def _refresh_generated_clips(self, t: Track, name: str):
        any_ = False
        for c in t.clips:
            if self._is_generated_clip(c):
                self._rewrite_clip_from_pattern(c, t.step_pattern, name)
                any_ = True
        if not any_ and self.selected_clip_id:
            c = next((c for c in t.clips if c.id == self.selected_clip_id), None)
            if c is not None and self._is_generated_clip(c):
                self._rewrite_clip_from_pattern(c, t.step_pattern, name)

    def set_step_hit(self, track: Track, step: int, note: int, enabled: bool):
        pattern = track.step_pattern
        if not (0 <= step < pattern.step_count):
            return
        pattern.set_hit(step, note, enabled)
        layer = track.sequencer_layer_for(note)
        if layer is not None:
            if len(layer.steps) != pattern.step_count:
                layer.steps = [False] * pattern.step_count
            layer.steps[step] = enabled
        elif enabled:
            layer = SequencerLayer(SequencerLayer.friendly_name(note, project=self.project),
                                   SequencerLayerSource.builtIn, note, pattern.step_count)
            layer.steps[step] = True
            track.sequencer_layers.append(layer)
        track.use_step_sequencer = True
        self._clear_step_sequencer_clips(track)
        self.engine.reset_step_sequencer_state(track)
        self.engine.rebuild()
        self.notify_content()

    def toggle_step_hit(self, track: Track, step: int, note: int) -> bool:
        on = not track.step_pattern.is_on(step, note)
        self.set_step_hit(track, step, note, on)
        return on

    def clear_step_lane(self, track: Track, note: int):
        for s in range(track.step_pattern.step_count):
            track.step_pattern.set_hit(s, note, False)
        layer = track.sequencer_layer_for(note)
        if layer:
            layer.steps = [False] * track.step_pattern.step_count
        self.engine.reset_step_sequencer_state(track)
        self.set_status(f"Cleared lane on ‘{track.name}’")
        self.notify_content()

    def clear_step_pattern(self, track: Track):
        track.step_pattern.clear_all()
        for layer in track.sequencer_layers:
            layer.steps = [False] * track.step_pattern.step_count
        self._clear_step_sequencer_clips(track)
        track.use_step_sequencer = True
        self.set_status(f"Cleared all step hits on ‘{track.name}’")
        self.engine.reset_step_sequencer_state(track)
        self.engine.all_notes_off()
        self.engine.rebuild()
        self.notify_content()

    def set_layer_property(self, track: Track, layer: SequencerLayer, **kw):
        for k, v in kw.items():
            setattr(layer, k, v)
        self.notify_content()

    def apply_drum_kit(self, genre: DrumGenre, track: Track | None = None, load_groove: bool = True):
        target = track or self.add_track(kind_for_genre(genre))
        with self.engine.lock:
            self._prepare_step_track_for_kit(target)
            target.kind = kind_for_genre(genre)
            target.drum_genre = genre
            target.use_step_sequencer = True
            target.plugin_target_id = None
            target.devices = [d for d in target.devices
                              if not (d.kind is DeviceKind.arpeggiator and genre is not DrumGenre.dubstep)]
            target.sequencer_layers = kit_layers(genre)
            if load_groove:
                load_drum_groove(target.step_pattern, groove(genre))
                target.sync_layer_cells_from_pattern()
                self._refresh_generated_clips(target, f"{genre.value} Groove")
        self.engine.rebuild()
        self.select_track(target)
        self.workspace = Workspace.step
        self.detail_deck = DetailDeck.clip
        self.set_status(f"Loaded real {genre.value} drum kit on ‘{target.name}’")
        self.notify_structure()
        self.notify_content()

    def apply_drum_groove(self, genre: DrumGenre, track: Track):
        self.apply_drum_kit(genre, track, load_groove=True)
        self.engine.all_notes_off()
        self.set_status(f"Step sequencer groove → {genre.value}")

    def apply_bhangra_groove(self, gr, track: Track):
        with self.engine.lock:
            self._prepare_step_track_for_kit(track)
            if not track.sequencer_layers or all(l.note < 60 for l in track.sequencer_layers):
                track.sequencer_layers = bhangra_layers()
            track.use_step_sequencer = True
            load_bhangra_groove(track.step_pattern, gr)
            self._add_bhangra_hooks(track)
            track.sync_layer_cells_from_pattern()
            self._refresh_generated_clips(track, gr.name)
        self.engine.rebuild()
        self.select_track(track)
        self.set_status(f"Bhangra Architect groove → {gr.name} · suggested {gr.bpm} BPM · playing at "
                        f"{int(self.project.tempo)} BPM")
        self.engine.reset_step_sequencer_state(track)
        self.notify_content()

    def _sequencer_clip_notes(self, pattern: StepPattern, start: float, end: float):
        step_len = 1.0 / max(1, pattern.steps_per_beat)
        length = max(step_len, end - start)
        eps = 1e-6
        beat = max(start, math.ceil(start / step_len) * step_len)
        notes = []
        count = max(1, pattern.step_count)
        while beat < end - eps:
            rel = max(0.0, beat - start)
            idx = int(math.floor((rel + eps) / step_len)) % count
            step = pattern.steps[idx]
            for pitch in step.active_notes:
                nl = min(max(0.001, step_len * 0.92), max(0.0, length - rel))
                if nl > eps:
                    notes.append(ClipNote(pitch, rel, nl, step.velocity))
            beat += step_len
        return notes, length

    def create_arrangement_clip_from_step_pattern(self, track: Track, name: str | None = None,
                                                  start_beat: float | None = None, end_beat: float | None = None,
                                                  disable_live: bool = True, open_arrangement: bool = True) -> Clip:
        pattern = track.step_pattern
        step_len = 1.0 / max(1, pattern.steps_per_beat)
        plen = pattern.step_count * step_len
        start = self.snapped_beat(self.engine.current_beat if start_beat is None else start_beat)
        end = max(start + step_len, end_beat) if end_beat is not None else start + plen
        notes, length = self._sequencer_clip_notes(pattern, start, end)
        clip = Clip(name or "Printed Step Pattern", start, length, notes, track.color)
        clip.loop_enabled = True
        clip.loop_length_beats = max(step_len, plen)
        track.clips.append(clip)
        if disable_live:
            track.use_step_sequencer = False
        self.selected_track_id = track.id
        self.selected_clip_id = clip.id
        self.selected_audio_clip_id = None
        if open_arrangement:
            self.workspace = Workspace.arrangement
        self.detail_deck = DetailDeck.clip
        self.project.length_bars = max(self.project.length_bars,
                                       int(math.ceil(clip.end_beat / self.project.beats_per_bar)))
        self.engine.rebuild()
        self.notify_content()
        self.selection_changed.emit()
        return clip

    def print_step_pattern_to_arrangement(self, source: Track) -> Track:
        origin = source.sequencer_print_source_track_id or source.id
        # Repair legacy prints (reactivate) and drop live preview clips on the source.
        for t in self.project.tracks:
            if t.sequencer_print_source_track_id == origin or source.sequencer_print_target_track_id == t.id:
                t.use_step_sequencer = False
                for c in t.clips:
                    c.is_active = True
        if source.kind.is_step_editable:
            self._clear_step_sequencer_clips(source)
        dest = None
        sel = self.selected_track
        if sel is not None and sel is not source and sel.kind is source.kind:
            dest = sel
        elif source.sequencer_print_target_track_id:
            r = self.project.track(source.sequencer_print_target_track_id)
            if r is not None and r is not source and r.kind is source.kind:
                dest = r

        def copy_kit(to: Track):
            to.step_pattern = StepPattern(source.step_pattern.step_count, source.step_pattern.steps_per_beat)
            for i, s in enumerate(source.step_pattern.steps):
                for n in s.active_notes:
                    to.step_pattern.set_hit(i, n, True, s.velocity)
            to.sequencer_layers = [l.copy() for l in source.sequencer_layers]
            to.drum_genre = source.drum_genre
            to.use_step_sequencer = False

        if dest is not None:
            dest.sequencer_print_source_track_id = origin
            if not dest.devices:
                dest.devices = [d.copy() for d in source.devices]
            if not dest.external_plugin_slots:
                dest.external_plugin_slots = list(source.external_plugin_slots)
            copy_kit(dest)
        else:
            dest = Track(f"{source.name} Print", source.kind, source.color)
            dest.sequencer_print_source_track_id = origin
            dest.devices = [d.copy() for d in source.devices]
            dest.external_plugin_slots = list(source.external_plugin_slots)
            copy_kit(dest)
            self.project.tracks.append(dest)
        source.use_step_sequencer = True
        source.sequencer_print_target_track_id = dest.id
        pattern_beats = source.step_pattern.step_count / max(1, source.step_pattern.steps_per_beat)
        existing_end = max([c.end_beat for c in dest.clips if c.is_active] +
                           [c.start_beat + c.arrangement_length_beats(self.project.tempo)
                            for c in dest.audio_clips if c.is_active] + [0.0])
        start = max(max(0.0, self.snap_arrangement_beat(self.engine.current_beat)),
                    self.snap_arrangement_beat(existing_end, "up"))
        length = max(self.arrangement_snap_unit, self.snap_arrangement_beat(pattern_beats, "up"))
        self.engine.rebuild()
        self.create_arrangement_clip_from_step_pattern(dest, f"Printed {source.name}", start, start + length, True, True)
        self.engine.reset_step_sequencer_state(source)
        self.engine.all_notes_off()
        self.select_track(dest)
        self.set_status(f"Printed ‘{source.name}’ to Arrangement · appended to ‘{dest.name}’ without touching prior clips")
        self.notify_structure()
        return dest

    def add_sample_layer(self, path: str, track: Track | None = None, step: int | None = None,
                         preferred_note: int | None = None) -> Track | None:
        target = track or self.selected_track
        if target is None or not target.kind.is_step_editable:
            target = self.create_sequencer_track("Sample Sequencer")
        existing = target.sequencer_layer_for(preferred_note) if preferred_note is not None else None
        name = Path(path).stem
        if existing is not None:
            existing.source = SequencerLayerSource.splice
            existing.sample_path = path
            existing.name = name
            existing.plugin_target_id = None
            note = existing.note
            if step is not None:
                if len(existing.steps) != target.step_pattern.step_count:
                    existing.steps = [False] * target.step_pattern.step_count
                if 0 <= step < len(existing.steps):
                    existing.steps[step] = True
                    target.step_pattern.set_hit(step, note, True, 0.95)
        else:
            used = {l.note for l in target.sequencer_layers}
            note = next((n for n in range(60, 97) if n not in used), 96)
            layer = SequencerLayer(name, SequencerLayerSource.splice, note, target.step_pattern.step_count, 0.95, path)
            if step is not None and 0 <= step < target.step_pattern.step_count:
                layer.steps[step] = True
                target.step_pattern.set_hit(step, note, True, 0.95)
            target.sequencer_layers.append(layer)
        target.use_step_sequencer = True
        self.engine.rebuild()
        self.select_track(target)
        self.set_status(f"Loaded sample layer ‘{name}’ on ‘{target.name}’")
        self.notify_content()
        return target

    def set_plugin_layer(self, track: Track, plugin_name: str, note: int | None = None):
        """Drop a plug-in instrument onto a Step Sequencer lane."""
        track.kind = InstrumentKind.sequencer
        layer = track.sequencer_layer_for(note) if note is not None else None
        if layer is None:
            used = {l.note for l in track.sequencer_layers}
            note = next((n for n in range(72, 97) if n not in used), 96)
            layer = SequencerLayer(f"{plugin_name} · Root", SequencerLayerSource.plugin, note,
                                   track.step_pattern.step_count, 0.9)
            track.sequencer_layers.append(layer)
        layer.source = SequencerLayerSource.plugin
        layer.plugin_target_id = plugin_name
        layer.name = f"{plugin_name} · Root"
        layer.sample_path = None
        self.engine.rebuild()
        self.notify_content()

    # ------------------------------------------------------------------ session view

    def launch_scene(self, scene: int):
        self.scrub(scene * self.project.beats_per_bar * 4)
        if not self.is_playing:
            self.toggle_play()

    def launch_clip(self, clip):
        self.scrub(clip.start_beat)
        if not self.is_playing:
            self.toggle_play()

    def create_scene_clip(self, track: Track, scene: int):
        from ..core.model import GenerativeFill
        start = scene * self.project.beats_per_bar * 4.0
        clip = Clip(f"Scene {scene + 1}", start, self.project.beats_per_bar * 4.0, [], track.color)
        clip.notes = GenerativeFill().fill(clip, self.project, clip.length_beats)
        track.clips.append(clip)
        self.select_track(track)
        self.engine.rebuild()
        self.notify_content()

    def set_sound_target(self, track: Track, name: str | None):
        """Sound Agent target picker ('Built-in Analog' / None clears the target)."""
        track.plugin_target_id = None if not name or name == "Built-in Analog" else name
        self.engine.rebuild()
        self.notify_devices()

