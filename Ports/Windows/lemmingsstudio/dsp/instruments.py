"""Built-in instruments. Port of Instruments/Instruments.swift + Instruments/Drums.swift."""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from enum import Enum

import numpy as np

from ..core.automation import P, ParamInfo
from ..core.model import DrumGenre, DrumVoiceID, SequencerLayer, SequencerLayerSource
from ..core.theory import midi_to_freq
from . import kernels as K
from .base import Instrument

WAVE = {"sine": 0, "triangle": 1, "saw": 2, "square": 3}


# ------------------------------------------------------------------ Analog synth

@dataclass
class AnalogPreset:
    osc1: str = "saw"
    osc2: str = "saw"
    osc2Mix: float = 0.5
    detuneCents: float = 8.0
    cutoff: float = 1800.0
    resonance: float = 0.25
    attack: float = 0.005
    decay: float = 0.15
    sustain: float = 0.7
    release: float = 0.3
    gain: float = 0.5

    def copy(self) -> "AnalogPreset":
        return AnalogPreset(**self.__dict__)


ANALOG_PARAMS = [
    P("cutoff", "Cutoff", 60, 12000, "Hz", True), P("resonance", "Resonance", 0, 0.98),
    P("attack", "Attack", 0.001, 2, "s"), P("decay", "Decay", 0.005, 2, "s"), P("sustain", "Sustain", 0, 1),
    P("release", "Release", 0.01, 3, "s"), P("detuneCents", "Detune", 0, 30, "ct"), P("osc2Mix", "Osc2 Mix", 0, 1),
    P("gain", "Gain", 0, 1),
]


class _Voice:
    __slots__ = ("note", "velocity", "ph", "env", "flt", "extra")

    def __init__(self, oscs: int = 2):
        self.note = -1
        self.velocity = 1.0
        self.ph = np.zeros(oscs)
        self.env = np.zeros(2)
        self.flt = np.zeros(2)
        self.extra = np.zeros(1)

    @property
    def active(self) -> bool:
        return self.env[0] != 0

    def gate_on(self):
        self.env[0] = 1

    def gate_off(self):
        if self.env[0] != 0:
            self.env[0] = 4


def _steal(voices: list[_Voice]) -> _Voice:
    for v in voices:
        if not v.active:
            return v
    return min(voices, key=lambda v: v.note)


class StockAnalogPatchable:
    """Surface the Sound Agent uses to patch stock synths."""

    stock_analog_display_name = "Stock Synth"

    @property
    def stock_analog_parameters(self) -> list[ParamInfo]:
        return self.automatable_params

    def apply_stock_analog_preset(self, preset: AnalogPreset) -> None:  # pragma: no cover
        pass

    def set_stock_analog_param(self, pid, v):
        self.set_param(pid, v)

    def get_stock_analog_param(self, pid):
        return self.get_param(pid)


class AnalogSynth(Instrument, StockAnalogPatchable):
    def __init__(self, name: str = "Analog", sample_rate: float = 44100.0, polyphony: int = 16):
        self.name = name
        self.stock_analog_display_name = name
        self.sr = float(sample_rate)
        self.preset = AnalogPreset()
        self.voices = [_Voice(2) for _ in range(polyphony)]
        self.bend = 0.0

    @property
    def automatable_params(self):
        return ANALOG_PARAMS

    def set_param(self, pid, v):
        if pid in ("cutoff", "resonance", "attack", "decay", "sustain", "release", "detuneCents", "osc2Mix", "gain"):
            setattr(self.preset, pid, float(v))

    def get_param(self, pid):
        return float(getattr(self.preset, pid, 0.0)) if pid in self.preset.__dict__ and pid not in ("osc1", "osc2") else 0.0

    def apply_stock_analog_preset(self, preset):
        self.preset = preset.copy()

    def note_on(self, note, velocity, channel=0):
        v = _steal(self.voices)
        v.note = int(note)
        v.velocity = float(velocity)
        v.ph[:] = 0
        v.flt[:] = 0
        v.env[1] = 0.0 if not v.active else v.env[1]
        v.gate_on()

    def note_off(self, note, channel=0):
        for v in self.voices:
            if v.note == note:
                v.gate_off()

    def all_notes_off(self):
        for v in self.voices:
            v.gate_off()

    def pitch_bend(self, value, channel=0, range_semitones=2):
        self.bend = max(-1.0, min(1.0, value)) * max(1, range_semitones)

    def render(self, out, n):
        out[:n] = 0.0
        p = self.preset
        detune = 2.0 ** (p.detuneCents / 1200.0)
        bend = 2.0 ** (self.bend / 12.0)
        w1, w2 = WAVE.get(p.osc1, 2), WAVE.get(p.osc2, 2)
        for v in self.voices:
            if v.active:
                K.k_analog_voice(out, n, v.ph, v.env, v.flt, self.sr, midi_to_freq(v.note) * bend, detune, w1, w2,
                                 float(p.osc2Mix), p.cutoff, p.resonance, p.attack, p.decay, p.sustain, p.release,
                                 float(p.gain), v.velocity)
        K.k_soft_clip_approx(out, n)


