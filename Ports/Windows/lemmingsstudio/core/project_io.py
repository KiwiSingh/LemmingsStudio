""".lemmingsproject (JSON) reader/writer — byte-compatible key set with the macOS
ProjectDocument (App/ProjectDocument.swift, version 2).

Windows writes a few *extra* keys (device/track `id`, `drumGenre`,
`stateBase64` for VST3 slots). Swift's Codable ignores unknown keys, so files
remain loadable on macOS; the extra keys make device automation lanes, groups
and sidechains survive reloads (macOS regenerates those UUIDs on load).
"""
from __future__ import annotations

import base64
import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

import numpy as np

from .automation import AutomationLane, AutomationPoint, TempoPoint
from .devices import DeviceKind
from .model import (TRACK_PALETTE, AudioClip, AudioInputMonitorMode, Clip, ClipNote, DeviceModel, DiscoveredPlugin,
                    DrumGenre, ExternalPluginSlot, InstrumentKind, PanMode, PluginFormat, PluginRole, Project,
                    ProjectBitDepth, ProjectChannelFormat, ReturnBus, SendSlot, SequencerLayer,
                    SequencerLayerSource, Track, TrackGroup, TrackOutputMode, WarpMode)
from .theory import SHARP_NAMES, ScaleLibrary

DOCUMENT_VERSION = 2
_SAMPLES_TOKEN = "__LEMMINGS_SAMPLES_{}__"


def _uuid_str(u: uuid.UUID | None) -> str | None:
    return str(u).upper() if u else None


def _parse_uuid(s: Any) -> uuid.UUID | None:
    if not s:
        return None
    try:
        return uuid.UUID(str(s))
    except ValueError:
        return None


def _num(v: float) -> float | int:
    """Encode whole doubles as ints, like Swift's JSONEncoder (124 not 124.0)."""
    f = float(v)
    if f.is_integer() and abs(f) < 1e15:
        return int(f)
    return f


def _f32(v: float) -> float | int:
    return _num(float(f"{float(v):.7g}"))


# MARK: - Encode

def _device_doc(d: DeviceModel) -> dict:
    doc = {
        "kind": d.kind.value,
        "bypassed": d.bypassed,
        "mono": d.mono,
        "params": {k: _num(v) for k, v in d.params.items()},
        "sidechainEnabled": d.sidechain_enabled,
        "id": _uuid_str(d.id),
    }
    if d.sidechain_input_track_id:
        doc["sidechainInputTrackID"] = _uuid_str(d.sidechain_input_track_id)
    return doc


def _slot_doc(s: ExternalPluginSlot) -> dict:
    doc = {"pluginID": s.plugin_id, "name": s.name, "format": s.format.value, "role": s.role.value,
           "hosted": s.hosted}
    if s.path:
        doc["path"] = s.path
    if s.state:
        doc["stateBase64"] = base64.b64encode(s.state).decode("ascii")
    return doc


def _lane_doc(l: AutomationLane) -> dict:
    return {"nodeID": l.node_id, "paramID": l.param_id, "enabled": l.enabled,
            "points": [{"beat": _num(p.beat), "value": _num(p.value)} for p in l.points]}


