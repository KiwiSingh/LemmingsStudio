"""Mapping store semantics, learn flow strings, persistence, apply helpers."""
import uuid

from lemmingsstudio.core.automation import P
from lemmingsstudio.core.settings import Settings
from lemmingsstudio.midi.mapping import (MIDIControlDescriptor, MIDIControlKind, MIDILearnSession, MIDIMapping,
                                         MIDIMappingStore, apply_cc, apply_pitch_bend)


def m_cc(cc, ch=0, track=None, param="cutoff"):
    return MIDIMapping.for_cc(cc, ch, track, node_id="instrument", param_id=param, source="learn")


def test_add_replaces_same_kind_cc_channel_track():
    s = MIDIMappingStore()
    s.add(m_cc(74, 1, "Bass", "cutoff"))
    s.add(m_cc(74, 1, "Bass", "resonance"))
    s.add(m_cc(74, 2, "Bass", "gain"))
    s.add(m_cc(74, 1, "Lead", "gain"))
    params = [(m.channel, m.track_name, m.param_id) for m in s.mappings]
    assert params == [(1, "Bass", "resonance"), (2, "Bass", "gain"), (1, "Lead", "gain")]


def test_omni_and_one_based_channels():
    s = MIDIMappingStore([m_cc(1, 0, param="omni"), m_cc(1, 1, param="ch1"), m_cc(1, 10, param="ch10")])
    # Incoming channels are zero-based on the wire.
    assert {m.param_id for m in s.matches(1, 0)} == {"omni", "ch1"}
    assert {m.param_id for m in s.matches(1, 9)} == {"omni", "ch10"}
    assert {m.param_id for m in s.matches(1, 4)} == {"omni"}
    assert s.matches(2, 0) == []


def test_pitch_bend_matches():
    s = MIDIMappingStore([MIDIMapping.for_pitch_bend(3, node_id="n", param_id="p", source="learn")])
    assert len(s.matches_pitch_bend(2)) == 1
    assert s.matches_pitch_bend(0) == []
    assert s.matches(-1, 2) == []


def test_learn_flow_strings_and_channel_fix():
    store = MIDIMappingStore()
    lrn = MIDILearnSession(store)
    assert lrn.status == "MIDI learn idle"
    assert lrn.complete(MIDIControlDescriptor(MIDIControlKind.cc, 7, 0)) is None
    tid = uuid.uuid4()
    assert lrn.begin(tid, "Bass", "instrument", "cutoff", "Cutoff") == \
        "Move a MIDI knob/slider or pitch-bend wheel for ‘Cutoff’"
    status = lrn.complete(MIDIControlDescriptor(MIDIControlKind.cc, 74, 0))
    assert status == "Mapped CC 74 ch 1 → Bass · Cutoff"
    assert not lrn.active
    m = store.mappings[0]
    assert m.channel == 1 and m.cc == 74 and m.track_name == "Bass" and m.source == "learn"
    # ch1-learned mapping must NOT fire on ch2 (the macOS omni quirk)
    assert store.matches(74, 1) == []
    assert len(store.matches(74, 0)) == 1
    lrn.begin(tid, "Bass", "instrument", "gain", "Gain")
    assert lrn.complete(MIDIControlDescriptor(MIDIControlKind.pitchBend, None, 15)) == \
        "Mapped Pitch Bend ch 16 → Bass · Gain"
    assert store.mappings[-1].channel == 16 and store.mappings[-1].cc == -1
    lrn.begin(tid, "Bass", "instrument", "gain", "Gain")
    assert lrn.cancel() == "MIDI learn cancelled" and not lrn.active


def test_persistence_round_trip(tmp_path):
    st = Settings(tmp_path / "s.json")
    store = MIDIMappingStore([m_cc(74, 1, "Bass"), MIDIMapping.for_pitch_bend(0, None, node_id="x", param_id="y",
                                                                                  source="Ableton")])
    store.save(st)
    st2 = Settings(tmp_path / "s.json")
    loaded = MIDIMappingStore.load(st2)
    assert [m.to_json() for m in loaded.mappings] == [m.to_json() for m in store.mappings]


def test_legacy_zero_based_import():
    docs = [{"controlKind": "cc", "cc": 10, "channel": 2, "nodeID": "n", "paramID": "p"},
            {"controlKind": "cc", "cc": 11, "channel": 0, "nodeID": "n", "paramID": "p"},
            {"bogus": True}]
    s = MIDIMappingStore.from_json(docs)
    assert [(m.cc, m.channel) for m in s.mappings] == [(10, 3), (11, 0)]


class Node:
    def __init__(self):
        self.vals = {}

    @property
    def automatable_params(self):
        return [P("cutoff", "Cutoff", 20, 20000, "Hz", True), P("gain", "Gain", 0, 2)]

    def set_param(self, pid, v):
        self.vals[pid] = v


def test_apply_helpers():
    node = Node()
    s = MIDIMappingStore([m_cc(74, 0, param="gain"), MIDIMapping.for_pitch_bend(0, node_id="i", param_id="gain",
                                                                               source="learn")])
    res = apply_cc(s, 74, 0.5, 3, lambda m: node)
    assert res[0][2] == 1.0 and node.vals["gain"] == 1.0
    apply_pitch_bend(s, -1.0, 0, lambda m: node)
    assert node.vals["gain"] == 0.0
    assert apply_cc(s, 74, 2.0, 0, lambda m: None) == []
    apply_cc(s, 74, 7.0, 0, lambda m: node)
    assert node.vals["gain"] == 2.0  # clamped to 1.0 normalized
