"""Tests for lemmingsstudio.integrations.carla_osc (CarlaBridgeSupport.swift port)."""
from __future__ import annotations

import json
import socket
import struct
import zlib
from pathlib import Path

import pytest

from lemmingsstudio.integrations import carla_osc as c


def test_osc_string_padding():
    assert c.osc_string("") == b"\x00\x00\x00\x00"
    assert c.osc_string("abc") == b"abc\x00"
    assert c.osc_string("abcd") == b"abcd\x00\x00\x00\x00"
    assert c.osc_string(",iif") == b",iif\x00\x00\x00\x00"


def test_set_parameter_value_byte_exact():
    msg = c.set_parameter_value_message(0, 5, 0.5)
    expected = (
        b"/set_parameter_value\x00\x00\x00\x00"  # 20 chars + NUL -> 24
        b",iif\x00\x00\x00\x00"
        b"\x00\x00\x00\x00"
        b"\x00\x00\x00\x05"
        b"\x3f\x00\x00\x00"
    )
    assert msg == expected
    assert len(msg) % 4 == 0
    assert c.osc_message("/x", [-1], [1.0]) == b"/x\x00\x00,if\x00\xff\xff\xff\xff\x3f\x80\x00\x00"


def test_udp_send_roundtrip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx:
        rx.bind(("127.0.0.1", 0))
        rx.settimeout(2)
        port = rx.getsockname()[1]
        assert c.send_osc_parameter_value(port, 0, 7, 0.25)
        data, _ = rx.recvfrom(1024)
    assert data == c.set_parameter_value_message(0, 7, 0.25)
    assert struct.unpack(">f", data[-4:])[0] == 0.25


@pytest.mark.parametrize("key,idx", [
    ("macro_1", 0), ("Macro 8", 7), ("m3", 2), ("macro_0", 0), ("macro_99", 63),
    ("param_5", 5), ("p12", 12), ("parameter 7", 7), ("parameter_9", 9), ("index_4", 4), ("index 3", 3),
    ("42", 42), (" 5000 ", 2047), ("-3", 0), ("PARAM_ 6", 6), ("+4", 4),
    ("cutoff", None), ("macro_x", None), ("", None), ("1.5", None), ("mix", None),
])
def test_parameter_index(key, idx):
    assert c.parameter_index(key) == idx


def test_agentic_parameters():
    params = c.agentic_parameters("Serum")
    assert len(params) == 72
    assert params[0] == c.AgenticParam("macro_1", "Macro 1", 0, 1)
    assert params[8].id == "param_0" and params[8].name == "Carla Param 0"
    assert params[-1].id == "param_63"


def test_port_hashing_stable_and_in_range():
    p1 = c.agent_bridge_port("Serum", r"C:\VST3\Serum.vst3")
    assert p1 == c.agent_bridge_port("Serum", r"C:\VST3\Serum.vst3")
    assert p1 == 19000 + zlib.crc32("Serum|C:\\VST3\\Serum.vst3".encode()) % 12000
    assert 19000 <= p1 < 31000
    assert c.agent_bridge_port(None, None) == 19000 + zlib.crc32(b"plugin|path") % 12000
    assert p1 != c.agent_bridge_port("Vital", r"C:\VST3\Vital.vst3")


def test_port_store_override_and_persist():
    store: dict = {}
    p = c.agent_bridge_port("Serum", "/x", store)
    key = "CarlaAgentBridgePort." + c.agent_key("Serum", "/x")
    assert store[key] == p
    store[key] = 35000
    assert c.agent_bridge_port("Serum", "/x", store) == 35000
    store[key] = 5
    assert c.agent_bridge_port("Serum", "/x", store) == p
    assert c.agent_key("A b", None) == "A%20b%7Cno%2Dpath"


def test_apply_agentic_parameters(tmp_path: Path):
    sent = []
    msg = c.apply_agentic_parameters(
        "Ser/um", "/p", "VST3",
        {"macro_2": 1.5, "param_3": -1, "cutoff": 0.3, "b": 1, "c": 1, "d": 1, "e": 1, "f": 1, "g": 1},
        handoff_root=tmp_path, sender=lambda *a: sent.append(a),
    )
    port = c.agent_bridge_port("Ser/um", "/p")
    assert sent == [(port, 0, 1, 1.0), (port, 0, 3, 0.0)]
    handoff = tmp_path / "AgentHandoffs" / "Ser-um-latest.json"
    assert msg == (
        f"Sent 2 Carla OSC parameter update(s) to Ser/um on UDP port {port}. "
        "Skipped unnamed controls: b, c, cutoff, d, e, f…. "
        f"Handoff: {handoff}"
    )
    text = handoff.read_text()
    assert '"carlaPluginIndex" : 0' in text
    obj = json.loads(text)
    assert obj["format"] == "VST3" and obj["oscUDPPort"] == port
    assert obj["skippedUnnamedControls"] == ["b", "c", "cutoff", "d", "e", "f", "g"]
    assert list(obj) == sorted(obj)


def test_labels_and_types(tmp_path: Path):
    assert c.safe_bridge_label("Serum 2 / FX!", None) == "Serum 2 _ FX_"
    assert c.safe_bridge_label("  ", r"C:\VST3\Vital.vst3") == "Vital"
    assert c.safe_bridge_label(None, None) == "Lemmings Plugin"
    assert c.carla_bridge_log_path("My Synth", None, tmp_path) == tmp_path / "Logs" / "CarlaBridge-My_Synth.log"
    assert c.carla_single_type("VST3") == "vst3"
    assert c.carla_single_type("VST") == "vst"
    assert c.carla_single_type("Audio Unit") == "au"
    assert c.carla_single_type("CLAP") == "clap"
    with pytest.raises(ValueError):
        c.carla_single_type("Built-in")