class _Encoder:
    def __init__(self):
        self.sample_blobs: list[np.ndarray] = []

    def audio_clip(self, c: AudioClip) -> dict:
        token = _SAMPLES_TOKEN.format(len(self.sample_blobs))
        self.sample_blobs.append(c.samples)
        doc = {
            "startBeat": _num(c.start_beat),
            "samples": token,
            "sampleRate": _num(c.sample_rate),
            "devices": [_device_doc(d) for d in c.devices],
            "externalPluginSlots": [_slot_doc(s) for s in c.external_plugin_slots],
            "warpEnabled": c.warp_enabled,
            "warpMode": c.warp_mode.value,
            "originalTempo": _num(c.original_tempo),
            "manualTempoOverride": c.manual_tempo_override,
            "displayName": c.display_name,
            "isActive": c.is_active,
            "trimStartBeats": _num(c.trim_start_beats),
            "loopEnabled": c.loop_enabled,
            "loopLengthBeats": _num(c.loop_length_beats),
            "gainDB": _num(c.gain_db),
            "pitchSemitones": int(c.pitch_semitones),
            "pitchCents": _num(c.pitch_cents),
        }
        if c.source_url:
            doc["sourceURL"] = c.source_url
        if c.length_beats_override is not None:
            doc["lengthBeatsOverride"] = _num(c.length_beats_override)
        return doc

    def track(self, t: Track, index: int) -> dict:
        doc = {
            "id": _uuid_str(t.id),
            "name": t.name,
            "kind": t.kind.value,
            "colorIndex": index,
            "clips": [{
                "name": c.name, "startBeat": _num(c.start_beat), "lengthBeats": _num(c.length_beats),
                "notes": [{"pitch": n.pitch, "start": _num(n.start), "length": _num(n.length),
                           "velocity": _f32(n.velocity)} for n in c.notes],
                "isActive": c.is_active, "loopEnabled": c.loop_enabled, "loopLengthBeats": _num(c.loop_length_beats),
            } for c in t.clips],
            "audioClips": [self.audio_clip(c) for c in t.audio_clips],
            "devices": [_device_doc(d) for d in t.devices],
            "automationLanes": [_lane_doc(l) for l in t.automation_lanes],
            "externalPluginSlots": [_slot_doc(s) for s in t.external_plugin_slots],
            "sequencerLayers": [{
                "name": l.name, "source": l.source.value, "note": l.note, "steps": list(map(bool, l.steps)),
                "velocity": _f32(l.velocity), "octaveOffset": l.octave_offset, "pan": _f32(l.pan),
                "volume": _f32(l.volume),
                **({"samplePath": l.sample_path} if l.sample_path else {}),
                **({"pluginTargetID": l.plugin_target_id} if l.plugin_target_id else {}),
            } for l in t.sequencer_layers],
            "armed": t.armed,
            "inputMonitor": t.input_monitor,
            "audioInputMonitorMode": t.audio_input_monitor_mode.value,
            "audioInputDeviceName": t.audio_input_device_name,
            "audioInputChannelIndex": t.audio_input_channel_index,
            "useStepSequencer": t.use_step_sequencer,
            "volume": _f32(t.volume),
            "pan": _f32(t.pan),
            "mute": t.mute,
            "solo": t.solo,
            "sends": [{"returnBusID": _uuid_str(s.return_bus_id), "amount": _f32(s.amount), "preFader": s.pre_fader}
                      for s in t.sends],
            "outputBusName": t.output_bus_name,
            "outputMode": t.output_mode.value,
            "outputChannelIndex": t.output_channel_index,
            "panMode": t.pan_mode.value,
            "stereoWidth": _f32(t.stereo_width),
            "loopDragEnabled": t.loop_drag_enabled,
            "drumGenre": t.drum_genre.value,
        }
        if t.plugin_target_id:
            doc["pluginTargetID"] = t.plugin_target_id
        if t.audio_input_device_uid:
            doc["audioInputDeviceUID"] = t.audio_input_device_uid
        if t.sequencer_print_source_track_id:
            doc["sequencerPrintSourceTrackID"] = _uuid_str(t.sequencer_print_source_track_id)
        if t.sequencer_print_target_track_id:
            doc["sequencerPrintTargetTrackID"] = _uuid_str(t.sequencer_print_target_track_id)
        return doc

    def project(self, p: Project) -> dict:
        return {
            "version": DOCUMENT_VERSION,
            "name": p.name,
            "tempo": _num(p.tempo),
            "bpm": _num(p.tempo),
            "beatsPerBar": p.beats_per_bar,
            "lengthBars": p.length_bars,
            "keyRoot": p.key_root,
            "keyName": p.key.display_name,
            "scaleName": p.scale.name,
            "keySnapEnabled": p.key_snap_enabled,
            "tempoAutomationEnabled": p.tempo_automation_enabled,
            "tempoPoints": [{"beat": _num(tp.beat), "bpm": _num(tp.bpm)} for tp in p.tempo_points],
            "tracks": [self.track(t, i) for i, t in enumerate(p.tracks)],
            "returnBuses": [{"id": _uuid_str(b.id), "name": b.name, "devices": [_device_doc(d) for d in b.devices],
                             "volume": _f32(b.volume), "pan": _f32(b.pan), "mute": b.mute} for b in p.return_buses],
            "sampleRate": _num(p.sample_rate),
            "bitDepth": p.bit_depth.value,
            "channelFormat": p.channel_format.value,
            "groups": [{"id": _uuid_str(g.id), "name": g.name, "trackIDs": [_uuid_str(i) for i in g.track_ids],
                        "devices": [_device_doc(d) for d in g.devices], "volume": _f32(g.volume),
                        "pan": _f32(g.pan), "mute": g.mute, "solo": g.solo,
                        "automationLanes": [_lane_doc(l) for l in g.automation_lanes]} for g in p.groups],
        }


