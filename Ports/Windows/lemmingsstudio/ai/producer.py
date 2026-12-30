"""AI producer: LLM plan -> project edit ops.

Port of ``Generative/Agents.swift`` from ``struct AssistantResult`` /
``AIAssistant`` through ``enum AssistantExecutor``, plus the glue in
``App.swift`` ``runAssistant``.

* :class:`AIAssistant` asks the selected LLM for a JSON plan
  (``{"summary": ..., "ops": [...]}``) and, when the model answers in prose,
  translates bar grids such as ``Bar 1: C2 - - - | E2 - G2 -`` (or falls back
  to deterministic chord / bass / melody generators).
* :class:`AssistantExecutor` applies ops to :mod:`lemmingsstudio.core.model`
  objects and returns human-readable log lines.

All LLM calls are BLOCKING; the UI must call :meth:`AIAssistant.run` on a worker
thread and :meth:`AssistantExecutor.apply` on the UI thread (Swift: main actor).
"""
from __future__ import annotations

import json
import math
import random
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..core.devices import DeviceKind
from ..core.model import Clip, ClipNote, DeviceModel, DrumGenre, InstrumentKind, Project, Track
from ..core.theory import Scale
from .llm import LLMBackend, LLMClient, LLMError

Op = dict[str, Any]

OFFLINE_MESSAGE = "Pick a Claude API key or a local Ollama model to enable the AI assistant."
UNPARSEABLE_MESSAGE = "Couldn't parse the assistant's plan."

SYSTEM_PROMPT = """You are the AI producer inside Lemmings Studio, a DAW. You edit the project by
emitting a plan of operations. Reply with JSON:
{"summary": string, "ops": [ <op>, ... ]}

Supported ops (use beats as the time unit; pitch is MIDI number):
- {"op":"add_notes","track":"<name>","clip":0,"notes":[{"pitch":48,"start":0,"length":0.5,"vel":0.9}]}
- {"op":"set_clip_length","track":"<name>","clip":0,"length":16}
- {"op":"clear_clip","track":"<name>","clip":0}
- {"op":"transpose","track":"<name>","clip":0,"semitones":-12}
- {"op":"quantize","track":"<name>","clip":0,"grid":0.25}
- {"op":"humanize","track":"<name>","clip":0,"amount":0.02}
- {"op":"set_automation","track":"<name>","node":"instrument","param":"cutoff","points":[{"beat":0,"value":400},{"beat":8,"value":6000}]}
- {"op":"add_device","track":"<name>","device":"Reverb|Delay|Auto Filter|EQ Eight|Compressor|Tune"}
- {"op":"set_param","track":"<name>","node":"instrument|<deviceIndex>","param":"<id>","value":0.4}
- {"op":"set_drum_groove","track":"<name>","genre":"Lo-Fi|Tech House|Slap House|EDM|Breakbeat"}
- {"op":"set_tempo","bpm":126}

Make tasteful, musical choices. Keep notes within sensible ranges. Prefer
automation with smooth multi-point curves for "brilliant" movement.

For requests like "create 4 bars of bass chords on the Bassline track", emit
concrete MIDI note arrays. Do not answer in prose. Resolve track names from
PROJECT STATE and use set_clip_length + clear_clip + add_notes when creating
a new musical phrase.

If you absolutely must express music in prose, include explicit bar lines or
a 16th-note grid using note names with octaves, e.g. Bar 1: C2 - - - | E2 - G2 -.
The host can translate that grid back into MIDI, but JSON ops are preferred."""


# MARK: - Shared helpers


def extract_json(text: str) -> Optional[str]:
    """First balanced ``{...}`` block in ``text`` (port of ``DescribeASound.extractJSON``).

    Like Swift, braces are counted naively (braces inside strings are not special-cased).
    """
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for idx in range(start, len(text)):
        c = text[idx]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:idx + 1]
    return None


