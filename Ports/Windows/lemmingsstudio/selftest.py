"""Headless self-test: `LemmingsStudioCLI.exe --self-test [--json report.json] [--pause]`.

Exercises the frozen app end-to-end without a window: imports every module,
JIT-compiles the DSP kernels, renders a demo project offline and checks the
result, round-trips a project file, writes every export format, enumerates
audio/MIDI devices and plug-in folders, and boots the Qt main window
offscreen. Exit code 0 = all required checks passed.
"""
from __future__ import annotations

import importlib
import json
import os
import pkgutil
import platform
import sys
import tempfile
import time
import traceback
from pathlib import Path


class _Report:
    def __init__(self):
        self.checks: list[dict] = []

    def run(self, name: str, fn, required: bool = True):
        t0 = time.perf_counter()
        try:
            detail = fn() or ""
            ok = True
        except Exception as exc:  # noqa: BLE001
            detail = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"
            ok = False
        dt = time.perf_counter() - t0
        self.checks.append({"name": name, "ok": ok, "required": required, "seconds": round(dt, 3),
                            "detail": str(detail)})
        mark = "PASS" if ok else ("FAIL" if required else "WARN")
        first = str(detail).splitlines()[0] if detail else ""
        print(f"[{mark}] {name} ({dt:.2f}s) {first}", flush=True)
        return ok

    @property
    def passed(self) -> bool:
        return all(c["ok"] for c in self.checks if c["required"])


def _imports():
    import lemmingsstudio
    failed = []
    count = 0
    for mod in pkgutil.walk_packages(lemmingsstudio.__path__, "lemmingsstudio."):
        if mod.name.endswith(("__main__", "selftest")):
            continue
        try:
            importlib.import_module(mod.name)
            count += 1
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{mod.name}: {exc}")
    if failed:
        raise RuntimeError("; ".join(failed))
    return f"{count} modules"


def _jit():
    from .dsp.jit import HAVE_NUMBA, jit_status
    from .dsp.warmup import warm_up
    n = warm_up()
    if not HAVE_NUMBA:
        raise RuntimeError(jit_status())
    return f"{n} kernels · {jit_status()}"


def _demo_project():
    from .core.devices import DeviceKind
    from .core.model import (Clip, ClipNote, DeviceModel, DrumGenre, InstrumentKind, Project, Track)
    from .dsp.instruments import groove, kit_layers
    p = Project()
    p.name = "Self Test"
    p.tempo = 120.0
    p.length_bars = 2
    lead = Track("Lead", InstrumentKind.oscillatron)
    lead.devices = [DeviceModel(DeviceKind.oscillatron), DeviceModel(DeviceKind.delay)]
    lead.clips.append(Clip("Riff", 0, 8, [ClipNote(60 + (i % 4) * 3, i * 0.5, 0.4) for i in range(16)]))
    drums = Track("Drums", InstrumentKind.drums)
    drums.sequencer_layers = kit_layers(DrumGenre.techHouse)
    for v, row in groove(DrumGenre.techHouse):
        for i, on in enumerate(row):
            if on:
                drums.step_pattern.set_hit(i, v.midi_note, True)
    drums.sync_layer_cells_from_pattern()
    drums.clips.append(Clip("Beat", 0, 8, [ClipNote(36, b, 0.2) for b in range(8)]))
    p.tracks = [lead, drums]
    return p


def _render(out: dict):
    import numpy as np
    from .audio.export import render_stereo
    p = _demo_project()
    t0 = time.perf_counter()
    stereo, peak, clipped = render_stereo(p, 48000.0, include_metronome=True)
    dt = time.perf_counter() - t0
    secs = len(stereo) / 48000.0
    if peak < 0.01 or not np.isfinite(stereo).all():
        raise RuntimeError(f"render silent or invalid (peak {peak})")
    out["render_speed"] = secs / dt
    return f"{secs:.1f}s audio in {dt:.2f}s ({secs / dt:.1f}x realtime) · peak {peak:.2f}"


def _project_roundtrip(tmp: Path):
    from .core import project_io
    p = _demo_project()
    path = tmp / "selftest.lemmingsproject"
    project_io.save_project(p, path)
    q = project_io.load_project(path)
    assert [t.name for t in q.tracks] == ["Lead", "Drums"]
    assert len(q.tracks[0].clips[0].notes) == 16
    return f"{path.stat().st_size} bytes"


