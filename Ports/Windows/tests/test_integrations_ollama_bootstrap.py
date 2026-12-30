"""Tests for lemmingsstudio.integrations.ollama_bootstrap (all fakes, no network)."""
from __future__ import annotations

import threading

from lemmingsstudio.integrations import ollama_bootstrap as O


class Health:
    def __init__(self, up_after: int | None):
        self.n = 0
        self.up_after = up_after

    def __call__(self):
        self.n += 1
        return self.up_after is not None and self.n > self.up_after


def make(health, runner=None, downloader=None, installer=None, tmp_path=None):
    launches = []
    b = O.OllamaBootstrapper(
        runner=runner or (lambda cmd: (0, "")),
        installer_runner=installer or (lambda cmd: (0, "")),
        downloader=downloader or (lambda url, dest, prog, ev: None),
        health_check=health, server_launcher=lambda: launches.append(1) or True,
        sleep=lambda s: None, temp_dir=tmp_path)
    b.launches = launches
    return b


def test_already_running(tmp_path):
    log = []
    r = make(lambda: True, tmp_path=tmp_path).install(log.append)
    assert r.ok and log == ["Ollama is already running."]


def test_winget_path(tmp_path):
    cmds = []
    b = make(Health(up_after=3), runner=lambda c: cmds.append(c) or (0, "ok"), tmp_path=tmp_path)
    r = b.install()
    assert r.ok and r.summary == "winget OK; Ollama OK"
    assert cmds == [list(O.WINGET_INSTALL_COMMAND)]
    assert cmds[0][:5] == ["winget", "install", "-e", "--id", "Ollama.Ollama"]


def test_fallback_download(tmp_path):
    def no_winget(cmd):
        raise FileNotFoundError("winget")

    dl, inst, prog = [], [], []

    def downloader(url, dest, progress, ev):
        dl.append((url, dest))
        progress(50, 100)
        progress(100, 100)

    # health: 1 initial + 20 winget tries down, then up during the installer wait
    b = make(Health(up_after=23), runner=no_winget, downloader=downloader,
             installer=lambda c: inst.append(c) or (0, ""), tmp_path=tmp_path)
    log = []
    r = b.install(log.append, prog.append)
    assert r.ok and r.summary == "winget missing; Ollama OK"
    assert dl == [(O.OLLAMA_INSTALLER_URL, tmp_path / "OllamaSetup.exe")]
    assert inst == [[str(tmp_path / "OllamaSetup.exe"), "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES"]]
    assert prog == [0.5, 1.0]
    assert any("winget not available" in s for s in log)
    assert len(b.launches) == 1  # nudged once (4th poll of the winget wait)


def test_download_failure_and_cancel(tmp_path):
    def bad(url, dest, progress, ev):
        raise OSError("offline")

    log = []
    r = make(Health(None), downloader=bad, tmp_path=tmp_path).install(log.append)
    assert not r.ok and r.summary == "winget OK; Ollama missing"
    assert "Direct-download install failed: offline" in log
    assert log[-1] == "Please install manually from https://ollama.com/download ."

    ev = threading.Event()
    ev.set()
    r = make(Health(None), tmp_path=tmp_path).install(log.append, cancel_event=ev)
    assert not r.ok and log[-1] == "Ollama install cancelled."
