"""Plug-in delay compensation (PDC) tests."""
from __future__ import annotations

import numpy as np
import pytest

from lemmingsstudio.audio import export as X
from lemmingsstudio.audio.engine import AudioEngine, PlaybackScope
from lemmingsstudio.core.devices import DeviceKind
from lemmingsstudio.core.model import (AudioClip, Clip, ClipNote, DeviceModel, DiscoveredPlugin, ExternalPluginSlot,
                                       InstrumentKind, PluginFormat, PluginRole, Project, SendSlot, Track)
from lemmingsstudio.dsp.base import AudioEffect, Instrument

SR = 48000.0
D = 1500  # fake plug-in latency in samples


class LatentEffect(AudioEffect):
    """Pass-through that delays by `latency_samples`, like a real look-ahead plug-in."""

    def __init__(self, latency: int):
        super().__init__()
        self.latency_samples = latency
        self.buf = np.zeros((2, latency + 8192), dtype=np.float32)
        self.pending = np.zeros((2, 0), dtype=np.float32)

    def process(self, L, R, n):
        x = np.concatenate([self.pending, np.stack([L[:n], R[:n]])], axis=1) if self.pending.size else None
        if x is None:
            x = np.concatenate([np.zeros((2, self.latency_samples), np.float32), np.stack([L[:n], R[:n]])], axis=1)
        L[:n], R[:n] = x[0, :n], x[1, :n]
        self.pending = x[:, n:]


class LatentInstrument(Instrument):
    """Emits a unit impulse `latency_samples` after each note-on."""

    def __init__(self, latency: int):
        self.latency_samples = latency
        self.countdowns: list[int] = []

    def note_on(self, note, velocity, channel=0):
        self.countdowns.append(self.latency_samples)

    def render(self, out, n):
        out[:n] = 0.0
        keep = []
        for c in self.countdowns:
            if c < n:
                out[c] = 1.0
            else:
                keep.append(c - n)
        self.countdowns = keep


def slot(name: str, role: PluginRole) -> ExternalPluginSlot:
    return ExternalPluginSlot(DiscoveredPlugin(id=f"VST3.file.{name}", name=name, format=PluginFormat.vst3,
                                               role=role, path=f"C:/{name}.vst3"), hosted=True)


def impulse_clip(at_beat: float, tempo: float = 120.0) -> AudioClip:
    x = np.zeros(int(SR), np.float32)
    x[0] = 1.0
    c = AudioClip(at_beat, x, SR)
    c.loop_enabled = False
    return c


def live_engine(latency=D) -> AudioEngine:
    eng = AudioEngine(SR)
    eng.external_effect_factory = lambda s, sr: LatentEffect(latency)
    eng.external_instrument_factory = lambda s, sr: LatentInstrument(latency)
    return eng


def project_two_impulses(latent_on_a=True) -> Project:
    p = Project()
    p.tempo = 120.0
    p.length_bars = 1
    p.return_buses = []
    a = Track("A", InstrumentKind.audio)
    b = Track("B", InstrumentKind.audio)
    for t in (a, b):
        t.volume = 1.0
        t.audio_clips.append(impulse_clip(1.0))  # beat 1 → 0.5 s
    if latent_on_a:
        a.external_plugin_slots.append(slot("Lookahead", PluginRole.effect))
    p.tracks = [a, b]
    return p


def onsets(x: np.ndarray, thresh=0.25) -> list[int]:
    return [int(i) for i in np.flatnonzero(np.abs(x) > thresh)]


def render(p: Project, eng: AudioEngine, **kw) -> np.ndarray:
    out, _, _ = X.render_stereo(p, SR, live=eng, tail_seconds=0.2, **kw)
    return out[:, 0]


def test_tracks_align_and_land_on_the_grid():
    p = project_two_impulses()
    out = render(p, live_engine())
    target = int(0.5 * SR)
    assert onsets(out) == [target]            # both impulses coincide…
    assert out[target] == pytest.approx(2.0)  # …and sum, exactly on the timeline


def test_without_pdc_tracks_drift_apart():
    p = project_two_impulses()
    off = live_engine()
    off.metronome_enabled = False
    off.attach(p)
    off.pdc_enabled = False
    off.transport.play()
    off.transport.anchor_sample_time = 0
    buf = np.concatenate([off.render(4096)[0].copy() for _ in range(8)])
    assert onsets(buf) == [int(0.5 * SR), int(0.5 * SR) + D]


