"""Startup sanity checks, diagnostics bundle, hardware detection.

Ports of legacy-csharp ``StartupSanityService.cs``, ``DiagnosticsBundleService.cs``,
``HardwareDetector.cs`` and ``scripts/detect-hardware.ps1`` (the detection is done
in Python here; PowerShell/wmic are only used to list GPUs, with a timeout).
The native ``LemmingsVst3Host.exe`` checks of the C# app are replaced by a
pedalboard availability check (the Python port hosts VST3 in-process).
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import platform
import re
import struct
import subprocess
import sys
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable

from . import paths

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
IS_WINDOWS = sys.platform == "win32"


# -- hardware --------------------------------------------------------------------------------

@dataclass
class HardwareInfo:
    cpu: str = "Unknown CPU"
    gpus: list[str] = field(default_factory=list)
    arch: str = ""
    npuLikely: bool = False  # noqa: N815 - JSON field name from detect-hardware.ps1
    recommended: str = "cpu"

    @property
    def summary(self) -> str:
        return (f"CPU: {self.cpu} | GPU: {', '.join(self.gpus) if self.gpus else 'none'} | Arch: {self.arch} | "
                f"NPU: {'likely' if self.npuLikely else 'no'} | Recommended backend: {self.recommended}")

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))


_NPU_CPU_RE = re.compile(r"Snapdragon|Hexagon|Copilot|Ryzen AI|Core Ultra", re.I)


def npu_likely(cpu: str, arch: str) -> bool:
    return bool(re.search("ARM", arch or "", re.I)) or bool(_NPU_CPU_RE.search(cpu or ""))


def recommend_backend(cpu: str, gpus: Iterable[str], arch: str) -> str:
    """detect-hardware.ps1 rules (PowerShell ``-match`` is case-insensitive):
    NVIDIA → cuda; NPU likely → qnn; Intel/Arc/Iris/UHD → openvino; AMD/Radeon → directml; else cpu."""
    joined = " | ".join(gpus)
    if re.search("NVIDIA", joined, re.I):
        return "cuda"
    if npu_likely(cpu, arch):
        return "qnn"
    if re.search("Intel|Arc|Iris|UHD", joined, re.I):
        return "openvino"
    if re.search("AMD|Radeon", joined, re.I):
        return "directml"
    return "cpu"


def cpu_name() -> str:
    if IS_WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                v = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
                if v:
                    return v
        except OSError:
            pass
    else:
        try:
            for line in Path("/proc/cpuinfo").read_text(errors="ignore").splitlines():
                if line.lower().startswith("model name"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def native_arch() -> str:
    """Native machine arch, seeing through x64 emulation on Windows-on-ARM (IsWow64Process2)."""
    if IS_WINDOWS:
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            proc_m = ctypes.c_ushort()
            native_m = ctypes.c_ushort()
            if k32.IsWow64Process2(k32.GetCurrentProcess(), ctypes.byref(proc_m), ctypes.byref(native_m)):
                return {0xAA64: "ARM64", 0x8664: "AMD64", 0x14C: "x86", 0x1C4: "ARM"}.get(native_m.value,
                                                                                         f"0x{native_m.value:X}")
        except Exception:
            pass
        return os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or \
            platform.machine()
    return platform.machine()


def process_arch() -> str:
    return f"{platform.machine()} ({struct.calcsize('P') * 8}-bit process)"


def is_emulated() -> bool:
    """True when an x64 Python runs under emulation on ARM64 Windows."""
    return IS_WINDOWS and native_arch() == "ARM64" and platform.machine().upper() in ("AMD64", "X86_64", "X86")


def gpu_names(timeout: float = 8.0) -> list[str]:
    if not IS_WINDOWS:
        return []
    cmds = [
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
         "Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name }"],
        ["wmic", "path", "win32_VideoController", "get", "name"],
    ]
    for cmd in cmds:
        try:
            cp = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW)
        except (OSError, subprocess.TimeoutExpired):
            continue
        names = [ln.strip() for ln in (cp.stdout or "").splitlines() if ln.strip() and ln.strip().lower() != "name"]
        if cp.returncode == 0 and names:
            return names
    return []


def detect_hardware(timeout: float = 8.0) -> HardwareInfo:
    """Blocking (GPU query may take seconds) — run on a worker thread."""
    cpu = cpu_name()
    gpus = gpu_names(timeout)
    arch = native_arch()
    return HardwareInfo(cpu, gpus, arch, npu_likely(cpu, arch), recommend_backend(cpu, gpus, arch))


# -- startup sanity ---------------------------------------------------------------------------

def _long(p: Path) -> str:
    s = str(p)
    if IS_WINDOWS and not s.startswith("\\\\?\\") and len(s) >= 240:
        return "\\\\?\\" + os.path.abspath(s)
    return s


def test_writable(d: Path) -> str:
    try:
        d.mkdir(parents=True, exist_ok=True)
        p = d / (".write-test-" + uuid.uuid4().hex)
        p.write_text("ok", encoding="utf-8")
        p.unlink()
        return f"PASS writable: {d}"
    except OSError as exc:
        return f"FAIL writable: {d} — {exc}"


def test_unicode_and_long_path(root: Path | None = None) -> str:
    import shutil
    base = (root or paths.APP_ROOT) / "PathTests"
    try:
        nested = base / "नमस्ते_音楽_тест" / ("L" * 80) / ("P" * 80)
        os.makedirs(_long(nested), exist_ok=True)
        f = nested / "संगीत_テスト_é.wav.txt"
        with open(_long(f), "w", encoding="utf-8") as fh:
            fh.write("LemmingsStudio path test")
        with open(_long(f), encoding="utf-8") as fh:
            ok = fh.read() == "LemmingsStudio path test"
        shutil.rmtree(_long(base), ignore_errors=True)
        return "PASS Unicode/long path I/O" if ok else "FAIL Unicode/long path content mismatch"
    except OSError as exc:
        return f"WARN Unicode/long path I/O: {exc}"


def long_paths_enabled() -> bool | None:
    if not IS_WINDOWS:
        return None
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as k:
            return bool(winreg.QueryValueEx(k, "LongPathsEnabled")[0])
    except OSError:
        return None


def startup_sanity_report(dirs: Iterable[Path] | None = None, root: Path | None = None) -> str:
    lines = ["Startup sanity report:"]
    paths.ensure_dirs()
    for d in dirs if dirs is not None else (paths.APP_ROOT, paths.AUTOSAVES, paths.LOGS, paths.DIAGNOSTICS,
                                            paths.PROJECTS, paths.RECORDINGS, paths.RENDERS, paths.SPLICE_CACHE):
        lines.append(test_writable(Path(d)))
    lines.append(test_unicode_and_long_path(root))
    try:
        import pedalboard  # noqa: F401
        lines.append("PASS pedalboard VST3 host available")
    except Exception:
        lines.append("WARN pedalboard not available — VST3 plug-ins are listed but cannot be hosted")
    try:
        import sounddevice  # noqa: F401
        lines.append("PASS PortAudio (sounddevice) available")
    except Exception as exc:
        lines.append(f"FAIL PortAudio (sounddevice) unavailable: {exc}")
    from ..audio.fileio import find_ffmpeg
    lines.append("PASS bundled ffmpeg present" if find_ffmpeg() else "WARN bundled ffmpeg not found beside app")
    if is_emulated():
        lines.append("INFO running x64 build under emulation on ARM64 Windows")
    return "\n".join(lines)


# -- diagnostics bundle -------------------------------------------------------------------------

def _fmt_num(v: float) -> str:
    """.NET ``0.##`` formatting."""
    return f"{v:.2f}".rstrip("0").rstrip(".")