# ------------------------------------------------------------------ Guitar

class GuitarInstrument(Instrument):
    name = "Acoustic/Electric Guitar"

    def __init__(self, sample_rate: float):
        self.sr = float(sample_rate)
        self.brightness = 0.996
        self.strings: dict[int, tuple[np.ndarray, np.ndarray, list]] = {}

    def note_on(self, note, velocity, channel=0):
        length = max(2, int(self.sr / max(midi_to_freq(note), 1.0)))
        vel = max(0.2, velocity)
        buf = (np.random.uniform(-1, 1, length) * vel).astype(np.float64)
        st = np.array([0.0, float(length), 1.0])
        self.strings[int(note)] = (buf, st, [self.brightness])

    def note_off(self, note, channel=0):
        s = self.strings.get(int(note))
        if s:
            s[2][0] = 0.90

    def all_notes_off(self):
        for s in self.strings.values():
            s[2][0] = 0.90

    def render(self, out, n):
        out[:n] = 0.0
        dead = []
        for note, (buf, st, damp) in self.strings.items():
            if st[2] == 0:
                dead.append(note)
                continue
            K.k_karplus(out, n, buf, st, damp[0])
        for d in dead:
            del self.strings[d]


# ------------------------------------------------------------------ Indian percussion

class IndianStroke(Enum):
    na = 0
    tin = 1
    dha = 2
    ge = 3
    ta = 4
    dholThump = 5
    dholSlap = 6
    tablaBass = 7
    dholOpen = 8
    dholBass = 9
    dholakBass = 10
    dholakNa = 11


STROKE_DEFS = {
    IndianStroke.na: ([880, 1320, 1760], [1, 0.5, 0.3], 0.9990, 0.2, 0.985),
    IndianStroke.tin: ([1046, 1568], [1, 0.4], 0.9993, 0.15, 0.99),
    IndianStroke.dha: ([196, 392, 880], [1, 0.6, 0.4], 0.9994, 0.3, 0.98),
    IndianStroke.ge: ([110, 165], [1, 0.5], 0.9990, 0.1, 0.97),
    IndianStroke.ta: ([740, 1100], [1, 0.5], 0.9985, 0.4, 0.97),
    IndianStroke.dholThump: ([82, 120], [1, 0.5], 0.9992, 0.2, 0.96),
    IndianStroke.dholSlap: ([520, 900], [0.7, 0.5], 0.997, 0.8, 0.95),
    IndianStroke.tablaBass: ([98, 147], [1, 0.4], 0.9995, 0.15, 0.97),
    IndianStroke.dholOpen: ([155, 310, 620], [1, 0.55, 0.22], 0.9996, 0.18, 0.975),
    IndianStroke.dholBass: ([64, 92, 128], [1.0, 0.75, 0.35], 0.9997, 0.12, 0.965),
    IndianStroke.dholakBass: ([88, 132, 220], [1.0, 0.52, 0.22], 0.99945, 0.10, 0.972),
    IndianStroke.dholakNa: ([430, 860, 1290], [0.9, 0.45, 0.22], 0.9982, 0.55, 0.955),
}


def stroke_for_note(note: int) -> IndianStroke:
    strokes = list(IndianStroke)
    if 60 <= note < 60 + len(strokes):
        return strokes[note - 60]
    special = {45: IndianStroke.dholThump, 47: IndianStroke.dholSlap, 64: IndianStroke.ta, 72: IndianStroke.tin,
               76: IndianStroke.na}
    if note in special:
        return special[note]
    return strokes[((note % len(strokes)) + len(strokes)) % len(strokes)]


class IndianPercussion(Instrument):
    name = "Indian Percussion"

    def __init__(self, sample_rate: float):
        self.sr = float(sample_rate)
        self.hits: list[tuple] = []

    def trigger(self, stroke: IndianStroke, velocity: float = 1.0):
        freqs, amps, decay, namt, ndec = STROKE_DEFS[stroke]
        hit = (np.array(freqs, dtype=np.float64), np.array(amps, dtype=np.float64) * velocity,
               np.zeros(len(freqs)), np.array([1.0, 1.0, float(random.getrandbits(31))]), decay, namt, ndec)
        self.hits.append(hit)
        if len(self.hits) > 32:
            self.hits.pop(0)

    def note_on(self, note, velocity, channel=0):
        self.trigger(stroke_for_note(int(note)), velocity)

    def all_notes_off(self):
        self.hits.clear()

    def render(self, out, n):
        out[:n] = 0.0
        alive = []
        for h in self.hits:
            freqs, amps, phases, st, decay, namt, ndec = h
            K.k_indian_hit(out, n, freqs, amps, phases, st, self.sr, decay, namt, ndec)
            if st[0] > 1e-4 or st[1] > 1e-4:
                alive.append(h)
        self.hits = alive


@dataclass
class Groove:
    name: str
    bpm: int
    steps: list