def _format_samples(arr: np.ndarray) -> str:
    arr = np.asarray(arr, dtype=np.float32)
    if arr.size == 0:
        return "[]"
    # One C-level format op: far faster than json.dumps on millions of floats.
    vals = arr.astype(np.float64).tolist()
    body = ",".join(["%.7g"] * len(vals)) % tuple(vals)
    return "[" + body.replace("nan", "0").replace("inf", "0") + "]"


def encode_project(project: Project) -> str:
    enc = _Encoder()
    doc = enc.project(project)
    text = json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False)
    for i, blob in enumerate(enc.sample_blobs):
        text = text.replace(json.dumps(_SAMPLES_TOKEN.format(i)), _format_samples(blob), 1)
    return text


def save_project(project: Project, path: str | os.PathLike) -> Path:
    """Atomic save: write to a temp file in the same folder, then replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = encode_project(project)
    fd, tmp = tempfile.mkstemp(prefix=".lemmings-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


# MARK: - Decode

def _device(doc: dict) -> DeviceModel:
    kind = DeviceKind.from_raw(doc.get("kind", ""), DeviceKind.reverb)
    params = {k: float(v) for k, v in (doc.get("params") or {}).items()}
    d = DeviceModel(kind, params or None)
    if params:
        # Fill params added in newer builds with defaults, keep saved values.
        from ..dsp.registry import default_params
        for k, v in default_params(kind).items():
            d.params.setdefault(k, v)
    d.bypassed = bool(doc.get("bypassed", False))
    d.mono = bool(doc.get("mono", False))
    d.sidechain_enabled = bool(doc.get("sidechainEnabled", False))
    d.sidechain_input_track_id = _parse_uuid(doc.get("sidechainInputTrackID"))
    saved_id = _parse_uuid(doc.get("id"))
    if saved_id:
        d.id = saved_id
    return d


def _slot(doc: dict) -> ExternalPluginSlot:
    role = PluginRole.from_raw(doc.get("role", ""))
    plugin = DiscoveredPlugin(id=doc.get("pluginID", ""), name=doc.get("name", ""), manufacturer="",
                              is_known_synth=role is PluginRole.instrument,
                              format=PluginFormat.from_raw(doc.get("format", "")), role=role, path=doc.get("path"))
    s = ExternalPluginSlot(plugin, bool(doc.get("hosted", False)))
    if doc.get("stateBase64"):
        try:
            s.state = base64.b64decode(doc["stateBase64"])
        except ValueError:
            s.state = None
    return s


def _lane(doc: dict) -> AutomationLane:
    pts = [AutomationPoint(float(p.get("beat", 0)), float(p.get("value", 0))) for p in doc.get("points", [])]
    return AutomationLane(doc.get("nodeID", ""), doc.get("paramID", ""), pts, bool(doc.get("enabled", True)))


def _audio_clip(doc: dict) -> AudioClip:
    c = AudioClip(float(doc.get("startBeat", 0)), np.asarray(doc.get("samples", []), dtype=np.float32),
                  float(doc.get("sampleRate", 44100)))
    c.devices = [_device(d) for d in doc.get("devices", [])]
    c.external_plugin_slots = [_slot(s) for s in doc.get("externalPluginSlots", [])]
    c.warp_enabled = bool(doc.get("warpEnabled", False))
    try:
        c.warp_mode = WarpMode(doc.get("warpMode") or "Beat")
    except ValueError:
        pass
    c.original_tempo = float(doc.get("originalTempo", 120))
    c.manual_tempo_override = bool(doc.get("manualTempoOverride") or False)
    c.display_name = doc.get("displayName") or "Audio Clip"
    c.source_url = doc.get("sourceURL")
    c.is_active = doc.get("isActive", True) is not False
    lbo = doc.get("lengthBeatsOverride")
    c.length_beats_override = float(lbo) if lbo is not None else None
    c.trim_start_beats = float(doc.get("trimStartBeats") or 0)
    c.loop_enabled = doc.get("loopEnabled", True) is not False
    llb = doc.get("loopLengthBeats")
    c.loop_length_beats = float(llb) if llb is not None else c.arrangement_length_beats(c.original_tempo)
    c.gain_db = float(doc.get("gainDB") or 0)
    c.pitch_semitones = int(doc.get("pitchSemitones") or 0)
    c.pitch_cents = float(doc.get("pitchCents") or 0)
    return c


def _track(doc: dict, index: int) -> Track:
    try:
        kind = InstrumentKind(doc.get("kind", ""))
    except ValueError:
        kind = InstrumentKind.analog
    ci = doc.get("colorIndex", index)
    color = TRACK_PALETTE[(ci if isinstance(ci, int) and ci >= 0 else index) % len(TRACK_PALETTE)]
    t = Track(doc.get("name", "Track"), kind, color)
    saved_id = _parse_uuid(doc.get("id"))
    if saved_id:
        t.id = saved_id
    for cd in doc.get("clips", []):
        notes = [ClipNote(int(n.get("pitch", 60)), float(n.get("start", 0)), float(n.get("length", 0.25)),
                          float(n.get("velocity", 0.9))) for n in cd.get("notes", [])]
        c = Clip(cd.get("name", "Clip"), float(cd.get("startBeat", 0)), float(cd.get("lengthBeats", 4)), notes, color)
        c.is_active = cd.get("isActive", True) is not False
        c.loop_enabled = cd.get("loopEnabled", True) is not False
        llb = cd.get("loopLengthBeats")
        c.loop_length_beats = float(llb) if llb is not None else c.length_beats
        t.clips.append(c)
    t.audio_clips = [_audio_clip(a) for a in doc.get("audioClips", [])]
    t.devices = [_device(d) for d in doc.get("devices", [])]
    t.automation_lanes = [_lane(l) for l in (doc.get("automationLanes") or [])]
    t.external_plugin_slots = [_slot(s) for s in doc.get("externalPluginSlots", [])]
    t.plugin_target_id = doc.get("pluginTargetID")
    if doc.get("sequencerLayers") is not None:
        layers = []
        for ld in doc["sequencerLayers"]:
            try:
                src = SequencerLayerSource(ld.get("source", ""))
            except ValueError:
                src = SequencerLayerSource.builtIn
            steps = [bool(s) for s in ld.get("steps", [])]
            layer = SequencerLayer(ld.get("name", ""), src, int(ld.get("note", 60)), max(len(steps), 16),
                                   float(ld.get("velocity", 0.9)), ld.get("samplePath"), ld.get("pluginTargetID"),
                                   int(ld.get("octaveOffset") or 0), float(ld.get("pan") or 0),
                                   float(ld["volume"]) if ld.get("volume") is not None else 1.0)
            layer.steps = steps
            layers.append(layer)
        t.sequencer_layers = layers
    t.rebuild_pattern_from_layers()
    t.armed = bool(doc.get("armed", False))
    t.input_monitor = bool(doc.get("inputMonitor", False))
    mm = doc.get("audioInputMonitorMode") or ("Auto" if t.input_monitor else "Off")
    try:
        t.audio_input_monitor_mode = AudioInputMonitorMode(mm)
    except ValueError:
        t.audio_input_monitor_mode = AudioInputMonitorMode.auto if t.input_monitor else AudioInputMonitorMode.off
    t.audio_input_device_uid = doc.get("audioInputDeviceUID")
    t.audio_input_device_name = doc.get("audioInputDeviceName") or (
        "System Default" if t.audio_input_device_uid is None else "Saved Input")
    t.audio_input_channel_index = int(doc.get("audioInputChannelIndex") or 0)
    t.use_step_sequencer = bool(doc.get("useStepSequencer", False))
    t.volume = float(doc.get("volume", 0.8))
    t.pan = float(doc.get("pan", 0))
    t.mute = bool(doc.get("mute", False))
    t.solo = bool(doc.get("solo", False))
    t.sends = []
    for sd in doc.get("sends") or []:
        bid = _parse_uuid(sd.get("returnBusID"))
        if bid:
            t.sends.append(SendSlot(bid, float(sd.get("amount", 0)), bool(sd.get("preFader", False))))
    t.output_bus_name = doc.get("outputBusName") or "Master"
    try:
        t.output_mode = TrackOutputMode(doc.get("outputMode") or "")
    except ValueError:
        t.output_mode = TrackOutputMode.master
    t.output_channel_index = int(doc.get("outputChannelIndex") or 1)
    try:
        t.pan_mode = PanMode(doc.get("panMode") or "")
    except ValueError:
        t.pan_mode = PanMode.stereoBalance
    sw = doc.get("stereoWidth")
    t.stereo_width = float(sw) if sw is not None else 1.0
    t.loop_drag_enabled = doc.get("loopDragEnabled", True) is not False
    t.sequencer_print_source_track_id = _parse_uuid(doc.get("sequencerPrintSourceTrackID"))
    t.sequencer_print_target_track_id = _parse_uuid(doc.get("sequencerPrintTargetTrackID"))
    if doc.get("drumGenre"):
        try:
            t.drum_genre = DrumGenre(doc["drumGenre"])
        except ValueError:
            pass
    return t


def decode_project(data: str | bytes | dict) -> Project:
    doc = data if isinstance(data, dict) else json.loads(data)
    p = Project()
    p.name = doc.get("name") or "Untitled"
    p.tempo = float(doc.get("bpm") if doc.get("bpm") is not None else doc.get("tempo", 124))
    p.beats_per_bar = int(doc.get("beatsPerBar", 4))
    p.length_bars = int(doc.get("lengthBars", 32))
    p.key_root = int(doc.get("keyRoot", 0)) % 12
    p.scale = ScaleLibrary.by_name(doc.get("scaleName"))
    p.key_snap_enabled = doc.get("keySnapEnabled", True) is not False
    p.tempo_automation_enabled = bool(doc.get("tempoAutomationEnabled", False))
    p.tempo_points = [TempoPoint(float(tp.get("beat", 0)), float(tp.get("bpm", 120)))
                      for tp in doc.get("tempoPoints", [])]
    p.tracks = [_track(td, i) for i, td in enumerate(doc.get("tracks", []))]
    if doc.get("returnBuses") is not None:
        p.return_buses = [ReturnBus(b.get("name", "Return"), [_device(d) for d in b.get("devices", [])],
                                    float(b.get("volume", 0.8)), float(b.get("pan", 0)), bool(b.get("mute", False)),
                                    id=_parse_uuid(b.get("id")) or uuid.uuid4()) for b in doc["returnBuses"]]
    if doc.get("sampleRate"):
        p.sample_rate = float(doc["sampleRate"])
    if doc.get("bitDepth"):
        try:
            p.bit_depth = ProjectBitDepth(doc["bitDepth"])
        except ValueError:
            p.bit_depth = ProjectBitDepth.float32
    if doc.get("channelFormat"):
        try:
            p.channel_format = ProjectChannelFormat(doc["channelFormat"])
        except ValueError:
            p.channel_format = ProjectChannelFormat.stereo
    if doc.get("groups") is not None:
        p.groups = []
        for g in doc["groups"]:
            grp = TrackGroup(g.get("name", "Group"), [u for u in (_parse_uuid(x) for x in g.get("trackIDs", [])) if u],
                             [_device(d) for d in g.get("devices", [])], float(g.get("volume", 1)),
                             float(g.get("pan", 0)), bool(g.get("mute", False)), bool(g.get("solo", False)),
                             [_lane(l) for l in (g.get("automationLanes") or [])],
                             id=_parse_uuid(g.get("id")) or uuid.uuid4())
            p.groups.append(grp)
            for t in p.tracks:
                if t.id in grp.track_ids:
                    t.group_id = grp.id
    return p


def load_project(path: str | os.PathLike) -> Project:
    with open(path, "r", encoding="utf-8") as fh:
        return decode_project(fh.read())
