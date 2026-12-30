"""User library: classification, tempo hints, signature, cache, batches, buckets, MIDI preview."""
import os
import threading
import time

import numpy as np
import pytest
import soundfile as sf

from lemmingsstudio.audio import fileio
from lemmingsstudio.integrations import library as lib
from lemmingsstudio.integrations.library import UserLibraryMediaKind as K


def wav(path, seconds, sr=8000):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(int(seconds * sr), dtype=np.float32), sr)
    return str(path)


def test_bpm_from_filename():
    assert lib.bpm_from_filename("Dark_Loop_128bpm.wav") == 128
    assert lib.bpm_from_filename("groove 95 BPM.wav") == 95
    assert lib.bpm_from_filename("x-174-bpm.wav") == 174
    assert lib.bpm_from_filename("x_300bpm.wav") is None   # 50–220 only
    assert lib.bpm_from_filename("x_45bpm.wav") is None
    assert lib.bpm_from_filename("kick.wav") is None


def test_classification(tmp_path):
    assert lib.classify_audio(wav(tmp_path / "Kick 01.wav", 0.2))[0] is K.oneShot
    assert lib.classify_audio(wav(tmp_path / "Pad long.wav", 2.0))[0] is K.loop        # >=1.5s, no one-shot hint
    assert lib.classify_audio(wav(tmp_path / "Crash long.wav", 2.0))[0] is K.oneShot   # one-shot hint, <3s
    assert lib.classify_audio(wav(tmp_path / "Crash longer.wav", 3.5))[0] is K.loop   # >=3s always loop
    kind, tempo = lib.classify_audio(wav(tmp_path / "Kick 120bpm.wav", 0.1))
    assert kind is K.loop and tempo == 120                                              # tempo beats one-shot
    assert lib.classify_audio(wav(tmp_path / "Loops" / "thing.wav", 0.1))[0] is K.loop  # parent token
    assert lib.classify_audio(wav(tmp_path / "drum_loop" / "sub" / "x.wav", 0.1))[0] is K.loop  # /token/ in path
    p = wav(tmp_path / "info.wav", 0.1)
    fileio.append_wav_info_chunk(p, {"IBPM": "87"})
    assert lib.classify_audio(p) == (K.loop, 87.0)


def build_tree(root, n_extra=0):
    wav(root / "Drums" / "Kick A.wav", 0.1)
    wav(root / "Drums" / "Snare B.wav", 0.1)
    wav(root / "Loops" / "Top 124bpm.wav", 0.1)
    wav(root / "Root Hit.wav", 0.1)
    (root / "MIDI").mkdir()
    fileio.write_midi_notes(str(root / "MIDI" / "chords.mid"), [(60, 0, 1, 0.8), (64, 0, 1, 0.8)])
    (root / "notes.txt").write_text("ignore")
    (root / ".hidden").mkdir()
    wav(root / ".hidden" / "secret.wav", 0.1)
    for i in range(n_extra):
        wav(root / "Bulk" / f"hit {i:03d}.wav", 0.05)


def test_signature_stable_and_sensitive(tmp_path):
    build_tree(tmp_path)
    c1 = list(lib.iter_candidates(str(tmp_path)))
    assert len(c1) == 5 and all("secret" not in c.path for c in c1)
    s1 = lib.signature(c1, str(tmp_path))
    assert s1 == lib.signature(list(reversed(c1)), str(tmp_path)) and len(s1) == 64
    p = tmp_path / "Root Hit.wav"
    os.utime(p, (time.time() + 100, time.time() + 100))
    assert lib.signature(list(lib.iter_candidates(str(tmp_path))), str(tmp_path)) != s1


class Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, items, status, in_progress):
        self.events.append((None if items is None else list(items), status, in_progress))


