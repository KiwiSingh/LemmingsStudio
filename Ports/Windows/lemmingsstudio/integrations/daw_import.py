"""Best-effort import of MIDI controller mappings from Ableton Live sets.

Port of ``Sources/LemmingsStudio/Integration/DAWImport.swift``.

Ableton ``.als`` sets are gzipped XML; the newest set found under the search
roots is decompressed and scanned with the same heuristic as Swift
(``AbletonImporter.parseMappings``). Mappings are plain dicts shaped like the
Swift ``MIDIMapping`` initialiser output::

    {"controlKind": "cc", "cc": n, "channel": 0, "trackName": None,
     "nodeID": "instrument", "paramID": "cutoff"|"resonance"|"gain", "source": "Ableton"}

Differences from Swift:

* Logic Pro import is dropped: Logic does not exist on Windows.
* ``gzip`` module instead of shelling out to ``/usr/bin/gzip``.
* ``xml.etree.ElementTree`` replaces ``XMLDocument``/XPath; the XPath
  ``//*[contains(name(),'Midi') or contains(name(),'Controller')]`` is
  reproduced as a document-order walk over all elements.
* Windows search roots (Documents\\Ableton, Music\\Ableton, %APPDATA%\\Ableton,
  plus the Swift User Library root); duplicate files reached from nested roots
  are de-duplicated. The "not found" note names the Windows folders.
"""
from __future__ import annotations

import gzip
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from lemmingsstudio.core import paths

__all__ = [
    "DAWImportResult",
    "ableton_search_roots",
    "discover_recent_sets",
    "gunzip",
    "parse_mappings",
    "import_ableton_mappings",
    "import_all",
]

MIDIMappingDict = dict[str, Any]


@dataclass
class DAWImportResult:
    """Swift ``DAWImportResult``."""

    mappings: list[MIDIMappingDict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def ableton_search_roots(env: Optional[dict[str, str]] = None) -> list[Path]:
    """Likely locations for Live sets / User Library on Windows."""
    e = os.environ if env is None else env
    documents = paths.DOCUMENTS.parent
    music = paths.MUSIC_ROOT.parent
    roots = [music / "Ableton", documents / "Ableton", music / "Ableton" / "User Library"]
    if e.get("APPDATA"):
        roots.append(Path(e["APPDATA"]) / "Ableton")
    return roots


def discover_recent_sets(limit: int = 5, roots: Optional[Sequence[Path]] = None) -> list[Path]:
    """Newest ``.als`` files (by mtime) below ``roots``, newest first."""
    found: dict[str, tuple[Path, float]] = {}
    for root in (ableton_search_roots() if roots is None else roots):
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root, onerror=lambda _e: None):
            for name in files:
                if os.path.splitext(name)[1] != ".als":
                    continue
                p = Path(dirpath) / name
                key = os.path.normcase(os.path.abspath(p))
                if key in found:
                    continue
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    mtime = float("-inf")
                found[key] = (p, mtime)
    ordered = sorted(found.values(), key=lambda t: t[1], reverse=True)
    return [p for p, _ in ordered[:limit]]


def gunzip(path: Path) -> Optional[str]:
    """Decompress a gzipped file to UTF-8 text; ``None`` on any failure."""
    try:
        with gzip.open(path, "rb") as fh:
            data = fh.read()
        return data.decode("utf-8")
    except (OSError, EOFError, UnicodeDecodeError, gzip.BadGzipFile):
        return None


_INT_RE = re.compile(r"[+-]?[0-9]+")


def _int_value(el: Optional[ET.Element], attr: str) -> Optional[int]:
    """Swift ``Int(attribute)``: strict optional-sign + ASCII digits."""
    if el is None:
        return None
    s = el.get(attr)
    if s is None or not _INT_RE.fullmatch(s):
        return None
    return int(s)


def _nearest_target_name(el: ET.Element, parents: dict[ET.Element, ET.Element]) -> Optional[str]:
    cur: Optional[ET.Element] = el
    for _ in range(5):
        if cur is None:
            break
        name = cur.tag.lower() if isinstance(cur.tag, str) else ""
        if "cutoff" in name:
            return "cutoff"
        if "reson" in name:
            return "resonance"
        if "volume" in name or "gain" in name:
            return "gain"
        cur = parents.get(cur)
    return None


def parse_mappings(xml: str) -> list[MIDIMappingDict]:
    """Swift ``AbletonImporter.parseMappings(xml:)`` heuristic scan."""
    try:
        root = ET.fromstring(xml)
    except (ET.ParseError, ValueError):
        return []
    parents = {child: parent for parent in root.iter() for child in parent}
    maps: list[MIDIMappingDict] = []
    seen: set[int] = set()
    for el in root.iter():
        tag = el.tag if isinstance(el.tag, str) else ""
        if "Midi" not in tag and "Controller" not in tag:
            continue
        cc = _int_value(el, "Value")
        if cc is None:
            cc = _int_value(el.find("ControllerNumber"), "Value")
        if cc is None:
            cc = _int_value(el.find("Cc"), "Value")
        if cc is None or cc < 0 or cc > 127 or cc in seen:
            continue
        seen.add(cc)
        target = _nearest_target_name(el, parents)
        maps.append({
            "controlKind": "cc",
            "cc": cc,
            "channel": 0,
            "trackName": None,
            "nodeID": "instrument",
            "paramID": target or "cutoff",
            "source": "Ableton",
        })
    return maps


def import_ableton_mappings(roots: Optional[Sequence[Path]] = None) -> DAWImportResult:
    """Swift ``AbletonImporter.importMappings()``."""
    out = DAWImportResult()
    sets = discover_recent_sets(roots=roots)
    if not sets:
        out.notes.append("Ableton: no .als sets found in Documents\\Ableton or Music\\Ableton.")
        return out
    latest = sets[0]
    xml = gunzip(latest)
    if xml is None:
        out.notes.append(f"Ableton: found {latest.name} but couldn't decompress it.")
        return out
    out.mappings = parse_mappings(xml)
    out.notes.append(
        f"Ableton: parsed {len(out.mappings)} MIDI mapping(s) from {latest.name}. "
        "Targets are approximate — confirm before relying on them."
    )
    return out


def import_all(roots: Optional[Sequence[Path]] = None) -> DAWImportResult:
    """Swift ``DAWConfigImporter.importAll()`` minus Logic."""
    result = DAWImportResult()
    ab = import_ableton_mappings(roots)
    result.mappings += ab.mappings
    result.notes += ab.notes
    if not result.mappings and not result.notes:
        result.notes.append("No Ableton configuration found to import.")
    return result
