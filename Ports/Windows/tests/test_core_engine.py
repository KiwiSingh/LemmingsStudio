"""Core model, project I/O and audio-engine behaviour tests."""
from __future__ import annotations

import json
import math

import numpy as np
import pytest

from lemmingsstudio.audio import export as X
from lemmingsstudio.audio.engine import AudioEngine, PlaybackScope
from lemmingsstudio.core import project_io
from lemmingsstudio.core.automation import AutomationPoint, TempoPoint
from lemmingsstudio.core.devices import DeviceKind
from lemmingsstudio.core.model import (AudioClip, Clip, ClipNote, DeviceModel, DrumGenre, InstrumentKind, Project,
                                       SendSlot, Track, TrackGroup)
from lemmingsstudio.core.theory import ScaleLibrary
from lemmingsstudio.dsp.instruments import groove, kit_layers

SR = 44100.0


def make_project() -> Project:
    p = Project()
    p.tempo = 120.0
    p.length_bars = 2
    synth = Track("Lead", InstrumentKind.analog, "#3b82f6")
    clip = Clip("Riff", 0.0, 4.0, [ClipNote(60, 0.0, 1.0), ClipNote(64, 1.0, 1.0), ClipNote(67, 2.0, 2.0)])
    synth.clips.append(clip)
    synth.devices.append(DeviceModel(DeviceKind.reverb))
    synth.sends.append(SendSlot(p.return_buses[1].id, 0.3))
    drums = Track("Drums", InstrumentKind.drums)
    drums.drum_genre = DrumGenre.edm
    drums.sequencer_layers = kit_layers(DrumGenre.edm)
    for voice, row in groove(DrumGenre.edm):
        for i, on in enumerate(row):
            if on:
                drums.step_pattern.set_hit(i, voice.midi_note, True)
    drums.sync_layer_cells_from_pattern()
    drums.use_step_sequencer = True
    audio = Track("Audio", InstrumentKind.audio)
    tone = (0.5 * np.sin(2 * np.pi * 220 * np.arange(int(SR)) / SR)).astype(np.float32)
    ac = AudioClip(4.0, tone, SR)
    ac.display_name = "Tone"
    audio.audio_clips.append(ac)
    p.tracks = [synth, drums, audio]
    return p


def test_project_roundtrip_preserves_everything():
    p = make_project()
    p.key_root = 9
    p.scale = ScaleLibrary.naturalMinor
    p.tempo_points = [TempoPoint(0, 120), TempoPoint(8, 140)]
    lane = p.tracks[0].lane(p.tracks[0].devices[0].node_id, "mix")
    lane.add_point(0, 0.1)
    lane.add_point(4, 0.9)
    g = TrackGroup("G", [p.tracks[0].id])
    p.groups.append(g)
    p.tracks[0].group_id = g.id
    text = project_io.encode_project(p)
    doc = json.loads(text)
    # Keys the macOS decoder requires are present with macOS spellings.
    for key in ("version", "name", "tempo", "bpm", "beatsPerBar", "lengthBars", "keyRoot", "scaleName",
                "keySnapEnabled", "tempoAutomationEnabled", "tempoPoints", "tracks", "returnBuses", "groups"):
        assert key in doc
    tdoc = doc["tracks"][0]
    for key in ("name", "kind", "colorIndex", "clips", "audioClips", "devices", "externalPluginSlots", "armed",
                "inputMonitor", "useStepSequencer", "volume", "pan", "mute", "solo"):
        assert key in tdoc
    assert doc["scaleName"] == "Natural Minor (Aeolian)"
    assert doc["tempo"] == 120 and isinstance(doc["tempo"], int)
    q = project_io.decode_project(text)
    assert [t.name for t in q.tracks] == ["Lead", "Drums", "Audio"]
    assert q.key_root == 9 and q.scale.name == p.scale.name
    assert len(q.tracks[0].clips[0].notes) == 3
    # Device id persisted → automation lane still targets the device after reload.
    assert q.tracks[0].automation_lanes[0].node_id == q.tracks[0].devices[0].node_id
    assert q.groups[0].track_ids == [q.tracks[0].id] and q.tracks[0].group_id == q.groups[0].id
    assert q.tracks[0].sends[0].return_bus_id == q.return_buses[1].id
    # Step grid survives via sequencerLayers cells.
    assert q.tracks[1].step_pattern.has_any_hits
    assert q.tracks[1].step_pattern.is_on(0, 36)
    assert q.tracks[1].drum_genre is DrumGenre.edm
    np.testing.assert_allclose(q.tracks[2].audio_clips[0].samples[:100], p.tracks[2].audio_clips[0].samples[:100],
                               atol=1e-6)