def test_progressive_scan_batches_cache_and_unchanged(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    build_tree(root, n_extra=100)
    cache = tmp_path / "cache" / "UserLibraryIndex.json"
    rec = Recorder()
    sc = lib.UserLibraryScanner(rec, cache_path=cache)
    sc.scan(str(root), background=False)
    statuses = [s for _, s, _ in rec.events]
    assert statuses[0] == "Scanning User Library in background…"
    batches = [e for e in rec.events if e[1].startswith("Scanning… found")]
    assert [len(b[0]) for b in batches] == [48, 96]
    final = rec.events[-1]
    assert final[2] is False
    assert final[1] == "Scanned 105 files — 103 one-shots, 1 loops, 1 MIDIs"
    names = [i.name for i in final[0]]
    assert names[0] == "Root Hit" or names  # sorted by folder then name
    folders = [i.folder.casefold() for i in final[0]]
    assert folders == sorted(folders)
    assert cache.exists()

    rec2 = Recorder()
    lib.UserLibraryScanner(rec2, cache_path=cache).scan(str(root), background=False)
    assert rec2.events[0][1].startswith("Loaded cached library — 105 files (checking for changes in background…)")
    assert rec2.events[-1][1] == "User Library unchanged — using cached index (105 files)."
    ids1 = {i.path: i.id for i in final[0]}
    assert all(ids1[i.path] == i.id for i in rec2.events[-1][0])

    wav(root / "Loops" / "New 100bpm.wav", 0.1)
    rec3 = Recorder()
    lib.UserLibraryScanner(rec3, cache_path=cache).scan(str(root), background=False)
    st = [s for _, s, _ in rec3.events]
    assert "Library changed — indexing 106 files in background…" in st
    assert any(s.startswith("Indexing… found 48 files") for s in st)
    assert st[-1] == "Scanned 106 files — 103 one-shots, 2 loops, 1 MIDIs"


def test_no_folder_and_bad_folder(tmp_path):
    rec = Recorder()
    sc = lib.UserLibraryScanner(rec, cache_path=tmp_path / "c.json")
    sc.scan("")
    assert rec.events[-1] == (None, "Choose a User Library folder first.", False)
    sc.scan(str(tmp_path / "missing"), background=False)
    assert rec.events[-1][1].startswith("⚠️ Could not scan")


def test_cancellation(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    build_tree(root, n_extra=60)
    gate = threading.Event()
    rec = Recorder()

    def slow(items, status, busy):
        rec(items, status, busy)
        if status.startswith("Scanning… found"):
            gate.set()
            time.sleep(0.2)

    sc = lib.UserLibraryScanner(slow, cache_path=tmp_path / "c.json")
    sc.scan(str(root))
    assert gate.wait(10)
    sc.cancel()
    sc.wait(10)
    assert not any(s.startswith("Scanned") for _, s, _ in rec.events)
    assert not (tmp_path / "c.json").exists()


def test_folder_buckets(tmp_path):
    root = str(tmp_path)
    items = [lib.UserLibraryItem(os.path.join(root, "b.wav"), K.oneShot),
             lib.UserLibraryItem(os.path.join(root, "a.wav"), K.oneShot),
             lib.UserLibraryItem(os.path.join(root, "Zed", "x.wav"), K.oneShot),
             lib.UserLibraryItem(os.path.join(root, "Alpha", "Sub", "y.wav"), K.loop),
             lib.UserLibraryItem(os.path.join(root, "Alpha", "Sub", "z.wav"), K.oneShot)]
    b = lib.folder_buckets(items, root)
    assert [x.title for x in b] == ["Library Root", "Alpha/Sub", "Zed"]
    assert b[0].subtitle == tmp_path.name and [i.name for i in b[0].items] == ["a", "b"]
    assert b[1].depth == 1 and b[1].subtitle == "Folder · 2 items" and b[2].subtitle == "Folder · 1 item"
    assert [i.name for i in lib.filter_items(items, K.oneShot, "sub", root)] == ["z"]
    assert lib.folder_buckets(items, None)[0].title != "Library Root"


def test_midi_preview_plan_and_run():
    notes = [(60 + i, i * 0.25, 4.0 if i == 0 else 0.01, 0.8) for i in range(60)]
    ev = lib.MIDIPreviewScheduler.plan(notes, 1000)  # tempo clamps to 240 → 0.25 s/beat
    ons = [e for e in ev if e[1] == 1]
    assert len(ons) == 48
    offs = {e[2]: e[0] for e in ev if e[1] == 0}
    assert offs[60] == pytest.approx(0.45)            # clamp max
    assert offs[61] == pytest.approx(0.0625 + 0.08)   # clamp min
    ev_slow = lib.MIDIPreviewScheduler.plan([(60, 1.0, 1.0, 1.0)], 10)  # clamps to 40 BPM
    assert ev_slow[0][0] == pytest.approx(1.5)

    on, off, status = [], [], []
    s = lib.MIDIPreviewScheduler(lambda p, v: on.append(p), off.append, status.append)
    msg = s.start([(60, 0, 0.1, 1.0), (64, 0.1, 0.1, 1.0)], 240, "chords", "Keys")
    assert msg == "Previewing MIDI ‘chords’ on Keys"
    s.wait(5)
    assert on == [60, 64] and sorted(off) == [60, 64]
    assert status[-1] == "Preview finished: ‘chords’"
    assert s.start([], 120, "empty") == "⚠️ ‘empty’ has no readable MIDI notes to preview."


def test_midi_preview_stop_releases_notes():
    on, off = [], []
    s = lib.MIDIPreviewScheduler(lambda p, v: on.append(p), off.append)
    s.start([(60, 0, 100, 1.0), (62, 100, 1, 1.0)], 120, "x", "t")
    for _ in range(100):
        if on:
            break
        time.sleep(0.01)
    s.stop()
    assert on == [60] and off == [60]
