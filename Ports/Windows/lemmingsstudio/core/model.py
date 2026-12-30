"""Project data model. Port of Sequencing/Sequencing.swift + DeviceModel.

Objects are plain mutable Python classes. The UI observes changes through the
`ProjectStore` signals (see app/state.py) rather than per-object observation.
"""
from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from .automation import AutomationLane, TempoPoint
from .devices import DeviceKind
from .theory import MusicalKey, Scale, ScaleLibrary, midi_name, pitch_class

TRACK_PALETTE = ["#3b82f6", "#f97316", "#22c55e", "#ec4899", "#a855f7", "#14b8a6", "#ef4444", "#eab308"]


# MARK: - Drum voice ids (shared by model + DSP)

class DrumVoiceID(int, Enum):
    kick = 0
    sub808 = 1
    snare = 2
    clap = 3
    rim = 4
    closedHat = 5
    openHat = 6
    tom = 7
    ride = 8
    crash = 9

    @property
    def label(self) -> str:
        return {0: "Kick", 1: "808 Sub", 2: "Snare", 3: "Clap", 4: "Rim", 5: "Closed Hat", 6: "Open Hat",
                7: "Tom", 8: "Ride", 9: "Crash"}[self.value]

    @property
    def midi_note(self) -> int:
        return {0: 36, 1: 35, 2: 38, 3: 39, 4: 37, 5: 42, 6: 46, 7: 45, 8: 51, 9: 49}[self.value]

    @classmethod
    def from_midi_note(cls, note: int) -> "DrumVoiceID | None":
        for v in cls:
            if v.midi_note == note:
                return v
        return None


class DrumGenre(str, Enum):
    lofi = "Lo-Fi"
    techHouse = "Tech House"
    slapHouse = "Slap House"
    edm = "EDM"
    guaracha = "Guaracha"
    reggaeton332 = "Reggaeton 3-3-2"
    moombah = "Moombah"
    moombahton = "Moombahton"
    dembow = "Dembow"
    breakbeat = "Breakbeat"
    dubstep = "Dubstep"
    rock = "Rock"
    orchestral = "Orchestral"


# MARK: - Enums

class InstrumentKind(str, Enum):
    analog = "Analog Synth"
    guitar = "Guitar"
    drums = "Drum Machine"
    indianPercussion = "Indian Percussion"
    bhangraDhol = "Bhangra Dhol"
    sequencer = "Sequencer"
    bhangraArchitect = "Bhangra Architect"
    guaracha2C = "2C"
    bailaton = "Bailaton"
    oscillatron = "Oscillatron"
    lemmingBass = "LemmingBass"
    dubstepWrangler = "Dubstep Wrangler"
    audio = "Audio (Recorded)"

    @property
    def is_instrument(self) -> bool:
        return self is not InstrumentKind.audio

    @property
    def is_step_editable(self) -> bool:
        return self in _STEP_EDITABLE

    @property
    def snaps_pitch(self) -> bool:
        return not self.is_step_editable


_STEP_EDITABLE = {InstrumentKind.drums, InstrumentKind.indianPercussion, InstrumentKind.bhangraDhol,
                  InstrumentKind.sequencer, InstrumentKind.bhangraArchitect, InstrumentKind.guaracha2C,
                  InstrumentKind.bailaton, InstrumentKind.dubstepWrangler}


class SequencerLayerSource(str, Enum):
    splice = "Splice Sample"
    builtIn = "Built-in Drum"
    plugin = "Plug-in"
    synthesized = "Synthesized"


class AudioInputMonitorMode(str, Enum):
    monitorIn = "In"
    auto = "Auto"
    off = "Off"


class TrackOutputMode(str, Enum):
    master = "Master"
    sendsOnly = "Sends Only"
    bus = "Bus / Group"
    external = "External / Multichannel"


class PanMode(str, Enum):
    stereoBalance = "Stereo Balance"
    dualPan = "Dual Pan"
    trueStereo = "True Stereo"


