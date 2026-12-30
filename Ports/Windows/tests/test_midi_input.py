"""MIDI byte decoding, monitor formats and the input manager (fake backend)."""
import datetime as dt
import queue

import pytest

from lemmingsstudio.midi import input as mi
from lemmingsstudio.midi import winmm
from lemmingsstudio.midi.mapping import MIDIControlKind


def test_note_on_and_off():
    d = mi.decode(0x90, 60, 100)
    assert d.event == mi.NoteOn(60, 100 / 127, 0)
    assert d.debug_line == "NoteOn note=60 velocity=100 ch=1"
    assert d.learn is None


def test_velocity_zero_note_on_is_note_off():
    d = mi.decode(0x93, 64, 0)
    assert d.event == mi.NoteOff(64, 3)
    assert d.debug_line == "NoteOff note=64 ch=4 via NoteOn velocity 0"


def test_note_off_line():
    d = mi.decode(0x80, 61, 12)
    assert d.event == mi.NoteOff(61, 0)
    assert d.debug_line == "NoteOff note=61 velocity=12 ch=1"


def test_cc_with_learn():
    d = mi.decode(0xB1, 74, 127)
    assert d.event == mi.ControlChange(74, 1.0, 1)
    assert d.debug_line == "CC 74 value=127 ch=2"
    assert d.learn.kind is MIDIControlKind.cc and d.learn.number == 74 and d.learn.channel == 1
    assert d.learn.display_name == "CC 74 ch 2"


def test_pressures():
    d = mi.decode(0xA2, 60, 64)
    assert d.event == mi.PolyPressure(60, 64 / 127, 2)
    assert d.debug_line == "PolyPressure note=60 value=64 ch=3"
    d = mi.decode(0xD0, 100, 0)
    assert d.event == mi.ChannelPressure(100 / 127, 0)
    assert d.debug_line == "ChannelPressure value=100 ch=1"


@pytest.mark.parametrize("d1,d2,raw,value", [(0, 64, 8192, 0.0), (0, 0, 0, -1.0), (127, 127, 16383, 16383 / 8192 - 1)])
def test_pitch_bend(d1, d2, raw, value):
    d = mi.decode(0xE5, d1, d2)
    assert d.event.channel == 5
    assert d.event.value == pytest.approx(value)
    assert d.debug_line == f"PitchBend raw={raw} value={value:.4f} ch=6"
    assert d.learn.kind is MIDIControlKind.pitchBend and d.learn.display_name == "Pitch Bend ch 6"


def test_program_change_and_system_ignored():
    for status in (0xC0, 0xF8, 0xFE, 0xF0):
        d = mi.decode(status, 5, 0)
        assert d.event is None and d.debug_line is None and d.learn is None


def test_medium_time_format():
    assert mi.medium_time(dt.datetime(2026, 1, 2, 15, 4, 5)) == "3:04:05 PM"
    assert mi.medium_time(dt.datetime(2026, 1, 2, 0, 0, 9)) == "12:00:09 AM"


def test_monitor_newest_first_capped():
    mon = mi.MIDIMonitor(clock=lambda: "1:00:00 PM")
    for i in range(30):
        mon.record(f"line {i}")
    lines = mon.lines()
    assert len(lines) == 24
    assert lines[0] == "1:00:00 PM  line 29"
    assert lines[-1] == "1:00:00 PM  line 6"
    mon.enabled = False
    mon.record("ignored")
    assert mon.lines()[0].endswith("line 29")


def test_winmm_unpack():
    assert winmm.unpack_short_message(0x00643C90) == (0x90, 60, 100)
    assert not winmm.available() or True  # importable everywhere


class FakeBackend(mi._Backend):
    name = "fake"

    def __init__(self, names):
        self.names = list(names)
        self.opened = []
        self.closed = []

    def list_names(self):
        return list(self.names)

    def open(self, index, name, sink):
        self.opened.append((index, name))
        return (index, name)

    def close(self, handle):
        self.closed.append(handle)


@pytest.fixture
def manager(monkeypatch):
    be = FakeBackend(["Keystep 37", "Launchpad X", "loopMIDI Port"])
    monkeypatch.setattr(mi, "_make_backend", lambda kind: be)
    m = mi.MIDIInputManager(auto_refresh_interval=0)
    m.monitor = mi.MIDIMonitor(clock=lambda: "T")
    yield m, be
    m.stop()


def test_manager_opens_all_and_filter(manager):
    m, be = manager
    m.start()
    assert m.source_names == ["Keystep 37", "Launchpad X", "loopMIDI Port"]
    assert m.open_names == ["Keystep 37", "Launchpad X", "loopMIDI Port"]
    m.set_name_filter(["launch"])
    assert m.open_names == ["Launchpad X"]
    assert m.source_names == ["Keystep 37", "Launchpad X", "loopMIDI Port"]


def test_manager_dispatch_learn_and_enabled(manager):
    m, be = manager
    got, learned, debug = [], [], []
    m.set_listener(got.append)
    m.learn_control = learned.append
    m.on_debug_event = debug.append
    m.start()
    m.process_raw((1, 0x90, 36, 127, 0))
    m.process_raw((1, 0xB0, 1, 64, 0))
    assert got[0] == mi.NoteOn(36, 1.0, 0, "Launchpad X")
    assert got[1].number == 1 and got[1].port == "Launchpad X"
    assert learned[0].number == 1
    assert debug == ["NoteOn note=36 velocity=127 ch=1", "CC 1 value=64 ch=1"]
    assert m.monitor.lines()[0] == "T  CC 1 value=64 ch=1"
    m.enabled = False
    m.process_raw((0, 0x90, 40, 100, 0))
    assert len(got) == 2  # dropped
    assert m.monitor.lines()[0] == "T  NoteOn note=40 velocity=100 ch=1"


def test_manager_dispatcher_thread(manager):
    m, be = manager
    q = queue.Queue()
    m.set_listener(q.put)
    m.start()
    m.feed_raw(0x91, 50, 10, port_index=0)
    ev = q.get(timeout=2)
    assert ev == mi.NoteOn(50, 10 / 127, 1, "Keystep 37")


def test_manager_hotplug_refresh(manager):
    m, be = manager
    changes = []
    m.on_sources_changed = changes.append
    m.start()
    assert m.refresh() is False
    be.names.append("New Pads")
    assert m.refresh() is True
    assert "New Pads" in m.source_names and "New Pads" in m.open_names
    assert len(be.closed) == 3
    assert changes[-1][-1] == "New Pads"


def test_noop_backend_when_nothing_available(monkeypatch):
    monkeypatch.setattr(mi, "_make_backend", lambda kind: mi._Backend())
    m = mi.MIDIInputManager(auto_refresh_interval=0)
    m.start()
    assert m.source_names == [] and m.backend_name == "none"
    m.stop()
