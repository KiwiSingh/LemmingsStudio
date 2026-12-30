"""Application-shell UI tests (offscreen Qt, no audio device)."""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from lemmingsstudio.app.base import DetailDeck, Workspace
from lemmingsstudio.app.state import AppState
from lemmingsstudio.audio.export import ExportFormat
from lemmingsstudio.core.devices import DeviceKind
from lemmingsstudio.core.model import InstrumentKind, ProjectBitDepth, ProjectChannelFormat
from lemmingsstudio.core.settings import Settings


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def state(qapp, tmp_path):
    st = AppState(settings=Settings(tmp_path / "settings.json"), start_audio=False, start_io=False)
    # Never touch a real audio device from the UI tests.
    st.start_audio = lambda: None
    st.restart_audio = lambda: None
    yield st
    st.shutdown()


@pytest.fixture
def window(state, qapp):
    from lemmingsstudio.ui.main_window import MainWindow
    w = MainWindow(state, show_splash=False)
    w.resize(1500, 950)
    w.show()
    qapp.processEvents()
    yield w
    state.dirty = False
    w.close()
    w.deleteLater()
    qapp.processEvents()


def pump(qapp, n=5):
    for _ in range(n):
        qapp.processEvents()


def test_workspace_tab_bar_syncs_with_state(window, state, qapp):
    bar = window.tab_bar.bar
    state.workspace = Workspace.mixer
    pump(qapp)
    assert bar.current() == list(Workspace).index(Workspace.mixer)
    assert window.workspace_stack.currentWidget() is window.workspace_page(Workspace.mixer)
    bar.buttons()[list(Workspace).index(Workspace.arrangement)].click()
    pump(qapp)
    assert state.workspace is Workspace.arrangement
    window.actions["ws:session"].trigger()
    assert state.workspace is Workspace.session


def test_tab_and_shift_tab_cycle_workspaces(window, state, qapp):
    state.workspace = Workspace.session
    QTest.keyClick(window.tab_bar, Qt.Key_Tab)
    assert state.workspace is Workspace.arrangement
    QTest.keyClick(window.tab_bar, Qt.Key_Backtab, Qt.ShiftModifier)
    assert state.workspace is Workspace.session
    # also from a text field
    edit = window.browser.page("Library").search
    edit.setFocus()
    QTest.keyClick(edit, Qt.Key_Tab)
    assert state.workspace is Workspace.arrangement


def test_menu_actions_are_wired(window, state):
    n = len(state.project.tracks)
    window.actions["new_sequencer"].trigger()
    assert len(state.project.tracks) == n + 1
    was = state.metronome_enabled
    window.actions["metronome"].trigger()
    assert state.metronome_enabled is (not was)
    window.actions["add_track:analog"].trigger()
    t = state.project.tracks[-1]
    assert t.kind is InstrumentKind.analog
    clip = state.create_midi_clip(t, 0.0, 4.0)
    assert clip in t.clips
    window.actions["undo"].trigger()
    assert clip not in t.clips
    window.actions["redo"].trigger()
    assert clip in t.clips
    # shortcuts are registered with the expected keys
    assert window.actions["play"].shortcut().toString() == "Space"
    assert {s.toString() for s in window.actions["redo"].shortcuts()} == {"Ctrl+Shift+Z", "Ctrl+Y"}
    assert window.actions["ws:mixer"].shortcut().toString() == "Ctrl+7"


