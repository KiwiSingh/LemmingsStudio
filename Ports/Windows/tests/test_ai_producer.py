"""AI producer (port of Generative/Agents.swift AIAssistant / AssistantExecutor)."""
from __future__ import annotations

import random

import pytest

from lemmingsstudio.ai import producer as P
from lemmingsstudio.ai.llm import LLMBackend, LLMError
from lemmingsstudio.core.devices import DeviceKind
from lemmingsstudio.core.model import Clip, ClipNote, DeviceModel, DrumGenre, DrumVoiceID, InstrumentKind, Project, Track
from lemmingsstudio.core.theory import ScaleLibrary


def make_project() -> Project:
    p = Project()
    p.tracks.append(Track("Lead", InstrumentKind.analog))
    p.tracks.append(Track("Bassline", InstrumentKind.lemmingBass))
    p.tracks.append(Track("Drums", InstrumentKind.drums))
    return p


class FakeClient:
    def __init__(self, reply: str | Exception):
        self.reply = reply
        self.calls: list[tuple[str, str, bool]] = []

    def complete(self, system: str, user: str, json_only: bool) -> str:
        self.calls.append((system, user, json_only))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


# MARK: prose / grid parsing

def test_bar_grid_prose_parsing():
    p = make_project()
    res = P.natural_language_fallback("write a bassline on the Bassline track", p, "Bar 1: C2 - - - | E2 - G2 -")
    assert res is not None
    assert res.ops[0] == {"op": "set_clip_length", "track": "Bassline", "clip": 0, "length": 16.0}  # default 4 bars
    assert res.ops[1]["op"] == "clear_clip"
    notes = res.ops[2]["notes"]
    assert [(n["pitch"], n["start"], n["length"], n["vel"]) for n in notes] == [
        (36, 0.0, 2.0, 0.92), (40, 2.0, 1.0, 0.84), (43, 3.0, 1.0, 0.74)]
    assert "parsed from the assistant's prose/grid" in res.text
    assert res.text.startswith("Created 4 bars of bassline on Bassline")


def test_grid_rests_multiple_bars_and_accidentals():
    p = make_project()
    text = "**Bar 2:** F#3 r Bb3 -\nBar 1: C4, D4, E4, F4\nbar 2: A4 A4 A4 A4"
    notes = P.parse_explicit_midi_notes(text, p, 2)
    got = [(n["pitch"], n["start"], n["length"]) for n in notes]
    assert got == [(60, 0.0, 1.0), (62, 1.0, 1.0), (64, 2.0, 1.0), (65, 3.0, 1.0),
                   (54, 4.0, 1.0), (58, 6.0, 2.0)]  # duplicate "bar 2" ignored


def test_token_helpers():
    assert P.midi_pitch("C4") == 60
    assert P.midi_pitch("c#4,") == 61
    assert P.midi_pitch("Bb-1") == 10
    assert P.midi_pitch("H2") is None
    assert P.is_hold_token("-") and P.is_hard_rest_token("rest")
    assert P.parse_bar_count("make 8 bars") == 8
    assert P.parse_bar_count("give me two bar loop") == 2
    assert P.parse_bar_number("Bar 12 | C2") == 12


def test_deterministic_chords_major_and_minor():
    p = make_project()
    res = P.natural_language_fallback("create 4 bars of chords", p, "sure!")
    assert res is not None and "deterministic fallback" in res.text
    assert res.ops[0]["track"] == "Lead"
    notes = res.ops[2]["notes"]
    assert len(notes) == 16
    bar0 = sorted(n["pitch"] for n in notes if n["start"] == 0.0)
    assert bar0 == [48, 52, 55, 60]  # C major I
    bar1 = sorted(n["pitch"] for n in notes if n["start"] == 4.0)
    assert bar1 == [55, 59, 62, 67]  # G (V)
    assert notes[0]["length"] == pytest.approx(3.875)

    p.key_root = 9
    p.scale = ScaleLibrary.naturalMinor
    minor = P.generate_chord_notes(1, p, bass_voicing=True)
    assert [n["pitch"] for n in minor] == [45, 52, 57, 60]  # A, E, A, C (minor third)


def test_bass_and_melody_generators():
    p = make_project()
    bass = P.generate_bass_line_notes(1, p)
    assert [(n["pitch"], n["start"]) for n in bass] == [(36, 0.0), (36, 1.0), (36, 2.0), (43, 3.0)]
    mel = P.generate_simple_melody_notes(1, p)
    assert len(mel) == 8 and mel[0]["pitch"] == 60 and mel[1]["pitch"] == 64


