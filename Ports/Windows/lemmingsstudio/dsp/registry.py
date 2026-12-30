"""DeviceFactory port: DeviceKind → DSP node, default params, instrument param lists."""
from __future__ import annotations

from functools import lru_cache

from ..core.automation import ParamInfo
from ..core.devices import DeviceKind
from . import effects as E
from .base import AudioEffect
from .instruments import ANALOG_PARAMS, AnalogSynth, LEMMINGBASS_DEFAULTS, LEMMINGBASS_PARAMS, OSCILLATRON_DEFAULTS, \
    OSCILLATRON_PARAMS

K = DeviceKind


def make_effect(kind: DeviceKind) -> AudioEffect:
    """Mirror of DeviceFactory.make + StockDSPFactory.make (same case order)."""
    if kind is K.reverb:
        return E.ReverbEffect()
    if kind is K.delay:
        return E.DelayEffect()
    if kind is K.autoFilter:
        return E.AutoFilterEffect()
    if kind is K.eqEight:
        return E.EQEightEffect()
    if kind is K.compressor:
        return E.CompressorEffect()
    if kind is K.tune:
        return E.TuneEffect()
    if kind in E.MIDI_FX_SPECS:
        params, defaults = E.MIDI_FX_SPECS[kind]
        return E.MIDIUtilityEffect(kind, params, defaults)
    simple = {
        K.alignDelay: E.AlignDelayEffect,
        K.vinylDistortion: E.VinylPolishEffect,
        K.cabinet: E.CabinetEffect,
        K.autoPan: E.AutoPanEffect,
        K.beatRepeat: E.BeatRepeatEffect,
        K.looper: E.BeatRepeatEffect,
        K.fxArchitect: E.FXArchitectEffect,
        K.gate: E.GateEffect,
        K.glueCompressor: E.GlueBusCompressorEffect,
        K.limiter: E.LimiterEffect,
        K.drumBuss: E.DrumBussEffect,
        K.multibandDynamics: E.CompressorEffect,
        K.channelEQ: E.ChannelShaperEffect,
        K.eqThree: E.EQThreeEffect,
        K.redux: E.ReduxEffect,
        K.shaper: E.ShaperEffect,
        K.vocoder: E.VocoderEffect,
        K.utility: E.UtilityEffect,
        K.echo: E.DelayEffect,
        K.filterDelay: E.DelayEffect,
        K.grainDelay: E.DelayEffect,
        K.vectorDelay: E.DelayEffect,
        K.hybridReverb: E.ReverbEffect,
    }
    if kind in simple:
        fx = simple[kind]()
        fx.kind = kind
        return fx
    sat = {K.amp: 18, K.overdrive: 14, K.pedal: 10, K.dynamicTube: 8, K.saturator: 6, K.roar: 20}
    if kind in sat:
        return E.SaturatorEffect(kind, sat[kind])
    if kind in (K.chorusEnsemble, K.phaserFlanger, K.shifter):
        return E.ChorusFlangerEffect(kind)
    if kind in (K.erosion,):
        return E.ErosionNoiseEffect(kind)
    if kind in (K.resonators, K.corpus, K.spectralResonator):
        fx = E.ResonatorEffect()
        fx.kind = kind
        return fx
    if kind in (K.spectralTime, K.granulator):
        return E.StockCharacterEffect(kind)
    if kind in (K.lfo, K.envelopeFollower, K.spectrum, K.tuner):
        return E.AnalyzerUtilityEffect(kind)
    if kind in (K.audioEffectRack, K.instrumentRack, K.midiEffectRack, K.externalAudioEffect, K.externalInstrument,
                K.cvInstrument, K.cvTriggers):
        return E.RackPassThroughEffect(kind)
    if kind.role == "Audio Effect":
        return E.StockCharacterEffect(kind)
    fx = E.GenericUtilityEffect()
    fx.kind = kind
    return fx


def make_effect_from_model(model, sample_rate: float) -> AudioEffect:
    fx = make_effect(model.kind)
    fx.set_sample_rate(sample_rate)
    for k, v in model.params.items():
        fx.set_param(k, v)
    fx.bypassed = model.bypassed
    return fx


def builtin_instrument_params(kind: DeviceKind) -> list[ParamInfo]:
    if kind is K.oscillatron:
        from ..core.automation import P
        # DeviceFactory's rack view uses ±50 ct detune ranges for Oscillatron.
        out = []
        for p in OSCILLATRON_PARAMS:
            if p.id in ("osc2DetuneCents", "osc3DetuneCents"):
                out.append(P(p.id, p.name, -50, 50, "cent"))
            elif p.id == "cutoff":
                out.append(P("cutoff", "Cutoff", 40, 12000, "Hz", True))
            elif p.id == "release":
                out.append(P("release", "Release", 0.005, 4, "s"))
            elif p.id == "decay":
                out.append(P("decay", "Decay", 0.005, 2, "s"))
            else:
                out.append(p)
        return out
    if kind in (K.lemmingBass, K.bass):
        return LEMMINGBASS_PARAMS
    return ANALOG_PARAMS


@lru_cache(maxsize=None)
def _defaults_cached(kind: DeviceKind) -> tuple:
    if kind.is_builtin_track_instrument:
        params = builtin_instrument_params(kind)
        if kind is K.oscillatron:
            d = dict(OSCILLATRON_DEFAULTS)
        elif kind in (K.lemmingBass, K.bass):
            d = dict(LEMMINGBASS_DEFAULTS)
        else:
            synth = AnalogSynth(kind.value, 44100)
            d = {p.id: synth.get_param(p.id) for p in synth.automatable_params}
        for p in params:
            d.setdefault(p.id, p.min)
        return tuple(sorted((k, float(v)) for k, v in d.items()))
    fx = make_effect(kind)
    return tuple(sorted((p.id, float(fx.get_param(p.id))) for p in fx.automatable_params))


def default_params(kind: DeviceKind) -> dict[str, float]:
    return dict(_defaults_cached(kind))


def params_for_device(kind: DeviceKind) -> list[ParamInfo]:
    """ParamInfo list the rack/automation UI should show for a device row."""
    if kind.is_builtin_track_instrument:
        return builtin_instrument_params(kind)
    return make_effect(kind).automatable_params