def test_focus_guard_blocks_space_in_text_fields(window, state, qapp):
    toggled = []
    state.toggle_play = lambda: toggled.append(1)
    window.actions["play"].triggered.disconnect()
    window.actions["play"].triggered.connect(lambda *_: state.toggle_play())
    window.activateWindow()
    pump(qapp)
    # Space on a non-text widget fires the global Play/Pause shortcut…
    window.tab_bar.setFocus()
    pump(qapp)
    QTest.keyClick(window.tab_bar, Qt.Key_Space)
    fired = len(toggled)
    toggled.clear()
    # …but never while a text field has focus.
    edit = window.browser.page("Library").search
    edit.setFocus()
    pump(qapp)
    QTest.keyClick(edit, Qt.Key_Space)
    pump(qapp)
    assert toggled == []
    assert edit.text() == " "
    if QApplication.activeWindow() is window:  # shortcuts need an active window (true on real desktops)
        assert fired == 1
    # The guard filter explicitly accepts ShortcutOverride for text inputs
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtCore import QEvent
    ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Space, Qt.NoModifier, " ")
    ev.ignore()
    assert window._guard.eventFilter(edit, ev) is True and ev.isAccepted()
    ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_V, Qt.ControlModifier, "")
    ev.ignore()
    assert window._guard.eventFilter(edit, ev) is True
    # …but not for non-text widgets
    ev = QKeyEvent(QEvent.ShortcutOverride, Qt.Key_Space, Qt.NoModifier, " ")
    ev.ignore()
    assert window._guard.eventFilter(window.tab_bar, ev) is False


def test_settings_dialog_round_trip(window, state, qapp, tmp_path):
    from lemmingsstudio.ui.settings_dialog import SettingsDialog
    dlg = SettingsDialog(state, window, "DAW")
    dlg.build_all()
    c = dlg.daw_controls
    c["countIn"].setCurrentIndex(c["countIn"].findData(8))
    c["countIn"].activated.emit(c["countIn"].currentIndex())
    c["grid"].setCurrentIndex(c["grid"].findData(0.5))
    c["grid"].activated.emit(c["grid"].currentIndex())
    c["autosave"].setValue(120)
    dlg.pref("multiArmEnabled", False)
    dlg._pick_theme("Hot Pink")
    dlg.save()
    reloaded = Settings(state.settings.path)
    assert reloaded.int("countInBeats") == 8
    assert reloaded.float("gridSubdivisionBeats") == 0.5
    assert reloaded.int("autosaveIntervalSeconds") == 120
    assert reloaded.bool("multiArmEnabled") is False
    assert reloaded.str("visualTheme") == "Hot Pink"
    assert state.count_in_beats == 8 and state.grid_subdivision_beats == 0.5 and state.multi_arm_enabled is False
    dlg.close()


def test_project_setup_dialog_confirm(window, state):
    from lemmingsstudio.ui.dialogs import ProjectSetupDialog
    dlg = ProjectSetupDialog(state, window)
    dlg.sample_rate.setCurrentIndex(dlg.sample_rate.findData(96000.0))
    dlg.bit_depth.setCurrentIndex(list(ProjectBitDepth).index(ProjectBitDepth.int24))
    dlg.channels.setCurrentIndex(list(ProjectChannelFormat).index(ProjectChannelFormat.custom))
    dlg.custom.setValue(12)
    dlg.swing.setValue(30)
    dlg.create_btn.click()
    p = state.project
    assert p.sample_rate == 96000.0 and p.bit_depth is ProjectBitDepth.int24
    assert p.channel_format is ProjectChannelFormat.custom and p.custom_channel_count == 12
    assert abs(p.swing_amount - 0.30) < 1e-9
    assert state.settings.bool("hasSeenProjectSetup") and not state.show_project_setup
    dlg2 = ProjectSetupDialog(state, window)
    dlg2.use_defaults()
    assert state.project.sample_rate == 48000.0 and state.project.bit_depth is ProjectBitDepth.float32


def test_export_dialog_builds_options(window, state):
    from lemmingsstudio.ui.dialogs import ExportDialog
    dlg = ExportDialog(state, window, ExportFormat.mp3, stems=True)
    dlg.kbps.setCurrentIndex(dlg.kbps.findData(192))
    dlg.metronome.setChecked(True)
    dlg.normalize.setChecked(True)
    o = dlg.options()
    assert o.format is ExportFormat.mp3 and o.mp3_kbps == 192 and o.include_metronome and o.normalize
    assert dlg.stems.isChecked()
    dlg.format.setCurrentIndex(list(ExportFormat).index(ExportFormat.flac))
    dlg.bit_depth.setCurrentIndex(dlg.bit_depth.findData("16"))
    o = dlg.options()
    assert o.format is ExportFormat.flac and o.bit_depth == "16"
    assert dlg.default_path().suffix == ".flac"
    calls = []
    state.export_audio = lambda path, opts, stems=False: calls.append((path, opts, stems))
    dlg.start_export("/tmp/x.flac", o, False)
    assert calls and calls[0][1].format is ExportFormat.flac
    dlg.close()