def test_fallback_ignores_non_music_requests():
    assert P.natural_language_fallback("make it louder", make_project(), "ok") is None


def test_resolve_track_name():
    p = make_project()
    assert P.resolve_requested_track_name("put it on the bass track", p) == "Bassline"
    assert P.resolve_requested_track_name("something", Project()) == "Track 1"


# MARK: JSON extraction / run

def test_json_op_extraction():
    text = 'Here you go:\n```json\n{"summary": "Faster", "ops": [{"op": "set_tempo", "bpm": 128}]}\n``` enjoy {'
    assert P.extract_json(text) == '{"summary": "Faster", "ops": [{"op": "set_tempo", "bpm": 128}]}'
    assert P.extract_json("no json") is None
    assert P.extract_json("{unclosed") is None
    obj = P.parse_plan(text)
    assert P.plan_ops(obj) == [{"op": "set_tempo", "bpm": 128}]
    assert P.plan_ops({"ops": [1, {"op": "x"}]}) == []


def test_run_with_json_plan():
    p = make_project()
    client = FakeClient('{"summary": "Tempo up", "ops": [{"op": "set_tempo", "bpm": 130}]}')
    res = P.AIAssistant(LLMBackend.claude("k"), client=client).run("faster", p)
    assert res.text == "Tempo up" and res.ops == [{"op": "set_tempo", "bpm": 130}]
    system, user, json_only = client.calls[0]
    assert system == P.SYSTEM_PROMPT and json_only is True
    assert user.startswith("PROJECT STATE:\ntempo=124 key=0 scale=Major (Ionian) bars=32\n")
    assert user.endswith("\n\nREQUEST:\nfaster")


def test_run_prose_reply_uses_fallback_and_unparseable():
    p = make_project()
    res = P.AIAssistant(LLMBackend.claude("k"), client=FakeClient("Bar 1: C2 - - - | E2 - G2 -")).run(
        "bassline on Bassline", p)
    assert len(res.ops) == 3 and res.ops[2]["notes"][0]["pitch"] == 36
    res2 = P.AIAssistant(LLMBackend.claude("k"), client=FakeClient("I can't")).run("louder please", p)
    assert res2.text == P.UNPARSEABLE_MESSAGE and res2.ops == []
    res3 = P.AIAssistant(LLMBackend.claude("k"), client=FakeClient('{"summary":"x","ops":[]}')).run("louder", p)
    assert res3.text == "x" and res3.ops == []


def test_run_offline_and_errors():
    p = make_project()
    res = P.AIAssistant(LLMBackend.offline()).run("4 bars of chords", p)
    assert res.text == P.OFFLINE_MESSAGE and res.ops == []
    fb = P.AIAssistant(LLMBackend.offline(), local_fallback=True).run("4 bars of chords", p)
    assert len(fb.ops) == 3
    with pytest.raises(LLMError):
        P.AIAssistant(LLMBackend.claude("k"), client=FakeClient(LLMError("boom"))).run("chords", p)
    fb2 = P.AIAssistant(LLMBackend.claude("k"), client=FakeClient(LLMError("boom")), local_fallback=True).run(
        "chords", p)
    assert fb2.ops
    assert P.assistant_error_line(LLMError("boom")) == "⚠️ boom"


def test_project_summary_format_and_semantic():
    p = make_project()
    p.tracks[0].clips.append(Clip("A", 4, 8, [ClipNote(60, 0, 1)]))
    p.tracks[0].devices.append(DeviceModel(DeviceKind.reverb))
    s = P.project_summary(p)
    assert 'track "Lead" kind=Analog Synth clip0(1n@4.0) devices=[Room Space]' in s
    assert 'track "Drums" kind=Drum Machine  devices=[]' in s
    assert "# LemmingsStudio Semantic Context" not in s
    assert "# LemmingsStudio Semantic Context" in P.project_summary(p, semantic_context=True)


# MARK: executor

class LiveNode:
    def __init__(self):
        self.params: dict[str, float] = {}

    def set_param(self, pid: str, v: float) -> None:
        self.params[pid] = v


