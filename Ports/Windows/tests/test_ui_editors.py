"""Offscreen interaction tests for the editor widgets (arrangement, piano roll, step sequencer, mixer,
device rack, automation). Each test drives the real widget with synthesized mouse/key events and asserts
the resulting AppState/model change."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from lemmingsstudio.app.base import Workspace
from lemmingsstudio.app.state import AppState
from lemmingsstudio.core.devices import DeviceKind
from lemmingsstudio.core.model import AudioClip, ClipNote, DeviceModel
from lemmingsstudio.core.settings import Settings


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def st(qapp, tmp_path):
    s = Settings(tmp_path / "settings.json")
    state = AppState(settings=s, start_audio=False, start_io=False)
    state.set_snap_enabled(True)
    state.set_grid(0.25)
    yield state
    state.shutdown()


# ------------------------------------------------------------------ event helpers

def _send(w, kind, pos, button=Qt.LeftButton, buttons=None, mods=Qt.NoModifier):
    pos = QPointF(pos)
    gpos = QPointF(w.mapToGlobal(pos.toPoint()))
    if buttons is None:
        buttons = Qt.NoButton if kind == QMouseEvent.MouseButtonRelease else button
    ev = QMouseEvent(kind, pos, gpos, button if kind != QMouseEvent.MouseMove else Qt.NoButton, buttons, mods)
    QApplication.sendEvent(w, ev)


def press(w, pos, button=Qt.LeftButton, mods=Qt.NoModifier):
    _send(w, QMouseEvent.MouseButtonPress, pos, button, mods=mods)


def move(w, pos, mods=Qt.NoModifier):
    _send(w, QMouseEvent.MouseMove, pos, Qt.NoButton, buttons=Qt.LeftButton, mods=mods)


def release(w, pos, button=Qt.LeftButton, mods=Qt.NoModifier):
    _send(w, QMouseEvent.MouseButtonRelease, pos, button, mods=mods)


def click(w, pos, mods=Qt.NoModifier):
    press(w, pos, mods=mods)
    release(w, pos, mods=mods)


def drag(w, a, b, steps=6, mods=Qt.NoModifier):
    a, b = QPointF(a), QPointF(b)
    press(w, a, mods=mods)
    for i in range(1, steps + 1):
        move(w, a + (b - a) * (i / steps), mods=mods)
    release(w, b, mods=mods)


def show(w, size=(1300, 700)):
    w.resize(*size)
    w.show()
    QApplication.processEvents()
    return w


def text_mime(text: str) -> QMimeData:
    m = QMimeData()
    m.setText(text)
    return m


# ------------------------------------------------------------------ arrangement

def _arr(st):
    from lemmingsstudio.ui.arrangement import ArrangementView
    v = show(ArrangementView(st))
    return v, v.canvas, v.canvas.viewport()


def _lane_point(canvas, index, beat, dy=36):
    return QPointF(canvas.x_for_beat(beat), canvas.lane_top(index) + dy)


def test_arrangement_click_empty_lane_creates_one_bar_clip(st):
    v, c, vp = _arr(st)
    seq = st.project.tracks[2]
    assert not seq.clips
    click(vp, _lane_point(c, 2, 5.6))
    assert len(seq.clips) == 1
    clip = seq.clips[0]
    assert clip.start_beat == pytest.approx(5.5)      # snapped down to 1/16
    assert clip.length_beats == pytest.approx(st.project.beats_per_bar)
    assert st.workspace is not Workspace.pianoRoll


def test_arrangement_drag_on_lane_creates_clip_and_opens_piano_roll(st):
    v, c, vp = _arr(st)
    lead = st.project.tracks[0]
    drag(vp, _lane_point(c, 0, 4.0), _lane_point(c, 0, 10.0))
    assert len(lead.clips) == 1
    assert lead.clips[0].start_beat == pytest.approx(4.0)
    assert lead.clips[0].length_beats == pytest.approx(6.0)
    assert st.workspace is Workspace.pianoRoll


def test_arrangement_move_resize_and_delete_clip(st):
    v, c, vp = _arr(st)
    lead = st.project.tracks[0]
    clip = st.create_midi_clip(lead, 0, 4)
    c.refresh()
    # move body by 2 beats
    a = _lane_point(c, 0, 2.0)
    drag(vp, a, a + QPointF(2 * c.ppb, 0))
    assert clip.start_beat == pytest.approx(2.0)
    # undo the move restores the start
    st.undo()
    assert clip.start_beat == pytest.approx(0.0)
    st.redo()
    assert clip.start_beat == pytest.approx(2.0)
    # resize right edge by +2 beats
    r = c.clip_rect(0, clip)
    edge = QPointF(r.right() - 3, r.center().y())
    drag(vp, edge, edge + QPointF(2 * c.ppb, 0))
    assert clip.length_beats == pytest.approx(6.0)
    # cross-track drop moves to another track
    a = _lane_point(c, 0, 3.0)
    drag(vp, a, QPointF(a.x(), c.lane_top(2) + 36))
    assert clip in st.project.tracks[2].clips and clip not in lead.clips
    # Delete key removes the selected clip
    c.setFocus()
    QTest.keyClick(c, Qt.Key_Delete)
    assert clip not in st.project.tracks[2].clips


def test_arrangement_audio_clip_trim_and_marquee(st):
    v, c, vp = _arr(st)
    audio = st.project.tracks[3]
    sr = 48000
    ac = AudioClip(0.0, np.sin(np.linspace(0, 400, sr * 4)).astype(np.float32) * 0.5, sr)
    audio.audio_clips.append(ac)
    lead = st.project.tracks[0]
    mc = st.create_midi_clip(lead, 8, 4, record_undo=False)
    c.refresh()
    r = c.clip_rect(3, ac)
    edge = QPointF(r.left() + 3, r.center().y())
    drag(vp, edge, edge + QPointF(1 * c.ppb, 0))
    assert ac.start_beat == pytest.approx(1.0)
    assert ac.trim_start_beats == pytest.approx(1.0)
    # marquee from empty space below the tracks selects clips live
    below = QPointF(c.x_for_beat(0.5), c.lane_top(len(st.project.tracks)) + 20)
    drag(vp, below, QPointF(c.x_for_beat(9), c.lane_top(0) + 30))
    assert f"midi:{mc.id}" in st.selected_arrangement_clip_keys
    assert f"audio:{ac.id}" in st.selected_arrangement_clip_keys


def test_arrangement_header_buttons_and_effect_drop(st):
    v, c, vp = _arr(st)
    lead = st.project.tracks[0]
    rc = c.header_controls(lead, c.lane_top(0))
    click(vp, rc["mute"].center())
    assert lead.mute
    click(vp, rc["loop"].center())
    assert lead.loop_drag_enabled is False
    n = len(lead.devices)
    assert c.handle_drop(text_mime("lemmings-effect:" + DeviceKind.delay.value), _lane_point(c, 0, 3))
    assert len(lead.devices) == n + 1 and lead.devices[-1].kind is DeviceKind.delay
    # background drop of an effect creates a new track
    tracks = len(st.project.tracks)
    assert c.handle_drop(text_mime("lemmings-effect:" + DeviceKind.reverb.value),
                         QPointF(c.x_for_beat(2), c.lane_top(len(st.project.tracks)) + 10))
    assert len(st.project.tracks) == tracks + 1


def test_arrangement_toolbar_grid_and_zoom(st):
    v, c, vp = _arr(st)
    v.grid.setCurrentIndex(0)
    assert st.grid_subdivision_beats == 4.0
    v.zoom.setValue(60)
    assert st.px_per_beat == pytest.approx(60)
    v.snap.click()
    assert st.snap_to_grid_enabled is False


# ------------------------------------------------------------------ piano roll

def _pr(st):
    from lemmingsstudio.ui.piano_roll import PianoRollView
    lead = st.project.tracks[0]
    clip = st.create_midi_clip(lead, 0, 4)
    v = show(PianoRollView(st), (1100, 640))
    v.refresh()
    return v, v.canvas, v.canvas.viewport(), clip


def test_piano_roll_click_adds_note_and_delete_key_removes(st):
    v, c, vp, clip = _pr(st)
    y = c.y_for_pitch(60) + 7
    click(vp, QPointF(c.x_for_beat(1.3), y))
    assert len(clip.notes) == 1
    n = clip.notes[0]
    assert n.pitch == 60 and n.start == pytest.approx(1.25) and n.length == pytest.approx(0.25)
    assert st.piano_roll_selected_note_ids == {n.id}
    c.setFocus()
    QTest.keyClick(c, Qt.Key_Delete)
    assert clip.notes == []
    st.focus_piano_roll_undo_context()
    st.undo()
    assert len(clip.notes) == 1


def test_piano_roll_drag_move_resize_velocity_and_marquee(st):
    v, c, vp, clip = _pr(st)
    st.edit_piano_roll_notes(clip, [ClipNote(60, 0.0, 0.5, 0.5), ClipNote(64, 2.0, 0.5, 0.5)])
    c.refresh()
    a, b = clip.notes
    # move note a: +1 beat, +2 semitones (E, in C major)
    r = c.note_rect(a)
    p0 = QPointF(r.left() + 4, r.center().y())
    drag(vp, p0, p0 + QPointF(c.ppb * 1.0, -2 * 14))
    moved = next(n for n in clip.notes if n.id == a.id)
    assert moved.start == pytest.approx(1.0) and moved.pitch == 62
    # resize from right edge (+0.5 beat)
    r = c.note_rect(moved)
    e = QPointF(r.right() - 2, r.center().y())
    drag(vp, e, e + QPointF(c.ppb * 0.5, 0))
    assert next(n for n in clip.notes if n.id == a.id).length == pytest.approx(1.0)
    # velocity lane: drag b's stem to the top
    nb = next(n for n in clip.notes if n.id == b.id)
    x = c.x_for_beat(nb.start) + 1
    gb = c.grid_bottom()
    drag(vp, QPointF(x, gb + 50), QPointF(x, gb + 9))
    assert next(n for n in clip.notes if n.id == b.id).velocity > 0.9
    # marquee selects both
    drag(vp, QPointF(c.x_for_beat(0.1), c.y_for_pitch(70)), QPointF(c.x_for_beat(3.5), c.y_for_pitch(55)))
    assert st.piano_roll_selected_note_ids == {a.id, b.id}
    # arrow nudge + Ctrl+A
    c.setFocus()
    QTest.keyClick(c, Qt.Key_Up)
    assert sorted(n.pitch for n in clip.notes) == [63, 65]
    st.set_piano_roll_selection(set())
    QTest.keyClick(c, Qt.Key_A, Qt.ControlModifier)
    assert len(st.piano_roll_selected_note_ids) == 2
    # copy / paste doubles the notes
    QTest.keyClick(c, Qt.Key_C, Qt.ControlModifier)
    QTest.keyClick(c, Qt.Key_V, Qt.ControlModifier)
    assert len(clip.notes) == 4


def test_piano_roll_empty_state_creates_clip(st):
    from lemmingsstudio.ui.piano_roll import PianoRollView
    v = show(PianoRollView(st), (900, 500))
    assert st.piano_roll_clip() is None
    assert v.stack.currentWidget() is v.empty
    v.empty.button.click()
    assert st.piano_roll_clip() is not None
    assert v.stack.currentWidget() is v.canvas


# ------------------------------------------------------------------ step sequencer

def test_step_sequencer_toggle_cells_and_lane_controls(st):
    from lemmingsstudio.ui.step_sequencer import StepSequencerView
    seq = st.project.tracks[2]
    st.select_track(seq)
    v = show(StepSequencerView(st), (1200, 600))
    g = v.grid
    row = g._rows[0]
    assert not seq.step_pattern.is_on(3, row.note)
    click(g, g.cell_rect(0, 3).center())
    assert seq.step_pattern.is_on(3, row.note)
    click(g, g.cell_rect(0, 3).center())
    assert not seq.step_pattern.is_on(3, row.note)
    # drag-paint across a row
    drag(g, g.cell_rect(1, 0).center(), g.cell_rect(1, 5).center(), steps=10)
    assert all(seq.step_pattern.is_on(s, g._rows[1].note) for s in range(6))
    # octave stepper "+" and volume slider
    layer = g._rows[0].layer
    rc = g.control_rects(0)
    click(g, QPointF(rc["oct"].right() - 3, rc["oct"].center().y()))
    assert layer.octave_offset == 1
    click(g, QPointF(rc["vol"].left() + 1, rc["vol"].center().y()))
    assert layer.volume < 0.2
    # drive switch
    v.drive.click()
    assert seq.use_step_sequencer is False


def test_step_sequencer_empty_state(st):
    from lemmingsstudio.ui.step_sequencer import StepSequencerView
    st.select_track(None)
    v = show(StepSequencerView(st), (800, 400))
    assert v.stack.currentWidget() is v.empty


# ------------------------------------------------------------------ mixer

def test_mixer_fader_drag_mute_and_send(st):
    from lemmingsstudio.ui.editor_widgets import fader_to_gain
    from lemmingsstudio.ui.mixer import MixerView
    v = show(MixerView(st), (1200, 700))
    strip = v.strips[0]
    t = strip.track
    f = strip.fader
    rail = f._rail()
    drag(f, QPointF(f.width() / 2, rail.bottom() - rail.height() * 0.5),
         QPointF(f.width() / 2, rail.top()))
    assert t.volume == pytest.approx(1.0, abs=1e-3)        # top = 0 dB
    drag(f, QPointF(f.width() / 2, rail.top()), QPointF(f.width() / 2, rail.bottom() + 20))
    assert t.volume == 0.0                                  # bottom = -inf
    assert fader_to_gain(0.5) == pytest.approx(10 ** (-30 / 20))
    strip.m.click()
    assert t.mute
    bus, s = strip.sends[0]
    click(s, QPointF(s.width() * 0.75, s.height() / 2))
    assert st.send_amount(t, bus) == pytest.approx(0.75, abs=0.05)
    # pan slider
    click(strip.pan, QPointF(1, strip.pan.height() / 2))
    assert t.pan == pytest.approx(-1.0, abs=0.05)
    # drop an effect into the device stack at slot 0
    n = len(t.devices)
    assert st.handle_mixer_device_drop("lemmings-effect:" + DeviceKind.chorusEnsemble.value, t, 0)
    v._devices()
    assert len(t.devices) == n + 1 and strip.stack.height() > 18


def test_compact_mixer_device_selection_and_fx_chain(st):
    from lemmingsstudio.ui.mixer import CompactMixerDeck
    lead = st.project.tracks[0]
    lead.devices = [DeviceModel(DeviceKind.delay), DeviceModel(DeviceKind.reverb)]
    v = show(CompactMixerDeck(st), (1200, 320))
    strip = v.strips[0]
    stack = strip.stack
    pills = [r for k, i, r in stack._layout() if k == "pill"]
    click(stack, pills[0].center())
    click(stack, pills[1].center(), mods=Qt.ShiftModifier)
    assert st.selected_mixer_device_ids == {d.id for d in lead.devices}
    st.make_fx_chain(lead, set(st.selected_mixer_device_ids))
    assert lead.devices[0].kind is DeviceKind.audioEffectRack
    strip.m.click()
    assert lead.mute


# ------------------------------------------------------------------ device rack

def test_device_rack_param_slider_bypass_and_remove(st):
    from lemmingsstudio.ui.device_rack import DeviceCard, DeviceRackView
    lead = st.project.tracks[0]
    st.add_effect_to_track(DeviceKind.autoFilter, lead)
    st.select_track(lead)
    v = show(DeviceRackView(st), (1200, 460))
    card = next(c for c in v.cards if isinstance(c, DeviceCard))
    dev = card.device
    pid, row = next(iter(card.rows.items()))
    s = row.slider
    click(s, QPointF(s.width() - 1, s.height() / 2))
    assert dev.params[pid] == pytest.approx(row.info.max, rel=1e-3)
    card.power.click()
    assert dev.bypassed
    card = next(c for c in v.cards if isinstance(c, DeviceCard) and c.device is dev)
    # MIDI learn via the row signal
    row = card.rows[pid]
    row.learnRequested.emit(pid, row.info.name)
    assert st.pending_midi_learn == (lead.id, dev.node_id, pid)
    assert row._learn
    st.remove_device(lead, dev)
    assert dev not in lead.devices
    assert all(getattr(c, "device", None) is not dev for c in v.cards)


def test_device_rack_empty_state(st):
    from lemmingsstudio.ui.device_rack import DeviceRackView
    st.select_track(None)
    v = show(DeviceRackView(st), (800, 300))
    assert v.empty.isVisible() and not v.scroll.isVisible()


# ------------------------------------------------------------------ automation

def test_automation_add_move_delete_points(st):
    from lemmingsstudio.ui.automation_editor import AutomationView
    lead = st.project.tracks[0]
    st.add_effect_to_track(DeviceKind.autoFilter, lead)
    st.select_track(lead)
    dev = lead.devices[-1]
    from lemmingsstudio.dsp.registry import params_for_device
    info = params_for_device(dev.kind)[0]
    lane = st.add_automation_lane(lead, dev.node_id, info)
    v = show(AutomationView(st), (1100, 700))
    card = v.lane_cards[0]
    cv = card.canvas
    n0 = len(lane.points)
    click(cv, QPointF(cv.x_for(16), cv.y_for(0.8)))
    assert len(lane.points) == n0 + 1
    new = next(p for p in lane.points if abs(p.beat - 16) < 0.5)
    assert info.normalize(new.value) == pytest.approx(0.8, abs=0.05)
    # drag it to beat ~32, low value
    drag(cv, QPointF(cv.x_for(new.beat), cv.y_for(info.normalize(new.value))), QPointF(cv.x_for(32), cv.y_for(0.1)))
    assert new.beat == pytest.approx(32, abs=0.6)
    assert info.normalize(new.value) == pytest.approx(0.1, abs=0.05)
    assert [p.beat for p in lane.points] == sorted(p.beat for p in lane.points)
    # tempo lane: click adds a tempo point and enables tempo automation
    tc = v.tempo.canvas
    click(tc, QPointF(tc.x_for(8), tc.y_for((150 - 40) / 180)))
    assert len(st.project.tempo_points) == 1
    assert st.project.tempo_points[0].bpm == pytest.approx(150, abs=3)
    assert st.project.tempo_automation_enabled
    # enable switch
    card.switch.click()
    assert lane.enabled is False
