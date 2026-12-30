"""JIT warm-up: run every DSP kernel once on tiny buffers so the first Play press
doesn't stall while numba compiles (first launch only; results are cached)."""
from __future__ import annotations

import numpy as np

from ..core.devices import DeviceKind
from ..core.model import DrumGenre


def warm_up() -> int:
    from . import instruments as I
    from .registry import default_params, make_effect
    sr, n = 44100.0, 64
    count = 0
    seen = set()
    for k in DeviceKind:
        if k.is_builtin_track_instrument:
            continue
        fx = make_effect(k)
        if type(fx) in seen:
            continue
        seen.add(type(fx))
        fx.set_sample_rate(sr)
        L = np.full(n, 0.1, np.float32)
        R = L.copy()
        fx.process(L, R, n)
        if fx.sidechain_capable:
            fx.process_sidechain(L, R, L.copy(), R.copy(), n)
        count += 1
    for inst in (I.AnalogSynth("w", sr), I.GuitarInstrument(sr), I.IndianPercussion(sr),
                 I.OscillatronInstrument(sr), I.LemmingBassInstrument(sr), I.DubstepWranglerInstrument(sr),
                 I.DrumKit("w", DrumGenre.techHouse, sr), I.BhangraArchitectInstrument(sr)):
        out = np.zeros(n, np.float32)
        for note in (36, 38, 42, 60, 84):
            inst.note_on(note, 0.8)
        inst.render(out, n)
        count += 1
    from ..audio.engine import AudioEngine
    from ..core.model import AudioClip, Clip, ClipNote, InstrumentKind, Project, Track
    p = Project()
    t = Track("w", InstrumentKind.analog)
    t.clips.append(Clip("w", 0, 1, [ClipNote(60, 0, 0.5)]))
    a = Track("a", InstrumentKind.audio)
    a.audio_clips.append(AudioClip(0, np.zeros(1000, np.float32), sr))
    p.tracks = [t, a]
    eng = AudioEngine(sr)
    eng.attach(p)
    eng.transport.play()
    eng.render(256)
    eng.start_count_in_click(1, 120)
    eng.render(256)
    return count + 1