def test_executor_ops_on_real_project():
    p = make_project()
    fb = P.natural_language_fallback("write a bassline on the Bassline track", p, "Bar 1: C2 - - - | E2 - G2 -")
    log = P.AssistantExecutor.apply(p, fb.ops)
    bass = p.tracks[1]
    assert len(bass.clips) == 1 and bass.clips[0].name == "AI Clip"
    assert bass.clips[0].length_beats == 16.0
    assert [n.pitch for n in bass.clips[0].notes] == [36, 40, 43]
    assert log == ["Clip length → 16.0 beats", "Cleared clip", "Added 3 notes to Bassline"]

    tempos: list[float] = []
    rebuilds: list[int] = []
    live = LiveNode()
    ops = [
        {"op": "set_tempo", "bpm": 126.7},
        {"op": "add_notes", "track": "lead", "clip": 0, "notes": [{"pitch": 72, "start": 15.5, "length": 2}]},
        {"op": "transpose", "track": "Lead", "semitones": -12},
        {"op": "quantize", "track": "Lead", "grid": 1},
        {"op": "set_automation", "track": "Lead", "param": "cutoff",
         "points": [{"beat": 8, "value": 6000}, {"beat": 0, "value": 400}]},
        {"op": "add_device", "track": "Lead", "device": "Reverb"},
        {"op": "add_device", "track": "Lead", "device": "Dynamics Compressor"},
        {"op": "set_param", "track": "Lead", "node": "0", "param": "mix", "value": 0.4},
        {"op": "set_drum_groove", "track": "Drums", "genre": "EDM"},
        {"op": "set_drum_groove", "track": "Lead", "genre": "EDM"},
        {"op": "humanize", "track": "Lead", "amount": 0.02},
        {"op": "bogus"},
    ]
    log = P.AssistantExecutor.apply(p, ops, live_node=lambda t, nid: live, on_tempo_changed=tempos.append,
                                    on_structure_changed=lambda: rebuilds.append(1), rng=random.Random(1))
    assert p.tempo == 126.7 and tempos == [126.7] and log[0] == "Tempo → 126"
    lead = p.tracks[0]
    clip = lead.clips[0]
    assert clip.length_beats == 18.0  # grown to ceil(17.5)
    assert clip.notes[0].pitch == 60
    assert abs(clip.notes[0].start - 16.0) <= 0.02 + 1e-9  # quantized (15.5 -> 16) then humanized
    assert "Quantized to 1.0" in log
    lane = lead.find_lane("instrument", "cutoff")
    assert lane is not None and [(pt.beat, pt.value) for pt in lane.points] == [(0, 400), (8, 6000)]
    assert "Automation: Lead.cutoff (2 pts)" in log
    assert [d.kind for d in lead.devices] == [DeviceKind.reverb, DeviceKind.compressor]
    assert "Added Room Space to Lead" in log
    assert lead.devices[0].params["mix"] == 0.4 and live.params == {"mix": 0.4}
    assert "Lead.mix = 0.4" in log
    assert rebuilds == [1]
    drums = p.tracks[2]
    assert drums.drum_genre is DrumGenre.edm and drums.use_step_sequencer
    assert drums.step_pattern.is_on(0, DrumVoiceID.kick.midi_note)
    assert drums.step_pattern.is_on(4, DrumVoiceID.snare.midi_note)
    assert "Drums groove → EDM" in log and "Lead groove → EDM" not in log
    kick_layer = drums.sequencer_layer_for(36)
    assert kick_layer is not None and kick_layer.steps[0] and kick_layer.steps[4] and not kick_layer.steps[1]
    assert log[-2] == "Humanized Lead" and log[-1] == "Skipped unknown op bogus"


def test_executor_track_by_index_and_missing():
    p = make_project()
    log = P.AssistantExecutor.apply(p, [{"op": "clear_clip", "track": "1"},
                                        {"op": "add_notes", "track": "2", "notes": [{"pitch": 38}]},
                                        {"op": "add_notes", "track": "Nope", "notes": []},
                                        {"op": "add_notes", "notes": [{"pitch": 50}]}])
    assert p.tracks[2].clips[0].notes[0].pitch == 38
    assert p.tracks[0].clips[0].notes[0].pitch == 50  # no track -> first track
    assert log == ["Added 1 notes to Drums", "Added 1 notes to Lead"]


def test_resolve_device_kind():
    assert P.resolve_device_kind("Room Space") is DeviceKind.reverb
    assert P.resolve_device_kind("Auto Filter") is DeviceKind.autoFilter
    assert P.resolve_device_kind("Tune") is DeviceKind.tune
    assert P.resolve_device_kind("tempo del") is DeviceKind.delay
    assert P.resolve_device_kind("zzz-nothing") is None
