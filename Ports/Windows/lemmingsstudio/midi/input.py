"""Live MIDI input: opens every input port, decodes, dispatches typed events.

Port of ``MIDIInputManager`` (Audio/MIDIInput.swift) and the monitor part of
App.swift (``recordMIDIMonitorEvent``). Backends:

* ``winmm``  – :mod:`lemmingsstudio.midi.winmm` (ctypes, Windows)
* ``rtmidi`` – mido + python-rtmidi (Linux/macOS dev boxes, or Windows if forced)
* ``none``   – no-op (no MIDI stack available)

Threading model
---------------
driver/rtmidi thread ──raw tuple──▶ SimpleQueue ──▶ dispatcher thread
The dispatcher thread ("LemmingsMIDIDispatch") decodes and invokes, in order,
``on_debug_event(line)`` + the monitor, ``learn_control(descriptor)`` and the
listener ``cb(event)``. **None of these run on the Qt UI thread**; the app layer
must marshal to the UI thread (e.g. a queued Qt signal) exactly as macOS hops to
``DispatchQueue.main``. The dispatcher also polls for hot-plug changes every
``auto_refresh_interval`` seconds (macOS gets CoreMIDI notifications instead).
"""
from __future__ import annotations

import datetime as _dt
import logging
import queue
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Union

from . import winmm
from .mapping import MIDIControlDescriptor, MIDIControlKind

log = logging.getLogger(__name__)

# -- typed events (Swift ``MIDIMessage``) --------------------------------------


@dataclass(frozen=True)
class NoteOn:
    note: int
    velocity: float  # 0…1
    channel: int     # zero-based
    port: str = ""


@dataclass(frozen=True)
class NoteOff:
    note: int
    channel: int
    port: str = ""


@dataclass(frozen=True)
class ControlChange:
    number: int
    value: float  # 0…1
    channel: int
    port: str = ""


@dataclass(frozen=True)
class PitchBend:
    value: float  # −1…1, 0 == centred
    channel: int
    port: str = ""


@dataclass(frozen=True)
class ChannelPressure:
    value: float
    channel: int
    port: str = ""


@dataclass(frozen=True)
class PolyPressure:
    note: int
    value: float
    channel: int
    port: str = ""


MIDIEvent = Union[NoteOn, NoteOff, ControlChange, PitchBend, ChannelPressure, PolyPressure]


@dataclass(frozen=True)
class Decoded:
    event: MIDIEvent | None
    debug_line: str | None
    learn: MIDIControlDescriptor | None


def decode(status: int, d1: int, d2: int, port: str = "") -> Decoded:
    """Decode one MIDI 1.0 channel-voice message exactly like ``decodeUMP``.

    Program change (0xC0) and system messages (>= 0xF0) are ignored.
    """
    d1 &= 0x7F
    d2 &= 0x7F
    cmd = status & 0xF0
    ch = status & 0x0F
    if cmd == 0x90:
        if d2 == 0:
            return Decoded(NoteOff(d1, ch, port), f"NoteOff note={d1} ch={ch + 1} via NoteOn velocity 0", None)
        return Decoded(NoteOn(d1, d2 / 127.0, ch, port), f"NoteOn note={d1} velocity={d2} ch={ch + 1}", None)
    if cmd == 0x80:
        return Decoded(NoteOff(d1, ch, port), f"NoteOff note={d1} velocity={d2} ch={ch + 1}", None)
    if cmd == 0xB0:
        return Decoded(ControlChange(d1, d2 / 127.0, ch, port), f"CC {d1} value={d2} ch={ch + 1}",
                       MIDIControlDescriptor(MIDIControlKind.cc, d1, ch))
    if cmd == 0xA0:
        return Decoded(PolyPressure(d1, d2 / 127.0, ch, port), f"PolyPressure note={d1} value={d2} ch={ch + 1}", None)
    if cmd == 0xD0:
        return Decoded(ChannelPressure(d1 / 127.0, ch, port), f"ChannelPressure value={d1} ch={ch + 1}", None)
    if cmd == 0xE0:
        raw = (d2 << 7) | d1
        v = max(-1.0, min(1.0, (raw - 8192.0) / 8192.0))
        return Decoded(PitchBend(v, ch, port), f"PitchBend raw={raw} value={v:.4f} ch={ch + 1}",
                       MIDIControlDescriptor(MIDIControlKind.pitchBend, None, ch))
    return Decoded(None, None, None)


# -- monitor -------------------------------------------------------------------


