"""Tests for lemmingsstudio.integrations.daw_import (DAWImport.swift port)."""
from __future__ import annotations

import gzip
import os
from pathlib import Path

from lemmingsstudio.integrations import daw_import as di

ALS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Ableton MajorVersion="5" Creator="Ableton Live 12.0">
  <LiveSet>
    <Tracks>
      <MidiTrack Id="1">
        <DeviceChain>
          <FilterCutoff>
            <KeyMidi><ControllerNumber Value="74"/></KeyMidi>
          </FilterCutoff>
          <FilterResonance>
            <MidiCCOnOff><Cc Value="71"/></MidiCCOnOff>
          </FilterResonance>
          <Volume>
            <MidiControllerRange Value="7"/>
          </Volume>
          <Other>
            <MidiMapping Value="20"/>
            <MidiDuplicate Value="74"/>
            <MidiBad Value="200"/>
            <MidiNeg Value="-1"><ControllerNumber Value="5"/></MidiNeg>
            <MidiText Value="abc"><Cc Value="9"/></MidiText>
          </Other>
        </DeviceChain>
      </MidiTrack>
    </Tracks>
  </LiveSet>
</Ableton>
"""


def _m(cc, param):
    return {"controlKind": "cc", "cc": cc, "channel": 0, "trackName": None,
            "nodeID": "instrument", "paramID": param, "source": "Ableton"}


def test_parse_mappings_heuristics():
    # Note: the <MidiTrack Id="1"> has no Value; <KeyMidi> finds ControllerNumber;
    # <Tracks>/<DeviceChain> never match the name filter. As with Swift's XPath,
    # <ControllerNumber> elements match on their own ("Controller" in the name), so
    # MidiNeg's Value="-1" is rejected but its child ControllerNumber 5 is kept.
    maps = di.parse_mappings(ALS_XML)
    assert maps == [_m(74, "cutoff"), _m(71, "resonance"), _m(7, "gain"), _m(20, "cutoff"),
                    _m(5, "cutoff"), _m(9, "cutoff")]


def test_parse_invalid_xml():
    assert di.parse_mappings("<not closed") == []
    assert di.parse_mappings("") == []


def _write_als(path: Path, xml: str, mtime: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wb") as fh:
        fh.write(xml.encode("utf-8"))
    os.utime(path, (mtime, mtime))
    return path


def test_import_latest_set(tmp_path: Path):
    root = tmp_path / "Ableton"
    _write_als(root / "Old Project" / "old.als", "<Ableton><MidiX Value='1'/></Ableton>", 1000)
    _write_als(root / "User Library" / "new.als", ALS_XML, 2000)
    (root / "notes.txt").write_text("x")
    (root / "upper.ALS").write_bytes(b"")  # extension check is case-sensitive like Swift
    sets = di.discover_recent_sets(roots=[root, root / "User Library"])
    assert [p.name for p in sets] == ["new.als", "old.als"]
    res = di.import_all(roots=[root])
    assert len(res.mappings) == 6
    assert res.notes == ["Ableton: parsed 6 MIDI mapping(s) from new.als. Targets are approximate — confirm before relying on them."]


def test_import_errors(tmp_path: Path):
    res = di.import_all(roots=[tmp_path / "missing"])
    assert res.mappings == [] and res.notes[0].startswith("Ableton: no .als sets found")
    bad = tmp_path / "A" / "broken.als"
    bad.parent.mkdir()
    bad.write_bytes(b"not gzip")
    res = di.import_ableton_mappings(roots=[tmp_path / "A"])
    assert res.notes == ["Ableton: found broken.als but couldn't decompress it."]
    assert di.gunzip(bad) is None


def test_limit_and_search_roots(tmp_path: Path):
    for i in range(7):
        _write_als(tmp_path / f"s{i}.als", "<a/>", 1000 + i)
    sets = di.discover_recent_sets(limit=5, roots=[tmp_path])
    assert [p.name for p in sets] == ["s6.als", "s5.als", "s4.als", "s3.als", "s2.als"]
    roots = di.ableton_search_roots({"APPDATA": str(tmp_path / "Roaming")})
    assert roots[-1] == tmp_path / "Roaming" / "Ableton"
    assert len(roots) == 4 and all(r.name in ("Ableton", "User Library") for r in roots)