def system_text(project: Any = None, project_path: str | None = None, extra: dict[str, str] | None = None) -> str:
    from .platform import detect_primary_refresh_rate
    try:
        from .. import __version__ as ver
    except Exception:
        ver = "?"
    lines = [
        f"UTC: {_dt.datetime.now(_dt.timezone.utc).isoformat()}",
        f"App version: {ver}",
        f"OS: {platform.platform()} ({platform.version()})",
        f"64-bit process: {struct.calcsize('P') == 8}",
        f"Architecture: {process_arch()} native={native_arch()}{' (emulated)' if is_emulated() else ''}",
        f"Runtime: Python {sys.version.split()[0]} {'frozen' if getattr(sys, 'frozen', False) else 'source'}",
        f"App base: {Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[2]}",
        f"Project path: {project_path or '(unsaved)'}",
    ]
    if project is not None:
        lines.append(f"Project: {getattr(project, 'name', '?')}, {len(getattr(project, 'tracks', []))} tracks, "
                     f"{_fmt_num(float(getattr(project, 'tempo', 0)))} BPM")
    lines.append(f"Refresh: {detect_primary_refresh_rate(60)} Hz")
    try:
        import pedalboard
        lines.append(f"VST3 host: pedalboard {pedalboard.__version__}")
    except Exception:
        lines.append("VST3 host: pedalboard not available")
    for k, v in (extra or {}).items():
        lines.append(f"{k}: {v}")
    return "\n".join(lines) + "\n"