class ProjectChannelFormat(str, Enum):
    mono = "Mono"
    stereo = "Stereo"
    quad = "Quad"
    fiveOne = "5.1"
    sevenOne = "7.1"
    custom = "Custom"

    @property
    def channel_count(self) -> int:
        return {"Mono": 1, "Stereo": 2, "Quad": 4, "5.1": 6, "7.1": 8, "Custom": 16}[self.value]


class ProjectBitDepth(str, Enum):
    int16 = "16-bit PCM"
    int24 = "24-bit PCM"
    int32 = "32-bit PCM"
    float32 = "32-bit Float"


class WarpMode(str, Enum):
    beat = "Beat"
    complex = "Complex"
    complexPro = "Complex Pro"


class PluginFormat(str, Enum):
    audioUnit = "Audio Unit"
    vst3 = "VST3"
    vst = "VST"
    clap = "CLAP"
    builtIn = "Built-in"

    @classmethod
    def from_raw(cls, raw: str) -> "PluginFormat":
        for f in cls:
            if f.value == raw or f.name == raw:
                return f
        low = (raw or "").lower()
        if "vst3" in low:
            return cls.vst3
        if "clap" in low:
            return cls.clap
        if "vst" in low:
            return cls.vst
        return cls.audioUnit


class PluginRole(str, Enum):
    instrument = "Instrument"
    effect = "Effect"
    midiEffect = "MIDI Effect"
    unknown = "Unknown"

    @classmethod
    def from_raw(cls, raw: str) -> "PluginRole":
        for r in cls:
            if r.value == raw or r.name == raw:
                return r
        return cls.unknown


# MARK: - Notes & clips

class ClipNote:
    __slots__ = ("id", "pitch", "start", "length", "velocity")

    def __init__(self, pitch: int, start: float, length: float, velocity: float = 0.9):
        self.id = uuid.uuid4()
        self.pitch = int(pitch)
        self.start = float(start)
        self.length = float(length)
        self.velocity = float(velocity)

    def copy(self) -> "ClipNote":
        return ClipNote(self.pitch, self.start, self.length, self.velocity)

    def __repr__(self) -> str:
        return f"ClipNote({midi_name(self.pitch)} @{self.start:g} len {self.length:g} v{self.velocity:.2f})"


class Clip:
    def __init__(self, name: str, start_beat: float, length_beats: float, notes: list[ClipNote] | None = None,
                 color: str = TRACK_PALETTE[0]):
        self.id = uuid.uuid4()
        self.name = name
        self.is_active = True
        self.start_beat = float(start_beat)
        self.length_beats = float(length_beats)
        self.loop_enabled = True
        self.loop_length_beats = float(length_beats) if length_beats > 0 else 4.0
        self.swing_amount = 0.0
        self.notes: list[ClipNote] = notes or []
        self.color = color

    @property
    def end_beat(self) -> float:
        return self.start_beat + self.length_beats

    def copy(self) -> "Clip":
        c = Clip(self.name, self.start_beat, self.length_beats, [n.copy() for n in self.notes], self.color)
        c.is_active = self.is_active
        c.loop_enabled = self.loop_enabled
        c.loop_length_beats = self.loop_length_beats
        c.swing_amount = self.swing_amount
        return c


# MARK: - Step sequencer

class Step:
    __slots__ = ("on", "note", "velocity", "hits")

    def __init__(self, on: bool = False, note: int = 60, velocity: float = 0.9):
        self.on = on
        self.note = note
        self.velocity = velocity
        self.hits: list[int] = []

    @property
    def active_notes(self) -> list[int]:
        if self.hits:
            return self.hits
        return [self.note] if self.on else []

    def contains(self, n: int) -> bool:
        return n in self.active_notes

    def set(self, n: int, enabled: bool, velocity: float = 0.9) -> None:
        if enabled:
            if n not in self.hits:
                self.hits.append(n)
            self.hits.sort()
        else:
            self.hits = [h for h in self.hits if h != n]
        self.on = bool(self.hits)
        self.note = self.hits[0] if self.hits else n
        self.velocity = velocity

    def clear(self) -> None:
        self.on = False
        self.hits = []


