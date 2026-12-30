"""Per-sample DSP kernels (numba-jitted). Transliterated from the Swift sources:
Instruments/DSP.swift, Effects/Effects.swift, Effects/StockDSP.swift,
Instruments/Instruments.swift and Instruments/Drums.swift.

Conventions
-----------
* Audio buffers are float32 1-D arrays processed in place.
* Scalar state lives in small float64 arrays (`st`) so kernels stay pure.
* Noise uses a 32-bit LCG held in an int64 state slot.
"""
from __future__ import annotations

import math

import numpy as np

from .jit import njit

TWO_PI = 2.0 * math.pi


# ---------------------------------------------------------------- primitives

@njit
def lcg_noise(st, idx):
    """Bipolar noise in [-1, 1). `st[idx]` holds the 32-bit state."""
    r = (int(st[idx]) * 1664525 + 1013904223) & 0xFFFFFFFF
    st[idx] = r
    return r / 2147483648.0 - 1.0


@njit
def biquad_tick(x, c, s):
    """Transposed direct form II. c=[b0,b1,b2,a1,a2], s=[z1,z2]."""
    y = c[0] * x + s[0]
    s[0] = c[1] * x - c[3] * y + s[1]
    s[1] = c[2] * x - c[4] * y
    return y


@njit
def poly_blep(t, dt):
    if t < dt:
        x = t / dt
        return x + x - x * x - 1.0
    elif t > 1.0 - dt:
        x = (t - 1.0) / dt
        return x * x + x + x + 1.0
    return 0.0


@njit
def osc_tick(ph, i, freq, sr, wave):
    """Band-limited oscillator. wave: 0 sine, 1 triangle, 2 saw, 3 square. ph[i] = phase."""
    phase = ph[i]
    dt = freq / sr
    if wave == 0:
        v = math.sin(TWO_PI * phase)
    elif wave == 1:
        v = 2.0 * abs(2.0 * (phase - math.floor(phase + 0.5))) - 1.0
    elif wave == 2:
        v = 2.0 * phase - 1.0
        v -= poly_blep(phase, dt)
    else:
        v = 1.0 if phase < 0.5 else -1.0
        v += poly_blep(phase, dt)
        t2 = phase + 0.5 - math.floor(phase + 0.5)
        v -= poly_blep(t2, dt)
    phase += dt
    if phase >= 1.0:
        phase -= 1.0
    ph[i] = phase
    return v


@njit
def adsr_tick(env, a, d, s, r, sr):
    """env = [stage, level]; stage 0 idle, 1 attack, 2 decay, 3 sustain, 4 release."""
    stage = env[0]
    level = env[1]
    if stage == 0:
        level = 0.0
    elif stage == 1:
        level += 1.0 / max(a * sr, 1.0)
        if level >= 1.0:
            level = 1.0
            stage = 2
    elif stage == 2:
        level -= (1.0 - s) / max(d * sr, 1.0)
        if level <= s:
            level = s
            stage = 3
    elif stage == 3:
        level = s
    else:
        level -= s / max(r * sr, 1.0)
        if level <= 0.0:
            level = 0.0
            stage = 0
    env[0] = stage
    env[1] = level
    return level


@njit
def svf_tick(x, f, cutoff, res, mode, sr):
    """Cytomic TPT state-variable filter. f=[ic1eq, ic2eq]; mode 0 LP, 1 HP, 2 BP."""
    fc = min(max(cutoff, 20.0), sr * 0.45)
    g = math.tan(math.pi * fc / sr)
    k = 2.0 - 1.98 * min(max(res, 0.0), 1.0)
    a1 = 1.0 / (1.0 + g * (g + k))
    a2 = g * a1
    a3 = g * a2
    v3 = x - f[1]
    v1 = a1 * f[0] + a2 * v3
    v2 = f[1] + a2 * f[0] + a3 * v3
    f[0] = 2.0 * v1 - f[0]
    f[1] = 2.0 * v2 - f[1]
    if mode == 0:
        return v2
    elif mode == 2:
        return v1
    return x - k * v1 - v2


@njit
def tanh_approx(x):
    x2 = x * x
    return x * (27.0 + x2) / (27.0 + 9.0 * x2)


# ---------------------------------------------------------------- generic

@njit
def k_gain_mix(L, R, n, gain, mix):
    dry = 1.0 - mix
    for i in range(n):
        l = L[i]
        r = R[i]
        L[i] = l * dry + (l * gain) * mix
        R[i] = r * dry + (r * gain) * mix


@njit
def k_mono_collapse(L, R, n):
    for i in range(n):
        m = (L[i] + R[i]) * 0.5
        L[i] = m
        R[i] = m


@njit
def k_biquad_chain(L, R, n, coeffs, sL, sR, enabled):
    """Series biquads (EQ Eight). coeffs (k,5); sL/sR (k,2); enabled (k,) bool-ish."""
    k = coeffs.shape[0]
    for i in range(n):
        xl = float(L[i])
        xr = float(R[i])
        for b in range(k):
            if enabled[b] != 0:
                xl = biquad_tick(xl, coeffs[b], sL[b])
                xr = biquad_tick(xr, coeffs[b], sR[b])
        L[i] = xl
        R[i] = xr


# ---------------------------------------------------------------- Freeverb