S = IndianStroke
BHANGRA_GROOVES = [
    Groove("Chaal (classic)", 100, [S.dholBass, None, S.dholSlap, S.dholOpen, S.dholThump, None, S.dholakNa, None,
                                    S.dholBass, None, S.dholSlap, S.dholOpen, S.dholakBass, S.dholSlap, S.dholakNa, None]),
    Groove("Dhamaal (energetic)", 120, [S.dholBass, S.dholSlap, S.dholOpen, S.dholSlap, S.dholakBass, S.dholSlap,
                                        S.dholBass, S.dholakNa, S.dholBass, S.dholSlap, S.dholOpen, S.dholSlap,
                                        S.dholakBass, S.dholSlap, S.dholSlap, S.dholakNa]),
    Groove("Kaharva (8-beat)", 90, [S.dholakBass, None, S.dholakNa, S.na, S.tin, None, S.dholakNa, None,
                                    S.dholakBass, None, S.ge, S.na, S.tin, None, S.dholakNa, None]),
]

_BHANGRA_LABELS = ["Na / Chimta", "Tin / Tumbi", "Dha", "Ge / Bass", "Ta", "Dhol Thump", "Dhol Slap", "Tabla Bass",
                   "Dhol Open Ring", "Dhol Bass Head", "Dholak Bayan", "Dholak Na"]


def bhangra_layers() -> list[SequencerLayer]:
    layers = [SequencerLayer(lbl, SequencerLayerSource.builtIn, 60 + i) for i, lbl in enumerate(_BHANGRA_LABELS)]
    layers.append(SequencerLayer("Tumbi Pluck", SequencerLayerSource.synthesized, 84, velocity=0.82))
    layers.append(SequencerLayer("Algoza Reed", SequencerLayerSource.synthesized, 86, velocity=0.70))
    return layers


class BhangraArchitectInstrument(Instrument, StockAnalogPatchable):
    name = "Bhangra Architect"
    stock_analog_display_name = "Bhangra Architect"

    def __init__(self, sample_rate: float):
        self.sr = float(sample_rate)
        self.percussion = IndianPercussion(sample_rate)
        self.tumbi = AnalogSynth("Tumbi", sample_rate, 6)
        self.tumbi.preset = AnalogPreset("square", "saw", 0.18, 8, 4200, 0.22, 0.001, 0.08, 0.25, 0.07, 0.42)
        self.reed = AnalogSynth("Algoza Reed", sample_rate, 4)
        self.reed.preset = AnalogPreset("saw", "square", 0.25, 7, 2500, 0.35, 0.01, 0.18, 0.55, 0.12, 0.32)
        self._buf = np.zeros(4096, dtype=np.float32)

    @property
    def automatable_params(self):
        return self.tumbi.automatable_params

    def set_param(self, pid, v):
        self.tumbi.set_param(pid, v)
        self.reed.set_param(pid, v)

    def get_param(self, pid):
        return self.tumbi.get_param(pid)

    def apply_stock_analog_preset(self, preset):
        self.tumbi.preset = preset.copy()
        rp = preset.copy()
        rp.cutoff = max(900, min(7000, preset.cutoff * 0.85))
        rp.resonance = min(0.9, preset.resonance + 0.10)
        rp.gain = max(0.18, min(0.5, preset.gain * 0.75))
        self.reed.preset = rp

    def note_on(self, note, velocity, channel=0):
        if note == 84:
            self.tumbi.note_on(76, velocity)
        elif note == 86:
            self.reed.note_on(79, velocity)
        elif 87 <= note <= 108:
            self.tumbi.note_on(note, velocity)
        else:
            self.percussion.note_on(note, velocity)

    def note_off(self, note, channel=0):
        if note == 84:
            self.tumbi.note_off(76)
        elif note == 86:
            self.reed.note_off(79)
        else:
            self.tumbi.note_off(note)
            self.reed.note_off(note)

    def all_notes_off(self):
        self.percussion.all_notes_off()
        self.tumbi.all_notes_off()
        self.reed.all_notes_off()

    def render(self, out, n):
        if len(self._buf) < n:
            self._buf = np.zeros(n, dtype=np.float32)
        buf = self._buf
        self.percussion.render(out, n)
        self.tumbi.render(buf, n)
        out[:n] = np.tanh(out[:n] + buf[:n] * 0.9)
        self.reed.render(buf, n)
        out[:n] = np.tanh(out[:n] + buf[:n] * 0.65)


# ------------------------------------------------------------------ Oscillatron

OSCILLATRON_PARAMS = [
    P("osc1Level", "Osc 1", 0, 1), P("osc2Level", "Osc 2", 0, 1), P("osc3Level", "Osc 3", 0, 1), P("subLevel", "Sub", 0, 1),
    P("osc2DetuneCents", "Osc 2 Detune", -30, 30, "ct"), P("osc3DetuneCents", "Osc 3 Detune", -30, 30, "ct"),
    P("osc3Interval", "Osc 3 Interval", -12, 12, "st"), P("lemmingShape", "Lemming Shape", 0, 1),
    P("cutoff", "Cutoff", 60, 12000, "Hz", True), P("resonance", "Resonance", 0, 0.98),
    P("attack", "Attack", 0.001, 2, "s"), P("decay", "Decay", 0.005, 2, "s"), P("sustain", "Sustain", 0, 1),
    P("release", "Release", 0.01, 3, "s"), P("gain", "Gain", 0, 1),
]
OSCILLATRON_DEFAULTS = {
    "osc1Level": 0.95, "osc2Level": 0.72, "osc3Level": 0.48, "subLevel": 0.20, "osc2DetuneCents": 7,
    "osc3DetuneCents": -12, "osc3Interval": 7, "lemmingShape": 0.42, "cutoff": 3200, "resonance": 0.24,
    "attack": 0.004, "decay": 0.14, "sustain": 0.70, "release": 0.18, "gain": 0.48,
}
_OSC_ALIASES = {"osc2Mix": "osc2Level", "detuneCents": "osc2DetuneCents"}