class StepPattern:
    def __init__(self, step_count: int = 16, steps_per_beat: int = 4, default_note: int = 60):
        self.step_count = step_count
        self.steps_per_beat = steps_per_beat
        self.steps = [Step(False, default_note, 0.9) for _ in range(step_count)]

    def resize(self, step_count: int) -> None:
        step_count = max(1, int(step_count))
        if step_count > len(self.steps):
            self.steps.extend(Step() for _ in range(step_count - len(self.steps)))
        else:
            self.steps = self.steps[:step_count]
        self.step_count = step_count

    def clear_all(self) -> None:
        for s in self.steps:
            s.clear()

    def is_on(self, step: int, note: int) -> bool:
        return 0 <= step < len(self.steps) and self.steps[step].contains(note)

    def set_hit(self, step: int, note: int, enabled: bool, velocity: float = 0.9) -> None:
        if 0 <= step < len(self.steps):
            self.steps[step].set(note, enabled, velocity)

    def toggle_hit(self, step: int, note: int, velocity: float = 0.9) -> bool:
        nxt = not self.is_on(step, note)
        self.set_hit(step, note, nxt, velocity)
        return nxt

    def notes_at(self, step: int) -> list[int]:
        return self.steps[step].active_notes if 0 <= step < len(self.steps) else []

    @property
    def has_any_hits(self) -> bool:
        return any(s.active_notes for s in self.steps)

    @property
    def length_beats(self) -> float:
        return self.step_count / max(1, self.steps_per_beat)


_RAW_NOTE_RE = re.compile(r"^[a-g][#b]?[- ]?\d$")
_MIDI_RE = re.compile(r"^midi ?\d+$")
_NOTE_RE = re.compile(r"^note ?\d+$")


class SequencerLayer:
    def __init__(self, name: str, source: SequencerLayerSource, note: int, step_count: int = 16,
                 velocity: float = 0.9, sample_path: str | None = None, plugin_target_id: str | None = None,
                 octave_offset: int = 0, pan: float = 0.0, volume: float = 1.0):
        self.id = uuid.uuid4()
        self.name = name
        self.source = source
        self.note = int(note)
        self.steps: list[bool] = [False] * step_count
        self.velocity = float(velocity)
        self.sample_path = sample_path
        self.plugin_target_id = plugin_target_id
        self.octave_offset = int(octave_offset)
        self.pan = float(pan)
        self.volume = float(volume)

    def copy(self) -> "SequencerLayer":
        c = SequencerLayer(self.name, self.source, self.note, len(self.steps), self.velocity, self.sample_path,
                           self.plugin_target_id, self.octave_offset, self.pan, self.volume)
        c.steps = list(self.steps)
        return c

    def playback_note(self, project: "Project") -> int:
        if self.source is SequencerLayerSource.plugin:
            return max(0, min(127, 60 + project.key_root + self.octave_offset * 12))
        if self.source is SequencerLayerSource.builtIn and DrumVoiceID.from_midi_note(self.note) is not None:
            return max(0, min(127, self.note))
        if self.source is SequencerLayerSource.splice or self.sample_path is not None:
            return max(0, min(127, self.note))
        return max(0, min(127, self.note + self.octave_offset * 12))

    def playback_velocity(self, base: float | None = None) -> float:
        return max(0.0, min(1.0, (self.velocity if base is None else base) * self.volume))

    def display_name(self, project: "Project | None" = None) -> str:
        trimmed = self.name.strip()
        lower = trimmed.lower()
        looks_raw = (lower.startswith("step ") or bool(_RAW_NOTE_RE.match(lower)) or bool(_MIDI_RE.match(lower))
                     or bool(_NOTE_RE.match(lower)))
        if trimmed and not looks_raw:
            return trimmed
        if self.source is SequencerLayerSource.plugin:
            if self.plugin_target_id:
                return self.plugin_target_id
            if project is not None:
                return f"Root Note · {midi_name(60 + project.key_root + self.octave_offset * 12)}"
            return "Root Note"
        if self.source is SequencerLayerSource.splice:
            if self.sample_path:
                base = Path(self.sample_path).stem
                return base or "Sample"
            return "Sample"
        voice = DrumVoiceID.from_midi_note(self.note)
        if voice is not None:
            return voice.label
        return trimmed or f"Lane {self.note}"

    @staticmethod
    def friendly_name(note: int, source: SequencerLayerSource = SequencerLayerSource.builtIn,
                      project: "Project | None" = None) -> str:
        return SequencerLayer("", source, note).display_name(project)

    @staticmethod
    def empty_kit() -> list["SequencerLayer"]:
        S = SequencerLayerSource
        return [
            SequencerLayer("Kick", S.builtIn, 36),
            SequencerLayer("Snare / Clap", S.builtIn, 38),
            SequencerLayer("Dhol", S.builtIn, 45),
            SequencerLayer("Closed Hat", S.builtIn, 42),
            SequencerLayer("Perc", S.splice, 64),
        ]


