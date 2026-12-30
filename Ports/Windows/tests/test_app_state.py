"""AppState integration tests (headless Qt, no audio device)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtWidgets import QApplication

from lemmingsstudio.app.base import GeneratorLaunchMode, Workspace
from lemmingsstudio.app.state import AppState
from lemmingsstudio.audio.engine import PlaybackScope
from lemmingsstudio.core.devices import DeviceKind
from lemmingsstudio.core.model import AudioClip, ClipNote, DrumGenre, InstrumentKind
from lemmingsstudio.core.settings import Settings


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def app(qapp, tmp_path):
    s = Settings(tmp_path / "settings.json")
    st = AppState(settings=s, start_audio=False, start_io=False)
    yield st
    st.shutdown()


def test_seed_project_and_workspace_scope(app):
    assert [t.name for t in app.project.tracks] == ["Instrument 1", "Drum Machine", "Sequencer 1", "Audio 1"]
    app.workspace = Workspace.step
    assert app.engine.playback_scope is PlaybackScope.stepSequencer
    app.cycle_workspace()
    assert app.workspace is Workspace.devices
    app.cycle_workspace(reverse=True)
    assert app.workspace is Workspace.step


def test_midi_clip_lifecycle_with_undo(app):
    t = app.project.tracks[0]
    clip = app.create_midi_clip(t, 2.0, 4.0)
    assert clip in t.clips and app.selected_clip is clip
    app.undo()
    assert clip not in t.clips
    app.redo()
    assert clip in t.clips
    clip.notes = [ClipNote(60, 0, 1), ClipNote(64, 2.5, 1)]
    app.scrub(4.0)
    app.split_midi_clip_at_playhead(clip)
    right = app.selected_clip
    assert right is not clip and abs(right.start_beat - 4.0) < 1e-9
    assert [n.pitch for n in clip.notes] == [60] and [n.pitch for n in right.notes] == [64]
    app.undo()
    assert len(clip.notes) == 2 and right not in t.clips
    app.select_arrangement_clip(t, clip)
    app.copy_selected_clip()
    target = app.project.tracks[3]  # audio track → becomes analog on MIDI paste
    app.select_track(target)
    app.paste_clip(8.0)
    assert target.kind is InstrumentKind.analog and target.clips[-1].name.endswith("copy")


def test_loop_fill_on_resize(app):
    t = app.project.tracks[0]
    clip = app.create_midi_clip(t, 0.0, 2.0)
    clip.notes = [ClipNote(60, 0.0, 0.5), ClipNote(62, 1.5, 1.0)]
    app.resize_midi_clip(clip, 6.0, 2.0, t)
    starts = sorted((n.start, round(n.length, 3)) for n in clip.notes)
    assert starts == [(0.0, 0.5), (1.5, 0.5), (2.0, 0.5), (3.5, 0.5), (4.0, 0.5), (5.5, 0.5)]


def test_generators_and_step_print(app):
    app.launch_generator_device(InstrumentKind.guaracha2C, GeneratorLaunchMode.stepSequence)
    src = app.selected_track
    assert src.kind is InstrumentKind.guaracha2C and src.use_step_sequencer
    assert src.step_pattern.has_any_hits and app.workspace is Workspace.step
    printed = app.print_step_pattern_to_arrangement(src)
    assert printed is not src and printed.name == "2C Print"
    assert src.use_step_sequencer and not printed.use_step_sequencer
    clip = printed.clips[-1]
    assert clip.name == "Printed 2C" and clip.length_beats == 4.0 and clip.notes
    # half-open: no note starts at the clip end
    assert all(n.start < 4.0 for n in clip.notes)
    app.select_track(src)
    printed2 = app.print_step_pattern_to_arrangement(src)
    assert printed2 is printed and len(printed.clips) == 2
    assert printed.clips[1].start_beat >= printed.clips[0].end_beat


def test_apply_kit_normalizes_kind(app):
    t = app.project.tracks[1]
    app.apply_drum_kit(DrumGenre.dembow, t)
    assert t.kind is InstrumentKind.bailaton and t.drum_genre is DrumGenre.dembow
    app.apply_drum_kit(DrumGenre.dubstep, t)
    assert t.kind is InstrumentKind.dubstepWrangler
    app.set_step_hit(t, 3, 36, True)
    assert t.step_pattern.is_on(3, 36) and t.sequencer_layer_for(36).steps[3]
    app.clear_step_pattern(t)
    assert not t.step_pattern.has_any_hits


def test_builtin_instrument_device_converts_track(app):
    t = app.project.tracks[3]
    app.add_effect_to_track(DeviceKind.oscillatron, t)
    assert t.kind is InstrumentKind.oscillatron and t.devices[0].kind is DeviceKind.oscillatron
    app.undo()
    assert t.kind is InstrumentKind.audio
    app.add_effect_to_track(DeviceKind.reverb, t)
    assert t.devices[-1].kind is DeviceKind.reverb
    d = t.devices[-1]
    app.set_device_param(t, d, "mix", 0.9)
    assert app.engine.live_node(t, d.node_id).get_param("mix") == pytest.approx(0.9)


def test_mute_solo_exclusive_prefs_and_undo(app):
    a, b = app.project.tracks[:2]
    app.multi_solo_enabled = False
    app.toggle_solo(a)
    app.toggle_solo(b)
    assert not a.solo and b.solo
    app.undo()
    assert a.solo and not b.solo


def test_save_load_roundtrip(app, tmp_path):
    app.quick_bailaton_in_arrangement(DrumGenre.moombah)
    assert app.project.tempo == 108
    path = tmp_path / "song.lemmingsproject"
    assert app.save_project(path)
    assert app.project.name == "song"
    app.new_project()
    assert len(app.project.tracks) == 2
    assert app.load_project(path)
    assert any(t.kind is InstrumentKind.bailaton for t in app.project.tracks)
    assert app.project.tempo == 108


def test_midi_routing_and_overdub_quantized(app):
    from lemmingsstudio.midi.input import NoteOff, NoteOn
    t = app.project.tracks[0]
    app.select_track(t)
    t.armed = True
    app.count_in_enabled = False
    app._begin_recording([t])
    assert app.midi_overdub_recording
    app.engine.transport.play_start_beat = 1.02
    app.engine.transport.wall_clock_start = 0  # freeze the clock at play_start_beat
    app.engine.transport.is_playing = False
    app.handle_midi(NoteOn(61, 0.8, 0))   # C#4 snaps to C4 in C major
    app.engine.transport.play_start_beat = 1.6
    app.handle_midi(NoteOff(61, 0))
    app._stop_recording()
    clip = next(c for c in t.clips if c.notes)
    n = clip.notes[-1]
    assert n.pitch in (60, 62)
    assert n.start == pytest.approx(1.0) and n.length == pytest.approx(0.5)


def test_assistant_executor_integration(app):
    from lemmingsstudio.ai.producer import AssistantExecutor
    t = app.project.tracks[0]
    ops = [{"op": "set_clip_length", "track": t.name, "clip": 0, "length": 8},
           {"op": "add_notes", "track": t.name, "clip": 0,
            "notes": [{"pitch": 48, "start": 0, "length": 1, "vel": 0.9}]},
           {"op": "set_tempo", "bpm": 130}]
    log = AssistantExecutor.apply(app.project, ops, live_node=lambda tr, nid: app.engine.live_node(tr, nid),
                                  on_structure_changed=app.engine.rebuild, on_tempo_changed=app.set_project_tempo)
    assert app.project.tempo == 130 and t.clips[0].notes[-1].pitch == 48 and log


def test_import_audio_background(app, qapp, tmp_path):
    import soundfile as sf
    sr = 44100
    path = tmp_path / "loop_120bpm.wav"
    sf.write(str(path), (0.3 * np.sin(2 * np.pi * 220 * np.arange(sr * 2) / sr)).astype(np.float32), sr)
    done = []
    app.import_audio_file(str(path), on_done=done.append)
    import time
    for _ in range(200):
        qapp.processEvents()
        if done:
            break
        time.sleep(0.01)
    assert done
    clip = done[0]
    assert clip.detected_tempo == 120 and clip.warp_enabled  # project tempo is 124
    assert clip.warped_samples is not None and len(clip.warped_samples) < len(clip.samples)