def parse_plan(text: str) -> Optional[dict[str, Any]]:
    """Extract and decode the JSON object from a model reply, or ``None``."""
    raw = extract_json(text)
    if raw is None:
        return None
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def plan_ops(obj: dict[str, Any]) -> list[Op]:
    """``obj["ops"] as? [[String: Any]] ?? []`` — all-or-nothing cast like Swift."""
    ops = obj.get("ops")
    if isinstance(ops, list) and all(isinstance(o, dict) for o in ops):
        return list(ops)
    return []


def swift_round(x: float) -> float:
    """Swift ``Double.rounded()`` (half away from zero; Python's ``round`` is banker's)."""
    return math.copysign(math.floor(abs(x) + 0.5), x)


def swift_double(v: float) -> str:
    """Swift ``"\\(someDouble)"`` interpolation (``1.0``, ``0.25``)."""
    return repr(float(v))


def _num(v: Any) -> Optional[float]:
    """Swift ``num(_:)``: Double / Int / numeric String."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


def _swift_int(s: str) -> Optional[int]:
    """Swift ``Int(String)`` — strict integer parse."""
    if re.fullmatch(r"[+-]?\d+", s or ""):
        return int(s)
    return None


# MARK: - Result


@dataclass
class AssistantResult:
    """Port of Swift ``AssistantResult``."""

    text: str
    ops: list[Op]
    log: list[str] = field(default_factory=list)


# MARK: - Assistant


def project_summary(p: Project, semantic_context: bool = False) -> str:
    """Port of ``AIAssistant.projectSummary``.

    ``semantic_context=True`` (Windows extension, default off so the prompt matches
    Swift) appends the semantic graph's ``agent_context`` markdown.
    """
    lines = [f"tempo={int(p.tempo)} key={p.key_root} scale={p.scale.name} bars={p.length_bars}"]
    for t in p.tracks:
        clip_info = ",".join(f"clip{i}({len(c.notes)}n@{fmt_beat(c.start_beat)})" for i, c in enumerate(t.clips))
        devs = "+".join(d.kind.value for d in t.devices)
        lines.append(f'track "{t.name}" kind={t.kind.value} {clip_info} devices=[{devs}]')
    summary = "\n".join(lines)
    if semantic_context:
        summary += "\n\n" + semantic_summary(p)
    return summary


def semantic_summary(p: Project, max_nodes: int = 48) -> str:
    """Semantic-graph agent context for ``p`` (see :mod:`lemmingsstudio.integrations.semantic_graph`)."""
    from ..integrations.semantic_graph import SemanticProjectGraphBuilder

    return SemanticProjectGraphBuilder.agent_context(p, max_nodes=max_nodes)


def fmt_beat(b: float) -> str:
    """Swift ``String(format: "%.1f", b)``."""
    return f"{b:.1f}"


class AIAssistant:
    """Port of Swift ``struct AIAssistant``.

    ``client`` may be injected (tests / custom transports); by default an
    :class:`LLMClient` for ``backend`` is used.
    """

    system_prompt = SYSTEM_PROMPT

    def __init__(self, backend: LLMBackend, *, client: Any = None, semantic_context: bool = False,
                 local_fallback: bool = False) -> None:
        self.backend = backend
        self.client = client
        self.semantic_context = semantic_context
        #: Windows extension (default off = Swift behaviour): when the backend is
        #: offline or the LLM call raises, try the deterministic prose/generator
        #: fallback on the prompt alone instead of returning/raising.
        self.local_fallback = local_fallback

    def build_user_prompt(self, prompt: str, project: Project) -> str:
        context = project_summary(project, semantic_context=self.semantic_context)
        return f"PROJECT STATE:\n{context}\n\nREQUEST:\n{prompt}"

    def run(self, prompt: str, project: Project) -> AssistantResult:
        """Blocking port of ``AIAssistant.run``. Raises :class:`LLMError` on backend errors
        (Swift ``throws``) unless ``local_fallback`` is enabled."""
        if self.backend.is_offline:
            if self.local_fallback:
                fb = natural_language_fallback(prompt, project, "")
                if fb is not None:
                    return fb
            return AssistantResult(OFFLINE_MESSAGE, [])
        client = self.client or LLMClient(self.backend)
        try:
            text = client.complete(self.system_prompt, self.build_user_prompt(prompt, project), True)
        except LLMError:
            if self.local_fallback:
                fb = natural_language_fallback(prompt, project, "")
                if fb is not None:
                    return fb
            raise
        return self.interpret_reply(prompt, project, text)

    @staticmethod
    def interpret_reply(prompt: str, project: Project, text: str) -> AssistantResult:
        """Turn a raw model reply into a result (JSON plan, else prose fallback)."""
        obj = parse_plan(text)
        if obj is None:
            fb = natural_language_fallback(prompt, project, text)
            return fb if fb is not None else AssistantResult(UNPARSEABLE_MESSAGE, [])
        ops = plan_ops(obj)
        summary = obj.get("summary")
        summary = summary if isinstance(summary, str) else "Done."
        if not ops:
            fb = natural_language_fallback(prompt, project, text)
            if fb is not None:
                return fb
        return AssistantResult(summary, ops)

    project_summary = staticmethod(project_summary)
    natural_language_fallback = staticmethod(lambda prompt, project, model_text: natural_language_fallback(
        prompt, project, model_text))


def assistant_log_lines(prompt: str, result: AssistantResult, exec_log: list[str]) -> list[str]:
    """Lines App.swift ``runAssistant`` appends to ``assistantLog`` on success."""
    return [f"you: {prompt}", f"AI: {result.text}"] + [f"  • {line}" for line in exec_log]


def assistant_error_line(error: BaseException) -> str:
    """``"⚠️ \\(error.localizedDescription)"`` from App.swift ``runAssistant``."""
    return f"⚠️ {error}"


# MARK: - Natural-language fallback


def natural_language_fallback(prompt: str, project: Project, model_text: str) -> Optional[AssistantResult]:
    """Port of ``AIAssistant.naturalLanguageFallback``."""
    source = (prompt + "\n" + model_text).lower()
    wants_notes = any(k in source for k in ("bar", "chord", "notes", "bassline", "melody", "riff", "progression"))
    if not wants_notes:
        return None
    track_name = resolve_requested_track_name(prompt, project)
    count = parse_bar_count(prompt)
    if count is None:
        count = parse_bar_count(model_text)
    bars = max(1, min(32, count if count is not None else 4))
    beat_length = float(bars * max(1, project.beats_per_bar))
    wants_bass = "bass" in source or "bass" in track_name.lower()
    wants_chords = "chord" in source or "progression" in source
    parsed = parse_explicit_midi_notes(prompt + "\n" + model_text, project, bars)
    if parsed:
        notes, parsed_from_prose = parsed, True
    elif wants_chords:
        notes, parsed_from_prose = generate_chord_notes(bars, project, wants_bass), False
    elif wants_bass:
        notes, parsed_from_prose = generate_bass_line_notes(bars, project), False
    else:
        notes, parsed_from_prose = generate_simple_melody_notes(bars, project), False
    if not notes:
        return None
    ops: list[Op] = [
        {"op": "set_clip_length", "track": track_name, "clip": 0, "length": beat_length},
        {"op": "clear_clip", "track": track_name, "clip": 0},
        {"op": "add_notes", "track": track_name, "clip": 0, "notes": notes},
    ]
    summary_kind = ("bass chords" if wants_bass else "chords") if wants_chords else (
        "bassline" if wants_bass else "MIDI phrase")
    source_label = ("parsed from the assistant's prose/grid" if parsed_from_prose
                    else "generated by LemmingsStudio's deterministic fallback")
    log = ["Parsed explicit notes from model prose/table/code block and converted them to MIDI notes."
           if parsed_from_prose else
           "Used deterministic note translator because the model did not return parseable JSON ops or explicit note prose."]
    return AssistantResult(f"Created {bars} bars of {summary_kind} on {track_name} from {source_label}.", ops, log)


_BAR_NUMBER_RE = re.compile(r"(?i)\bbar\s*(\d+)\b")
_MIDI_PITCH_RE = re.compile(r"(?i)^([A-G])([#b]?)(-?\d{1,2})$")
_NOTE_BASE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def parse_explicit_midi_notes(text: str, project: Project, default_bars: int) -> list[Op]:
    """Port of ``parseExplicitMIDINotes``: ``Bar N: ...`` grid lines -> note dicts.

    Dashes / ``_`` / ``~`` hold the previous note; ``r``/``rest``/``silence``/``0`` cut it.
    """
    beats_per_bar = max(1, project.beats_per_bar)
    lines = text.replace("\r", "\n").splitlines()
    parsed_bars: list[tuple[int, list[str]]] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        bar_number = parse_bar_number(line)
        if bar_number is None:
            continue
        cells = extract_grid_cells(line)
        meaningful = [c for c in cells if is_note_token(c)]
        if meaningful and not any(b == bar_number for b, _ in parsed_bars):
            parsed_bars.append((bar_number, cells))
    if not parsed_bars:
        return []
    parsed_bars.sort(key=lambda e: e[0])
    notes: list[Op] = []
    for index, (raw_bar, cells) in enumerate(parsed_bars):
        bar_number = max(1, raw_bar)
        bar_index = (bar_number - 1) if any(b == bar_number for b, _ in parsed_bars) else index
        step = float(beats_per_bar) / float(max(1, len(cells)))
        bar_start = float(bar_index * beats_per_bar)
        active: dict[str, Any] = {"pitch": None, "start": 0.0, "vel": 0.78}

        def close_active(beat: float) -> None:
            if active["pitch"] is None:
                return
            length = max(step, beat - active["start"])
            notes.append({"pitch": max(0, min(127, active["pitch"])), "start": active["start"], "length": length,
                          "vel": active["vel"]})
            active["pitch"] = None

        for cell_index, raw_cell in enumerate(cells):
            beat = bar_start + cell_index * step
            token = clean_midi_token(raw_cell)
            pitch = midi_pitch(token)
            if pitch is not None:
                close_active(beat)
                active["pitch"] = pitch
                active["start"] = beat
                position_in_bar = cell_index % max(1, len(cells))
                active["vel"] = 0.92 if position_in_bar == 0 else (0.84 if cell_index % 4 == 0 else 0.74)
            elif is_hard_rest_token(token):
                close_active(beat)
            # else: hold token -> keep the previous note sounding.
        close_active(bar_start + beats_per_bar)
    notes.sort(key=lambda n: (n["start"], n["pitch"]))
    return notes


def parse_bar_number(line: str) -> Optional[int]:
    m = _BAR_NUMBER_RE.search(line)
    return int(m.group(1)) if m else None


def extract_grid_cells(line: str) -> list[str]:
    """Port of ``extractGridCells(fromBarLine:)``."""
    working = (line.replace("**", "").replace("`", "").replace("—", "-").replace("–", "-")
               .replace("♯", "#").replace("♭", "b"))

    def keep(t: str) -> bool:
        return is_note_token(t) or is_hold_token(t) or is_hard_rest_token(t)

    if "|" in working:
        cells: list[str] = []
        for chunk in working.split("|"):
            cells.extend(tokenize_grid_fragment(_BAR_NUMBER_RE.sub(" ", chunk)))
        return [c for c in cells if keep(c)]
    colon = working.find(":")
    if colon >= 0:
        working = working[colon + 1:]
    else:
        working = _BAR_NUMBER_RE.sub(" ", working)
    return [c for c in tokenize_grid_fragment(working) if keep(c)]


def tokenize_grid_fragment(text: str) -> list[str]:
    for ch in ",;[]()":
        text = text.replace(ch, " ")
    return [t for t in (clean_midi_token(x) for x in text.split()) if t]


def _is_trim_char(ch: str) -> bool:
    # CharacterSet.whitespacesAndNewlines ∪ punctuation, minus "#", "b", "-".
    if ch in "#b-":
        return False
    return ch.isspace() or unicodedata.category(ch).startswith("P")


def clean_midi_token(token: str) -> str:
    """Port of ``cleanMIDIToken``: trim whitespace/punctuation (keeping ``#``, ``b``, ``-``)."""
    s, e = 0, len(token)
    while s < e and _is_trim_char(token[s]):
        s += 1
    while e > s and _is_trim_char(token[e - 1]):
        e -= 1
    return token[s:e].replace("♯", "#").replace("♭", "b").replace("–", "-").replace("—", "-")


def is_note_token(token: str) -> bool:
    return midi_pitch(token) is not None


def is_hold_token(token: str) -> bool:
    return clean_midi_token(token).lower() in ("-", "_", "~", "")


def is_hard_rest_token(token: str) -> bool:
    return clean_midi_token(token).lower() in ("r", "rest", "silence", "0")


def midi_pitch(token: str) -> Optional[int]:
    """Note name with octave (``C2``, ``F#3``, ``Bb-1``) -> MIDI number (C4 = 60)."""
    t = clean_midi_token(token)
    m = _MIDI_PITCH_RE.match(t)
    if not m:
        return None
    letter = m.group(1).upper()
    accidental = m.group(2).lower()
    try:
        octave = int(m.group(3))
    except ValueError:
        return None
    semitone = _NOTE_BASE.get(letter, 0)
    if accidental == "#":
        semitone += 1
    if accidental == "b":
        semitone -= 1
    return max(0, min(127, (octave + 1) * 12 + semitone % 12))


_ON_TRACK_RE = re.compile(r"on\s+(the\s+)?(.+?)\s+track")


def resolve_requested_track_name(prompt: str, project: Project) -> str:
    """Port of ``resolveRequestedTrackName``."""
    lower = prompt.lower()
    for track in project.tracks:
        if track.name.lower() in lower:
            return track.name
    m = _ON_TRACK_RE.search(lower)
    if m:
        phrase = m.group(0)
        phrase = re.sub(r"^on\s+(the\s+)?", "", phrase, count=1)
        phrase = re.sub(r"\s+track$", "", phrase, count=1).strip()
        for t in project.tracks:
            n = t.name.lower()
            if phrase in n or n in phrase:
                return t.name
    if "bass" in lower:
        for t in project.tracks:
            if "bass" in t.name.lower() or "bass" in t.kind.value.lower():
                return t.name
    return project.tracks[0].name if project.tracks else "Track 1"


_BAR_COUNT_RE = re.compile(r"\b\d+\s*bars?\b")
_BAR_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "sixteen": 16}


