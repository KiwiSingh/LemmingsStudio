"""Open (CC0 / open-source) sample library downloader.

Port of ``OpenSampleSource`` and ``downloadOpenSampleLibrary`` in
``Sources/LemmingsStudio/App/App.swift``. Archives are saved as
``<User Library>/Open Samples/<Name>.zip``; they are not unzipped unless
``extract=True`` (Windows extra). The app layer rescans the user library after
a successful download (Swift calls ``scanUserLibrary()``).
"""
from __future__ import annotations

import enum
import os
import shutil
import threading
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..core import paths

CHUNK_SIZE = 1 << 16
BHANGRA_METADATA_ONLY = ("Bhangra downloader is metadata-only for now: no verified CC0 Bhangra sample repository "
                         "has been bundled. Use Splice/owned packs or VCSL world percussion.")

ProgressCallback = Callable[[int, "int | None"], None]  # (bytes downloaded, total bytes or None)
Opener = Callable[[str, float], Any]  # returns a context-manager response with .read(n) and .headers


class OpenSampleSource(str, enum.Enum):
    VSCO_ORCHESTRA = "VSCO 2 CE Orchestra"
    VCSL_WORLD = "VCSL World / Acoustic"
    OPEN_SAMPLES = "Open Samples Community"
    INFINITE_STATE = "Infinite State Synths + Loops"
    BHANGRA_GUIDE = "Bhangra / Indian Percussion Sources"

    @property
    def title(self) -> str:
        return self.value

    @property
    def url(self) -> str | None:
        return {
            OpenSampleSource.VSCO_ORCHESTRA: "https://github.com/sgossner/VSCO-2-CE/archive/refs/heads/master.zip",
            OpenSampleSource.VCSL_WORLD: "https://github.com/sgossner/VCSL/archive/refs/heads/master.zip",
            OpenSampleSource.OPEN_SAMPLES: "https://github.com/pumodi/open-samples/archive/refs/heads/master.zip",
            OpenSampleSource.INFINITE_STATE:
                "https://github.com/kennethreitz/infinite-state-sample-pack/archive/refs/heads/master.zip",
            OpenSampleSource.BHANGRA_GUIDE: None,
        }[self]

    @property
    def license_note(self) -> str:
        return {
            OpenSampleSource.VSCO_ORCHESTRA: "VSCO 2 CE is CC0/public-domain style; excellent orchestral base.",
            OpenSampleSource.VCSL_WORLD: "VCSL is CC0 and includes world/acoustic/percussion material.",
            OpenSampleSource.OPEN_SAMPLES:
                "Community open samples; verify individual pack metadata before redistribution.",
            OpenSampleSource.INFINITE_STATE:
                "Open-source synth/drum-loop pack; verify bundled license text before redistribution.",
            OpenSampleSource.BHANGRA_GUIDE:
                "No verified CC0 Bhangra pack found yet; use Splice/owned samples or VCSL world percussion until "
                "a verified pack is added.",
        }[self]


@dataclass
class OpenSampleDownloadResult:
    ok: bool
    status: str
    path: Path | None = None          # the .zip
    extracted_to: Path | None = None  # folder when extract=True
    cancelled: bool = False


def library_root(settings: Any = None) -> Path:
    """``userLibraryFolder`` setting or ``Music/Lemmings Studio/User Library``."""
    folder = ""
    if settings is not None:
        try:
            folder = str(settings.get("userLibraryFolder") or "")
        except Exception:
            folder = ""
    return Path(folder) if folder.strip() else paths.DEFAULT_USER_LIBRARY


def destination_name(source: OpenSampleSource) -> str:
    """``"VCSL World / Acoustic"`` → ``"VCSL_World-Acoustic.zip"`` (Swift naming)."""
    return source.value.replace(" / ", "-").replace(" ", "_") + ".zip"


def destination_path(source: OpenSampleSource, root: str | Path | None = None) -> Path:
    return Path(root if root else library_root()) / "Open Samples" / destination_name(source)


def _default_opener(url: str, timeout: float) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "LemmingsStudio"})
    return urllib.request.urlopen(req, timeout=timeout)


def _safe_extract(zip_path: Path, target: Path) -> None:
    """Extract, refusing entries that escape ``target`` (zip-slip)."""
    target = target.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for info in zf.infolist():
            dest = (target / info.filename).resolve()
            if dest != target and target not in dest.parents:
                raise ValueError(f"Unsafe path in archive: {info.filename}")
        zf.extractall(target)


def download_open_sample_library(source: OpenSampleSource, root: str | Path | None = None,
                                 progress_cb: ProgressCallback | None = None,
                                 cancel_event: threading.Event | None = None,
                                 opener: Opener | None = None, extract: bool = False,
                                 timeout: float = 60.0) -> OpenSampleDownloadResult:
    """Blocking streaming download (Swift ``downloadOpenSampleLibrary``). Run on a worker thread."""
    source = OpenSampleSource(source)
    if source.url is None:
        return OpenSampleDownloadResult(False, BHANGRA_METADATA_ONLY)
    dest = destination_path(source, root)
    part = dest.with_name(dest.name + ".part")
    open_fn = opener or _default_opener
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open_fn(source.url, timeout) as resp, open(part, "wb") as fh:
            headers = getattr(resp, "headers", None)
            length = headers.get("Content-Length") if headers is not None else None
            total = int(length) if length and str(length).isdigit() else None
            done = 0
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise _Cancelled()
                chunk = resp.read(CHUNK_SIZE)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if progress_cb:
                    progress_cb(done, total)
        if dest.exists():
            dest.unlink()
        os.replace(part, dest)
    except _Cancelled:
        _remove(part)
        return OpenSampleDownloadResult(False, f"Download cancelled for {source.value}.", cancelled=True)
    except Exception as exc:
        _remove(part)
        return OpenSampleDownloadResult(False, f"⚠️ Download failed for {source.value}: {exc}")

    if not extract:
        return OpenSampleDownloadResult(
            True, f"Downloaded {source.value} → {dest.name}. Unzip/import from your User Library when ready.",
            path=dest)
    folder = dest.with_suffix("")
    try:
        if folder.exists():
            shutil.rmtree(folder)
        _safe_extract(dest, folder)
    except Exception as exc:
        return OpenSampleDownloadResult(False, f"⚠️ Unzip failed for {source.value}: {exc}", path=dest)
    return OpenSampleDownloadResult(True, f"Downloaded and extracted {source.value} → {folder.name}.",
                                    path=dest, extracted_to=folder)


class _Cancelled(Exception):
    pass


def _remove(p: Path) -> None:
    try:
        if p.exists():
            p.unlink()
    except OSError:
        pass
