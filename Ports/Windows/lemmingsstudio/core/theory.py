"""Music theory: pitch classes, MIDI notes, scales, keys, chords, circle of fifths.

Port of Sources/LemmingsStudio/Theory/Theory.swift. Scale names are part of the
.lemmingsproject file format, so they must match the macOS strings exactly.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

SHARP_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
FLAT_NAMES = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"]


def pitch_class(n: int) -> int:
    return ((n % 12) + 12) % 12


def clamp_midi(n: int) -> int:
    return max(0, min(127, int(n)))


def midi_name(n: int) -> str:
    n = clamp_midi(n)
    return f"{SHARP_NAMES[pitch_class(n)]}{n // 12 - 1}"


def midi_to_freq(n: float) -> float:
    return 440.0 * 2.0 ** ((n - 69) / 12.0)


def parse_note_name(text: str) -> int | None:
    """Parse 'C4', 'F#3', 'Bb2' → MIDI number. Returns None when unparseable."""
    t = text.strip()
    if not t:
        return None
    letter = t[0].upper()
    if letter not in "CDEFGAB":
        return None
    base = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}[letter]
    rest = t[1:]
    if rest.startswith("#"):
        base += 1
        rest = rest[1:]
    elif rest.startswith("b"):
        base -= 1
        rest = rest[1:]
    rest = rest.replace("-", "-").strip()
    try:
        octave = int(rest) if rest else 4
    except ValueError:
        return None
    return clamp_midi((octave + 1) * 12 + base)


@dataclass(frozen=True)
class Scale:
    name: str
    intervals: tuple[int, ...]
    approximate: bool = False

    def pitch_classes(self, root: int) -> set[int]:
        return {pitch_class(i + root) for i in self.intervals}

    def notes(self, root: int, low: int = 36, high: int = 84) -> list[int]:
        pcs = self.pitch_classes(root)
        return [n for n in range(low, high + 1) if pitch_class(n) in pcs]


class ScaleLibrary:
    major = Scale("Major (Ionian)", (0, 2, 4, 5, 7, 9, 11))
    naturalMinor = Scale("Natural Minor (Aeolian)", (0, 2, 3, 5, 7, 8, 10))
    harmonicMinor = Scale("Harmonic Minor", (0, 2, 3, 5, 7, 8, 11))
    melodicMinor = Scale("Melodic Minor", (0, 2, 3, 5, 7, 9, 11))
    dorian = Scale("Dorian", (0, 2, 3, 5, 7, 9, 10))
    phrygian = Scale("Phrygian", (0, 1, 3, 5, 7, 8, 10))
    lydian = Scale("Lydian", (0, 2, 4, 6, 7, 9, 11))
    mixolydian = Scale("Mixolydian", (0, 2, 4, 5, 7, 9, 10))
    locrian = Scale("Locrian", (0, 1, 3, 5, 6, 8, 10))
    majorPent = Scale("Major Pentatonic", (0, 2, 4, 7, 9))
    minorPent = Scale("Minor Pentatonic", (0, 3, 5, 7, 10))
    blues = Scale("Blues", (0, 3, 5, 6, 7, 10))
    wholeTone = Scale("Whole Tone", (0, 2, 4, 6, 8, 10))
    octatonicHW = Scale("Octatonic (H-W)", (0, 1, 3, 4, 6, 7, 9, 10))
    octatonicWH = Scale("Octatonic (W-H)", (0, 2, 3, 5, 6, 8, 9, 11))
    harmonicMajor = Scale("Harmonic Major", (0, 2, 4, 5, 7, 8, 11))
    doubleHarmonic = Scale("Double Harmonic (Byzantine)", (0, 1, 4, 5, 7, 8, 11))
    hungarianMinor = Scale("Hungarian Minor", (0, 2, 3, 6, 7, 8, 11))
    phrygianDom = Scale("Phrygian Dominant (Freygish)", (0, 1, 4, 5, 7, 8, 10))
    persian = Scale("Persian", (0, 1, 4, 5, 6, 8, 11))
    hijaz = Scale("Hijaz (maqam ≈12-TET)", (0, 1, 4, 5, 7, 8, 10), True)
    bhairav = Scale("Bhairav (raga ≈12-TET)", (0, 1, 4, 5, 7, 8, 11), True)
    todi = Scale("Todi (raga ≈12-TET)", (0, 1, 3, 6, 7, 8, 11), True)
    marwa = Scale("Marwa (raga ≈12-TET)", (0, 1, 4, 6, 7, 9, 11), True)
    bhairavi = Scale("Bhairavi (raga ≈12-TET)", (0, 1, 3, 5, 7, 8, 10), True)
    yaman = Scale("Yaman / Kalyan (raga ≈12-TET)", (0, 2, 4, 6, 7, 9, 11), True)

    all: list[Scale] = []

    @classmethod
    def by_name(cls, name: str | None) -> Scale:
        for s in cls.all:
            if s.name == name:
                return s
        return cls.major


ScaleLibrary.all = [
    ScaleLibrary.major, ScaleLibrary.naturalMinor, ScaleLibrary.harmonicMinor, ScaleLibrary.melodicMinor,
    ScaleLibrary.dorian, ScaleLibrary.phrygian, ScaleLibrary.lydian, ScaleLibrary.mixolydian, ScaleLibrary.locrian,
    ScaleLibrary.majorPent, ScaleLibrary.minorPent, ScaleLibrary.blues,
    ScaleLibrary.wholeTone, ScaleLibrary.octatonicHW, ScaleLibrary.octatonicWH,
    ScaleLibrary.harmonicMajor, ScaleLibrary.doubleHarmonic, ScaleLibrary.hungarianMinor,
    ScaleLibrary.phrygianDom, ScaleLibrary.persian,
    ScaleLibrary.hijaz, ScaleLibrary.bhairav, ScaleLibrary.todi, ScaleLibrary.marwa,
    ScaleLibrary.bhairavi, ScaleLibrary.yaman,
]


@dataclass(frozen=True)
class MusicalKey:
    root: int
    scale: Scale

    @property
    def pitch_classes(self) -> set[int]:
        return self.scale.pitch_classes(self.root)

    @property
    def display_name(self) -> str:
        return f"{SHARP_NAMES[pitch_class(self.root)]} {self.scale.name}"

    def contains(self, note: int) -> bool:
        return pitch_class(note) in self.pitch_classes

    def snap(self, note: int) -> int:
        """Snap to the nearest in-key note, preferring downward on ties (macOS order)."""
        note = clamp_midi(note)
        pcs = self.pitch_classes
        if pitch_class(note) in pcs:
            return note
        for delta in range(1, 7):
            if pitch_class(note - delta) in pcs:
                return clamp_midi(note - delta)
            if pitch_class(note + delta) in pcs:
                return clamp_midi(note + delta)
        return note


CHORD_QUALITIES: list[tuple[str, tuple[int, ...]]] = [
    ("", (0, 4, 7)), ("m", (0, 3, 7)), ("dim", (0, 3, 6)), ("aug", (0, 4, 8)),
    ("maj7", (0, 4, 7, 11)), ("m7", (0, 3, 7, 10)), ("7", (0, 4, 7, 10)),
    ("m7b5", (0, 3, 6, 10)), ("dim7", (0, 3, 6, 9)),
    ("sus2", (0, 2, 7)), ("sus4", (0, 5, 7)), ("add9", (0, 4, 7, 14)),
]


@dataclass(frozen=True)
class Chord:
    symbol: str
    root: int
    intervals: tuple[int, ...]

    def midi_notes(self, octave: int = 4) -> list[int]:
        base = (octave + 1) * 12 + self.root
        return [clamp_midi(base + i) for i in self.intervals]


class CircleOfFifths:
    order = [0, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10, 5]

    @staticmethod
    def relative_minor(major: int) -> int:
        return pitch_class(major - 3)

    @staticmethod
    def dominant(root: int) -> int:
        return (root + 7) % 12

    @staticmethod
    def subdominant(root: int) -> int:
        return pitch_class(root - 7)

    @staticmethod
    def key_signature(major: int) -> int:
        sharps = {0: 0, 7: 1, 2: 2, 9: 3, 4: 4, 11: 5, 6: 6}
        flats = {5: 1, 10: 2, 3: 3, 8: 4, 1: 5, 6: 6}
        if major in sharps:
            return sharps[major]
        if major in flats:
            return -flats[major]
        return 0


class ChordGenerator:
    progression_templates: list[tuple[str, list[int]]] = [
        ("Pop I–V–vi–IV", [1, 5, 6, 4]),
        ("Axis vi–IV–I–V", [6, 4, 1, 5]),
        ("Jazz ii–V–I", [2, 5, 1]),
        ("Andalusian i–VII–VI–V", [1, 7, 6, 5]),
        ("Blues I–IV–I–V", [1, 4, 1, 5]),
        ("Bollywood vamp i–VI–III–VII", [1, 6, 3, 7]),
    ]

    @staticmethod
    def _label(root: int, intervals: tuple[int, ...]) -> str:
        name = SHARP_NAMES[root]
        for suffix, ivs in CHORD_QUALITIES:
            if ivs == intervals:
                return name + suffix
        if intervals[:3] == (0, 3, 7):
            return name + "m"
        if intervals[:3] == (0, 3, 6):
            return name + "dim"
        if intervals[:3] == (0, 4, 8):
            return name + "aug"
        return name

    @classmethod
    def diatonic_chords(cls, key: MusicalKey, sevenths: bool = False) -> list[Chord]:
        scale_notes = [(i + key.root) % 12 for i in key.scale.intervals]
        degrees = len(scale_notes)
        if degrees < 3:
            return []
        chords = []
        for i in range(degrees):
            tones = [0, 2, 4] + ([6] if sevenths else [])
            pcs = [scale_notes[(i + t) % degrees] for t in tones]
            root = pcs[0]
            rel = tuple(sorted(pitch_class(p - root) for p in pcs))
            chords.append(Chord(cls._label(root, rel), root, rel))
        return chords

    @classmethod
    def progression(cls, key: MusicalKey, template: list[int] | None = None, sevenths: bool = False) -> list[Chord]:
        template = template or [1, 5, 6, 4]
        chords = cls.diatonic_chords(key, sevenths)
        if not chords:
            return []
        n = len(chords)
        return [chords[((d - 1) % n + n) % n] for d in template]


def parse_key_text(text: str) -> tuple[int, Scale] | None:
    """Parse 'A minor', 'F# Dorian', 'Bb' → (root pc, scale)."""
    t = text.strip()
    if not t:
        return None
    note = parse_note_name(t.split()[0].rstrip("m") + "4") if t.split() else None
    if note is None:
        return None
    root = pitch_class(note)
    low = t.lower()
    scale = ScaleLibrary.major
    for s in ScaleLibrary.all:
        head = s.name.lower().split(" (")[0]
        if head in low and head not in ("major",):
            scale = s
            break
    else:
        first = t.split()[0]
        if "minor" in low or (first.endswith("m") and len(first) <= 3):
            scale = ScaleLibrary.naturalMinor
    return root, scale
