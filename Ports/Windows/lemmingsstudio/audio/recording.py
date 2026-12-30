"""Audio recorder (microphones / line-in). Port of ``AudioRecorder`` in Audio/Recording.swift.

Like macOS, capture runs on its OWN input stream (``sounddevice.InputStream`` on the
chosen PortAudio device) separate from the playback engine, so picking an input can
never reset the arrangement engine mid-record. The selected channel of the device
is captured mono into a float32 buffer.

Threading model (no Qt here)
----------------------------
* PortAudio callback thread: ``_callback`` copies the selected channel into a
  preallocated, geometrically-growing numpy buffer under ``_lock``, updates the
  level meter (0.8 / 0.2 smoothing) and the received-buffer counter, and feeds the
  optional software monitor. It never touches the project model.
* UI thread (the app calls these): ``start(track, ...)`` creates and appends the
  provisional clip; ``poll()`` — call from a ~15 Hz UI timer — updates the
  provisional clip's samples (zero-copy view of the capture buffer, ~12 Hz) and
  ``length_beats_override``, runs the 0.75 s restart / 1.75 s "no callbacks"
  watchdogs, and delivers queued diagnostics; ``stop(track)`` commits; ``cancel()``.
  Therefore every model mutation happens on the thread that calls start/poll/stop.
* ``on_diagnostic(msg)`` fires synchronously when the message is produced on the
  owner (UI) thread, otherwise it is queued and delivered by the next ``poll()``.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import numpy as np

from ..core.model import AudioClip, Track
from . import devices as devmod
from .devices import SYSTEM_DEFAULT_NAME, SYSTEM_DEFAULT_UID, AudioDevice

log = logging.getLogger(__name__)

SOFTWARE_MONITOR_DISABLED_MSG = ("Software input loopback is disabled while recording; use direct monitoring on the "
                                 "interface if you need live voice monitoring.")
PREVIEW_INTERVAL = 0.08  # seconds → ~12 Hz waveform pushes (Swift: > 0.08)
RESTART_AFTER = 0.75
NO_CALLBACKS_AFTER = 1.75

StreamFactory = Callable[..., Any]


def _default_stream_factory(**kw: Any) -> Any:
    import sounddevice as sd
    return sd.InputStream(**kw)


class AudioRecorder:
    SYSTEM_DEFAULT_UID = SYSTEM_DEFAULT_UID

    def __init__(self, get_tempo: Callable[[], float], get_current_beat: Callable[[], float],
                 get_sample_rate: Callable[[], float] = lambda: 48000.0, *,
                 stream_factory: StreamFactory | None = None, device_backend: Any = None,
                 clock: Callable[[], float] = time.monotonic):
        self._get_tempo = get_tempo
        self._get_beat = get_current_beat
        self._get_sr = get_sample_rate
        self._stream_factory = stream_factory or _default_stream_factory
        self._device_backend = device_backend
        self._clock = clock
        self._owner = threading.get_ident()

        self._lock = threading.Lock()
        self._buf = np.zeros(0, dtype=np.float32)
        self._count = 0
        self._recording = False
        self._stream: Any = None
        self._capture_rate = 44100.0
        self._capture_channels = 1
        self._capture_channel_index = 0
        self._received = 0
        self._restart_attempted = False
        self._no_cb_warned = False
        self._started_at: float | None = None
        self._last_preview = 0.0
        self._last_preview_count = -1
        self._start_beat = 0.0
        self._active_track: Track | None = None
        self._active_clip: AudioClip | None = None
        self._monitor: Any = None
        self._pending_diag: list[str] = []
        self._diag_lock = threading.Lock()

        self.level = 0.0
        self.last_error: str | None = None
        self.on_diagnostic: Callable[[str], None] | None = None
        self.selected_device_uid = SYSTEM_DEFAULT_UID
        self.selected_input_device_name = SYSTEM_DEFAULT_NAME
        self.input_name = "Default Input"
        self.input_devices: list[AudioDevice] = []
        self.refresh_input_devices()
        self.refresh_input_description()

    # -- diagnostics -------------------------------------------------------------
    def _set_error(self, msg: str | None) -> None:
        if msg == self.last_error:
            return
        self.last_error = msg
        if not msg:
            return
        if threading.get_ident() == self._owner and self.on_diagnostic:
            self.on_diagnostic(msg)
        else:
            with self._diag_lock:
                self._pending_diag.append(msg)

    def _append_error(self, msg: str) -> None:
        self._set_error(" ".join(m for m in (self.last_error, msg) if m))

    # -- devices -----------------------------------------------------------------
    @property
    def is_recording(self) -> bool:
        return self._recording

    def refresh_input_devices(self) -> None:
        self.input_devices = devmod.input_devices(backend=self._device_backend)
        if not self.input_devices:
            self.input_devices = [AudioDevice(SYSTEM_DEFAULT_UID, SYSTEM_DEFAULT_NAME, -1, "", 1, 0, 48000.0, True)]
        if self.selected_device_uid != SYSTEM_DEFAULT_UID and \
                not any(d.uid == self.selected_device_uid for d in self.input_devices):
            self.selected_device_uid = SYSTEM_DEFAULT_UID
        self.selected_input_device_name = self.device(self.selected_device_uid).name

    def select_input_device(self, uid: str | None) -> AudioDevice:
        self.refresh_input_devices()
        selected = self.device(uid or SYSTEM_DEFAULT_UID)
        self.selected_device_uid = selected.uid
        self.selected_input_device_name = selected.name
        self._set_error(None)
        self.refresh_input_description()
        return selected

    def device(self, uid: str | None) -> AudioDevice:
        norm = uid or SYSTEM_DEFAULT_UID
        found = next((d for d in self.input_devices if d.uid == norm), None)
        if found:
            return found
        return self.input_devices[0] if self.input_devices else \
            AudioDevice(SYSTEM_DEFAULT_UID, SYSTEM_DEFAULT_NAME, -1, "", 1, 0, 48000.0, True)

    def refresh_input_description(self) -> None:
        d = self.device(self.selected_device_uid)
        self.input_name = devmod.input_description(d)

    def channel_count(self, uid: str | None = None) -> int:
        return max(1, self.device(uid or self.selected_device_uid).input_channels)

    @property
    def available_channel_count(self) -> int:
        return self.channel_count(self.selected_device_uid)

    def channel_label(self, index: int, uid: str | None = None) -> str:
        return devmod.channel_label(index, self.channel_count(uid or self.selected_device_uid))

    # -- capture --------------------------------------------------------------------
    def _reset_buffer(self, seconds: float = 60.0) -> None:
        with self._lock:
            self._buf = np.zeros(int(max(1.0, self._capture_rate) * seconds), dtype=np.float32)
            self._count = 0

    def _callback(self, indata: np.ndarray, frames: int, _time: Any = None, _status: Any = None) -> None:
        """PortAudio thread. Copies the selected channel; must stay cheap."""
        if not self._recording or frames <= 0:
            return
        ch = min(max(0, self._capture_channel_index), indata.shape[1] - 1 if indata.ndim == 2 else 0)
        block = indata[:frames, ch] if indata.ndim == 2 else indata[:frames]
        with self._lock:
            need = self._count + frames
            if need > len(self._buf):
                grown = np.zeros(max(need, len(self._buf) * 2), dtype=np.float32)
                grown[:self._count] = self._buf[:self._count]
                self._buf = grown  # old array stays valid for any preview view still held by the UI
            self._buf[self._count:need] = block
            self._count = need
            self._received += 1
        peak = float(np.max(np.abs(block))) if frames else 0.0
        self.level = self.level * 0.8 + peak * 0.2
        mon = self._monitor
        if mon is not None:
            try:
                mon.push(block)
            except Exception:
                pass

    def _open_stream(self, device: AudioDevice, channel: int) -> None:
        self._close_stream()
        index: int | None = None
        if device.uid != SYSTEM_DEFAULT_UID:
            resolved = devmod.find_device(device.uid, self._device_backend)
            if resolved is not None:
                index, device = resolved.index, resolved
            else:
                self._set_error(f"Could not resolve {device.name}; capturing from the current default input instead.")
        if index is None:
            default = devmod.default_input(self._device_backend)
            hw_channels = max(1, default.input_channels if default else device.input_channels)
            rate = default.default_samplerate if default else max(8000.0, self._get_sr())
        else:
            hw_channels = max(1, device.input_channels)
            rate = device.default_samplerate or max(8000.0, self._get_sr())
        self._capture_channels = hw_channels
        self._capture_channel_index = min(max(0, channel), hw_channels - 1)
        # Capture at the device's native rate (WASAPI shared mode rejects other rates);
        # the clip carries its own sample_rate. Streams are only (re)opened before any
        # audio arrived, so re-sizing the empty buffer for the new rate is safe.
        self._capture_rate = float(rate)
        if self._count == 0:
            self._reset_buffer()
        stream = self._stream_factory(device=index, channels=hw_channels, samplerate=rate, dtype="float32",
                                      callback=self._callback, blocksize=0)
        self._stream = stream
        stream.start()

    def _close_stream(self) -> None:
        s, self._stream = self._stream, None
        if s is not None:
            for m in ("stop", "close"):
                try:
                    getattr(s, m)()
                except Exception:
                    pass

    # -- lifecycle ---------------------------------------------------------------------
    def start(self, track: Track, monitor: bool = False, software_monitor: Any = None) -> AudioClip | None:
        """Begin capturing into ``track`` at the current beat. Returns the provisional clip."""
        if self._recording:
            return None
        target_uid = track.audio_input_device_uid or self.selected_device_uid
        selected = self.select_input_device(target_uid)
        track.audio_input_device_name = selected.name
        self._set_error(None)

        self.cancel()
        self.remove_stale_empty_recording_clips(track, self._get_beat())

        advertised = max(1, selected.input_channels)
        requested = min(max(0, track.audio_input_channel_index), advertised - 1)
        track.audio_input_channel_index = requested
        self._capture_channels = advertised
        self._capture_channel_index = requested
        self._capture_rate = max(8000.0, float(self._get_sr()))
        self._reset_buffer()
        self._received = 0
        self._restart_attempted = False
        self._no_cb_warned = False
        self._started_at = self._clock()
        self._start_beat = float(self._get_beat())
        self._last_preview = 0.0
        self._last_preview_count = -1

        clip = AudioClip(self._start_beat, np.zeros(0, dtype=np.float32), self._capture_rate)
        device_name = track.audio_input_device_name or self.selected_input_device_name
        clip.display_name = (f"Recording · {device_name} · "
                             f"{self.channel_label(track.audio_input_channel_index, track.audio_input_device_uid)}")
        clip.loop_enabled = False
        clip.length_beats_override = 0.25
        track.audio_clips.append(clip)
        self._active_track = track
        self._active_clip = clip
        self._recording = True

        if software_monitor is not None:
            self._monitor = software_monitor
            try:
                software_monitor.start(self._capture_rate)
                self._append_error(software_monitor.status_message)
            except Exception as exc:
                self._monitor = None
                self._append_error(f"Software input monitoring failed: {exc}")
        elif monitor:
            self._append_error(SOFTWARE_MONITOR_DISABLED_MSG)

        try:
            self._open_stream(selected, requested)
        except Exception as exc:
            self._recording = False
            self._close_stream()
            self._stop_monitor()
            track.audio_clips[:] = [c for c in track.audio_clips if c is not clip]
            self._active_clip = None
            self._active_track = None
            self._set_error(f"Could not start audio input stream for {selected.name}: {exc}")
            return None
        return clip

    def poll(self) -> bool:
        """UI-timer tick (~15 Hz). Updates the provisional clip + watchdogs. Returns True if the clip changed."""
        with self._diag_lock:
            pending, self._pending_diag = self._pending_diag, []
        if self.on_diagnostic:
            for m in pending:
                self.on_diagnostic(m)
        if not self._recording or self._active_clip is None:
            return False
        now = self._clock()
        elapsed = now - (self._started_at or now)
        if elapsed >= RESTART_AFTER:
            self._restart_silent_stream_if_needed()
        if elapsed >= NO_CALLBACKS_AFTER and self._received == 0 and not self._no_cb_warned:
            self._no_cb_warned = True
            self._set_error(f"No audio input callbacks received from {self.selected_input_device_name}. Check mic "
                            "permission, selected device/channel, and whether another app is holding the interface.")
        clip = self._active_clip
        with self._lock:
            count = self._count
            view = self._buf[:count]
        changed = False
        if count != self._last_preview_count and (now - self._last_preview) > PREVIEW_INTERVAL:
            self._last_preview = now
            self._last_preview_count = count
            clip.samples = view  # zero-copy: the capture only ever appends past `count`
            clip.sample_rate = self._capture_rate
            clip.invalidate_peaks()
            changed = True
        audio_s = count / max(1.0, self._capture_rate)
        seconds = max(audio_s, elapsed)
        new_len = max(0.25, seconds * float(self._get_tempo()) / 60.0)
        if clip.length_beats_override != new_len:
            clip.length_beats_override = new_len
            changed = True
        return changed

    def _restart_silent_stream_if_needed(self) -> None:
        if not self._recording or self._received != 0 or self._restart_attempted:
            return
        self._restart_attempted = True
        track = self._active_track
        if track is None:
            return
        selected = self.device(track.audio_input_device_uid or self.selected_device_uid)
        try:
            self._open_stream(selected, track.audio_input_channel_index)
            self._append_error(f"Input stream was silent at start; reopened capture once on {selected.name}.")
        except Exception as exc:
            self._set_error(f"Could not reopen silent input stream: {exc}")

    def remove_stale_empty_recording_clips(self, track: Track, near_beat: float) -> None:
        track.audio_clips[:] = [c for c in track.audio_clips if not (
            c.display_name.startswith("Recording ·") and len(c.samples) == 0
            and abs(c.start_beat - near_beat) < 1.0
            and (c.length_beats_override if c.length_beats_override is not None else 0.25) <= 0.35)]

    def _stop_monitor(self) -> None:
        m, self._monitor = self._monitor, None
        if m is not None:
            try:
                m.stop()
            except Exception:
                pass

    def stop(self, commit_to: Track) -> AudioClip | None:
        """Stop and commit the take to the active track (or ``commit_to``). None if discarded."""
        if not self._recording:
            return None
        self._recording = False
        self._close_stream()
        self._stop_monitor()
        self.level = 0.0
        commit_track = self._active_track or commit_to
        clip = self._active_clip
        if clip is None:
            clip = AudioClip(self._start_beat, np.zeros(0, dtype=np.float32), self._capture_rate)
            commit_track.audio_clips.append(clip)
        with self._lock:
            final = self._buf[:self._count].copy()
            received = self._received
        clip.samples = final
        clip.sample_rate = self._capture_rate
        clip.invalidate_peaks()
        device_name = commit_to.audio_input_device_name or self.selected_input_device_name
        clip.display_name = (f"Recording · {device_name} · "
                             f"{self.channel_label(commit_to.audio_input_channel_index, commit_to.audio_input_device_uid)}")
        audio_s = len(final) / max(1.0, self._capture_rate)
        wall_s = max(0.0, self._clock() - (self._started_at or self._clock()))
        clip.length_beats_override = max(0.25, max(audio_s, wall_s) * float(self._get_tempo()) / 60.0)
        self._active_clip = None
        self._active_track = None
        self._started_at = None
        with self._lock:
            self._buf = np.zeros(0, dtype=np.float32)
            self._count = 0
        if len(final) == 0:
            commit_track.audio_clips[:] = [c for c in commit_track.audio_clips if c is not clip]
            if received == 0:
                detail = (f"No input was received from {device_name}. Check Windows microphone permission "
                          "(Settings ▸ Privacy & security ▸ Microphone), the selected device/channel, "
                          "and that no other app holds the interface.")
            else:
                detail = f"The selected channel was silent on {device_name}."
            self._set_error(f"Recording created an empty take — discarded it. {detail}")
            return None
        return clip

    def cancel(self) -> None:
        if not self._recording:
            return
        self._recording = False
        self._close_stream()
        self._stop_monitor()
        if self._active_clip is not None and self._active_track is not None:
            clip = self._active_clip
            self._active_track.audio_clips[:] = [c for c in self._active_track.audio_clips if c is not clip]
        self._active_clip = None
        self._active_track = None
        with self._lock:
            self._buf = np.zeros(0, dtype=np.float32)
            self._count = 0
        self._started_at = None
        self.level = 0.0

    # test/diagnostic helpers
    @property
    def received_input_buffers(self) -> int:
        return self._received

    @property
    def captured_sample_count(self) -> int:
        with self._lock:
            return self._count

    @property
    def capture_rate(self) -> float:
        return self._capture_rate
