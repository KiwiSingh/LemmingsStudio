"""Audio device enumeration via sounddevice/PortAudio, grouped by Windows host API.

Windows counterpart of ``AudioRecorder.enumerateInputDevices`` /
``refreshInputDevices`` / ``channelLabel`` (Audio/Recording.swift) and of the C#
``RecordingService.Inputs`` (WinMM / WASAPI lists).

uids are ``"<PortAudio host API name>:<device name>"`` (e.g.
``"Windows WASAPI:Microphone (Revelator io24)"``) — stable across reboots unlike
PortAudio indices. Identical names within one host API get a `` #2`` suffix.
The pseudo input ``SYSTEM_DEFAULT_UID`` ("System Default") always comes first.

Note: MME truncates device names to 31 characters; prefer WASAPI/ASIO uids.
``backend`` parameters accept any object with sounddevice's ``query_hostapis`` /
``query_devices`` / ``default`` API so tests can inject a fake.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

SYSTEM_DEFAULT_UID = "__lemmings_system_default_input__"
SYSTEM_DEFAULT_NAME = "System Default"

HOSTAPI_LABELS = {
    "Windows WASAPI": "WASAPI",
    "ASIO": "ASIO",
    "MME": "MME",
    "Windows WDM-KS": "WDM-KS",
    "Windows DirectSound": "DirectSound",
}
HOSTAPI_PREFERENCE = ["Windows WASAPI", "ASIO", "Windows WDM-KS", "Windows DirectSound", "MME"]


def _sd(backend: Any = None) -> Any:
    if backend is not None:
        return backend
    try:
        import sounddevice as sd
        return sd
    except Exception as exc:  # PortAudio missing
        log.warning("sounddevice unavailable: %s", exc)
        return None


def hostapi_label(name: str) -> str:
    return HOSTAPI_LABELS.get(name, name.replace("Windows ", ""))


@dataclass(frozen=True)
class HostAPI:
    index: int
    name: str
    default_input: int
    default_output: int

    @property
    def label(self) -> str:
        return hostapi_label(self.name)


@dataclass(frozen=True)
class AudioDevice:
    """An input and/or output endpoint (``AudioInputDevice`` in Swift, plus output info)."""

    uid: str
    name: str
    index: int  # PortAudio index; -1 for the System Default pseudo device
    hostapi: str
    input_channels: int = 0
    output_channels: int = 0
    default_samplerate: float = 48000.0
    is_default_input: bool = False
    is_default_output: bool = False
    low_input_latency: float = 0.0
    low_output_latency: float = 0.0

    @property
    def channel_count(self) -> int:  # Swift name (input side)
        return self.input_channels

    @property
    def is_default(self) -> bool:
        return self.is_default_input

    @property
    def hostapi_label(self) -> str:
        return hostapi_label(self.hostapi) if self.hostapi else ""

    @property
    def description(self) -> str:
        parts = [self.name]
        if self.hostapi:
            parts.append(self.hostapi_label)
        ch = []
        if self.input_channels:
            ch.append(f"{self.input_channels} in")
        if self.output_channels:
            ch.append(f"{self.output_channels} out")
        if ch:
            parts.append(" / ".join(ch))
        parts.append(f"{int(self.default_samplerate)} Hz")
        return " · ".join(parts)


def host_apis(backend: Any = None) -> list[HostAPI]:
    sd = _sd(backend)
    if sd is None:
        return []
    try:
        apis = sd.query_hostapis()
    except Exception:
        return []
    return [HostAPI(i, str(a["name"]), int(a.get("default_input_device", -1)), int(a.get("default_output_device", -1)))
            for i, a in enumerate(apis)]


def _default_indices(sd: Any) -> tuple[int, int]:
    try:
        d = sd.default.device
        i, o = (d[0], d[1]) if isinstance(d, (list, tuple)) or hasattr(d, "__getitem__") else (d, d)
        return int(i if i is not None else -1), int(o if o is not None else -1)
    except Exception:
        return -1, -1


def all_devices(backend: Any = None) -> list[AudioDevice]:
    sd = _sd(backend)
    if sd is None:
        return []
    try:
        devs = list(sd.query_devices())
        apis = sd.query_hostapis()
    except Exception as exc:
        log.warning("device query failed: %s", exc)
        return []
    di, do = _default_indices(sd)
    seen: dict[str, int] = {}
    out: list[AudioDevice] = []
    for idx, d in enumerate(devs):
        api_i = int(d.get("hostapi", 0))
        api = str(apis[api_i]["name"]) if 0 <= api_i < len(apis) else ""
        name = str(d.get("name", f"Device {idx}"))
        base = f"{api}:{name}"
        seen[base] = seen.get(base, 0) + 1
        uid = base if seen[base] == 1 else f"{base} #{seen[base]}"
        index = int(d.get("index", idx))
        out.append(AudioDevice(uid, name, index, api, int(d.get("max_input_channels", 0)),
                               int(d.get("max_output_channels", 0)), float(d.get("default_samplerate", 48000.0)),
                               index == di, index == do, float(d.get("default_low_input_latency", 0.0)),
                               float(d.get("default_low_output_latency", 0.0))))
    return out


def _sort(devs: list[AudioDevice], inputs: bool) -> list[AudioDevice]:
    pref = {n: i for i, n in enumerate(HOSTAPI_PREFERENCE)}
    return sorted(devs, key=lambda d: (pref.get(d.hostapi, 99), not (d.is_default_input if inputs else
                                                                      d.is_default_output), d.name.casefold()))


def input_devices(hostapi: str | None = None, backend: Any = None, include_system_default: bool = True
                  ) -> list[AudioDevice]:
    """Inputs (optionally one host API), default first per API; "System Default" pseudo first."""
    devs = [d for d in all_devices(backend) if d.input_channels > 0 and (hostapi is None or d.hostapi == hostapi)]
    devs = _sort(devs, True)
    if include_system_default:
        default = next((d for d in all_devices(backend) if d.is_default_input), None)
        devs.insert(0, AudioDevice(SYSTEM_DEFAULT_UID, SYSTEM_DEFAULT_NAME, -1, "",
                                   max(1, default.input_channels if default else 1), 0,
                                   default.default_samplerate if default else 48000.0, True, False))
    return devs


def output_devices(hostapi: str | None = None, backend: Any = None) -> list[AudioDevice]:
    devs = [d for d in all_devices(backend) if d.output_channels > 0 and (hostapi is None or d.hostapi == hostapi)]
    return _sort(devs, False)


def grouped(backend: Any = None, inputs: bool = True) -> dict[str, list[AudioDevice]]:
    """{host API label: devices} in preference order (WASAPI, ASIO, WDM-KS, DirectSound, MME)."""
    devs = input_devices(backend=backend, include_system_default=False) if inputs else output_devices(backend=backend)
    out: dict[str, list[AudioDevice]] = {}
    for d in devs:
        out.setdefault(d.hostapi_label, []).append(d)
    return out


def find_device(uid: str | None, backend: Any = None) -> AudioDevice | None:
    if not uid or uid == SYSTEM_DEFAULT_UID:
        return None
    return next((d for d in all_devices(backend) if d.uid == uid), None)


def default_input(backend: Any = None) -> AudioDevice | None:
    return next((d for d in all_devices(backend) if d.is_default_input and d.input_channels > 0), None)


def default_output(backend: Any = None) -> AudioDevice | None:
    return next((d for d in all_devices(backend) if d.is_default_output and d.output_channels > 0), None)


def channel_label(index: int, count: int) -> str:
    """``channelLabel``: "Mono Input 1" for mono devices, else "Input N" (clamped, 1-based)."""
    if count <= 1:
        return "Mono Input 1"
    return f"Input {min(max(index, 0), count - 1) + 1}"


def channel_labels(count: int) -> list[str]:
    return [channel_label(i, count) for i in range(max(1, count))]


def input_description(device: AudioDevice, sample_rate: float | None = None, channels: int | None = None) -> str:
    """``inputName``: "{name} · {rate} Hz · {n}ch"."""
    sr = int(sample_rate if sample_rate else device.default_samplerate)
    ch = max(1, channels if channels else device.input_channels)
    return f"{device.name} · {sr} Hz · {ch}ch"
