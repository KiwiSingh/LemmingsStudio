"""Semantic project graph for AI agents.

Port of ``Semantic/SemanticProjectGraph.swift``. Swift builds the graph from a
``ProjectDocument`` (the Codable snapshot of a ``Project``); this port reads the
same fields directly from a :class:`lemmingsstudio.core.model.Project`, so node
keys / properties / ``agent_context`` markdown match the macOS output.

Platform tags are kept verbatim ("macOS", "Integrated Mac Companion Host Mode")
so agent prompts stay identical across builds.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable, Optional

from ..core.model import Project


class SemanticProjectNodeKind(str, Enum):
    project = "project"
    track = "track"
    midiClip = "midiClip"
    audioClip = "audioClip"
    device = "device"
    pluginSlot = "pluginSlot"
    automationLane = "automationLane"
    returnBus = "returnBus"
    masterBus = "masterBus"
    sequencerLayer = "sequencerLayer"
    hostMode = "hostMode"
    agentContext = "agentContext"


class SemanticProjectEdgeKind(str, Enum):
    contains = "contains"
    routesTo = "routesTo"
    sendsTo = "sendsTo"
    controls = "controls"
    hostedBy = "hostedBy"
    renderedBy = "renderedBy"
    generatedFrom = "generatedFrom"


@dataclass
class SemanticProjectNode:
    stable_key: str
    kind: SemanticProjectNodeKind
    name: str
    role: Optional[str]
    tags: list[str]
    properties: dict[str, str]
    id: uuid.UUID = field(default_factory=uuid.uuid4)


@dataclass
class SemanticProjectEdge:
    source_key: str
    target_key: str
    kind: SemanticProjectEdgeKind
    label: Optional[str] = None
    id: uuid.UUID = field(default_factory=uuid.uuid4)


@dataclass
class SemanticProjectGraph:
    project_name: str
    tempo: float
    key_name: Optional[str]
    scale_name: str
    nodes: list[SemanticProjectNode]
    edges: list[SemanticProjectEdge]
    tags: list[str]
    schema_version: int = 1
    generated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def summary(self) -> str:
        return f"{len(self.nodes)} nodes • {len(self.edges)} edges"

    def node(self, stable_key: str) -> Optional[SemanticProjectNode]:
        return next((n for n in self.nodes if n.stable_key == stable_key), None)

    def to_dict(self) -> dict[str, Any]:
        """JSON-friendly dict using Swift's Codable (camelCase) key names."""
        def node_dict(n: SemanticProjectNode) -> dict[str, Any]:
            return {"id": str(n.id).upper(), "stableKey": n.stable_key, "kind": n.kind.value, "name": n.name,
                    "role": n.role, "tags": list(n.tags), "properties": dict(n.properties)}

        def edge_dict(e: SemanticProjectEdge) -> dict[str, Any]:
            return {"id": str(e.id).upper(), "sourceKey": e.source_key, "targetKey": e.target_key,
                    "kind": e.kind.value, "label": e.label}

        return {"schemaVersion": self.schema_version, "generatedAt": self.generated_at.isoformat(),
                "projectName": self.project_name, "tempo": self.tempo, "keyName": self.key_name,
                "scaleName": self.scale_name, "nodes": [node_dict(n) for n in self.nodes],
                "edges": [edge_dict(e) for e in self.edges], "tags": list(self.tags)}


