"""Tests for lemmingsstudio.integrations.open_samples (fake opener, no network)."""
from __future__ import annotations

import io
import threading
import zipfile

from lemmingsstudio.integrations import open_samples as OS_


class FakeResp(io.BytesIO):
    def __init__(self, data: bytes, with_length=True):
        super().__init__(data)
        self.headers = {"Content-Length": str(len(data))} if with_length else {}


def zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("VCSL-master/Percussion/hit.wav", b"RIFF....")
    return buf.getvalue()


def test_sources_verbatim():
    assert [s.value for s in OS_.OpenSampleSource] == [
        "VSCO 2 CE Orchestra", "VCSL World / Acoustic", "Open Samples Community",
        "Infinite State Synths + Loops", "Bhangra / Indian Percussion Sources"]
    assert OS_.OpenSampleSource.VCSL_WORLD.url == "https://github.com/sgossner/VCSL/archive/refs/heads/master.zip"
    assert OS_.OpenSampleSource.BHANGRA_GUIDE.url is None
    assert OS_.destination_name(OS_.OpenSampleSource.VCSL_WORLD) == "VCSL_World-Acoustic.zip"
    assert OS_.destination_name(OS_.OpenSampleSource.INFINITE_STATE) == "Infinite_State_Synths_+_Loops.zip"


def test_download_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(OS_, "CHUNK_SIZE", 100)
    data = zip_bytes()
    urls, prog = [], []
    r = OS_.download_open_sample_library(
        OS_.OpenSampleSource.VCSL_WORLD, tmp_path, progress_cb=lambda d, t: prog.append((d, t)),
        opener=lambda url, timeout: urls.append(url) or FakeResp(data))
    dest = tmp_path / "Open Samples" / "VCSL_World-Acoustic.zip"
    assert r.ok and r.path == dest and dest.read_bytes() == data
    assert r.status == "Downloaded VCSL World / Acoustic → VCSL_World-Acoustic.zip. Unzip/import from your User Library when ready."
    assert urls == [OS_.OpenSampleSource.VCSL_WORLD.url]
    assert prog[-1] == (len(data), len(data)) and len(prog) > 1
    assert not (tmp_path / "Open Samples" / "VCSL_World").exists()


def test_download_extract(tmp_path):
    r = OS_.download_open_sample_library(OS_.OpenSampleSource.VCSL_WORLD, tmp_path, extract=True,
                                         opener=lambda u, t: FakeResp(zip_bytes(), with_length=False))
    assert r.ok and (r.extracted_to / "VCSL-master" / "Percussion" / "hit.wav").exists()


def test_cancel_and_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(OS_, "CHUNK_SIZE", 10)
    ev = threading.Event()

    def prog(done, total):
        if done >= 20:
            ev.set()

    r = OS_.download_open_sample_library(OS_.OpenSampleSource.VSCO_ORCHESTRA, tmp_path, progress_cb=prog,
                                         cancel_event=ev, opener=lambda u, t: FakeResp(b"x" * 1000))
    assert r.cancelled and not r.ok
    assert list((tmp_path / "Open Samples").iterdir()) == []

    def boom(u, t):
        raise OSError("no route")

    r = OS_.download_open_sample_library(OS_.OpenSampleSource.VSCO_ORCHESTRA, tmp_path, opener=boom)
    assert not r.ok and r.status == "⚠️ Download failed for VSCO 2 CE Orchestra: no route"
    r = OS_.download_open_sample_library(OS_.OpenSampleSource.BHANGRA_GUIDE, tmp_path, opener=boom)
    assert r.status == OS_.BHANGRA_METADATA_ONLY