# MARK: - Routing

class SendSlot:
    def __init__(self, return_bus_id: uuid.UUID, amount: float = 0.0, pre_fader: bool = False):
        self.id = uuid.uuid4()
        self.return_bus_id = return_bus_id
        self.amount = float(amount)
        self.pre_fader = bool(pre_fader)


class DeviceModel:
    def __init__(self, kind: DeviceKind, params: dict[str, float] | None = None):
        self.id = uuid.uuid4()
        self.kind = kind
        self.bypassed = False
        self.mono = False
        self.sidechain_enabled = False
        self.sidechain_input_track_id: uuid.UUID | None = None
        if params:
            self.params = {k: float(v) for k, v in params.items()}
        else:
            from ..dsp.registry import default_params
            self.params = default_params(kind)

    @property
    def node_id(self) -> str:
        return str(self.id).upper()

    def copy(self) -> "DeviceModel":
        d = DeviceModel(self.kind, dict(self.params))
        d.bypassed = self.bypassed
        d.mono = self.mono
        d.sidechain_enabled = self.sidechain_enabled
        d.sidechain_input_track_id = self.sidechain_input_track_id
        return d


class ReturnBus:
    def __init__(self, name: str, devices: list[DeviceModel] | None = None, volume: float = 0.8, pan: float = 0.0,
                 mute: bool = False, id: uuid.UUID | None = None):
        self.id = id or uuid.uuid4()
        self.name = name
        self.devices = devices if devices is not None else [DeviceModel(DeviceKind.reverb)]
        self.volume = float(volume)
        self.pan = float(pan)
        self.mute = bool(mute)


class TrackGroup:
    def __init__(self, name: str, track_ids: list[uuid.UUID] | None = None, devices: list[DeviceModel] | None = None,
                 volume: float = 1.0, pan: float = 0.0, mute: bool = False, solo: bool = False,
                 automation_lanes: list[AutomationLane] | None = None, id: uuid.UUID | None = None):
        self.id = id or uuid.uuid4()
        self.name = name
        self.track_ids = list(track_ids or [])
        self.devices = devices or []
        self.volume = float(volume)
        self.pan = float(pan)
        self.mute = mute
        self.solo = solo
        self.automation_lanes = automation_lanes or []

    def lane(self, node_id: str, param_id: str) -> AutomationLane:
        for l in self.automation_lanes:
            if l.node_id == node_id and l.param_id == param_id:
                return l
        l = AutomationLane(node_id, param_id)
        self.automation_lanes.append(l)
        return l


@dataclass
class DiscoveredPlugin:
    id: str
    name: str
    manufacturer: str = ""
    is_known_synth: bool = False
    format: PluginFormat = PluginFormat.vst3
    role: PluginRole = PluginRole.unknown
    path: str | None = None


