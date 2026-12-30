"""Audio engine: transport, per-track render graph, sends/returns, metronome.

Port of Audio/AudioEngine.swift. The Swift engine hands one AVAudioSourceNode
per track to CoreAudio; here a single `render(n)` call pulls every track,
return bus and the click into a stereo mix. The same renderer is used for
realtime playback (audio/stream.py) and offline export (audio/export.py), so
what you hear is what you bounce.

Intentional fixes vs macOS (documented in README):
* Clip-level and group-level FX keep their DSP state across blocks (macOS
  re-instantiated them every render block, truncating reverb/delay tails).
* Tracks used as sidechain sources render before the tracks that key off them.
* The Pitch Corrector follows the project key (macOS was fixed to C major).

Plug-in delay compensation (PDC), shared design with the macOS/visionOS engines:
every hosted plug-in reports its latency; a track's path latency is the sum over
its instrument + inserts (+ sidechain alignment delays). M = the worst path to
master (including send → return paths). Sources keep rendering at the transport
position; each track output is delayed by M − L(track), each send by
M − L(return) − L(track), so every path reaches master M samples late. The
metronome, device automation, the UI playhead and exports are shifted to match,
so the mix lines up with the timeline exactly.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from enum import Enum
from typing import Callable

import numpy as np

from ..core.automation import DEVICE_ON_PARAM, TempoMap
from ..core.devices import DeviceKind
from ..core.model import (AudioClip, DeviceModel, InstrumentKind, PluginRole, Project, ReturnBus, SequencerLayer,
                          SequencerLayerSource, Track, TrackOutputMode, PanMode)
from ..dsp import kernels as K
from ..dsp.base import AudioEffect, Instrument, SilenceInstrument
from ..dsp.effects import RackPassThroughEffect, TuneEffect
from ..dsp.instruments import (AnalogSynth, BhangraArchitectInstrument, DrumKit, DubstepWranglerInstrument,
                               GuitarInstrument, IndianPercussion, LemmingBassInstrument, OscillatronInstrument,
                               SampleLayerDrumKit, SampleLayerHybridInstrument)
from ..core.model import DrumGenre
from ..dsp.registry import make_effect_from_model

MAX_FRAMES = 4096


class PlaybackScope(Enum):
    arrangement = "arrangement"
    stepSequencer = "stepSequencer"
    pianoRoll = "pianoRoll"
    all = "all"


# ------------------------------------------------------------------ Transport

class Transport:
    def __init__(self):
        self.is_playing = False
        self.tempo = 124.0
        self.beats_per_bar = 4
        self.sample_rate = 44100.0
        self.anchor_sample_time = -1.0
        self.play_start_beat = 0.0
        self.tempo_map: TempoMap | None = None
        self.wall_clock_start = 0.0
        self.latency_seconds = 0.0  # output latency, used to align the UI clock
        self.pdc_seconds = 0.0      # plug-in delay compensation (what you hear lags sources by this)

    def play(self):
        self.anchor_sample_time = -1.0
        self.wall_clock_start = time.perf_counter()
        self.is_playing = True

    def stop(self, at_beat: float | None = None):
        if at_beat is not None:
            self.play_start_beat = max(0.0, at_beat)
        self.is_playing = False
        self.anchor_sample_time = -1.0
        self.wall_clock_start = 0.0

    def set_beat(self, beat: float):
        self.play_start_beat = max(0.0, beat)
        if self.is_playing:
            self.anchor_sample_time = -1.0
            self.wall_clock_start = time.perf_counter()

    def _beats_from_seconds(self, seconds: float) -> float:
        if self.tempo_map is not None:
            # The map is anchored at beat 0; offset by the start position.
            s0 = self.tempo_map.seconds_at_beat(self.play_start_beat)
            return self.tempo_map.beat_at_seconds(s0 + seconds) - self.play_start_beat
        return seconds * self.tempo / 60.0

    def beat_at(self, sample_time: float) -> float:
        if self.anchor_sample_time < 0:
            return self.wall_clock_beat()
        seconds = (sample_time - self.anchor_sample_time) / self.sample_rate
        return self.play_start_beat + self._beats_from_seconds(seconds)

    def wall_clock_beat(self) -> float:
        if not self.is_playing or self.wall_clock_start <= 0:
            return self.play_start_beat
        seconds = max(0.0, time.perf_counter() - self.wall_clock_start - self.latency_seconds - self.pdc_seconds)
        return self.play_start_beat + self._beats_from_seconds(seconds)

    def bpm_at(self, beat: float) -> float:
        if self.tempo_map is not None:
            return self.tempo_map.bpm_at(beat)
        return self.tempo


# ------------------------------------------------------------------ PDC helpers

def node_latency(node) -> int:
    """Reported output latency (samples) of an instrument/effect node; stock DSP reports 0."""
    if node is None:
        return 0
    fn = getattr(node, "current_latency_samples", None)
    try:
        v = fn() if callable(fn) else getattr(node, "latency_samples", 0)
        return max(0, int(v or 0))
    except Exception:
        return 0


class StereoDelay:
    """Variable-length stereo compensation delay (ring buffer grows on demand)."""

    def __init__(self):
        self.bufL = np.zeros(MAX_FRAMES * 2, dtype=np.float32)
        self.bufR = np.zeros(MAX_FRAMES * 2, dtype=np.float32)
        self.st = np.zeros(1)
        self.delay = 0

    def process(self, inL, inR, outL, outR, n: int, d: int):
        d = max(0, int(d))
        if d == 0 and self.delay == 0:
            if outL is not inL:
                outL[:n] = inL[:n]
                outR[:n] = inR[:n]
            return
        need = d + MAX_FRAMES + 1
        if need > len(self.bufL):
            cap = 1 << (need - 1).bit_length()
            self.bufL = np.zeros(cap, dtype=np.float32)
            self.bufR = np.zeros(cap, dtype=np.float32)
            self.st[0] = 0
        self.delay = d
        K.k_delay_line(inL, inR, outL, outR, n, self.bufL, self.bufR, self.st, d)


# ------------------------------------------------------------------ Render states

class TrackRenderState:
    def __init__(self, track: Track, instrument: Instrument):
        self.track = track
        self.instrument = instrument
        self.L = np.zeros(MAX_FRAMES, dtype=np.float32)
        self.R = np.zeros(MAX_FRAMES, dtype=np.float32)
        self.pending_offs: list[tuple[float, int]] = []
        self.last_step_index = -1
        self.last_step_notes: list[int] = []
        self.meter_peak = 0.0
        self.effects: list[AudioEffect] = []
        self.effect_models: list[DeviceModel] = []
        self.external_slots = []
        self.external_effects: list[AudioEffect] = []
        self.nodes: dict[str, object] = {}
        self.clip_fx: dict[uuid.UUID, AudioEffect] = {}
        self.events: list[tuple[int, int, int, float]] = []
        # PDC state
        self.latency = 0                                  # path latency of this track (samples)
        self.sc_program_delay: dict[uuid.UUID, int] = {}  # device id → delay before that device
        self.sc_key_delay: dict[uuid.UUID, int] = {}      # device id → delay applied to its key
        self.pdc_delays: dict[object, StereoDelay] = {}   # keyed delay lines (out, sends, sc, bypass)
        self.outL = np.zeros(MAX_FRAMES, dtype=np.float32)
        self.outR = np.zeros(MAX_FRAMES, dtype=np.float32)

    def rebuild_effects(self, sample_rate: float, external_factory: Callable | None):
        track = self.track
        inserts = [d for d in track.devices if not d.kind.is_builtin_track_instrument]
        old = {m.id: fx for m, fx in zip(self.effect_models, self.effects)}
        self.effect_models = inserts
        effects = []
        for m in inserts:
            fx = old.get(m.id)
            if fx is None or fx.kind is not m.kind:
                fx = make_effect_from_model(m, sample_rate)
            effects.append(fx)
        self.effects = effects
        self.external_slots = [s for s in track.external_plugin_slots if s.role is not PluginRole.instrument]
        ext = []
        for slot in self.external_slots:
            fx = external_factory(slot, sample_rate) if external_factory else None
            ext.append(fx if fx is not None else RackPassThroughEffect(DeviceKind.externalAudioEffect))
        self.external_effects = ext
        self.nodes = {"instrument": self.instrument}
        for m in track.devices:
            if m.kind.is_builtin_track_instrument:
                self.nodes[m.node_id] = self.instrument
                for k, v in m.params.items():
                    self.instrument.set_param(k, v)
        for m, fx in zip(inserts, effects):
            self.nodes[m.node_id] = fx
        for slot, fx in zip(self.external_slots, ext):
            self.nodes[slot.node_id] = fx

    def apply_automation(self, beat: float):
        for lane in self.track.automation_lanes:
            if not lane.enabled:
                continue
            v = lane.value_at(beat)
            if v is None:
                continue
            if lane.param_id == DEVICE_ON_PARAM:
                on = v >= 0.5
                for i, m in enumerate(self.effect_models):
                    if m.node_id == lane.node_id:
                        m.bypassed = not on
                        self.effects[i].bypassed = not on
                for m in self.track.devices:
                    if m.node_id == lane.node_id:
                        m.bypassed = not on
                continue
            node = self.nodes.get(lane.node_id)
            if node is not None:
                node.set_param(lane.param_id, v)


class ReturnRenderState:
    def __init__(self, bus: ReturnBus, sample_rate: float):
        self.bus = bus
        self.busL = np.zeros(MAX_FRAMES, dtype=np.float32)
        self.busR = np.zeros(MAX_FRAMES, dtype=np.float32)
        self.L = np.zeros(MAX_FRAMES, dtype=np.float32)
        self.R = np.zeros(MAX_FRAMES, dtype=np.float32)
        self.meter_peak = 0.0
        self.latency = 0
        self.effects: list[tuple[DeviceModel, AudioEffect]] = []
        self.rebuild_effects(sample_rate)

    def rebuild_effects(self, sample_rate: float):
        old = {m.id: fx for m, fx in self.effects}
        out = []
        for m in self.bus.devices:
            fx = old.get(m.id)
            if fx is None or fx.kind is not m.kind:
                fx = make_effect_from_model(m, sample_rate)
            out.append((m, fx))
        self.effects = out


# ------------------------------------------------------------------ Engine

class AudioEngine:
    def __init__(self, sample_rate: float = 44100.0):
        self.sample_rate = float(sample_rate)
        self.transport = Transport()
        self.transport.sample_rate = self.sample_rate
        self.project: Project | None = None
        self.lock = threading.RLock()
        self.states: dict[uuid.UUID, TrackRenderState] = {}
        self.order: list[TrackRenderState] = []
        self.return_states: dict[uuid.UUID, ReturnRenderState] = {}
        self.group_fx: dict[uuid.UUID, AudioEffect] = {}
        self.metronome_enabled = True
        self.metronome_volume = 0.55
        self.playback_scope = PlaybackScope.arrangement
        self.master_volume = 1.0
        self.master_peak = 0.0
        self.master_clipping = False
        self.sample_clock = 0.0
        self.solo_override: uuid.UUID | None = None  # offline bounce isolation
        self.hosted_instrument_cache: dict[str, Instrument] = {}
        self.external_effect_factory: Callable | None = None
        self.external_instrument_factory: Callable | None = None
        self._count_in_start: float | None = None
        self._count_in_beats = 0
        self._count_in_tempo = 124.0
        self._mixL = np.zeros(MAX_FRAMES, dtype=np.float32)
        self._mixR = np.zeros(MAX_FRAMES, dtype=np.float32)
        self._tmpL = np.zeros(MAX_FRAMES, dtype=np.float32)
        self._tmpR = np.zeros(MAX_FRAMES, dtype=np.float32)
        self._beats = np.zeros(MAX_FRAMES, dtype=np.float64)
        self.cpu_load = 0.0
        self._plugin_factories_loaded = False
        self._blk = (0.0, 0.0, 1)
        self.pdc_enabled = True
        self.pdc_samples = 0          # M: worst-case path latency to master (samples)
        self._scL = np.zeros(MAX_FRAMES, dtype=np.float32)
        self._scR = np.zeros(MAX_FRAMES, dtype=np.float32)

    # -------------------------------------------------------------- setup

    def _load_plugin_factories(self):
        if self._plugin_factories_loaded:
            return
        self._plugin_factories_loaded = True
        try:
            from ..plugins import vst3
            self.external_effect_factory = self.external_effect_factory or vst3.make_external_effect
            self.external_instrument_factory = self.external_instrument_factory or vst3.make_external_instrument
        except Exception:
            pass

    def set_sample_rate(self, sr: float):
        sr = float(sr) if sr and math.isfinite(sr) and sr > 0 else 44100.0
        with self.lock:
            self.sample_rate = sr
            self.transport.sample_rate = sr
            self.hosted_instrument_cache.clear()
            self.rebuild()

    def attach(self, project: Project):
        with self.lock:
            self.project = project
            self.transport.tempo = project.tempo
            self.transport.beats_per_bar = project.beats_per_bar
            self.rebuild_tempo_map()
            self.rebuild()

    def rebuild_tempo_map(self):
        p = self.project
        if p is None:
            return
        if p.tempo_automation_enabled and p.tempo_points:
            self.transport.tempo_map = TempoMap(p.tempo_points, max(p.length_beats, p.content_end_beat() + 16))
        else:
            self.transport.tempo_map = None

    def _hosted_key(self, track: Track, name: str) -> str:
        return f"{track.id}|{name.lower()}|{int(round(self.sample_rate))}"

    def make_instrument(self, track: Track) -> Instrument:
        sr = self.sample_rate
        live_kit = (track.kind.is_step_editable and track.use_step_sequencer and
                    any(l.source is not SequencerLayerSource.plugin for l in track.sequencer_layers))
        target = track.plugin_target_id
        if not live_kit and target and target not in ("Built-in Analog", "Vital"):
            key = self._hosted_key(track, target)
            cached = self.hosted_instrument_cache.get(key)
            if cached is not None:
                return cached
            slot = next((s for s in track.external_plugin_slots if s.name == target or s.plugin_id == target), None)
            if slot is not None and self.external_instrument_factory is not None:
                try:
                    inst = self.external_instrument_factory(slot, sr)
                except Exception:
                    inst = None
                if inst is not None:
                    self.hosted_instrument_cache[key] = inst
                    return inst
        has_samples = any(l.sample_path for l in track.sequencer_layers)
        k = track.kind
        IK = InstrumentKind
        if k is IK.analog:
            return AnalogSynth(track.name, sr)
        if k is IK.guitar:
            return GuitarInstrument(sr)
        if k in (IK.drums, IK.sequencer, IK.bailaton):
            if has_samples:
                return SampleLayerDrumKit(track.name, track.drum_genre, track.sequencer_layers, sr)
            return DrumKit(track.name, track.drum_genre, sr)
        if k in (IK.indianPercussion, IK.bhangraDhol):
            base = IndianPercussion(sr)
            return SampleLayerHybridInstrument(track.name, base, track.sequencer_layers, sr) if has_samples else base
        if k is IK.bhangraArchitect:
            base = BhangraArchitectInstrument(sr)
            return SampleLayerHybridInstrument(track.name, base, track.sequencer_layers, sr) if has_samples else base
        if k is IK.guaracha2C:
            if has_samples:
                return SampleLayerDrumKit(track.name, DrumGenre.guaracha, track.sequencer_layers, sr)
            return DrumKit(track.name, DrumGenre.guaracha, sr)
        if k is IK.dubstepWrangler:
            if has_samples:
                return SampleLayerDrumKit(track.name, DrumGenre.dubstep, track.sequencer_layers, sr)
            return DrumKit(track.name, DrumGenre.dubstep, sr)
        if k is IK.oscillatron:
            return OscillatronInstrument(sr)
        if k is IK.lemmingBass:
            return LemmingBassInstrument(sr)
        return SilenceInstrument()

    def reset_hosted_instrument(self, track: Track, plugin_name: str | None = None):
        prefix = f"{track.id}|"
        with self.lock:
            if plugin_name:
                self.hosted_instrument_cache.pop(self._hosted_key(track, plugin_name), None)
            else:
                for k in [k for k in self.hosted_instrument_cache if k.startswith(prefix)]:
                    del self.hosted_instrument_cache[k]

    def rebuild(self):
        """Recreate instruments + FX chains for every track (structure changed)."""
        self._load_plugin_factories()
        with self.lock:
            p = self.project
            if p is None:
                return
            valid = set()
            for t in p.tracks:
                if t.plugin_target_id and t.plugin_target_id not in ("Built-in Analog", "Vital"):
                    valid.add(self._hosted_key(t, t.plugin_target_id))
            self.hosted_instrument_cache = {k: v for k, v in self.hosted_instrument_cache.items() if k in valid}
            old_states = self.states
            self.states = {}
            for t in p.tracks:
                inst = self.make_instrument(t)
                st = TrackRenderState(t, inst)
                prev = old_states.get(t.id)
                if prev is not None:
                    # Keep DSP state of unchanged inserts (no tail clicks on rebuild).
                    st.effect_models, st.effects = prev.effect_models, prev.effects
                    st.clip_fx = prev.clip_fx
                st.rebuild_effects(self.sample_rate, self.external_effect_factory)
                self.states[t.id] = st
            self._compute_order()
            old_ret = self.return_states
            self.return_states = {}
            for b in p.return_buses:
                rs = old_ret.get(b.id)
                if rs is None or rs.bus is not b:
                    rs = ReturnRenderState(b, self.sample_rate)
                else:
                    rs.rebuild_effects(self.sample_rate)
                self.return_states[b.id] = rs
            self._apply_project_key()

    def refresh_devices(self, track: Track | None = None):
        """Rebuild FX chains only (after add/remove/reorder) without touching instruments."""
        with self.lock:
            targets = [self.states.get(track.id)] if track else list(self.states.values())
            for st in targets:
                if st is not None:
                    st.rebuild_effects(self.sample_rate, self.external_effect_factory)
            for rs in self.return_states.values():
                rs.rebuild_effects(self.sample_rate)
            self._compute_order()
            self._apply_project_key()

    def _apply_project_key(self):
        p = self.project
        if p is None:
            return
        for st in self.states.values():
            for fx in st.effects:
                if isinstance(fx, TuneEffect):
                    fx.set_key(p.key_root, p.scale.intervals)

    def _compute_order(self):
        """Sidechain sources first, otherwise project order."""
        p = self.project
        states = [self.states[t.id] for t in p.tracks if t.id in self.states] if p else []
        deps: dict[uuid.UUID, set] = {}
        for st in states:
            deps[st.track.id] = {m.sidechain_input_track_id for m in st.track.devices
                                 if m.sidechain_enabled and m.sidechain_input_track_id in self.states}
        ordered, seen = [], set()

        def visit(st, stack=()):
            tid = st.track.id
            if tid in seen or tid in stack:
                return
            for d in deps.get(tid, ()):
                visit(self.states[d], stack + (tid,))
            seen.add(tid)
            ordered.append(st)

        for st in states:
            visit(st)
        self.order = ordered

    # -------------------------------------------------------------- metering / live access

    def meter_peak(self, track: Track) -> float:
        st = self.states.get(track.id)
        return st.meter_peak if st else 0.0

    def meter_is_clipping(self, track: Track) -> bool:
        return self.meter_peak(track) >= 0.985

    def return_meter_peak(self, bus: ReturnBus) -> float:
        rs = self.return_states.get(bus.id)
        return rs.meter_peak if rs else 0.0

    def live_instrument(self, track: Track) -> Instrument | None:
        st = self.states.get(track.id)
        return st.instrument if st else None

    def live_effects(self, track: Track) -> list[AudioEffect]:
        st = self.states.get(track.id)
        return list(st.effects) if st else []

    def live_node(self, track: Track, node_id: str):
        st = self.states.get(track.id)
        return st.nodes.get(node_id) if st else None

    def live_stock_analog(self, track: Track):
        from ..dsp.instruments import StockAnalogPatchable
        inst = self.live_instrument(track)
        if isinstance(inst, StockAnalogPatchable):
            return inst
        base = getattr(inst, "base", None)
        return base if isinstance(base, StockAnalogPatchable) else None

    # -------------------------------------------------------------- live notes

    def send_note(self, track: Track, note: int, velocity: float, on: bool, channel: int = 0):
        with self.lock:
            st = self.states.get(track.id)
            if st is None:
                return
            if on:
                st.instrument.note_on(note, velocity, channel)
            else:
                st.instrument.note_off(note, channel)

    def audition(self, track: Track, note: int, on: bool):
        self.send_note(track, note, 0.9, on)

    def send_pitch_bend(self, track: Track, value: float, channel: int, range_semitones: int):
        with self.lock:
            st = self.states.get(track.id)
            if st:
                st.instrument.pitch_bend(value, channel, range_semitones)

    def send_pressure(self, track: Track, value: float, note: int | None, channel: int):
        with self.lock:
            st = self.states.get(track.id)
            if st:
                st.instrument.pressure(value, note, channel)

    def send_timbre(self, track: Track, value: float, channel: int):
        with self.lock:
            st = self.states.get(track.id)
            if st:
                st.instrument.timbre(value, channel)

    def all_notes_off(self):
        with self.lock:
            for st in self.states.values():
                st.instrument.all_notes_off()
                st.pending_offs.clear()
                st.last_step_notes.clear()
                st.last_step_index = -1

    def reset_step_sequencer_state(self, track: Track):
        with self.lock:
            st = self.states.get(track.id)
            if st is None:
                self.all_notes_off()
                return
            st.instrument.all_notes_off()
            st.pending_offs.clear()
            st.last_step_notes.clear()
            st.last_step_index = -1

    # -------------------------------------------------------------- transport helpers

    @property
    def current_beat(self) -> float:
        t = self.transport
        return t.wall_clock_beat() if t.is_playing else t.play_start_beat

    def set_current_beat(self, beat: float):
        with self.lock:
            self.transport.set_beat(beat)
            for st in self.states.values():
                st.last_step_index = -1

    def current_tempo(self, beat: float) -> float:
        return self.transport.bpm_at(beat)

    def start_count_in_click(self, beats: int, tempo: float):
        self._count_in_beats = max(1, beats)
        self._count_in_tempo = max(20.0, tempo)
        self._count_in_start = time.perf_counter()

    def stop_count_in_click(self):
        self._count_in_start = None

    @property
    def is_count_in_clicking(self) -> bool:
        if self._count_in_start is None:
            return False
        secs = max(1, self._count_in_beats) * 60.0 / max(20.0, self._count_in_tempo)
        return time.perf_counter() - self._count_in_start < secs

    # -------------------------------------------------------------- MIDI planning (ports midiEffectPlan etc.)

    def _playable(self, note: int, track: Track, project: Project) -> int:
        return project.snap(note) if track.kind.snaps_pitch else note

    def _midi_plan(self, base: int, velocity: float, length: float, track: Track, project: Project):
        pitches = [self._playable(base, track, project)]
        vel = max(0.0, min(1.0, velocity))
        ln = max(0.02, length)
        for d in track.devices:
            if d.bypassed:
                continue
            k, pr = d.kind, d.params
            if k is DeviceKind.pitch:
                semis = int(round(pr.get("transpose", 0))) + 12 * int(round(pr.get("octave", 0)))
                pitches = [max(0, min(127, p + semis)) for p in pitches]
            elif k in (DeviceKind.tune, DeviceKind.scale):
                if pr.get("amount", 1) >= 0.5:
                    pitches = [self._playable(p, track, project) for p in pitches]
            elif k is DeviceKind.velocity:
                gain = pr.get("gain", 1)
                comp = pr.get("compress", 0)
                vel = max(0.01, min(1.0, vel * gain))
                if comp > 0:
                    vel = vel * (1 - comp) + (0.72 + (vel - 0.72) * 0.45) * comp
            elif k is DeviceKind.noteLength:
                ln = max(pr.get("minimum", 0.08), ln * pr.get("gate", 0.9))
            elif k is DeviceKind.chord:
                root = pitches[0] if pitches else base
                chord = [root]
                if pr.get("third", 1) >= 0.5:
                    chord.append(root + 4)
                if pr.get("fifth", 1) >= 0.5:
                    chord.append(root + 7)
                if pr.get("seventh", 0) >= 0.5:
                    chord.append(root + 11)
                if pr.get("octave", 0) >= 0.5:
                    chord.append(root + 12)
                pitches = [max(0, min(127, p)) for p in chord]
            elif k is DeviceKind.random:
                if pr.get("chance", 0) > 0.001:
                    choices = max(1, int(round(pr.get("choices", 3))))
                    off = ((base * 1103515245 + choices * 12345) & 0x7FFFFFFF) % max(1, choices)
                    semis = [-12, -7, -5, 0, 5, 7, 12][min(6, off)]
                    pitches = [self._playable(max(0, min(127, p + semis)), track, project) for p in pitches]
            elif k is DeviceKind.bouncyNotes:
                root = pitches[0] if pitches else base
                bounce = list(pitches)
                if pr.get("fifth", 0) >= 0.5:
                    bounce.append(root + 7)
                if pr.get("octave", 0) >= 0.5:
                    bounce.append(root + 12)
                pitches = sorted({max(0, min(127, p)) for p in bounce})
        if not pitches:
            pitches = [self._playable(base, track, project)]
        return pitches, vel, ln

    @staticmethod
    def _arp(track: Track):
        for d in track.devices:
            if d.kind is DeviceKind.arpeggiator and not d.bypassed:
                return d
        return None

    def _arp_pitches(self, base: int, track: Track) -> list[int]:
        arp = self._arp(track)
        if arp is None:
            return [base]
        octs = max(1, min(4, int(round(arp.params.get("octaves", 2)))))
        return [max(0, min(127, base + o * 12)) for o in range(octs)] or [base]

    def _arp_step_pitches(self, base: int, layer: SequencerLayer, track: Track) -> list[int]:
        if layer.source in (SequencerLayerSource.builtIn, SequencerLayerSource.splice) or layer.sample_path:
            return [base]
        return self._arp_pitches(base, track)

    # Sample-accurate scheduling: instead of firing every note at frame 0 of the
    # block that contains it (macOS behaviour, up to one block early), events are
    # queued with frame offsets and the instrument renders in segments between them.

    def _frame(self, beat: float) -> int:
        b0, b1, n = self._blk
        if b1 <= b0:
            return 0
        # First sample at/after the event (matches the audio-clip renderer); epsilon absorbs FP noise.
        return max(0, min(n - 1, math.ceil((beat - b0) / (b1 - b0) * n - 1e-6)))

    def _schedule_clips(self, st: TrackRenderState, project: Project, b0: float, b1: float):
        track = st.track
        arp = self._arp(track)
        eps = 1e-9
        ev = st.events
        for clip in list(track.clips):
            if not clip.is_active:
                continue
            for note in list(clip.notes):
                abs_start = clip.start_beat + note.start
                note_end = abs_start + max(0.02, note.length)
                if not (note_end > b0 and abs_start < b1):
                    continue
                pitches, vel, ln = self._midi_plan(note.pitch, note.velocity, note.length, track, project)
                if arp is not None:
                    rate = max(0.03125, min(4.0, arp.params.get("rate", 0.25)))
                    gate = max(0.02, min(1.0, arp.params.get("gate", 0.45)))
                    step = max(0, int(math.floor(((max(abs_start, b0) - abs_start) / rate) + eps)))
                    while True:
                        tick = abs_start + step * rate
                        if tick >= b1 - eps or tick >= note_end - eps:
                            break
                        if tick >= b0 - eps:
                            pool = []
                            for p in pitches:
                                pool.extend(self._arp_pitches(p, track))
                            if not pool:
                                pool = pitches
                            pitch = pool[step % len(pool)]
                            length = min(rate * gate, note_end - tick)
                            if length > 0.001:
                                ev.append((self._frame(tick), 1, pitch, vel))
                                st.pending_offs.append((tick + length, pitch))
                        step += 1
                elif b0 <= abs_start < b1:
                    f = self._frame(abs_start)
                    for p in pitches:
                        ev.append((f, 1, p, vel))
                        st.pending_offs.append((abs_start + ln, p))

    def _schedule_steps(self, st: TrackRenderState, project: Project, b0: float, b1: float):
        track = st.track
        pattern = track.step_pattern
        ev = st.events
        if not pattern.has_any_hits:
            for old in st.last_step_notes:
                st.instrument.note_off(old)
            st.instrument.all_notes_off()
            st.pending_offs.clear()
            st.last_step_notes = []
            st.last_step_index = -1
            return
        step_len = 1.0 / pattern.steps_per_beat
        if pattern.step_count * step_len <= 0:
            return
        b = math.ceil(b0 / step_len - 1e-9) * step_len
        while b < b1:
            idx = int(round(b / step_len)) % pattern.step_count
            if idx != st.last_step_index:
                f = self._frame(b)
                for old in st.last_step_notes:
                    ev.append((f, 0, old, 0.0))
                step = pattern.steps[idx]
                played: list[int] = []
                for lane_note in step.active_notes:
                    layer = track.sequencer_layer_for(lane_note)
                    if layer is not None:
                        pitches, vel, _ = self._midi_plan(layer.playback_note(project),
                                                          layer.playback_velocity(step.velocity), step_len, track,
                                                          project)
                        for p in pitches:
                            for ap in self._arp_step_pitches(p, layer, track):
                                ev.append((f, 1, ap, vel))
                                played.append(ap)
                    else:
                        pitches, vel, _ = self._midi_plan(lane_note, step.velocity, step_len, track, project)
                        for p in pitches:
                            for ap in self._arp_pitches(p, track):
                                ev.append((f, 1, ap, vel))
                                played.append(ap)
                st.last_step_notes = played
                st.last_step_index = idx
            b += step_len

    def _render_instrument(self, st: TrackRenderState, n: int):
        """Render the source instrument, applying queued note events at their frame offsets."""
        inst, L, R = st.instrument, st.L, st.R
        ev = st.events
        if not ev:
            if not inst.render_stereo(L, R, n):
                inst.render(L, n)
                R[:n] = L[:n]
            return
        ev.sort(key=lambda e: (e[0], e[1]))
        pos = 0
        i = 0
        while i <= len(ev):
            upto = ev[i][0] if i < len(ev) else n
            if upto > pos:
                seg = upto - pos
                if not inst.render_stereo(L[pos:], R[pos:], seg):
                    inst.render(L[pos:], seg)
                    R[pos:upto] = L[pos:upto]
                pos = upto
            if i == len(ev):
                break
            f = ev[i][0]
            while i < len(ev) and ev[i][0] == f:
                _, on, pitch, vel = ev[i]
                if on:
                    inst.note_on(pitch, vel)
                else:
                    inst.note_off(pitch)
                i += 1
        st.events = []

    # -------------------------------------------------------------- rendering


    def _render_audio_clip(self, clip: AudioClip, L, R, n, beat0: float, st: TrackRenderState | None):
        if not self.transport.is_playing:
            return
        tempo = self.current_tempo(beat0)
        src = clip.active_samples
        if len(src) == 0:
            return
        end = clip.start_beat + clip.arrangement_length_beats(tempo)
        ratio = max(0.03125, min(32.0, clip.pitch_ratio))
        if clip.devices and st is not None:
            cl, cr = self._tmpL, self._tmpR
            cl[:n] = 0
            cr[:n] = 0
            K.k_render_audio_clip(cl, cr, n, src, clip.sample_rate, self.sample_rate, beat0, tempo, clip.start_beat,
                                  end, clip.trim_start_beats, clip.loop_enabled, ratio, clip.gain_linear)
            for d in clip.devices:
                if d.bypassed:
                    continue
                fx = st.clip_fx.get(d.id)
                if fx is None or fx.kind is not d.kind:
                    fx = make_effect_from_model(d, self.sample_rate)
                    st.clip_fx[d.id] = fx
                if d.mono:
                    K.k_mono_collapse(cl, cr, n)
                self._sync_effect(fx, d, tempo)
                fx.process(cl, cr, n)
            L[:n] += cl[:n]
            R[:n] += cr[:n]
            return
        K.k_render_audio_clip(L, R, n, src, clip.sample_rate, self.sample_rate, beat0, tempo, clip.start_beat, end,
                              clip.trim_start_beats, clip.loop_enabled, ratio, clip.gain_linear)

    @staticmethod
    def _sync_effect(fx: AudioEffect, model: DeviceModel, tempo: float):
        fx.bypassed = model.bypassed
        if fx.tempo_aware:
            fx.set_tempo(tempo)
        for k, v in model.params.items():
            fx.set_param(k, v)

    def _apply_device_automation(self, lanes, fx: AudioEffect, node_id: str, beat: float):
        for lane in lanes:
            if not lane.enabled or lane.node_id != node_id:
                continue
            v = lane.value_at(beat)
            if v is None:
                continue
            if lane.param_id == DEVICE_ON_PARAM:
                fx.bypassed = v < 0.5
            else:
                fx.set_param(lane.param_id, v)

    def _track_runs_effects(self, st: TrackRenderState) -> bool:
        t = st.track
        if t.frozen and t.bounced is not None:
            return False
        if self.playback_scope is PlaybackScope.stepSequencer and not (t.kind.is_step_editable and t.use_step_sequencer):
            return False
        return True

    def compute_latencies(self) -> int:
        """Recompute per-track/return path latency and M (called every block; plug-ins may
        change latency at runtime). Tracks are visited sidechain-sources-first."""
        if not self.pdc_enabled:
            for st in self.order:
                st.latency = 0
                st.sc_program_delay.clear()
                st.sc_key_delay.clear()
            for rs in self.return_states.values():
                rs.latency = 0
            self.pdc_samples = 0
            return 0
        for st in self.order:
            st.sc_program_delay.clear()
            st.sc_key_delay.clear()
            if not self._track_runs_effects(st):
                st.latency = 0
                continue
            u = 0 if st.track.kind is InstrumentKind.audio else node_latency(st.instrument)
            for model, fx in zip(st.effect_models, st.effects):
                sid = model.sidechain_input_track_id
                if model.sidechain_enabled and sid and fx.sidechain_capable and sid in self.states:
                    src = self.states[sid].latency
                    if src > u:
                        st.sc_program_delay[model.id] = src - u
                        u = src
                    elif u > src:
                        st.sc_key_delay[model.id] = u - src
            for fx in st.external_effects:
                u += node_latency(fx)
            st.latency = u
        for rs in self.return_states.values():
            rs.latency = sum(node_latency(fx) for _, fx in rs.effects)
        m = 0
        for st in self.order:
            m = max(m, st.latency)
            for send in st.track.sends:
                rs = self.return_states.get(send.return_bus_id)
                if rs is not None and send.amount > 0.0001:
                    m = max(m, st.latency + rs.latency)
        self.pdc_samples = m
        self.transport.pdc_seconds = m / self.sample_rate
        return m

    def _dev_beat(self, upstream: int, fallback: float) -> float:
        """Timeline beat of the audio currently reaching a device with `upstream` latency."""
        if not self.transport.is_playing or upstream <= 0:
            return fallback
        return self.transport.beat_at(self.sample_clock - upstream)

    @staticmethod
    def _delay(st: TrackRenderState, key) -> StereoDelay:
        d = st.pdc_delays.get(key)
        if d is None:
            d = StereoDelay()
            st.pdc_delays[key] = d
        return d

    def _render_track(self, st: TrackRenderState, project: Project, n: int, any_solo: bool):
        L, R = st.L, st.R
        track = st.track
        scope = self.playback_scope
        if scope is PlaybackScope.stepSequencer and not (track.kind.is_step_editable and track.use_step_sequencer):
            st.instrument.all_notes_off()
            st.pending_offs.clear()
            L[:n] = 0
            R[:n] = 0
            self._finish(st, project, n, run_effects=False, beat=0.0, any_solo=any_solo)
            return
        beat_now = 0.0
        if self.transport.is_playing:
            start = self.sample_clock
            b0 = self.transport.beat_at(start)
            b1 = self.transport.beat_at(start + n)
            beat_now = b0
            self._blk = (b0, b1, n)
            if st.pending_offs:
                keep = []
                for end, note in st.pending_offs:
                    if end <= b1:
                        st.events.append((self._frame(end), 0, note, 0.0))
                    else:
                        keep.append((end, note))
                st.pending_offs = keep
            if track.kind is not InstrumentKind.audio and not track.frozen:
                live_step = track.kind.is_step_editable and track.use_step_sequencer
                if scope is PlaybackScope.stepSequencer:
                    if live_step:
                        self._schedule_steps(st, project, b0, b1)
                elif scope in (PlaybackScope.arrangement, PlaybackScope.pianoRoll):
                    self._schedule_clips(st, project, b0, b1)
                else:
                    if live_step:
                        self._schedule_steps(st, project, b0, b1)
                    else:
                        self._schedule_clips(st, project, b0, b1)
        if track.automation_lanes:
            st.apply_automation(beat_now)
        if track.frozen and track.bounced is not None:
            st.events = []
            L[:n] = 0
            R[:n] = 0
            self._render_audio_clip(track.bounced, L, R, n, beat_now, None)
            self._finish(st, project, n, run_effects=False, beat=beat_now, any_solo=any_solo)
            return
        if track.kind is InstrumentKind.audio:
            st.events = []
            L[:n] = 0
            R[:n] = 0
            if scope is not PlaybackScope.stepSequencer:
                for clip in list(track.audio_clips):
                    if clip.is_active:
                        self._render_audio_clip(clip, L, R, n, beat_now, st)
        else:
            self._render_instrument(st, n)
        self._finish(st, project, n, run_effects=True, beat=beat_now, any_solo=any_solo)

    def _finish(self, st: TrackRenderState, project: Project, n: int, run_effects: bool, beat: float, any_solo: bool):
        L, R = st.L, st.R
        track = st.track
        tempo = self.current_tempo(beat)
        if run_effects:
            u = 0 if track.kind is InstrumentKind.audio else node_latency(st.instrument)
            for i, fx in enumerate(st.effects):
                model = st.effect_models[i] if i < len(st.effect_models) else None
                if model is not None:
                    pre = st.sc_program_delay.get(model.id, 0)
                    if pre:
                        # Align program with a later-arriving sidechain key (delay kept while bypassed).
                        self._delay(st, ("scp", model.id)).process(L, R, L, R, n, pre)
                        u += pre
                    self._sync_effect(fx, model, tempo)
                    self._apply_device_automation(track.automation_lanes, fx, model.node_id,
                                                  self._dev_beat(u, beat))
                if fx.bypassed:
                    continue
                if model is not None and model.sidechain_enabled and model.sidechain_input_track_id:
                    src = self.states.get(model.sidechain_input_track_id)
                    if src is not None and fx.sidechain_capable:
                        kd = st.sc_key_delay.get(model.id, 0)
                        if kd:
                            self._delay(st, ("sck", model.id)).process(src.L, src.R, self._scL, self._scR, n, kd)
                            fx.process_sidechain(L, R, self._scL, self._scR, n)
                        else:
                            fx.process_sidechain(L, R, src.L, src.R, n)
                        continue
                if model is not None and model.mono:
                    K.k_mono_collapse(L, R, n)
                fx.process(L, R, n)
            for slot, fx in zip(st.external_slots, st.external_effects):
                lat = node_latency(fx) if self.pdc_enabled else 0
                self._apply_device_automation(track.automation_lanes, fx, slot.node_id, self._dev_beat(u, beat))
                if not fx.bypassed:
                    fx.process(L, R, n)
                elif lat:
                    # Latency-preserving bypass: keep the path length constant so toggling
                    # a plug-in never shifts the track in time.
                    self._delay(st, ("byp", slot.id)).process(L, R, L, R, n, lat)
                u += lat
        group_vol, group_pan, group_audible = 1.0, 0.0, True
        if track.group_id is not None:
            group = project.group(track.group_id)
            if group is not None:
                if run_effects:
                    for d in group.devices:
                        key = uuid.UUID(int=d.id.int ^ track.id.int)
                        fx = self.group_fx.get(key)
                        if fx is None or fx.kind is not d.kind:
                            fx = make_effect_from_model(d, self.sample_rate)
                            self.group_fx[key] = fx
                        self._sync_effect(fx, d, tempo)
                        self._apply_device_automation(group.automation_lanes, fx, d.node_id,
                                                      self._dev_beat(st.latency, beat))
                        if d.bypassed or fx.bypassed:
                            continue
                        if d.mono:
                            K.k_mono_collapse(L, R, n)
                        fx.process(L, R, n)
                group_vol, group_pan, group_audible = group.volume, group.pan, not group.mute
        if self.solo_override is not None:
            audible = track.id == self.solo_override
        else:
            audible = (not track.mute) and group_audible and ((not any_solo) or track.solo)
        dry = 0.0 if track.output_mode is TrackOutputMode.sendsOnly else 1.0
        vol = track.volume * group_vol * (1.0 if audible else 0.0)
        pan = max(-1.0, min(1.0, track.pan + group_pan))
        width = max(0.0, min(2.0, track.stereo_width)) if track.pan_mode is PanMode.trueStereo else 1.0
        lg = vol * dry * ((1 - pan) if pan > 0 else 1.0) * width
        rg = vol * dry * ((1 + pan) if pan < 0 else 1.0) * width
        M = self.pdc_samples
        for send in track.sends:
            if send.amount <= 0.0001:
                continue
            rs = self.return_states.get(send.return_bus_id)
            if rs is None:
                continue
            g = send.amount
            sl = g if send.pre_fader else g * lg
            sr_ = g if send.pre_fader else g * rg
            if not audible and send.pre_fader is False:
                continue
            sd = M - rs.latency - st.latency
            if sd > 0 or ("send", rs.bus.id) in st.pdc_delays:
                self._delay(st, ("send", rs.bus.id)).process(L, R, self._tmpL, self._tmpR, n, max(0, sd))
                rs.busL[:n] += self._tmpL[:n] * sl
                rs.busR[:n] += self._tmpR[:n] * sr_
            else:
                rs.busL[:n] += L[:n] * sl
                rs.busR[:n] += R[:n] * sr_
        od = M - st.latency
        if od > 0 or "out" in st.pdc_delays:
            self._delay(st, "out").process(L, R, st.outL, st.outR, n, max(0, od))
            outL = st.outL[:n] * lg
            outR = st.outR[:n] * rg
        else:
            outL = L[:n] * lg
            outR = R[:n] * rg
        self._mixL[:n] += outL
        self._mixR[:n] += outR
        peak = float(max(np.max(np.abs(outL)) if n else 0.0, np.max(np.abs(outR)) if n else 0.0))
        st.meter_peak = st.meter_peak * 0.85 + peak * 0.15

    def _render_returns(self, n: int):
        for rs in self.return_states.values():
            L, R = rs.L, rs.R
            L[:n] = rs.busL[:n]
            R[:n] = rs.busR[:n]
            rs.busL[:n] = 0
            rs.busR[:n] = 0
            bus = rs.bus
            if bus.mute:
                rs.meter_peak *= 0.85
                continue
            for m, fx in rs.effects:
                self._sync_effect(fx, m, self.transport.tempo)
                if not fx.bypassed:
                    fx.process(L, R, n)
            lg = bus.volume * ((1 - bus.pan) if bus.pan > 0 else 1.0)
            rg = bus.volume * ((1 + bus.pan) if bus.pan < 0 else 1.0)
            oL = L[:n] * lg
            oR = R[:n] * rg
            self._mixL[:n] += oL
            self._mixR[:n] += oR
            peak = float(max(np.max(np.abs(oL)), np.max(np.abs(oR)))) if n else 0.0
            rs.meter_peak = rs.meter_peak * 0.85 + peak * 0.15

    def _render_metronome(self, n: int):
        if not self.metronome_enabled:
            return
        t = self.transport
        count_in = self.is_count_in_clicking
        if not t.is_playing and not count_in:
            return
        if not count_in and self._count_in_start is not None:
            self._count_in_start = None
        bpm = max(20.0, self.current_tempo(t.wall_clock_beat()) if t.is_playing else self._count_in_tempo)
        spb = 60.0 / bpm
        click_sec = min(0.070, spb * 0.45)
        beats = self._beats[:n]
        skip, pulled = False, 0.0
        if count_in and self._count_in_start is not None:
            now = time.perf_counter() - self._count_in_start
            beats[:] = (now + np.arange(n) / self.sample_rate) / spb
        else:
            c0 = self.sample_clock - self.pdc_samples  # click aligns with the compensated mix
            b0 = t.beat_at(c0)
            b1 = t.beat_at(c0 + n)
            if t.tempo_map is None:
                beats[:] = b0 + (b1 - b0) * (np.arange(n) / n)
            else:
                beats[:] = [t.beat_at(c0 + i) for i in range(n)]
        K.k_metronome(self._mixL, self._mixR, n, beats, click_sec, spb, t.beats_per_bar, self.metronome_volume,
                      skip, pulled)

    def render(self, n: int) -> tuple[np.ndarray, np.ndarray]:
        """Render `n` frames of the full mix. Returns views into internal buffers (copy if kept)."""
        n = min(n, MAX_FRAMES)
        t_start = time.perf_counter()
        with self.lock:
            self._mixL[:n] = 0
            self._mixR[:n] = 0
            project = self.project
            if project is not None:
                if self.transport.is_playing and self.transport.anchor_sample_time < 0:
                    self.transport.anchor_sample_time = self.sample_clock
                any_solo = any(t.solo for t in project.tracks)
                self.compute_latencies()
                for st in self.order:
                    self._render_track(st, project, n, any_solo)
                self._render_returns(n)
                self._render_metronome(n)
            self.sample_clock += n
            vol = self.master_volume
            if vol != 1.0:
                self._mixL[:n] *= vol
                self._mixR[:n] *= vol
            peak = float(max(np.max(np.abs(self._mixL[:n])), np.max(np.abs(self._mixR[:n])))) if n else 0.0
            self.master_peak = self.master_peak * 0.85 + peak * 0.15
            self.master_clipping = peak >= 0.985
        dt = time.perf_counter() - t_start
        budget = n / self.sample_rate
        self.cpu_load = self.cpu_load * 0.9 + (dt / budget if budget else 0.0) * 0.1
        return self._mixL[:n], self._mixR[:n]

    def render_offline_block(self, n: int) -> np.ndarray:
        L, R = self.render(n)
        return np.stack([L.copy(), R.copy()], axis=1)

    # -------------------------------------------------------------- plug-in state snapshot

    def snapshot_plugin_states(self):
        """Copy live VST3 state blobs into their slots so saves/offline renders see them."""
        with self.lock:
            for st in self.states.values():
                for slot, fx in zip(st.external_slots, st.external_effects):
                    getter = getattr(fx, "get_state", None)
                    if getter:
                        try:
                            slot.state = getter()
                        except Exception:
                            pass
                target = st.track.plugin_target_id
                getter = getattr(st.instrument, "get_state", None)
                if target and getter:
                    for slot in st.track.external_plugin_slots:
                        if slot.name == target or slot.plugin_id == target:
                            try:
                                slot.state = getter()
                            except Exception:
                                pass
