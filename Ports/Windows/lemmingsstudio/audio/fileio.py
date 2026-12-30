"""Audio/MIDI file decoding + encoding helpers.

Decoding: soundfile (libsndfile: wav/aiff/flac/ogg/mp3) first, then ffmpeg for
everything else (m4a, ape, caf, video containers).
"""
from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

AUDIO_EXTENSIONS = {"wav", "wave", "aif", "aiff", "mp3", "m4a", "flac", "ape", "caf", "ogg"}
MIDI_EXTENSIONS = {"mid", "midi"}
VIDEO_EXTENSIONS = {"mov", "mp4", "m4v", "avi", "mkv"}
IMPORT_EXTENSIONS = AUDIO_EXTENSIONS | VIDEO_EXTENSIONS

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def find_ffmpeg() -> str | None:
    """LEMMINGS_FFMPEG → {app}/ffmpeg.exe → {app}/ffmpeg/ffmpeg.exe → {app}/ffmpeg/bin → PATH."""
    env = os.environ.get("LEMMINGS_FFMPEG")
    if env and Path(env).is_file():
        return env
    exe = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    base = app_dir()
    for cand in (base / exe, base / "ffmpeg" / exe, base / "ffmpeg" / "bin" / exe, base / "_internal" / exe):
        if cand.is_file():
            return str(cand)
    return shutil.which("ffmpeg")


FFMPEG_MISSING = ("ffmpeg was not found, so MP3/AAC/M4A conversion isn't available. Put ffmpeg.exe next to "
                  "LemmingsStudio.exe (or in a 'ffmpeg' subfolder), add it to PATH, or set the LEMMINGS_FFMPEG "
                  "environment variable. WAV/AIFF/FLAC need no ffmpeg.")


def _ffmpeg_decode(path: str) -> tuple[np.ndarray, float]:
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError(FFMPEG_MISSING)
    probe_sr = 48000
    cmd = [ff, "-v", "error", "-i", path, "-vn", "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "2", "-ar",
           str(probe_sr), "-"]
    res = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW, timeout=600)
    if res.returncode != 0 or not res.stdout:
        err = res.stderr.decode("utf-8", "replace").strip()
        if "does not contain any stream" in err or "Output file #0 does not contain" in err or not res.stdout:
            raise RuntimeError("⚠️ File has no audio track" + (f": {err[-300:]}" if err else ""))
        raise RuntimeError(f"ffmpeg could not decode {Path(path).name}: {err[-400:]}")
    data = np.frombuffer(res.stdout, dtype=np.float32).reshape(-1, 2)
    return data, float(probe_sr)


def read_audio(path: str) -> tuple[np.ndarray, float]:
    """Return (frames x channels float32, sample_rate)."""
    try:
        import soundfile as sf
        data, sr = sf.read(path, dtype="float32", always_2d=True)
        return data, float(sr)
    except Exception:
        return _ffmpeg_decode(path)


def read_audio_mono(path: str) -> tuple[np.ndarray, float]:
    data, sr = read_audio(path)
    mono = data.mean(axis=1).astype(np.float32) if data.ndim == 2 else data.astype(np.float32)
    return np.ascontiguousarray(mono), sr


def resample_linear(x: np.ndarray, src_sr: float, dst_sr: float) -> np.ndarray:
    if src_sr <= 0 or dst_sr <= 0 or abs(src_sr - dst_sr) < 1 or len(x) == 0:
        return x.astype(np.float32)
    n_out = max(1, int(round(len(x) * dst_sr / src_sr)))
    t = np.linspace(0, len(x) - 1, n_out)
    return np.interp(t, np.arange(len(x)), x).astype(np.float32)