class ExternalPluginSlot:
    def __init__(self, plugin: DiscoveredPlugin, hosted: bool):
        self.id = uuid.uuid4()
        self.plugin_id = plugin.id
        self.name = plugin.name
        self.format = plugin.format
        self.role = plugin.role
        self.path = plugin.path
        self.hosted = hosted
        # Opaque plug-in state blob (VST3 preset data), Windows extension.
        self.state: bytes | None = None

    @property
    def node_id(self) -> str:
        stable = self.plugin_id or self.name
        cleaned = "".join(ch for ch in stable.lower() if ch.isalnum() or ch in "._-")
        return "external-plugin:" + cleaned


# MARK: - Audio clips

class AudioClip:
    def __init__(self, start_beat: float, samples: np.ndarray | list[float], sample_rate: float):
        self.id = uuid.uuid4()
        self.start_beat = float(start_beat)
        self.is_active = True
        self.samples = np.asarray(samples, dtype=np.float32).reshape(-1)
        self.sample_rate = float(sample_rate)
        self.display_name = "Audio Clip"
        self.source_url: str | None = None
        self.detected_tempo: float | None = None
        self.manual_tempo_override = False
        self.loop_enabled = True
        self.loop_length_beats = 4.0
        self.length_beats_override: float | None = None
        self.trim_start_beats = 0.0
        self.swing_amount = 0.0
        self.gain_db = 0.0
        self.pitch_semitones = 0
        self.pitch_cents = 0.0
        self.devices: list[DeviceModel] = []
        self.external_plugin_slots: list[ExternalPluginSlot] = []
        self.warp_enabled = False
        self.warp_mode = WarpMode.beat
        self.original_tempo = 120.0
        self.warped_samples: np.ndarray | None = None
        self._peaks_cache: tuple[int, np.ndarray] | None = None

    @property
    def gain_linear(self) -> float:
        return float(10.0 ** (self.gain_db / 20.0))

    @property
    def pitch_ratio(self) -> float:
        return 2.0 ** ((self.pitch_semitones * 100.0 + self.pitch_cents) / 1200.0)

    @property
    def active_samples(self) -> np.ndarray:
        if self.warp_enabled and self.warped_samples is not None:
            return self.warped_samples
        return self.samples

    def natural_length_beats(self, project_tempo: float) -> float:
        full = (len(self.active_samples) / self.sample_rate) * project_tempo / 60.0
        return max(0.25, full - self.trim_start_beats)

    def arrangement_length_beats(self, project_tempo: float) -> float:
        if self.length_beats_override is not None:
            return max(0.25, self.length_beats_override)
        return max(0.25, self.natural_length_beats(project_tempo))

    def copy(self) -> "AudioClip":
        c = AudioClip(self.start_beat, self.samples, self.sample_rate)
        for attr in ("is_active", "display_name", "source_url", "detected_tempo", "manual_tempo_override",
                     "loop_enabled", "loop_length_beats", "length_beats_override", "trim_start_beats",
                     "swing_amount", "gain_db", "pitch_semitones", "pitch_cents", "warp_enabled", "warp_mode",
                     "original_tempo", "warped_samples"):
            setattr(c, attr, getattr(self, attr))
        c.devices = [d.copy() for d in self.devices]
        c.external_plugin_slots = list(self.external_plugin_slots)
        return c

    def peaks(self, buckets: int) -> np.ndarray:
        """Min/max peak pairs for waveform drawing (cached)."""
        buckets = max(1, int(buckets))
        if self._peaks_cache and self._peaks_cache[0] == buckets and len(self._peaks_cache[1]) == buckets:
            return self._peaks_cache[1]
        s = self.active_samples
        out = np.zeros((buckets, 2), dtype=np.float32)
        if len(s):
            edges = np.linspace(0, len(s), buckets + 1).astype(np.int64)
            for i in range(buckets):
                a, b = edges[i], max(edges[i] + 1, edges[i + 1])
                seg = s[a:min(b, len(s))]
                if len(seg):
                    out[i, 0] = seg.min()
                    out[i, 1] = seg.max()
        self._peaks_cache = (buckets, out)
        return out

    def invalidate_peaks(self) -> None:
        self._peaks_cache = None


