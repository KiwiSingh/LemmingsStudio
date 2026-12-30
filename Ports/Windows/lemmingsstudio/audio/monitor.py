"""Optional software input monitoring (opt-in).

Port of the C# ``InputMonitoringMode.Software`` path (legacy-csharp
RecordingService.cs: ``BufferedWaveProvider`` 3 s + ``WaveOutEvent`` with
``DesiredLatency = Math.Clamp(ms, 25, 300)``). macOS deliberately disables
software loopback while recording (see ``SOFTWARE_MONITOR_DISABLED_MSG`` in
recording.py); on Windows it is offered as an explicit opt-in because many USB
mics lack direct monitoring.

Two ways to hear it:
* ``start(sample_rate)`` opens a dedicated ``sd.OutputStream`` (default), or
* ``start(sample_rate, own_stream=False)`` and have the engine call
  :meth:`mix_into` from its render thread (lowest latency when rates match).

``push`` is called from the recorder's PortAudio input thread; ``mix_into`` /
the output callback from the output thread. A single short lock guards the
ring buffer. When more than ``latency + 1 block`` is buffered the oldest audio is
dropped so latency cannot drift (DiscardOnBufferOverflow semantics).
"""
from __future__ import annotations

import threading
from typing import Any, Callable

import numpy as np

MIN_LATENCY_MS = 25
MAX_LATENCY_MS = 300
BUFFER_SECONDS = 3.0
HARDWARE_DIRECT_MSG = ("Hardware/direct monitoring selected: LemmingsStudio will not echo the input in software. "
                       "Enable direct monitoring in your audio interface/Windows mixer if supported.")


def clamp_latency_ms(ms: float) -> int:
    return int(min(max(int(ms), MIN_LATENCY_MS), MAX_LATENCY_MS))


class RingBuffer:
    """Mono float32 ring with overflow discard."""

    def __init__(self, capacity: int):
        self.capacity = max(1, int(capacity))
        self._buf = np.zeros(self.capacity, dtype=np.float32)
        self._r = 0
        self._n = 0
        self._lock = threading.Lock()

    @property
    def available(self) -> int:
        return self._n

    def write(self, x: np.ndarray) -> None:
        x = np.asarray(x, dtype=np.float32).reshape(-1)
        with self._lock:
            if len(x) >= self.capacity:
                x = x[-self.capacity:]
                self._r, self._n = 0, 0
            overflow = self._n + len(x) - self.capacity
            if overflow > 0:  # drop oldest
                self._r = (self._r + overflow) % self.capacity
                self._n -= overflow
            w = (self._r + self._n) % self.capacity
            first = min(len(x), self.capacity - w)
            self._buf[w:w + first] = x[:first]
            if first < len(x):
                self._buf[:len(x) - first] = x[first:]
            self._n += len(x)

    def read(self, out: np.ndarray, n: int) -> int:
        with self._lock:
            k = min(n, self._n)
            first = min(k, self.capacity - self._r)
            out[:first] = self._buf[self._r:self._r + first]
            if first < k:
                out[first:k] = self._buf[:k - first]
            self._r = (self._r + k) % self.capacity
            self._n -= k
        if k < n:
            out[k:n] = 0.0
        return k

    def discard_to(self, keep: int) -> None:
        with self._lock:
            if self._n > keep:
                drop = self._n - keep
                self._r = (self._r + drop) % self.capacity
                self._n = keep

    def clear(self) -> None:
        with self._lock:
            self._r = self._n = 0


class SoftwareInputMonitor:
    """Echo the recorded input to an output with bounded latency. Use headphones."""

    def __init__(self, latency_ms: float = 80, gain: float = 1.0, output_device: Any = None,
                 stream_factory: Callable[..., Any] | None = None):
        self.latency_ms = clamp_latency_ms(latency_ms)
        self.gain = float(gain)
        self.output_device = output_device
        self._stream_factory = stream_factory
        self._stream: Any = None
        self.sample_rate = 48000.0
        self.ring = RingBuffer(int(self.sample_rate * BUFFER_SECONDS))
        self._scratch = np.zeros(0, dtype=np.float32)
        self.running = False

    @property
    def status_message(self) -> str:
        return (f"Software input monitoring enabled ({self.latency_ms} ms target latency). "
                "Use headphones to avoid feedback.")

    @property
    def target_frames(self) -> int:
        return int(self.sample_rate * self.latency_ms / 1000.0)

    def start(self, sample_rate: float, own_stream: bool = True) -> None:
        self.sample_rate = float(sample_rate)
        self.ring = RingBuffer(int(self.sample_rate * BUFFER_SECONDS))
        self.running = True
        if own_stream:
            factory = self._stream_factory
            if factory is None:
                import sounddevice as sd
                factory = sd.OutputStream
            self._stream = factory(samplerate=self.sample_rate, channels=2, dtype="float32",
                                   device=self.output_device, latency=self.latency_ms / 1000.0,
                                   callback=self._out_callback)
            self._stream.start()

    def stop(self) -> None:
        self.running = False
        s, self._stream = self._stream, None
        if s is not None:
            for m in ("stop", "close"):
                try:
                    getattr(s, m)()
                except Exception:
                    pass
        self.ring.clear()

    def push(self, block: np.ndarray) -> None:
        if self.running:
            self.ring.write(block)

    def _pull(self, n: int) -> np.ndarray:
        self.ring.discard_to(self.target_frames + n)
        if len(self._scratch) < n:
            self._scratch = np.zeros(n, dtype=np.float32)
        buf = self._scratch[:n]
        self.ring.read(buf, n)
        if self.gain != 1.0:
            buf *= self.gain
        return buf

    def _out_callback(self, outdata: np.ndarray, frames: int, _t: Any, _s: Any) -> None:
        buf = self._pull(frames)
        outdata[:frames, 0] = buf
        if outdata.shape[1] > 1:
            outdata[:frames, 1] = buf

    def mix_into(self, L: np.ndarray, R: np.ndarray, n: int) -> None:
        """Engine render-thread hook: add monitored input to the output block."""
        if not self.running:
            return
        buf = self._pull(n)
        L[:n] += buf
        R[:n] += buf
