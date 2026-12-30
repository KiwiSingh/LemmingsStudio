"""Tests for lemmingsstudio.integrations.voice."""
from __future__ import annotations

import datetime as dt
from pathlib import Path

from lemmingsstudio.integrations import voice as V


def test_constants_and_starters():
    assert V.REQUIRED_CONSENT.startswith("Only clone your own voice")
    assert "10 minutes" in V.MINIMUM_GUIDANCE
    ids = [m.id for m in V.ETHICAL_STARTER_REPOSITORY]
    assert ids == ["starter-neutral-pop", "starter-classical-a", "starter-folk-dhol-vocal"]
    assert V.ETHICAL_STARTER_REPOSITORY[0].source_url == "builtin://neutral-pop-guide"
    assert V.VoiceModelLicense.USER_OWNED.value == "User-owned import"


def test_output_naming():
    m = V.ETHICAL_STARTER_REPOSITORY[0]
    assert V.voice_output_path("C:/in/take 1.wav", m, "out") == Path("out") / "take 1_Neutral_Pop_Guide.wav"
    p = V.voice_capture_path(dt.datetime(2026, 12, 25, 10, 11, 12, tzinfo=dt.timezone.utc), Path("caps"))
    assert p == Path("caps") / "voice-capture-2026-12-25T10-11-12Z.wav"


def test_import_persists(tmp_path):
    model_file = tmp_path / "My Singer.pth"
    model_file.write_bytes(b"x")
    store = V.VoiceModelStore(root=tmp_path / "store")
    m = store.import_model(model_file)
    assert m.id == "user-my-singer" and m.name == "My Singer"
    assert m.license is V.VoiceModelLicense.USER_OWNED and m.installed_path == str(model_file.resolve())
    assert store.status == "Imported voice model: My Singer"
    store.import_model(model_file)  # re-import replaces
    again = V.VoiceModelStore(root=tmp_path / "store")
    assert [x.id for x in again.imported] == ["user-my-singer"]
    folder = tmp_path / "Other Voice"
    folder.mkdir()
    (folder / "a.pth").write_bytes(b"y")
    copied = again.import_model(folder, copy_into_store=True)
    assert Path(copied.installed_path) == (tmp_path / "store" / "Models" / "Other Voice").resolve()
    assert (Path(copied.installed_path) / "a.pth").exists()


def test_transform_and_render(tmp_path):
    calls = []

    def runner(cmd):
        calls.append(cmd)
        return 0, "", ""

    store = V.VoiceModelStore(root=tmp_path / "s", runner=runner, python_finder=lambda: ["py", "-3"])
    model_file = tmp_path / "Voice A.pth"
    model_file.write_bytes(b"x")
    m = store.import_model(model_file)
    inp = tmp_path / "vocal.wav"
    inp.write_bytes(b"")
    statuses = []
    out, status = store.render_voice_to_voice(str(inp), m.id, tmp_path / "renders", statuses.append)
    assert out == tmp_path / "renders" / "vocal_Voice_A.wav"
    assert status == "Rendered singing voice conversion → vocal_Voice_A.wav"
    assert statuses[0] == "Rendering voice-to-voice with Voice A…"
    cmd = calls[0]
    assert cmd[:2] == ["py", "-3"] and cmd[2].endswith("voice_transform.py")
    assert cmd[cmd.index("--model") + 1] == m.installed_path

    assert store.render_voice_to_voice("", m.id)[1] == V.STATUS_PICK_INPUT
    assert store.render_voice_to_voice(str(tmp_path / "nope.wav"), m.id)[1] == V.STATUS_INPUT_MISSING


def test_transform_failures(tmp_path):
    store = V.VoiceModelStore(root=tmp_path / "s", runner=lambda c: (1, "", "RVC voice transform failed: boom\n"),
                              python_finder=lambda: ["py"])
    inp = tmp_path / "v.wav"
    inp.write_bytes(b"")
    assert store.transform(inp, store.repository[0], tmp_path) is None
    assert store.status == "RVC voice transform failed: boom"
    store.python_finder = lambda: None
    assert store.transform(inp, store.repository[0], tmp_path) is None
    assert store.status == V.STATUS_NO_PYTHON
