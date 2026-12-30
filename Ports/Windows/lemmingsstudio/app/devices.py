"""Device rack, mixer-device, plug-in slot and automation actions (AppState port)."""
from __future__ import annotations

import uuid

from ..core.automation import DEVICE_ON_PARAM, AutomationPoint, ParamInfo, TempoPoint, P
from ..core.devices import DeviceKind
from ..core.model import (AudioClip, DeviceModel, DiscoveredPlugin, ExternalPluginSlot, InstrumentKind, PluginRole,
                          ReturnBus, Track, TrackGroup)
from ..dsp.effects import FX_ARCHITECT_PRESET_VALUES
from ..dsp.registry import params_for_device
from .base import DetailDeck, UndoableEdit, Workspace
from .tracks import builtin_instrument_kind

UTILITY_PRESETS = {
    "Center": {"gain": 0, "width": 1, "balance": 0, "mono": 0, "invertL": 0, "invertR": 0, "swap": 0},
    "Hard L": {"balance": -1},
    "Hard R": {"balance": 1},
    "Mono": {"width": 0, "mono": 1},
    "Phase Ø": {"invertL": 1, "invertR": 1},
    "Swap": {"swap": 1},
}

MIXER_DEVICE_PREFIX = "lemmings-mixer-device:"
PLUGIN_PREFIX = "lemmings-plugin:"
EFFECT_PREFIX = "lemmings-effect:"
SAMPLE_PREFIX = "lemmings-sample:"
SPLICE_PREFIX = "lemmings-splice-sample:"