def medium_time(now: _dt.datetime | None = None) -> str:
    """``DateFormatter.localizedString(..., timeStyle: .medium)`` for en_US: ``3:04:05 PM``."""
    now = now or _dt.datetime.now()
    h = now.hour % 12 or 12
    return f"{h}:{now.minute:02d}:{now.second:02d} {'AM' if now.hour < 12 else 'PM'}"


class MIDIMonitor:
    """Newest-first ring of ``"{time}  {line}"`` strings (max 24), thread-safe."""

    MAX_LINES = 24

    def __init__(self, enabled: bool = True, clock: Callable[[], str] = medium_time,
                 on_change: Callable[[], None] | None = None):
        self.enabled = enabled
        self._clock = clock
        self._lines: list[str] = []
        self._lock = threading.Lock()
        self.on_change = on_change

    def record(self, line: str) -> None:
        if not self.enabled:
            return
        with self._lock:
            self._lines.insert(0, f"{self._clock()}  {line}")
            del self._lines[self.MAX_LINES:]
        cb = self.on_change
        if cb:
            try:
                cb()
            except Exception:  # pragma: no cover - UI hook
                log.exception("MIDI monitor on_change failed")

    def lines(self) -> list[str]:
        with self._lock:
            return list(self._lines)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()


# -- backends --------------------------------------------------------------------


class _Backend:
    name = "none"

    def list_names(self) -> list[str]:
        return []

    def open(self, index: int, name: str, sink: "queue.SimpleQueue") -> Any:
        raise OSError("no MIDI backend")

    def close(self, handle: Any) -> None:
        pass


class _WinMMBackend(_Backend):
    name = "winmm"

    def list_names(self) -> list[str]:
        return winmm.list_devices()

    def open(self, index, name, sink):
        return winmm.open_port(index, sink, name)

    def close(self, handle):
        handle.close()


class _RtMidiBackend(_Backend):
    """python-rtmidi (mido's default backend) used directly for lower overhead."""

    name = "rtmidi"

    def __init__(self):
        import rtmidi  # noqa: F401 - raises ImportError if missing
        self._rtmidi = rtmidi
        self._probe = rtmidi.MidiIn()

    def list_names(self) -> list[str]:
        try:
            return list(self._probe.get_ports())
        except Exception:
            return []

    def open(self, index, name, sink):
        mi = self._rtmidi.MidiIn()
        mi.ignore_types(sysex=True, timing=True, active_sense=True)
        t0 = time.monotonic()
        put = sink.put

        def _cb(event, _data=None):  # rtmidi thread: enqueue only
            msg = event[0]
            if msg:
                put((index, msg[0], msg[1] if len(msg) > 1 else 0, msg[2] if len(msg) > 2 else 0,
                     int((time.monotonic() - t0) * 1000)))

        mi.open_port(index, "LemmingsStudio In")
        mi.set_callback(_cb)
        mi._lemmings_cb = _cb  # keep alive
        return mi

    def close(self, handle):
        try:
            handle.cancel_callback()
            handle.close_port()
            handle.delete()
        except Exception:
            pass


def _make_backend(kind: str | None) -> _Backend:
    kind = (kind or ("winmm" if sys.platform == "win32" else "rtmidi")).lower()
    if kind == "winmm" and winmm.available():
        return _WinMMBackend()
    if kind in ("rtmidi", "mido", "winmm"):
        try:
            return _RtMidiBackend()
        except Exception as exc:  # ImportError or no ALSA sequencer, etc.
            log.info("MIDI: rtmidi backend unavailable (%s); MIDI input disabled", exc)
    return _Backend()


# -- manager -------------------------------------------------------------------

Listener = Callable[[MIDIEvent], None]


