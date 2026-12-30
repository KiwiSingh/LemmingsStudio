"""Recorder lifecycle with a fake input stream; devices with a fake PortAudio; software monitor."""
import numpy as np
import pytest

from lemmingsstudio.audio import devices as dv
from lemmingsstudio.audio import monitor as mon
from lemmingsstudio.audio.recording import SOFTWARE_MONITOR_DISABLED_MSG, AudioRecorder
from lemmingsstudio.core.model import InstrumentKind, Track


class FakeSD:
    class default:
        device = [2, 0]

    def query_hostapis(self):
        return [{"name": "MME", "default_input_device": 1, "default_output_device": 0},
                {"name": "Windows WASAPI", "default_input_device": 2, "default_output_device": 3}]

    def query_devices(self):
        return [
            {"name": "Speakers (Realtek)", "index": 0, "hostapi": 0, "max_input_channels": 0,
             "max_output_channels": 2, "default_samplerate": 44100.0},
            {"name": "Microphone (Realtek)", "index": 1, "hostapi": 0, "max_input_channels": 2,
             "max_output_channels": 0, "default_samplerate": 44100.0},
            {"name": "Revelator io24", "index": 2, "hostapi": 1, "max_input_channels": 4,
             "max_output_channels": 0, "default_samplerate": 48000.0},
            {"name": "Speakers (Realtek)", "index": 3, "hostapi": 1, "max_input_channels": 0,
             "max_output_channels": 2, "default_samplerate": 48000.0},
            {"name": "USB Mic", "index": 4, "hostapi": 1, "max_input_channels": 1,
             "max_output_channels": 0, "default_samplerate": 48000.0},
            {"name": "USB Mic", "index": 5, "hostapi": 1, "max_input_channels": 1,
             "max_output_channels": 0, "default_samplerate": 48000.0},
        ]


def test_device_enumeration_and_labels():
    sd = FakeSD()
    ins = dv.input_devices(backend=sd)
    assert ins[0].uid == dv.SYSTEM_DEFAULT_UID and ins[0].name == "System Default" and ins[0].input_channels == 4
    assert [d.uid for d in ins[1:]] == ["Windows WASAPI:Revelator io24", "Windows WASAPI:USB Mic",
                                        "Windows WASAPI:USB Mic #2", "MME:Microphone (Realtek)"]
    g = dv.grouped(sd)
    assert list(g) == ["WASAPI", "MME"]
    outs = dv.output_devices(backend=sd)
    assert outs[0].uid == "Windows WASAPI:Speakers (Realtek)" and outs[1].is_default_output
    assert dv.find_device("Windows WASAPI:USB Mic #2", sd).index == 5
    assert dv.find_device(dv.SYSTEM_DEFAULT_UID, sd) is None
    assert dv.channel_label(0, 1) == "Mono Input 1"
    assert dv.channel_label(1, 4) == "Input 2" and dv.channel_label(9, 4) == "Input 4"
    rev = dv.find_device("Windows WASAPI:Revelator io24", sd)
    assert dv.input_description(rev) == "Revelator io24 · 48000 Hz · 4ch"
    assert rev.description == "Revelator io24 · WASAPI · 4 in · 48000 Hz"


class FakeStream:
    instances = []

    def __init__(self, **kw):
        self.kw = kw
        self.started = self.closed = False
        FakeStream.instances.append(self)

    def start(self):
        self.started = True

    def stop(self):
        pass

    def close(self):
        self.closed = True

    def feed(self, block):
        self.kw["callback"](block, block.shape[0], None, None)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def rig():
    FakeStream.instances.clear()
    clock = Clock()
    diags = []
    state = {"tempo": 120.0, "beat": 8.0}
    rec = AudioRecorder(lambda: state["tempo"], lambda: state["beat"], lambda: 44100.0,
                        stream_factory=FakeStream, device_backend=FakeSD(), clock=clock)
    rec.on_diagnostic = diags.append
    track = Track("Audio 1", InstrumentKind.audio)
    return rec, track, clock, diags, state


def test_provisional_then_commit(rig):
    rec, track, clock, diags, state = rig
    track.audio_input_device_uid = "Windows WASAPI:Revelator io24"
    track.audio_input_channel_index = 1
    clip = rec.start(track, monitor=False)
    assert clip is track.audio_clips[-1]
    assert clip.display_name == "Recording · Revelator io24 · Input 2"
    assert clip.loop_enabled is False and clip.length_beats_override == 0.25 and clip.start_beat == 8.0
    s = FakeStream.instances[-1]
    assert s.kw["device"] == 2 and s.kw["channels"] == 4 and s.kw["samplerate"] == 48000.0 and s.started
    block = np.zeros((480, 4), np.float32)
    block[:, 1] = 0.5
    block[:, 0] = 0.9
    s.feed(block)
    assert rec.level == pytest.approx(0.1)
    clock.t += 0.1
    assert rec.poll() is True
    assert len(clip.samples) == 480 and np.allclose(clip.samples, 0.5)
    assert clip.sample_rate == 48000.0
    s.feed(block)
    clock.t += 0.01
    rec.poll()
    assert len(clip.samples) == 480  # throttled (~12 Hz)
    clock.t += 0.1
    rec.poll()
    assert len(clip.samples) == 960
    clock.t += 1.9  # wall time > audio time → length follows wall clock
    rec.poll()
    assert clip.length_beats_override == pytest.approx(2.11 * 120 / 60)
    committed = rec.stop(track)
    assert committed is clip and len(clip.samples) == 960 and clip in track.audio_clips
    assert clip.length_beats_override == pytest.approx(2.11 * 2)
    assert s.closed and not rec.is_recording and rec.level == 0.0
    assert diags == []