class DeviceActions:
    # ------------------------------------------------------------------ built-in instruments

    def ensure_builtin_instrument_device(self, kind: DeviceKind, track: Track):
        if builtin_instrument_kind(kind) is None:
            return
        track.devices = [d for d in track.devices if builtin_instrument_kind(d.kind) is None]
        track.devices.insert(0, DeviceModel(kind))

    def ensure_visible_instrument_device(self, track: Track):
        if any(builtin_instrument_kind(d.kind) for d in track.devices):
            return
        if track.kind is InstrumentKind.oscillatron:
            self.ensure_builtin_instrument_device(DeviceKind.oscillatron, track)
        elif track.kind is InstrumentKind.lemmingBass:
            self.ensure_builtin_instrument_device(DeviceKind.lemmingBass, track)
        else:
            return
        self.engine.refresh_devices(track)

    def _load_builtin_instrument(self, kind: DeviceKind, track: Track, record_undo: bool = True) -> bool:
        ik = builtin_instrument_kind(kind)
        if ik is None:
            return False
        old = (track.kind, track.name, track.use_step_sequencer, [d.copy() for d in track.devices])
        track.kind = ik
        if not old[1].strip() or old[1] == old[0].value or old[1] in ("Audio", "Audio Track"):
            track.name = kind.value
        track.use_step_sequencer = ik.is_step_editable
        self.ensure_builtin_instrument_device(kind, track)
        self.select_track(track)
        self.detail_deck = DetailDeck.devices
        self.workspace = Workspace.arrangement
        self.set_status(f"Loaded built-in instrument {kind.value} on ‘{track.name}’")
        if record_undo:
            def undo():
                track.kind, track.name, track.use_step_sequencer = old[0], old[1], old[2]
                track.devices = [d.copy() for d in old[3]]
            self.register_undo(UndoableEdit(f"Load {kind.value}", undo,
                                            lambda: self._load_builtin_instrument(kind, track, False)))
        self.engine.rebuild()
        self.notify_structure()
        self.notify_devices()
        return True

    # ------------------------------------------------------------------ add / insert / remove

    def add_effect(self, kind: DeviceKind, to):
        if isinstance(to, Track):
            return self.add_effect_to_track(kind, to)
        if isinstance(to, AudioClip):
            return self.add_effect_to_clip(kind, to)
        if isinstance(to, TrackGroup):
            return self.insert_effect_to_group(kind, to, len(to.devices))
        if isinstance(to, ReturnBus):
            return self.insert_effect_to_bus(kind, to, len(to.devices))

    def add_effect_to_track(self, kind: DeviceKind, track: Track):
        if self._load_builtin_instrument(kind, track):
            return
        d = DeviceModel(kind)
        track.devices.append(d)
        self.select_track(track)
        self.detail_deck = DetailDeck.devices
        self.workspace = Workspace.arrangement
        self.set_status(f"Added {kind.value} to track ‘{track.name}’")

        def undo():
            if d in track.devices:
                track.devices.remove(d)
            self.engine.refresh_devices(track)

        def redo():
            track.devices.append(d)
            self.engine.refresh_devices(track)
        self.register_undo(UndoableEdit(f"Add {kind.value}", undo, redo))
        self.engine.refresh_devices(track)
        self.notify_devices()

    def add_effect_to_selected_or_new(self, kind: DeviceKind):
        t = self.selected_track
        if t is None:
            ik = builtin_instrument_kind(kind)
            t = self.add_track(ik or InstrumentKind.audio, name=kind.value if ik else "Audio FX")
        self.add_effect_to_track(kind, t)

    def add_effect_to_clip(self, kind: DeviceKind, clip: AudioClip):
        if builtin_instrument_kind(kind) is not None:
            self.set_status(f"{kind.value} is an instrument. Add it to a MIDI/instrument track, not as a clip insert.")
            return
        d = DeviceModel(kind)
        clip.devices.append(d)
        self.selected_audio_clip_id = clip.id
        self.set_status(f"Added {kind.value} to selected clip")
        self.register_undo(UndoableEdit(f"Add {kind.value} to Clip",
                                        lambda: clip.devices.remove(d) if d in clip.devices else None,
                                        lambda: clip.devices.append(d)))
        self.notify_devices()
        self.notify_content()

    def insert_effect(self, kind: DeviceKind, to, index: int):
        if isinstance(to, TrackGroup):
            return self.insert_effect_to_group(kind, to, index)
        if isinstance(to, ReturnBus):
            return self.insert_effect_to_bus(kind, to, index)
        track = to
        if self._load_builtin_instrument(kind, track):
            return
        d = DeviceModel(kind)
        target = max(0, min(index, len(track.devices)))
        track.devices.insert(target, d)
        self.select_track(track)
        self.selected_mixer_device_track_id = track.id
        self.selected_mixer_device_ids = {d.id}
        self.set_status(f"Inserted {kind.value} at slot {target + 1} on {track.name}")

        def undo():
            if d in track.devices:
                track.devices.remove(d)
            self.engine.refresh_devices(track)

        def redo():
            track.devices.insert(max(0, min(target, len(track.devices))), d)
            self.engine.refresh_devices(track)
        self.register_undo(UndoableEdit(f"Insert {kind.value}", undo, redo))
        self.engine.refresh_devices(track)
        self.notify_devices()

    def insert_effect_to_group(self, kind: DeviceKind, group: TrackGroup, index: int):
        if builtin_instrument_kind(kind) is not None:
            self.set_status(f"{kind.value} is an instrument. Create/load it on a track instead of a group bus.")
            return
        group.devices.insert(max(0, min(index, len(group.devices))), DeviceModel(kind))
        self.set_status(f"Inserted {kind.value} on group ‘{group.name}’")
        self.engine.rebuild()
        self.notify_devices()

    def insert_effect_to_bus(self, kind: DeviceKind, bus: ReturnBus, index: int):
        if builtin_instrument_kind(kind) is not None:
            self.set_status(f"{kind.value} is an instrument. Create/load it on a track instead of a return bus.")
            return
        bus.devices.insert(max(0, min(index, len(bus.devices))), DeviceModel(kind))
        self.set_status(f"Inserted {kind.value} on bus ‘{bus.name}’")
        self.engine.rebuild()
        self.notify_devices()

    def remove_device(self, owner, device: DeviceModel):
        if device in owner.devices:
            owner.devices.remove(device)
        for lane in list(getattr(owner, "automation_lanes", [])):
            if lane.node_id == device.node_id:
                owner.automation_lanes.remove(lane)
        self.set_status(f"Removed {device.kind.value}")
        if isinstance(owner, Track):
            self.engine.refresh_devices(owner)
        else:
            self.engine.rebuild()
        self.notify_devices()

    def move_device(self, owner, from_index: int, to_index: int):
        devs = owner.devices
        if not (0 <= from_index < len(devs)):
            return
        d = devs.pop(from_index)
        devs.insert(max(0, min(to_index, len(devs))), d)
        self.set_status(f"Reordered FX on {getattr(owner, 'name', '')}")
        if isinstance(owner, Track):
            self.engine.refresh_devices(owner)
        else:
            self.engine.rebuild()
        self.notify_devices()

    def make_fx_chain(self, track: Track, device_ids: set[uuid.UUID], name: str = "FX Chain"):
        sel = [d for d in track.devices if d.id in device_ids]
        if len(sel) < 2:
            return
        track.devices = [d for d in track.devices if d.id not in device_ids]
        rack = DeviceModel(DeviceKind.audioEffectRack, {"chain": float(len(sel)), "macro1": 0.5})
        track.devices.append(rack)
        track.devices.extend(sel)
        self.set_status(f"Created {name} from {len(sel)} FX on {track.name}")
        self.engine.refresh_devices(track)
        self.notify_devices()

    def select_mixer_device(self, track: Track, device: DeviceModel, additive: bool = False):
        if self.selected_mixer_device_track_id != track.id:
            self.selected_mixer_device_ids = set()
        self.selected_mixer_device_track_id = track.id
        if additive:
            if device.id in self.selected_mixer_device_ids:
                self.selected_mixer_device_ids.discard(device.id)
            else:
                self.selected_mixer_device_ids.add(device.id)
        else:
            self.selected_mixer_device_ids = {device.id}
        self.selection_changed.emit()

    def _owner_by(self, kind: str, oid: uuid.UUID):
        if kind == "track":
            return self.project.track(oid)
        if kind == "group":
            return self.project.group(oid)
        if kind == "bus":
            return self.project.return_bus(oid)
        return None

    @staticmethod
    def mixer_device_payload(owner, device: DeviceModel) -> str:
        kind = "track" if isinstance(owner, Track) else ("group" if isinstance(owner, TrackGroup) else "bus")
        return f"{MIXER_DEVICE_PREFIX}{kind}:{owner.id}:{device.id}"

    def handle_mixer_device_drop(self, text: str, owner, index: int) -> bool:
        text = text.strip()
        if text.startswith(MIXER_DEVICE_PREFIX):
            try:
                okind, oid, did = text[len(MIXER_DEVICE_PREFIX):].split(":")
                src = self._owner_by(okind, uuid.UUID(oid))
                dev = next(d for d in src.devices if str(d.id) == did)
            except Exception:
                return False
            si = src.devices.index(dev)
            src.devices.remove(dev)
            if src is owner and si < index:
                index -= 1
            owner.devices.insert(max(0, min(index, len(owner.devices))), dev)
            self.set_status(f"Moved {dev.kind.value}")
            self.engine.rebuild()
            self.notify_devices()
            return True
        if text.startswith(EFFECT_PREFIX):
            try:
                kind = DeviceKind(text[len(EFFECT_PREFIX):])
            except ValueError:
                return False
            self.insert_effect(kind, owner, index)
            return True
        if text.startswith(PLUGIN_PREFIX) and isinstance(owner, Track):
            plugin = self.plugin_by_id(text[len(PLUGIN_PREFIX):])
            if plugin:
                self.drop_plugin(plugin, owner)
                return True
        return False

    # ------------------------------------------------------------------ params

    def device_params(self, device: DeviceModel) -> list[ParamInfo]:
        return params_for_device(device.kind)

    def set_device_param(self, track: Track | None, device: DeviceModel, pid: str, value: float, owner=None):
        device.params[pid] = float(value)
        if track is not None:
            node = self.engine.live_node(track, device.node_id)
            if node is not None:
                node.set_param(pid, float(value))
        self.mark_dirty()
        self.devices_changed.emit()

    def set_device_bypassed(self, owner, device: DeviceModel, bypassed: bool):
        device.bypassed = bypassed
        self.notify_devices()

    def set_device_mono(self, owner, device: DeviceModel, mono: bool):
        device.mono = mono
        self.notify_devices()

    def apply_utility_preset(self, track: Track, device: DeviceModel, name: str):
        vals = dict(UTILITY_PRESETS["Center"]) if name == "Center" else UTILITY_PRESETS[name]
        for k, v in vals.items():
            self.set_device_param(track, device, k, float(v))

    def apply_fx_architect_preset(self, track: Track, device: DeviceModel, index: int):
        for k, v in FX_ARCHITECT_PRESET_VALUES[index].items():
            self.set_device_param(track, device, k, float(v))

    def assign_sidechain(self, track: Track, device: DeviceModel, source_track_id: uuid.UUID | None):
        device.sidechain_input_track_id = source_track_id
        device.sidechain_enabled = source_track_id is not None
        self.engine.refresh_devices(track)
        self.set_status("Sidechain cleared" if source_track_id is None else "Sidechain source assigned")
        self.notify_devices()

    # ------------------------------------------------------------------ plug-ins

    def plugin_by_id(self, pid: str) -> DiscoveredPlugin | None:
        return next((p for p in getattr(self, "discovered_plugins", []) if p.id == pid), None)

    def drop_plugin(self, plugin: DiscoveredPlugin, track: Track | None = None, open_editor: bool = True):
        if track is None:
            name = "Audio FX" if plugin.role is PluginRole.effect else plugin.name
            track = self.add_track(InstrumentKind.analog, name=name)
        if plugin.role in (PluginRole.instrument, PluginRole.unknown):
            old_target = track.plugin_target_id
            old_slots = list(track.external_plugin_slots)
            track.plugin_target_id = plugin.name
            if not any(s.plugin_id == plugin.id for s in track.external_plugin_slots):
                track.external_plugin_slots.insert(0, ExternalPluginSlot(plugin, hosted=True))
            if track.kind is InstrumentKind.audio:
                track.kind = InstrumentKind.analog

            def undo():
                track.plugin_target_id = old_target
                track.external_plugin_slots = list(old_slots)
            new_slots = list(track.external_plugin_slots)

            def redo():
                track.plugin_target_id = plugin.name
                track.external_plugin_slots = list(new_slots)
            self.register_undo(UndoableEdit(f"Load {plugin.name}", undo, redo))
            self.engine.rebuild()
            self.set_status(f"Loaded {plugin.name} on ‘{track.name}’")
        else:
            slot = ExternalPluginSlot(plugin, hosted=False)
            track.external_plugin_slots.append(slot)
            self.register_undo(UndoableEdit(f"Add {plugin.name}",
                                            lambda: track.external_plugin_slots.remove(slot)
                                            if slot in track.external_plugin_slots else None,
                                            lambda: track.external_plugin_slots.append(slot)))
            self.engine.refresh_devices(track)
            self.set_status(f"Added {plugin.name} to ‘{track.name}’")
        self.select_track(track)
        self.workspace = Workspace.arrangement
        self.notify_structure()
        self.notify_devices()
        if open_editor:
            slot = next((s for s in track.external_plugin_slots if s.plugin_id == plugin.id), None)
            if slot:
                self.request_open_plugin_editor.emit(track, slot)

    def drop_plugin_on_clip(self, plugin: DiscoveredPlugin, clip: AudioClip):
        if plugin.role is PluginRole.instrument:
            self.set_status(f"{plugin.name} is an instrument — drop it on a track instead.")
            return
        slot = ExternalPluginSlot(plugin, hosted=False)
        clip.external_plugin_slots.append(slot)
        self.register_undo(UndoableEdit(f"Add {plugin.name} to Clip",
                                        lambda: clip.external_plugin_slots.remove(slot),
                                        lambda: clip.external_plugin_slots.append(slot)))
        self.set_status(f"Added {plugin.name} to clip (note: clip-level plug-ins are listed; track inserts render)")
        self.notify_devices()

    def remove_plugin_slot(self, track: Track, slot: ExternalPluginSlot):
        if slot in track.external_plugin_slots:
            track.external_plugin_slots.remove(slot)
        if track.plugin_target_id in (slot.name, slot.plugin_id):
            track.plugin_target_id = None
        self.engine.rebuild()
        self.set_status(f"Removed {slot.name}")
        self.notify_devices()

    def use_plugin_slot(self, track: Track, slot: ExternalPluginSlot):
        track.plugin_target_id = slot.name
        if track.kind is InstrumentKind.audio or track.kind.is_step_editable:
            track.kind = InstrumentKind.analog
            track.use_step_sequencer = False
        self.engine.rebuild()
        self.request_open_plugin_editor.emit(track, slot)
        self.notify_devices()

    def live_plugin_for_slot(self, track: Track, slot: ExternalPluginSlot):
        """The live engine instance (instrument or effect) backing `slot`, if any."""
        st = self.engine.states.get(track.id)
        if st is None:
            return None
        if slot.role is PluginRole.instrument or track.plugin_target_id in (slot.name, slot.plugin_id):
            inst = st.instrument
            if hasattr(inst, "get_state") or hasattr(inst, "plugin"):
                return inst
        for s, fx in zip(st.external_slots, st.external_effects):
            if s is slot:
                return fx
        return None

    # ------------------------------------------------------------------ automation

    def automatable_nodes(self, track: Track) -> list[tuple[str, str, list[ParamInfo]]]:
        """[(node_id, title, params)] for the Add Lane menu (instrument, devices, plug-ins)."""
        out = []
        inst = self.engine.live_instrument(track)
        if track.kind is not InstrumentKind.audio and inst is not None and inst.automatable_params:
            out.append(("instrument", track.kind.value, list(inst.automatable_params)))
        on = P(DEVICE_ON_PARAM, "Device On", 0, 1)
        for d in track.devices:
            if d.kind.is_builtin_track_instrument:
                continue
            out.append((d.node_id, d.kind.value, [on] + list(params_for_device(d.kind))))
        st = self.engine.states.get(track.id)
        if st:
            for slot, fx in zip(st.external_slots, st.external_effects):
                out.append((slot.node_id, slot.name, [on] + list(fx.automatable_params)))
        return out

    def lane_title(self, track: Track, lane) -> tuple[str, ParamInfo | None]:
        for node_id, title, params in self.automatable_nodes(track):
            if node_id == lane.node_id:
                info = next((p for p in params if p.id == lane.param_id), None)
                return f"{title} · {info.name if info else lane.param_id}", info
        return f"{lane.node_id[:8]} · {lane.param_id}", None

    def add_automation_lane(self, track: Track, node_id: str, param: ParamInfo):
        lane = track.lane(node_id, param.id)
        if not lane.points:
            node = self.engine.live_node(track, node_id)
            cur = node.get_param(param.id) if node is not None and param.id != DEVICE_ON_PARAM else 1.0
            lane.add_point(0.0, float(cur))
        self.set_status(f"Added automation lane {param.name}")
        self.notify_content()
        return lane

    def remove_automation_lane(self, owner, lane):
        if lane in owner.automation_lanes:
            owner.automation_lanes.remove(lane)
        self.notify_content()

    def set_lane_enabled(self, lane, on: bool):
        lane.enabled = on
        self.notify_content()

    def clear_lane(self, lane):
        lane.points = []
        self.notify_content()

    def add_automation_point(self, lane, beat: float, value: float) -> AutomationPoint:
        p = lane.add_point(max(0.0, beat), value)
        self.notify_content()
        return p

    def move_automation_point(self, lane, point: AutomationPoint, beat: float, value: float, sort: bool = False):
        point.beat = max(0.0, beat)
        point.value = value
        if sort:
            lane.sort()
        self.notify_content()

    def delete_automation_point(self, lane, point: AutomationPoint):
        if point in lane.points:
            lane.points.remove(point)
        self.notify_content()

    # Tempo automation
    def set_tempo_automation(self, on: bool):
        self.project.tempo_automation_enabled = on
        self.rebuild_tempo_map()
        self.notify_content()
        self.transport_changed.emit()

    def seed_tempo_points(self):
        if not self.project.tempo_points:
            self.project.tempo_points = [TempoPoint(0.0, self.project.tempo),
                                         TempoPoint(self.project.length_beats, self.project.tempo)]
        self.rebuild_tempo_map()
        self.notify_content()

    def add_tempo_point(self, beat: float, bpm: float) -> TempoPoint:
        tp = TempoPoint(max(0.0, min(self.project.length_beats, beat)), max(20.0, min(300.0, bpm)))
        self.project.tempo_points.append(tp)
        self.project.tempo_points.sort(key=lambda p: p.beat)
        self.project.tempo_automation_enabled = True
        self.rebuild_tempo_map()
        self.notify_content()
        self.transport_changed.emit()
        return tp

    def move_tempo_point(self, tp: TempoPoint, beat: float, bpm: float, sort: bool = False):
        tp.beat = max(0.0, min(self.project.length_beats, beat))
        tp.bpm = max(20.0, min(300.0, bpm))
        if sort:
            self.project.tempo_points.sort(key=lambda p: p.beat)
        self.rebuild_tempo_map()
        self.notify_content()

    def delete_tempo_point(self, tp: TempoPoint):
        if tp in self.project.tempo_points:
            self.project.tempo_points.remove(tp)
        self.rebuild_tempo_map()
        self.notify_content()

    def clear_tempo_points(self):
        self.project.tempo_points = []
        self.rebuild_tempo_map()
        self.notify_content()
