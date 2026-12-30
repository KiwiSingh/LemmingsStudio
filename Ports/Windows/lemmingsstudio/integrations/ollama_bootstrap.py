"""Install Ollama on Windows and wait for its local server.

Windows counterpart of ``BootstrapInstaller.ensureHomebrewAndOllama`` in
``Sources/LemmingsStudio/Integration/BootstrapSupport.swift`` (Homebrew →
winget), following the legacy C# ``OllamaClient.InstallAsync`` flow:

1. already running → done;
2. ``winget install -e --id Ollama.Ollama --silent --accept-package-agreements --accept-source-agreements``;
3. wait up to 20 s for ``http://127.0.0.1:11434/api/version`` (nudging ``ollama serve`` once);
4. fallback: download ``OllamaSetup.exe`` to %TEMP% and run it with
   ``/VERYSILENT /NORESTART /SUPPRESSMSGBOXES``;
5. wait up to 30 s again.

Every side effect (command runner, downloader, health check, server launcher,
sleep) is injectable so tests never touch the network. Deliberately does not
import ``lemmingsstudio.ai.ollama`` (small local helpers instead).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_DETACHED = 0x00000008 if sys.platform == "win32" else 0

OLLAMA_HOST = "http://127.0.0.1:11434"
OLLAMA_VERSION_URL = OLLAMA_HOST + "/api/version"
OLLAMA_INSTALLER_URL = "https://ollama.com/download/OllamaSetup.exe"
OLLAMA_DOWNLOAD_PAGE = "https://ollama.com/download"
WINGET_INSTALL_COMMAND: tuple[str, ...] = (
    "winget", "install", "-e", "--id", "Ollama.Ollama", "--silent",
    "--accept-package-agreements", "--accept-source-agreements",
)
INSTALLER_ARGS: tuple[str, ...] = ("/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES")
WINGET_WAIT_TRIES = 20
INSTALLER_WAIT_TRIES = 30
NUDGE_AT_TRY = 3

StatusCallback = Callable[[str], None]
DownloadProgress = Callable[[int, "int | None"], None]
Runner = Callable[[Sequence[str]], "tuple[int, str]"]
Downloader = Callable[[str, Path, DownloadProgress, "threading.Event | None"], None]


class BootstrapCancelled(Exception):
    """Raised internally when the cancel event is set."""


@dataclass
class OllamaBootstrapResult:
    ok: bool
    summary: str  # e.g. "winget OK; Ollama OK" (Swift returns "Homebrew OK; Ollama OK")


# MARK: - Local helpers (no coupling to ai/ollama.py)

def find_ollama_executable() -> str | None:
    """``ollama`` on PATH, else the per-user install location."""
    found = shutil.which("ollama")
    if found:
        return found
    base = os.environ.get("LOCALAPPDATA")
    if base:
        cand = Path(base) / "Programs" / "Ollama" / "ollama.exe"
        if cand.is_file():
            return str(cand)
    return None


def is_ollama_running(url: str = OLLAMA_VERSION_URL, timeout: float = 3.0) -> bool:
    """GET /api/version, bypassing any system proxy (loopback only)."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception:
        return False


def default_runner(cmd: Sequence[str]) -> tuple[int, str]:
    """Run hidden, capture merged output. Raises OSError when the program is missing."""
    res = subprocess.run(list(cmd), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    return res.returncode, res.stdout.decode("utf-8", "replace")


def default_installer_runner(cmd: Sequence[str]) -> tuple[int, str]:
    """Run the installer; if Windows demands elevation (error 740) retry via ``Start-Process -Verb RunAs``."""
    try:
        return default_runner(cmd)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 740:
            raise
        exe, *args = list(cmd)
        arglist = ",".join("'" + a.replace("'", "''") + "'" for a in args)
        ps = (f"$p = Start-Process -FilePath '{exe.replace(chr(39), chr(39) * 2)}' -ArgumentList {arglist} "
              "-Verb RunAs -Wait -PassThru; exit $p.ExitCode")
        return default_runner(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps])