# MARK: - Track

class Track:
    def __init__(self, name: str, kind: InstrumentKind, color: str = TRACK_PALETTE[0]):
        self.id = uuid.uuid4()
        self.name = name
        self.kind = kind
        self.color = color
        self.clips: list[Clip] = []
        self.step_pattern = StepPattern()
        self.use_step_sequencer = False
        self.sequencer_layers: list[SequencerLayer] = SequencerLayer.empty_kit()
        self.sequencer_print_target_track_id: uuid.UUID | None = None
        self.sequencer_print_source_track_id: uuid.UUID | None = None
        self.ai_device_prompt = ""
        self.group_id: uuid.UUID | None = None
        self.output_bus_name = "Master"
        self.output_mode = TrackOutputMode.master
        self.output_channel_index = 1
        self.pan_mode = PanMode.stereoBalance
        self.stereo_width = 1.0
        self.sends: list[SendSlot] = []
        self.loop_drag_enabled = True
        self.devices: list[DeviceModel] = []
        self.automation_lanes: list[AutomationLane] = []
        self.armed = False
        self.input_monitor = False
        self.audio_input_monitor_mode = AudioInputMonitorMode.auto
        self.audio_input_device_uid: str | None = None
        self.audio_input_device_name = "System Default"
        self.audio_input_channel_index = 0
        self.drum_genre = DrumGenre.techHouse
        self.audio_clips: list[AudioClip] = []
        self.plugin_target_id: str | None = None
        self.external_plugin_slots: list[ExternalPluginSlot] = []
        self.frozen = False
        self.bounced: AudioClip | None = None
        self.volume = 0.8
        self.pan = 0.0
        self.mute = False
        self.solo = False

    def lane(self, node_id: str, param_id: str) -> AutomationLane:
        for l in self.automation_lanes:
            if l.node_id == node_id and l.param_id == param_id:
                return l
        l = AutomationLane(node_id, param_id)
        self.automation_lanes.append(l)
        return l

    def find_lane(self, node_id: str, param_id: str) -> AutomationLane | None:
        for l in self.automation_lanes:
            if l.node_id == node_id and l.param_id == param_id:
                return l
        return None

    def sequencer_layer_for(self, note: int) -> SequencerLayer | None:
        for l in self.sequencer_layers:
            if l.note == note:
                return l
        return None

    def sync_layer_cells_from_pattern(self) -> None:
        pattern = self.step_pattern
        for layer in self.sequencer_layers:
            if len(layer.steps) != pattern.step_count:
                layer.steps = [False] * pattern.step_count
            for s in range(pattern.step_count):
                layer.steps[s] = pattern.is_on(s, layer.note)

    def rebuild_pattern_from_layers(self) -> None:
        count = max([16] + [len(l.steps) for l in self.sequencer_layers])
        self.step_pattern = StepPattern(step_count=count)
        for layer in self.sequencer_layers:
            for i, on in enumerate(layer.steps):
                if on and i < count:
                    self.step_pattern.set_hit(i, layer.note, True, layer.velocity)

    def content_end_beat(self, tempo: float) -> float:
        end = 0.0
        for c in self.clips:
            if c.is_active:
                end = max(end, c.end_beat)
        for c in self.audio_clips:
            if c.is_active:
                end = max(end, c.start_beat + c.arrangement_length_beats(tempo))
        return end


# MARK: - Project

