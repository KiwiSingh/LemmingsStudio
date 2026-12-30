"""DeviceKind registry (port of the DeviceKind enum in Effects/Effects.swift).

Raw values are persisted in .lemmingsproject files — keep them byte-identical
with the macOS build.
"""
from __future__ import annotations

from enum import Enum


class DeviceKind(str, Enum):
    reverb = "Room Space"
    delay = "Tempo Delay"
    autoFilter = "Motion Filter"
    eqEight = "Eight-Band EQ"
    compressor = "Dynamics Compressor"
    tune = "Pitch Corrector"
    alignDelay = "Sample Align"
    analog = "Subtractive Synth"
    amp = "Drive Amp"
    arpeggiator = "Pattern Arp"
    audioEffectRack = "FX Rack"
    autoPan = "Motion Pan"
    bass = "Bass Synth"
    beatRepeat = "Beat Stutter"
    bouncyNotes = "Note Bounce"
    cabinet = "Speaker Cabinet"
    channelEQ = "Channel Shaper"
    chord = "Chord Builder"
    chorusEnsemble = "Chorus Ensemble"
    collision = "Modal Mallet"
    corpus = "Body Resonator"
    cvInstrument = "CV Instrument Bridge"
    cvTriggers = "CV Trigger Bridge"
    drift = "Analog Drift"
    drumBuss = "Drum Drive Bus"
    drumRack = "Drum Matrix"
    dsClap = "Synth Clap"
    dsClang = "Synth Clang"
    dsCymbal = "Synth Cymbal"
    dsHH = "Synth Hat"
    dsKick = "Synth Kick"
    dsSnare = "Synth Snare"
    dsTone = "Synth Tone"
    dynamicTube = "Tube Drive"
    echo = "Space Echo"
    fxArchitect = "FX Architect"
    electric = "Electric Keys"
    emit = "Particle Synth"
    envelopeFollower = "Envelope Tracker"
    eqThree = "Three-Band EQ"
    erosion = "Noise Erode"
    externalAudioEffect = "External FX Bridge"
    externalInstrument = "External Instrument Bridge"
    filterDelay = "Filtered Delay"
    gate = "Noise Gate"
    glueCompressor = "Bus Compressor"
    grainDelay = "Grain Echo"
    granulator = "Grain Cloud"
    hybridReverb = "Hybrid Space"
    impulse = "Percussion Pads"
    instrumentRack = "Instrument Layer Rack"
    lfo = "LFO"
    limiter = "Peak Limiter"
    looper = "Loop Recorder"
    meld = "Morph Synth"
    midiEffectRack = "MIDI Rack"
    multibandDynamics = "Multiband Processor"
    noteLength = "Note Gate Length"
    operatorSynth = "FM Matrix"
    overdrive = "Drive"
    pedal = "Stomp Box"
    phaserFlanger = "Phase Flange"
    pitch = "Pitch Tool"
    poli = "Poly Synth"
    random = "Note Randomizer"
    redux = "Bit Crusher"
    resonators = "Tuned Resonators"
    roar = "Multi-Drive"
    sampler = "Multisampler"
    saturator = "Saturation"
    scale = "Scale Mapper"
    shaper = "Mod Shaper"
    shifter = "Frequency Shifter"
    simpler = "Simple Sampler"
    spectralResonator = "Spectral Body"
    spectralTime = "Spectral Freeze"
    spectrum = "Spectrum Analyzer"
    tension = "String Modeler"
    treeTone = "Branch Tone"
    tuner = "Pitch Tuner"
    utility = "Gain Utility"
    vectorDelay = "Vector Echo"
    vectorFM = "Vector FM Synth"
    vectorGrain = "Vector Grain Synth"
    velocity = "Velocity Mapper"
    vinylDistortion = "Record Distortion"
    vocoder = "Voice Coder"
    wavetable = "Table Synth"
    bhangraArchitect = "Bhangra Architect"
    guaracha2C = "2C"
    bailaton = "Bailaton"
    oscillatron = "Oscillatron"
    lemmingBass = "LemmingBass"
    dubstepWrangler = "Dubstep Wrangler"

    @classmethod
    def from_raw(cls, raw: str, default: "DeviceKind | None" = None) -> "DeviceKind":
        try:
            return cls(raw)
        except ValueError:
            return default if default is not None else cls.reverb

    @property
    def is_naturally_stereo(self) -> bool:
        return self in _NATURALLY_STEREO

    @property
    def is_builtin_track_instrument(self) -> bool:
        return self in _BUILTIN_TRACK_INSTRUMENTS

    @property
    def role(self) -> str:
        if self in _MIDI_FX:
            return "MIDI Effect"
        if self in _INSTRUMENTS:
            return "Instrument"
        if self in (DeviceKind.audioEffectRack, DeviceKind.instrumentRack):
            return "Rack"
        if self in _BRIDGES:
            return "Bridge"
        if self in _ANALYZERS:
            return "Analyzer"
        if self is DeviceKind.dubstepWrangler:
            return "Generator"
        return "Audio Effect"

    @property
    def browser_category(self) -> str:
        for title, members in _CATEGORY_MEMBERS.items():
            if self in members:
                return title
        return "Audio Effects · Utility"

    @property
    def implementation_status(self) -> str:
        if self in (DeviceKind.audioEffectRack, DeviceKind.instrumentRack, DeviceKind.midiEffectRack):
            return "Rack shell"
        if self in _BRIDGES:
            return "Bridge target"
        if self in _ANALYZERS:
            return "Analyzer/control"
        return "Implemented"


