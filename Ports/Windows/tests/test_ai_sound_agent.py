"""Tests for ai/translation.py + ai/sound_agent.py (DeviceTranslationLayer / SoundAgent ports)."""
from __future__ import annotations

import json

import pytest

from lemmingsstudio.ai import translation as T
from lemmingsstudio.ai.llm import LLMBackend
from lemmingsstudio.ai.sound_agent import (
    BuiltinAnalogTarget, DescribeASound, GenericPluginTarget, HostedPluginTarget, InstrumentTarget,
    InstrumentTargetError, PluginParam, SoundAgent, SoundDesign, VitalTarget, extract_json,
    replicate_sonic_signature_prompt, sanitized_preset_name, scaled_value, sound_agent_system_prompt,
)
from lemmingsstudio.dsp.instruments import AnalogSynth

# --------------------------------------------------------------- names


@pytest.mark.parametrize("proposed,fallback,expected", [
    (None, "Create me an ’80s style synthwave pluck", "80s Synthwave Pluck"),
    (None, "make a dark ai bass", "Dark AI Bass"),
    ("  ", "Design a \"glassy\" bell, please!", "Glassy Bell Please"),
    ("warm rhodes keys", "ignored", "Warm Rhodes Keys"),
    (None, "create me a", "A"),
    (None, "   ", "Lemmings Patch"),
    (None, "one two three four five six seven eight nine ten", "One Two Three Four Five Six Seven Eight"),
])
def test_sanitized_preset_name(proposed, fallback, expected):
    assert sanitized_preset_name(proposed, fallback) == expected


@pytest.mark.parametrize("raw,expected", [
    ("serum2.filter_cutoff", "Filter Cutoff"),
    ("SERUM.Env1-Attack", "Env 1 Attack"),
    ("plugin.reso", "Filter Resonance"),
    ("osc_2_level", "Osc B Level"),
    ("volume", "Master Volume"),
    ("lfo1amp", "LFO 1 -> Amp Level"),
    ("polypohny", "Polyphony"),
    ("Something Else", "Something Else"),
])
def test_normalize_parameter_name(raw, expected):
    assert T.normalize_parameter_name(raw) == expected


# --------------------------------------------------------------- JSON


def test_extract_json_first_balanced_object():
    text = 'Sure! ```json\n{"presetName": "X", "params": {"cutoff": 0.4}} trailing {"b":1}'
    assert json.loads(extract_json(text)) == {"presetName": "X", "params": {"cutoff": 0.4}}
    assert extract_json("no braces here") is None
    assert extract_json("{ unbalanced") is None


def test_normalized_plugin_params_shapes():
    obj = {"params": [{"name": "filter_cutoff", "value": "35%"}, {"param": "Attack", "amount": 0.01}],
           "serum": {"reverb_mix": 0.2, "notes": 5}}
    out = T.normalized_plugin_params(obj)
    assert out["Filter Cutoff"] == pytest.approx(0.35)
    assert out["filter_cutoff"] == pytest.approx(0.35)
    assert out["Env 1 Attack"] == pytest.approx(0.01)
    assert out["Reverb Mix"] == pytest.approx(0.2)
    assert "notes" not in out
    # Flat object fallback when no preferred key exists.
    assert T.normalized_plugin_params({"cutoff": 1200})["Filter Cutoff"] == 1200


def test_carla_macro_params():
    out = T.carla_macro_params({"Filter Cutoff": 0.3, "macro_3": 0.9, "7": 0.1, "Attack": 0.2})
    assert out == {"7": 0.1, "macro_1": 0.2, "macro_2": 0.3, "macro_3": 0.9}


def test_fallback_macro_params():
    assert T.fallback_macro_params("wide supersaw pluck with reverb") == {
        "macro_1": 0.30, "macro_2": 0.18, "macro_3": 0.05, "macro_4": 0.22, "macro_5": 0.74, "macro_7": 0.32}
    assert T.fallback_macro_params("acid bass")["macro_2"] == 0.72


# --------------------------------------------------------------- prose parser


