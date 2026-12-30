"""Semantic project graph (port of Semantic/SemanticProjectGraph.swift)."""
from __future__ import annotations

from lemmingsstudio.core.devices import DeviceKind
from lemmingsstudio.core.model import AudioClip, Clip, ClipNote, DeviceModel, InstrumentKind, Project, Track
from lemmingsstudio.integrations.semantic_graph import (SemanticProjectEdgeKind, SemanticProjectGraphBuilder,
                                                        SemanticProjectNodeKind, agent_context)


def make_project() -> Project:
    p = Project()
    p.name = "Song"
    p.tracks.append(Track("Kick Drum", InstrumentKind.drums))
    p.tracks.append(Track("Keys", InstrumentKind.analog))
    keys = p.tracks[1]
    keys.clips.append(Clip("Verse", 4, 8, [ClipNote(60, 0, 1)]))
    keys.devices.append(DeviceModel(DeviceKind.reverb))
    keys.lane("instrument", "cutoff").add_point(0, 1)
    ac = AudioClip(0, [0.0] * 10, 44100.0)
    ac.display_name = "Vox Take"
    keys.audio_clips.append(ac)
    return p


def test_graph_nodes_and_edges():
    p = make_project()
    g = SemanticProjectGraphBuilder.build(p)
    proj = g.node("project")
    assert proj.properties == {"tempo": "124.0", "beatsPerBar": "4", "lengthBars": "32"}
    assert proj.tags == sorted(["C Major (Ionian)", "Major (Ionian)", "macOS", "semantic-graph"])
    kick = g.node("track:0:Kick Drum")
    assert kick.role == "Kick" and kick.properties["volume"] == "0.8" and kick.properties["output"] == "Master"
    keys = g.node("track:1:Keys")
    assert keys.role == "Analog Synth"
    clip = g.node("midi:1:Verse:4.0")
    assert clip.kind is SemanticProjectNodeKind.midiClip and clip.properties["notes"] == "1"
    audio = g.node("audio:1:Vox Take:0.0")
    assert audio.role == "Vocal" and audio.properties["lengthBeats"] == "4.0" and audio.properties["sourceURL"] == "unknown"
    dev = g.node("device:1:0:Room Space")
    assert dev.properties == {"bypassed": "false", "params": str(len(p.tracks[1].devices[0].params))}
    lane = g.node("automation:1:instrument:cutoff")
    assert lane.properties == {"nodeID": "instrument", "points": "1"}
    assert g.node("sequencer:0:Kick").properties == {"note": "36", "hits": "0"}
    bus_id = str(p.return_buses[0].id).upper()
    assert g.node(f"return:{bus_id}").name == "A Reverb"
    assert g.nodes[-1].stable_key == "host-mode"
    assert any(e.kind is SemanticProjectEdgeKind.controls and e.label == "cutoff" for e in g.edges)
    assert g.tags == sorted(set(g.tags))
    assert g.to_dict()["nodes"][0]["stableKey"] == "project"


def test_agent_context_markdown():
    p = make_project()
    g = SemanticProjectGraphBuilder.build(p)
    ctx = agent_context(p)
    lines = ctx.split("\n")
    assert lines[:6] == ["# LemmingsStudio Semantic Context", "Project: Song", "Tempo: 124.0 BPM",
                         "Key: C Major (Ionian) Major (Ionian)", f"{len(g.nodes)} nodes • {len(g.edges)} edges", ""]
    assert lines[6] == "• project: Song — Song Session"
    assert lines[7] == "• masterBus: Master — Main Output"
    assert "• track: Kick Drum — Kick" in lines
    short = SemanticProjectGraphBuilder.agent_context(p, max_nodes=3)
    assert len(short.split("\n")) == 6 + 3