class OscillatronInstrument(Instrument, StockAnalogPatchable):
    name = "Oscillatron"
    stock_analog_display_name = "Oscillatron"

    def __init__(self, sample_rate: float):
        self.sr = float(sample_rate)
        self.patch = {k: float(v) for k, v in OSCILLATRON_DEFAULTS.items()}
        self.voices = [_Voice(4) for _ in range(12)]
        self.shape_st = np.zeros(1)
        self.bend = 0.0

    @property
    def automatable_params(self):
        return OSCILLATRON_PARAMS

    def set_param(self, pid, v):
        pid = _OSC_ALIASES.get(pid, pid)
        if pid in self.patch:
            self.patch[pid] = float(v)

    def get_param(self, pid):
        return self.patch.get(_OSC_ALIASES.get(pid, pid), 0.0)

    def apply_stock_analog_preset(self, p):
        self.patch.update(osc1Level=0.90, osc2Level=p.osc2Mix, osc3Level=0.48, osc2DetuneCents=p.detuneCents,
                          cutoff=p.cutoff, resonance=p.resonance, attack=p.attack, decay=p.decay, sustain=p.sustain,
                          release=p.release, gain=p.gain)

    def note_on(self, note, velocity, channel=0):
        v = _steal(self.voices)
        v.note = int(note)
        v.velocity = float(velocity)
        v.ph[:] = 0
        v.flt[:] = 0
        v.gate_on()

    def note_off(self, note, channel=0):
        for v in self.voices:
            if v.note == note:
                v.gate_off()

    def all_notes_off(self):
        for v in self.voices:
            v.gate_off()

    def pitch_bend(self, value, channel=0, range_semitones=2):
        self.bend = max(-1.0, min(1.0, value)) * max(1, range_semitones)

    def render(self, out, n):
        out[:n] = 0.0
        p = self.patch
        bend = 2.0 ** (self.bend / 12.0)
        d2 = 2.0 ** (p["osc2DetuneCents"] / 1200.0)
        d3 = 2.0 ** ((p["osc3Interval"] + p["osc3DetuneCents"] / 100.0) / 12.0)
        shape = max(0.0, min(1.0, p["lemmingShape"]))
        for v in self.voices:
            if v.active:
                K.k_oscillatron_voice(out, n, v.ph, v.env, v.flt, self.shape_st, self.sr, midi_to_freq(v.note) * bend,
                                      d2, d3, p["osc1Level"], p["osc2Level"], p["osc3Level"], p["subLevel"], shape,
                                      p["cutoff"], p["resonance"], p["attack"], p["decay"], p["sustain"], p["release"],
                                      p["gain"], v.velocity)
        K.k_tanh_inplace(out, n)


# ------------------------------------------------------------------ LemmingBass

LEMMINGBASS_PARAMS = [
    P("wave", "Wave", 0, 1), P("sub", "Sub", 0, 1), P("cutoff", "Cutoff", 40, 5000, "Hz", True),
    P("resonance", "Resonance", 0, 0.98), P("attack", "Attack", 0.001, 1, "s"), P("decay", "Decay", 0.005, 2, "s"),
    P("sustain", "Sustain", 0, 1), P("release", "Release", 0.005, 2, "s"), P("punch", "Punch", 0, 1),
    P("drive", "Drive", 0, 1), P("gain", "Gain", 0, 1),
]
LEMMINGBASS_DEFAULTS = {"wave": 0.35, "sub": 0.55, "cutoff": 620, "resonance": 0.38, "attack": 0.0015, "decay": 0.22,
                        "sustain": 0.78, "release": 0.075, "punch": 0.48, "drive": 0.36, "gain": 0.82}