def parse_bar_count(text: str) -> Optional[int]:
    lower = text.lower()
    m = _BAR_COUNT_RE.search(lower)
    if m:
        digits = "".join(ch for ch in m.group(0) if ch.isdigit())
        return int(digits) if digits else None
    for word, value in _BAR_WORDS.items():
        if f"{word} bar" in lower:
            return value
    return None


def _progression(scale: Scale) -> list[int]:
    # i-bVI-bIII-bVII or I-V-vi-IV pitch-class roots
    return [0, 8, 3, 10] if is_minor(scale) else [0, 7, 9, 5]


def generate_chord_notes(bars: int, project: Project, bass_voicing: bool) -> list[Op]:
    """Port of ``generateChordNotes`` (deterministic four-chord loop)."""
    progression = _progression(project.scale)
    bpb = max(1, project.beats_per_bar)
    notes: list[Op] = []
    for bar in range(bars):
        offset = progression[bar % len(progression)]
        root_pc = (project.key_root + offset + 120) % 12
        root = nearest_midi(root_pc, 36 if bass_voicing else 48, 47 if bass_voicing else 60)
        start = float(bar * bpb)
        length = max(0.5, float(project.beats_per_bar) - 0.125)
        third = chord_third(offset, project.scale)
        chord = ([root, root + 7, root + 12, root + third + 12] if bass_voicing
                 else [root, root + third, root + 7, root + 12])
        for i, pitch in enumerate(chord):
            notes.append({"pitch": max(0, min(127, pitch)), "start": start, "length": length,
                          "vel": 0.92 if i == 0 else 0.78})
    return notes