def test_compute_latencies_reports_worst_path():
    p = project_two_impulses()
    eng = live_engine()
    eng.attach(p)
    assert eng.compute_latencies() == D
    a, b = (eng.states[t.id] for t in p.tracks)
    assert (a.latency, b.latency) == (D, 0)
    assert eng.transport.pdc_seconds == pytest.approx(D / SR)


def test_bypass_keeps_latency_constant():
    p = project_two_impulses()
    eng2 = live_engine()

    def bypassed(s, sr):
        fx = LatentEffect(D)
        fx.bypassed = True
        return fx
    eng2.external_effect_factory = bypassed
    out2 = render(p, eng2)
    assert onsets(out2) == [int(0.5 * SR)]


def test_send_to_return_is_compensated():
    p = project_two_impulses()
    p.tracks[1].volume = 0.0  # B only feeds the return
    from lemmingsstudio.core.model import ReturnBus
    bus = ReturnBus("Dry Return", [DeviceModel(DeviceKind.utility)], volume=1.0)
    p.return_buses = [bus]
    p.tracks[1].sends.append(SendSlot(bus.id, 1.0, pre_fader=True))
    out = render(p, live_engine())
    assert onsets(out) == [int(0.5 * SR)]


def test_plugin_instrument_latency_is_compensated():
    p = Project()
    p.tempo = 120.0
    p.length_bars = 1
    p.return_buses = []
    synth = Track("Synth", InstrumentKind.analog)
    synth.volume = 1.0
    s = slot("LatentSynth", PluginRole.instrument)
    synth.external_plugin_slots.append(s)
    synth.plugin_target_id = s.name
    synth.clips.append(Clip("c", 0, 4, [ClipNote(60, 1.0, 0.5)]))
    audio = Track("Audio", InstrumentKind.audio)
    audio.volume = 1.0
    audio.audio_clips.append(impulse_clip(1.0))
    p.tracks = [synth, audio]
    out = render(p, live_engine())
    assert onsets(out) == [int(0.5 * SR)]


def test_sidechain_key_is_aligned_with_program():
    p = project_two_impulses()
    a, b = p.tracks
    comp = DeviceModel(DeviceKind.compressor)
    comp.sidechain_enabled = True
    comp.sidechain_input_track_id = a.id  # key comes from the latent track
    b.devices.append(comp)
    eng = live_engine()
    eng.attach(p)
    eng.compute_latencies()
    sb = eng.states[b.id]
    assert sb.sc_program_delay[comp.id] == D and sb.latency == D
    out = render(p, live_engine())
    assert onsets(out, 0.05)[0] == int(0.5 * SR)


def test_metronome_aligns_with_compensated_mix():
    p = project_two_impulses()
    out, _, _ = X.render_stereo(p, SR, live=live_engine(), include_metronome=True, tail_seconds=0.0)
    env = np.abs(out[:, 0])
    assert np.max(env[:200]) > 0.05                    # click on beat 0 starts at sample 0
    assert env[int(0.5 * SR)] > 1.5                     # impulses + beat-1 click onset coincide


def test_vst3_instrument_short_returns_become_leading_silence():
    from lemmingsstudio.plugins import vst3

    class FakePlug:
        reported_latency_samples = 100

        def __init__(self):
            self.first = True

        def process(self, msgs, duration, sample_rate, num_channels, buffer_size, reset):
            n = int(round(duration * sample_rate))
            got = n - 100 if self.first else n
            self.first = False
            return np.ones((2, got), np.float32)

    inst = vst3.Vst3Instrument("C:/fake.vst3", display_name="Fake", sample_rate=SR)
    inst._plugin = FakePlug()
    L = np.zeros(512, np.float32)
    R = np.zeros(512, np.float32)
    inst.render_stereo(L, R, 512)
    assert np.all(L[:100] == 0) and np.all(L[100:] == 1)
    inst.render_stereo(L, R, 512)
    assert np.all(L == 1)  # continuous: no gaps at block ends
    assert inst.current_latency_samples() == 100