class LemmingBassInstrument(Instrument, StockAnalogPatchable):
    name = "LemmingBass"
    stock_analog_display_name = "LemmingBass"

    def __init__(self, sample_rate: float):
        self.sr = float(sample_rate)
        self.patch = {k: float(v) for k, v in LEMMINGBASS_DEFAULTS.items()}
        self.voice = _Voice(2)
        self.click = np.zeros(1)
        self.bend = 0.0

    @property
    def automatable_params(self):
        return LEMMINGBASS_PARAMS

    def set_param(self, pid, v):
        pid = "sub" if pid == "osc2Mix" else pid
        if pid in self.patch:
            self.patch[pid] = float(v)

    def get_param(self, pid):
        return self.patch.get("sub" if pid == "osc2Mix" else pid, 0.0)

    def apply_stock_analog_preset(self, p):
        self.patch.update(cutoff=p.cutoff, resonance=p.resonance, attack=p.attack, decay=p.decay, sustain=p.sustain,
                          release=p.release, sub=p.osc2Mix, gain=p.gain)

    def note_on(self, note, velocity, channel=0):
        v = self.voice
        v.note = int(note)
        v.velocity = float(velocity)
        v.ph[:] = 0
        v.flt[:] = 0
        self.click[0] = max(0.0, min(1.0, self.patch["punch"])) * velocity
        v.gate_on()

    def note_off(self, note, channel=0):
        if self.voice.note == note:
            self.voice.gate_off()

    def all_notes_off(self):
        self.voice.gate_off()

    def pitch_bend(self, value, channel=0, range_semitones=2):
        self.bend = max(-1.0, min(1.0, value)) * max(1, range_semitones)

    def render(self, out, n):
        v = self.voice
        if not v.active or v.note < 0:
            out[:n] = 0.0
            return
        p = self.patch
        base = midi_to_freq(v.note) * 2.0 ** (self.bend / 12.0)
        K.k_lemmingbass_voice(out, n, v.ph, v.env, v.flt, self.click, self.sr, base, max(0.0, min(1.0, p["wave"])),
                              p["sub"], 1.0 + max(0.0, min(1.0, p["drive"])) * 5.0, p["cutoff"], p["resonance"],
                              p["attack"], p["decay"], p["sustain"], p["release"], p["gain"], v.velocity)


class DubstepWranglerInstrument(Instrument, StockAnalogPatchable):
    name = "Dubstep Wrangler"
    stock_analog_display_name = "Dubstep Wrangler"

    def __init__(self, sample_rate: float):
        self.sr = float(sample_rate)
        self.bass = AnalogSynth("Dubstep Wrangler", sample_rate, 6)
        self.bass.preset = AnalogPreset("square", "saw", 0.85, -19, 900, 0.48, 0.002, 0.16, 0.72, 0.08, 0.62)
        self.st = np.zeros(1)

    @property
    def automatable_params(self):
        return self.bass.automatable_params

    def set_param(self, pid, v):
        self.bass.set_param(pid, v)

    def get_param(self, pid):
        return self.bass.get_param(pid)

    def apply_stock_analog_preset(self, p):
        self.bass.preset = p.copy()

    def note_on(self, note, velocity, channel=0):
        self.bass.note_on(note, velocity)

    def note_off(self, note, channel=0):
        self.bass.note_off(note)

    def all_notes_off(self):
        self.bass.all_notes_off()

    def pitch_bend(self, value, channel=0, range_semitones=2):
        self.bass.pitch_bend(value, channel, range_semitones)

    def render(self, out, n):
        self.bass.render(out, n)
        K.k_wobble(out, n, self.st, self.sr)


# ------------------------------------------------------------------ Drums

@dataclass
class DrumVoiceParams:
    tune: float = 1.0
    decay: float = 1.0
    tone: float = 1.0
    drive: float = 1.0
    level: float = 1.0