def generate_bass_line_notes(bars: int, project: Project) -> list[Op]:
    """Port of ``generateBassLineNotes`` (root quarters, fifth on beat 4)."""
    progression = _progression(project.scale)
    notes: list[Op] = []
    for bar in range(bars):
        root_pc = (project.key_root + progression[bar % len(progression)] + 120) % 12
        root = nearest_midi(root_pc, 36, 47)
        bar_start = float(bar * max(1, project.beats_per_bar))
        for step in range(4):
            notes.append({"pitch": root + 7 if step == 3 else root, "start": bar_start + step, "length": 0.75,
                          "vel": 0.95 if step == 0 else 0.82})
    return notes


def generate_simple_melody_notes(bars: int, project: Project) -> list[Op]:
    """Port of ``generateSimpleMelodyNotes`` (eighth-note scale motif)."""
    scale = list(project.scale.intervals) or [0, 2, 4, 5, 7, 9, 11]
    pattern = [0, 2, 4, 2, 5, 4, 2, 1]
    total_steps = bars * max(1, project.beats_per_bar) * 2
    notes: list[Op] = []
    for i in range(total_steps):
        pc = (project.key_root + scale[pattern[i % len(pattern)] % len(scale)]) % 12
        notes.append({"pitch": nearest_midi(pc, 60, 76), "start": i * 0.5, "length": 0.45, "vel": 0.78})
    return notes