def default_downloader(url: str, dest: Path, progress: DownloadProgress,
                       cancel_event: threading.Event | None) -> None:
    """Stream ``url`` to ``dest`` (system proxy honoured for the external URL)."""
    req = urllib.request.Request(url, headers={"User-Agent": "LemmingsStudio"})
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, open(tmp, "wb") as fh:
            length = resp.headers.get("Content-Length")
            total = int(length) if length and length.isdigit() else None
            done = 0
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise BootstrapCancelled()
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                progress(done, total)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def default_server_launcher() -> bool:
    """Start ``ollama serve`` detached and hidden. Returns False if Ollama isn't installed."""
    exe = find_ollama_executable()
    if not exe:
        return False
    try:
        subprocess.Popen([exe, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW | _DETACHED, close_fds=True)
        return True
    except OSError:
        return False


# MARK: - Bootstrapper

class OllamaBootstrapper:
    """Blocking installer; run it on a worker thread."""

    def __init__(self, runner: Runner | None = None, installer_runner: Runner | None = None,
                 downloader: Downloader | None = None, health_check: Callable[[], bool] | None = None,
                 server_launcher: Callable[[], bool] | None = None,
                 sleep: Callable[[float], None] | None = None, temp_dir: Path | None = None,
                 poll_interval: float = 1.0):
        self.runner = runner or default_runner
        self.installer_runner = installer_runner or default_installer_runner
        self.downloader = downloader or default_downloader
        self.health_check = health_check or is_ollama_running
        self.server_launcher = server_launcher or default_server_launcher
        self.sleep = sleep or time.sleep
        self.temp_dir = Path(temp_dir) if temp_dir else Path(tempfile.gettempdir())
        self.poll_interval = poll_interval

    def _check_cancel(self, cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise BootstrapCancelled()

    def wait_for_server(self, tries: int, status: StatusCallback,
                        cancel_event: threading.Event | None = None) -> bool:
        for i in range(tries):
            self._check_cancel(cancel_event)
            if self.health_check():
                status("Ollama server is up.")
                return True
            if i == NUDGE_AT_TRY:  # installed but not started → nudge it once
                if self.server_launcher():
                    status("Started 'ollama serve'…")
            self.sleep(self.poll_interval)
        return False

    def install(self, status_cb: StatusCallback | None = None,
                progress_cb: Callable[[float | None], None] | None = None,
                cancel_event: threading.Event | None = None) -> OllamaBootstrapResult:
        """Install Ollama (winget → direct installer) and wait for the server.

        ``status_cb`` receives log lines; ``progress_cb`` receives the installer
        download fraction (None when the size is unknown).
        """
        status = status_cb or (lambda _s: None)
        winget_ok = False
        try:
            if self.health_check():
                status("Ollama is already running.")
                return OllamaBootstrapResult(True, self._summary(True, True))
            status("Installing Ollama…")

            # 1) winget — handles download, install and PATH; per-user, usually no admin prompt.
            try:
                code, out = self.runner(list(WINGET_INSTALL_COMMAND))
                winget_ok = True
                if out.strip():
                    status(out.strip())
                status("winget install finished." if code == 0
                       else f"winget exited {code}; will try a direct download next.")
            except OSError as exc:
                status(f"winget not available ({exc}); trying direct download.")
            self._check_cancel(cancel_event)
            if self.wait_for_server(WINGET_WAIT_TRIES, status, cancel_event):
                return OllamaBootstrapResult(True, self._summary(winget_ok, True))

            # 2) Fallback: official installer.
            dest = self.temp_dir / "OllamaSetup.exe"
            try:
                status("Downloading the Ollama installer (large, please wait)…")

                def on_progress(done: int, total: int | None) -> None:
                    if progress_cb:
                        progress_cb(done / total if total else None)

                self.downloader(OLLAMA_INSTALLER_URL, dest, on_progress, cancel_event)
                self._check_cancel(cancel_event)
                status("Running the installer (silent)…")
                code, out = self.installer_runner([str(dest), *INSTALLER_ARGS])
                if code != 0:
                    status(f"Installer exited {code}." + (f" {out.strip()}" if out.strip() else ""))
            except BootstrapCancelled:
                raise
            except Exception as exc:
                status(f"Direct-download install failed: {exc}")
                status(f"Please install manually from {OLLAMA_DOWNLOAD_PAGE} .")
                return OllamaBootstrapResult(False, self._summary(winget_ok, False))

            ok = self.wait_for_server(INSTALLER_WAIT_TRIES, status, cancel_event)
            if not ok:
                status(f"Ollama did not answer on {OLLAMA_HOST}. Please install manually from "
                       f"{OLLAMA_DOWNLOAD_PAGE} .")
            return OllamaBootstrapResult(ok, self._summary(winget_ok, ok))
        except BootstrapCancelled:
            status("Ollama install cancelled.")
            return OllamaBootstrapResult(False, self._summary(winget_ok, False))

    @staticmethod
    def _summary(winget_ok: bool, ollama_ok: bool) -> str:
        return f"{'winget OK' if winget_ok else 'winget missing'}; {'Ollama OK' if ollama_ok else 'Ollama missing'}"


def ensure_ollama(status_cb: StatusCallback | None = None,
                  progress_cb: Callable[[float | None], None] | None = None,
                  cancel_event: threading.Event | None = None) -> OllamaBootstrapResult:
    """Convenience wrapper with the real (network/process) defaults."""
    return OllamaBootstrapper().install(status_cb, progress_cb, cancel_event)