def kit_params(genre: DrumGenre) -> dict[DrumVoiceID, DrumVoiceParams]:
    p = {v: DrumVoiceParams() for v in DrumVoiceID}
    D, V, G = DrumVoiceParams, DrumVoiceID, DrumGenre
    if genre is G.lofi:
        p[V.kick] = D(0.9, 1.1, 0.7, 1.1, 0.9); p[V.snare] = D(0.95, 0.9, 0.6, 1.0, 0.7)
        p[V.closedHat] = D(0.85, 0.9, 0.55, 1.0, 0.5)
    elif genre is G.techHouse:
        p[V.kick] = D(1.0, 0.85, 1.0, 1.3, 1.0); p[V.clap] = D(1.0, 1.0, 1.1, 1.0, 0.8)
        p[V.closedHat] = D(1.1, 0.38, 0.72, 0.9, 0.34); p[V.openHat] = D(1.0, 0.30, 0.68, 0.85, 0.28)
    elif genre is G.slapHouse:
        p[V.kick] = D(0.95, 1.0, 1.0, 1.2, 1.0); p[V.sub808] = D(1.0, 1.4, 1.0, 1.4, 1.1)
        p[V.clap] = D(1.05, 1.0, 1.2, 1.0, 0.9)
    elif genre is G.edm:
        p[V.kick] = D(1.05, 0.8, 1.2, 1.5, 1.1); p[V.snare] = D(1.1, 1.1, 1.3, 1.1, 1.0)
        p[V.closedHat] = D(1.05, 0.32, 0.70, 0.9, 0.30); p[V.crash] = D(1.0, 0.42, 0.62, 0.75, 0.24)
    elif genre is G.guaracha:
        p[V.kick] = D(1.08, 0.52, 1.55, 1.75, 1.12); p[V.sub808] = D(1.22, 0.38, 1.1, 1.9, 0.85)
        p[V.clap] = D(1.18, 0.62, 1.45, 1.25, 0.92); p[V.rim] = D(1.45, 0.34, 1.75, 1.18, 0.84)
        p[V.closedHat] = D(1.32, 0.38, 1.1, 1.0, 0.46); p[V.openHat] = D(1.2, 0.32, 1.05, 0.95, 0.34)
    elif genre in (G.reggaeton332, G.moombah, G.moombahton, G.dembow):
        p[V.kick] = D(0.92, 0.82, 1.15, 1.35, 1.08); p[V.sub808] = D(0.78, 1.15, 0.9, 1.65, 0.9)
        p[V.snare] = D(1.06, 0.75, 1.22, 1.1, 0.82); p[V.clap] = D(1.02, 0.82, 1.2, 1.0, 0.84)
        p[V.rim] = D(1.1, 0.5, 1.35, 1.0, 0.62); p[V.closedHat] = D(1.0, 0.72, 1.15, 1.0, 0.56)
    elif genre is G.breakbeat:
        p[V.kick] = D(1.0, 0.9, 1.1, 1.2, 1.0); p[V.snare] = D(1.0, 1.0, 1.2, 1.3, 1.0)
        p[V.closedHat] = D(1.0, 0.8, 1.1, 1.0, 0.6)
    elif genre is G.dubstep:
        p[V.kick] = D(0.85, 0.95, 1.25, 1.7, 1.05); p[V.snare] = D(0.95, 1.05, 1.45, 1.45, 1.1)
        p[V.sub808] = D(0.62, 1.65, 0.82, 2.1, 1.0); p[V.closedHat] = D(1.1, 0.36, 0.7, 0.9, 0.32)
        p[V.rim] = D(0.85, 0.42, 1.2, 1.25, 0.55)
    elif genre is G.rock:
        p[V.kick] = D(0.82, 1.0, 0.95, 1.15, 1.0); p[V.snare] = D(0.92, 1.0, 1.05, 1.2, 0.98)
        p[V.tom] = D(0.72, 1.25, 0.9, 1.05, 0.85); p[V.crash] = D(0.86, 0.55, 0.62, 0.8, 0.34)
        p[V.ride] = D(0.9, 0.45, 0.64, 0.8, 0.3)
    elif genre is G.orchestral:
        p[V.kick] = D(0.62, 1.65, 0.78, 0.95, 0.95); p[V.snare] = D(1.2, 0.8, 1.05, 0.9, 0.72)
        p[V.tom] = D(0.55, 1.45, 0.74, 0.85, 0.82); p[V.crash] = D(0.72, 0.75, 0.58, 0.7, 0.32)
        p[V.ride] = D(0.78, 0.62, 0.62, 0.75, 0.28)
    return p


def kit_layers(genre: DrumGenre) -> list[SequencerLayer]:
    V, B, Y = DrumVoiceID, SequencerLayerSource.builtIn, SequencerLayerSource.synthesized
    G = DrumGenre
    L = lambda name, v, src=B: SequencerLayer(name, src, v.midi_note)  # noqa: E731
    if genre is G.techHouse:
        return [L("Punch Kick", V.kick), L("Layered Clap", V.clap), L("Tight Closed Hat", V.closedHat),
                L("Open Hat", V.openHat), L("Rim Tick", V.rim)]
    if genre is G.guaracha:
        return [L("Guaracha Knock Kick", V.kick), L("Zap Bass Shot", V.sub808, Y), L("Dry Snap Clap", V.clap),
                L("Wood Rim Bounce", V.rim), L("Needle Hat", V.closedHat), L("Short Open Hat", V.openHat)]
    if genre in (G.reggaeton332, G.moombah, G.moombahton, G.dembow):
        return [L("Bailaton Kick", V.kick), L("Sub Thump", V.sub808), L("Dembow Snare", V.snare),
                L("Palm Clap", V.clap), L("Rim Accent", V.rim), L("Shaker Hat", V.closedHat)]
    if genre is G.edm:
        return [L("Big Kick", V.kick), L("Snare", V.snare), L("Closed Hat", V.closedHat), L("Crash", V.crash),
                L("Tom Fill", V.tom)]
    if genre is G.lofi:
        return [L("Dusty Kick", V.kick), L("Soft Snare", V.snare), L("Loose Hat", V.closedHat), L("Rim", V.rim)]
    if genre is G.slapHouse:
        return [L("Sidechain Kick", V.kick), L("808 Bass", V.sub808), L("Clap", V.clap), L("Open Hat", V.openHat)]
    if genre is G.breakbeat:
        return [L("Break Kick", V.kick), L("Cracked Snare", V.snare), L("Hat Shuffle", V.closedHat), L("Ride", V.ride)]
    if genre is G.dubstep:
        return [L("Half-Time Kick", V.kick), L("Riot Snare", V.snare), L("Wobble Sub", V.sub808, Y),
                L("Tension Hat", V.closedHat), L("Metal Rim", V.rim)]
    if genre is G.rock:
        return [L("Rock Kick", V.kick), L("Rock Snare", V.snare), L("Closed Hat", V.closedHat), L("Rack Tom", V.tom),
                L("Crash", V.crash), L("Ride", V.ride)]
    return [L("Gran Cassa", V.kick), L("Concert Snare", V.snare), L("Timpani Hit", V.tom),
            L("Suspended Cymbal", V.crash), L("Piatti / Crash", V.ride)]


