"""MIDI mapping (CC / pitch bend → automatable parameter) and the MIDI-learn flow.

Port of the mapping half of Audio/MIDIInput.swift (``MIDIControlKind``,
``MIDIControlDescriptor``, ``MIDIMapping``, ``MIDILearnTarget``,
``MIDIMappingStore``) plus ``beginMIDILearn`` / ``cancelMIDILearn`` /
``completeMIDILearn`` / ``applyMIDIMapping`` from App/App.swift.

Channel convention (deliberate fix of a macOS quirk)
---------------------------------------------------
On macOS ``MIDIMapping.channel`` is documented as "0 == omni" but
``completeMIDILearn`` stores the *zero-based* channel of the learned control, so
a control learned on MIDI channel 1 (zero-based 0) silently becomes omni and
fires for every channel. Here mapping channels are **1-based with 0 = omni**:

* ``MIDIMapping.channel == 0``  → omni (matches any channel)
* ``MIDIMapping.channel == N``  → only MIDI channel N (1..16)

Incoming channels passed to :meth:`MIDIMappingStore.matches` /
:meth:`MIDIMappingStore.matches_pitch_bend` are the raw **zero-based** channel
from the wire (exactly what :mod:`lemmingsstudio.midi.input` delivers).
Learned mappings therefore store ``control.channel + 1``. Persisted JSON carries
``"channelBase": 1`` so a future migration can tell the two conventions apart;
documents without it (e.g. imported from a macOS build) are treated as the macOS
zero-based form and converted (``ch > 0`` → ``ch + 1``; ``0`` stays omni, which is
what macOS effectively did for it anyway).
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Iterable, Protocol

SETTINGS_KEY = "midiMappings"


class MIDIControlKind(str, Enum):
    cc = "cc"
    pitchBend = "pitchBend"

    @property
    def label(self) -> str:
        return "CC" if self is MIDIControlKind.cc else "Pitch Bend"


@dataclass(frozen=True)
class MIDIControlDescriptor:
    """A learnable control gesture as seen on the wire. ``channel`` is zero-based."""

    kind: MIDIControlKind
    number: int | None = None
    channel: int = 0

    @property
    def display_name(self) -> str:
        if self.kind is MIDIControlKind.cc:
            return f"CC {self.number or 0} ch {self.channel + 1}"
        return f"Pitch Bend ch {self.channel + 1}"


@dataclass
class MIDIMapping:
    """One control → parameter binding. ``channel``: 0 = omni, else 1-based (see module doc)."""

    control_kind: MIDIControlKind
    cc: int
    channel: int
    node_id: str
    param_id: str
    source: str = "learn"
    track_name: str | None = None
    id: uuid.UUID = field(default_factory=uuid.uuid4)

    @classmethod
    def for_cc(cls, cc: int, channel: int = 0, track_name: str | None = None, *, node_id: str,
               param_id: str, source: str) -> "MIDIMapping":
        return cls(MIDIControlKind.cc, int(cc), int(channel), node_id, param_id, source, track_name)

    @classmethod
    def for_pitch_bend(cls, channel: int = 0, track_name: str | None = None, *, node_id: str,
                       param_id: str, source: str) -> "MIDIMapping":
        return cls(MIDIControlKind.pitchBend, -1, int(channel), node_id, param_id, source, track_name)

    @property
    def control_label(self) -> str:
        return f"CC {self.cc}" if self.control_kind is MIDIControlKind.cc else "Pitch Bend"

    @property
    def channel_label(self) -> str:
        return "Omni" if self.channel == 0 else f"ch {self.channel}"

    def accepts_channel(self, zero_based_channel: int) -> bool:
        return self.channel == 0 or self.channel == zero_based_channel + 1

    # -- JSON -------------------------------------------------------------
    def to_json(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "controlKind": self.control_kind.value,
            "cc": self.cc,
            "channel": self.channel,
            "channelBase": 1,
            "trackName": self.track_name,
            "nodeID": self.node_id,
            "paramID": self.param_id,
            "source": self.source,
        }

    @classmethod
    def from_json(cls, doc: dict[str, Any]) -> "MIDIMapping | None":
        try:
            kind = MIDIControlKind(doc.get("controlKind", "cc"))
            ch = int(doc.get("channel", 0))
            if int(doc.get("channelBase", 0)) != 1 and ch > 0:
                ch += 1  # macOS zero-based form → 1-based
            try:
                mid = uuid.UUID(str(doc.get("id")))
            except (ValueError, TypeError):
                mid = uuid.uuid4()
            return cls(kind, int(doc.get("cc", -1 if kind is MIDIControlKind.pitchBend else 0)),
                       max(0, min(16, ch)), str(doc["nodeID"]), str(doc["paramID"]),
                       str(doc.get("source", "learn")), doc.get("trackName"), mid)
        except (KeyError, ValueError, TypeError):
            return None


@dataclass(frozen=True)
class MIDILearnTarget:
    track_id: Any
    track_name: str
    node_id: str
    param_id: str
    param_name: str


class MIDIMappingStore:
    """Thread-safe mapping list (UI edits while the MIDI dispatcher matches)."""

    def __init__(self, mappings: Iterable[MIDIMapping] = ()):
        self._lock = threading.RLock()
        self._mappings: list[MIDIMapping] = []
        for m in mappings:
            self.add(m)

    @property
    def mappings(self) -> list[MIDIMapping]:
        with self._lock:
            return list(self._mappings)

    def add(self, m: MIDIMapping) -> None:
        """Replace any mapping with the same kind/cc/channel/trackName, then append (Swift ``add``)."""
        with self._lock:
            self._mappings = [o for o in self._mappings
                              if not (o.control_kind == m.control_kind and o.cc == m.cc
                                      and o.channel == m.channel and o.track_name == m.track_name)]
            self._mappings.append(m)

    def remove(self, mapping_id: uuid.UUID) -> None:
        with self._lock:
            self._mappings = [m for m in self._mappings if m.id != mapping_id]

    def clear(self) -> None:
        with self._lock:
            self._mappings.clear()

    def merge(self, incoming: Iterable[MIDIMapping]) -> None:
        for m in incoming:
            self.add(m)

    def matches(self, cc: int, channel: int) -> list[MIDIMapping]:
        """CC mappings for an incoming CC on zero-based ``channel``."""
        with self._lock:
            return [m for m in self._mappings
                    if m.control_kind is MIDIControlKind.cc and m.cc == cc and m.accepts_channel(channel)]

    def matches_pitch_bend(self, channel: int) -> list[MIDIMapping]:
        with self._lock:
            return [m for m in self._mappings
                    if m.control_kind is MIDIControlKind.pitchBend and m.accepts_channel(channel)]

    # -- persistence (Settings key "midiMappings") -------------------------
    def to_json(self) -> list[dict[str, Any]]:
        return [m.to_json() for m in self.mappings]

    @classmethod
    def from_json(cls, docs: Any) -> "MIDIMappingStore":
        store = cls()
        if isinstance(docs, list):
            for d in docs:
                if isinstance(d, dict):
                    m = MIDIMapping.from_json(d)
                    if m is not None:
                        store.add(m)
        return store

    def save(self, settings: Any) -> None:
        settings.set(SETTINGS_KEY, self.to_json())

    @classmethod
    def load(cls, settings: Any) -> "MIDIMappingStore":
        return cls.from_json(settings.get(SETTINGS_KEY))


class MIDILearnSession:
    """The MIDI-learn state machine from App.swift, producing the exact status strings."""

    IDLE = "MIDI learn idle"

    def __init__(self, store: MIDIMappingStore):
        self.store = store
        self.pending: MIDILearnTarget | None = None
        self.status = self.IDLE
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        return self.pending is not None

    def begin(self, track_id: Any, track_name: str, node_id: str, param_id: str, param_name: str) -> str:
        with self._lock:
            self.pending = MIDILearnTarget(track_id, track_name, node_id, param_id, param_name)
            self.status = f"Move a MIDI knob/slider or pitch-bend wheel for ‘{param_name}’"
            return self.status

    def cancel(self) -> str:
        with self._lock:
            self.pending = None
            self.status = "MIDI learn cancelled"
            return self.status

    def complete(self, control: MIDIControlDescriptor) -> str | None:
        """Bind the pending target to ``control``. Returns the status string, or None if not learning."""
        with self._lock:
            target = self.pending
            if target is None:
                return None
            ch = control.channel + 1  # 1-based; see module docstring
            if control.kind is MIDIControlKind.cc:
                m = MIDIMapping.for_cc(control.number or 0, ch, target.track_name, node_id=target.node_id,
                                       param_id=target.param_id, source="learn")
            else:
                m = MIDIMapping.for_pitch_bend(ch, target.track_name, node_id=target.node_id,
                                               param_id=target.param_id, source="learn")
            self.store.add(m)
            self.pending = None
            self.status = f"Mapped {control.display_name} → {target.track_name} · {target.param_name}"
            return self.status


# -- applying ------------------------------------------------------------------

class _ParamNode(Protocol):
    @property
    def automatable_params(self) -> list: ...

    def set_param(self, pid: str, value: float) -> None: ...


ResolveNode = Callable[[MIDIMapping], "_ParamNode | None"]


def apply_mapping(mapping: MIDIMapping, normalized_value: float, resolve_node: ResolveNode) -> tuple[Any, float] | None:
    """Port of ``applyMIDIMapping``: denormalize into the target param range and set it.

    ``resolve_node(mapping)`` must return the live node (track by ``mapping.track_name``
    falling back to the selected track, then node by ``mapping.node_id``). Returns
    ``(ParamInfo, value)`` so the caller can write automation while recording.
    """
    node = resolve_node(mapping)
    if node is None:
        return None
    info = next((p for p in node.automatable_params if p.id == mapping.param_id), None)
    if info is None:
        return None
    norm = max(0.0, min(1.0, float(normalized_value)))
    value = info.denormalize(norm)
    node.set_param(mapping.param_id, value)
    return info, value


def apply_cc(store: MIDIMappingStore, number: int, value01: float, channel: int,
             resolve_node: ResolveNode) -> list[tuple[MIDIMapping, Any, float]]:
    out = []
    for m in store.matches(number, channel):
        r = apply_mapping(m, value01, resolve_node)
        if r:
            out.append((m, r[0], r[1]))
    return out


def apply_pitch_bend(store: MIDIMappingStore, value: float, channel: int,
                     resolve_node: ResolveNode) -> list[tuple[MIDIMapping, Any, float]]:
    """Pitch bend −1…1 maps to 0…1 (``(value + 1) * 0.5``) as in handleMIDI."""
    out = []
    for m in store.matches_pitch_bend(channel):
        r = apply_mapping(m, (value + 1.0) * 0.5, resolve_node)
        if r:
            out.append((m, r[0], r[1]))
    return out
