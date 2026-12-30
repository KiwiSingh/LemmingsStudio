# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for LemmingsStudio (Windows, one-folder build).
# Invoked by build.ps1:  pyinstaller --noconfirm --distpath <dist> --workpath <work> build\LemmingsStudio.spec
import os
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
PKG = ROOT / "lemmingsstudio"

hidden = collect_submodules("lemmingsstudio")
hidden += collect_submodules("numba") + collect_submodules("llvmlite")
hidden += ["sounddevice", "soundfile", "mido", "mido.backends.rtmidi", "scipy.signal", "scipy._lib.messagestream"]

binaries = []
binaries += collect_dynamic_libs("llvmlite")
binaries += collect_dynamic_libs("sounddevice")      # PortAudio DLL (_sounddevice_data)
binaries += collect_dynamic_libs("soundfile")        # libsndfile DLL (_soundfile_data)

datas = [(str(PKG / "assets"), "lemmingsstudio/assets")]
datas += collect_data_files("numba")
for extra in ("scripts",):
    p = ROOT / extra
    if p.exists():
        datas.append((str(p), extra))

try:  # pedalboard is absent on native ARM64 builds (no wheel) — VST3 hosting then degrades gracefully.
    import pedalboard  # noqa: F401
    hidden += collect_submodules("pedalboard")
    binaries += collect_dynamic_libs("pedalboard")
    datas += collect_data_files("pedalboard")
except ImportError:
    pass

ffmpeg = os.environ.get("LEMMINGS_BUNDLE_FFMPEG")
if ffmpeg and Path(ffmpeg).is_file():
    binaries.append((ffmpeg, "."))

a = Analysis(
    [str(ROOT / "build" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "matplotlib", "IPython", "pytest", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets",
              "PySide6.Qt3DCore", "PySide6.QtQuick3D", "PySide6.QtCharts", "PySide6.QtDataVisualization",
              "PySide6.QtMultimedia", "PySide6.QtPdf", "PySide6.QtQml", "PySide6.QtQuick"],
    noarchive=False,
)
pyz = PYZ(a.pure)
icon = str(PKG / "assets" / "LemmingsStudio.ico")
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="LemmingsStudio", console=False, icon=icon,
          version=str(ROOT / "build" / "version_info.txt") if (ROOT / "build" / "version_info.txt").exists() else None,
          disable_windowed_traceback=False, upx=False)
# A console twin for headless validation:  LemmingsStudioCLI.exe --self-test
exe_cli = EXE(pyz, a.scripts, [], exclude_binaries=True, name="LemmingsStudioCLI", console=True, icon=icon,
              upx=False)
coll = COLLECT(exe, exe_cli, a.binaries, a.datas, strip=False, upx=False, name="LemmingsStudio")