@njit
def k_reverb(L, R, n, cbL, cbR, clen, cidx, cstoreL, cstoreR, abL, abR, alen, aidx,
             fb, d1, d2, wet, dry, width):
    """Stereo Freeverb. Buffers are (count, maxlen) 2-D arrays, lengths per line.
    cidx/aidx are (2, count) index arrays (row 0 = left, row 1 = right)."""
    nc = cbL.shape[0]
    na = abL.shape[0]
    for s in range(n):
        inL = L[s] * 0.015
        inR = R[s] * 0.015
        oL = 0.0
        oR = 0.0
        for c in range(nc):
            # left
            ln = clen[0, c]
            j = cidx[0, c]
            y = cbL[c, j]
            cstoreL[c] = y * d2 + cstoreL[c] * d1
            cbL[c, j] = inL + cstoreL[c] * fb
            cidx[0, c] = (j + 1) % ln
            oL += y
            # right
            ln = clen[1, c]
            j = cidx[1, c]
            y = cbR[c, j]
            cstoreR[c] = y * d2 + cstoreR[c] * d1
            cbR[c, j] = inR + cstoreR[c] * fb
            cidx[1, c] = (j + 1) % ln
            oR += y
        for a in range(na):
            ln = alen[0, a]
            j = aidx[0, a]
            b = abL[a, j]
            y = -oL + b
            abL[a, j] = oL + b * 0.5
            aidx[0, a] = (j + 1) % ln
            oL = y
            ln = alen[1, a]
            j = aidx[1, a]
            b = abR[a, j]
            y = -oR + b
            abR[a, j] = oR + b * 0.5
            aidx[1, a] = (j + 1) % ln
            oR = y
        wL = oL * width + oR * (1.0 - width)
        wR = oR * width + oL * (1.0 - width)
        L[s] = L[s] * dry + wL * wet
        R[s] = R[s] * dry + wR * wet


# ---------------------------------------------------------------- Delay

@njit
def k_delay(L, R, n, bufL, bufR, st, d, fb, wet, dry, a, pp):
    """st = [wIdx, lpL, lpR]."""
    cap = bufL.shape[0]
    w = int(st[0])
    lpL = st[1]
    lpR = st[2]
    for i in range(n):
        r = (w - d + cap) % cap
        dL = bufL[r]
        dR = bufR[r]
        lpL = dL * (1.0 - a) + lpL * a
        lpR = dR * (1.0 - a) + lpR * a
        bufL[w] = L[i] + (lpL * (1.0 - pp) + lpR * pp) * fb
        bufR[w] = R[i] + (lpR * (1.0 - pp) + lpL * pp) * fb
        w = (w + 1) % cap
        L[i] = L[i] * dry + dL * wet
        R[i] = R[i] * dry + dR * wet
    st[0] = w
    st[1] = lpL
    st[2] = lpR


# ---------------------------------------------------------------- Auto filter

@njit
def k_autofilter(L, R, n, fL, fR, st, sr, base, res, env_amt, lfo_amt, lfo_rate):
    """st = [env, lfoPhase]."""
    env = st[0]
    ph = st[1]
    for i in range(n):
        rect = (abs(L[i]) + abs(R[i])) * 0.5
        env += (0.01 if rect > env else 0.0005) * (rect - env)
        ph += lfo_rate / sr
        if ph >= 1.0:
            ph -= 1.0
        cutoff = min(max(base + env * env_amt + math.sin(TWO_PI * ph) * lfo_amt, 40.0), sr * 0.45)
        L[i] = svf_tick(L[i], fL, cutoff, res, 0, sr)
        R[i] = svf_tick(R[i], fR, cutoff, res, 0, sr)
    st[0] = env
    st[1] = ph


# ---------------------------------------------------------------- Dynamics

@njit
def _comp_gain_db(env_db, thr, ratio, knee):
    over = env_db - thr
    if over > knee / 2.0:
        return thr + over / ratio - env_db
    elif over > -knee / 2.0:
        x = over + knee / 2.0
        return ((1.0 / ratio - 1.0) * x * x) / (2.0 * knee)
    return 0.0


@njit
def k_compressor(L, R, n, scL, scR, use_sc, sc_mix, st, atk, rel, thr, ratio, knee, makeup):
    """st=[envDB, lastGR]. Dynamics Compressor (stereo linked, optional sidechain)."""
    env_db = st[0]
    gr = 0.0
    for i in range(n):
        program = max(abs(L[i]), abs(R[i]))
        if use_sc:
            det = max(abs(scL[i]), abs(scR[i]))
            peak = max(program * (1.0 - sc_mix), det * sc_mix)
        else:
            peak = program
        level_db = 20.0 * math.log10(max(peak, 1e-6))
        coef = atk if level_db > env_db else rel
        env_db = level_db + coef * (env_db - level_db)
        gr = _comp_gain_db(env_db, thr, ratio, knee)
        g = 10.0 ** (gr / 20.0) * makeup
        L[i] *= g
        R[i] *= g
    st[0] = env_db
    st[1] = gr


@njit
def _glue_gr(level_db, thr, ratio, knee, rng):
    r = max(1.0, ratio)
    knee = max(0.0, knee)
    over = level_db - thr
    gr = 0.0
    if knee > 0:
        if over <= -knee / 2.0:
            gr = 0.0
        elif over >= knee / 2.0:
            gr = over * (1.0 / r - 1.0)
        else:
            x = over + knee / 2.0
            gr = (1.0 / r - 1.0) * x * x / (2.0 * knee)
    elif over > 0:
        gr = over * (1.0 / r - 1.0)
    return max(gr, -max(0.1, rng))


@njit
def k_glue(L, R, n, detL, detR, blend, st, atk, rel, thr, ratio, knee, rng, makeup_db, auto_makeup,
           wet, drive):
    """st=[envDB, lastGR]."""
    env_db = st[0]
    dry = 1.0 - wet
    sat_in = 1.0 + drive * 2.5
    sat_norm = math.tanh(sat_in)
    gr = 0.0
    for i in range(n):
        dl = L[i]
        dr = R[i]
        prog = max(abs(dl), abs(dr))
        scp = max(abs(detL[i]), abs(detR[i]))
        det = max(1.0e-9, prog * (1.0 - blend) + scp * blend)
        level_db = 20.0 * math.log10(det)
        coef = atk if level_db > env_db else rel
        env_db = level_db + coef * (env_db - level_db)
        gr = _glue_gr(env_db, thr, ratio, knee, rng)
        auto_db = min(max(-gr * 0.45, 0.0), 9.0) if auto_makeup >= 0.5 else 0.0
        lin = 10.0 ** ((gr + makeup_db + auto_db) / 20.0)
        wl = dl * lin
        wr = dr * lin
        if drive > 0.001:
            wl = math.tanh(wl * sat_in) / sat_norm
            wr = math.tanh(wr * sat_in) / sat_norm
        L[i] = dl * dry + wl * wet
        R[i] = dr * dry + wr * wet
    st[0] = env_db
    st[1] = gr


