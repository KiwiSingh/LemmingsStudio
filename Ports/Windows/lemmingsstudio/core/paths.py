"""Well-known folders (Windows layout from the C# AppPaths; XDG-ish fallback elsewhere)."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def _local_appdata() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base)
    return Path.home() / ".local" / "share"


def _documents() -> Path:
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
            # CSIDL_PERSONAL = 5
            if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / "Documents"


def _music() -> Path:
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
            # CSIDL_MYMUSIC = 13
            if ctypes.windll.shell32.SHGetFolderPathW(None, 13, None, 0, buf) == 0 and buf.value:
                return Path(buf.value)
        except Exception:
            pass
    return Path.home() / "Music"


APP_ROOT = Path(os.environ.get("LEMMINGS_APPDATA_DIR") or (_local_appdata() / "MagmaVance" / "LemmingsStudio"))
AUTOSAVES = APP_ROOT / "Autosaves"
LOGS = APP_ROOT / "Logs"
DIAGNOSTICS = APP_ROOT / "Diagnostics"
CACHE = APP_ROOT / "Cache"
SETTINGS_FILE = APP_ROOT / "settings.json"

DOCUMENTS = _documents() / "LemmingsStudio"
PROJECTS = DOCUMENTS / "Projects"
RECORDINGS = DOCUMENTS / "Recordings"
RENDERS = DOCUMENTS / "Renders"
SPLICE_CACHE = DOCUMENTS / "SpliceCache"

MUSIC_ROOT = _music() / "Lemmings Studio"
DEFAULT_USER_LIBRARY = MUSIC_ROOT / "User Library"
DEFAULT_SPLICE_DIR = MUSIC_ROOT / "Splice"
VOICE_CAPTURES = MUSIC_ROOT / "Voice Captures"
VOICE_RENDERS = MUSIC_ROOT / "Voice Renders"
SOUND_DESIGNS = _music() / "LemmingsStudio" / "Sound Designs"


def ensure_dirs() -> None:
    for p in (APP_ROOT, AUTOSAVES, LOGS, DIAGNOSTICS, CACHE, PROJECTS, RECORDINGS, RENDERS, SPLICE_CACHE):
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def assets_dir() -> Path:
    """Bundled assets: <package>/assets (dev) or sys._MEIPASS/lemmingsstudio/assets (frozen)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "lemmingsstudio" / "assets"
    return Path(__file__).resolve().parents[1] / "assets"


def asset(name: str) -> Path:
    return assets_dir() / name