def _g(s: str) -> list[int]:
    return [int(c) for c in s.replace(" ", "")]


def groove(genre: DrumGenre) -> list[tuple[DrumVoiceID, list[int]]]:
    V, G = DrumVoiceID, DrumGenre
    table = {
        G.lofi: [(V.kick, "1000 0010 0010 0000"), (V.snare, "0000 1000 0000 1001"), (V.closedHat, "1011 1010 1011 1010")],
        G.techHouse: [(V.kick, "1000 1000 1000 1000"), (V.clap, "0000 1000 0000 1000"),
                      (V.closedHat, "0010 0010 0010 0010"), (V.openHat, "0000 0000 0000 0010")],
        G.slapHouse: [(V.kick, "1000 1000 1000 1000"), (V.sub808, "1000 0010 1000 0010"), (V.clap, "0000 1000 0000 1000"),
                      (V.openHat, "0010 0010 0010 0010")],
        G.edm: [(V.kick, "1000 1000 1000 1000"), (V.snare, "0000 1000 0000 1000"), (V.closedHat, "1111 1111 1111 1111"),
                (V.crash, "1000 0000 0000 0000")],
        G.guaracha: [(V.kick, "1001 1010 1001 1010"), (V.sub808, "0010 0010 0010 0010"), (V.clap, "0000 1000 0000 1000"),
                     (V.rim, "0100 0010 0100 0011"), (V.closedHat, "1010 1101 1010 1101"),
                     (V.openHat, "0000 0000 0000 0010")],
        G.reggaeton332: [(V.kick, "1001 0010 0100 1000"), (V.snare, "0000 1000 0000 1000"), (V.clap, "0000 1000 0000 1000"),
                         (V.closedHat, "1010 1010 1010 1010")],
        G.moombah: [(V.kick, "1000 1010 1000 1010"), (V.snare, "0001 0000 0001 0000"), (V.clap, "0000 1000 0000 1000"),
                    (V.rim, "0100 0010 0100 0010"), (V.closedHat, "1010 1110 1010 1110")],
        G.moombahton: [(V.kick, "1001 0010 1001 0010"), (V.sub808, "1000 0010 1000 0010"), (V.snare, "0000 1000 0000 1000"),
                       (V.closedHat, "1011 1010 1011 1010")],
        G.dembow: [(V.kick, "1001 0010 1001 0010"), (V.snare, "0000 1000 0000 1000"), (V.clap, "0000 1000 0000 1000"),
                   (V.rim, "0010 0001 0010 0001"), (V.closedHat, "1010 1010 1010 1010")],
        G.breakbeat: [(V.kick, "1000 0010 0010 0000"), (V.snare, "0000 1001 0100 1000"), (V.closedHat, "1010 1010 1010 1011")],
        G.dubstep: [(V.kick, "1000 0000 1000 0000"), (V.snare, "0000 1000 0000 1000"), (V.sub808, "1001 0010 1001 0100"),
                    (V.closedHat, "1010 0010 1010 0110"), (V.rim, "0001 0000 0001 0010")],
        G.rock: [(V.kick, "1000 0010 1000 0010"), (V.snare, "0000 1000 0000 1000"), (V.closedHat, "1111 1111 1111 1111"),
                 (V.tom, "0000 0000 0010 0100"), (V.crash, "1000 0000 0000 0000")],
        G.orchestral: [(V.kick, "1000 0000 1000 0000"), (V.snare, "0000 1000 0000 1010"), (V.tom, "1000 0010 1000 0100"),
                       (V.crash, "0000 0000 1000 0000"), (V.ride, "1000 1000 1000 1000")],
    }
    return [(v, _g(s)) for v, s in table[genre]]


VOICE_IDS = list(DrumVoiceID)