@njit
def k_gate(L, R, n, st, th, floor_g, atk, rel):
    env = st[0]
    for i in range(n):
        level = max(abs(L[i]), abs(R[i]))
        target = 1.0 if level > th else floor_g
        c = atk if target > env else rel
        env = target + c * (env - target)
        L[i] *= env
        R[i] *= env
    st[0] = env


@njit
def k_limiter(L, R, n, lookL, lookR, st, ceiling, drive_into, rel, clip_amt, out):
    """st=[index, envGain]."""
    cap = lookL.shape[0]
    idx = int(st[0])
    env = st[1]
    for i in range(n):
        inL = L[i]
        inR = R[i]
        dl = lookL[idx]
        dr = lookR[idx]
        lookL[idx] = inL
        lookR[idx] = inR
        idx = (idx + 1) % cap
        det = max(abs(inL), abs(inR)) * drive_into
        target = ceiling / max(det, 0.000001) if det > ceiling else 1.0
        if target < env:
            env = target
        else:
            env = target + rel * (env - target)
        l = dl * drive_into * env
        r = dr * drive_into * env
        if clip_amt > 0:
            cl = math.tanh(l / max(0.0001, ceiling)) * ceiling
            cr = math.tanh(r / max(0.0001, ceiling)) * ceiling
            l = l * (1.0 - clip_amt) + cl * clip_amt
            r = r * (1.0 - clip_amt) + cr * clip_amt
        L[i] = min(max(l, -ceiling), ceiling) * out
        R[i] = min(max(r, -ceiling), ceiling) * out
    st[0] = idx
    st[1] = env


# ---------------------------------------------------------------- Pitch corrector

@njit
def _nearest_in_key(midi, key_root, mask):
    r = round(midi)
    for d in (0, 1, -1, 2, -2, 3, -3):
        c = int(r) + d
        pc = ((c - key_root) % 12 + 12) % 12
        if mask & (1 << pc):
            return float(c)
    return r


