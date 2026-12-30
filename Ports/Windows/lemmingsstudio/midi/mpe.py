"""Expressive MIDI / MPE zone settings. Port of Audio/MPESupport.swift.

Channels are zero-based internally and displayed 1-based (App.swift comment).
Also hosts the ``mpeStatus`` strings produced by ``handleMIDI`` so every UI
shows identical text.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class MPEMode(str, Enum):
    off = "Off"
    singleChannel = "Pitch Bend"
    lowerZone = "MPE Lower Zone"
    upperZone = "MPE Upper Zone"

    @property
    def is_mpe(self) -> bool:
        return self in (MPEMode.lowerZone, MPEMode.upperZone)

    @classmethod
    def from_raw(cls, raw: Any) -> "MPEMode":
        for m in cls:
            if m.value == raw or m.name == raw:
                return m
        return cls.singleChannel


@dataclass(frozen=True)
class MPESettings:
    """``MPEZoneSettings``."""

    mode: MPEMode = MPEMode.singleChannel
    bend_range_semitones: int = 48
    master_channel: int = 0
    member_channel_start: int = 1
    member_channel_end: int = 15
    map_cc74_to_timbre: bool = True
    pressure_enabled: bool = True

    def accepts(self, channel: int) -> bool:
        """Off / Pitch Bend accept every channel; MPE zones only their member channels."""
        if self.mode in (MPEMode.off, MPEMode.singleChannel):
            return True
        return self.member_channel_start <= channel <= self.member_channel_end

    @staticmethod
    def display_channel(zero_based: int) -> int:
        return zero_based + 1

    @classmethod
    def from_settings(cls, settings: Any) -> "MPESettings":
        """Build from Settings keys, applying App.swift's "0 means default" rules."""
        def _int(key: str, default: int) -> int:
            try:
                return int(settings.get(key))
            except (TypeError, ValueError):
                return default
        bend = _int("mpePitchBendRange", 48) or 48
        start = _int("mpeMemberChannelStart", 1) or 1
        end = _int("mpeMemberChannelEnd", 15) or 15
        return cls(MPEMode.from_raw(settings.get("mpeMode")), bend, _int("mpeMasterChannel", 0), start, end,
                   bool(settings.get("mpeMapCC74ToTimbre")), bool(settings.get("mpePressureEnabled")))

    def to_settings(self) -> dict[str, Any]:
        return {
            "mpeMode": self.mode.value,
            "mpePitchBendRange": self.bend_range_semitones,
            "mpeMasterChannel": self.master_channel,
            "mpeMemberChannelStart": self.member_channel_start,
            "mpeMemberChannelEnd": self.member_channel_end,
            "mpeMapCC74ToTimbre": self.map_cc74_to_timbre,
            "mpePressureEnabled": self.pressure_enabled,
        }


# -- status strings (App.swift handleMIDI) ------------------------------------
INITIAL_STATUS = "Pitch bend centered"


def timbre_status(value: float, channel: int) -> str:
    return f"CC74 timbre ch {channel + 1}: {int(value * 127)}"


def pitch_bend_status(value: float, channel: int, range_semitones: int) -> str:
    return f"Pitch bend ch {channel + 1}: {int(value * range_semitones * 100)} cents"


def pressure_status(value: float, channel: int) -> str:
    return f"Pressure ch {channel + 1}: {int(value * 127)}"


def poly_pressure_status(value: float, note: int, channel: int) -> str:
    return f"Poly pressure ch {channel + 1} note {note}: {int(value * 127)}"
