"""Stock audio effects. Port of Effects/Effects.swift + Effects/StockDSP.swift.

Param ids/ranges/defaults are part of the project file + automation contract.
"""
from __future__ import annotations

import math

import numpy as np

from ..core.automation import P, ParamInfo
from ..core.devices import DeviceKind
from . import kernels as K
from .base import AudioEffect, biquad_coeffs, clamp, db_to_gain


class ParamEffect(AudioEffect):
    """Effect whose params are a simple id→value dict."""

    PARAMS: list[ParamInfo] = []
    DEFAULTS: dict[str, float] = {}

    def __init__(self, kind: DeviceKind | None = None):
        super().__init__()
        if kind is not None:
            self.kind = kind
        self.values: dict[str, float] = {p.id: self.DEFAULTS.get(p.id, p.min) for p in self.PARAMS}

    @property
    def automatable_params(self):
        return self.PARAMS

    def set_param(self, pid, value):
        if pid in self.values:
            self.values[pid] = float(value)
            self._changed(pid)

    def get_param(self, pid):
        return self.values.get(pid, 0.0)

    def _changed(self, pid: str) -> None:
        pass

    def v(self, pid: str) -> float:
        return self.values[pid]


def _pair(n):
    return np.zeros((n, 2), dtype=np.float64), np.zeros((n, 2), dtype=np.float64)


# ------------------------------------------------------------------ Generic

class GenericUtilityEffect(ParamEffect):
    PARAMS = [P("gain", "Gain", 0, 2), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"gain": 1.0, "mix": 1.0}

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_gain_mix(L, R, n, self.v("gain"), self.v("mix"))


# ------------------------------------------------------------------ Reverb (Freeverb)

class ReverbEffect(ParamEffect):
    kind = DeviceKind.reverb
    PARAMS = [P("size", "Size", 0, 1), P("damp", "Damp", 0, 1), P("mix", "Dry/Wet", 0, 1), P("width", "Width", 0, 1)]
    DEFAULTS = {"size": 0.7, "damp": 0.4, "mix": 0.3, "width": 1.0}
    COMB = [1116, 1188, 1277, 1356, 1422, 1491, 1557, 1617]
    AP = [556, 441, 341, 225]
    SPREAD = 23

    def __init__(self, kind=None):
        super().__init__(kind)
        self.set_sample_rate(44100.0)

    def set_sample_rate(self, sr):
        self.sr = float(sr)
        scale = self.sr / 44100.0

        def lens(tunes, off):
            return [max(1, int((t + off) * scale)) for t in tunes]

        cl = [lens(self.COMB, 0), lens(self.COMB, self.SPREAD)]
        al = [lens(self.AP, 0), lens(self.AP, self.SPREAD)]
        self.clen = np.array(cl, dtype=np.int64)
        self.alen = np.array(al, dtype=np.int64)
        cmax = int(self.clen.max())
        amax = int(self.alen.max())
        self.cbL = np.zeros((len(self.COMB), cmax), dtype=np.float32)
        self.cbR = np.zeros_like(self.cbL)
        self.abL = np.zeros((len(self.AP), amax), dtype=np.float32)
        self.abR = np.zeros_like(self.abL)
        self.cidx = np.zeros((2, len(self.COMB)), dtype=np.int64)
        self.aidx = np.zeros((2, len(self.AP)), dtype=np.int64)
        self.csL = np.zeros(len(self.COMB), dtype=np.float64)
        self.csR = np.zeros(len(self.COMB), dtype=np.float64)

    def reset(self):
        for a in (self.cbL, self.cbR, self.abL, self.abR, self.csL, self.csR, self.cidx, self.aidx):
            a[...] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        fb = 0.28 + self.v("size") * 0.7
        d1 = self.v("damp")
        mix = self.v("mix")
        K.k_reverb(L, R, n, self.cbL, self.cbR, self.clen, self.cidx, self.csL, self.csR, self.abL, self.abR,
                   self.alen, self.aidx, fb, d1, 1.0 - d1, mix, 1.0 - mix, self.v("width"))


# ------------------------------------------------------------------ Delay

class DelayEffect(ParamEffect):
    kind = DeviceKind.delay
    PARAMS = [P("time", "Time", 10, 2000, "ms"), P("feedback", "Feedback", 0, 0.95), P("damp", "Damp", 0, 1),
              P("pingpong", "Ping-Pong", 0, 1), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"time": 375.0, "feedback": 0.4, "damp": 0.3, "pingpong": 0.0, "mix": 0.3}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.bufL = np.zeros(96000, dtype=np.float32)
        self.bufR = np.zeros(96000, dtype=np.float32)
        self.st = np.zeros(3)

    def set_sample_rate(self, sr):
        self.sr = float(sr)
        c = int(self.sr * 2)
        self.bufL = np.zeros(c, dtype=np.float32)
        self.bufR = np.zeros(c, dtype=np.float32)
        self.st[:] = 0

    def reset(self):
        self.bufL[:] = 0
        self.bufR[:] = 0
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        d = max(1, int(self.v("time") / 1000.0 * self.sr))
        d = min(d, len(self.bufL) - 1)
        mix = self.v("mix")
        K.k_delay(L, R, n, self.bufL, self.bufR, self.st, d, self.v("feedback"), mix, 1.0 - mix, self.v("damp"),
                  self.v("pingpong"))


# ------------------------------------------------------------------ Auto filter

