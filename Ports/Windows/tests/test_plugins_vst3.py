"""VST3 hosting: graceful degradation + behaviour against a fake pedalboard module."""
import sys
import types

import numpy as np
import pytest

from lemmingsstudio.core.model import DiscoveredPlugin, ExternalPluginSlot, PluginFormat, PluginRole
from lemmingsstudio.plugins import editor, vst3


def slot_for(path, role=PluginRole.effect, fmt=PluginFormat.vst3, name="Fake"):
    return ExternalPluginSlot(DiscoveredPlugin(f"VST3.file.{path}", name, "", False, fmt, role, str(path)), True)


def test_missing_path_returns_none(tmp_path):
    assert vst3.make_external_effect(slot_for(tmp_path / "nope.vst3"), 48000) is None
    assert vst3.last_load_error


def test_clap_not_hostable(tmp_path):
    p = tmp_path / "x.clap"
    p.write_bytes(b"")
    assert vst3.make_external_effect(slot_for(p, fmt=PluginFormat.clap), 48000) is None
    assert "only VST3" in vst3.last_load_error


def test_pedalboard_missing(tmp_path, monkeypatch):
    p = tmp_path / "x.vst3"
    p.write_bytes(b"")
    monkeypatch.setitem(sys.modules, "pedalboard", None)  # import raises ImportError
    assert vst3.make_external_instrument(slot_for(p, PluginRole.instrument), 48000) is None
    assert "pedalboard unavailable" in vst3.last_load_error


def test_real_pedalboard_rejects_garbage(tmp_path):
    pytest.importorskip("pedalboard")
    p = tmp_path / "garbage.vst3"
    p.write_bytes(b"not a plugin")
    assert vst3.make_external_effect(slot_for(p), 48000) is None
    assert "Could not load" in vst3.last_load_error


# -- fake pedalboard -------------------------------------------------------------------

class FakeParam:
    def __init__(self, name, v):
        self.name = name
        self.raw_value = v

    @property
    def string_value(self):
        return f"{self.raw_value * 100:.0f}%"


class FakePlugin:
    latency = 0

    def __init__(self, path, plugin_name=None):
        self.path = path
        self.parameters = {"mix": FakeParam("Mix", 0.5), "drive_db": FakeParam("Drive", 0.1)}
        self.raw_state = b"STATE0"
        self.midi_log = []
        self.calls = 0
        self.reported_latency_samples = self.latency
        self.is_instrument = False
        self.is_effect = True
        self._lat_left = self.latency

    @staticmethod
    def get_plugin_names_for_file(path):
        return ["Fake"]

    def reset(self):
        pass

    def process(self, inp, *args, duration=None, sample_rate=None, num_channels=2, buffer_size=8192, reset=True):
        self.calls += 1
        assert reset is False
        if isinstance(inp, list):
            self.midi_log.extend(inp)
            n = int(round(duration * sample_rate))
            return np.full((2, n), self.parameters["mix"].raw_value, dtype=np.float32)
        out = inp * self.parameters["mix"].raw_value
        if self._lat_left:
            drop = min(self._lat_left, out.shape[1])
            self._lat_left -= drop
            out = out[:, drop:]
        return out


@pytest.fixture
def fake_pb(monkeypatch, tmp_path):
    mod = types.ModuleType("pedalboard")
    mod.VST3Plugin = FakePlugin
    monkeypatch.setitem(sys.modules, "pedalboard", mod)
    p = tmp_path / "Fake.vst3"
    p.write_bytes(b"")
    return p