def _exports(tmp: Path):
    from .audio import export as X
    from .audio.fileio import find_ffmpeg
    p = _demo_project()
    done = []
    for fmt in (X.ExportFormat.wav, X.ExportFormat.aiff, X.ExportFormat.flac):
        rep = X.export_project(p, tmp / f"mix.{fmt.ext}", X.ExportOptions(fmt, "24"), 44100.0)
        done.append(f"{fmt.value} {rep.path.stat().st_size // 1024} KB")
    if find_ffmpeg():
        rep = X.export_project(p, tmp / "mix.mp3", X.ExportOptions(X.ExportFormat.mp3), 44100.0)
        done.append(f"MP3 {rep.path.stat().st_size // 1024} KB")
    else:
        done.append("MP3 skipped (no ffmpeg)")
    return ", ".join(done)


def _audio_devices():
    from .audio.stream import list_output_devices
    outs = list_output_devices()
    apis = sorted({d["hostapi"] for d in outs})
    return f"{len(outs)} output devices · host APIs: {', '.join(apis) or 'none'}"


def _midi():
    from .midi.input import MIDIInputManager
    m = MIDIInputManager()
    names = list(m.list_port_names()) if hasattr(m, "list_port_names") else list(getattr(m, "source_names", []))
    return f"{len(names)} MIDI inputs: {', '.join(names[:6])}"


def _plugins():
    from .plugins.scanner import scan_plugins
    res = scan_plugins()
    plugins = res if isinstance(res, list) else getattr(res, "plugins", [])
    try:
        import pedalboard  # noqa: F401
        host = "pedalboard VST3 host available"
    except ImportError:
        host = "VST3 hosting unavailable (no pedalboard for this architecture)"
    return f"{len(plugins)} VST3 plug-ins found · {host}"


def _gui():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from .app.state import AppState
    from .ui.main_window import MainWindow
    state = AppState(start_audio=False)
    win = MainWindow(state, show_splash=False)
    win.resize(1400, 900)
    win.show()
    for _ in range(10):
        app.processEvents()
        time.sleep(0.02)
    from .core.model import InstrumentKind
    from .app.base import Workspace
    for ws in Workspace:
        state.workspace = ws
        app.processEvents()
    state.add_track(InstrumentKind.oscillatron)
    app.processEvents()
    win.close()
    state.shutdown()
    return f"main window OK · {len(state.project.tracks)} tracks"


def run(argv: list[str]) -> int:
    report = _Report()
    info = {"python": sys.version.split()[0], "machine": platform.machine(), "platform": platform.platform(),
            "frozen": bool(getattr(sys, "frozen", False)), "executable": sys.executable}
    print(f"LemmingsStudio self-test · Python {info['python']} · {info['machine']} · {info['platform']}", flush=True)
    extra: dict = {}
    with tempfile.TemporaryDirectory(prefix="lemmings-selftest-") as td:
        tmp = Path(td)
        report.run("Import all modules", _imports)
        report.run("JIT-compile DSP kernels", _jit)
        report.run("Offline render of demo project", lambda: _render(extra))
        report.run("Project save/load round-trip", lambda: _project_roundtrip(tmp))
        report.run("Export WAV/AIFF/FLAC(/MP3)", lambda: _exports(tmp))
        report.run("Audio devices (PortAudio)", _audio_devices, required=False)
        report.run("MIDI inputs", _midi, required=False)
        report.run("VST3 plug-in scan", _plugins, required=False)
        report.run("GUI boot (offscreen)", _gui)
    info.update(extra)
    result = {"passed": report.passed, "info": info, "checks": report.checks}
    if "--json" in argv:
        i = argv.index("--json")
        if i + 1 < len(argv):
            Path(argv[i + 1]).write_text(json.dumps(result, indent=2), encoding="utf-8")
    print("SELF-TEST " + ("PASSED" if report.passed else "FAILED"), flush=True)
    if "--pause" in argv:
        try:
            input("Press Enter to close…")
        except EOFError:
            pass
    return 0 if report.passed else 1