def nearest_midi(pc: int, low: int, high: int) -> int:
    normalized = pc % 12
    for n in range(low, high + 1):
        if n % 12 == normalized:
            return n
    return max(0, min(127, low + (normalized - low) % 12))


def is_minor(scale: Scale) -> bool:
    intervals = {i % 12 for i in scale.intervals}
    return 3 in intervals and 4 not in intervals


def chord_third(offset: int, scale: Scale) -> int:
    """Scale-correct third above the chord root (4 or 3 semitones)."""
    intervals = {i % 12 for i in scale.intervals}
    if (offset + 4) % 12 in intervals:
        return 4
    if (offset + 3) % 12 in intervals:
        return 3
    return 3 if is_minor(scale) else 4


# MARK: - Executor

#: Windows extension: the system prompt advertises legacy device names
#: ("Reverb", "Auto Filter", ...) that no longer match DeviceKind raw values;
#: Swift's loose matcher maps some of them to nothing (Reverb, Auto Filter,
#: EQ Eight) or the wrong device (Tune -> Resonators). These aliases are tried
#: after an exact raw-value match and before the loose match.
DEVICE_ALIASES: dict[str, DeviceKind] = {
    "reverb": DeviceKind.reverb,
    "delay": DeviceKind.delay,
    "auto filter": DeviceKind.autoFilter,
    "eq eight": DeviceKind.eqEight,
    "compressor": DeviceKind.compressor,
    "tune": DeviceKind.tune,
}