def resample_hq(x: np.ndarray, src_sr: float, dst_sr: float) -> np.ndarray:
    if abs(src_sr - dst_sr) < 1:
        return x.astype(np.float32)
    try:
        from math import gcd
        from scipy.signal import resample_poly
        a, b = int(round(dst_sr)), int(round(src_sr))
        g = gcd(a, b)
        return resample_poly(x, a // g, b // g, axis=0).astype(np.float32)
    except Exception:
        return resample_linear(x, src_sr, dst_sr)


def duration_seconds(path: str) -> float | None:
    try:
        import soundfile as sf
        info = sf.info(path)
        return float(info.frames) / float(info.samplerate)
    except Exception:
        return None


# ------------------------------------------------------------------ writing

BIT_DEPTH_SUBTYPES = {16: "PCM_16", 24: "PCM_24", 32: "FLOAT", "16": "PCM_16", "24": "PCM_24", "32f": "FLOAT",
                      "32": "PCM_32"}


def write_wav(path: str, stereo: np.ndarray, sr: float, subtype: str = "PCM_24",
              info: dict[str, str] | None = None) -> None:
    import soundfile as sf
    sf.write(path, np.clip(stereo, -1.0, 1.0) if subtype.startswith("PCM") else stereo, int(sr), subtype=subtype,
             format="WAV")
    if info:
        append_wav_info_chunk(path, info)


def append_wav_info_chunk(path: str, info: dict[str, str]) -> None:
    """Append a LIST/INFO chunk after the data chunk and patch the RIFF size (macOS parity)."""
    body = b"INFO"
    for key, val in info.items():
        raw = val.encode("utf-8") + b"\x00"
        if len(raw) % 2:
            raw += b"\x00"
        body += key.encode("ascii")[:4].ljust(4) + struct.pack("<I", len(raw)) + raw
    chunk = b"LIST" + struct.pack("<I", len(body)) + body
    with open(path, "r+b") as fh:
        fh.seek(0, os.SEEK_END)
        if fh.tell() % 2:
            fh.write(b"\x00")
        fh.write(chunk)
        size = fh.tell() - 8
        fh.seek(4)
        fh.write(struct.pack("<I", size))


def read_wav_info_bpm(path: str) -> float | None:
    """Walk RIFF chunks; read IBPM/TBPM/'BPM ' inside LIST/INFO (accept 40–300)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                return None
            while True:
                h = fh.read(8)
                if len(h) < 8:
                    return None
                cid, size = h[:4], struct.unpack("<I", h[4:])[0]
                if cid == b"LIST":
                    data = fh.read(size)
                    if data[:4] == b"INFO":
                        pos = 4
                        while pos + 8 <= len(data):
                            sid = data[pos:pos + 4]
                            ssz = struct.unpack("<I", data[pos + 4:pos + 8])[0]
                            val = data[pos + 8:pos + 8 + ssz]
                            if sid in (b"IBPM", b"TBPM", b"BPM "):
                                txt = "".join(ch for ch in val.decode("latin-1") if ch.isdigit() or ch == ".")
                                try:
                                    bpm = float(txt)
                                except ValueError:
                                    bpm = 0
                                if 40 <= bpm <= 300:
                                    return bpm
                            pos += 8 + ssz + (ssz & 1)
                else:
                    fh.seek(size + (size & 1), os.SEEK_CUR)
    except OSError:
        return None


def transcode_with_ffmpeg(src: str, dst: str, extra: list[str]) -> None:
    ff = find_ffmpeg()
    if not ff:
        raise RuntimeError(FFMPEG_MISSING)
    res = subprocess.run([ff, "-y", "-v", "error", "-i", src, *extra, dst], capture_output=True,
                         creationflags=_NO_WINDOW, timeout=1800)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg transcode failed: {res.stderr.decode('utf-8', 'replace')[-400:]}")


# ------------------------------------------------------------------ MIDI files

def read_midi_notes(path: str) -> tuple[list[tuple[int, float, float, float]], float]:
    """Parse a Standard MIDI File → ([(pitch, startBeat, lengthBeats, velocity)], totalBeats)."""
    import mido
    mf = mido.MidiFile(path)
    tpb = mf.ticks_per_beat or 480
    notes: list[tuple[int, float, float, float]] = []
    total = 0.0
    for track in mf.tracks:
        tick = 0
        open_notes: dict[tuple[int, int], tuple[int, int]] = {}
        for msg in track:
            tick += msg.time
            if msg.type == "note_on" and msg.velocity > 0:
                open_notes[(msg.channel, msg.note)] = (tick, msg.velocity)
            elif msg.type in ("note_off", "note_on"):
                start = open_notes.pop((msg.channel, msg.note), None)
                if start is not None:
                    s, vel = start
                    notes.append((msg.note, s / tpb, max(1, tick - s) / tpb, vel / 127.0))
        total = max(total, tick / tpb)
    notes.sort(key=lambda n: (n[1], n[0]))
    return notes, total


def write_midi_notes(path: str, notes: list[tuple[int, float, float, float]], tempo: float = 120.0) -> None:
    import mido
    mf = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mf.tracks.append(tr)
    tr.append(mido.MetaMessage("set_tempo", tempo=mido.bpm2tempo(tempo), time=0))
    events = []
    for pitch, start, length, vel in notes:
        events.append((int(start * 480), 1, pitch, int(max(1, min(127, vel * 127)))))
        events.append((int((start + length) * 480), 0, pitch, 0))
    events.sort()
    last = 0
    for tick, on, pitch, vel in events:
        tr.append(mido.Message("note_on" if on else "note_off", note=pitch, velocity=vel, time=tick - last))
        last = tick
    mf.save(path)