def _touch(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"MZ")
    return p


@pytest.fixture
def fake_env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(c, "support_root", lambda: tmp_path / "support")
    return {
        "ProgramFiles": str(tmp_path / "PF"),
        "ProgramFiles(x86)": str(tmp_path / "PF86"),
        "LOCALAPPDATA": str(tmp_path / "Local"),
    }


def test_discovery_none(fake_env):
    assert c.locate_host(fake_env) is None
    assert c.status_line(fake_env).startswith("Carla bridge not installed.")
    msg, proc = c.launch_bridge("X", "/nope", "VST3", env=fake_env)
    assert proc is None and msg.startswith("Carla bridge not installed.")


def test_discovery_main_carla_only(fake_env, tmp_path):
    exe = _touch(tmp_path / "PF86" / "Carla" / "Carla.exe")
    assert c.locate_host(fake_env) == c.CarlaHost("carla", exe)
    assert c.status_line(fake_env) == f"System Carla detected, but single-plug-in auto-load helper carla-single was not found: {exe}"
    msg, proc = c.launch_bridge("Serum", "/p/Serum.vst3", "VST3", env=fake_env)
    assert proc is None and msg.startswith("Could not auto-load Serum in Carla: carla-single was not found.")


def test_discovery_single_sibling_and_priority(fake_env, tmp_path):
    _touch(tmp_path / "PF" / "Carla" / "Carla.exe")
    single = _touch(tmp_path / "Local" / "Programs" / "Carla" / "carla-single.exe")
    assert c.locate_host(fake_env) == c.CarlaHost("single", single)
    override = _touch(tmp_path / "elsewhere" / "carla-single.exe")
    env = dict(fake_env, CARLA_SINGLE_BIN=str(override))
    assert c.located_carla_single(env) == override
    custom = _touch(tmp_path / "Element" / "Element.exe")
    env["LEMMINGS_VST3_HOST"] = str(custom)
    assert c.locate_host(env) == c.CarlaHost("custom", custom)
    assert "LEMMINGS_VST3_HOST" in c.status_line(env)
    env["LEMMINGS_VST3_HOST"] = str(tmp_path / "missing.exe")
    assert c.locate_host(env).kind == "single"


def test_discovery_uses_os_environ(monkeypatch, tmp_path):
    monkeypatch.setattr(c, "support_root", lambda: tmp_path / "support")
    exe = _touch(tmp_path / "PF" / "Carla" / "Carla.exe")
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "PF"))
    monkeypatch.delenv("LEMMINGS_VST3_HOST", raising=False)
    monkeypatch.delenv("CARLA_SINGLE_BIN", raising=False)
    assert c.located_carla() == exe


def test_launch_command_and_env(tmp_path):
    single = c.CarlaHost("single", Path("C:/Carla/carla-single.exe"))
    assert c.build_launch_command(single, "Serum", "C:/VST3/Serum.vst3", "VST3") == [
        str(single.path), "native", "vst3", "C:/VST3/Serum.vst3", "Serum"]
    assert c.build_launch_command(c.CarlaHost("custom", Path("h.exe")), None, "x.vst3", "VST3") == ["h.exe", "x.vst3"]
    assert c.build_launch_command(c.CarlaHost("carla", Path("Carla.exe")), None, None, None) == ["Carla.exe"]
    env = c.bridge_environment("Serum", "/p", {"CARLA_BRIDGE_UI": "0", "X": "1"})
    assert env["CARLA_BRIDGE_UI"] == "0"  # existing value wins (Swift merge rule)
    assert env["CARLA_OSC_UDP_PORT"] == str(c.agent_bridge_port("Serum", "/p"))
    assert env["CARLA_CLIENT_NAME"] == "Serum" and env["CARLA_BRIDGE_PLUGIN_BINARY_TYPE"] == "native"


def test_launch_bridge_single(fake_env, tmp_path):
    single = _touch(tmp_path / "PF" / "Carla" / "carla-single.exe")
    plugin = tmp_path / "Serum.vst3"
    plugin.mkdir()
    calls = []

    def fake_popen(argv, **kw):
        calls.append((argv, kw))
        return "PROC"

    msg, proc = c.launch_bridge("Serum", str(plugin), "VST3", env=fake_env, popen=fake_popen, log_root=tmp_path / "logs")
    assert proc == "PROC"
    argv, kw = calls[0]
    assert argv == [str(single), "native", "vst3", str(plugin), "Serum"]
    assert kw["cwd"] == str(single.parent)
    assert kw["env"]["CARLA_BRIDGE_UI"] == "1"
    port = c.agent_bridge_port("Serum", str(plugin))
    log = tmp_path / "logs" / "Logs" / "CarlaBridge-Serum.log"
    assert msg == f"Opened Serum in Carla single-plug-in bridge (VST3) · agent OSC UDP {port} · {plugin} · log: {log}"
    assert "arguments: native | vst3" in log.read_text()

    def failing(argv, **kw):
        raise OSError("denied")

    msg, proc = c.launch_bridge("Serum", str(plugin), "VST3", env=fake_env, popen=failing, log_root=tmp_path)
    assert proc is None and msg == "Could not launch Carla single-plug-in bridge: denied"
    msg, proc = c.launch_bridge("Serum", str(tmp_path / "gone.vst3"), "VST3", env=fake_env, popen=fake_popen)
    assert proc is None and "plug-in bundle is not readable" in msg