def test_effect_params_and_process(fake_pb):
    s = slot_for(fake_pb)
    s.state = b"SAVED"
    fx = vst3.make_external_effect(s, 48000)
    assert isinstance(fx, vst3.Vst3Effect)
    assert isinstance(fx, vst3.HostedParamSurface)
    assert fx.plugin.raw_state == b"SAVED"  # restored from slot
    assert [(p.id, p.name, p.min, p.max) for p in fx.automatable_params] == \
        [("mix", "Mix", 0.0, 1.0), ("drive_db", "Drive", 0.0, 1.0)]
    assert fx.parameters()[0] == ("mix", "Mix", 0.0, 1.0)
    fx.set_param("mix", 0.25)
    assert fx.plugin.parameters["mix"].raw_value == 0.5  # pending until render thread applies
    assert fx.get_param("mix") == 0.25
    L = np.ones(64, np.float32)
    R = np.ones(64, np.float32) * 2
    fx.process(L, R, 64)
    assert fx.plugin.parameters["mix"].raw_value == 0.25
    assert np.allclose(L, 0.25) and np.allclose(R, 0.5)
    fx.set_value("drive_db", 3.0)
    fx.flush_pending()
    assert fx.plugin.parameters["drive_db"].raw_value == 1.0
    with pytest.raises(KeyError):
        fx.set_value("nope", 0.1)
    assert fx.display_value("mix") == "25%"
    fx.plugin.raw_state = b"NEW"
    assert fx.get_state() == b"NEW"
    vst3.capture_slot_state(s, fx)
    assert s.state == b"NEW"
    fx.bypassed = True
    L[:] = 1
    fx.process(L, R, 64)
    assert np.allclose(L, 1)


def test_effect_latency_fifo(fake_pb, monkeypatch):
    monkeypatch.setattr(FakePlugin, "latency", 10)
    fx = vst3.make_external_effect(slot_for(fake_pb), 48000)
    fx.set_param("mix", 1.0)
    x = np.arange(1, 33, dtype=np.float32)
    L, R = x.copy(), x.copy()
    fx.process(L, R, 32)
    assert np.all(L[:10] == 0) and np.allclose(L[10:], x[10:])
    L2, R2 = x.copy(), x.copy()
    fx.process(L2, R2, 32)
    assert np.allclose(L2, x)


def test_instrument_midi(fake_pb):
    inst = vst3.make_external_instrument(slot_for(fake_pb, PluginRole.instrument), 48000)
    assert isinstance(inst, vst3.Vst3Instrument)
    inst.note_on(60, 1.0, 2)
    inst.pitch_bend(0.0, 2)
    inst.pressure(0.5, channel=1)
    inst.pressure(1.0, note=60, channel=1)
    inst.timbre(1.0, 0)
    L = np.zeros(128, np.float32)
    R = np.zeros(128, np.float32)
    assert inst.render_stereo(L, R, 128) is True
    msgs = [m for m, t in inst.plugin.midi_log]
    assert msgs[0] == bytes([0x92, 60, 127])
    assert msgs[1] == bytes([0xE2, 0, 64])
    assert msgs[2] == bytes([0xD1, 64]) and msgs[3] == bytes([0xA1, 60, 127]) and msgs[4] == bytes([0xB0, 74, 127])
    assert np.allclose(L, 0.5)
    inst.note_off(60, 2)
    inst.all_notes_off()
    inst.render_stereo(L, R, 128)
    tail = [m for m, t in inst.plugin.midi_log][5:]
    assert tail[0] == bytes([0x82, 60, 0]) and bytes([0xB0, 123, 0]) in tail
    out = np.zeros(128, np.float32)
    inst.render(out, 128)
    assert np.allclose(out, 0.5)


def test_instrument_factory_rejects_effect_role(fake_pb):
    assert vst3.make_external_instrument(slot_for(fake_pb, PluginRole.effect), 48000) is None


def test_editor_generic_description_and_fallbacks(fake_pb, monkeypatch, tmp_path):
    fx = vst3.make_external_effect(slot_for(fake_pb), 48000)
    rows = editor.generic_editor_description(fx)
    assert rows[0]["id"] == "mix" and rows[0]["display"] == "50%"
    monkeypatch.delenv("LEMMINGS_VST3_HOST", raising=False)
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "none"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "none"))
    assert editor.find_external_host() is None
    host = tmp_path / "myhost.exe"
    host.write_text("")
    monkeypatch.setenv("LEMMINGS_VST3_HOST", str(host))
    h = editor.find_external_host()
    assert h.name == "Custom host" and h.args("p.vst3") == [str(host), "p.vst3"]
    session, msg = editor.open_editor(slot=types.SimpleNamespace(path=str(tmp_path / "gone.vst3"), name="G"))
    assert session is None and "no longer exists" in msg


def test_editor_command_frozen(monkeypatch):
    assert editor.editor_command("a.vst3", "N", None)[1:4] == ["-m", "lemmingsstudio.plugins.editor", "--edit"]
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert editor.editor_command("a.vst3", None, "s.bin") == [sys.executable, editor.EDITOR_FLAG, "a.vst3",
                                                              "--state-file", "s.bin"]