def test_prose_parser_rhodes():
    p = T.normalized_plugin_params_from_natural_language("Warm Rhodes electric piano with chorus and tremolo", "Serum 2")
    assert p["Osc B Semitone"] == 12.0
    assert p["Env 1 Attack"] == pytest.approx(0.006)
    assert p["Env 1 Decay"] == pytest.approx(0.56)
    assert p["Tremolo On"] == 1.0
    assert p["Osc A Unison"] == 1.0
    assert "Velocity -> Amp" not in p  # electric piano recipe skips it


def test_prose_parser_labelled_lines():
    text = ("Oscillator A: sine body\n"
            "Filter cutoff: 35%\n"
            "Macro 1 = 62\n"
            "Amp envelope: fast attack, medium decay, low sustain, medium release\n"
            "Reverb: subtle room")
    p = T.normalized_plugin_params_from_natural_language(text)
    assert p["Osc A WT Pos"] == 0.08 or "Osc A WT Pos" in p
    assert p["Macro 1"] == pytest.approx(0.62)
    assert p["Reverb On"] == 1.0


def test_value_near_attack_ms():
    assert T._value_near(["attack"], "attack 5 ms", T._MS) == pytest.approx(0.005)
    assert T._value_near(["sustain"], "sustain 40%", T._PERCENT) == pytest.approx(0.4)


def test_pluck_prompt_attack_5ms_and_guardrail():
    text = "Bright pluck\nattack 5 ms\ndecay 300 ms\nrelease 200 ms"
    p = T.normalized_plugin_params_from_natural_language(text, "Serum 2")
    # Serum static pluck recipe wins over the literal ms values (Swift order).
    assert p["Env 1 Attack"] == pytest.approx(0.014)
    T.repair_serum_musicality(p, text, "Serum 2")
    assert p["Env 1 Attack"] >= 0.012
    assert p["Env 1 Release"] >= 0.28
    assert p["Noise Level"] == 0.0


def test_prose_parser_gate():
    assert T.normalized_plugin_params_from_natural_language("hello there, how are you?") == {}


# --------------------------------------------------------------- repair caps


def test_repair_serum_musicality_caps():
    params = {"Env 1 Attack": 0.0, "Env 1 Decay": 0.01, "Reverb Mix": 0.9, "Delay Mix": 0.8,
              "Filter Resonance": 0.9, "Noise Level": 0.5}
    T.repair_serum_musicality(params, "short pluck", "Serum")
    assert params["Env 1 Attack"] == 0.012
    assert params["Env 1 Decay"] == 0.38
    assert params["Reverb Mix"] == 0.22
    assert params["Delay Mix"] == 0.16
    assert params["Filter Resonance"] == 0.22
    assert params["Noise Level"] == 0.0


def test_repair_festival_bass():
    params = {"Osc A Unison": 7.0, "Env 1 Release": 0.9, "Reverb Mix": 0.5}
    T.repair_serum_musicality(params, "Tiesto style epic festival bass", None)
    assert params["Osc A Unison"] == 3.0
    assert params["Env 1 Release"] == 0.16
    assert params["Reverb Mix"] == 0.06
    assert params["Mono"] == 1.0
    assert params["Portamento"] == 0.025


def test_repair_noop_when_not_synth_intent():
    params = {"x": 1.0}
    T.repair_serum_musicality(params, "hello world", None)
    assert params == {"x": 1.0}


def test_agent_sound_family():
    assert T.agent_sound_family("808 slide") == T.SUB808
    assert T.agent_sound_family("epic festival bass") == T.FESTIVAL_BASS
    assert T.agent_sound_family("rhodes") == T.ELECTRIC_PIANO
    assert T.agent_sound_family("piano chords") == T.KEYS
    assert T.agent_sound_family("lush pad") == T.PAD
    assert T.agent_sound_family("xyz") == T.GENERIC


def test_wavetable_caveat():
    assert T.wavetable_timbre_caveat("rhodes keys", "Serum 2").startswith("Heads-up")
    assert T.wavetable_timbre_caveat("pluck", "Serum 2") is None


# --------------------------------------------------------------- DescribeASound.local