def test_session_slot_click_creates_clip(window, state, qapp):
    from lemmingsstudio.ui.session_view import SessionGrid
    state.workspace = Workspace.session
    pump(qapp)
    grid = window.workspace_page(Workspace.session).grid
    ti = 0
    t = state.project.tracks[ti]
    assert t.kind is not InstrumentKind.audio
    n = len(t.clips)
    r = SessionGrid.slot_rect(ti, 2)
    QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, r.center().toPoint())
    assert len(t.clips) == n + 1
    assert int(t.clips[-1].start_beat // (state.project.beats_per_bar * 4)) == 2
    # clicking the filled slot launches (scrubs to) the clip
    launched = []
    state.launch_clip = lambda c: launched.append(c)
    QTest.mouseClick(grid, Qt.LeftButton, Qt.NoModifier, r.center().toPoint())
    assert launched and launched[0] is t.clips[-1]


def test_browser_fx_add_adds_device(window, state, qapp):
    window.browser.show_tab("FX/Plugins")
    pump(qapp)
    page = window.browser.page("FX/Plugins")
    track = state.selected_track
    n = len(track.devices)
    row = page.findChild(QWidget_type(), f"device-row:{DeviceKind.delay.name}")
    assert row is not None
    add = [b for b in row.findChildren(__import__("PySide6.QtWidgets", fromlist=["QPushButton"]).QPushButton)
           if b.objectName() == "add"][0]
    add.click()
    assert len(track.devices) == n + 1 and track.devices[-1].kind is DeviceKind.delay
    assert state.detail_deck is DetailDeck.devices


def QWidget_type():
    from PySide6.QtWidgets import QWidget
    return QWidget


def test_transport_tempo_field_commits(window, state, qapp):
    f = window.transport.tempo
    f.setText("98,5")
    f.commit()
    assert abs(state.project.tempo - 98.5) < 1e-9
    f.setText("999")
    f.commit()
    assert state.project.tempo == 300.0
    from lemmingsstudio.ui.transport import bar_beat_tick
    assert bar_beat_tick(0.0, 4) == "001.01.00"
    assert bar_beat_tick(5.5, 4) == "002.02.48"


def test_detail_deck_and_right_dock(window, state, qapp):
    from lemmingsstudio.app.base import InspectorTab
    state.detail_deck = DetailDeck.clip
    pump(qapp)
    assert window.detail_deck.tabs.current() == 1
    state.inspector = InspectorTab.splice
    pump(qapp)
    assert window.right_dock.current() == "Splice"
    state.inspector = InspectorTab.studio
    pump(qapp)
    assert window.right_dock.current() == "Inspect"
    # clip deck generate on a synth track
    t = state.project.tracks[0]
    state.select_track(t)
    n = len(t.clips)
    state.generate_on_track(t)
    assert len(t.clips) == n + 1 and t.clips[-1].notes


def test_chord_progression_insert(window, state):
    from lemmingsstudio.core.theory import ChordGenerator
    t = state.project.tracks[0]
    state.select_track(t)
    prog = ChordGenerator.progression(state.project.key, [1, 5, 6, 4])
    clip = state.insert_chord_progression(prog)
    assert clip in t.clips and len(clip.notes) == 12 and clip.length_beats == 8.0
    state.undo()
    assert clip not in t.clips


def test_theme_switch_regenerates_stylesheet(window, state, qapp):
    from lemmingsstudio.ui import theme as T
    state.set_theme("Alien Club")
    pump(qapp)
    assert T.current().name == "Alien Club"
    assert T.current().focus in qapp.styleSheet()
    assert window.actions["theme:Alien Club"].isChecked()
