"""Recovery keys/paths, refresh-rate rule, hardware recommendation, logging tail, diagnostics bundle."""
import datetime as dt
import hashlib
import json
import logging
import os
import time
import zipfile

import pytest

from lemmingsstudio.core import diagnostics as dg
from lemmingsstudio.core import logging_setup, platform as plat, recovery
from lemmingsstudio.core.model import Project


def test_stable_key_matches_csharp_rule():
    path = r"C:\Users\me\Music\Song.lemmingsproject"
    expected = hashlib.sha256(path.upper().encode()).digest()[:10].hex()
    assert recovery.stable_key(path) == expected and len(expected) == 20
    assert recovery.stable_key("song") == recovery.stable_key("SONG")


def test_autosave_meta_find_delete(tmp_path):
    svc = recovery.ProjectRecoveryService(tmp_path)
    p = Project()
    p.name = "My Song"
    svc.mark_dirty()
    out = svc.autosave(p, None)
    assert out == tmp_path / (recovery.stable_key("My Song") + ".recovery.lemmingsproject")
    assert not svc.is_dirty and svc.last_autosave_utc is not None
    meta = json.loads((tmp_path / (out.name + ".meta.json")).read_text())
    assert set(meta) == {"OriginalProjectPath", "ProjectName", "SavedUtc", "SessionId"}
    assert meta["ProjectName"] == "My Song" and meta["OriginalProjectPath"] is None
    assert meta["SessionId"] == svc.session_id and meta["SavedUtc"].endswith("Z")
    from lemmingsstudio.core.project_io import load_project
    assert load_project(out).name == "My Song"

    # own session is excluded by default; another launch sees it
    assert svc.find_newest_recovery() is None
    cand = recovery.find_newest_recovery(tmp_path)
    assert cand.project_name == "My Song" and cand.recovery_path == str(out)

    svc2 = recovery.ProjectRecoveryService(tmp_path)
    out2 = svc2.autosave_text('{"name": "x"}', "Other", r"D:\proj\Other.lemmingsproject")
    later = time.time() + 5
    os.utime(out2, (later, later))
    cand = recovery.find_newest_recovery(tmp_path)
    assert cand.original_project_path == r"D:\proj\Other.lemmingsproject"
    svc2.delete_recovery(r"D:\proj\Other.lemmingsproject", "Other")
    assert not out2.exists() and not os.path.exists(str(out2) + ".meta.json")