def test_describe_local_rules():
    d = DescribeASound()
    r = d.local("warm rhodes")
    assert (r.osc1, r.osc2, r.decay, r.cutoff) == ("sine", "triangle", 0.52, 4200)
    b = d.local("808 sub drop")
    assert (b.osc1, b.sustain, b.cutoff, b.gain) == ("sine", 0.0, 300, 0.78)
    pad = d.local("dark lush pad")
    assert pad.attack == 0.65 and pad.cutoff == 900
    acid = d.local("acid squelch")
    assert acid.resonance == 0.78 and 900 <= acid.cutoff <= 2200
    sw = d.local("80s synthwave pluck")
    assert sw.osc2 == "square" and sw.detuneCents >= 9 and sw.decay >= 0.24
    thin = d.local("thin tight saw")
    assert thin.detuneCents == 2 and thin.osc2Mix <= 0.18
    keys = d.local("house chord keys")
    assert keys.osc1 == "square" and keys.release == 0.28


def test_describe_apply():
    base = DescribeASound().local("lead")
    out = DescribeASound().apply({"osc1": "square", "osc2": "bogus", "cutoff": "1234", "gain": 1}, base)
    assert out.osc1 == "square" and out.osc2 == base.osc2 and out.cutoff == 1234.0 and out.gain == 1.0


# --------------------------------------------------------------- SoundAgent


class _FakeClient:
    def __init__(self, reply=None, exc=None):
        self.reply, self.exc, self.calls = reply, exc, []

    def complete(self, system, user, json_only):
        self.calls.append((system, user, json_only))
        if self.exc:
            raise self.exc
        return self.reply


class _Target(InstrumentTarget):
    display_name = "Serum 2"

    @property
    def parameters(self):
        return [PluginParam("12", "Fil Cutoff", 0, 1), PluginParam("13", "Env1 Atk", 0, 1000)]


def test_system_prompt_contents():
    s = sound_agent_system_prompt("Serum 2", _Target().parameters)
    assert "driving Serum 2" in s
    assert "12 [Fil Cutoff] range 0.00…1.00" in s
    assert "13 [Env1 Atk] range 0.00…1000" in s
    assert T.SERUM_AGENT_PARAMETER_REFERENCE in s
    assert "(this target exposes no introspectable parameters" in sound_agent_system_prompt("X", [])


def test_agent_offline():
    d = SoundAgent(LLMBackend.offline()).design("warm pad", _Target())
    assert d.notes == "Offline heuristic patch." and d.analog is not None and d.preset_name == "Warm Pad"


def test_agent_json_path():
    reply = json.dumps({"presetName": "Neon Pluck", "notes": "ok", "params": {"filter_cutoff": 0.6}})
    client = _FakeClient(reply)
    d = SoundAgent(LLMBackend.claude("k"), client=client).design("synthwave pluck", _Target())
    assert client.calls[0][2] is True
    assert d.preset_name == "Neon Pluck"
    assert d.params["Filter Cutoff"] == pytest.approx(0.6)
    assert "Also parsed natural-language" in d.notes
    assert d.params["Env 1 Attack"] >= 0.012
    assert d.analog is None  # not a built-in target


def test_agent_prose_path():
    client = _FakeClient("Use a sine body with a tine layer. Chorus: subtle. Reverb: subtle room")
    d = SoundAgent(LLMBackend.claude("k"), client=client).design("make me a rhodes", _Target())
    assert d.notes.startswith("AI returned prose instead of JSON; parsed the user prompt and the AI prose as a Rhodes/electric-piano")
    assert "Heads-up" in d.notes
    assert d.analog is not None
    assert d.preset_name == "Rhodes"


def test_agent_error_falls_back():
    d = SoundAgent(LLMBackend.claude("k"), client=_FakeClient(exc=RuntimeError("boom"))).design("bass", _Target())
    assert d.notes == "Fell back to offline heuristic."


# --------------------------------------------------------------- targets


