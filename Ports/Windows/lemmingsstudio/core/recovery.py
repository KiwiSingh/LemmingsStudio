"""Crash-recovery autosaves. Port of legacy-csharp ``ProjectRecoveryService.cs``.

Autosave path: ``%LOCALAPPDATA%\\MagmaVance\\LemmingsStudio\\Autosaves\\{key}.recovery.lemmingsproject``
where ``key`` = first 10 bytes of SHA-256(UTF-8(upper(projectPath or projectName)))
as lowercase hex, plus a sidecar ``.meta.json`` with
``{OriginalProjectPath, ProjectName, SavedUtc, SessionId}``.

The periodic timer is owned by the app (Settings ``autosaveIntervalSeconds``).
Threading: encoding the project walks the mutable model, so call
:meth:`ProjectRecoveryService.autosave` on the UI thread, or call
:func:`lemmingsstudio.core.project_io.encode_project` on the UI thread and hand the
text to :meth:`autosave_text` on a worker thread (the file write is the slow part).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import paths

SUFFIX = ".recovery.lemmingsproject"
META_SUFFIX = ".meta.json"


def stable_key(text: str) -> str:
    """C# ``StableKey``: SHA-256 of upper-cased UTF-8, first 10 bytes, lower hex (20 chars)."""
    return hashlib.sha256(text.upper().encode("utf-8")).digest()[:10].hex()


def _utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _iso(dt: _dt.datetime) -> str:
    return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso(s: Any) -> _dt.datetime | None:
    if not isinstance(s, str) or not s:
        return None
    t = s.strip().replace("Z", "+00:00")
    if "." in t:  # .NET writes 7 fractional digits; Python accepts at most 6
        head, _, rest = t.partition(".")
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        t = f"{head}.{frac[:6]}{tz}"
    try:
        dt = _dt.datetime.fromisoformat(t)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=_dt.timezone.utc)


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".lemmings-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass(frozen=True)
class RecoveryCandidate:
    recovery_path: str
    original_project_path: str | None
    project_name: str
    saved_utc: _dt.datetime
    session_id: str = ""


class ProjectRecoveryService:
    def __init__(self, autosave_dir: Path | str | None = None):
        self.autosave_dir = Path(autosave_dir) if autosave_dir else paths.AUTOSAVES
        self.session_id = uuid.uuid4().hex
        self.last_autosave_utc: _dt.datetime | None = None
        self._dirty = False
        self._gate = threading.Lock()

    # dirty tracking (C# MarkDirty/MarkClean/IsDirty)
    def mark_dirty(self) -> None:
        self._dirty = True

    def mark_clean(self) -> None:
        self._dirty = False

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    def recovery_path(self, project_path: str | None, project_name: str) -> Path:
        return self.autosave_dir / (stable_key(project_path or project_name) + SUFFIX)

    def autosave(self, project: Any, project_path: str | None) -> Path:
        """Encode (must be on the UI thread) and write the recovery file + sidecar."""
        from .project_io import encode_project
        return self.autosave_text(encode_project(project), getattr(project, "name", "Untitled"), project_path)

    def autosave_text(self, encoded: str, project_name: str, project_path: str | None) -> Path:
        with self._gate:
            path = self.recovery_path(project_path, project_name)
            _atomic_write(path, encoded)
            now = _utc_now()
            meta = {"OriginalProjectPath": project_path, "ProjectName": project_name or "Untitled",
                    "SavedUtc": _iso(now), "SessionId": self.session_id}
            Path(str(path) + META_SUFFIX).write_text(json.dumps(meta, indent=2), encoding="utf-8")
            self.last_autosave_utc = now
            self._dirty = False
            return path

    def delete_recovery(self, project_path: str | None, project_name: str) -> None:
        """Call after a successful explicit save."""
        p = self.recovery_path(project_path, project_name)
        for f in (p, Path(str(p) + META_SUFFIX)):
            try:
                f.unlink()
            except OSError:
                pass

    def find_newest_recovery(self, exclude_current_session: bool = True) -> RecoveryCandidate | None:
        return find_newest_recovery(self.autosave_dir, self.session_id if exclude_current_session else None)


def find_newest_recovery(autosave_dir: Path | str | None = None,
                         exclude_session: str | None = None) -> RecoveryCandidate | None:
    d = Path(autosave_dir) if autosave_dir else paths.AUTOSAVES
    try:
        files = [f for f in d.iterdir() if f.name.endswith(SUFFIX) and f.is_file()]
    except OSError:
        return None
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    for f in files:
        try:
            meta: dict[str, Any] = {}
            mp = Path(str(f) + META_SUFFIX)
            if mp.exists():
                meta = json.loads(mp.read_text(encoding="utf-8")) or {}
            sid = str(meta.get("SessionId") or "")
            if exclude_session and sid == exclude_session:
                continue
            saved = _parse_iso(meta.get("SavedUtc")) or _dt.datetime.fromtimestamp(f.stat().st_mtime,
                                                                                    _dt.timezone.utc)
            name = meta.get("ProjectName") or f.name[: -len(SUFFIX)]
            return RecoveryCandidate(str(f), meta.get("OriginalProjectPath"), str(name), saved, sid)
        except (OSError, ValueError):
            continue
    return None