class MIDIInputManager:
    """Merges every MIDI input (optionally filtered by name) into one event stream.

    Public API: ``start()``, ``stop()``, ``refresh()``, ``source_names``,
    ``open_names``, ``set_listener(cb)``, ``enabled``, ``learn_control``,
    ``on_debug_event``, ``on_sources_changed``, ``monitor``.
    ``enabled = False`` drops note/CC/etc. events before the listener (mirrors the
    ``midiInputEnabled`` guard of handleMIDI); the monitor and learn hook still fire.
    """

    def __init__(self, name_filter: Iterable[str] | None = None, backend: str | None = None,
                 auto_refresh_interval: float = 2.0, monitor: MIDIMonitor | None = None):
        self.name_filter: list[str] = [s for s in (name_filter or []) if s]
        self.enabled = True
        self.auto_refresh_interval = auto_refresh_interval
        self.monitor = monitor or MIDIMonitor()
        self.learn_control: Callable[[MIDIControlDescriptor], None] | None = None
        self.on_debug_event: Callable[[str], None] | None = None
        self.on_sources_changed: Callable[[list[str]], None] | None = None
        self._listener: Listener | None = None
        self._backend_kind = backend
        self._backend: _Backend | None = None
        self._queue: "queue.SimpleQueue[Any]" = queue.SimpleQueue()
        self._ports: dict[int, tuple[str, Any]] = {}
        self._names: list[str] = []
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._running = False

    # -- properties
    @property
    def source_names(self) -> list[str]:
        with self._lock:
            return list(self._names)

    @property
    def open_names(self) -> list[str]:
        with self._lock:
            return [n for n, _ in self._ports.values()]

    @property
    def backend_name(self) -> str:
        return self._backend.name if self._backend else "none"

    def set_listener(self, cb: Listener | None) -> None:
        self._listener = cb

    def set_name_filter(self, names: Iterable[str]) -> None:
        self.name_filter = [s for s in names if s]
        if self._running:
            self._reopen_all()

    def _wanted(self, name: str) -> bool:
        if not self.name_filter:
            return True
        low = name.lower()
        return any(f.lower() in low for f in self.name_filter)

    # -- lifecycle
    def start(self) -> None:
        if self._running:
            return
        self._backend = _make_backend(self._backend_kind)
        self._running = True
        self._reopen_all()
        self._thread = threading.Thread(target=self._dispatch_loop, name="LemmingsMIDIDispatch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._close_all()
        self._queue.put(None)
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._thread = None

    def refresh(self) -> bool:
        """Re-enumerate ports; reopen everything if the device list changed. Returns True on change."""
        if not self._running or self._backend is None:
            return False
        names = self._backend.list_names()
        with self._lock:
            changed = names != self._names
        if changed:
            self._reopen_all(names)
        return changed

    def _close_all(self) -> None:
        with self._lock:
            ports, self._ports = self._ports, {}
        for _, handle in ports.values():
            try:
                self._backend.close(handle) if self._backend else None
            except Exception:
                log.exception("MIDI: closing port failed")

    def _reopen_all(self, names: list[str] | None = None) -> None:
        if self._backend is None:
            return
        self._close_all()
        names = self._backend.list_names() if names is None else names
        opened: dict[int, tuple[str, Any]] = {}
        for i, name in enumerate(names):
            if not self._wanted(name):
                continue
            try:
                opened[i] = (name, self._backend.open(i, name, self._queue))
            except Exception as exc:
                log.warning("MIDI: could not open input %r: %s", name, exc)
        with self._lock:
            self._ports = opened
            self._names = list(names)
        cb = self.on_sources_changed
        if cb:
            try:
                cb(list(names))
            except Exception:
                log.exception("MIDI on_sources_changed failed")

    # -- dispatch
    def feed_raw(self, status: int, d1: int, d2: int, port_index: int = -1, timestamp: int = 0) -> None:
        """Inject a raw message (tests / virtual keyboard). Goes through the same queue."""
        self._queue.put((port_index, status, d1, d2, timestamp))

    def process_raw(self, item: tuple[int, int, int, int, int]) -> None:
        """Decode + deliver one raw tuple on the calling thread (dispatcher or tests)."""
        idx, status, d1, d2, _ts = item
        with self._lock:
            port = self._ports.get(idx, ("", None))[0]
        d = decode(status, d1, d2, port)
        if d.debug_line is not None:
            self.monitor.record(d.debug_line)
            cb = self.on_debug_event
            if cb:
                cb(d.debug_line)
        if d.learn is not None and self.learn_control:
            self.learn_control(d.learn)
        if d.event is not None and self.enabled and self._listener:
            self._listener(d.event)

    def _dispatch_loop(self) -> None:
        next_refresh = time.monotonic() + self.auto_refresh_interval
        while self._running:
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                item = False
            if item is None:
                break
            if item is not False:
                try:
                    self.process_raw(item)
                except Exception:
                    log.exception("MIDI: listener raised")
            if self.auto_refresh_interval > 0 and time.monotonic() >= next_refresh:
                next_refresh = time.monotonic() + self.auto_refresh_interval
                try:
                    self.refresh()
                except Exception:
                    log.exception("MIDI: hot-plug refresh failed")