class Project:
    def __init__(self):
        self.name = "Untitled"
        self.tempo = 124.0
        self.swing_amount = 0.0
        self.sample_rate = 48000.0
        self.bit_depth = ProjectBitDepth.float32
        self.channel_format = ProjectChannelFormat.stereo
        self.custom_channel_count = 16
        self.channel_names = ["L", "R", "C", "LFE", "Ls", "Rs", "Lb", "Rb"]
        self.beats_per_bar = 4
        self.length_bars = 32
        self.tracks: list[Track] = []
        self.return_buses: list[ReturnBus] = [
            ReturnBus("A Reverb", [DeviceModel(DeviceKind.reverb)]),
            ReturnBus("B Delay", [DeviceModel(DeviceKind.delay)]),
        ]
        self.groups: list[TrackGroup] = []
        self.master_devices: list[DeviceModel] = [DeviceModel(DeviceKind.limiter)]
        self.key_root = 0
        self.scale: Scale = ScaleLibrary.major
        self.key_snap_enabled = True
        self.tempo_automation_enabled = False
        self.tempo_points: list[TempoPoint] = []

    @property
    def key(self) -> MusicalKey:
        return MusicalKey(self.key_root, self.scale)

    @property
    def length_beats(self) -> float:
        return float(self.length_bars * self.beats_per_bar)

    def snap(self, pitch: int) -> int:
        return self.key.snap(pitch) if self.key_snap_enabled else pitch

    def track(self, track_id: uuid.UUID | None) -> Track | None:
        if track_id is None:
            return None
        for t in self.tracks:
            if t.id == track_id:
                return t
        return None

    def return_bus(self, bus_id: uuid.UUID) -> ReturnBus | None:
        for b in self.return_buses:
            if b.id == bus_id:
                return b
        return None

    def group(self, group_id: uuid.UUID | None) -> TrackGroup | None:
        for g in self.groups:
            if g.id == group_id:
                return g
        return None

    def next_color(self) -> str:
        return TRACK_PALETTE[len(self.tracks) % len(TRACK_PALETTE)]

    def content_end_beat(self) -> float:
        end = 0.0
        for t in self.tracks:
            end = max(end, t.content_end_beat(self.tempo))
        return end

    def ensure_length_covers(self, end_beat: float) -> None:
        bars = int(math.ceil(end_beat / max(1, self.beats_per_bar)))
        if bars > self.length_bars:
            self.length_bars = bars


# MARK: - Generative fill

class SplitMix64:
    MASK = (1 << 64) - 1

    def __init__(self, seed: int):
        self.state = seed & self.MASK

    def next(self) -> int:
        self.state = (self.state + 0x9E3779B97F4A7C15) & self.MASK
        z = self.state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & self.MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & self.MASK
        return z ^ (z >> 31)


class GenerativeFill:
    def __init__(self, seed: int = 0xC0FFEE):
        self.seed = seed

    def fill(self, clip: Clip, project: Project, until_beat: float) -> list[ClipNote]:
        rng = SplitMix64(self.seed)
        key = project.key
        scale_notes = key.scale.notes(key.root, 48, 72)
        if not scale_notes:
            return list(clip.notes)
        result = sorted(clip.notes, key=lambda n: n.start)
        cursor = (result[-1].start + result[-1].length) if result else 0.0
        if result:
            motif = [n.pitch for n in result[-4:]]
        else:
            motif = [scale_notes[min(i, len(scale_notes) - 1)] for i in (0, 2, 1, 3)]
        last = motif[-1] if motif else scale_notes[0]
        last_index = scale_notes.index(last) if last in scale_notes else len(scale_notes) // 2
        durations = [0.25, 0.5, 0.5, 1.0]
        while cursor < until_beat:
            downbeat = math.fmod(cursor, project.beats_per_bar) < 0.01
            if downbeat:
                step = [0, 2, 4][rng.next() % 3] - 2
            else:
                step = [-2, -1, 1, 2, 1, -1][rng.next() % 6]
            last_index = max(0, min(len(scale_notes) - 1, last_index + step))
            dur = durations[rng.next() % len(durations)]
            pitch = project.snap(scale_notes[last_index])
            result.append(ClipNote(pitch, cursor, dur, 0.95 if downbeat else 0.75))
            cursor += dur
        return result