def resolve_device_kind(name: str) -> Optional[DeviceKind]:
    """``DeviceKind(rawValue:) ?? alias ?? deviceKindLoose``."""
    try:
        return DeviceKind(name)
    except ValueError:
        pass
    low = name.lower().strip()
    if low in DEVICE_ALIASES:
        return DEVICE_ALIASES[low]
    for k in DeviceKind:
        if k.name.lower() == low:
            return k
    for k in DeviceKind:
        raw = k.value.lower()
        if raw == low or low in raw:
            return k
    return None


class AssistantExecutor:
    """Port of Swift ``enum AssistantExecutor`` (mutates models; call on the UI thread)."""

    @staticmethod
    def apply(project: Project, ops: list[Op], *,
              live_node: Optional[Callable[[Track, str], Any]] = None,
              on_structure_changed: Optional[Callable[[], None]] = None,
              live_drum_kit: Optional[Callable[[Track], Any]] = None,
              on_tempo_changed: Optional[Callable[[float], None]] = None,
              rng: Optional[random.Random] = None) -> list[str]:
        """Apply ``ops`` to ``project`` and return log lines.

        Engine hooks replace Swift's ``AudioEngine`` parameter:
        ``live_node(track, node_id)`` -> object with ``set_param(id, value)`` or None;
        ``live_drum_kit(track)`` -> object with a ``genre`` attribute or None;
        ``on_tempo_changed(bpm)`` mirrors ``engine.transport.tempo = bpm``;
        ``on_structure_changed()`` mirrors ``engine.rebuild()`` (called once, after all ops,
        only when devices were added).
        """
        from .generative import humanize_notes

        rnd = rng or random.Random()
        log: list[str] = []
        needs_rebuild = False
        for op in ops:
            kind = op.get("op")
            if not isinstance(kind, str):
                continue
            if kind == "set_tempo":
                bpm = _num(op.get("bpm"))
                if bpm is not None:
                    project.tempo = bpm
                    if on_tempo_changed:
                        on_tempo_changed(bpm)
                    log.append(f"Tempo → {int(bpm)}")
            elif kind == "add_notes":
                t = _track(op, project)
                if t is None:
                    continue
                clip = _clip(op, t, True)
                arr = op.get("notes")
                if isinstance(arr, list) and all(isinstance(n, dict) for n in arr):
                    farthest = 0.0
                    for n in arr:
                        start = _num(n.get("start"))
                        start = 0.0 if start is None else start
                        length = _num(n.get("length"))
                        length = 0.5 if length is None else length
                        pitch = _num(n.get("pitch"))
                        vel = _num(n.get("vel"))
                        if clip is not None:
                            clip.notes.append(ClipNote(int(60 if pitch is None else pitch), start, length,
                                                       0.9 if vel is None else vel))
                        farthest = max(farthest, start + length)
                    if clip is not None and farthest > clip.length_beats:
                        clip.length_beats = float(math.ceil(farthest))
                    log.append(f"Added {len(arr)} notes to {t.name}")
            elif kind == "clear_clip":
                c = _clip(op, _track(op, project), False)
                if c is not None:
                    c.notes.clear()
                    log.append("Cleared clip")
            elif kind == "set_clip_length":
                c = _clip(op, _track(op, project), True)
                length = _num(op.get("length"))
                if c is not None and length is not None:
                    c.length_beats = max(0.25, length)
                    c.loop_length_beats = max(c.loop_length_beats, min(c.length_beats, max(1.0, length)))
                    log.append(f"Clip length → {c.length_beats:.1f} beats")
            elif kind == "transpose":
                c = _clip(op, _track(op, project), False)
                s = _num(op.get("semitones"))
                if c is not None and s is not None:
                    for n in c.notes:
                        n.pitch += int(s)
                    log.append(f"Transposed {int(s)} st")
            elif kind == "quantize":
                c = _clip(op, _track(op, project), False)
                if c is not None:
                    g = _num(op.get("grid"))
                    g = 0.25 if g is None else g
                    if g != 0:  # Swift would produce NaN starts for grid 0
                        for n in c.notes:
                            n.start = swift_round(n.start / g) * g
                    log.append(f"Quantized to {swift_double(g)}")
            elif kind == "humanize":
                c = _clip(op, _track(op, project), False)
                if c is not None:
                    a = _num(op.get("amount"))
                    a = 0.02 if a is None else a
                    humanize_notes(c.notes, abs(a), rng=rnd)
                    name = op.get("track")
                    log.append(f"Humanized {name if isinstance(name, str) else '?'}")
            elif kind == "set_automation":
                t = _track(op, project)
                if t is None:
                    continue
                node = op.get("node") if isinstance(op.get("node"), str) else "instrument"
                param = op.get("param") if isinstance(op.get("param"), str) else "cutoff"
                lane = t.lane(_resolve_node_id(node, t), param)
                lane.points.clear()
                pts = op.get("points")
                if isinstance(pts, list) and all(isinstance(p, dict) for p in pts):
                    for p in pts:
                        beat, value = _num(p.get("beat")), _num(p.get("value"))
                        lane.add_point(0.0 if beat is None else beat, 0.0 if value is None else value)
                log.append(f"Automation: {t.name}.{param} ({len(lane.points)} pts)")
            elif kind == "add_device":
                t = _track(op, project)
                name = op.get("device")
                if t is None or not isinstance(name, str):
                    continue
                dk = resolve_device_kind(name)
                if dk is None:
                    continue
                t.devices.append(DeviceModel(dk))
                needs_rebuild = True
                log.append(f"Added {dk.value} to {t.name}")
            elif kind == "set_param":
                t = _track(op, project)
                if t is None:
                    continue
                node = op.get("node") if isinstance(op.get("node"), str) else "instrument"
                node_id = _resolve_node_id(node, t)
                param = op.get("param")
                v = _num(op.get("value"))
                if isinstance(param, str) and v is not None:
                    live = live_node(t, node_id) if live_node else None
                    if live is not None:
                        live.set_param(param, v)
                    for model in t.devices:
                        if model.node_id == node_id:
                            model.params[param] = v
                            break
                    log.append(f"{t.name}.{param} = {swift_double(v)}")
            elif kind == "set_drum_groove":
                t = _track(op, project)
                raw = op.get("genre") if isinstance(op.get("genre"), str) else ""
                if t is None or t.kind is not InstrumentKind.drums:
                    continue
                try:
                    g = DrumGenre(raw)
                except ValueError:
                    continue
                t.drum_genre = g
                kit = live_drum_kit(t) if live_drum_kit else None
                if kit is not None:
                    kit.genre = g
                apply_groove_to_steps(t, g)
                log.append(f"{t.name} groove → {g.value}")
            else:
                log.append(f"Skipped unknown op {kind}")
        if needs_rebuild and on_structure_changed:
            on_structure_changed()
        return log