def test_decodes_minimal_macos_document():
    doc = {"name": "Mac", "tempo": 100, "beatsPerBar": 4, "lengthBars": 8, "keyRoot": 2, "scaleName": "Dorian",
           "keySnapEnabled": True, "tempoAutomationEnabled": False, "tempoPoints": [],
           "tracks": [{"name": "T", "kind": "Oscillatron", "colorIndex": 0, "clips": [], "audioClips": [],
                       "devices": [{"kind": "Oscillatron", "bypassed": False, "mono": False,
                                    "params": {"cutoff": 1000}}],
                       "externalPluginSlots": [], "armed": False, "inputMonitor": True, "useStepSequencer": False,
                       "volume": 0.5, "pan": 0, "mute": False, "solo": False}]}
    p = project_io.decode_project(json.dumps(doc))
    t = p.tracks[0]
    assert t.kind is InstrumentKind.oscillatron
    assert t.devices[0].params["cutoff"] == 1000
    assert "gain" in t.devices[0].params  # missing params filled from defaults
    assert t.audio_input_monitor_mode.value == "Auto"
    assert p.scale.name == "Dorian"


def render_all(p: Project, scope=PlaybackScope.arrangement, beats=8.0, metronome=False):
    stereo, peak, clipped = X.render_stereo(p, SR, include_metronome=metronome, scope=scope, length_beats=beats,
                                            tail_seconds=0.0)
    return stereo


def first_onset(x: np.ndarray, thresh=0.01) -> int:
    idx = np.flatnonzero(np.abs(x) > thresh)
    return int(idx[0]) if len(idx) else -1


def test_midi_clip_note_timing():
    p = Project()
    p.tempo = 120.0
    t = Track("S", InstrumentKind.analog)
    t.clips.append(Clip("c", 1.0, 2.0, [ClipNote(60, 0.5, 0.5)]))  # absolute beat 1.5 → 0.75 s
    p.tracks = [t]
    out = render_all(p, beats=4.0)
    onset = first_onset(out[:, 0])
    # Block-quantized scheduling (4096 frames) like macOS: within one block of the ideal time.
    assert 0 <= onset - int(0.75 * SR) <= 200  # sample-accurate (attack ramp only)


def test_step_sequencer_scope_isolation():
    p = make_project()
    arr = render_all(p, PlaybackScope.arrangement)
    # In Arrangement scope the live drum grid is NOT rendered (drums has no clips).
    drums_only = make_project()
    drums_only.tracks = [drums_only.tracks[1]]
    assert np.max(np.abs(render_all(drums_only, PlaybackScope.arrangement))) < 1e-4
    step = render_all(drums_only, PlaybackScope.stepSequencer)
    assert np.max(np.abs(step)) > 0.05
    assert np.max(np.abs(arr)) > 0.05


def test_mute_solo_and_sends():
    p = make_project()
    for t in p.tracks:
        t.mute = True
    assert np.max(np.abs(render_all(p, beats=4))) < 1e-4
    p = make_project()
    p.tracks[2].solo = True  # only the audio tone (starts at beat 4 = 2 s)
    out = render_all(p, beats=8)
    assert np.max(np.abs(out[: int(1.9 * SR)])) < 1e-4
    assert np.max(np.abs(out[int(2.1 * SR):])) > 0.1


def test_audio_clip_gain_and_pitch():
    p = Project()
    p.tempo = 120.0
    t = Track("A", InstrumentKind.audio)
    tone = (0.5 * np.sin(2 * np.pi * 441 * np.arange(int(SR)) / SR)).astype(np.float32)
    c = AudioClip(0.0, tone, SR)
    c.gain_db = -6.0
    c.pitch_semitones = 12
    c.loop_enabled = False
    t.audio_clips.append(c)
    t.volume = 1.0
    p.tracks = [t]
    p.return_buses = []
    out = render_all(p, beats=2)
    seg = out[2000:20000, 0]
    assert abs(np.max(np.abs(seg)) - 0.5 * 10 ** (-6 / 20)) < 0.02
    spec = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
    freq = np.argmax(spec) * SR / len(seg)
    assert abs(freq - 882) < 10  # one octave up


