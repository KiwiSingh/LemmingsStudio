"""Tests for lemmingsstudio.integrations.stems (no real Python/Demucs needed)."""
from __future__ import annotations

import os
import threading
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from lemmingsstudio.integrations import stems as S


@pytest.fixture(autouse=True)
def _log_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("LS_STEM_LOG_FILE", str(tmp_path / "stem.log"))


class FakeSettings:
    def __init__(self, values):
        self.values = values

    def get(self, key, default=None):
        return self.values.get(key, default)


def make_splitter(tmp_path, runner, import_ok=True, cuda=False):
    calls = []

    def probe(cmd):
        calls.append(cmd)
        if cmd[-1] == "import demucs":
            return (0 if import_ok else 1), ""
        if cmd[-1] == S.TORCH_DEVICE_PROBE:
            return 0, ("cuda" if cuda else "cpu")
        return 1, ""

    sp = S.StemSplitter(runner=runner, python_finder=lambda: ["C:/py/python.exe"], probe=probe,
                        temp_dir=tmp_path / "tmp")
    sp.probe_calls = calls
    return sp


def fake_demucs(write_stems, chunks=("  5%|#  ", "\r 50%|#####", "\r100%|##########| 10/10\n"), code=0):
    """Runner that writes stem files under <out>/<model>/<base>/ and emits tqdm output."""
    seen = {}

    def runner(cmd, env, on_output, cancel_event):
        seen["cmd"], seen["env"] = cmd, env
        model = cmd[cmd.index("-n") + 1]
        out = Path(cmd[cmd.index("-o") + 1])
        base = Path(cmd[-1]).stem
        d = out / model / base
        d.mkdir(parents=True, exist_ok=True)
        for s in write_stems:
            (d / f"{s}.wav").write_bytes(b"RIFF")
        for c in chunks:
            on_output(c)
        return code

    runner.seen = seen
    return runner


def test_enums_match_swift():
    assert [m.value for m in S.StemModel] == ["htdemucs", "htdemucs_ft", "htdemucs_6s"]
    assert S.StemModel.HTDEMUCS_6S.stems == ["drums", "bass", "other", "vocals", "guitar", "piano"]
    assert S.StemBackend.from_raw("demucs-mlx") is S.StemBackend.AUTO
    assert S.StemBackend("demucs-pytorch").short_label == "Demucs"


def test_progress_parsing():
    assert S.first_match_percent(" 42%|####") == 42.0
    assert S.first_match_percent("12.5%") == 12.5
    assert S.first_match_percent("no pct") is None
    assert S.first_match_percent("%abc") is None
    assert S.parse_progress("  5%|#\r 50%|##\nfoo\n100%|") == [0.05, 0.5, 1.0]


def test_model_downgrade():
    six = S.StemModel.HTDEMUCS_6S
    assert S.effective_model(six, {"vocals"}) is S.StemModel.HTDEMUCS
    assert S.effective_model(six, {"vocals", "guitar"}) is six
    assert S.effective_model(six, None) is six
    assert S.effective_model(S.StemModel.HTDEMUCS_FT, {"vocals"}) is S.StemModel.HTDEMUCS_FT


def test_failure_summary_hints():
    s = S.failure_summary(1, "py -c x", "ModuleNotFoundError: No module named 'demucs'")
    assert s.startswith("stem backend exit 1\n\nCommand:\npy -c x\n\nBackend output:\n")
    assert "installed incompletely" in s
    assert "does not support htdemucs_6s" in S.failure_summary(2, "c", "model htdemucs_6s NOT FOUND")
    assert "could not be read" in S.failure_summary(2, "c", "No such file or directory")
    assert S.failure_summary(3, "c", "").endswith("<no backend output captured>")
    long = "x" * 5000
    assert S.tail_for_user(long) == "…" + "x" * 4000


def test_separate_success_with_progress_and_downgrade(tmp_path):
    runner = fake_demucs(["drums", "bass", "other", "vocals"])
    sp = make_splitter(tmp_path, runner)
    seen = []
    inp = tmp_path / "My Song.wav"
    inp.write_bytes(b"")
    res = sp.separate(inp, S.StemModel.HTDEMUCS_6S, stems={"vocals", "drums"}, progress_cb=seen.append)
    assert set(res.files) == {"vocals", "drums"}
    assert res.files["vocals"].name == "vocals.wav"
    assert res.notes[0] == S.NOTE_DOWNGRADED_6S
    assert S.NOTE_BACKEND_PYTORCH in res.notes and res.notes[-1] == S.NOTE_SAXOPHONE
    assert seen[0] == 0.02 and seen[-1] == 1.0 and 0.5 in seen
    cmd = runner.seen["cmd"]
    assert cmd[:3] == ["C:/py/python.exe", "-c", S.DEMUCS_SOUNDFILE_BOOTSTRAP]
    assert cmd[cmd.index("-n") + 1] == "htdemucs"
    assert cmd[cmd.index("-d") + 1] == "cpu"
    assert runner.seen["env"]["PYTHONUNBUFFERED"] == "1"
    assert (tmp_path / "stem.log").read_text(encoding="utf-8").count("[LemmingsStudio StemSplit") > 3


def test_output_discovery_fallback_roots(tmp_path):
    out = tmp_path / "o"
    (out / "song").mkdir(parents=True)
    (out / "song" / "bass.flac").write_bytes(b"")
    (out / "vocals.m4a").write_bytes(b"")
    found = S.discover_outputs(out, S.StemModel.HTDEMUCS, Path("x/song.mp3"), None)
    assert found == {"bass": out / "song" / "bass.flac", "vocals": out / "vocals.m4a"}