def test_dotnet_datetime_parsing(tmp_path):
    f = tmp_path / ("abc" + recovery.SUFFIX)
    f.write_text("{}")
    (tmp_path / (f.name + ".meta.json")).write_text(json.dumps(
        {"OriginalProjectPath": None, "ProjectName": "Legacy", "SavedUtc": "2025-03-01T10:20:30.1234567Z",
         "SessionId": "s"}))
    c = recovery.find_newest_recovery(tmp_path)
    assert c.saved_utc == dt.datetime(2025, 3, 1, 10, 20, 30, 123456, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize("hz,expected", [(59, 60), (60, 60), (67, 60), (68, 75), (82, 75), (83, 90),
                                         (105, 90), (106, 120), (143, 144), (154, 144), (155, 165), (132, 120), (160, 165),
                                         (200, 165), (203, 240), (360, 240), (23, 60)])
def test_refresh_nearest(hz, expected):
    assert plat.nearest_supported(hz) == expected


def test_refresh_detect_fallback_and_devmode_size():
    assert plat.nearest_supported(100, []) == 60
    assert plat.nearest_supported(100, [0, -5], fallback=75) == 75
    import ctypes
    if plat.IS_WINDOWS:  # wchar_t is 2 bytes on Windows (4 on Linux)
        assert ctypes.sizeof(plat.DEVMODEW) == 220
        assert plat.DEVMODEW.dmDisplayFrequency.offset == 184
    if not plat.IS_WINDOWS:
        assert plat.detect_primary_refresh_rate(61) == 61


def test_single_instance_guard(tmp_path):
    a = plat.SingleInstanceGuard(lock_dir=tmp_path)
    b = plat.SingleInstanceGuard(lock_dir=tmp_path)
    assert a.acquire() is True
    if not plat.IS_WINDOWS:
        assert b.acquire() is False
    a.release()
    assert b.acquire() is True
    b.release()


def test_misc_platform_helpers_do_not_raise(tmp_path):
    assert plat.file_association_status()["registered"] in (False, True)
    assert plat.set_app_user_model_id() in (False, True)
    ok, err = plat.safe_startfile(tmp_path / "does-not-exist.xyz")
    assert isinstance(ok, bool)


@pytest.mark.parametrize("cpu,gpus,arch,rec,npu", [
    ("Intel Core i7-12700", ["NVIDIA GeForce RTX 4070", "Intel UHD 770"], "AMD64", "cuda", False),
    ("Snapdragon X Elite", ["Qualcomm Adreno"], "ARM64", "qnn", True),
    ("Intel Core Ultra 7 155H", ["Intel Arc Graphics"], "AMD64", "qnn", True),
    ("Intel Core i5-8250U", ["Intel(R) UHD Graphics 620"], "AMD64", "openvino", False),
    ("AMD Ryzen 7 5800X", ["AMD Radeon RX 6800"], "AMD64", "directml", False),
    ("AMD Ryzen AI 9 HX 370", ["AMD Radeon 890M"], "AMD64", "qnn", True),
    ("Some CPU", ["Microsoft Basic Display Adapter"], "AMD64", "cpu", False),
    ("Some CPU", [], "x86", "cpu", False),
    ("nvidia-less", ["nvidia quadro"], "arm64", "cuda", True),
])
def test_backend_recommendation(cpu, gpus, arch, rec, npu):
    assert dg.recommend_backend(cpu, gpus, arch) == rec
    assert dg.npu_likely(cpu, arch) is npu


def test_hardware_info_json_and_summary():
    h = dg.HardwareInfo("CPU X", ["GPU A", "GPU B"], "AMD64", False, "cpu")
    assert json.loads(h.to_json()) == {"cpu": "CPU X", "gpus": ["GPU A", "GPU B"], "arch": "AMD64",
                                       "npuLikely": False, "recommended": "cpu"}
    assert h.summary == "CPU: CPU X | GPU: GPU A, GPU B | Arch: AMD64 | NPU: no | Recommended backend: cpu"
    info = dg.detect_hardware(timeout=2)
    assert info.cpu and info.recommended in {"cuda", "qnn", "openvino", "directml", "cpu"}


def test_sanity_checks(tmp_path):
    assert dg.test_writable(tmp_path / "w").startswith("PASS writable")
    assert dg.test_unicode_and_long_path(tmp_path) == "PASS Unicode/long path I/O"
    assert not (tmp_path / "PathTests").exists()


def test_logging_tail_and_bundle(tmp_path, monkeypatch):
    path = logging_setup.setup_logging(log_dir=tmp_path / "logs", console=False)
    log = logging.getLogger("lemmingsstudio.test")
    for i in range(50):
        log.info("line %d", i)
    for h in logging.getLogger().handlers:
        h.flush()
    if path is not None and path.parent == tmp_path / "logs":
        lines = logging_setup.tail(5, path)
        assert len(lines) == 5 and lines[-1].endswith("line 49")
    assert logging_setup.recent_lines(3)[-1].endswith("line 49")
    assert logging_setup.tail(3, tmp_path / "missing.log")[-1].endswith("line 49")

    p = Project()
    p.name = "Diag"
    z = dg.create_bundle(p, None, ["a", "b"], out_dir=tmp_path / "diag", include_sanity=False,
                         extra_files={"extra.txt": "x"})
    assert z.name.startswith("LemmingsStudio-Diagnostics-") and z.suffix == ".zip"
    with zipfile.ZipFile(z) as zf:
        names = set(zf.namelist())
        assert {"system.txt", "recent-log.txt", "project-health.txt", "extra.txt"} <= names
        sysinfo = zf.read("system.txt").decode()
        assert "Project: Diag, 0 tracks, 124 BPM" in sysinfo and "Project path: (unsaved)" in sysinfo
        assert zf.read("recent-log.txt").decode() == "a\nb\n"