def test_buffer_growth_keeps_preview_views_valid(rig):
    rec, track, clock, *_ = rig
    clip = rec.start(track)
    s = FakeStream.instances[-1]
    big = np.ones((100000, 1), np.float32)  # 30 x 100k frames forces several buffer doublings
    for _ in range(30):
        s.feed(big)
    clock.t += 1
    rec.poll()
    assert len(clip.samples) == 3_000_000
    out = rec.stop(track)
    assert len(out.samples) == 3_000_000 and out.samples.base is None


def test_empty_take_no_callbacks(rig):
    rec, track, clock, diags, _ = rig
    clip = rec.start(track)
    assert clip in track.audio_clips
    clock.t += 0.8
    rec.poll()  # 0.75 s watchdog reopens once
    assert len(FakeStream.instances) == 2
    assert diags[-1] == "Input stream was silent at start; reopened capture once on System Default."
    clock.t += 1.0
    rec.poll()
    assert diags[-1] == ("No audio input callbacks received from System Default. Check mic permission, selected "
                         "device/channel, and whether another app is holding the interface.")
    rec.poll()
    assert len(diags) == 2
    assert rec.stop(track) is None
    assert clip not in track.audio_clips
    assert diags[-1].startswith("Recording created an empty take — discarded it. No input was received from "
                                "System Default.")


def test_empty_take_silent_channel_message(rig):
    rec, track, clock, diags, _ = rig
    rec.start(track)
    FakeStream.instances[-1].feed(np.zeros((0, 2), np.float32))
    rec._received = 3  # callbacks arrived but produced no frames
    assert rec.stop(track) is None
    assert diags[-1] == ("Recording created an empty take — discarded it. The selected channel was silent on "
                         "System Default.")


def test_monitor_warning_cancel_and_stale_cleanup(rig):
    rec, track, clock, diags, state = rig
    clip = rec.start(track, monitor=True)
    assert diags[-1] == SOFTWARE_MONITOR_DISABLED_MSG
    rec.cancel()
    assert clip not in track.audio_clips and not rec.is_recording
    from lemmingsstudio.core.model import AudioClip
    stale = AudioClip(8.5, [], 44100)
    stale.display_name = "Recording · X · Input 1"
    stale.length_beats_override = 0.25
    keep = AudioClip(20, [], 44100)
    keep.display_name = "Recording · far away"
    track.audio_clips += [stale, keep]
    rec.start(track)
    assert stale not in track.audio_clips and keep in track.audio_clips
    rec.cancel()


def test_start_failure_removes_clip(rig):
    rec, track, clock, diags, _ = rig

    def boom(**kw):
        raise RuntimeError("device busy")

    rec._stream_factory = boom
    assert rec.start(track) is None
    assert track.audio_clips == [] and not rec.is_recording
    assert diags[-1] == "Could not start audio input stream for System Default: device busy"


def test_unknown_device_falls_back_to_default(rig):
    rec, track, clock, diags, _ = rig
    track.audio_input_device_uid = "Windows WASAPI:Gone"
    rec.start(track)
    assert FakeStream.instances[-1].kw["device"] is None
    assert track.audio_input_device_name == "System Default"
    rec.cancel()


def test_diagnostics_from_other_threads_are_queued(rig):
    import threading
    rec, track, clock, diags, _ = rig
    t = threading.Thread(target=rec._set_error, args=("from audio thread",))
    t.start()
    t.join()
    assert "from audio thread" not in diags
    rec.poll()
    assert diags[-1] == "from audio thread"


def test_software_monitor_ring_and_latency():
    assert mon.clamp_latency_ms(5) == 25 and mon.clamp_latency_ms(1000) == 300
    rb = mon.RingBuffer(8)
    rb.write(np.arange(5, dtype=np.float32))
    rb.write(np.arange(5, 10, dtype=np.float32))  # overflow drops oldest
    out = np.zeros(10, np.float32)
    assert rb.read(out, 10) == 8
    assert list(out[:8]) == [2, 3, 4, 5, 6, 7, 8, 9] and out[9] == 0

    streams = []

    def factory(**kw):
        s = FakeStream(**kw)
        streams.append(s)
        return s

    m = mon.SoftwareInputMonitor(latency_ms=10, stream_factory=factory)
    assert m.latency_ms == 25
    m.start(1000)
    assert streams[0].kw["latency"] == 0.025 and streams[0].kw["channels"] == 2
    m.push(np.ones(500, np.float32))
    o = np.zeros((10, 2), np.float32)
    m._out_callback(o, 10, None, None)
    assert np.all(o == 1)
    assert m.ring.available == 25  # latency bounded: target(25)+block(10) kept, then 10 read
    L = np.zeros(4, np.float32)
    R = np.zeros(4, np.float32)
    m.mix_into(L, R, 4)
    assert np.all(L == 1)
    assert "25 ms target latency" in m.status_message
    m.stop()
    assert streams[0].closed


def test_recorder_feeds_software_monitor(rig):
    rec, track, clock, diags, _ = rig
    m = mon.SoftwareInputMonitor(latency_ms=80, stream_factory=FakeStream)
    rec.start(track, monitor=True, software_monitor=m)
    assert diags[-1].startswith("Software input monitoring enabled (80 ms target latency)")
    s = [x for x in FakeStream.instances if x.kw.get("callback") == rec._callback][-1]
    s.feed(np.full((100, 4), 0.25, np.float32))
    assert m.ring.available == 100
    rec.stop(track)
    assert not m.running
