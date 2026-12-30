"""Realtime audio output.

A dedicated render thread pulls blocks from `AudioEngine.render` into a small
ring buffer; the PortAudio callback only copies from that ring. Keeping Python
DSP work off the callback thread means GUI activity (which holds the GIL) can't
starve the driver; the cost is ~2 extra blocks of output latency.
"""
from __future__ import annotations

import logging
import threading
import time

import numpy as np

from .engine import AudioEngine

log = logging.getLogger(__name__)


class _Ring:
    def __init__(self, capacity: int):
        self.buf = np.zeros((capacity, 2), dtype=np.float32)
        self.cap = capacity
        self.r = 0
        self.w = 0
        self.count = 0
        self.lock = threading.Lock()
        self.space = threading.Condition(self.lock)

    def clear(self):
        with self.lock:
            self.r = self.w = self.count = 0

    def write(self, block: np.ndarray):
        n = len(block)
        with self.lock:
            n = min(n, self.cap - self.count)
            first = min(n, self.cap - self.w)
            self.buf[self.w:self.w + first] = block[:first]
            if n > first:
                self.buf[:n - first] = block[first:n]
            self.w = (self.w + n) % self.cap
            self.count += n

    def read_into(self, out: np.ndarray) -> int:
        n = len(out)
        with self.lock:
            take = min(n, self.count)
            first = min(take, self.cap - self.r)
            out[:first] = self.buf[self.r:self.r + first]
            if take > first:
                out[first:take] = self.buf[:take - first]
            self.r = (self.r + take) % self.cap
            self.count -= take
            self.space.notify()
        if take < n:
            out[take:] = 0
        return take


def list_output_devices() -> list[dict]:
    try:
        import sounddevice as sd
        hostapis = sd.query_hostapis()
        out = []
        for i, d in enumerate(sd.query_devices()):
            if d["max_output_channels"] > 0:
                api = hostapis[d["hostapi"]]["name"]
                out.append({"index": i, "name": d["name"], "hostapi": api, "label": f"{d['name']} [{api}]",
                            "default_samplerate": d["default_samplerate"], "channels": d["max_output_channels"]})
        return out
    except Exception:
        return []


class AudioOutput:
    """Owns the PortAudio output stream + render-ahead thread."""

    def __init__(self, engine: AudioEngine):
        self.engine = engine
        self.stream = None
        self.block = 512
        self.device_label = "System Default"
        self.ring = _Ring(8192)
        self.running = False
        self.thread: threading.Thread | None = None
        self.underruns = 0
        self.status = "Audio output stopped"
        self.actual_sample_rate = engine.sample_rate
        self._lock = threading.Lock()
        self.on_sample_rate_changed = None

    @property
    def is_running(self) -> bool:
        return self.running

    def _find_device(self, label: str):
        if not label or label == "System Default":
            return None
        for d in list_output_devices():
            if d["label"] == label or d["name"] == label:
                return d["index"]
        return None

    def start(self, device_label: str | None = None, sample_rate: float | None = None, block: int | None = None) -> str:
        with self._lock:
            self._stop_locked()
            try:
                import sounddevice as sd
            except Exception as exc:  # pragma: no cover - only without PortAudio
                self.status = f"⚠️ Audio output unavailable: {exc}"
                return self.status
            if device_label is not None:
                self.device_label = device_label
            if block:
                self.block = int(block)
            sr = float(sample_rate or self.engine.sample_rate)
            device = self._find_device(self.device_label)
            extra = None
            try:
                info = sd.query_devices(device if device is not None else sd.default.device[1])
                if "WASAPI" in sd.query_hostapis(info["hostapi"])["name"]:
                    try:
                        extra = sd.WasapiSettings(auto_convert=True)
                    except TypeError:
                        extra = None
            except Exception:
                info = None
            attempts = [sr]
            if info is not None and abs(info["default_samplerate"] - sr) > 1:
                attempts.append(float(info["default_samplerate"]))
            last_err = None
            for rate in attempts:
                try:
                    self.stream = sd.OutputStream(samplerate=rate, blocksize=self.block, device=device, channels=2,
                                                  dtype="float32", callback=self._callback, latency="low",
                                                  extra_settings=extra)
                    self.actual_sample_rate = rate
                    break
                except Exception as exc:
                    last_err = exc
                    self.stream = None
            if self.stream is None:
                self.status = f"⚠️ Could not open audio output ({self.device_label}): {last_err}"
                log.warning(self.status)
                return self.status
            if abs(self.actual_sample_rate - self.engine.sample_rate) > 1:
                self.engine.set_sample_rate(self.actual_sample_rate)
                if self.on_sample_rate_changed:
                    self.on_sample_rate_changed(self.actual_sample_rate)
            self.ring = _Ring(max(4096, self.block * 8))
            self.running = True
            self.thread = threading.Thread(target=self._render_loop, name="LemmingsRender", daemon=True)
            self.thread.start()
            self.stream.start()
            lat = float(getattr(self.stream, "latency", 0.0) or 0.0)
            self.engine.transport.latency_seconds = lat + (self.block * 2) / self.actual_sample_rate
            self.status = (f"Audio: {self.device_label} · {int(self.actual_sample_rate)} Hz · buffer {self.block} · "
                           f"{lat * 1000:.0f} ms")
            return self.status

    def _stop_locked(self):
        self.running = False
        if self.thread is not None:
            with self.ring.lock:
                self.ring.space.notify_all()
            self.thread.join(timeout=1.0)
            self.thread = None
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
            self.stream = None

    def stop(self):
        with self._lock:
            self._stop_locked()
            self.status = "Audio output stopped"

    def _render_loop(self):
        target = self.block * 2
        while self.running:
            with self.ring.lock:
                while self.running and self.ring.count >= target:
                    self.ring.space.wait(timeout=0.05)
            if not self.running:
                break
            try:
                block = self.engine.render_offline_block(self.block)
            except Exception:  # never let a DSP error kill audio
                log.exception("render error")
                block = np.zeros((self.block, 2), dtype=np.float32)
                time.sleep(0.01)
            self.ring.write(block)

    def _callback(self, outdata, frames, time_info, status):
        got = self.ring.read_into(outdata)
        if got < frames:
            self.underruns += 1