def _track(op: Op, p: Project) -> Optional[Track]:
    name = op.get("track")
    if not isinstance(name, str):
        return p.tracks[0] if p.tracks else None
    for t in p.tracks:
        if t.name.lower() == name.lower():
            return t
    i = _swift_int(name)
    if i is not None and 0 <= i < len(p.tracks):
        return p.tracks[i]
    return None


def _clip(op: Op, track: Optional[Track], create_if_needed: bool) -> Optional[Clip]:
    if track is None:
        return None
    n = _num(op.get("clip"))
    idx = int(n) if n is not None else 0
    if 0 <= idx < len(track.clips):
        return track.clips[idx]
    if create_if_needed:
        c = Clip("AI Clip", 0, 16, color=track.color)
        track.clips.append(c)
        return c
    return None


def _resolve_node_id(node: str, track: Track) -> str:
    if node == "instrument":
        return "instrument"
    i = _swift_int(node)
    if i is not None and 0 <= i < len(track.devices):
        return track.devices[i].node_id
    for m in track.devices:
        if m.kind.value.lower() == node.lower():
            return m.node_id
    return "instrument"


def apply_groove_to_steps(track: Track, genre: DrumGenre) -> None:
    """``StepPattern.loadDrumGroove(DrumKitLibrary.groove(for:))`` + layer sync + enable steps."""
    from ..dsp.instruments import groove

    pattern = track.step_pattern
    pattern.clear_all()
    for voice, row in groove(genre):
        for i, on in enumerate(row):
            if i < len(pattern.steps) and on == 1:
                pattern.steps[i].set(voice.midi_note, True)
    track.sync_layer_cells_from_pattern()
    track.use_step_sequencer = True