def test_builtin_analog_target_writes_device_model():
    from lemmingsstudio.core.devices import DeviceKind
    from lemmingsstudio.core.model import DeviceModel, InstrumentKind, Track

    synth = AnalogSynth("Analog")
    track = Track("Lead", InstrumentKind.analog)
    dev = DeviceModel(DeviceKind.analog)
    track.devices.append(dev)
    target = BuiltinAnalogTarget(synth, track)
    design = SoundDesign("P", analog=DescribeASound().local("lead"), params={"Filter Cutoff": 0.5, "reso": 0.3})
    msg = target.apply(design)
    assert "Applied “P”" in msg
    # 0..1 cutoff scaled onto 60..12000 Hz.
    assert synth.preset.cutoff == pytest.approx(60 + (12000 - 60) * 0.5)
    assert synth.preset.resonance == pytest.approx(0.3)
    assert dev.params["cutoff"] == pytest.approx(synth.preset.cutoff)
    assert dev.params["resonance"] == pytest.approx(0.3)
    with pytest.raises(InstrumentTargetError, match="produced no usable stock-synth parameters"):
        target.apply(SoundDesign("Q", params={"Nonsense Knob": 1.0}))


def test_vital_target(tmp_path):
    t = VitalTarget(preset_dir=tmp_path)
    msg = t.apply(SoundDesign("A/B", analog=DescribeASound().local("pad"), params={"osc_1_wave": 0.3}))
    data = json.loads((tmp_path / "A-B.vital").read_text())
    assert data["author"] == "Lemmings Studio" and data["settings"]["osc_1_wave"] == 0.3
    assert data["settings"]["polyphony"] == 8
    assert "Wrote Vital preset" in msg


def test_generic_target(tmp_path):
    t = GenericPluginTarget("Massive", str(tmp_path))
    t.apply(SoundDesign("Big", params={"b": 1.0, "a": 0.5}, notes="n"))
    body = (tmp_path / "Big.lemmings-sounddesign.md").read_text()
    assert "- a: 0.5\n- b: 1.0" in body and "- no built-in analog macro block" in body


class _Surface:
    def __init__(self, params):
        self._p = params
        self.values = {}

    def parameters(self):
        return self._p

    def set_value(self, id, value):
        self.values[id] = value


def test_hosted_target_alias_matching():
    surf = _Surface([("0", "MasterVol", 0, 1), ("1", "A WTPos", 0, 1), ("2", "Fil Cutoff", 0, 1),
                     ("3", "Env1 Atk", 0, 32), ("4", "Macro 3", 0, 1), ("5", "Verb Wet", 0, 100)])
    t = HostedPluginTarget("Serum", surf)
    design = SoundDesign("X", params={"Osc A WT Pos": 0.4, "filter_cutoff": 0.5, "Env 1 Attack": 0.5,
                                      "macro_3": 0.7, "Reverb Mix": 0.2, "Nope Knob": 0.3})
    msg = t.apply(design)
    assert surf.values["1"] == 0.4
    assert surf.values["2"] == 0.5
    assert surf.values["3"] == pytest.approx(16.0)
    assert surf.values["4"] == 0.7
    assert surf.values["5"] == pytest.approx(20.0)
    assert "Skipped unmatched knobs: Nope Knob" in msg


def test_hosted_target_no_match_raises():
    t = HostedPluginTarget("X", _Surface([("0", "Foo", 0, 1)]))
    with pytest.raises(InstrumentTargetError, match="Refusing to report false success"):
        t.apply(SoundDesign("Z", params={"qq": 1.0}))
    with pytest.raises(InstrumentTargetError):
        HostedPluginTarget("X", None).apply(SoundDesign())


def test_scaled_value():
    assert scaled_value(0.5, 0, 1) == 0.5
    assert scaled_value(0.5, 20, 20000) == pytest.approx(10010)
    assert scaled_value(5, 0, 1) == 1
    assert scaled_value(0.5, 0, 1.00005) == 0.5


def test_replicate_prompt():
    p = replicate_sonic_signature_prompt("Loop.wav", "Serum 2", 124.6, 8)
    assert p.startswith("Replicate the sonic signature of the reference audio clip “Loop.wav” on Serum 2.")
    assert "Detected tempo: 124 BPM. Clip length: 8.00 beats." in p
    assert "Tempo unknown." in replicate_sonic_signature_prompt("a", "b", None, 1)
