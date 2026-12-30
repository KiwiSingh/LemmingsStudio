"""In-process VST3 hosting via pedalboard (Windows replacement for Plugins/AUHosting.swift).

``Vst3Effect(AudioEffect)`` and ``Vst3Instrument(Instrument)`` wrap a
``pedalboard.VST3Plugin``. The C# port only indexed VST3s and bypassed them
(legacy-csharp Vst3PluginService.cs); this module actually processes audio.

Parameters
    Every plug-in parameter is exposed as a ``ParamInfo`` whose id is pedalboard's
    python name (stable across sessions for the same plug-in build) and whose range
    is the VST3 *normalized* range 0…1 (``AudioProcessorParameter.raw_value``). This
    is the native VST3 parameter space, so automation, MIDI learn and the AI agent
    all work without guessing per-parameter value→raw mappings.
    :meth:`display_value` returns the plug-in's own text for a parameter.

Thread safety
    UI / MIDI / AI threads call ``set_param``/``set_value``/``note_on``/state setters;
    the render thread calls ``process``/``render_stereo``. Parameter writes and MIDI
    go into pending queues guarded by a small lock and are applied at the start of the
    next block ON the render thread. A second lock (``_proc_lock``) serialises
    processing with state get/set, reset and unload, so ``raw_state`` is never read
    while the plug-in is mid-block. If nothing is rendering (engine stopped), call
    :meth:`flush_pending` before saving.

Graceful degradation
    ``make_external_effect`` / ``make_external_instrument`` return ``None`` when
    pedalboard is missing (e.g. a native ARM64 Python build — pedalboard ships
    x64-only Windows wheels), the slot isn't a VST3, the path is gone, or loading
    fails/crashes with an exception. ``last_load_error`` holds the reason.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import deque
from typing import Any, Protocol, runtime_checkable

import numpy as np

from ..core.automation import ParamInfo
from ..core.model import ExternalPluginSlot, PluginFormat, PluginRole
from ..dsp.base import AudioEffect, Instrument

log = logging.getLogger(__name__)

last_load_error: str = ""


def pedalboard_available() -> bool:
    try:
        import pedalboard  # noqa: F401
        return True
    except Exception:
        return False


@runtime_checkable
class HostedParamSurface(Protocol):
    """What the AI sound agent needs to patch a hosted plug-in."""

    def parameters(self) -> list[tuple[str, str, float, float]]: ...

    def set_value(self, pid: str, value: float) -> None: ...


class _Vst3Core:
    """Shared plug-in lifecycle / parameter / state logic for effect + instrument."""

    def _init_core(self, path: str, plugin_name: str | None, display_name: str) -> None:
        self.path = path
        self.plugin_name = plugin_name
        self.display_name = display_name
        self._plugin: Any = None
        self._load_error: str = ""
        self._params: list[ParamInfo] = []
        self._param_objs: dict[str, Any] = {}
        self._values: dict[str, float] = {}
        self._pending: dict[str, float] = {}
        self._pending_state: bytes | None = None
        self._lock = threading.Lock()        # pending queues
        self._proc_lock = threading.RLock()  # plug-in instance access
        self.latency_samples = 0

    # -- loading -------------------------------------------------------------
    @property
    def loaded(self) -> bool:
        return self._plugin is not None

    @property
    def load_error(self) -> str:
        return self._load_error

    @property
    def plugin(self) -> Any:
        return self._plugin

    def ensure_loaded(self) -> bool:
        """Lazily instantiate the plug-in. Call off the render thread (can take seconds)."""
        if self._plugin is not None:
            return True
        if self._load_error:
            return False
        try:
            import pedalboard  # type: ignore
        except Exception as exc:
            self._load_error = f"pedalboard unavailable: {exc}"
            return False
        if not self.path or not os.path.exists(self.path):
            self._load_error = f"VST3 path not found: {self.path}"
            return False
        try:
            try:
                plug = pedalboard.VST3Plugin(self.path, plugin_name=self.plugin_name) if self.plugin_name \
                    else pedalboard.VST3Plugin(self.path)
            except Exception as exc:
                # Shell bundles (several plug-ins per file) require a plugin_name.
                names = list(pedalboard.VST3Plugin.get_plugin_names_for_file(self.path))
                if not names:
                    raise
                pick = next((n for n in names if n.lower() == (self.display_name or "").lower()), names[0])
                log.info("VST3 %s: retrying with plugin_name=%r after %s", self.path, pick, exc)
                plug = pedalboard.VST3Plugin(self.path, plugin_name=pick)
                self.plugin_name = pick
        except Exception as exc:
            self._load_error = f"Could not load {self.display_name}: {exc}"
            log.warning(self._load_error)
            return False
        with self._proc_lock:
            self._plugin = plug
            self._index_parameters()
            try:
                self.latency_samples = int(plug.reported_latency_samples or 0)
            except Exception:
                self.latency_samples = 0
        return True

    def _index_parameters(self) -> None:
        params: list[ParamInfo] = []
        objs: dict[str, Any] = {}
        values: dict[str, float] = {}
        try:
            items = list(self._plugin.parameters.items())
        except Exception:
            items = []
        for pid, p in items:
            try:
                name = str(getattr(p, "name", pid) or pid)
                params.append(ParamInfo(pid, name, 0.0, 1.0))
                objs[pid] = p
                values[pid] = float(p.raw_value)
            except Exception:
                continue
        self._params, self._param_objs, self._values = params, objs, values

    def unload(self) -> None:
        with self._proc_lock:
            self._plugin = None
            self._param_objs.clear()

    # -- params ---------------------------------------------------------------
    @property
    def automatable_params(self) -> list[ParamInfo]:
        return list(self._params)

    def set_param(self, pid: str, value: float) -> None:
        v = min(max(float(value), 0.0), 1.0)
        with self._lock:
            self._pending[pid] = v
            self._values[pid] = v

    def get_param(self, pid: str) -> float:
        with self._lock:
            return float(self._values.get(pid, 0.0))

    def display_value(self, pid: str) -> str:
        p = self._param_objs.get(pid)
        try:
            return str(p.string_value) if p is not None else ""
        except Exception:
            return ""

    # HostedParamSurface
    def parameters(self) -> list[tuple[str, str, float, float]]:
        return [(p.id, p.name, p.min, p.max) for p in self._params]

    def set_value(self, pid: str, value: float) -> None:
        if pid not in self._param_objs:
            raise KeyError(pid)
        self.set_param(pid, value)

    def _apply_pending(self) -> None:
        """Render thread: drain queued parameter / state changes into the plug-in."""
        with self._lock:
            pending, self._pending = self._pending, {}
            state, self._pending_state = self._pending_state, None
        if state is not None:
            self._set_state_now(state)
        for pid, v in pending.items():
            p = self._param_objs.get(pid)
            if p is not None:
                try:
                    p.raw_value = v
                except Exception:
                    log.debug("VST3 param %s rejected", pid)

    def flush_pending(self) -> None:
        """Apply queued changes now (use when the engine isn't rendering)."""
        if self._plugin is None:
            return
        with self._proc_lock:
            self._apply_pending()

    # -- state -----------------------------------------------------------------
    def get_state(self) -> bytes | None:
        """Opaque plug-in state (``raw_state``) for ``ExternalPluginSlot.state``."""
        if self._plugin is None:
            return None
        with self._proc_lock:
            self._apply_pending()
            try:
                return bytes(self._plugin.raw_state)
            except Exception as exc:
                log.warning("VST3 get_state failed for %s: %s", self.display_name, exc)
                return None

    def set_state(self, data: bytes | None, immediate: bool = False) -> None:
        """Restore state. Queued for the render thread unless ``immediate``."""
        if not data:
            return
        if immediate or self._plugin is None:
            if self._plugin is not None:
                with self._proc_lock:
                    self._set_state_now(data)
            else:
                with self._lock:
                    self._pending_state = bytes(data)
            return
        with self._lock:
            self._pending_state = bytes(data)

    def _set_state_now(self, data: bytes) -> None:
        try:
            self._plugin.raw_state = data
        except Exception as exc:
            log.warning("VST3 set_state failed for %s: %s", self.display_name, exc)
            return
        for pid, p in self._param_objs.items():
            try:
                self._values[pid] = float(p.raw_value)
            except Exception:
                pass


    # -- latency / FIFO (shared by effects and instruments) ----------------------
    def current_latency_samples(self) -> int:
        """Plug-in latency as currently reported (plug-ins may change it at runtime).

        Invariant relied on by the engine's delay compensation: a node's output is
        delayed by exactly this many samples. pedalboard withholds that many samples
        on the first streaming call; the FIFO re-inserts them as leading silence.
        """
        plug = self._plugin
        if plug is None:
            return 0
        try:
            self.latency_samples = max(0, int(plug.reported_latency_samples or 0))
        except Exception:
            pass
        return self.latency_samples

    def _fifo_init(self) -> None:
        self._fifo_l: deque[np.ndarray] = deque()
        self._fifo_r: deque[np.ndarray] = deque()
        self._fifo_len = 0

    def _fifo_clear(self) -> None:
        self._fifo_l.clear()
        self._fifo_r.clear()
        self._fifo_len = 0

    def _fifo_emit(self, out: np.ndarray, L: np.ndarray, R: np.ndarray, n: int) -> None:
        """Write plug-in output to L/R keeping sample continuity: short returns become
        *leading* silence (a constant delay), never gaps at the end of the block."""
        got = out.shape[1] if out.ndim == 2 else 0
        right = out[1 if out.shape[0] > 1 else 0] if got else None
        if got == n and self._fifo_len == 0:
            L[:n] = out[0]
            R[:n] = right
            return
        if got:
            self._fifo_l.append(out[0].copy())
            self._fifo_r.append(right.copy())
            self._fifo_len += got
        self._drain_fifo(L, R, n)

    def _drain_fifo(self, L: np.ndarray, R: np.ndarray, n: int) -> None:
        pad = max(0, n - self._fifo_len)
        L[:pad] = 0.0
        R[:pad] = 0.0
        pos = pad
        while pos < n and self._fifo_l:
            a, b = self._fifo_l[0], self._fifo_r[0]
            take = min(len(a), n - pos)
            L[pos:pos + take] = a[:take]
            R[pos:pos + take] = b[:take]
            if take == len(a):
                self._fifo_l.popleft()
                self._fifo_r.popleft()
            else:
                self._fifo_l[0] = a[take:]
                self._fifo_r[0] = b[take:]
            self._fifo_len -= take
            pos += take

class Vst3Effect(_Vst3Core, AudioEffect):
    """Stereo in-place VST3 effect processed block-by-block with ``reset=False``."""

    def __init__(self, path: str, plugin_name: str | None = None, display_name: str = "VST3",
                 sample_rate: float = 44100.0):
        AudioEffect.__init__(self)
        self._init_core(path, plugin_name, display_name)
        self.sr = float(sample_rate)
        self._fifo_init()
        self._primed = False

    def set_sample_rate(self, sr: float) -> None:
        if float(sr) != self.sr:
            self.sr = float(sr)
            self.reset()

    def reset(self) -> None:
        with self._proc_lock:
            if self._plugin is not None:
                try:
                    self._plugin.reset()
                except Exception:
                    pass
            self._fifo_clear()
            self._primed = False

    def process(self, L: np.ndarray, R: np.ndarray, n: int) -> None:
        if self.bypassed or n <= 0 or self._plugin is None:
            return
        with self._proc_lock:
            if self._plugin is None:
                return
            self._apply_pending()
            buf = np.empty((2, n), dtype=np.float32)
            buf[0] = L[:n]
            buf[1] = R[:n]
            try:
                out = self._plugin.process(buf, self.sr, buffer_size=n, reset=False)
            except Exception as exc:
                log.error("VST3 %s process failed, bypassing: %s", self.display_name, exc)
                self.bypassed = True
                return
            out = np.asarray(out, dtype=np.float32)
            if out.ndim == 1:
                out = np.vstack([out, out])
            # Plug-in buffered internally (latency) → FIFO, zero-padded at the start.
            self._fifo_emit(out, L, R, n)

class Vst3Instrument(_Vst3Core, Instrument):
    """VST3 instrument rendered per block from queued MIDI (``reset=False``)."""

    def __init__(self, path: str, plugin_name: str | None = None, display_name: str = "VST3",
                 sample_rate: float = 44100.0):
        Instrument.__init__(self)
        self._init_core(path, plugin_name, display_name)
        self.name = display_name
        self.sr = float(sample_rate)
        self._midi: list[bytes] = []
        self._held: set[tuple[int, int]] = set()
        self._scratch = np.zeros(0, dtype=np.float32)
        self._fifo_init()

    def set_sample_rate(self, sr: float) -> None:
        if float(sr) != self.sr:
            self.sr = float(sr)
            self.reset()

    def reset(self) -> None:
        with self._proc_lock:
            if self._plugin is not None:
                try:
                    self._plugin.reset()
                except Exception:
                    pass
            self._fifo_clear()

    # -- MIDI in (any thread) ---------------------------------------------------
    def _send(self, *data: int) -> None:
        with self._lock:
            self._midi.append(bytes(d & 0xFF for d in data))

    def note_on(self, note: int, velocity: float, channel: int = 0) -> None:
        vel = max(1, min(127, int(round(float(velocity) * 127))))
        with self._lock:
            self._held.add((channel & 0x0F, note & 0x7F))
        self._send(0x90 | (channel & 0x0F), note & 0x7F, vel)

    def note_off(self, note: int, channel: int = 0) -> None:
        with self._lock:
            self._held.discard((channel & 0x0F, note & 0x7F))
        self._send(0x80 | (channel & 0x0F), note & 0x7F, 0)

    def all_notes_off(self) -> None:
        with self._lock:
            held, self._held = self._held, set()
        for ch, note in held:
            self._send(0x80 | ch, note, 0)
        for ch in range(16):
            self._send(0xB0 | ch, 123, 0)  # All Notes Off
            self._send(0xB0 | ch, 64, 0)   # sustain up

    def control_change(self, number: int, value01: float, channel: int = 0) -> None:
        self._send(0xB0 | (channel & 0x0F), number & 0x7F, int(round(min(max(value01, 0.0), 1.0) * 127)))

    def pitch_bend(self, value: float, channel: int = 0, range_semitones: int = 2) -> None:
        raw = int(round((min(max(float(value), -1.0), 1.0) + 1.0) * 8192.0))
        raw = min(max(raw, 0), 16383)
        self._send(0xE0 | (channel & 0x0F), raw & 0x7F, (raw >> 7) & 0x7F)

    def pressure(self, value: float, note: int | None = None, channel: int = 0) -> None:
        v = int(round(min(max(float(value), 0.0), 1.0) * 127))
        if note is None:
            self._send(0xD0 | (channel & 0x0F), v)
        else:
            self._send(0xA0 | (channel & 0x0F), note & 0x7F, v)

    def timbre(self, value: float, channel: int = 0) -> None:
        self.control_change(74, value, channel)

    # -- render thread ----------------------------------------------------------------
    def render_stereo(self, L: np.ndarray, R: np.ndarray, n: int) -> bool:
        if n <= 0:
            return True
        if self._plugin is None:
            L[:n] = 0.0
            R[:n] = 0.0
            return True
        with self._lock:
            msgs, self._midi = self._midi, []
        with self._proc_lock:
            if self._plugin is None:
                L[:n] = 0.0
                R[:n] = 0.0
                return True
            self._apply_pending()
            try:
                out = self._plugin.process([(m, 0.0) for m in msgs], duration=n / self.sr, sample_rate=self.sr,
                                           num_channels=2, buffer_size=n, reset=False)
            except Exception as exc:
                log.error("VST3 %s render failed: %s", self.display_name, exc)
                L[:n] = 0.0
                R[:n] = 0.0
                return True
        out = np.asarray(out, dtype=np.float32)
        if out.ndim == 1:
            out = out.reshape(1, -1)
        if out.shape[1] > n:
            out = out[:, :n]
        # Short returns (plug-in latency) become leading silence, like Vst3Effect.
        self._fifo_emit(out, L, R, n)
        return True

    def render(self, out: np.ndarray, n: int) -> None:
        if len(self._scratch) < 2 * n:
            self._scratch = np.zeros(2 * n, dtype=np.float32)
        L, R = self._scratch[:n], self._scratch[n:2 * n]
        self.render_stereo(L, R, n)
        out[:n] = (L + R) * 0.5


# -- factories -----------------------------------------------------------------------

def _slot_plugin_name(slot: ExternalPluginSlot) -> str | None:
    return getattr(slot, "plugin_name", None)


def _make(cls, slot: ExternalPluginSlot, sample_rate: float):
    global last_load_error
    if slot.format is not PluginFormat.vst3 or not slot.path:
        last_load_error = f"{slot.name}: only VST3 plug-ins can be hosted on Windows ({slot.format.value})."
        return None
    node = cls(slot.path, _slot_plugin_name(slot), slot.name, sample_rate)
    if not node.ensure_loaded():
        last_load_error = node.load_error
        return None
    if slot.state:
        node.set_state(slot.state, immediate=True)
    last_load_error = ""
    return node


def make_external_effect(slot: ExternalPluginSlot, sample_rate: float) -> AudioEffect | None:
    """Instantiate a hosted VST3 effect for ``slot`` (restoring ``slot.state``) or None."""
    node = _make(Vst3Effect, slot, sample_rate)
    if node is not None and node.plugin is not None and getattr(node.plugin, "is_instrument", False) \
            and not getattr(node.plugin, "is_effect", True):
        log.info("%s is an instrument; hosting it as an effect anyway (audio input ignored)", slot.name)
    return node


def make_external_instrument(slot: ExternalPluginSlot, sample_rate: float) -> Instrument | None:
    """Instantiate a hosted VST3 instrument for ``slot`` (restoring ``slot.state``) or None."""
    if slot.role is PluginRole.effect:
        global last_load_error
        last_load_error = f"{slot.name} is classified as an effect, not an instrument."
        return None
    return _make(Vst3Instrument, slot, sample_rate)


def capture_slot_state(slot: ExternalPluginSlot, node: Any) -> None:
    """Copy the live plug-in state into ``slot.state`` before saving a project."""
    if isinstance(node, _Vst3Core):
        st = node.get_state()
        if st:
            slot.state = st
