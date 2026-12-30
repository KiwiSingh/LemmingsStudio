"""Built-in MIDI controller presets.

Port of ``Sources/LemmingsStudio/Integration/MIDIControllerPresets.swift``
(``MIDIControllerPreset`` + ``MIDIControllerPresetLibrary.presets``). Pure data.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, Optional

from lemmingsstudio.core.model import DrumVoiceID

__all__ = ["MIDIControllerPreset", "PRESETS", "preset_by_id", "find_preset", "preset_for_device"]


@dataclass(frozen=True)
class MIDIControllerPreset:
    """Swift ``MIDIControllerPreset``. ``cc_map``: CC -> target key; ``pad_notes``: note -> drum voice."""

    id: str
    name: str
    maker: str
    notes: str
    cc_map: Mapping[int, str] = field(default_factory=dict)
    pad_notes: Mapping[int, DrumVoiceID] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "cc_map", MappingProxyType(dict(self.cc_map)))
        object.__setattr__(self, "pad_notes", MappingProxyType(dict(self.pad_notes)))

    def __hash__(self) -> int:
        return hash(self.id)

    @property
    def display_name(self) -> str:
        return f"{self.maker} {self.name}"


_V = DrumVoiceID
_MPK_CC = {70: "macro1", 71: "macro2", 72: "macro3", 73: "macro4", 74: "cutoff", 75: "resonance", 76: "macro7", 77: "macro8"}
_MPK_PADS = {36: _V.kick, 38: _V.snare, 42: _V.closedHat, 46: _V.openHat, 49: _V.crash, 45: _V.tom, 39: _V.clap, 51: _V.ride}

PRESETS: tuple[MIDIControllerPreset, ...] = (
    MIDIControllerPreset(
        id="akai-mpk-mini", name="MPK Mini", maker="Akai",
        notes="Pads default around GM drum notes; knobs map to macro 1-8.",
        cc_map=_MPK_CC, pad_notes=_MPK_PADS,
    ),
    MIDIControllerPreset(
        id="akai-mpk-mini-iv", name="MPK Mini IV", maker="Akai",
        notes="Sanity preset for MPK Mini IV-style compact keyboards: eight knobs as macros/filter controls, "
              "pads on GM drum notes, pitch bend learned as a high-resolution control source when moved during MIDI Learn.",
        cc_map=_MPK_CC, pad_notes=_MPK_PADS,
    ),
    MIDIControllerPreset(
        id="presonus-atom", name="ATOM", maker="PreSonus",
        notes="16-pad GM-ish drum rack profile.",
        cc_map={14: "macro1", 15: "macro2", 16: "macro3", 17: "macro4"},
        pad_notes={36: _V.kick, 37: _V.rim, 38: _V.snare, 39: _V.clap, 42: _V.closedHat, 46: _V.openHat, 45: _V.tom, 49: _V.crash},
    ),
    MIDIControllerPreset(
        id="novation-launchkey", name="Launchkey", maker="Novation",
        notes="Common eight-knob instrument/effect macro profile.",
        cc_map={21: "macro1", 22: "macro2", 23: "macro3", 24: "macro4", 25: "macro5", 26: "macro6", 27: "macro7", 28: "macro8"},
        pad_notes={36: _V.kick, 38: _V.snare, 42: _V.closedHat, 46: _V.openHat},
    ),
)
"""``MIDIControllerPresetLibrary.presets`` (same order)."""


def preset_by_id(preset_id: str) -> Optional[MIDIControllerPreset]:
    """Exact id lookup (e.g. ``"akai-mpk-mini"``)."""
    return next((p for p in PRESETS if p.id == preset_id), None)


def find_preset(query: str) -> Optional[MIDIControllerPreset]:
    """Case-insensitive lookup by id, name or ``"<maker> <name>"``."""
    q = query.strip().lower()
    for p in PRESETS:
        if q in (p.id, p.name.lower(), p.display_name.lower()):
            return p
    return None


def preset_for_device(device_name: str) -> Optional[MIDIControllerPreset]:
    """Best match for a MIDI port name (Windows port helper, not in Swift).

    Picks the preset whose name occurs in the device name, preferring the
    longest name so "MPK Mini IV" beats "MPK Mini".
    """
    low = device_name.lower()
    matches = [p for p in PRESETS if p.name.lower() in low]
    return max(matches, key=lambda p: len(p.name), default=None)
