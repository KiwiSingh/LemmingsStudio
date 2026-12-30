"""Drum-pad controller maps. Port of Audio/DrumPadSupport.swift plus the pad
learn / routing helpers from App.swift (``learnDrumPad``, ``routedMIDINote``).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum

from ..core.model import DrumVoiceID

V = DrumVoiceID

DEBUG_NAMES: dict[DrumVoiceID, str] = {
    V.kick: "kick", V.sub808: "sub808", V.snare: "snare", V.clap: "clap", V.rim: "rim",
    V.closedHat: "closedhat", V.openHat: "openhat", V.tom: "tom", V.ride: "ride", V.crash: "crash",
}


def debug_name(voice: DrumVoiceID) -> str:
    return DEBUG_NAMES[voice]


class DrumPadPreset(str, Enum):
    generalMIDI = "General MIDI / ATOM"
    mpkMini = "MPK Mini"
    mpc16 = "MPC 16 Pads"
    custom = "Custom"

    @classmethod
    def from_raw(cls, raw: object) -> "DrumPadPreset":
        for p in cls:
            if p.value == raw or p.name == raw:
                return p
        return cls.generalMIDI

    @property
    def notes(self) -> dict[int, DrumVoiceID]:
        return dict(_PRESET_NOTES[self])


_PRESET_NOTES: dict[DrumPadPreset, dict[int, DrumVoiceID]] = {
    DrumPadPreset.generalMIDI: {
        36: V.kick, 35: V.sub808, 38: V.snare, 40: V.snare,
        39: V.clap, 37: V.rim, 42: V.closedHat, 46: V.openHat,
        45: V.tom, 47: V.tom, 49: V.crash, 51: V.ride,
    },
    # Common Akai MPK Mini pad defaults. Users can transpose or switch to Custom.
    DrumPadPreset.mpkMini: {
        36: V.kick, 37: V.snare, 38: V.clap, 39: V.closedHat,
        40: V.openHat, 41: V.tom, 42: V.crash, 43: V.sub808,
        44: V.rim, 45: V.ride, 46: V.closedHat, 47: V.openHat,
    },
    DrumPadPreset.mpc16: {
        36: V.kick, 37: V.rim, 38: V.snare, 39: V.clap,
        40: V.snare, 41: V.tom, 42: V.closedHat, 43: V.tom,
        44: V.closedHat, 45: V.tom, 46: V.openHat, 47: V.tom,
        48: V.tom, 49: V.crash, 50: V.tom, 51: V.ride,
    },
    DrumPadPreset.custom: {},
}


@dataclass(frozen=True)
class DrumPadAssignment:
    note: int
    voice: DrumVoiceID

    @property
    def id(self) -> str:
        return f"{self.note}-{self.voice.value}"


DEFAULT_CUSTOM_MAP = """# MIDI note : drum voice
36: kick
37: rim
38: snare
39: clap
42: closedhat
46: openhat
45: tom
49: crash
51: ride
35: sub808"""

_SPLIT = re.compile(r"[:=,\t ]+")
_INT = re.compile(r"^[+-]?\d+$")


def parse_custom_map(text: str) -> dict[int, DrumVoiceID]:
    """Lines of ``note<sep>voice`` where sep is any of ``: = , tab space``; ``#`` comments.

    The voice matches the label ("Closed Hat"), debug name ("closedhat") or raw
    value ("5"), case-insensitively. Later lines win.
    """
    result: dict[int, DrumVoiceID] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p for p in _SPLIT.split(line) if p]
        if len(parts) < 2 or not _INT.match(parts[0]):
            continue
        note = int(parts[0])
        wanted = " ".join(parts[1:]).lower()
        for voice in DrumVoiceID:
            if wanted in (voice.label.lower(), DEBUG_NAMES[voice], str(voice.value)):
                result[note] = voice
                break
    return result


def generate_custom_map(mapping: dict[int, DrumVoiceID]) -> str:
    """Inverse of :func:`parse_custom_map` in the format ``learnDrumPad`` writes."""
    return "\n".join(f"{n}: {DEBUG_NAMES[v]}" for n, v in sorted(mapping.items()))


def assignments(preset: DrumPadPreset, custom_text: str, transpose: int) -> list[DrumPadAssignment]:
    base = parse_custom_map(custom_text) if preset is DrumPadPreset.custom else preset.notes
    out = [DrumPadAssignment(n + transpose, v) for n, v in base.items()]
    return sorted(out, key=lambda a: (a.note, a.voice.value))


def voice_for(note: int, preset: DrumPadPreset, custom_text: str, transpose: int) -> DrumVoiceID | None:
    """Swift ``DrumPadMapper.voice``: presets fall back to the GM voice of the *untransposed* note."""
    adjusted = note - transpose
    if preset is DrumPadPreset.custom:
        return parse_custom_map(custom_text).get(adjusted)
    v = preset.notes.get(adjusted)
    return v if v is not None else DrumVoiceID.from_midi_note(note)


def learn(note: int, voice: DrumVoiceID, custom_text: str, transpose: int) -> tuple[str, DrumPadPreset, str]:
    """``learnDrumPad``: returns (new custom text, DrumPadPreset.custom, last-hit status)."""
    m = parse_custom_map(custom_text)
    m[note - transpose] = voice
    return generate_custom_map(m), DrumPadPreset.custom, f"Learned pad {note} → {voice.label}"


def routed_note(incoming: int, preset: DrumPadPreset, custom_text: str, transpose: int) -> tuple[int, str]:
    """Drum-track half of ``routedMIDINote``: (note to play, drumPadLastHit status)."""
    v = voice_for(incoming, preset, custom_text, transpose)
    if v is not None:
        return v.midi_note, f"Pad {incoming} → {v.label}"
    return incoming, f"Pad {incoming} → unmapped"


NO_HIT_STATUS = "No pad hit yet"


def preview_status(voice: DrumVoiceID) -> str:
    return f"Preview → {voice.label}"


def custom_text_from_settings(settings: object) -> str:
    """macOS falls back to DEFAULT_CUSTOM_MAP when the key was never written; the
    Windows Settings default is "" so treat empty as "never written"."""
    text = settings.get("drumPadCustomMapText")  # type: ignore[attr-defined]
    return text if isinstance(text, str) and text.strip() else DEFAULT_CUSTOM_MAP