class AutoFilterEffect(ParamEffect):
    kind = DeviceKind.autoFilter
    PARAMS = [P("cutoff", "Cutoff", 40, 12000, "Hz", True), P("resonance", "Resonance", 0, 0.98),
              P("env", "Env Amt", 0, 8000, "Hz"), P("lfoAmt", "LFO Amt", 0, 6000, "Hz"),
              P("lfoRate", "LFO Rate", 0.05, 16, "Hz")]
    DEFAULTS = {"cutoff": 800.0, "resonance": 0.4, "env": 2500.0, "lfoAmt": 0.0, "lfoRate": 2.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.fL = np.zeros(2)
        self.fR = np.zeros(2)
        self.st = np.zeros(2)

    def reset(self):
        self.fL[:] = 0
        self.fR[:] = 0
        self.st[:] = 0

    def set_sample_rate(self, sr):
        self.sr = float(sr)
        self.reset()

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_autofilter(L, R, n, self.fL, self.fR, self.st, self.sr, self.v("cutoff"), self.v("resonance"),
                       self.v("env"), self.v("lfoAmt"), self.v("lfoRate"))


# ------------------------------------------------------------------ EQ Eight

class EQEightEffect(AudioEffect):
    kind = DeviceKind.eqEight
    BAND_DEFS = [(60, "highpass"), (120, "lowShelf"), (300, "peaking"), (700, "peaking"), (1500, "peaking"),
                 (3500, "peaking"), (8000, "highShelf"), (14000, "lowpass")]

    def __init__(self):
        super().__init__()
        self.freq = [float(f) for f, _ in self.BAND_DEFS]
        self.gain = [0.0] * 8
        self.q = [0.9] * 8
        self.kinds = [k for _, k in self.BAND_DEFS]
        self.enabled = np.array([0 if k in ("highpass", "lowpass") else 1 for k in self.kinds], dtype=np.int64)
        self.coeffs = np.zeros((8, 5))
        self.sL, self.sR = _pair(8)
        self._params = []
        for i in range(8):
            self._params += [P(f"b{i}_gain", f"B{i+1} Gain", -18, 18, "dB"),
                             P(f"b{i}_freq", f"B{i+1} Freq", 30, 18000, "Hz", True),
                             P(f"b{i}_q", f"B{i+1} Q", 0.1, 8)]
        self._recompute()

    def _recompute(self, idx=None):
        for i in (range(8) if idx is None else [idx]):
            self.coeffs[i] = biquad_coeffs(self.kinds[i], self.freq[i], self.q[i], self.gain[i], self.sr)

    def set_sample_rate(self, sr):
        self.sr = float(sr)
        self._recompute()

    def reset(self):
        self.sL[:] = 0
        self.sR[:] = 0

    @property
    def automatable_params(self):
        return self._params

    def _split(self, pid):
        parts = pid.split("_")
        if len(parts) != 2 or not parts[0].startswith("b"):
            return None, None
        try:
            idx = int(parts[0][1:])
        except ValueError:
            return None, None
        return (idx, parts[1]) if 0 <= idx < 8 else (None, None)

    def set_param(self, pid, v):
        idx, field = self._split(pid)
        if idx is None:
            return
        v = float(v)
        if field == "gain":
            if self.gain[idx] == v:
                return
            self.gain[idx] = v
            if abs(v) > 0.01:
                self.enabled[idx] = 1
        elif field == "freq":
            if self.freq[idx] == v:
                return
            self.freq[idx] = v
        elif field == "q":
            if self.q[idx] == v:
                return
            self.q[idx] = v
        else:
            return
        self._recompute(idx)

    def get_param(self, pid):
        idx, field = self._split(pid)
        if idx is None:
            return 0.0
        return {"gain": self.gain, "freq": self.freq, "q": self.q}.get(field, [0.0] * 8)[idx]

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_biquad_chain(L, R, n, self.coeffs, self.sL, self.sR, self.enabled)


# ------------------------------------------------------------------ Compressors

class CompressorEffect(ParamEffect):
    kind = DeviceKind.compressor
    sidechain_capable = True
    PARAMS = [P("threshold", "Threshold", -48, 0, "dB"), P("ratio", "Ratio", 1, 20), P("attack", "Attack", 0.1, 100, "ms"),
              P("release", "Release", 5, 1000, "ms"), P("makeup", "Makeup", 0, 24, "dB"),
              P("sidechainMix", "SC Mix", 0, 1)]
    DEFAULTS = {"threshold": -18.0, "ratio": 4.0, "attack": 10.0, "release": 120.0, "makeup": 0.0, "sidechainMix": 1.0}
    KNEE = 6.0

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.array([-60.0, 0.0])
        self._empty = np.zeros(1, dtype=np.float32)

    def reset(self):
        self.st[:] = [-60.0, 0.0]

    def get_param(self, pid):
        if pid == "gainReduction":
            return float(self.st[1])
        return super().get_param(pid)

    def _coefs(self):
        atk = math.exp(-1.0 / (max(self.v("attack"), 0.001) / 1000.0 * self.sr))
        rel = math.exp(-1.0 / (max(self.v("release"), 0.001) / 1000.0 * self.sr))
        return atk, rel

    def process(self, L, R, n):
        if self.bypassed:
            return
        atk, rel = self._coefs()
        K.k_compressor(L, R, n, L, R, False, 1.0, self.st, atk, rel, self.v("threshold"), max(1.0, self.v("ratio")),
                       self.KNEE, db_to_gain(self.v("makeup")))

    def process_sidechain(self, L, R, scL, scR, n):
        if self.bypassed:
            return
        atk, rel = self._coefs()
        K.k_compressor(L, R, n, scL, scR, True, self.v("sidechainMix"), self.st, atk, rel, self.v("threshold"),
                       max(1.0, self.v("ratio")), self.KNEE, db_to_gain(self.v("makeup")))

    def meter_values(self):
        return {"gainReduction": float(self.st[1])}


class GlueBusCompressorEffect(ParamEffect):
    kind = DeviceKind.glueCompressor
    sidechain_capable = True
    PARAMS = [P("threshold", "Threshold", -48, 0, "dB"), P("ratio", "Ratio", 1, 10),
              P("attack", "Attack", 0.03, 100, "ms", True), P("release", "Release", 20, 1200, "ms", True),
              P("makeup", "Makeup", -12, 24, "dB"), P("knee", "Soft Knee", 0, 18, "dB"), P("range", "GR Range", 1, 30, "dB"),
              P("mix", "Dry/Wet", 0, 1), P("drive", "Glue Drive", 0, 1), P("autoMakeup", "Auto Makeup", 0, 1),
              P("sidechainMix", "SC Detector", 0, 1)]
    DEFAULTS = {"threshold": -14.0, "ratio": 2.0, "attack": 10.0, "release": 180.0, "makeup": 0.0, "knee": 4.0,
                "range": 12.0, "mix": 1.0, "drive": 0.10, "autoMakeup": 1.0, "sidechainMix": 1.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.array([-90.0, 0.0])

    def set_sample_rate(self, sr):
        self.sr = max(8000.0, float(sr))

    def reset(self):
        self.st[:] = [-90.0, 0.0]

    def get_param(self, pid):
        if pid == "gainReduction":
            return float(self.st[1])
        return super().get_param(pid)

    def _run(self, L, R, n, dL, dR, blend):
        atk = math.exp(-1.0 / (max(0.03, self.v("attack")) / 1000.0 * self.sr))
        rel = math.exp(-1.0 / (max(5.0, self.v("release")) / 1000.0 * self.sr))
        K.k_glue(L, R, n, dL, dR, blend, self.st, atk, rel, self.v("threshold"), self.v("ratio"), self.v("knee"),
                 self.v("range"), self.v("makeup"), self.v("autoMakeup"), clamp(self.v("mix"), 0, 1),
                 clamp(self.v("drive"), 0, 1))

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._run(L, R, n, L.copy(), R.copy(), 1.0)

    def process_sidechain(self, L, R, scL, scR, n):
        if self.bypassed:
            return
        self._run(L, R, n, scL, scR, self.v("sidechainMix"))

    def meter_values(self):
        return {"gainReduction": float(self.st[1])}


class GateEffect(ParamEffect):
    kind = DeviceKind.gate
    PARAMS = [P("threshold", "Threshold", -80, 0, "dB"), P("attack", "Attack", 0.1, 100, "ms"),
              P("release", "Release", 5, 1000, "ms"), P("floor", "Floor", -100, 0, "dB")]
    DEFAULTS = {"threshold": -45.0, "attack": 2.0, "release": 100.0, "floor": -80.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.zeros(1)

    def reset(self):
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        atk = math.exp(-1.0 / (max(0.1, self.v("attack")) * 0.001 * self.sr))
        rel = math.exp(-1.0 / (max(1.0, self.v("release")) * 0.001 * self.sr))
        K.k_gate(L, R, n, self.st, db_to_gain(self.v("threshold")), db_to_gain(self.v("floor")), atk, rel)


class LimiterEffect(ParamEffect):
    kind = DeviceKind.limiter
    PARAMS = [P("ceiling", "Ceiling", -12, 0, "dB"), P("threshold", "Threshold", -24, 0, "dB"),
              P("release", "Release", 5, 500, "ms"), P("lookahead", "Lookahead", 0, 10, "ms"),
              P("softclip", "Soft Clip", 0, 1), P("output", "Output", -12, 6, "dB")]
    DEFAULTS = {"ceiling": -0.3, "threshold": -1.0, "release": 90.0, "lookahead": 3.0, "softclip": 0.15, "output": 0.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.array([0.0, 1.0])
        self.lookL = np.zeros(2048, dtype=np.float32)
        self.lookR = np.zeros(2048, dtype=np.float32)
        self._resize()

    def _resize(self):
        samples = max(1, min(8192, int(self.sr * max(0.0, self.v("lookahead")) * 0.001)))
        if len(self.lookL) != samples:
            self.lookL = np.zeros(samples, dtype=np.float32)
            self.lookR = np.zeros(samples, dtype=np.float32)
            self.st[0] = 0

    def set_sample_rate(self, sr):
        self.sr = max(8000.0, float(sr))
        self._resize()

    def _changed(self, pid):
        if pid == "lookahead":
            self._resize()

    def reset(self):
        self.lookL[:] = 0
        self.lookR[:] = 0
        self.st[:] = [0.0, 1.0]

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._resize()
        ceiling = db_to_gain(self.v("ceiling"))
        threshold = db_to_gain(self.v("threshold"))
        rel = math.exp(-1.0 / (max(1.0, self.v("release")) * 0.001 * self.sr))
        drive = max(0.0001, ceiling / max(0.0001, threshold))
        K.k_limiter(L, R, n, self.lookL, self.lookR, self.st, ceiling, drive, rel, clamp(self.v("softclip"), 0, 1),
                    db_to_gain(self.v("output")))


# ------------------------------------------------------------------ Pitch corrector (audio)

class TuneEffect(ParamEffect):
    kind = DeviceKind.tune
    PARAMS = [P("amount", "Amount", 0, 1), P("mode", "Mode", 0, 2)]
    DEFAULTS = {"amount": 0.8, "mode": 2.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.key_root = 0
        self.scale_mask = 0b101011010101
        self.window = np.zeros(2048, dtype=np.float32)
        self.line = np.zeros(8192, dtype=np.float32)
        self.st = np.array([0.0, 1.0, 0.0, 0.0])

    def set_key(self, root: int, intervals) -> None:
        self.key_root = int(root) % 12
        mask = 0
        for i in intervals:
            mask |= 1 << (int(i) % 12)
        self.scale_mask = mask

    def reset(self):
        self.st[1] = 1.0
        self.st[2] = 0.0
        self.st[3] = 0.0

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_tune(L, R, n, self.window, self.line, self.st, self.sr, self.v("amount"), self.v("mode"), self.key_root,
                 self.scale_mask)


# ------------------------------------------------------------------ Stock tier

class AlignDelayEffect(ParamEffect):
    kind = DeviceKind.alignDelay
    PARAMS = [P("delay", "Delay", 0, 20, "ms"), P("polarity", "Polarity", 0, 1)]
    DEFAULTS = {"delay": 0.0, "polarity": 0.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.bufL = np.zeros(65536, dtype=np.float32)
        self.bufR = np.zeros(65536, dtype=np.float32)
        self.st = np.zeros(1)

    def set_sample_rate(self, sr):
        self.sr = float(sr)
        c = max(1024, int(self.sr * 0.25))
        self.bufL = np.zeros(c, dtype=np.float32)
        self.bufR = np.zeros(c, dtype=np.float32)
        self.st[:] = 0

    def reset(self):
        self.bufL[:] = 0
        self.bufR[:] = 0
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        d = min(len(self.bufL) - 1, max(0, int(self.v("delay") * 0.001 * self.sr)))
        K.k_align(L, R, n, self.bufL, self.bufR, self.st, d, -1.0 if self.v("polarity") >= 0.5 else 1.0)


class UtilityEffect(ParamEffect):
    kind = DeviceKind.utility
    PARAMS = [P("gain", "Gain", -36, 36, "dB"), P("width", "Width", 0, 2), P("balance", "Balance", -1, 1),
              P("mono", "Mono", 0, 1), P("invertL", "Invert L", 0, 1), P("invertR", "Invert R", 0, 1),
              P("swap", "Swap L/R", 0, 1)]
    DEFAULTS = {"gain": 0.0, "width": 1.0, "balance": 0.0, "mono": 0.0, "invertL": 0.0, "invertR": 0.0, "swap": 0.0}

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_utility(L, R, n, db_to_gain(self.v("gain")), self.v("width"), self.v("balance"), self.v("mono") >= 0.5,
                    -1.0 if self.v("invertL") >= 0.5 else 1.0, -1.0 if self.v("invertR") >= 0.5 else 1.0,
                    self.v("swap") >= 0.5)


class SaturatorEffect(ParamEffect):
    kind = DeviceKind.saturator
    PARAMS = [P("drive", "Drive", 0, 36, "dB"), P("tone", "Tone", 0, 1), P("mix", "Dry/Wet", 0, 1),
              P("output", "Output", -24, 12, "dB")]
    DEFAULTS = {"drive": 6.0, "tone": 0.5, "mix": 1.0, "output": 0.0}

    def __init__(self, kind=DeviceKind.saturator, drive: float = 6.0):
        super().__init__(kind)
        self.values["drive"] = float(drive)
        self.st = np.zeros(2)

    def reset(self):
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_saturator(L, R, n, self.st, db_to_gain(self.v("drive")), db_to_gain(self.v("output")), self.v("mix"),
                      clamp(self.v("tone"), 0, 1))


class _BiquadBankEffect(ParamEffect):
    """Helper for effects built from a small bank of biquads recomputed from params."""

    BANDS = 3

    def __init__(self, kind=None):
        super().__init__(kind)
        self.c = np.zeros((self.BANDS, 5))
        self.c[:, 0] = 1.0
        self.sL, self.sR = _pair(self.BANDS)
        self._sig = None
        self._recompute()

    def _band_specs(self) -> list[tuple[str, float, float, float]]:  # pragma: no cover
        return []

    def _recompute(self):
        specs = self._band_specs()
        sig = (tuple(specs), self.sr)
        if sig == self._sig:
            return
        self._sig = sig
        for i, (kind, f, q, g) in enumerate(specs):
            self.c[i] = biquad_coeffs(kind, f, q, g, self.sr)

    def set_sample_rate(self, sr):
        self.sr = max(8000.0, float(sr))
        self._sig = None
        self._recompute()

    def reset(self):
        self.sL[:] = 0
        self.sR[:] = 0


class CabinetEffect(_BiquadBankEffect):
    kind = DeviceKind.cabinet
    PARAMS = [P("size", "Size", 0, 1), P("character", "Character", 0, 1), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"size": 0.5, "character": 0.5, "mix": 1.0}

    def _band_specs(self):
        s, ch = self.values["size"], self.values["character"]
        return [("highpass", 70 + s * 120, 0.7, 0.0), ("peaking", 650 + ch * 1700, 0.9, 2 + ch * 5),
                ("lowpass", 3200 + s * 4500, 0.8, 0.0)]

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_serial3_wet(L, R, n, self.c, self.sL, self.sR, self.v("mix"))


class AutoPanEffect(ParamEffect):
    kind = DeviceKind.autoPan
    PARAMS = [P("rate", "Rate", 0.02, 20, "Hz"), P("amount", "Amount", 0, 1), P("shape", "Shape", 0, 1)]
    DEFAULTS = {"rate": 0.5, "amount": 0.75, "shape": 0.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.zeros(1)

    def reset(self):
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_autopan(L, R, n, self.st, self.sr, self.v("rate"), self.v("amount"), self.v("shape"))


class ChorusFlangerEffect(ParamEffect):
    kind = DeviceKind.chorusEnsemble
    PARAMS = [P("rate", "Rate", 0.02, 8, "Hz"), P("depth", "Depth", 0, 20, "ms"), P("base", "Base", 0.2, 30, "ms"),
              P("feedback", "Feedback", 0, 0.9), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"rate": 0.25, "depth": 8.0, "base": 12.0, "feedback": 0.08, "mix": 0.35}

    def __init__(self, kind=DeviceKind.chorusEnsemble):
        super().__init__(kind)
        if kind is DeviceKind.phaserFlanger:
            self.values.update(base=2.0, depth=1.7, feedback=0.35)
        self.bufL = np.zeros(96000, dtype=np.float32)
        self.bufR = np.zeros(96000, dtype=np.float32)
        self.st = np.zeros(2)

    def set_sample_rate(self, sr):
        self.sr = float(sr)
        c = max(2048, int(self.sr * 2))
        self.bufL = np.zeros(c, dtype=np.float32)
        self.bufR = np.zeros(c, dtype=np.float32)
        self.st[:] = 0

    def reset(self):
        self.bufL[:] = 0
        self.bufR[:] = 0
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_chorus(L, R, n, self.bufL, self.bufR, self.st, self.sr, self.v("rate"), self.v("depth"), self.v("base"),
                   self.v("feedback"), self.v("mix"))


class BeatRepeatEffect(ParamEffect):
    kind = DeviceKind.beatRepeat
    tempo_aware = True
    PARAMS = [P("interval", "Interval", 0.125, 4, "beats"), P("grid", "Grid", 0.03125, 1, "beats"),
              P("chance", "Chance", 0, 1), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"interval": 1.0, "grid": 0.125, "chance": 0.35, "mix": 1.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.tempo = 124.0
        self.capL = np.zeros(4096, dtype=np.float32)
        self.capR = np.zeros(4096, dtype=np.float32)
        self.st = np.zeros(3)
        self._resize()

    def _spb(self):
        return self.sr * 60.0 / max(20.0, self.tempo)

    def _resize(self):
        c = max(4096, int(self._spb() * 8.0))
        if len(self.capL) != c:
            self.capL = np.zeros(c, dtype=np.float32)
            self.capR = np.zeros(c, dtype=np.float32)
            self.st[:] = 0

    def set_sample_rate(self, sr):
        self.sr = max(8000.0, float(sr))
        self._resize()

    def set_tempo(self, bpm):
        self.tempo = max(20.0, min(400.0, float(bpm)))

    def reset(self):
        self.capL[:] = 0
        self.capR[:] = 0
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._resize()
        spb = self._spb()
        slice_n = max(1, int(max(0.03125, self.v("grid")) * spb))
        period = max(slice_n, int(max(0.03125, self.v("interval")) * spb))
        active = int(slice_n * clamp(self.v("chance"), 0, 1))
        K.k_beat_repeat(L, R, n, self.capL, self.capR, self.st, slice_n, period, active, clamp(self.v("mix"), 0, 1))


class EQThreeEffect(_BiquadBankEffect):
    kind = DeviceKind.eqThree
    BANDS = 2
    PARAMS = [P("low", "Low", -24, 24, "dB"), P("mid", "Mid", -24, 24, "dB"), P("high", "High", -24, 24, "dB"),
              P("lowFreq", "Low X", 60, 800, "Hz", True), P("highFreq", "High X", 800, 10000, "Hz", True)]
    DEFAULTS = {"low": 0.0, "mid": 0.0, "high": 0.0, "lowFreq": 250.0, "highFreq": 2500.0}

    def _band_specs(self):
        return [("lowShelf", self.values["lowFreq"], 0.7, self.values["low"]),
                ("highShelf", self.values["highFreq"], 0.7, self.values["high"])]

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_eq3(L, R, n, self.c, self.sL, self.sR, db_to_gain(self.v("mid")))


class ReduxEffect(ParamEffect):
    kind = DeviceKind.redux
    PARAMS = [P("bits", "Bits", 2, 24), P("downsample", "Downsample", 1, 64), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"bits": 12.0, "downsample": 1.0, "mix": 1.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.zeros(3)

    def reset(self):
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        steps = 2.0 ** clamp(self.v("bits"), 2, 24) - 1
        K.k_redux(L, R, n, self.st, steps, max(1, int(self.v("downsample"))), self.v("mix"))


class ResonatorEffect(_BiquadBankEffect):
    kind = DeviceKind.resonators
    BANDS = 5
    PARAMS = [P("root", "Root", 40, 1000, "Hz", True), P("decay", "Decay", 0, 1), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"root": 110.0, "decay": 0.6, "mix": 0.35}
    RATIOS = [1.0, 1.5, 2.0, 2.5, 3.0]

    def _band_specs(self):
        root, dec = self.values["root"], self.values["decay"]
        return [("peaking", min(self.sr * 0.45, root * r), 4 + dec * 30, 6 + dec * 10) for r in self.RATIOS]

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_resonator(L, R, n, self.c, self.sL, self.sR, self.v("mix"))


class DrumBussEffect(_BiquadBankEffect):
    kind = DeviceKind.drumBuss
    PARAMS = [P("drive", "Drive", 0, 1), P("boom", "Boom", 0, 1), P("transient", "Transient", 0, 1),
              P("crunch", "Crunch", 0, 1), P("output", "Output", -18, 12, "dB")]
    DEFAULTS = {"drive": 0.28, "boom": 0.32, "transient": 0.38, "crunch": 0.18, "output": 0.0}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.zeros(2)

    def _band_specs(self):
        return [("highpass", 28.0, 0.65, 0.0), ("peaking", 64.0, 1.1, self.values["boom"] * 8.0),
                ("highShelf", 7200.0, 0.8, 1.5 + self.values["crunch"] * 4.0)]

    def reset(self):
        super().reset()
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_drumbuss(L, R, n, self.c, self.sL, self.sR, self.st, 1.0 + self.v("drive") * 6.0, self.v("crunch"),
                     self.v("transient"), db_to_gain(self.v("output")))


class ErosionNoiseEffect(_BiquadBankEffect):
    kind = DeviceKind.erosion
    BANDS = 1
    PARAMS = [P("amount", "Amount", 0, 1), P("frequency", "Frequency", 250, 14000, "Hz", True), P("width", "Width", 0, 1),
              P("mode", "Mode", 0, 1), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"amount": 0.18, "frequency": 5200.0, "width": 0.45, "mode": 0.0, "mix": 0.38}

    def __init__(self, kind=DeviceKind.erosion):
        super().__init__(kind)
        self.st = np.array([0x726F6775 & 0xFFFFFFFF], dtype=np.float64)

    def _band_specs(self):
        return [("peaking", self.values["frequency"], 0.45 + self.values["width"] * 8.0, 9.0)]

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_erosion(L, R, n, self.c, self.sL, self.sR, self.st, self.v("amount"), self.v("mode") >= 0.5, self.v("mix"))


class VinylPolishEffect(_BiquadBankEffect):
    kind = DeviceKind.vinylDistortion
    BANDS = 2
    PARAMS = [P("drive", "Drive", 0, 1), P("dust", "Dust", 0, 1), P("warp", "Warp", 0, 1), P("age", "Age", 0, 1),
              P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"drive": 0.12, "dust": 0.10, "warp": 0.08, "age": 0.25, "mix": 0.55}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.array([0.0, 0x76696E79])

    def _band_specs(self):
        return [("lowpass", 10500 - self.values["age"] * 5500, 0.7, 0.0), ("highpass", 1800.0, 0.7, 0.0)]

    def reset(self):
        super().reset()
        self.st[0] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_vinyl(L, R, n, self.c, self.sL, self.sR, self.st, self.sr, self.v("drive"), self.v("dust"), self.v("warp"),
                  self.v("mix"))


class ChannelShaperEffect(_BiquadBankEffect):
    kind = DeviceKind.channelEQ
    PARAMS = [P("highpass", "HP", 20, 400, "Hz", True), P("body", "Body", -12, 12, "dB"), P("air", "Air", -12, 12, "dB"),
              P("drive", "Drive", 0, 1), P("output", "Output", -18, 12, "dB")]
    DEFAULTS = {"highpass": 30.0, "body": 0.0, "air": 0.0, "drive": 0.0, "output": 0.0}

    def _band_specs(self):
        return [("highpass", self.values["highpass"], 0.7, 0.0), ("peaking", 720.0, 0.9, self.values["body"]),
                ("highShelf", 9000.0, 0.7, self.values["air"])]

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_channel_shaper(L, R, n, self.c, self.sL, self.sR, 1.0 + self.v("drive") * 3.0, db_to_gain(self.v("output")))


FX_ARCHITECT_PRESETS = ["Riser", "Tonal Riser", "Impact", "Downlifter", "Noise Sweep"]
FX_ARCHITECT_PRESET_VALUES = [
    {"preset": 0, "length": 8, "intensity": .74, "root": 130.81, "sweep": .84, "tone": .62, "stereo": .48, "output": -9, "mix": 1},
    {"preset": 1, "length": 8, "intensity": .68, "root": 146.83, "sweep": .76, "tone": .50, "stereo": .36, "output": -10, "mix": 1},
    {"preset": 2, "length": 4, "intensity": .90, "root": 65.41, "sweep": .38, "tone": .36, "stereo": .24, "output": -7, "mix": 1},
    {"preset": 3, "length": 8, "intensity": .70, "root": 196.00, "sweep": .82, "tone": .48, "stereo": .58, "output": -10, "mix": 1},
    {"preset": 4, "length": 8, "intensity": .64, "root": 110.00, "sweep": .92, "tone": .74, "stereo": .70, "output": -12, "mix": 1},
]


class FXArchitectEffect(_BiquadBankEffect):
    kind = DeviceKind.fxArchitect
    PARAMS = [P("preset", "Preset", 0, 4), P("length", "Length", 0.5, 16, "s"), P("intensity", "Intensity", 0, 1),
              P("root", "Root", 32.7, 523.25, "Hz", True), P("sweep", "Sweep", 0, 1), P("tone", "Tone", 0, 1),
              P("stereo", "Stereo", 0, 1), P("output", "Output", -30, 6, "dB"), P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"preset": 0.0, "length": 4.0, "intensity": 0.72, "root": 130.81, "sweep": 0.78, "tone": 0.55,
                "stereo": 0.42, "output": -8.0, "mix": 1.0}

    def __init__(self, kind=None):
        self.tailL = np.zeros(65536, dtype=np.float32)
        self.tailR = np.zeros(65536, dtype=np.float32)
        super().__init__(kind)
        self.st = np.array([0.0, 0.0, 0.0, 0.0, 0x66786172])

    def set_param(self, pid, value):
        v = float(value)
        if pid == "preset":
            v = clamp(round(v), 0, 4)
        elif pid == "length":
            v = max(0.25, v)
        elif pid == "root":
            v = max(16.0, v)
        elif pid in ("intensity", "sweep", "tone", "stereo", "mix"):
            v = clamp(v, 0, 1)
        super().set_param(pid, v)

    def _band_specs(self):
        t, s, i, r = self.values["tone"], self.values["sweep"], self.values["intensity"], self.values["root"]
        return [("highpass", 35.0 + t * 260.0, 0.72, 0.0),
                ("peaking", max(80.0, r * (1.0 + t * 8.0)), 0.7 + s * 7.0, 2 + i * 8),
                ("lowpass", 900.0 + t * 15000.0, 0.7 + s * 1.4, 0.0)]

    def set_sample_rate(self, sr):
        self.sr = max(8000.0, float(sr))
        cap = max(2048, min(262144, int(self.sr * 2.0)))
        self.tailL = np.zeros(cap, dtype=np.float32)
        self.tailR = np.zeros(cap, dtype=np.float32)
        self._sig = None
        self._recompute()

    def reset(self):
        super().reset()
        self.st[:] = [0.0, 0.0, 0.0, 0.0, 0x66786172]
        self.tailL[:] = 0
        self.tailR[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        stereo = self.v("stereo")
        tap = max(1, min(len(self.tailL) - 1, int(self.sr * (0.045 + stereo * 0.12))))
        K.k_fx_architect(L, R, n, self.c, self.sL, self.sR, self.tailL, self.tailR, self.st, self.sr,
                         max(0.25, self.v("length")), int(clamp(round(self.v("preset")), 0, 4)), self.v("sweep"),
                         self.v("intensity"), self.v("root"), stereo, db_to_gain(self.v("output")), self.v("mix"), tap)


class StockCharacterEffect(_BiquadBankEffect):
    """Audible generic processor for stock devices without a bespoke model."""

    PARAMS = [P("intensity", "Intensity", 0, 1), P("tone", "Tone", 0, 1), P("motion", "Motion", 0, 1),
              P("mix", "Dry/Wet", 0, 1), P("output", "Output", -24, 12, "dB")]
    DEFAULTS = {"intensity": 0.5, "tone": 0.55, "motion": 0.0, "mix": 0.65, "output": 0.0}

    def __init__(self, kind: DeviceKind):
        self.kind = kind
        super().__init__(kind)
        if kind is DeviceKind.vectorDelay:
            self.values.update(mix=0.35, motion=0.25)
        elif kind in (DeviceKind.spectralTime, DeviceKind.granulator):
            self.values.update(mix=0.45, intensity=0.65, motion=0.35)
        elif kind in (DeviceKind.filterDelay, DeviceKind.grainDelay):
            self.values.update(mix=0.40, tone=0.65, motion=0.20)
        elif kind is DeviceKind.shifter:
            self.values.update(mix=0.45, motion=0.35)
        self.st = np.zeros(1)
        self._sig = None
        self._recompute()

    def set_param(self, pid, value):
        v = float(value) if pid == "output" else clamp(float(value), 0, 1)
        super().set_param(pid, v)

    def _band_specs(self):
        t = clamp(self.values["tone"], 0, 1)
        i = clamp(self.values["intensity"], 0, 1)
        return [("highpass", 28 + 120 * i, 0.7, 0.0), ("peaking", 180 + t * 4200, 0.8 + i * 4.0, -2 + i * 8),
                ("lowpass", 1800 + t * 15000, 0.75 + i * 0.6, 0.0)]

    def reset(self):
        super().reset()
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_stock_character(L, R, n, self.c, self.sL, self.sR, self.st, self.sr, clamp(self.v("mix"), 0, 1),
                            db_to_gain(self.v("output")), 1.0 + clamp(self.v("intensity"), 0, 1) * 3.5,
                            clamp(self.v("motion"), 0, 1))


class ShaperEffect(ParamEffect):
    kind = DeviceKind.shaper
    PARAMS = [P("drive", "Drive", 0, 36, "dB"), P("curve", "Curve", 0, 1), P("symmetry", "Symmetry", -1, 1),
              P("mix", "Dry/Wet", 0, 1), P("output", "Output", -24, 12, "dB")]
    DEFAULTS = {"drive": 12.0, "curve": 0.6, "symmetry": 0.0, "mix": 1.0, "output": 0.0}

    def process(self, L, R, n):
        if self.bypassed:
            return
        K.k_shaper(L, R, n, db_to_gain(self.v("drive")), clamp(self.v("curve"), 0, 1),
                   clamp(self.v("symmetry"), -1, 1) * 0.35, clamp(self.v("mix"), 0, 1), db_to_gain(self.v("output")))


class VocoderEffect(_BiquadBankEffect):
    kind = DeviceKind.vocoder
    BANDS = 2
    PARAMS = [P("carrier", "Carrier", 40, 880, "Hz", True), P("formant", "Formant", 0, 1), P("robot", "Robot", 0, 1),
              P("mix", "Dry/Wet", 0, 1)]
    DEFAULTS = {"carrier": 110.0, "formant": 0.55, "robot": 0.75, "mix": 0.65}

    def __init__(self, kind=None):
        super().__init__(kind)
        self.st = np.zeros(2)

    def _band_specs(self):
        f = self.values["formant"]
        return [("peaking", 250 + clamp(f, 0, 1) * 3200, 3.0, 9.0), ("highShelf", 4500.0, 0.8, -3 + f * 8)]

    def reset(self):
        super().reset()
        self.st[:] = 0

    def process(self, L, R, n):
        if self.bypassed:
            return
        self._recompute()
        K.k_vocoder(L, R, n, self.c, self.sL, self.sR, self.st, self.sr, max(20.0, self.v("carrier")),
                    clamp(self.v("robot"), 0, 1), clamp(self.v("mix"), 0, 1))


class AnalyzerUtilityEffect(AudioEffect):
    """Spectrum / tuner / LFO / envelope follower: pass-through with live meters."""

    PARAMS = [P("peak", "Peak", 0, 1), P("rms", "RMS", 0, 1), P("activity", "Activity", 0, 1),
              P("rate", "Rate", 0.01, 20, "Hz")]

    def __init__(self, kind: DeviceKind):
        super().__init__()
        self.kind = kind
        self.peak = 0.0
        self.rms = 0.0
        self.zc = 0.0
        self.spectrum = np.zeros(64, dtype=np.float32)
        self.detected_hz = 0.0

    @property
    def automatable_params(self):
        return self.PARAMS

    def set_param(self, pid, v):
        pass

    def get_param(self, pid):
        if pid == "peak":
            return self.peak
        if pid == "rms":
            return self.rms
        if pid == "activity":
            return min(1.0, self.zc / max(1.0, self.sr * 0.02))
        if pid == "rate":
            return 1.0
        return 0.0

    def reset(self):
        self.peak = self.rms = self.zc = 0.0

    def process(self, L, R, n):
        if self.bypassed or n == 0:
            return
        m = (L[:n] + R[:n]) * 0.5
        p = float(np.max(np.abs(m)))
        r = float(np.sqrt(np.mean(m.astype(np.float64) ** 2)))
        zc = int(np.count_nonzero(np.diff(np.signbit(m))))
        self.peak = self.peak * 0.85 + p * 0.15
        self.rms = self.rms * 0.85 + r * 0.15
        self.zc = self.zc * 0.85 + zc * 0.15
        if self.kind in (DeviceKind.spectrum, DeviceKind.tuner) and n >= 256:
            win = np.hanning(n)
            mag = np.abs(np.fft.rfft(m * win))
            if self.kind is DeviceKind.spectrum:
                edges = np.logspace(np.log10(1), np.log10(len(mag) - 1), 65).astype(int)
                bands = np.array([mag[edges[i]:max(edges[i] + 1, edges[i + 1])].mean() for i in range(64)])
                self.spectrum = (self.spectrum * 0.7 + 0.3 * (20 * np.log10(bands + 1e-9))).astype(np.float32)
            else:
                k = int(np.argmax(mag[1:]) + 1)
                self.detected_hz = k * self.sr / n

    def meter_values(self):
        return {"peak": self.peak, "rms": self.rms, "hz": self.detected_hz}


class RackPassThroughEffect(ParamEffect):
    PARAMS = [P("chain", "Chain", 0, 7), P("macro1", "Macro 1", 0, 1), P("macro2", "Macro 2", 0, 1),
              P("macro3", "Macro 3", 0, 1), P("macro4", "Macro 4", 0, 1)]
    DEFAULTS = {"chain": 0.0, "macro1": 0.0, "macro2": 0.0, "macro3": 0.0, "macro4": 0.0}

    def __init__(self, kind: DeviceKind):
        self.kind = kind
        super().__init__(kind)

    def process(self, L, R, n):
        return


class MIDIUtilityEffect(ParamEffect):
    """MIDI-only devices: transparent on audio; the engine reads params while scheduling."""

    def __init__(self, kind: DeviceKind, params: list[ParamInfo], defaults: dict[str, float]):
        self.kind = kind
        self.PARAMS = params
        self.DEFAULTS = {p.id: (p.min + p.max) * 0.5 for p in params}
        self.DEFAULTS.update(defaults)
        super().__init__(kind)

    def process(self, L, R, n):
        return


MIDI_FX_SPECS: dict[DeviceKind, tuple[list[ParamInfo], dict[str, float]]] = {
    DeviceKind.arpeggiator: ([P("rate", "Rate", 0.125, 1.0, "beats"), P("octaves", "Octaves", 1, 4),
                              P("gate", "Gate", 0.05, 0.95), P("swing", "Swing", 0, 0.75)],
                             {"rate": 0.25, "octaves": 2, "gate": 0.45, "swing": 0.0}),
    DeviceKind.chord: ([P("third", "Third", 0, 1), P("fifth", "Fifth", 0, 1), P("seventh", "Seventh", 0, 1),
                        P("octave", "Octave", 0, 1)], {"third": 1, "fifth": 1, "seventh": 0, "octave": 0}),
    DeviceKind.pitch: ([P("transpose", "Transpose", -24, 24, "st"), P("octave", "Octave", -2, 2),
                        P("fold", "Fold 0-127", 0, 1)], {"transpose": 0, "octave": 0, "fold": 1}),
    DeviceKind.tune: ([P("amount", "Amount", 0, 1), P("strict", "Strict", 0, 1)], {"amount": 1, "strict": 1}),
    DeviceKind.scale: ([P("amount", "Amount", 0, 1), P("strict", "Strict", 0, 1)], {"amount": 1, "strict": 1}),
    DeviceKind.velocity: ([P("gain", "Gain", 0, 2), P("compress", "Compress", 0, 1), P("random", "Humanize", 0, 0.35)],
                          {"gain": 1, "compress": 0, "random": 0}),
    DeviceKind.noteLength: ([P("gate", "Gate", 0.05, 2.0), P("minimum", "Minimum", 0.03, 1.0, "beats")],
                            {"gate": 0.9, "minimum": 0.08}),
    DeviceKind.random: ([P("chance", "Chance", 0, 1), P("choices", "Choices", 1, 7), P("scale", "Scale Safe", 0, 1)],
                        {"chance": 0, "choices": 3, "scale": 1}),
    DeviceKind.bouncyNotes: ([P("octave", "Octave Pop", 0, 1), P("fifth", "Fifth Pop", 0, 1),
                              P("velocity", "Bounce Vel", 0, 1)], {"octave": 0.5, "fifth": 0.0, "velocity": 0.75}),
    DeviceKind.dubstepWrangler: ([P("wobble", "Wobble", 0, 1), P("growl", "Growl", 0, 1), P("space", "Space", 0, 1)], {}),
}
