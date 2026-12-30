"""Tests for lemmingsstudio.integrations.controller_presets (MIDIControllerPresets.swift port)."""
from __future__ import annotations

import pytest

from lemmingsstudio.core.model import DrumVoiceID
from lemmingsstudio.integrations import controller_presets as cp


def test_library_order_and_ids():
    assert [p.id for p in cp.PRESETS] == ["akai-mpk-mini", "akai-mpk-mini-iv", "presonus-atom", "novation-launchkey"]


def test_lookup():
    mpk = cp.preset_by_id("akai-mpk-mini")
    assert mpk is not None and mpk.name == "MPK Mini" and mpk.maker == "Akai"
    assert mpk.cc_map[74] == "cutoff" and mpk.cc_map[75] == "resonance" and mpk.cc_map[77] == "macro8"
    assert mpk.pad_notes[36] is DrumVoiceID.kick and mpk.pad_notes[51] is DrumVoiceID.ride
    assert cp.preset_by_id("nope") is None
    assert cp.find_preset("atom").id == "presonus-atom"
    assert cp.find_preset("Novation Launchkey").id == "novation-launchkey"
    assert cp.find_preset("AKAI-MPK-MINI-IV").name == "MPK Mini IV"
    assert cp.find_preset("zzz") is None


def test_device_match_prefers_longest():
    assert cp.preset_for_device("MPK mini IV MIDI 1").id == "akai-mpk-mini-iv"
    assert cp.preset_for_device("MPK Mini 3").id == "akai-mpk-mini"
    assert cp.preset_for_device("Launchkey MK3 49").id == "novation-launchkey"
    assert cp.preset_for_device("Keystation") is None


def test_preset_data_immutable_and_hashable():
    atom = cp.preset_by_id("presonus-atom")
    assert dict(atom.cc_map) == {14: "macro1", 15: "macro2", 16: "macro3", 17: "macro4"}
    assert atom.pad_notes[37] is DrumVoiceID.rim
    with pytest.raises(TypeError):
        atom.cc_map[1] = "x"  # type: ignore[index]
    assert len({p for p in cp.PRESETS}) == 4
    lk = cp.preset_by_id("novation-launchkey")
    assert [lk.cc_map[cc] for cc in range(21, 29)] == [f"macro{i}" for i in range(1, 9)]