K = DeviceKind

_NATURALLY_STEREO = {K.reverb, K.delay, K.echo, K.hybridReverb, K.chorusEnsemble, K.vectorDelay,
                     K.spectralTime, K.granulator, K.fxArchitect}

_INSTRUMENTS = {K.analog, K.bass, K.bhangraArchitect, K.collision, K.drift, K.drumRack, K.dsClap, K.dsClang,
                K.dsCymbal, K.dsHH, K.dsKick, K.dsSnare, K.dsTone, K.electric, K.emit, K.guaracha2C, K.bailaton,
                K.impulse, K.lemmingBass, K.meld, K.operatorSynth, K.oscillatron, K.poli, K.sampler, K.simpler,
                K.tension, K.treeTone, K.vectorFM, K.vectorGrain, K.wavetable}

_BUILTIN_TRACK_INSTRUMENTS = _INSTRUMENTS | {K.dubstepWrangler}

_MIDI_FX = {K.arpeggiator, K.bouncyNotes, K.chord, K.midiEffectRack, K.noteLength, K.pitch, K.random, K.scale,
            K.tune, K.velocity}
_BRIDGES = {K.cvInstrument, K.cvTriggers, K.externalAudioEffect, K.externalInstrument}
_ANALYZERS = {K.spectrum, K.tuner, K.envelopeFollower, K.lfo}

_CATEGORY_MEMBERS: dict[str, set] = {
    "Audio Effects · Utility": {K.alignDelay, K.utility},
    "Audio Effects · Modulation": {K.autoPan, K.chorusEnsemble, K.phaserFlanger, K.shifter},
    "Audio Effects · Delay / Loop": {K.beatRepeat, K.delay, K.echo, K.filterDelay, K.grainDelay, K.looper,
                                     K.spectralTime, K.vectorDelay},
    "Audio Effects · Texture / Resonance": {K.cabinet, K.corpus, K.erosion, K.redux, K.resonators,
                                            K.spectralResonator, K.vocoder, K.granulator},
    "Audio Effects · Drive / Color": {K.amp, K.drumBuss, K.dynamicTube, K.overdrive, K.pedal, K.roar,
                                      K.saturator, K.vinylDistortion},
    "Audio Effects · Filter / EQ": {K.autoFilter, K.channelEQ, K.eqEight, K.eqThree, K.fxArchitect, K.shaper},
    "Audio Effects · Dynamics": {K.compressor, K.gate, K.glueCompressor, K.limiter, K.multibandDynamics},
    "Audio Effects · Reverb": {K.hybridReverb, K.reverb},
    "MIDI Effects": {K.arpeggiator, K.bouncyNotes, K.chord, K.noteLength, K.pitch, K.random, K.scale, K.tune,
                     K.velocity},
    "Instruments": {K.analog, K.bass, K.bhangraArchitect, K.collision, K.drift, K.drumRack, K.electric, K.emit,
                    K.guaracha2C, K.bailaton, K.impulse, K.lemmingBass, K.meld, K.operatorSynth, K.oscillatron,
                    K.poli, K.sampler, K.simpler, K.tension, K.treeTone, K.vectorFM, K.vectorGrain, K.wavetable},
    "Racks": {K.audioEffectRack, K.instrumentRack, K.midiEffectRack},
    "External / CV Bridges": {K.cvInstrument, K.cvTriggers, K.externalAudioEffect, K.externalInstrument},
    "Analyzers / Modulators": {K.envelopeFollower, K.lfo, K.spectrum, K.tuner},
    "Drum Synths": {K.dsClap, K.dsClang, K.dsCymbal, K.dsHH, K.dsKick, K.dsSnare, K.dsTone},
    "Generators": {K.dubstepWrangler},
}

BROWSER_SECTION_ORDER = [
    "Audio Effects · Delay / Loop",
    "Audio Effects · Drive / Color",
    "Audio Effects · Dynamics",
    "Audio Effects · Filter / EQ",
    "Audio Effects · Modulation",
    "Audio Effects · Reverb",
    "Audio Effects · Texture / Resonance",
    "Audio Effects · Utility",
    "MIDI Effects",
    "Instruments",
    "Drum Synths",
    "Generators",
    "Racks",
    "Analyzers / Modulators",
    "External / CV Bridges",
]


def categorized_browser_sections() -> list[tuple[str, list[DeviceKind]]]:
    grouped: dict[str, list[DeviceKind]] = {}
    for k in DeviceKind:
        grouped.setdefault(k.browser_category, []).append(k)
    out = []
    for title in BROWSER_SECTION_ORDER:
        if title in grouped:
            out.append((title, sorted(grouped[title], key=lambda d: d.value.lower())))
    return out