def test_separate_failure_and_no_outputs(tmp_path):
    inp = tmp_path / "a.wav"
    inp.write_bytes(b"")
    sp = make_splitter(tmp_path, fake_demucs([], chunks=("ModuleNotFoundError: torch\n",), code=3))
    with pytest.raises(S.StemError) as ei:
        sp.separate(inp, S.StemModel.HTDEMUCS, backend=S.StemBackend.DEMUCS_PYTORCH)
    assert ei.value.kind == "run_failed" and "stem backend exit 3" in str(ei.value)

    sp = make_splitter(tmp_path, fake_demucs([]))
    with pytest.raises(S.StemError) as ei:
        sp.separate(inp, S.StemModel.HTDEMUCS)
    assert "Auto tried all available backends" in str(ei.value)
    assert "produced no requested stem files" in str(ei.value)


def test_not_installed_and_cuda_device(tmp_path):
    inp = tmp_path / "a.wav"
    inp.write_bytes(b"")
    with pytest.raises(S.StemError) as ei:
        make_splitter(tmp_path, fake_demucs([]), import_ok=False).separate(inp)
    assert ei.value.kind == "demucs_not_installed"
    with pytest.raises(S.StemError) as ei:
        make_splitter(tmp_path, fake_demucs([]), import_ok=False).separate(inp, backend=S.StemBackend.DEMUCS_PYTORCH)
    assert ei.value.kind == "backend_not_available"

    runner = fake_demucs(["vocals"])
    make_splitter(tmp_path, runner, cuda=True).separate(inp, stems=["vocals"])
    assert runner.seen["cmd"][runner.seen["cmd"].index("-d") + 1] == "cuda"


def test_cancel_propagates(tmp_path):
    inp = tmp_path / "a.wav"
    inp.write_bytes(b"")
    ev = threading.Event()

    def runner(cmd, env, on_output, cancel_event):
        ev.set()
        raise S.StemError.cancelled()

    with pytest.raises(S.StemError) as ei:
        make_splitter(tmp_path, runner).separate(inp, cancel_event=ev)
    assert ei.value.kind == "cancelled"


def _exe(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("")
    return p


def test_discover_python_order(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.delenv("LEMMINGS_BUNDLED_PYTHON", raising=False)
    which = {"py": None, "python": None, "python3": None}
    monkeypatch.setattr(S.shutil, "which", lambda n: which.get(n))
    assert S.discover_python() is None

    which["python"] = r"C:\Users\me\AppData\Local\Microsoft\WindowsApps\python.exe"
    assert S.discover_python() is None  # store stub ignored
    which["python3"] = "/usr/bin/python3"
    assert S.discover_python() == ["/usr/bin/python3"]
    which["py"] = r"C:\Windows\py.exe"
    assert S.discover_python() == [r"C:\Windows\py.exe", "-3"]

    backends = tmp_path / "lad" / "LemmingsStudio" / "Backends"
    cpu = _exe(backends / "cpu" / "Scripts" / "python.exe")
    assert S.discover_python() == [str(cpu)]
    dml = _exe(backends / "directml" / "Scripts" / "python.exe")
    assert S.discover_python() == [str(dml)]
    cuda = _exe(backends / "cuda" / "Scripts" / "python.exe")
    assert S.discover_python() == [str(cuda)]
    assert S.flavor_for_python([str(cuda)]) == "cuda"

    bundled = _exe(tmp_path / "bundled" / "python.exe")
    monkeypatch.setenv("LEMMINGS_BUNDLED_PYTHON", str(bundled))
    assert S.discover_python() == [str(bundled)]

    custom = _exe(tmp_path / "custom" / "python.exe")
    assert S.discover_python(FakeSettings({"stemPython": str(custom)})) == [str(custom)]
    assert S.discover_python(FakeSettings({"stemPython": ""})) == [str(bundled)]


def test_provider_select_and_setup_command():
    assert S.select_onnx_providers("cuda", ["CUDAExecutionProvider", "CPUExecutionProvider"]) == \
        ["CUDAExecutionProvider", "CPUExecutionProvider"]
    assert S.select_onnx_providers("directml", ["CPUExecutionProvider"]) == ["CPUExecutionProvider"]
    assert S.torch_device_for_flavor("directml", True) == "cpu"
    cmd = S.backend_setup_command("CUDA")
    assert cmd[1:5] == ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
    assert cmd[5].replace("\\", "/").endswith("scripts/setup-backend.ps1")
    assert cmd[-4:] == ["-Backend", "cuda", "-Runtime", "auto"]
    with pytest.raises(ValueError):
        S.backend_setup_command("metal")


def test_render_clip_to_wav(tmp_path):
    stereo = np.stack([np.full(1000, 0.5), np.full(1000, -0.5)], axis=1)
    p = S.render_clip_to_wav(stereo, 44100, tmp_path / "c.wav")
    info = sf.info(str(p))
    assert info.channels == 1 and info.subtype == "PCM_24" and info.samplerate == 44100 and info.frames == 1000
    p = S.render_clip_to_wav(np.full(10, 0.25, dtype=np.float32), 48000, tmp_path / "m.wav")
    data, _ = sf.read(str(p))
    assert np.allclose(data, 0.25, atol=1e-6)
