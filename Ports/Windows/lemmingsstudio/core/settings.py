"""Persistent preferences (UserDefaults equivalent) stored as JSON in APP_ROOT.

Keys and defaults match the macOS UserDefaults keys so the spec/behaviour is
shared. `Settings.get(key)` returns the stored value or the default.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from . import paths

DEFAULTS: dict[str, Any] = {
    # Appearance / shell
    "visualTheme": "Liquid Glass",
    "launchFullscreenEnabled": True,
    "LemmingsStudio.ActiveWorkspace": "Session",
    "hasSeenProjectSetup": False,
    # DAW behaviour
    "metronomeEnabled": True,
    "countInEnabled": True,
    "countInBeats": 4,
    "snapToGridEnabled": True,
    "gridSubdivisionBeats": 0.25,
    "recordQuantizationEnabled": True,
    "recordQuantizationBeats": 0.25,
    "autoWarpImportedAudio": True,
    "defaultWarpMode": "Beat",
    "multiArmEnabled": True,
    "multiSoloEnabled": True,
    "multiMuteEnabled": True,
    "exportIncludesMetronome": False,
    "autosaveIntervalSeconds": 60,
    # Audio
    "audioDriverName": "Windows WASAPI",
    "audioOutputDevice": "System Default",
    "audioInputDevice": "System Default",
    "audioInputDeviceUID": "__lemmings_system_default_input__",
    "preferredSampleRate": 44100.0,
    "preferredBufferSize": 512,
    "masterVolume": 1.0,
    # MIDI
    "midiInputEnabled": True,
    "midiMonitorEnabled": True,
    "midiInputFilter": [],
    "midiMappings": [],
    "mpeMode": "Pitch Bend",
    "mpePitchBendRange": 48,
    "mpeMasterChannel": 0,
    "mpeMemberChannelStart": 1,
    "mpeMemberChannelEnd": 15,
    "mpeMapCC74ToTimbre": True,
    "mpePressureEnabled": True,
    "drumPadPreset": "General MIDI / ATOM",
    "drumPadTranspose": 0,
    "drumPadCustomMapText": "",
    # Plug-ins / library
    "pluginScanFoldersText": "",
    "pluginCache": [],
    "userLibraryFolder": "",
    # Splice
    "spliceMCPURL": "https://mcp.splice.com/mcp",
    "spliceBearerToken": "",
    "spliceDownloadDirectory": str(paths.DEFAULT_SPLICE_DIR),
    "spliceLastAuthURL": "https://splice.com/tools/mcp-server",
    "spliceOAuthClientID": "",
    "spliceOAuthAuthorizationServer": "https://mcp.splice.com",
    "spliceOAuthAuthURL": "",
    "spliceOAuthTokenURL": "",
    "spliceOAuthRegistrationURL": "",
    "spliceOAuthRedirectURI": "",
    "spliceOAuthScope": "openid profile email offline_access",
    "spliceRefreshToken": "",
    # AI
    "aiBackend": "Local (Ollama)",
    "ollamaModelTag": "",
    "ollamaChatModelTag": "",
    "ollamaModelsDir": "",
    # Voice / Discord
    "voiceAIOutputFolder": "",
    "discordApplicationID": "1518760745016365098",
    "discordRPCEnabled": True,
    # Stems
    "stemBackend": "auto",
    "stemPython": "",
    # Recent files
    "recentProjects": [],
}


class Settings:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else paths.SETTINGS_FILE
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {}
        self.load()

    def load(self) -> None:
        with self._lock:
            try:
                self._data = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(self._data, dict):
                    self._data = {}
            except (OSError, ValueError):
                self._data = {}

    def save(self) -> None:
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError:
                pass

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            if key in self._data:
                return self._data[key]
        if default is not None:
            return default
        return DEFAULTS.get(key)

    def set(self, key: str, value: Any, persist: bool = True) -> None:
        with self._lock:
            self._data[key] = value
        if persist:
            self.save()

    def update(self, values: dict[str, Any]) -> None:
        with self._lock:
            self._data.update(values)
        self.save()

    def remove(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)
        self.save()

    # Convenience typed getters
    def bool(self, key: str) -> bool:
        return bool(self.get(key))

    def float(self, key: str) -> float:
        try:
            return float(self.get(key))
        except (TypeError, ValueError):
            return float(DEFAULTS.get(key) or 0.0)

    def int(self, key: str) -> int:
        try:
            return int(self.get(key))
        except (TypeError, ValueError):
            return int(DEFAULTS.get(key) or 0)

    def str(self, key: str) -> str:
        v = self.get(key)
        return "" if v is None else str(v)
