"""ctypes WinMM MIDI-input backend (Windows only; imports cleanly elsewhere).

Replaces the C# port's NAudio ``MidiIn`` (legacy-csharp MidiService.cs) and the
macOS CoreMIDI input port (Audio/MIDIInput.swift). Design rules:

* The WinMM driver invokes ``MidiInProc`` on a driver/system thread. The Python
  callback does the absolute minimum: unpack the short message and
  ``SimpleQueue.put`` a raw ``(port_index, status, d1, d2, timestamp_ms)`` tuple.
  No decoding, no listeners, no locks beyond the queue's own.
* Every ``WINFUNCTYPE`` callback object is stored on the ``WinMMInputPort`` so it
  cannot be garbage-collected while the driver may still call it (a collected
  thunk == access violation inside winmm.dll).
* Teardown order is ``midiInStop`` → ``midiInReset`` → ``midiInClose`` and is never
  done from inside the callback (forbidden by the WinMM docs).

Long (SysEx) messages are ignored: no MIDIHDR buffers are queued, so the driver
drops them (matching macOS, which only decodes MIDI 1.0 channel-voice UMP words).
"""
from __future__ import annotations

import ctypes
import queue
import sys
from dataclasses import dataclass
from typing import Any

IS_WINDOWS = sys.platform == "win32"

# midiInOpen flags / messages (mmsystem.h)
CALLBACK_FUNCTION = 0x00030000
MIM_OPEN = 0x3C1
MIM_CLOSE = 0x3C2
MIM_DATA = 0x3C3
MIM_LONGDATA = 0x3C4
MIM_ERROR = 0x3C5
MIM_LONGERROR = 0x3C6
MIM_MOREDATA = 0x3CC
MMSYSERR_NOERROR = 0
MAXPNAMELEN = 32

RawMIDI = tuple[int, int, int, int, int]  # (port_index, status, d1, d2, timestamp_ms)


class MIDIINCAPSW(ctypes.Structure):
    _fields_ = [
        ("wMid", ctypes.c_ushort),
        ("wPid", ctypes.c_ushort),
        ("vDriverVersion", ctypes.c_uint),
        ("szPname", ctypes.c_wchar * MAXPNAMELEN),
        ("dwSupport", ctypes.c_uint32),
    ]


def unpack_short_message(param1: int) -> tuple[int, int, int]:
    """Split a packed WinMM short message (dwParam1) into (status, d1, d2)."""
    return param1 & 0xFF, (param1 >> 8) & 0x7F, (param1 >> 16) & 0x7F


_winmm: Any = None
MidiInProc: Any = None
if IS_WINDOWS:  # pragma: no cover - exercised on Windows only
    from ctypes import wintypes

    try:
        _winmm = ctypes.WinDLL("winmm")
    except OSError:
        _winmm = None
    # void CALLBACK MidiInProc(HMIDIIN, UINT wMsg, DWORD_PTR inst, DWORD_PTR p1, DWORD_PTR p2)
    MidiInProc = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.UINT, ctypes.c_size_t,
                                    ctypes.c_size_t, ctypes.c_size_t)
    if _winmm is not None:
        _winmm.midiInGetNumDevs.restype = wintypes.UINT
        _winmm.midiInGetNumDevs.argtypes = []
        _winmm.midiInGetDevCapsW.restype = wintypes.UINT
        _winmm.midiInGetDevCapsW.argtypes = [ctypes.c_size_t, ctypes.POINTER(MIDIINCAPSW), wintypes.UINT]
        _winmm.midiInOpen.restype = wintypes.UINT
        _winmm.midiInOpen.argtypes = [ctypes.POINTER(wintypes.HANDLE), wintypes.UINT, ctypes.c_size_t,
                                      ctypes.c_size_t, wintypes.DWORD]
        for _fn in ("midiInStart", "midiInStop", "midiInReset", "midiInClose"):
            getattr(_winmm, _fn).restype = wintypes.UINT
            getattr(_winmm, _fn).argtypes = [wintypes.HANDLE]


def available() -> bool:
    """True when winmm.dll could be loaded (Windows only)."""
    return _winmm is not None


def device_count() -> int:
    if _winmm is None:
        return 0
    try:
        return int(_winmm.midiInGetNumDevs())
    except OSError:
        return 0


def device_name(index: int) -> str:
    """Product name for input ``index`` (falls back to "MIDI In {i}" like MidiService.cs)."""
    if _winmm is None:
        return f"MIDI In {index}"
    caps = MIDIINCAPSW()
    try:
        rc = _winmm.midiInGetDevCapsW(index, ctypes.byref(caps), ctypes.sizeof(caps))
    except OSError:
        rc = 1
    if rc != MMSYSERR_NOERROR or not caps.szPname:
        return f"MIDI In {index}"
    return caps.szPname


def list_devices() -> list[str]:
    return [device_name(i) for i in range(device_count())]


@dataclass
class WinMMInputPort:
    """One opened WinMM input. Holds the handle AND the callback thunk alive."""

    index: int
    name: str
    handle: Any = None
    callback: Any = None  # WINFUNCTYPE thunk; MUST outlive the open handle
    open: bool = False

    def close(self) -> None:
        if _winmm is None or not self.open:
            return
        try:
            _winmm.midiInStop(self.handle)
            _winmm.midiInReset(self.handle)
            _winmm.midiInClose(self.handle)
        except OSError:
            pass
        self.open = False
        # Keep `callback` referenced until after midiInClose returned; the driver
        # is guaranteed not to call it afterwards, so it is safe to drop now.
        self.callback = None
        self.handle = None


def open_port(index: int, sink: "queue.SimpleQueue[RawMIDI]", name: str | None = None) -> WinMMInputPort:
    """Open and start input ``index``; raw messages are pushed to ``sink``.

    Raises ``OSError`` when the device can't be opened (e.g. held exclusively by
    another app — WinMM inputs are single-client on most drivers).
    """
    if _winmm is None:
        raise OSError("WinMM is not available on this platform")
    from ctypes import wintypes  # noqa: F811 - windows only

    port = WinMMInputPort(index=index, name=name or device_name(index))
    put = sink.put  # bind once; SimpleQueue.put is C-implemented and reentrant

    def _proc(_h, msg, _inst, p1, p2):  # runs on the WinMM driver thread
        if msg == MIM_DATA or msg == MIM_MOREDATA:
            put((index, p1 & 0xFF, (p1 >> 8) & 0x7F, (p1 >> 16) & 0x7F, p2 & 0xFFFFFFFF))

    port.callback = MidiInProc(_proc)
    handle = wintypes.HANDLE()
    rc = _winmm.midiInOpen(ctypes.byref(handle), index, ctypes.cast(port.callback, ctypes.c_void_p).value or 0,
                           index, CALLBACK_FUNCTION)
    if rc != MMSYSERR_NOERROR:
        port.callback = None
        raise OSError(f"midiInOpen({index}) failed with MMRESULT {rc}")
    port.handle = handle
    port.open = True
    rc = _winmm.midiInStart(handle)
    if rc != MMSYSERR_NOERROR:
        port.close()
        raise OSError(f"midiInStart({index}) failed with MMRESULT {rc}")
    return port