@njit
def _tune_update_ratio(window, sr, key_root, mask):
    N = window.shape[0]
    best_lag = 0
    best = 0.0
    min_lag = int(sr / 1000.0)
    max_lag = int(sr / 60.0)
    lag = min_lag
    while lag < min(max_lag, N // 2):
        c = 0.0
        for i in range(N - lag):
            c += window[i] * window[i + lag]
        if c > best:
            best = c
            best_lag = lag
        lag += 1
    if best_lag <= 0 or best <= 0.01:
        return 1.0
    freq = sr / best_lag
    midi = 69.0 + 12.0 * math.log2(freq / 440.0)
    target = _nearest_in_key(midi, key_root, mask)
    tf = 440.0 * 2.0 ** ((target - 69.0) / 12.0)
    ratio = tf / freq
    if not math.isfinite(ratio) or ratio < 0.5 or ratio > 2.0:
        return 1.0
    return ratio


@njit
def k_tune(L, R, n, window, line, st, sr, amount, mode, key_root, mask):
    """st=[wpos, ratio, readPos, lwrite]."""
    wpos = int(st[0])
    ratio = st[1]
    read_pos = st[2]
    lw = int(st[3])
    cap = line.shape[0]
    wn = window.shape[0]
    for i in range(n):
        mono = (L[i] + R[i]) * 0.5
        window[wpos] = mono
        wpos = (wpos + 1) % wn
        if wpos == 0:
            ratio = _tune_update_ratio(window, sr, key_root, mask)
        line[lw] = mono
        speed = 1.0 + (ratio - 1.0) * amount * (0.3 + 0.7 * (mode / 2.0))
        read_pos += speed
        if read_pos >= cap:
            read_pos -= cap
        i0 = int(read_pos) % cap
        i1 = (i0 + 1) % cap
        frac = read_pos - math.floor(read_pos)
        out = line[i0] * (1.0 - frac) + line[i1] * frac
        L[i] = out
        R[i] = out
        lw = (lw + 1) % cap
    st[0] = wpos
    st[1] = ratio
    st[2] = read_pos
    st[3] = lw


# ---------------------------------------------------------------- Stock DSP tier

@njit
def k_align(L, R, n, bufL, bufR, st, d, inv):
    cap = bufL.shape[0]
    idx = int(st[0])
    for i in range(n):
        bufL[idx] = L[i]
        bufR[idx] = R[i]
        r = (idx - d + cap) % cap
        L[i] = bufL[r] * inv
        R[i] = bufR[r] * inv
        idx = (idx + 1) % cap
    st[0] = idx


@njit
def k_utility(L, R, n, g, w, bal, make_mono, inv_l, inv_r, swap):
    lg = 1.0 - bal if bal > 0 else 1.0
    rg = 1.0 + bal if bal < 0 else 1.0
    for i in range(n):
        l = L[i]
        r = R[i]
        if swap:
            l, r = r, l
        mid = (l + r) * 0.5
        side = (l - r) * 0.5 * w
        l = mid + side
        r = mid - side
        if make_mono:
            l = mid
            r = mid
        L[i] = l * g * lg * inv_l
        R[i] = r * g * rg * inv_r


@njit
def k_saturator(L, R, n, st, drive, out, wet, a):
    """st=[lpL, lpR]."""
    dry = 1.0 - wet
    lpL = st[0]
    lpR = st[1]
    for i in range(n):
        dl = L[i]
        dr = R[i]
        wl = math.tanh(dl * drive)
        wr = math.tanh(dr * drive)
        lpL += (wl - lpL) * (0.03 + 0.35 * a)
        lpR += (wr - lpR) * (0.03 + 0.35 * a)
        wl = lpL + (wl - lpL) * (0.25 + 1.5 * a)
        wr = lpR + (wr - lpR) * (0.25 + 1.5 * a)
        L[i] = (dl * dry + wl * wet) * out
        R[i] = (dr * dry + wr * wet) * out
    st[0] = lpL
    st[1] = lpR


@njit
def k_serial3_wet(L, R, n, c, sL, sR, wet):
    """Three biquads in series on the wet path (Cabinet: hp→mid→lp)."""
    dry = 1.0 - wet
    for i in range(n):
        l = float(L[i])
        r = float(R[i])
        wl = biquad_tick(l, c[0], sL[0])
        wl = biquad_tick(wl, c[1], sL[1])
        wl = biquad_tick(wl, c[2], sL[2])
        wr = biquad_tick(r, c[0], sR[0])
        wr = biquad_tick(wr, c[1], sR[1])
        wr = biquad_tick(wr, c[2], sR[2])
        L[i] = l * dry + wl * wet
        R[i] = r * dry + wr * wet


@njit
def k_autopan(L, R, n, st, sr, rate, amount, shape):
    ph = st[0]
    for i in range(n):
        ph += rate / sr
        if ph >= 1.0:
            ph -= 1.0
        lfo = math.sin(TWO_PI * ph)
        if shape > 0.5:
            lfo = 1.0 if lfo >= 0 else -1.0
        pan = lfo * amount
        lg = 1.0 - pan if pan > 0 else 1.0
        rg = 1.0 + pan if pan < 0 else 1.0
        L[i] *= lg
        R[i] *= rg
    st[0] = ph


@njit
def k_chorus(L, R, n, bufL, bufR, st, sr, rate, depth_ms, base_ms, fb, wet):
    """st=[phase, idx]."""
    cap = bufL.shape[0]
    ph = st[0]
    idx = int(st[1])
    dry = 1.0 - wet
    for i in range(n):
        ph += rate / sr
        if ph >= 1.0:
            ph -= 1.0
        dms = base_ms + depth_ms * (0.5 + 0.5 * math.sin(TWO_PI * ph))
        d = min(cap - 2, max(1, int(dms * 0.001 * sr)))
        r = (idx - d + cap) % cap
        dl = bufL[r]
        dr = bufR[r]
        bufL[idx] = L[i] + dl * fb
        bufR[idx] = R[i] + dr * fb
        idx = (idx + 1) % cap
        L[i] = L[i] * dry + dl * wet
        R[i] = R[i] * dry + dr * wet
    st[0] = ph
    st[1] = idx


@njit
def k_beat_repeat(L, R, n, capL, capR, st, slice_n, period, active, wet):
    """st=[play, write, stutterOffset]."""
    cap = capL.shape[0]
    play = int(st[0])
    write = int(st[1])
    off = int(st[2])
    dry = 1.0 - wet
    wrap = max(1, period * 128)
    for i in range(n):
        dl = L[i]
        dr = R[i]
        ph = write % period
        gate = active > 0 and ph < active and write > slice_n
        if ph == 0:
            off = (write - slice_n + cap) % cap
            play = 0
        capL[write % cap] = dl
        capR[write % cap] = dr
        if gate:
            rd = (off + (play % slice_n)) % cap
            L[i] = dl * dry + capL[rd] * wet
            R[i] = dr * dry + capR[rd] * wet
            play += 1
        else:
            L[i] = dl
            R[i] = dr
            play = 0
        write = (write + 1) % wrap
    st[0] = play
    st[1] = write
    st[2] = off


@njit
def k_eq3(L, R, n, c, sL, sR, mg):
    for i in range(n):
        l = biquad_tick(float(L[i]), c[0], sL[0])
        l = biquad_tick(l, c[1], sL[1])
        r = biquad_tick(float(R[i]), c[0], sR[0])
        r = biquad_tick(r, c[1], sR[1])
        L[i] = l * mg
        R[i] = r * mg


@njit
def k_redux(L, R, n, st, steps, ds, wet):
    """st=[holdL, holdR, counter]."""
    dry = 1.0 - wet
    hl = st[0]
    hr = st[1]
    counter = int(st[2])
    for i in range(n):
        if counter == 0:
            hl = round(L[i] * steps) / steps
            hr = round(R[i] * steps) / steps
        counter = (counter + 1) % ds
        L[i] = L[i] * dry + hl * wet
        R[i] = R[i] * dry + hr * wet
    st[0] = hl
    st[1] = hr
    st[2] = counter


@njit
def k_resonator(L, R, n, c, sL, sR, wet):
    dry = 1.0 - wet
    k = c.shape[0]
    for i in range(n):
        l = float(L[i])
        r = float(R[i])
        rl = 0.0
        rr = 0.0
        for b in range(k):
            rl += biquad_tick(l, c[b], sL[b])
            rr += biquad_tick(r, c[b], sR[b])
        L[i] = L[i] * dry + (rl / k) * wet
        R[i] = R[i] * dry + (rr / k) * wet


@njit
def k_drumbuss(L, R, n, c, sL, sR, st, d, cr, tr, out):
    """c: [hp, boom, air]. st=[envL, envR]."""
    envL = st[0]
    envR = st[1]
    for i in range(n):
        dl = L[i]
        dr = R[i]
        pl = abs(dl)
        pr = abs(dr)
        envL += (pl - envL) * (0.25 if pl > envL else 0.0025)
        envR += (pr - envR) * (0.25 if pr > envR else 0.0025)
        snapL = min(max((pl - envL) * 3.0, -0.25), 0.45) * tr
        snapR = min(max((pr - envR) * 3.0, -0.25), 0.45) * tr
        sgl = 1.0 if dl > 0 else (-1.0 if dl < 0 else 0.0)
        sgr = 1.0 if dr > 0 else (-1.0 if dr < 0 else 0.0)
        l = biquad_tick(dl + sgl * snapL, c[0], sL[0])
        r = biquad_tick(dr + sgr * snapR, c[0], sR[0])
        l = biquad_tick(l, c[1], sL[1])
        r = biquad_tick(r, c[1], sR[1])
        crl = round(l * 96.0) / 96.0
        crr = round(r * 96.0) / 96.0
        l = l * (1.0 - cr) + crl * cr
        r = r * (1.0 - cr) + crr * cr
        l = math.tanh(l * d) / max(1.0, d * 0.52)
        r = math.tanh(r * d) / max(1.0, d * 0.52)
        l = biquad_tick(l, c[2], sL[2])
        r = biquad_tick(r, c[2], sR[2])
        L[i] = min(max(l * out, -1.2), 1.2)
        R[i] = min(max(r * out, -1.2), 1.2)
    st[0] = envL
    st[1] = envR


@njit
def k_erosion(L, R, n, c, sL, sR, st, amt, ring, wet):
    """st=[rng]."""
    dry = 1.0 - wet
    for i in range(n):
        n1 = biquad_tick(lcg_noise(st, 0), c[0], sL[0])
        n2 = biquad_tick(lcg_noise(st, 0), c[0], sR[0])
        l = L[i]
        r = R[i]
        if ring:
            el = l * (1.0 + n1 * amt * 2.5)
            er = r * (1.0 + n2 * amt * 2.5)
        else:
            el = l + n1 * amt
            er = r + n2 * amt
        L[i] = l * dry + math.tanh(el) * wet
        R[i] = r * dry + math.tanh(er) * wet


@njit
def k_vinyl(L, R, n, c, sL, sR, st, sr, drive, dust, warp, wet):
    """c=[toneLP, dustHP]; sL/sR = [tone, dust]; st=[phase, rng]."""
    dry = 1.0 - wet
    d = 1.0 + drive * 5.0
    ph = st[0]
    for i in range(n):
        ph += 1.0 / max(1.0, sr)
        wow = 1.0 + math.sin(TWO_PI * 0.45 * ph) * warp * 0.04 + math.sin(TWO_PI * 3.2 * ph) * warp * 0.012
        a = lcg_noise(st, 1)
        crl = (lcg_noise(st, 1) * 0.45 if abs(a) > 0.985 else lcg_noise(st, 1) * 0.012) * dust
        b = lcg_noise(st, 1)
        crr = (lcg_noise(st, 1) * 0.45 if abs(b) > 0.985 else lcg_noise(st, 1) * 0.012) * dust
        l = biquad_tick(L[i] * wow, c[0], sL[0])
        r = biquad_tick(R[i] / max(0.9, wow), c[0], sR[0])
        l = math.tanh(l * d) / max(1.0, d * 0.6) + biquad_tick(crl, c[1], sL[1])
        r = math.tanh(r * d) / max(1.0, d * 0.6) + biquad_tick(crr, c[1], sR[1])
        L[i] = L[i] * dry + l * wet
        R[i] = R[i] * dry + r * wet
    st[0] = ph


@njit
def k_channel_shaper(L, R, n, c, sL, sR, d, out):
    for i in range(n):
        l = biquad_tick(float(L[i]), c[0], sL[0])
        r = biquad_tick(float(R[i]), c[0], sR[0])
        l = biquad_tick(l, c[1], sL[1])
        r = biquad_tick(r, c[1], sR[1])
        l = biquad_tick(l, c[2], sL[2])
        r = biquad_tick(r, c[2], sR[2])
        L[i] = math.tanh(l * d) / max(1.0, d * 0.7) * out
        R[i] = math.tanh(r * d) / max(1.0, d * 0.7) * out


@njit
def _soft_saw(p):
    s = 2.0 * (p - math.floor(p + 0.5))
    return math.tanh(s * 2.0)


@njit
def k_fx_architect(L, R, n, c, sL, sR, tailL, tailR, st, sr, cycle, idx, sweep, intensity, root_hz,
                   stereo, out, wet, tail_tap):
    """c=[hp, peak, lp]; st=[phase, oscPhase, subPhase, delayIndex, rng]."""
    dry = 1.0 - wet
    drive = 1.0 + intensity * 2.5
    tail_fb = 0.18 + intensity * 0.38
    cap = tailL.shape[0]
    ph = st[0]
    osc = st[1]
    sub = st[2]
    di = int(st[3])
    for i in range(n):
        ph += 1.0 / (sr * cycle)
        if ph >= 1.0:
            ph -= math.floor(ph)
        p = ph
        rise = p ** (0.55 + (1.0 - sweep) * 1.2)
        fall = (1.0 - p) ** 1.2
        click = math.exp(-p * (18.0 + intensity * 34.0))
        shimmer = math.sin(TWO_PI * (p * (8.0 + sweep * 40.0) + p * p * (12.0 + sweep * 80.0)))
        if idx == 3:
            expo = 4.0 * (1.0 - p)
        else:
            expo = 0.25 + 4.75 * p
        sweep_f = max(35.0, root_hz * 2.0 ** (expo * sweep))
        osc += sweep_f / sr
        sub += max(18.0, sweep_f * 0.5) / sr
        if osc >= 1.0:
            osc -= math.floor(osc)
        if sub >= 1.0:
            sub -= math.floor(sub)
        nz = lcg_noise(st, 4)
        nz2 = lcg_noise(st, 4)
        if idx == 1:
            env = rise * (0.18 + intensity)
            tone_sig = math.sin(TWO_PI * osc) * 0.62 + _soft_saw(osc) * 0.22 + math.sin(TWO_PI * sub) * 0.16
            fxl = tone_sig * env + nz * env * (0.05 + 0.08)
            fxr = (tone_sig * (1.0 - stereo * 0.18) + nz2 * stereo * 0.22) * env
        elif idx == 2:
            body = math.sin(TWO_PI * sub) * click * (1.8 + intensity)
            thw = (nz if abs(nz) > 0.78 else nz * 0.25) * click * (1.2 + intensity)
            fxl = body + thw
            fxr = body * 0.95 + (nz2 if abs(nz2) > 0.80 else nz2 * 0.25) * click * (1.1 + intensity)
        elif idx == 3:
            env = fall * (0.20 + intensity)
            fxl = (nz * 0.55 + shimmer * 0.30 + _soft_saw(osc) * 0.15) * env
            fxr = (nz2 * 0.55 - shimmer * 0.24 + _soft_saw(osc + 0.015) * 0.15) * env
        elif idx == 4:
            env = math.sin(math.pi * p) * (0.24 + intensity)
            fxl = (nz * 0.70 + shimmer * 0.20) * env
            fxr = (nz2 * 0.70 - shimmer * 0.16) * env
        else:
            env = rise * (0.22 + intensity)
            fxl = (nz * 0.60 + shimmer * 0.26 + _soft_saw(osc) * 0.14) * env
            fxr = (nz2 * 0.60 - shimmer * 0.20 + _soft_saw(osc + 0.01) * 0.14) * env
        fxl = biquad_tick(fxl, c[0], sL[0])
        fxr = biquad_tick(fxr, c[0], sR[0])
        fxl = biquad_tick(fxl, c[1], sL[1])
        fxr = biquad_tick(fxr, c[1], sR[1])
        fxl = biquad_tick(fxl, c[2], sL[2])
        fxr = biquad_tick(fxr, c[2], sR[2])
        fxl = math.tanh(fxl * drive) / max(1.0, drive * 0.7)
        fxr = math.tanh(fxr * drive) / max(1.0, drive * 0.7)
        rd = (di - tail_tap + cap) % cap
        dl = tailL[rd]
        dr = tailR[rd]
        tailL[di] = fxl + dr * tail_fb * stereo
        tailR[di] = fxr + dl * tail_fb * stereo
        di = (di + 1) % cap
        fl = (fxl + dl * (0.28 + stereo * 0.45)) * out
        fr = (fxr + dr * (0.28 + stereo * 0.45)) * out
        L[i] = L[i] * dry + fl * wet
        R[i] = R[i] * dry + fr * wet
    st[0] = ph
    st[1] = osc
    st[2] = sub
    st[3] = di


@njit
def k_stock_character(L, R, n, c, sL, sR, st, sr, wet, out, drive, motion):
    """c=[hp, peak, lp]; st=[phase]."""
    dry = 1.0 - wet
    lfo_rate = 0.10 + motion * 6.0
    ph = st[0]
    for i in range(n):
        ph += lfo_rate / sr
        if ph >= 1.0:
            ph -= 1.0
        lfo = 0.5 + 0.5 * math.sin(TWO_PI * ph)
        sl = L[i]
        sr_ = R[i]
        wl = biquad_tick(biquad_tick(biquad_tick(float(sl), c[0], sL[0]), c[1], sL[1]), c[2], sL[2])
        wr = biquad_tick(biquad_tick(biquad_tick(float(sr_), c[0], sR[0]), c[1], sR[1]), c[2], sR[2])
        mod = 1.0 - motion * 0.45 + motion * 0.9 * lfo
        wl = math.tanh(wl * drive) / max(1.0, drive * 0.55)
        wr = math.tanh(wr * drive) / max(1.0, drive * 0.55)
        L[i] = (sl * dry + wl * wet * mod) * out
        R[i] = (sr_ * dry + wr * wet * (1.0 - motion * 0.25 + motion * 0.5 * (1.0 - lfo))) * out
    st[0] = ph


@njit
def k_shaper(L, R, n, d, c, sym, wet, out):
    dry = 1.0 - wet
    for i in range(n):
        for ch in range(2):
            x = L[i] if ch == 0 else R[i]
            y = (x + sym) * d
            soft = math.tanh(y)
            hard = min(max(y, -1.0), 1.0)
            shaped = (soft * (1.0 - c) + hard * c) - sym * 0.5
            v = (x * dry + shaped * wet) * out
            if ch == 0:
                L[i] = v
            else:
                R[i] = v


@njit
def k_vocoder(L, R, n, c, sL, sR, st, sr, carrier_hz, rob, wet):
    """c=[bp, air]; st=[phase, env]."""
    dry = 1.0 - wet
    ph = st[0]
    env = st[1]
    for i in range(n):
        l = L[i]
        r = R[i]
        mono = (abs(l) + abs(r)) * 0.5
        env += (mono - env) * (0.08 if mono > env else 0.006)
        ph += carrier_hz / sr
        if ph >= 1.0:
            ph -= 1.0
        saw = 2.0 * ph - 1.0
        pulse = 1.0 if ph < 0.5 else -1.0
        car = saw * (1.0 - rob) + pulse * rob
        wl = biquad_tick(biquad_tick(car * env * 2.4 + l * 0.18, c[0], sL[0]), c[1], sL[1])
        wr = biquad_tick(biquad_tick(car * env * 2.4 + r * 0.18, c[0], sR[0]), c[1], sR[1])
        wl = math.tanh(wl * 1.6)
        wr = math.tanh(wr * 1.6)
        L[i] = l * dry + wl * wet
        R[i] = r * dry + wr * wet
    st[0] = ph
    st[1] = env


# ---------------------------------------------------------------- Instruments

@njit
def k_analog_voice(out, n, ph, env, flt, sr, f0, detune, w1, w2, mix2, cutoff, res, a, d, s, r, gain, vel):
    """One AnalogSynth voice. ph=[osc1, osc2]; env=[stage, level]; flt=[ic1, ic2]."""
    for i in range(n):
        if env[0] == 0:
            break
        av = osc_tick(ph, 0, f0, sr, w1)
        bv = osc_tick(ph, 1, f0 * detune, sr, w2) * mix2
        x = (av + bv) / (1.0 + mix2)
        x = svf_tick(x, flt, cutoff, res, 0, sr)
        x *= adsr_tick(env, a, d, s, r, sr) * vel * gain
        out[i] += x


@njit
def k_soft_clip_approx(out, n):
    for i in range(n):
        out[i] = tanh_approx(out[i])


@njit
def k_tanh_inplace(out, n):
    for i in range(n):
        out[i] = math.tanh(out[i])


@njit
def k_oscillatron_voice(out, n, ph, env, flt, shape_st, sr, f0, d2, d3, l1, l2, l3, lsub, shape_amt,
                        cutoff, res, a, d, s, r, gain, vel):
    """ph=[osc1 saw, osc2 square, osc3 tri, sub sine]; shape_st=[shapePhase] (shared)."""
    denom = max(0.1, l1 + l2 + l3 + lsub)
    sp = shape_st[0]
    for i in range(n):
        if env[0] == 0:
            break
        sp += 1.0 / max(1.0, sr)
        morph = 0.5 + 0.5 * math.sin(TWO_PI * 0.37 * sp) * math.cos(TWO_PI * 0.23 * sp)
        o1 = osc_tick(ph, 0, f0, sr, 2) * l1
        o2 = osc_tick(ph, 1, f0 * d2, sr, 3) * l2
        o3 = osc_tick(ph, 2, f0 * d3, sr, 1) * l3 * (0.65 + 0.35 * morph)
        so = osc_tick(ph, 3, max(8.0, f0 * 0.5), sr, 0) * lsub
        x = (o1 + o2 + o3 + so) / denom
        fold = 1.0 + shape_amt * (1.8 + morph)
        x = math.tanh(x * fold)
        x = svf_tick(x, flt, cutoff, res, 0, sr)
        x *= adsr_tick(env, a, d, s, r, sr) * vel * gain
        out[i] += x
    shape_st[0] = sp


@njit
def k_lemmingbass_voice(out, n, ph, env, flt, click_st, sr, base, square_blend, sub_lvl, drive, cutoff, res,
                        a, d, s, r, gain, vel):
    """Monophonic LemmingBass. ph=[osc, sub]; click_st=[click]. Writes (not adds) samples."""
    click = click_st[0]
    for i in range(n):
        if env[0] == 0:
            out[i] = 0.0
            continue
        sine = osc_tick(ph, 0, base, sr, 0)
        shaped = math.tanh(sine * (1.0 + square_blend * 8.0))
        main = sine * (1.0 - square_blend) + shaped * square_blend
        sub = osc_tick(ph, 1, max(8.0, base * 0.5), sr, 0) * sub_lvl
        x = (main + sub) / (1.0 + sub_lvl)
        if click > 0.0001:
            x += click * 0.28
            click *= 0.985
        x = svf_tick(x, flt, cutoff, res, 0, sr)
        x = math.tanh(x * drive)
        x *= adsr_tick(env, a, d, s, r, sr) * vel * gain
        out[i] = x
    click_st[0] = click


@njit
def k_wobble(out, n, st, sr):
    """Dubstep Wrangler post-stage. st=[lfoPhase]."""
    ph = st[0]
    for i in range(n):
        ph += 1.0 / max(1.0, sr)
        wob = 0.45 + 0.55 * abs(math.sin(TWO_PI * 2.0 * ph))
        out[i] = math.tanh(out[i] * (0.65 + wob * 0.85))
    st[0] = ph


@njit
def k_karplus(out, n, buf, st, damping):
    """st=[index, length, active]. Adds 0.6*sample to out."""
    if st[2] == 0:
        return
    idx = int(st[0])
    ln = int(st[1])
    for i in range(n):
        cur = buf[idx]
        nxt = (idx + 1) % ln
        avg = damping * 0.5 * (cur + buf[nxt])
        buf[idx] = avg
        idx = nxt
        out[i] += cur * 0.6
        if abs(avg) < 1e-5:
            st[2] = 0
            break
    st[0] = idx


@njit
def k_indian_hit(out, n, freqs, amps, phases, st, sr, decay, noise_amt, noise_decay):
    """st=[env, noiseEnv, rng]."""
    env = st[0]
    nenv = st[1]
    k = freqs.shape[0]
    for i in range(n):
        if env <= 1e-4 and nenv <= 1e-4:
            break
        s = 0.0
        for j in range(k):
            phases[j] += freqs[j] / sr
            if phases[j] >= 1.0:
                phases[j] -= 1.0
            s += math.sin(TWO_PI * phases[j]) * amps[j]
        s *= env
        s += lcg_noise(st, 2) * noise_amt * nenv
        out[i] += s * 0.35
        env *= decay
        nenv *= noise_decay
    st[0] = env
    st[1] = nenv


@njit
def k_drum_voice(out, n, st, vid, tune, decay, tone, drive, level, vel, sr):
    """Synth drum voice. st=[active, t, phase, noiseLP, rng]. Adds into out."""
    if st[0] == 0:
        return
    t = st[1]
    phase = st[2]
    nlp = st[3]
    dt = 1.0 / sr
    for i in range(n):
        s = 0.0
        if vid == 0:  # kick
            f0 = 52.0 * tune
            pe = 1.0 + 6.0 * math.exp(-t / 0.012)
            phase += TWO_PI * f0 * pe * dt
            s = math.sin(phase) * math.exp(-t / (0.16 * decay))
            s += lcg_noise(st, 4) * math.exp(-t / (0.004 * decay)) * 0.6
        elif vid == 1:  # 808
            f0 = 44.0 * tune
            phase += TWO_PI * f0 * (1.0 + 2.0 * math.exp(-t / 0.03)) * dt
            s = math.sin(phase) * math.exp(-t / (0.5 * decay))
            s = math.tanh(s * 1.6 * drive)
        elif vid == 2:  # snare
            body = math.sin(TWO_PI * 190.0 * tune * t) * math.exp(-t / (0.09 * decay))
            nz = lcg_noise(st, 4) * math.exp(-t / (0.12 * decay))
            s = body * 0.5 + nz * 0.7
        elif vid == 3:  # clap
            cl = 0.0
            for b in (0.0, 0.009, 0.018):
                if t >= b:
                    cl += lcg_noise(st, 4) * math.exp(-(t - b) / 0.012)
            cl += lcg_noise(st, 4) * math.exp(-t / (0.12 * decay)) * 0.5
            s = cl * 0.6
        elif vid == 4:  # rim
            s = (math.sin(TWO_PI * 1700.0 * t) + lcg_noise(st, 4) * 0.5) * math.exp(-t / (0.012 * decay))
        elif vid == 5:  # closed hat
            nlp = nlp * 0.5 + lcg_noise(st, 4) * 0.5
            s = (lcg_noise(st, 4) - nlp) * math.exp(-t / (0.025 * tone * decay))
        elif vid == 6:  # open hat
            nlp = nlp * 0.5 + lcg_noise(st, 4) * 0.5
            s = (lcg_noise(st, 4) - nlp) * math.exp(-t / (0.35 * tone * decay))
        elif vid == 7:  # tom
            f0 = 120.0 * tune
            phase += TWO_PI * f0 * (1.0 + 1.5 * math.exp(-t / 0.04)) * dt
            s = math.sin(phase) * math.exp(-t / (0.22 * decay))
        elif vid == 8:  # ride
            rr = 0.0
            for h in (1.0, 1.34, 1.71, 2.4):
                rr += math.sin(TWO_PI * 520.0 * h * t)
            s = (rr * 0.25 + lcg_noise(st, 4) * 0.3) * math.exp(-t / (0.5 * tone * decay))
        else:  # crash
            nlp = nlp * 0.3 + lcg_noise(st, 4) * 0.7
            s = (lcg_noise(st, 4) - nlp * 0.5) * math.exp(-t / (0.8 * tone * decay))
        s = math.tanh(s * drive) * level * vel
        out[i] += s
        t += dt
        dead = False
        if vid == 5 and t > 0.12 * decay * tone:
            dead = True
        elif vid == 6 and t > 0.38 * decay * tone:
            dead = True
        elif vid == 8 and t > 0.55 * decay * tone:
            dead = True
        elif vid == 9 and t > 0.65 * decay * tone:
            dead = True
        if t > 1.25 or (math.exp(-t / (0.35 * decay)) < 1e-4 and t > 0.1):
            dead = True
        if dead:
            st[0] = 0
            break
    st[1] = t
    st[2] = phase
    st[3] = nlp


@njit
def k_drumkit_master(out, n, master):
    for i in range(n):
        out[i] = math.tanh(out[i] * 0.8) * master


@njit
def k_sample_voices(out, n, data, starts, lengths, pos, gains):
    """Mix one-shot sample voices. data is a flat concatenation of all sample layers;
    starts/lengths index into it; pos advances in place. Returns nothing."""
    nv = starts.shape[0]
    for v in range(nv):
        p = pos[v]
        ln = lengths[v]
        if p >= ln:
            continue
        base = starts[v]
        g = gains[v]
        for i in range(n):
            if p >= ln:
                break
            out[i] += data[base + p] * g
            p += 1
        pos[v] = p


@njit
def k_render_audio_clip(L, R, n, src, src_rate, sr, beat0, block_tempo, clip_start, clip_end, trim,
                        loop, pitch_ratio, gain):
    """Nearest-sample clip playback exactly as AudioEngine.renderClip."""
    spb = 60.0 / max(20.0, block_tempo)
    clip_start_sec = clip_start * spb
    count = src.shape[0]
    src_dur = max(1, count) / src_rate
    pitched = src_dur / pitch_ratio
    for i in range(n):
        beat = beat0 + (i / sr) * (block_tempo / 60.0)
        if beat < clip_start or beat >= clip_end:
            continue
        t_sec = beat * spb - clip_start_sec + trim * spb
        if t_sec < 0:
            continue
        if loop and pitched > 0:
            t_sec = t_sec - pitched * math.floor(t_sec / pitched)
        idx = int(t_sec * src_rate * pitch_ratio)
        if 0 <= idx < count:
            v = src[idx] * gain
            L[i] += v
            R[i] += v


@njit
def k_metronome(L, R, n, beats, click_sec, spb, beats_per_bar, volume, skip_pulled, pulled):
    """Adds metronome clicks given a per-frame beat position array."""
    for i in range(n):
        beat = beats[i]
        whole = math.floor(beat)
        frac = beat - whole
        sec_in = frac * spb
        if skip_pulled and i > 0 and whole == pulled and sec_in < click_sec:
            continue
        if sec_in < 0 or sec_in >= click_sec:
            continue
        bib = int(whole) % max(1, beats_per_bar)
        down = bib == 0
        freq = 1760.0 if down else 1180.0
        dec = math.exp(-sec_in * (42.0 if down else 54.0))
        tone = math.sin(TWO_PI * freq * sec_in)
        imp = (1.0 - sec_in / 0.004) if sec_in < 0.004 else 0.0
        click = (tone * 0.82 + imp * 0.55) * dec
        tick = click * volume * (1.0 if down else 0.72)
        L[i] += tick
        R[i] += tick


@njit
def k_delay_line(inL, inR, outL, outR, n, bufL, bufR, st, d):
    """Stereo compensation delay (PDC). st=[writeIndex]; d ≤ len(buf) - n. in/out may alias."""
    cap = bufL.shape[0]
    w = int(st[0])
    for i in range(n):
        bufL[w] = inL[i]
        bufR[w] = inR[i]
        r = (w - d + cap) % cap
        outL[i] = bufL[r]
        outR[i] = bufR[r]
        w = (w + 1) % cap
    st[0] = w
