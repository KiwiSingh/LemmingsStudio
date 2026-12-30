"""Windows platform services (pure Python; Windows-only calls are guarded).

* :func:`detect_primary_refresh_rate` / :func:`nearest_supported` — port of
  legacy-csharp DisplayRefreshRateDetector.cs (EnumDisplaySettingsW ``dmDisplayFrequency``),
  used to pick the MagmaVancePreSplash_{60,75,90,120,144,165,240}.mp4 variant.
* :func:`file_association_status` — is ``.lemmingsproject`` registered to us?
* :func:`set_app_user_model_id` — taskbar grouping / toast identity.
* :class:`SingleInstanceGuard` — named mutex on Windows, lock file elsewhere.
* :func:`reveal_in_explorer`, :func:`safe_startfile` — shell helpers.
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"
SUPPORTED_REFRESH_RATES = (60, 75, 90, 120, 144, 165, 240)
APP_USER_MODEL_ID = "MagmaVance.LemmingsStudio"
PROJECT_EXT = ".lemmingsproject"
ENUM_CURRENT_SETTINGS = -1


class DEVMODEW(ctypes.Structure):
    """Display-device flavour of DEVMODEW (the union is laid out as position/orientation)."""

    _fields_ = [
        ("dmDeviceName", ctypes.c_wchar * 32),
        ("dmSpecVersion", ctypes.c_ushort),
        ("dmDriverVersion", ctypes.c_ushort),
        ("dmSize", ctypes.c_ushort),
        ("dmDriverExtra", ctypes.c_ushort),
        ("dmFields", ctypes.c_uint32),
        ("dmPositionX", ctypes.c_int32),
        ("dmPositionY", ctypes.c_int32),
        ("dmDisplayOrientation", ctypes.c_uint32),
        ("dmDisplayFixedOutput", ctypes.c_uint32),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", ctypes.c_wchar * 32),
        ("dmLogPixels", ctypes.c_ushort),
        ("dmBitsPerPel", ctypes.c_uint32),
        ("dmPelsWidth", ctypes.c_uint32),
        ("dmPelsHeight", ctypes.c_uint32),
        ("dmDisplayFlags", ctypes.c_uint32),
        ("dmDisplayFrequency", ctypes.c_uint32),
        ("dmICMMethod", ctypes.c_uint32),
        ("dmICMIntent", ctypes.c_uint32),
        ("dmMediaType", ctypes.c_uint32),
        ("dmDitherType", ctypes.c_uint32),
        ("dmReserved1", ctypes.c_uint32),
        ("dmReserved2", ctypes.c_uint32),
        ("dmPanningWidth", ctypes.c_uint32),
        ("dmPanningHeight", ctypes.c_uint32),
    ]


# -- refresh rate ----------------------------------------------------------------------

def detect_primary_refresh_rate(fallback: int = 60) -> int:
    """Current refresh rate of the primary display (23–500 Hz accepted, else ``fallback``)."""
    if not IS_WINDOWS:
        return fallback
    try:
        mode = DEVMODEW()
        mode.dmSize = ctypes.sizeof(DEVMODEW)
        if ctypes.windll.user32.EnumDisplaySettingsW(None, ENUM_CURRENT_SETTINGS, ctypes.byref(mode)):
            hz = int(mode.dmDisplayFrequency)
            if 23 <= hz <= 500:
                return hz
    except Exception:
        pass
    return fallback


def nearest_supported(detected: int, supported: Iterable[int] = SUPPORTED_REFRESH_RATES, fallback: int = 60) -> int:
    """Closest supported rate; ties go to the lower rate (C# ``OrderBy(|v-d|).ThenBy(v)``)."""
    values = sorted({int(v) for v in supported if int(v) > 0})
    if not values:
        return fallback
    return min(values, key=lambda v: (abs(v - detected), v))


def presplash_refresh_rate(fallback: int = 60) -> int:
    return nearest_supported(detect_primary_refresh_rate(fallback), SUPPORTED_REFRESH_RATES, fallback)


# -- AppUserModelID ----------------------------------------------------------------------

def set_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Call before creating any window so the taskbar groups/pins correctly."""
    if not IS_WINDOWS:
        return False
    try:
        return ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(ctypes.c_wchar_p(app_id)) == 0
    except Exception:
        return False


# -- file association ----------------------------------------------------------------------

def file_association_status(ext: str = PROJECT_EXT, exe_hint: str | None = None) -> dict[str, object]:
    """Report how ``ext`` is registered (HKCU/HKCR). Read-only; the installer owns writes.

    Returns ``{"registered": bool, "progid": str, "command": str, "points_to_us": bool}``.
    """
    out: dict[str, object] = {"registered": False, "progid": "", "command": "", "points_to_us": False}
    if not IS_WINDOWS:
        return out
    try:
        import winreg
    except ImportError:
        return out
    progid = ""
    for hive, base in ((winreg.HKEY_CURRENT_USER, r"Software\Classes"), (winreg.HKEY_CLASSES_ROOT, "")):
        try:
            with winreg.OpenKey(hive, f"{base}\\{ext}" if base else ext) as k:
                progid = str(winreg.QueryValueEx(k, "")[0] or "")
                if progid:
                    break
        except OSError:
            continue
    if not progid:
        return out
    out["registered"] = True
    out["progid"] = progid
    cmd = ""
    for hive, base in ((winreg.HKEY_CURRENT_USER, r"Software\Classes"), (winreg.HKEY_CLASSES_ROOT, "")):
        sub = f"{progid}\\shell\\open\\command"
        try:
            with winreg.OpenKey(hive, f"{base}\\{sub}" if base else sub) as k:
                cmd = str(winreg.QueryValueEx(k, "")[0] or "")
                if cmd:
                    break
        except OSError:
            continue
    out["command"] = cmd
    exe = (exe_hint or sys.executable).lower()
    out["points_to_us"] = bool(cmd) and (exe in cmd.lower() or "lemmingsstudio" in cmd.lower())
    return out


# -- single instance -----------------------------------------------------------------------

class SingleInstanceGuard:
    """``acquire()`` → True if we are the first instance. Keep the object alive for the app lifetime."""

    def __init__(self, name: str = "Local\\MagmaVance.LemmingsStudio.SingleInstance", lock_dir: Path | None = None):
        self.name = name
        self._handle = None
        self._fh = None
        self._lock_path = (lock_dir or Path(os.environ.get("TEMP") or "/tmp")) / "LemmingsStudio.instance.lock"

    def acquire(self) -> bool:
        if IS_WINDOWS:
            try:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CreateMutexW.restype = ctypes.c_void_p
                k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
                self._handle = k32.CreateMutexW(None, False, self.name)
                return bool(self._handle) and ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
            except Exception:
                return True
        try:
            import fcntl
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(self._lock_path, "a+")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except (OSError, ImportError):
            return False

    def release(self) -> None:
        if self._handle and IS_WINDOWS:
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:
                pass
            self._handle = None
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


# -- shell helpers --------------------------------------------------------------------------

def reveal_in_explorer(path: str | os.PathLike) -> bool:
    """Open Explorer with ``path`` selected (or the folder itself)."""
    p = Path(path)
    try:
        if IS_WINDOWS:
            if p.is_file():
                subprocess.Popen(["explorer.exe", f"/select,{p}"])
            else:
                subprocess.Popen(["explorer.exe", str(p if p.exists() else p.parent)])
            return True
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        subprocess.Popen([opener, str(p if p.is_dir() else p.parent)], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return True
    except OSError as exc:
        log.warning("reveal failed for %s: %s", p, exc)
        return False


def safe_startfile(target: str | os.PathLike, operation: str | None = None) -> tuple[bool, str]:
    """``os.startfile`` that never raises. Returns (ok, error message)."""
    t = str(target)
    try:
        if IS_WINDOWS:
            if operation:
                os.startfile(t, operation)  # type: ignore[attr-defined]
            else:
                os.startfile(t)  # type: ignore[attr-defined]
        else:
            opener = "open" if sys.platform == "darwin" else "xdg-open"
            subprocess.Popen([opener, t], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, ""
    except OSError as exc:
        return False, str(exc)
