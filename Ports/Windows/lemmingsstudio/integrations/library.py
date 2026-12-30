"""User sample library: scanner, cache, folder buckets and previews.

Port of the macOS User Library (App/App.swift: ``UserLibraryItem``,
``classifyUserLibraryAudioCandidate``, ``userLibrarySignature``,
``scanUserLibrary``, ``previewUserLibraryItem``, ``previewMIDIUserLibraryItem``;
Views/ProDAWShell.swift: ``UserSamplesBrowserView.folderBuckets``) with tempo
hints from Integration/BootstrapSupport.swift (``detectTempoHint``).

Differences from macOS:
* The cache signature is SHA-256 (hex) instead of Swift's per-process-seeded
  ``Hasher`` — the Swift value is not stable across launches, which made the
  "unchanged" fast path never hit; this restores its intent.
* The cache lives at ``paths.CACHE / "UserLibraryIndex.json"``; item paths are
  stored as plain filesystem paths and ``scannedAt`` as Unix seconds.

Threading: :class:`UserLibraryScanner` runs on its own worker thread and reports
through ``on_update(items | None, status, in_progress)`` ON THAT WORKER THREAD.
``items`` is the full sorted list to show (None = keep current list, only the
status changed). Preview callbacks likewise fire on preview threads.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import logging
import os
import re
import stat
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np

from ..audio import fileio
from ..core import paths

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = {"wav", "wave", "aif", "aiff", "mp3", "m4a", "flac", "ape", "caf", "ogg"}
MIDI_EXTENSIONS = {"mid", "midi"}
BATCH_SIZE = 48

LOOP_TOKENS = ["loop", "loops", "_lp", "-lp", " lp", "bpm", "groove", "rhythm", "riff", "phrase", "melody", "chord",
               "toploop", "top_loop", "drumloop", "drum_loop", "bhangra"]
ONE_SHOT_TOKENS = ["one shot", "one-shot", "oneshot", "one_shot", "kick", "snare", "clap", "rim", "snap", "hat",
                   "hihat", "hi-hat", "crash", "ride", "tom", "hit", "stab", "foley", "impact"]

_BPM_RE = re.compile(r"([0-9]{2,3})(?:\s|-|_)?bpm")

STATUS_INITIAL = "Choose a User Library folder to scan one-shots, loops, and MIDIs."
STATUS_NO_FOLDER = "Choose a User Library folder first."
PREVIEW_READY = "Preview ready. Drag samples/MIDI into Arrangement or onto a track."


class UserLibraryMediaKind(str, Enum):
    oneShot = "One-shots"
    loop = "Loops"
    midi = "MIDI"


@dataclass
class UserLibraryItem:
    path: str
    kind: UserLibraryMediaKind
    detected_tempo: float | None = None
    file_size: int = 0
    modified_at: float = 0.0
    id: uuid.UUID = field(default_factory=uuid.uuid4)

    @property
    def name(self) -> str:
        return Path(self.path).stem

    @property
    def folder(self) -> str:
        return os.path.dirname(self.path)

    def to_json(self) -> dict[str, Any]:
        return {"id": str(self.id), "name": self.name, "url": self.path, "kind": self.kind.value,
                "detectedTempo": self.detected_tempo, "fileSize": self.file_size, "modifiedAt": self.modified_at}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "UserLibraryItem | None":
        try:
            try:
                iid = uuid.UUID(str(d.get("id")))
            except ValueError:
                iid = uuid.uuid4()
            return cls(str(d["url"]), UserLibraryMediaKind(d["kind"]), d.get("detectedTempo"),
                       int(d.get("fileSize", 0)), float(d.get("modifiedAt", 0.0)), iid)
        except (KeyError, ValueError, TypeError):
            return None


@dataclass(frozen=True)
class FileCandidate:
    path: str
    ext: str
    file_size: int
    modified_at: float


# -- classification ------------------------------------------------------------------

def bpm_from_filename(name: str) -> float | None:
    m = _BPM_RE.search(name.lower())
    if not m:
        return None
    bpm = float(m.group(1))
    return bpm if 50 <= bpm <= 220 else None


def detect_tempo_hint(path: str) -> float | None:
    """Filename regex (50–220) then WAV LIST/INFO IBPM/TBPM/'BPM ' (40–300).

    The macOS onset fallback is skipped because it receives no samples in the
    library path (``samples: []``) and would always return nil.
    """
    t = bpm_from_filename(os.path.basename(path))
    if t is not None:
        return t
    if path.lower().endswith(".wav"):
        return fileio.read_wav_info_bpm(path)
    return None


def classify_audio(path: str, duration: Callable[[str], float | None] = fileio.duration_seconds
                   ) -> tuple[UserLibraryMediaKind, float | None]:
    stem = Path(path).stem.lower()
    parent = Path(path).parent.name.lower()
    norm = path.replace("\\", "/").lower()
    tempo = detect_tempo_hint(path)
    says_loop = any(t in stem or t in parent or f"/{t}/" in norm for t in LOOP_TOKENS)
    if says_loop or tempo is not None:
        return UserLibraryMediaKind.loop, tempo
    says_one_shot = any(t in stem or t in parent for t in ONE_SHOT_TOKENS)
    secs = duration(path)
    if secs is not None:
        if secs >= 1.5 and not says_one_shot:
            return UserLibraryMediaKind.loop, tempo
        if secs >= 3.0:
            return UserLibraryMediaKind.loop, tempo
    return UserLibraryMediaKind.oneShot, tempo


def build_item(c: FileCandidate) -> UserLibraryItem:
    if c.ext in MIDI_EXTENSIONS:
        return UserLibraryItem(c.path, UserLibraryMediaKind.midi, None, c.file_size, c.modified_at)
    kind, tempo = classify_audio(c.path)
    return UserLibraryItem(c.path, kind, tempo, c.file_size, c.modified_at)


def sort_items(items: Iterable[UserLibraryItem]) -> list[UserLibraryItem]:
    return sorted(items, key=lambda i: (i.folder.casefold(), i.name.casefold()))


def build_items(cands: Iterable[FileCandidate]) -> list[UserLibraryItem]:
    return sort_items(build_item(c) for c in cands)


def counts(items: Iterable[UserLibraryItem]) -> tuple[int, int, int]:
    ones = loops = midis = 0
    for i in items:
        if i.kind is UserLibraryMediaKind.oneShot:
            ones += 1
        elif i.kind is UserLibraryMediaKind.loop:
            loops += 1
        else:
            midis += 1
    return ones, loops, midis


def publish_status(items: list[UserLibraryItem], prefix: str) -> str:
    ones, loops, midis = counts(items)
    return f"{prefix} {len(items)} files — {ones} one-shots, {loops} loops, {midis} MIDIs"


# -- enumeration / signature ------------------------------------------------------------

def _is_hidden(entry: os.DirEntry) -> bool:
    if entry.name.startswith("."):
        return True
    if sys.platform == "win32":
        try:
            attrs = entry.stat(follow_symlinks=False).st_file_attributes  # type: ignore[attr-defined]
            return bool(attrs & stat.FILE_ATTRIBUTE_HIDDEN)  # type: ignore[attr-defined]
        except (OSError, AttributeError):
            return False
    return False


def iter_candidates(root: str, cancelled: Callable[[], bool] = lambda: False) -> Iterable[FileCandidate]:
    """Depth-first walk (hidden files/dirs skipped) yielding audio/MIDI candidates."""
    stack = [root]
    while stack:
        if cancelled():
            return
        d = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name.casefold())
        except OSError:
            continue
        subdirs = []
        for e in entries:
            if _is_hidden(e):
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    subdirs.append(e.path)
                    continue
                if not e.is_file():
                    continue
            except OSError:
                continue
            ext = os.path.splitext(e.name)[1][1:].lower()
            if ext not in AUDIO_EXTENSIONS and ext not in MIDI_EXTENSIONS:
                continue
            try:
                st = e.stat()
                size, mtime = int(st.st_size), float(st.st_mtime)
            except OSError:
                size, mtime = 0, 0.0
            yield FileCandidate(e.path, ext, size, mtime)
        stack.extend(reversed(subdirs))


def signature(cands: Iterable[FileCandidate], root: str) -> str:
    h = hashlib.sha256()
    h.update(os.path.normpath(root).encode("utf-8", "surrogatepass"))
    for c in sorted(cands, key=lambda c: c.path):
        h.update(b"\0")
        h.update(c.path.encode("utf-8", "surrogatepass"))
        h.update(f"\0{c.file_size}\0{int(round(c.modified_at))}".encode())
    return h.hexdigest()


# -- cache -------------------------------------------------------------------------------

def default_cache_path() -> Path:
    return paths.CACHE / "UserLibraryIndex.json"


@dataclass
class CacheEnvelope:
    root_path: str
    signature: str
    scanned_at: float
    items: list[UserLibraryItem]


def load_cache(root: str, cache_path: Path | None = None) -> CacheEnvelope | None:
    p = cache_path or default_cache_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if os.path.normpath(d["rootPath"]) != os.path.normpath(root):
            return None
        items = [i for i in (UserLibraryItem.from_json(x) for x in d.get("items", [])) if i]
        return CacheEnvelope(d["rootPath"], str(d["signature"]), float(d.get("scannedAt", 0)), items)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_cache(env: CacheEnvelope, cache_path: Path | None = None) -> None:
    p = cache_path or default_cache_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"rootPath": env.root_path, "signature": env.signature,
                                   "scannedAt": env.scanned_at, "items": [i.to_json() for i in env.items]}),
                       encoding="utf-8")
        os.replace(tmp, p)
    except OSError as exc:
        log.warning("could not write library cache: %s", exc)


# -- scanner -----------------------------------------------------------------------------

UpdateCallback = Callable[[list[UserLibraryItem] | None, str, bool], None]


class UserLibraryScanner:
    """Background scanner with cache fast-path, progressive batches and cancellation."""

    def __init__(self, on_update: UpdateCallback, cache_path: Path | None = None):
        self.on_update = on_update
        self.cache_path = cache_path
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self.items: list[UserLibraryItem] = []
        self.status = STATUS_INITIAL
        self.in_progress = False

    def _emit(self, items: list[UserLibraryItem] | None, status: str, in_progress: bool) -> None:
        if items is not None:
            self.items = items
        self.status, self.in_progress = status, in_progress
        self.on_update(items, status, in_progress)

    def cancel(self) -> None:
        self._cancel.set()

    def wait(self, timeout: float | None = None) -> None:
        t = self._thread
        if t:
            t.join(timeout)

    def scan(self, root: str, background: bool = True) -> None:
        """Start a scan (cancels any previous one). ``background=False`` runs inline (tests)."""
        self.cancel()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        if not root:
            self._emit(None, STATUS_NO_FOLDER, False)
            return
        root = os.path.normpath(os.path.abspath(root))
        self._cancel = threading.Event()
        cancel = self._cancel
        cached = load_cache(root, self.cache_path)
        if cached and cached.items:
            o, l, m = counts(cached.items)
            self._emit(list(cached.items), f"Loaded cached library — {len(cached.items)} files (checking for "
                                           f"changes in background…) · {o} one-shots, {l} loops, {m} MIDIs",
                       True)
        else:
            self._emit([], "Scanning User Library in background…", True)
        if background:
            self._thread = threading.Thread(target=self._run, args=(root, cached, cancel),
                                            name="LemmingsUserLibraryScan", daemon=True)
            self._thread.start()
        else:
            self._run(root, cached, cancel)

    def _run(self, root: str, cached: CacheEnvelope | None, cancel: threading.Event) -> None:
        try:
            self._scan_worker(root, cached, cancel)
        except Exception as exc:  # never kill the worker silently
            log.exception("user library scan failed")
            if not cancel.is_set():
                self._emit(None, f"⚠️ Could not scan {root} — {exc}", False)

    def _scan_worker(self, root: str, cached: CacheEnvelope | None, cancel: threading.Event) -> None:
        if not os.path.isdir(root):
            self._emit(None, f"⚠️ Could not scan {root}", False)
            return
        cached_sig = cached.signature if cached else None
        progressive = cached_sig is None
        candidates: list[FileCandidate] = []
        live: list[UserLibraryItem] = []
        batch: list[FileCandidate] = []

        def flush(final: bool = False) -> None:
            nonlocal batch
            if not progressive or not batch:
                return
            cur, batch = batch, []
            live.extend(build_items(cur))
            self._emit(sort_items(live), publish_status(live, "Scanned" if final else "Scanning… found"),
                       not final)

        for c in iter_candidates(root, cancel.is_set):
            if cancel.is_set():
                return
            candidates.append(c)
            if progressive:
                batch.append(c)
                if len(batch) >= BATCH_SIZE:
                    flush()
            elif len(candidates) % 256 == 0:
                self._emit(None, f"Checking User Library for changes… {len(candidates)} files seen", True)
        if cancel.is_set():
            return
        sig = signature(candidates, root)
        if not progressive and cached is not None and cached_sig == sig:
            self._emit(list(cached.items), f"User Library unchanged — using cached index "
                                           f"({len(cached.items)} files).", False)
            return
        if progressive:
            flush(final=True)
            items = sort_items(live)
            save_cache(CacheEnvelope(root, sig, time.time(), items), self.cache_path)
            self._emit(items, publish_status(items, "Scanned"), False)
            return
        self._emit([], f"Library changed — indexing {len(candidates)} files in background…", True)
        indexed: list[UserLibraryItem] = []
        for i in range(0, len(candidates), BATCH_SIZE):
            if cancel.is_set():
                return
            chunk = candidates[i:i + BATCH_SIZE]
            indexed.extend(build_items(chunk))
            if len(chunk) == BATCH_SIZE:
                self._emit(sort_items(indexed), publish_status(indexed, "Indexing… found"), True)
        items = sort_items(indexed)
        save_cache(CacheEnvelope(root, sig, time.time(), items), self.cache_path)
        self._emit(items, publish_status(items, "Scanned"), False)


# -- folder buckets (browser UI) -----------------------------------------------------------

ROOT_KEY = "__root__"


@dataclass
class FolderBucket:
    id: str
    title: str
    subtitle: str
    depth: int
    items: list[UserLibraryItem]


def folder_key(item: UserLibraryItem, root: str | None) -> str:
    parent = os.path.normpath(item.folder)
    if not root:
        return parent
    r = os.path.normpath(root)
    if os.path.normcase(parent) == os.path.normcase(r):
        return ROOT_KEY
    prefix = os.path.normcase(r.rstrip("\\/") + os.sep)
    if not os.path.normcase(parent + os.sep).startswith(prefix):
        return parent
    rel = parent[len(r.rstrip("\\/")) + 1:].replace("\\", "/").strip("/")
    return rel or ROOT_KEY


def filter_items(items: Iterable[UserLibraryItem], kind: UserLibraryMediaKind | None, search: str = "",
                 root: str | None = None) -> list[UserLibraryItem]:
    s = search.casefold()
    out = []
    for i in items:
        if kind is not None and i.kind is not kind:
            continue
        if s and s not in i.name.casefold() and s not in folder_key(i, root).casefold():
            continue
        out.append(i)
    return out


def folder_buckets(items: Iterable[UserLibraryItem], root: str | None) -> list[FolderBucket]:
    """Group by folder relative to ``root``; "Library Root" first, then case-insensitive title."""
    groups: dict[str, list[UserLibraryItem]] = {}
    for i in items:
        groups.setdefault(folder_key(i, root), []).append(i)
    out = []
    for key, its in groups.items():
        srt = sorted(its, key=lambda x: x.name.casefold())
        if key == ROOT_KEY:
            title, depth = "Library Root", 0
            subtitle = Path(root).name if root else "Choose a folder"
        else:
            title, depth = key, len([p for p in key.split("/") if p]) - 1
            subtitle = f"Folder · {len(srt)} item{'' if len(srt) == 1 else 's'}"
        out.append(FolderBucket(key, title, subtitle, depth, srt))
    out.sort(key=lambda b: (b.id != ROOT_KEY, b.title.casefold()))
    return out


# -- previews ------------------------------------------------------------------------------

class AudioPreviewPlayer:
    """Non-blocking one-file preview through sounddevice (``AVAudioPlayer`` equivalent).

    ``play`` decodes on a worker thread then starts an ``sd.OutputStream``;
    ``on_status(str)`` fires on that worker / the PortAudio finished callback.
    """

    def __init__(self, on_status: Callable[[str], None] | None = None, device: Any = None):
        self.on_status = on_status
        self.device = device
        self._stream: Any = None
        self._lock = threading.Lock()
        self._gen = 0
        self.status = PREVIEW_READY

    def _set(self, s: str) -> None:
        self.status = s
        if self.on_status:
            try:
                self.on_status(s)
            except Exception:
                log.exception("preview status callback failed")

    def play(self, path: str, gain: float = 1.0) -> None:
        self.stop(silent=True)
        with self._lock:
            self._gen += 1
            gen = self._gen
        name = Path(path).stem
        threading.Thread(target=self._start, args=(path, name, gen, gain), daemon=True,
                         name="LemmingsPreviewDecode").start()

    def _start(self, path: str, name: str, gen: int, gain: float) -> None:
        try:
            import sounddevice as sd
            data, sr = fileio.read_audio(path)
            if data.ndim == 1:
                data = data[:, None]
            if data.shape[1] > 2:
                data = data[:, :2]
            dev_sr = sr
            try:
                info = sd.query_devices(self.device, "output")
                dev_sr = float(info["default_samplerate"]) or sr
                max_ch = int(info["max_output_channels"]) or 2
            except Exception:
                max_ch = 2
            if abs(dev_sr - sr) >= 1:
                data = np.stack(
                    [fileio.resample_linear(data[:, c], sr, dev_sr) for c in range(data.shape[1])], axis=1)
            ch = min(max_ch, 2) if data.shape[1] >= 2 else 1
            data = (data[:, :ch] * gain).astype("float32")
            pos = [0]

            def cb(out, frames, _t, _s):
                a = pos[0]
                chunk = data[a:a + frames]
                out[:len(chunk)] = chunk
                out[len(chunk):] = 0
                pos[0] = a + frames
                if len(chunk) < frames:
                    raise sd.CallbackStop

            def finished():
                with self._lock:
                    current = gen == self._gen
                if current and pos[0] >= len(data):
                    self._set(f"Preview finished: ‘{name}’")

            stream = sd.OutputStream(samplerate=dev_sr, channels=ch, dtype="float32", device=self.device,
                                     callback=cb, finished_callback=finished)
            with self._lock:
                if gen != self._gen:
                    stream.close()
                    return
                self._stream = stream
            stream.start()
            self._set(f"Previewing ‘{name}’")
        except Exception as exc:
            self._set(f"⚠️ Could not preview ‘{name}’ — {exc}")

    def stop(self, silent: bool = False) -> None:
        with self._lock:
            self._gen += 1
            s, self._stream = self._stream, None
        if s is not None:
            try:
                s.abort()
                s.close()
            except Exception:
                pass
        if not silent:
            self._set("Preview stopped.")


class MIDIPreviewScheduler:
    """Plays the first 48 notes of a MIDI file through ``note_on``/``note_off`` callbacks.

    Tempo is clamped to 40–240 BPM; each note lasts clamp(length, 0.08 s, 0.45 s).
    Callbacks fire on the scheduler thread.
    """

    MAX_NOTES = 48

    def __init__(self, note_on: Callable[[int, float], None], note_off: Callable[[int], None],
                 on_status: Callable[[str], None] | None = None):
        self.note_on = note_on
        self.note_off = note_off
        self.on_status = on_status
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._sounding: set[int] = set()
        self._lock = threading.Lock()

    @staticmethod
    def plan(notes: Iterable[tuple[int, float, float, float]], tempo: float) -> list[tuple[float, int, int, float]]:
        """Return sorted (time_s, kind[1=on,0=off], pitch, velocity) events."""
        ordered = sorted(notes, key=lambda n: (n[1], n[0]))[:MIDIPreviewScheduler.MAX_NOTES]
        spb = 60.0 / max(40.0, min(240.0, float(tempo)))
        events: list[tuple[float, int, int, float]] = []
        for pitch, start, length, vel in ordered:
            t = max(0.0, start) * spb
            dur = max(0.08, min(0.45, length * spb))
            events.append((t, 1, int(pitch), float(vel)))
            events.append((t + dur, 0, int(pitch), 0.0))
        events.sort(key=lambda e: (e[0], e[1]))  # offs before ons at equal times
        return events

    def start(self, notes: list[tuple[int, float, float, float]], tempo: float, name: str = "",
              track_name: str = "") -> str:
        self.stop(silent=True)
        if not notes:
            return f"⚠️ ‘{name}’ has no readable MIDI notes to preview."
        events = self.plan(notes, tempo)
        self._cancel = threading.Event()
        cancel = self._cancel
        self._thread = threading.Thread(target=self._run, args=(events, cancel, name), daemon=True,
                                        name="LemmingsMIDIPreview")
        self._thread.start()
        return f"Previewing MIDI ‘{name}’ on {track_name}"

    def start_file(self, path: str, tempo: float, track_name: str = "") -> str:
        name = Path(path).stem
        try:
            notes, _ = fileio.read_midi_notes(path)
        except Exception:
            notes = []
        return self.start(notes, tempo, name, track_name)

    def _run(self, events: list[tuple[float, int, int, float]], cancel: threading.Event, name: str) -> None:
        t0 = time.monotonic()
        heapq.heapify(events)
        while events and not cancel.is_set():
            t, kind, pitch, vel = events[0]
            wait = t0 + t - time.monotonic()
            if wait > 0 and cancel.wait(wait):
                break
            heapq.heappop(events)
            if kind == 1:
                with self._lock:
                    self._sounding.add(pitch)
                self.note_on(pitch, vel)
            else:
                with self._lock:
                    self._sounding.discard(pitch)
                self.note_off(pitch)
        if not cancel.is_set() and self.on_status:
            self.on_status(f"Preview finished: ‘{name}’")

    def stop(self, silent: bool = False) -> None:
        self._cancel.set()
        t = self._thread
        if t and t is not threading.current_thread():
            t.join(timeout=1.0)
        self._thread = None
        with self._lock:
            sounding, self._sounding = self._sounding, set()
        for p in sounding:
            self.note_off(p)
        if not silent and self.on_status:
            self.on_status("Preview stopped.")

    def wait(self, timeout: float | None = None) -> None:
        t = self._thread
        if t:
            t.join(timeout)