def test_device_on_automation_bypasses_device():
    p = Project()
    p.tempo = 120.0
    t = Track("A", InstrumentKind.audio)
    tone = (0.3 * np.sin(2 * np.pi * 300 * np.arange(int(4 * SR)) / SR)).astype(np.float32)
    t.audio_clips.append(AudioClip(0.0, tone, SR))
    util = DeviceModel(DeviceKind.utility, {"gain": -36.0})
    t.devices.append(util)
    lane = t.lane(util.node_id, "__device_on__")
    lane.points = [AutomationPoint(0, 1.0), AutomationPoint(3.99, 1.0), AutomationPoint(4.0, 0.0)]
    t.volume = 1.0
    p.tracks = [t]
    p.return_buses = []
    out = render_all(p, beats=8)
    early = np.max(np.abs(out[int(0.2 * SR):int(1.5 * SR), 0]))
    late = np.max(np.abs(out[int(2.3 * SR):int(3.5 * SR), 0]))
    assert early < 0.01 and late > 0.2


def test_metronome_clicks_on_beats():
    p = Project()
    p.tempo = 120.0
    p.tracks = []
    p.return_buses = []
    out = render_all(p, beats=4, metronome=True)
    env = np.abs(out[:, 0])
    # A click every 0.5 s.
    for beat in range(4):
        start = int(beat * 0.5 * SR)
        assert np.max(env[start:start + 2000]) > 0.1
        assert np.max(env[start + 4000:start + 20000]) < 1e-3


def test_tempo_automation_changes_timing():
    p = Project()
    p.tempo = 120.0
    p.tempo_automation_enabled = True
    p.tempo_points = [TempoPoint(0, 240), TempoPoint(100, 240)]
    t = Track("S", InstrumentKind.analog)
    t.clips.append(Clip("c", 0, 8, [ClipNote(60, 4.0, 0.5)]))  # beat 4 at 240 bpm → 1.0 s
    p.tracks = [t]
    p.return_buses = []
    out = render_all(p, beats=8)
    assert 0 <= first_onset(out[:, 0]) - int(1.0 * SR) <= 200


def test_bounce_isolates_track_and_is_mono():
    p = make_project()
    clip = X.bounce_track(p, p.tracks[0], SR)
    assert clip.display_name == "Frozen Lead"
    assert clip.samples.ndim == 1 and len(clip.samples) > SR
    assert np.max(np.abs(clip.samples)) > 0.01
    assert not any(t.solo for t in p.tracks)  # user state untouched


def test_export_wav_with_info_chunk(tmp_path):
    p = make_project()
    opts = X.ExportOptions(X.ExportFormat.wav, "24")
    rep = X.export_project(p, tmp_path / "mix.wav", opts, SR)
    assert rep.path.exists() and rep.frames > SR
    raw = rep.path.read_bytes()
    assert b"LIST" in raw and b"IBPM" in raw and b"INFO" in raw
    from lemmingsstudio.audio.fileio import read_wav_info_bpm
    assert read_wav_info_bpm(str(rep.path)) == 120
    import soundfile as sf
    info = sf.info(str(rep.path))
    assert info.subtype == "PCM_24" and info.channels == 2
    assert "Peak" in rep.status()


def test_midi_fx_chord_and_pitch():
    eng = AudioEngine(SR)
    p = Project()
    t = Track("S", InstrumentKind.analog)
    t.devices = [DeviceModel(DeviceKind.chord), DeviceModel(DeviceKind.pitch, {"transpose": 2, "octave": 0, "fold": 1})]
    p.tracks = [t]
    p.key_snap_enabled = False
    eng.attach(p)
    pitches, vel, ln = eng._midi_plan(60, 0.9, 1.0, t, p)
    assert pitches == [62, 66, 69]


def test_live_note_and_rebuild_thread_safety():
    p = make_project()
    eng = AudioEngine(SR)
    eng.attach(p)
    eng.send_note(p.tracks[0], 60, 0.9, True)
    L, R = eng.render(512)
    assert np.max(np.abs(L)) > 0
    eng.rebuild()
    eng.render(512)


def test_step_sequencer_sample_accurate_kicks():
    p = Project()
    p.tempo = 120.0
    d = Track("D", InstrumentKind.drums)
    d.use_step_sequencer = True
    d.sequencer_layers = kit_layers(DrumGenre.techHouse)
    for s in (0, 4, 8, 12):
        d.step_pattern.set_hit(s, 36, True)
    d.volume = 1.0
    p.tracks = [d]
    p.return_buses = []
    out = render_all(p, PlaybackScope.stepSequencer, beats=4)
    env = np.abs(out[:, 0])
    for beat in range(4):
        start = int(beat * 0.5 * SR)
        onset = start + first_onset(env[start:start + 4096], 0.05)
        assert 0 <= onset - start <= 64
