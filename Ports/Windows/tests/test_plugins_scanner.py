"""Scanner on a fake VST3/CLAP tree, classification, cache, subprocess probe."""
import os
import sys

import pytest

from lemmingsstudio.core.model import PluginFormat, PluginRole
from lemmingsstudio.core.settings import Settings
from lemmingsstudio.plugins import scanner as sc


def make_tree(root):
    vst3 = root / "VST3"
    (vst3 / "Xfer Records").mkdir(parents=True)
    (vst3 / "Xfer Records" / "Serum2.vst3").write_bytes(b"x")          # single-file vst3 in vendor folder
    bundle = vst3 / "FabFilter Pro-Q 3.vst3"                           # bundle directory at root
    (bundle / "Contents" / "x86_64-win").mkdir(parents=True)
    (bundle / "Contents" / "x86_64-win" / "FabFilter Pro-Q 3.vst3").write_bytes(b"x")  # must NOT be listed
    (vst3 / "Valhalla").mkdir()
    (vst3 / "Valhalla" / "ValhallaSupermassive.vst3").write_bytes(b"x")
    (vst3 / "Odd").mkdir()
    (vst3 / "Odd" / "Mystery Box.vst3").write_bytes(b"x")
    (vst3 / ".hidden").mkdir()
    (vst3 / ".hidden" / "Ghost.vst3").write_bytes(b"x")
    (vst3 / "readme.txt").write_text("nope")
    clap = root / "CLAP"
    (clap / "u-he").mkdir(parents=True)
    (clap / "u-he" / "Diva.clap").write_bytes(b"x")
    return vst3, clap


def test_classification_rules():
    assert sc.classify_plugin_role("Serum") is PluginRole.instrument
    # path is part of the haystack, exactly like macOS: "FabFilter" contains "filter"
    assert sc.classify_plugin_role("Pro-Q 3", r"C:\VST3\FabFilter Pro-Q 3.vst3") is PluginRole.effect
    assert sc.classify_plugin_role("Pro-Q 3") is PluginRole.unknown
    assert sc.classify_plugin_role("OTT Compressor") is PluginRole.effect
    assert sc.classify_plugin_role("Bass Reverb") is PluginRole.instrument  # instrument hints win
    assert sc.classify_plugin_role("Nothing") is PluginRole.unknown
    assert sc.is_known_synth("Serum2") and sc.is_known_synth("Vital Audio Vital")
    assert not sc.is_known_synth("Pro-Q")


def test_manufacturer_rule(tmp_path):
    root = str(tmp_path)
    assert sc.guess_manufacturer(os.path.join(root, "Xfer", "Serum.vst3"), root) == "Xfer"
    assert sc.guess_manufacturer(os.path.join(root, "Serum.vst3"), root) == "VST3"


def test_scan_tree(tmp_path):
    vst3, clap = make_tree(tmp_path)
    plugins = sc.scan_plugins(roots_override=[str(vst3), str(clap), str(vst3).upper() if sys.platform == "win32"
                                              else str(vst3)])
    names = [p.name for p in plugins]
    assert "Ghost" not in names
    assert names.count("FabFilter Pro-Q 3") == 1
    by = {p.name: p for p in plugins}
    assert by["Serum2"].manufacturer == "Xfer Records" and by["Serum2"].role is PluginRole.instrument
    assert by["Serum2"].is_known_synth
    assert by["Serum2"].id == "VST3.file." + os.path.abspath(str(vst3 / "Xfer Records" / "Serum2.vst3"))
    assert by["FabFilter Pro-Q 3"].manufacturer == "VST3"
    # macOS substring quirk preserved: "Supermassive" contains the "massive" synth hint
    assert by["ValhallaSupermassive"].role is PluginRole.instrument
    assert by["Mystery Box"].role is PluginRole.unknown and by["Mystery Box"].manufacturer == "Odd"
    assert by["Diva"].format is PluginFormat.clap and by["Diva"].role is PluginRole.instrument
    assert by["Diva"].id.startswith("CLAP.file.") and not sc.hostable(by["Diva"]) and sc.hostable(by["Serum2"])
    # sort: role raw value, then format raw value, then name
    keys = [(p.role.value, p.format.value, p.name.casefold()) for p in plugins]
    assert keys == sorted(keys)


def test_roots_from_env_and_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "PF"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "PF86"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("LEMMINGS_VST3_PATHS", os.pathsep.join([str(tmp_path / "A"), str(tmp_path / "B")]))
    roots = sc.vst3_roots([str(tmp_path / "C"), str(tmp_path / "A")])
    assert roots[:4] == [os.path.join(str(tmp_path / "PF"), "Common Files", "VST3"),
                         os.path.join(str(tmp_path / "PF86"), "Common Files", "VST3"),
                         os.path.join(str(tmp_path / "Roaming"), "VST3"),
                         os.path.join(str(tmp_path / "Local"), "Programs", "Common", "VST3")]
    assert roots[4:] == [str(tmp_path / "A"), str(tmp_path / "B"), str(tmp_path / "C")]
    assert sc.parse_folder_text('  "D:\\Plugins"\n# c\n\nE:\\More;F:\\X') == ["D:\\Plugins", "E:\\More", "F:\\X"]


def test_scan_and_cache_settings(tmp_path, monkeypatch):
    vst3, _ = make_tree(tmp_path)
    for var in ("ProgramFiles", "ProgramFiles(x86)", "APPDATA", "LOCALAPPDATA", "LEMMINGS_VST3_PATHS", "CLAP_PATH"):
        monkeypatch.delenv(var, raising=False)
    st = Settings(tmp_path / "s.json")
    st.set("pluginScanFoldersText", str(vst3))
    found = sc.scan_and_cache(st)
    assert len(found) == 4
    st2 = Settings(tmp_path / "s.json")
    cached = sc.load_cached(st2)
    assert [p.id for p in cached] == [p.id for p in found]
    assert cached[0].format is PluginFormat.vst3


def test_probe_command_frozen(monkeypatch):
    assert sc.probe_command("X.vst3")[1:3] == ["-m", "lemmingsstudio.plugins.scanner"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert sc.probe_command("X.vst3") == [sys.executable, sc.PROBE_FLAG, "X.vst3"]


def test_probe_subprocess_reports_failure_without_crashing(tmp_path):
    fake = tmp_path / "Broken.vst3"
    fake.write_bytes(b"not a plugin")
    res = sc.probe_plugin(str(fake), timeout=60)
    assert res.ok is False and res.error


def test_probe_uses_cache(tmp_path, monkeypatch):
    vst3, _ = make_tree(tmp_path)
    calls = []

    def fake_probe(path, timeout=20.0):
        calls.append(path)
        return sc.ProbeResult(True, ["X"], name="Pro-Q 3", manufacturer="FabFilter", is_effect=True)

    monkeypatch.setattr(sc, "probe_plugin", fake_probe)
    cache = {}
    first = sc.scan_plugins(roots_override=[str(vst3)], include_clap=False, probe=True, probe_cache=cache)
    n = len(calls)
    assert n == 4 and all(p.manufacturer == "FabFilter" and p.role is PluginRole.effect for p in first)
    sc.scan_plugins(roots_override=[str(vst3)], include_clap=False, probe=True, probe_cache=cache)
    assert len(calls) == n  # cached by path+mtime