def _s(v: Any) -> str:
    """Swift ``String(x)`` / ``"\\(x)"`` for Double / Float / Int / Bool / enum raw values."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, Enum):
        return str(v.value)
    return str(v)


def _raw(v: Any) -> str:
    return v.value if isinstance(v, Enum) else str(v)


def _compact(values: Iterable[Optional[str]]) -> list[str]:
    return sorted({s for s in ((v.strip() if v is not None else None) for v in values) if s})


def _role(name: str, fallback: str) -> str:
    l = name.lower()
    if "kick" in l:
        return "Kick"
    if "snare" in l:
        return "Snare"
    if "hat" in l:
        return "Hi-Hat"
    if "bass" in l:
        return "Bass"
    if "vocal" in l or "vox" in l:
        return "Vocal"
    if "lead" in l:
        return "Lead"
    if "pad" in l:
        return "Pad"
    if "fx" in l:
        return "FX"
    return fallback


class SemanticProjectGraphBuilder:
    """Port of ``enum SemanticProjectGraphBuilder``."""

    @staticmethod
    def build(project: Project) -> SemanticProjectGraph:
        N, E = SemanticProjectNodeKind, SemanticProjectEdgeKind
        nodes: list[SemanticProjectNode] = []
        edges: list[SemanticProjectEdge] = []
        key_name = project.key.display_name
        scale_name = project.scale.name
        nodes.append(SemanticProjectNode(
            "project", N.project, project.name, "Song Session",
            _compact([key_name, scale_name, "macOS", "semantic-graph"]),
            {"tempo": _s(float(project.tempo)), "beatsPerBar": _s(project.beats_per_bar),
             "lengthBars": _s(project.length_bars)}))
        nodes.append(SemanticProjectNode("master", N.masterBus, "Master", "Main Output", ["master", "output"], {}))
        edges.append(SemanticProjectEdge("project", "master", E.contains, "output"))
        for bus in project.return_buses:
            key = f"return:{str(bus.id).upper()}"
            nodes.append(SemanticProjectNode(key, N.returnBus, bus.name, "Return Bus", ["return", "bus"],
                                             {"volume": _s(float(bus.volume)), "pan": _s(float(bus.pan))}))
            edges.append(SemanticProjectEdge("project", key, E.contains, "return"))
            edges.append(SemanticProjectEdge(key, "master", E.routesTo, "master"))
        for ti, track in enumerate(project.tracks):
            track_key = f"track:{ti}:{track.name}"
            kind = _raw(track.kind)
            role = _role(track.name, kind)
            output = track.output_bus_name
            nodes.append(SemanticProjectNode(
                track_key, N.track, track.name, role, _compact([kind, role, output]),
                {"index": _s(ti), "volume": _s(float(track.volume)), "pan": _s(float(track.pan)),
                 "output": output if output is not None else "Master"}))
            edges.append(SemanticProjectEdge("project", track_key, E.contains, "track"))
            edges.append(SemanticProjectEdge(track_key, "master", E.routesTo, output if output is not None else "Master"))
            for clip in track.clips:
                key = f"midi:{ti}:{clip.name}:{_s(float(clip.start_beat))}"
                nodes.append(SemanticProjectNode(
                    key, N.midiClip, clip.name, "MIDI Region", ["midi", "clip"],
                    {"startBeat": _s(float(clip.start_beat)), "lengthBeats": _s(float(clip.length_beats)),
                     "notes": _s(len(clip.notes))}))
                edges.append(SemanticProjectEdge(track_key, key, E.contains, "midi"))
            for clip in track.audio_clips:
                display = clip.display_name
                key = f"audio:{ti}:{display if display is not None else 'Audio'}:{_s(float(clip.start_beat))}"
                length = clip.length_beats_override if clip.length_beats_override is not None else 4.0
                nodes.append(SemanticProjectNode(
                    key, N.audioClip, display if display is not None else "Audio Clip",
                    _role(display if display is not None else (clip.source_url or ""), "Audio Sample"),
                    ["audio", "sample"],
                    {"startBeat": _s(float(clip.start_beat)), "lengthBeats": _s(float(length)),
                     "sourceURL": clip.source_url if clip.source_url is not None else "unknown"}))
                edges.append(SemanticProjectEdge(track_key, key, E.contains, "audio"))
            for di, device in enumerate(track.devices):
                dk = _raw(device.kind)
                key = f"device:{ti}:{di}:{dk}"
                nodes.append(SemanticProjectNode(key, N.device, dk, "Stock Device", ["device", dk],
                                                 {"bypassed": _s(bool(device.bypassed)),
                                                  "params": _s(len(device.params))}))
                edges.append(SemanticProjectEdge(track_key, key, E.contains, "device"))
            for si, slot in enumerate(track.external_plugin_slots):
                fmt, prole = _raw(slot.format), _raw(slot.role)
                key = f"plugin-slot:{ti}:{si}:{slot.plugin_id}"
                nodes.append(SemanticProjectNode(key, N.pluginSlot, slot.name, fmt, ["plugin", fmt, prole],
                                                 {"pluginID": slot.plugin_id, "hosted": _s(bool(slot.hosted))}))
                edges.append(SemanticProjectEdge(track_key, key, E.hostedBy, fmt))
            for lane in track.automation_lanes:
                key = f"automation:{ti}:{lane.node_id}:{lane.param_id}"
                nodes.append(SemanticProjectNode(key, N.automationLane, lane.param_id, "Automation", ["automation"],
                                                 {"nodeID": lane.node_id, "points": _s(len(lane.points))}))
                edges.append(SemanticProjectEdge(track_key, key, E.controls, lane.param_id))
            for layer in track.sequencer_layers:
                key = f"sequencer:{ti}:{layer.name}"
                nodes.append(SemanticProjectNode(key, N.sequencerLayer, layer.name, "Step Sequencer Lane",
                                                 ["sequencer", "drum"],
                                                 {"note": _s(layer.note), "hits": _s(sum(1 for s in layer.steps if s))}))
                edges.append(SemanticProjectEdge(track_key, key, E.contains, "lane"))
        nodes.append(SemanticProjectNode(
            "host-mode", N.hostMode, "Integrated Mac Companion Host Mode", "Desktop Plugin Backend",
            ["macOS", "companion", "host-mode"], {"bonjour": "_lemmings-plugin._tcp", "buildfix": "260"}))
        edges.append(SemanticProjectEdge("project", "host-mode", E.contains, "backend"))
        tags = sorted({t for n in nodes for t in n.tags})
        return SemanticProjectGraph(project.name, float(project.tempo), key_name, scale_name, nodes, edges, tags)

    @staticmethod
    def agent_context(project: Project, max_nodes: int = 48) -> str:
        """Markdown digest of the first ``max_nodes`` nodes (Swift ``agentContext``)."""
        return agent_context_for_graph(SemanticProjectGraphBuilder.build(project), max_nodes)


def agent_context_for_graph(graph: SemanticProjectGraph, max_nodes: int = 48) -> str:
    lines = [f"• {n.kind.value}: {n.name}" + (f" — {n.role}" if n.role is not None else "")
             for n in graph.nodes[:max(0, max_nodes)]]
    header = ["# LemmingsStudio Semantic Context", f"Project: {graph.project_name}",
              f"Tempo: {_s(float(graph.tempo))} BPM",
              f"Key: {graph.key_name if graph.key_name is not None else '?'} {graph.scale_name}",
              graph.summary, ""]
    return "\n".join(header + lines)


def build_semantic_graph(project: Project) -> SemanticProjectGraph:
    """Module-level alias for :meth:`SemanticProjectGraphBuilder.build`."""
    return SemanticProjectGraphBuilder.build(project)


def agent_context(project: Project, max_nodes: int = 48) -> str:
    """Module-level alias for :meth:`SemanticProjectGraphBuilder.agent_context`."""
    return SemanticProjectGraphBuilder.agent_context(project, max_nodes)