def basic_project_health(project: Any) -> str:
    """Fallback health summary when the app doesn't pass its own audit text."""
    if project is None:
        return "No project loaded.\n"
    out = [f"Project health: {getattr(project, 'name', '?')}"]
    missing_src = 0
    missing_plugins = []
    clips = 0
    for t in getattr(project, "tracks", []):
        for c in getattr(t, "audio_clips", []):
            clips += 1
            src = getattr(c, "source_url", None)
            if src and not os.path.exists(src) and len(getattr(c, "samples", [])) == 0:
                missing_src += 1
        for s in getattr(t, "external_plugin_slots", []):
            if getattr(s, "path", None) and not os.path.exists(s.path):
                missing_plugins.append(f"{t.name}: {s.name} ({s.path})")
    out.append(f"Tracks: {len(getattr(project, 'tracks', []))}, audio clips: {clips}")
    out.append(f"Audio clips with missing, unloaded sources: {missing_src}")
    out.append(f"Missing plug-ins: {len(missing_plugins)}")
    out += ["  - " + m for m in missing_plugins]
    return "\n".join(out) + "\n"


def create_bundle(project: Any = None, project_path: str | None = None, recent_log_lines: Iterable[str] | None = None,
                  health_summary: str | None = None, out_dir: Path | None = None,
                  extra_files: dict[str, str | bytes] | None = None, extra_system: dict[str, str] | None = None,
                  include_sanity: bool = True) -> Path:
    """Write ``LemmingsStudio-Diagnostics-{yyyyMMdd_HHmmss}.zip`` into ``paths.DIAGNOSTICS``."""
    from ..audio.fileio import app_dir
    if recent_log_lines is None:
        from .logging_setup import tail
        recent_log_lines = tail(2000)
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_dir = out_dir or paths.DIAGNOSTICS
    out_dir.mkdir(parents=True, exist_ok=True)
    zpath = out_dir / f"LemmingsStudio-Diagnostics-{stamp}.zip"
    if zpath.exists():
        zpath.unlink()
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("system.txt", system_text(project, project_path, extra_system))
        z.writestr("recent-log.txt", "\n".join(list(recent_log_lines)[-2000:]) + "\n")
        z.writestr("project-health.txt", health_summary if health_summary is not None else basic_project_health(project))
        if include_sanity:
            z.writestr("startup-sanity.txt", startup_sanity_report())
        manifest = app_dir() / "windows-build-manifest.json"
        if manifest.is_file():
            z.write(manifest, "windows-build-manifest.json")
        for name, data in (extra_files or {}).items():
            z.writestr(name, data)
    return zpath