class DrumKit(Instrument):
    def __init__(self, name: str = "Drums", genre: DrumGenre = DrumGenre.techHouse, sample_rate: float = 44100.0):
        self.name = name
        self.sr = float(sample_rate)
        self._genre = genre
        self.params = kit_params(genre)
        self.master = 1.0
        self.voice_states = [np.zeros(5) for _ in range(24)]
        self.voice_info = [(0, DrumVoiceParams(), 1.0)] * 24
        self.next = 0
        self._params_info = [P("master", "Master", 0, 1.5)]
        for v in DrumVoiceID:
            self._params_info += [P(f"{v.value}_tune", f"{v.label} Tune", 0.5, 2),
                                  P(f"{v.value}_decay", f"{v.label} Decay", 0.2, 3),
                                  P(f"{v.value}_level", f"{v.label} Level", 0, 1.5)]

    @property
    def genre(self) -> DrumGenre:
        return self._genre

    @genre.setter
    def genre(self, g: DrumGenre) -> None:
        self._genre = g
        self.params = kit_params(g)

    def note_on(self, note, velocity, channel=0):
        v = DrumVoiceID.from_midi_note(int(note))
        if v is not None:
            self.hit(v, velocity)

    def hit(self, vid: DrumVoiceID, velocity: float):
        p = self.params.get(vid, DrumVoiceParams())
        st = self.voice_states[self.next]
        st[0] = 1.0
        st[1] = 0.0
        st[2] = 0.0
        st[3] = 0.0
        st[4] = float(random.getrandbits(31))
        self.voice_info[self.next] = (vid.value, p, float(velocity))
        self.next = (self.next + 1) % len(self.voice_states)

    def all_notes_off(self):
        for st in self.voice_states:
            st[0] = 0

    def render(self, out, n):
        out[:n] = 0.0
        for st, (vid, p, vel) in zip(self.voice_states, self.voice_info):
            if st[0] != 0:
                K.k_drum_voice(out, n, st, vid, p.tune, p.decay, p.tone, p.drive, p.level, vel, self.sr)
        K.k_drumkit_master(out, n, self.master)

    @property
    def automatable_params(self):
        return self._params_info

    def set_param(self, pid, v):
        if pid == "master":
            self.master = float(v)
            return
        parts = pid.split("_")
        if len(parts) != 2:
            return
        try:
            vid = DrumVoiceID(int(parts[0]))
        except ValueError:
            return
        pr = self.params.setdefault(vid, DrumVoiceParams())
        if parts[1] in ("tune", "decay", "level"):
            setattr(pr, parts[1], float(v))

    def get_param(self, pid):
        if pid == "master":
            return self.master
        parts = pid.split("_")
        if len(parts) != 2:
            return 0.0
        try:
            vid = DrumVoiceID(int(parts[0]))
        except ValueError:
            return 0.0
        return float(getattr(self.params.get(vid, DrumVoiceParams()), parts[1], 0.0))


# ------------------------------------------------------------------ Sample layers

_SAMPLE_CACHE: dict[tuple[str, int], np.ndarray] = {}


def load_mono_sample(path: str, target_sr: float | None = None) -> np.ndarray | None:
    """Decode a sample to mono float32 (cached). Resamples when target_sr differs."""
    key = (path, int(target_sr or 0))
    if key in _SAMPLE_CACHE:
        return _SAMPLE_CACHE[key]
    try:
        from ..audio.fileio import read_audio_mono
        data, sr = read_audio_mono(path)
    except Exception:
        return None
    if target_sr and sr and abs(sr - target_sr) > 1:
        from ..audio.fileio import resample_linear
        data = resample_linear(data, sr, target_sr)
    _SAMPLE_CACHE[key] = data
    return data


class _SampleLayered(Instrument):
    """One-shot sample lanes layered over a base instrument (SampleLayerDrumKit /
    SampleLayerHybridInstrument)."""

    def __init__(self, name: str, base: Instrument, layers: list[SequencerLayer], sample_rate: float, max_voices: int):
        self.name = name
        self.base = base
        self.sr = float(sample_rate)
        self.max_voices = max_voices
        self.layers: dict[int, tuple[np.ndarray, float]] = {}
        for layer in layers:
            if layer.sample_path:
                s = load_mono_sample(layer.sample_path, sample_rate)
                if s is not None and len(s):
                    self.layers[layer.note] = (s, layer.velocity)
        self.voices: list[list] = []  # [samples, pos, gain]

    @property
    def automatable_params(self):
        return self.base.automatable_params

    def set_param(self, pid, v):
        self.base.set_param(pid, v)

    def get_param(self, pid):
        return self.base.get_param(pid)

    def note_on(self, note, velocity, channel=0):
        layer = self.layers.get(int(note))
        if layer is not None:
            if len(self.voices) >= self.max_voices:
                self.voices.pop(0)
            self.voices.append([layer[0], 0, float(velocity) * layer[1]])
        else:
            self.base.note_on(note, velocity, channel)

    def note_off(self, note, channel=0):
        self.base.note_off(note, channel)

    def all_notes_off(self):
        self.voices.clear()
        self.base.all_notes_off()

    def pitch_bend(self, value, channel=0, range_semitones=2):
        self.base.pitch_bend(value, channel, range_semitones)

    def render(self, out, n):
        self.base.render(out, n)
        if not self.voices:
            return
        mix = np.zeros(n, dtype=np.float32)
        alive = []
        for v in self.voices:
            s, pos, g = v
            take = min(n, len(s) - pos)
            if take > 0:
                mix[:take] += s[pos:pos + take] * g
                v[1] = pos + take
            if v[1] < len(s):
                alive.append(v)
        self.voices = alive
        out[:n] = np.tanh(out[:n] + mix)


class SampleLayerDrumKit(_SampleLayered):
    def __init__(self, name, genre, layers, sample_rate):
        super().__init__(name, DrumKit(name, genre, sample_rate), layers, sample_rate, 32)

    @property
    def genre(self):
        return self.base.genre


class SampleLayerHybridInstrument(_SampleLayered):
    def __init__(self, name, base, layers, sample_rate):
        super().__init__(name, base, layers, sample_rate, 48)
