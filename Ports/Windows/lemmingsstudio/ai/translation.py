"""Device translation layer (verbatim port of ``Generative/DeviceTranslationLayer.swift``).

Flattens LLM replies (JSON in many shapes, or plain prose recipes) into a
``{parameter: value}`` map using Serum-style canonical names, plus the static
sound-family recipes and the musicality guardrail that keeps generated patches
audible. Pure functions, no I/O; safe to call from any thread.

Python dicts keep insertion order where Swift dictionaries are unordered; the
resulting *values* are identical because every writer is deterministic.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

# ---------------------------------------------------------------------------
# Request / change records + describe/apply
# ---------------------------------------------------------------------------


@dataclass
class DeviceTranslationRequest:
    user_intent: str
    track_name: str
    device_name: str
    parameters: dict[str, float] = field(default_factory=dict)
    available_parameters: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DeviceParameterChange:
    device_id: str
    parameter_id: str
    value: float
    reason: str = ""


def _swift_num(v: float) -> str:
    return repr(float(v))


def describe(track: Any, device: Any, user_intent: str) -> str:
    """Swift ``DeviceTranslationLayer.describe(track:device:userIntent:)``."""
    from ..dsp.registry import params_for_device

    params = "\n".join(
        f"- {p.id}: {p.name}, range {_swift_num(p.min)}...{_swift_num(p.max)} {p.unit}"
        for p in params_for_device(device.kind)
    )
    current = "[" + ", ".join(f'"{k}": {_swift_num(v)}' for k, v in device.params.items()) + "]"
    kind = getattr(device.kind, "value", device.kind)
    return (
        "You are controlling LemmingsStudio, a DAW. Translate the user's musical intent into conservative parameter changes only.\n"
        f"Track: {track.name}\n"
        f"Device: {kind}\n"
        f"Current parameters: {current}\n"
        f"Available parameters:\n{params}\n"
        f"User intent: {user_intent}\n"
        "Return JSON array of {deviceID, parameterID, value, reason}. Keep values inside allowed ranges."
    )


def apply_changes(changes: Iterable[DeviceParameterChange], track: Any) -> None:
    """Swift ``DeviceTranslationLayer.apply(_:to:)``: write values into matching device models."""
    for change in changes:
        device = next((d for d in track.devices if d.node_id == change.device_id), None)
        if device is None:
            continue
        device.params[change.parameter_id] = float(change.value)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?", re.ASCII)
_NEWLINES_RE = re.compile(r"[\n\r\x0b\x0c\x85  ]")


def _lines(text: str) -> list[str]:
    """``components(separatedBy: .newlines)``."""
    return _NEWLINES_RE.split(text)


def numbers(string: str) -> list[float]:
    return [float(m) for m in _NUMBER_RE.findall(string)]


def numeric(value: Any) -> Optional[float]:
    """Swift ``numeric(_:)`` (bools count as numbers, like NSNumber; '%' strings divide by 100)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.replace("%", "").strip()
        try:
            d = float(cleaned)
        except ValueError:
            return None
        if cleaned.lower() in ("nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
            return None
        return d / 100.0 if "%" in value else d
    return None


def _clamp_likely_normalized(value: float) -> float:
    return value if math.isfinite(value) else 0.0


def _ci_remove(s: str, needle: str) -> str:
    return re.sub(re.escape(needle), "", s, flags=re.IGNORECASE)


# ---------------------------------------------------------------------------
# Parameter-name normalisation
# ---------------------------------------------------------------------------

PARAMETER_NAME_ALIASES: dict[str, str] = {
    "filtercutoff": "Filter Cutoff", "cutoff": "Filter Cutoff", "filcutoff": "Filter Cutoff", "fltcutoff": "Filter Cutoff",
    "filterresonance": "Filter Resonance", "resonance": "Filter Resonance", "reso": "Filter Resonance",
    "oscalevel": "Osc A Level", "osc1level": "Osc A Level", "oscillator1level": "Osc A Level", "oscavolume": "Osc A Level",
    "oscaunison": "Osc A Unison", "osc1unison": "Osc A Unison", "unison": "Osc A Unison",
    "oscadetune": "Osc A Detune", "osc1detune": "Osc A Detune", "detune": "Osc A Detune",
    "oscawave": "Osc A Wave", "osc1wave": "Osc A Wave", "oscawarp": "Osc A Warp", "oscawarpmode": "Osc A Warp Mode",
    "oscblevel": "Osc B Level", "osc2level": "Osc B Level", "oscillator2level": "Osc B Level", "oscbvolume": "Osc B Level",
    "oscbwave": "Osc B Wave", "osc2wave": "Osc B Wave", "oscbsemitone": "Osc B Semitone", "osc2semitone": "Osc B Semitone",
    "oscawtpos": "Osc A WT Pos", "osc1wavetableposition": "Osc A WT Pos", "wavetableposition": "Osc A WT Pos",
    "oscbwtpos": "Osc B WT Pos", "osc2wavetableposition": "Osc B WT Pos",
    "env1attack": "Env 1 Attack", "ampattack": "Env 1 Attack", "attack": "Env 1 Attack",
    "env1decay": "Env 1 Decay", "decay": "Env 1 Decay",
    "env1sustain": "Env 1 Sustain", "sustain": "Env 1 Sustain",
    "env1release": "Env 1 Release", "amprelease": "Env 1 Release", "release": "Env 1 Release",
    "env1hold": "Env 1 Hold", "hold": "Env 1 Hold",
    "env2attack": "Env 2 Attack", "env2decay": "Env 2 Decay", "env2sustain": "Env 2 Sustain", "env2release": "Env 2 Release",
    "env2filtercutoff": "Env 2 -> Filter Cutoff", "filterenvamount": "Filter Env Amount",
    "lfospeed": "LFO 1 Rate", "lfo1rate": "LFO 1 Rate", "lfo1speed": "LFO 1 Rate",
    "mastervolume": "Master Volume", "volume": "Master Volume", "level": "Master Volume",
    "distortiondrive": "Distortion Drive", "drive": "Distortion Drive",
    "reverbmix": "Reverb Mix", "reverbdecay": "Reverb Decay", "reverbon": "Reverb On",
    "delaymix": "Delay Mix", "delayfeedback": "Delay Feedback", "delaytime": "Delay Time", "delaypingpong": "Delay Ping Pong", "delayon": "Delay On",
    "chorusmix": "Chorus Mix", "chorusdepth": "Chorus Depth", "chorusrate": "Chorus Rate", "chorusdelay": "Chorus Delay", "choruson": "Chorus On",
    "tremolomix": "Tremolo Mix", "tremoloon": "Tremolo On", "lfo1amplevel": "LFO 1 -> Amp Level", "lfo1amp": "LFO 1 -> Amp Level",
    "sublevel": "Sub Level", "suboctave": "Sub Octave",
    "filtertype": "Filter Type", "filterdrive": "Filter Drive", "velocityfilterenv": "Velocity -> Filter Env",
    "eqhighshelfgain": "EQ High Shelf Gain", "eqhighshelffreq": "EQ High Shelf Freq",
    "lfo1oscawtpos": "LFO 1 -> Osc A WT Pos", "distortionon": "Distortion On", "polypohny": "Polyphony", "polyphony": "Polyphony",
}


def normalize_parameter_name(raw: str) -> str:
    """Swift ``normalizeParameterName``: canonical Serum-style name, or ``raw`` unchanged."""
    base = _ci_remove(raw, "serum2.")
    base = _ci_remove(base, "serum.")
    base = _ci_remove(base, "plugin.")
    base = base.replace("_", " ").replace("-", " ").strip().lower()
    compact = base.replace(" ", "")
    return PARAMETER_NAME_ALIASES.get(compact, raw)


# ---------------------------------------------------------------------------
# JSON-shape flattening
# ---------------------------------------------------------------------------

_PREFERRED_KEYS = [
    "params", "parameters", "pluginParams", "plugin_parameters",
    "serum", "serum2", "serum_2", "serumParameters", "serum_parameters",
    "au", "audioUnit", "audio_unit", "macros", "macroControls", "controls",
]
_SKIP_KEYS = {"reason", "notes", "description", "presetName", "preset_name", "explanation"}


def _collect(value: Any, prefix: Optional[str], out: dict[str, float]) -> None:
    if isinstance(value, dict):
        name = None
        for k in ("parameter", "param", "id", "name"):
            if value.get(k) is not None:
                name = value.get(k)
                break
        v = None
        for k in ("value", "amount", "normalized", "target"):
            if value.get(k) is not None:
                v = numeric(value.get(k))
                break
        if isinstance(name, str) and v is not None:
            out[f"{prefix}.{name}" if prefix else name] = v
        for key, sub in value.items():
            if key in _SKIP_KEYS:
                continue
            key_s = str(key)
            n = numeric(sub)
            full = f"{prefix}.{key_s}" if prefix else key_s
            if n is not None:
                out[full] = n
            else:
                _collect(sub, full, out)
    elif isinstance(value, list):
        for item in value:
            _collect(item, prefix, out)


def normalized_plugin_params(obj: dict[str, Any]) -> dict[str, float]:
    """Swift ``normalizedPluginParams(from:)``: flatten ``{params:{..}}``, ``{serum:{..}}``, arrays of ``{name,value}``..."""
    out: dict[str, float] = {}
    for key in _PREFERRED_KEYS:
        if key in obj and obj[key] is not None:
            _collect(obj[key], None, out)
    if not out:
        _collect(obj, None, out)
    normalized: dict[str, float] = {}
    for key, value in out.items():
        k = normalize_parameter_name(key)
        normalized[k] = _clamp_likely_normalized(value)
        normalized[key] = value
    return normalized


def carla_macro_params(params: dict[str, float], limit: int = 8) -> dict[str, float]:
    """Swift ``carlaMacroParams``: semantic names → ``macro_N`` slots for Carla-bridged VSTs."""
    out: dict[str, float] = {}
    macro_index = 1
    for key in sorted(params.keys()):
        if macro_index > max(1, limit):
            break
        trimmed = key.strip()
        lower = trimmed.lower()
        is_int = bool(re.fullmatch(r"[-+]?\d+", lower))
        if lower.startswith(("macro_", "macro ", "param_", "parameter_")) or is_int:
            out[trimmed] = params.get(key, 0.0)
        else:
            out[f"macro_{macro_index}"] = params.get(key, 0.0)
            macro_index += 1
    return out


def fallback_macro_params(intent: str, target_name: Optional[str] = None) -> dict[str, float]:
    """Swift ``fallbackMacroParams``: last-resort musical macro recipe."""
    lower = (intent + " " + (target_name or "")).lower()
    out: dict[str, float] = {}

    def put(idx: int, value: float) -> None:
        out[f"macro_{idx}"] = max(0.0, min(1.0, value))

    if "pluck" in lower or "stab" in lower:
        put(1, 0.30); put(2, 0.18); put(3, 0.05); put(4, 0.22)
    elif "pad" in lower or "ambient" in lower or "lush" in lower:
        put(1, 0.62); put(2, 0.58); put(3, 0.72); put(4, 0.66)
    elif "bass" in lower or "acid" in lower or "wobble" in lower:
        put(1, 0.36); put(2, 0.72 if "acid" in lower else 0.44); put(3, 0.54); put(4, 0.28)
    else:
        put(1, 0.55); put(2, 0.35); put(3, 0.50); put(4, 0.40)

    if "wide" in lower or "supersaw" in lower or "unison" in lower:
        put(5, 0.74)
    if "detune" in lower or "chorus" in lower:
        put(6, 0.38)
    if "reverb" in lower or "space" in lower:
        put(7, 0.32)
    if "delay" in lower or "echo" in lower:
        put(8, 0.26)
    return out


# ---------------------------------------------------------------------------
# Natural-language parsing
# ---------------------------------------------------------------------------

_MS, _PERCENT, _NORMALIZED = "milliseconds", "percent", "normalized"


def _first_number(text: str, near: list[str]) -> Optional[float]:
    for line in _lines(text):
        if any(n in line for n in near):
            nums = numbers(line)
            if nums:
                return nums[0]
    return None


def _value_near(label_candidates: list[str], text: str, default_unit: str) -> Optional[float]:
    for raw_line in _lines(text):
        line = raw_line.lower()
        if not any(c.lower() in line for c in label_candidates):
            continue
        nums = numbers(line)
        if not nums:
            continue
        raw = (nums[0] + nums[1]) / 2.0 if len(nums) >= 2 else nums[0]
        if "ms" in line or default_unit == _MS:
            return max(0.0, raw / 1000.0)
        if "%" in line or default_unit == _PERCENT:
            return max(0.0, min(1.0, raw / 100.0))
        return raw / 100.0 if raw > 1 and default_unit == _NORMALIZED else raw
    return None


def _value_from_labelled_text(text: str, fallback_line: str) -> Optional[float]:
    lower = fallback_line.lower()
    first = numbers(text)
    if first:
        raw = first[0]
    else:
        last = numbers(fallback_line)
        if not last:
            return None
        raw = last[-1]
    if "%" in lower:
        return max(0.0, min(1.0, raw / 100.0))
    if "ms" in lower:
        return max(0.0, raw / 1000.0)
    if "hz" in lower:
        v = max(20.0, min(20000.0, raw))
        return max(0.0, min(1.0, math.log10(v / 20.0) / math.log10(1000.0)))
    if raw > 1 and any(k in lower for k in ("macro", "mix", "amount", "level", "depth", "cutoff", "reson")):
        return max(0.0, min(1.0, raw / 100.0))
    return raw


def _semantic_values_from_labelled_text(raw_name: str, raw_body: str, full_line: str) -> list[tuple[str, float]]:
    name = raw_name.lower()
    body = raw_body.lower()
    line = full_line.lower()
    pairs: list[tuple[str, float]] = []

    def add(key: str, value: float) -> None:
        pairs.append((key, value))

    def any_(needles: list[str], haystack: Optional[str] = None) -> bool:
        h = line if haystack is None else haystack
        return any(n in h for n in needles)

    def intensity(default: float = 0.35) -> float:
        if any_(["off", "disabled", "bypass", "none"], body):
            return 0.0
        if any_(["tiny", "very low", "barely", "hint", "very subtle"], body):
            return 0.08
        if any_(["subtle", "small", "low", "quiet", "soft", "gentle", "light"], body):
            return 0.18
        if any_(["medium", "moderate", "balanced", "some"], body):
            return 0.34
        if any_(["strong", "high", "big", "wide", "heavy", "deep", "lots"], body):
            return 0.62
        if any_(["huge", "massive", "maximum", "max", "extreme"], body):
            return 0.82
        return default

    def wave_value() -> Optional[float]:
        if any_(["sine", "sin"], body):
            return 0.08
        if any_(["triangle", "tri"], body):
            return 0.18
        if any_(["sawtooth", "saw"], body):
            return 0.70
        if any_(["square", "pulse"], body):
            return 0.48
        if any_(["bell", "tine", "glassy", "fm"], body):
            return 0.12
        return None

    is_osc_a = any_(["osc a", "oscillator a", "osc 1", "oscillator 1", "oscillator one"], name)
    is_osc_b = any_(["osc b", "oscillator b", "osc 2", "oscillator 2", "oscillator two"], name)
    if is_osc_a or is_osc_b or "oscillator" in name or "wavetable" in name:
        prefix = "Osc B" if is_osc_b else "Osc A"
        if is_osc_b:
            add("Osc B On", 1.0)
        wt = wave_value()
        if wt is not None:
            add(f"{prefix} WT Pos", wt); add(f"{prefix} Wave", wt)
        if any_(["octave up", "+12", "12 semitone", "one octave above", "upper octave"], body):
            add(f"{prefix} Semitone", 12.0)
        if any_(["octave down", "-12", "−12", "one octave below"], body):
            add(f"{prefix} Semitone", -12.0)
        if any_(["body", "main", "fundamental", "dominant"], body):
            add(f"{prefix} Level", 0.22 if is_osc_b else 0.78)
        if any_(["tine", "bell", "glassy", "sparkle", "attack layer"], body):
            add(f"{prefix} Level", 0.15 if is_osc_b else 0.58)
        if any_(["detune", "chorused", "wide", "spread"], body):
            add(f"{prefix} Detune", intensity(0.12)); add(f"{prefix} Unison", 4.0 if any_(["wide", "spread"], body) else 2.0)
        if any_(["mono", "single", "one voice"], body):
            add(f"{prefix} Unison", 1.0); add(f"{prefix} Detune", 0.01)

    if "amp" in name or "env 1" in name or "envelope" in name or "adsr" in name:
        if any_(["fast attack", "instant attack", "percussive attack", "sharp attack"]):
            add("Env 1 Attack", 0.006)
        if any_(["slow attack", "fade in", "soft attack"]):
            add("Env 1 Attack", 0.18)
        if any_(["medium decay", "moderate decay", "decaying body"]):
            add("Env 1 Decay", 0.54)
        if any_(["short decay", "tight decay"]):
            add("Env 1 Decay", 0.30)
        if any_(["long decay", "ringing", "sustained decay"]):
            add("Env 1 Decay", 0.72)
        if any_(["low sustain", "little sustain", "reduced sustain"]):
            add("Env 1 Sustain", 0.24)
        if any_(["no sustain", "zero sustain"]):
            add("Env 1 Sustain", 0.0)
        if any_(["high sustain", "full sustain"]):
            add("Env 1 Sustain", 0.78)
        if any_(["medium release", "playable release", "natural release"]):
            add("Env 1 Release", 0.40)
        if any_(["short release", "tight release"]):
            add("Env 1 Release", 0.16)
        if any_(["long release", "tail", "wash"]):
            add("Env 1 Release", 0.68)

    if "filter" in name or "cutoff" in name or "tone" in name:
        if any_(["low-pass", "lowpass", "lp24", "lp 24"]):
            add("Filter Type", 0.35)
        if any_(["lp12", "lp 12"]):
            add("Filter Type", 0.25)
        if any_(["bright", "open", "high cutoff"]):
            add("Filter Cutoff", 0.68)
        if any_(["warm", "rounded", "mellow", "soft", "low cutoff"]):
            add("Filter Cutoff", 0.48)
        if any_(["low resonance", "little resonance", "minimal resonance"]):
            add("Filter Resonance", 0.10)
        if any_(["medium resonance", "moderate resonance", "touch of resonance"]):
            add("Filter Resonance", 0.20)
        if any_(["drive", "saturation"]):
            add("Filter Drive", intensity(0.20))
        if any_(["filter envelope", "env amount", "envelope amount"]):
            add("Filter Env Amount", intensity(0.28)); add("Env 2 -> Filter Cutoff", intensity(0.28))

    if "chorus" in name:
        add("Chorus On", 1.0 if intensity() > 0 else 0.0); add("Chorus Mix", intensity(0.28)); add("Chorus Depth", max(0.22, intensity(0.36)))
    if "tremolo" in name or "amp lfo" in line:
        add("Tremolo On", 1.0 if intensity() > 0 else 0.0); add("Tremolo Mix", intensity(0.18))
        add("Tremolo Rate", 0.16 if any_(["slow"], body) else 0.24); add("LFO 1 -> Amp Level", intensity(0.12))
    if "reverb" in name or "room" in name:
        add("Reverb On", 1.0 if intensity() > 0 else 0.0); add("Reverb Mix", intensity(0.18))
        add("Reverb Decay", 0.62 if any_(["long", "large", "hall"], body) else 0.42)
    if "delay" in name or "echo" in name:
        add("Delay On", 1.0 if intensity() > 0 else 0.0); add("Delay Mix", intensity(0.16))
        add("Delay Feedback", min(0.42, max(0.12, intensity(0.24))))
    if "drive" in name or "distortion" in name or "saturation" in name:
        add("Distortion On", 1.0 if intensity() > 0 else 0.0); add("Distortion Drive", intensity(0.18))
        add("Distortion Mix", min(0.30, intensity(0.14)))
    if "noise" in name:
        add("Noise On", 1.0 if intensity() > 0 else 0.0); add("Noise Level", intensity(0.05))
    if "sub" in name:
        add("Sub On", 1.0 if intensity() > 0 else 0.0); add("Sub Level", intensity(0.20))
    return pairs


_EP_WORDS = ["rhodes", "electric piano", "e-piano", "epiano", "wurli", "wurlitzer", "tine"]


def _semantic_values_from_unlabelled_prose(lower: str) -> list[tuple[str, float]]:
    pairs: list[tuple[str, float]] = []

    def add(key: str, value: float) -> None:
        pairs.append((key, value))

    if any(w in lower for w in _EP_WORDS):
        add("Osc A WT Pos", 0.10); add("Osc A Level", 0.76); add("Osc A Unison", 1.0); add("Osc A Detune", 0.012)
        add("Osc B On", 1.0); add("Osc B WT Pos", 0.12); add("Osc B Semitone", 12.0); add("Osc B Level", 0.14)
        add("Filter Cutoff", 0.68 if "bright" in lower else 0.56); add("Filter Resonance", 0.10); add("Filter Env Amount", 0.18)
        add("Env 1 Attack", 0.006); add("Env 1 Decay", 0.56); add("Env 1 Sustain", 0.26); add("Env 1 Release", 0.42)
        add("Chorus On", 1.0); add("Chorus Mix", 0.28); add("Chorus Depth", 0.38)
        add("Tremolo On", 1.0); add("Tremolo Mix", 0.18); add("Tremolo Rate", 0.24); add("LFO 1 -> Amp Level", 0.12)
        add("Reverb On", 1.0); add("Reverb Mix", 0.18); add("Reverb Decay", 0.44)
    if "no delay" in lower or "without delay" in lower or "dry" in lower:
        add("Delay On", 0.0); add("Delay Mix", 0.0)
    if "no reverb" in lower or "without reverb" in lower:
        add("Reverb On", 0.0); add("Reverb Mix", 0.0)
    return pairs


_NL_GATE = ["osc", "env", "filter", "cutoff", "reson", "serum", "synth", "wavetable", "supersaw", "saw", "pluck",
            "bass", "pad", "key", "keys", "piano", "rhodes", "wurli", "wurlitzer", "epiano", "e-piano",
            "electric piano", "tine", "reverb", "delay", "chorus", "tremolo", "lfo", "macro"]


def normalized_plugin_params_from_natural_language(text: str, target_name: Optional[str] = None) -> dict[str, float]:
    """Swift ``normalizedPluginParams(fromNaturalLanguage:targetName:)``: conservative prose recipe parser."""
    lower = text.lower()
    if not any(g in lower for g in _NL_GATE):
        return {}
    out: dict[str, float] = {}

    def put(key: str, value: float) -> None:
        out[normalize_parameter_name(key)] = value

    def has(words: list[str]) -> bool:
        return any(w in lower for w in words)

    # Generic labelled-line parsing first ("Filter cutoff: 35%", "Macro 1 = 0.62").
    for raw_line in _lines(text):
        line = raw_line.strip()
        if not line:
            continue
        cleaned = line.replace("•", "").replace("- ", "").strip()
        for sep in (":", "=", "→", "->"):
            if sep not in cleaned:
                continue
            parts = cleaned.split(sep)
            if len(parts) < 2:
                continue
            name = parts[0].strip()
            rest = sep.join(parts[1:])
            if len(name) < 3:
                continue
            value = _value_from_labelled_text(rest, cleaned)
            if value is not None:
                put(name, value)
            for k, v in _semantic_values_from_labelled_text(name, rest, cleaned):
                put(k, v)
            break

    for k, v in _semantic_values_from_unlabelled_prose(lower):
        put(k, v)

    # Oscillator / wavetable intent.
    if has(["saw", "saw/square", "saw square"]):
        put("Osc A Wave", 0.75)
        put("Osc A WT Pos", 0.62 if "square" in lower else 0.72)
    if has(["basic shapes", "analog_bd_sin", "basic wavetable"]):
        put("Osc A WT Pos", out.get("Osc A WT Pos", 0.72))
    unison = _first_number(lower, ["unison", "voices"])
    if unison is not None:
        put("Osc A Unison", min(max(unison, 1.0), 16.0))
    elif "unison" in lower:
        put("Osc A Unison", 4)
    detune = _first_number(lower, ["detune"])
    if detune is not None:
        put("Osc A Detune", detune / 100.0 if detune > 1 else detune)
    elif "detune" in lower:
        put("Osc A Detune", 0.20)
    if "sync" in lower:
        put("Osc A Warp Mode", 1.0); put("Osc A Warp", 0.18)

    if "osc b" in lower or "oscillator b" in lower:
        if has(["sine", "triangle", "bell sheen", "glassy"]):
            put("Osc B Wave", 0.35 if "triangle" in lower else 0.15)
        put("Osc B Level", 0.35 if ("30" in lower or "40" in lower) else 0.28)
        if "+12" in lower or "12 semitone" in lower or "octave" in lower:
            put("Osc B Semitone", 12)
    if "sub osc" in lower or "sub oscillator" in lower or "sub" in lower:
        put("Sub Level", 0.16 if "low level" in lower else 0.22)
        if "−12" in lower or "-12" in lower:
            put("Sub Octave", -1)

    # Amp envelope (Env 1).
    attack = _value_near(["attack"], text, _MS)
    if attack is not None:
        put("Env 1 Attack", attack)
    elif "instant attack" in lower or "0 ms" in lower:
        put("Env 1 Attack", 0.0)
    decay = _value_near(["decay"], text, _MS)
    if decay is not None:
        put("Env 1 Decay", decay)
    elif "pluck" in lower:
        put("Env 1 Decay", 0.24)
    sustain = _value_near(["sustain"], text, _PERCENT)
    if sustain is not None:
        put("Env 1 Sustain", sustain)
    elif "no sustain" in lower or "0 sustain" in lower:
        put("Env 1 Sustain", 0.0)
    release = _value_near(["release"], text, _MS)
    if release is not None:
        put("Env 1 Release", release)
    elif "pluck" in lower:
        put("Env 1 Release", 0.15)
    if "hold" in lower:
        hold = _value_near(["hold"], text, _MS)
        put("Env 1 Hold", hold if hold is not None else 0.0)

    # Filter and modulation-envelope intent.
    if "lp 12" in lower:
        put("Filter Type", 0.25)
    if "lp 24" in lower or "lowpass" in lower:
        put("Filter Type", 0.25 if "lp 12" in lower else 0.35)
    if "base cutoff" in lower or "fairly low" in lower:
        put("Filter Cutoff", 0.28)
    res = _value_near(["resonance", "reso"], text, _PERCENT)
    if res is not None:
        put("Filter Resonance", res)
    elif "touch of resonance" in lower:
        put("Filter Resonance", 0.20)
    if "env 2" in lower or "filter cutoff" in lower:
        put("Env 2 Attack", 0.0)
        d = _value_near(["env 2", "decay"], text, _MS)
        put("Env 2 Decay", d if d is not None else 0.14)
        put("Env 2 Sustain", 0.0)
        put("Env 2 -> Filter Cutoff", 0.68)
        put("Filter Env Amount", 0.68)
    if "velocity" in lower and "filter" in lower:
        put("Velocity -> Filter Env", 0.35)

    # FX rack.
    if any(w in lower for w in _EP_WORDS):
        put("Osc A WT Pos", 0.0); put("Osc A Level", 0.76); put("Osc A Unison", 1.0); put("Osc A Detune", 0.012)
        put("Osc B On", 1.0); put("Osc B Level", 0.14); put("Osc B WT Pos", 0.0); put("Osc B Semitone", 12.0)
        put("Filter Cutoff", 0.64); put("Filter Resonance", 0.10); put("Filter Env Amount", 0.18)
        put("Env 1 Attack", 0.006); put("Env 1 Decay", 0.56); put("Env 1 Sustain", 0.26); put("Env 1 Release", 0.42)
        put("Chorus On", 1.0); put("Chorus Mix", 0.28); put("Chorus Depth", 0.38); put("Chorus Rate", 0.12)
        put("Tremolo On", 1.0); put("Tremolo Mix", 0.18); put("Tremolo Rate", 0.24); put("LFO 1 Rate", 0.20); put("LFO 1 -> Amp Level", 0.12)
        put("Reverb On", 1.0); put("Reverb Mix", 0.20); put("Reverb Decay", 0.46); put("Delay On", 1.0); put("Delay Mix", 0.06)
    if "chorus" in lower:
        put("Chorus Mix", 0.34); put("Chorus Depth", 0.55); put("Chorus On", 1.0)
    if "reverb" in lower:
        wet = _value_near(["wet"], text, _PERCENT)
        put("Reverb Mix", wet if wet is not None else 0.28)
        put("Reverb Decay", 0.55 if "medium decay" in lower else 0.45); put("Reverb On", 1.0)
    if "delay" in lower:
        put("Delay Mix", 0.24)
        fb = _value_near(["feedback"], text, _PERCENT)
        put("Delay Feedback", fb if fb is not None else 0.30)
        put("Delay Time", 0.375 if ("dotted" in lower or "3/16" in lower) else 0.25)
        put("Delay Ping Pong", 1.0 if ("ping-pong" in lower or "ping pong" in lower) else 0.0)
        put("Delay On", 1.0)
    if "drive" in lower or "saturation" in lower or "distortion" in lower:
        put("Distortion Drive", 0.22); put("Distortion On", 1.0)
    if "high-shelf" in lower or "high shelf" in lower or "air" in lower:
        put("EQ High Shelf Gain", 0.58); put("EQ High Shelf Freq", 0.74)
    if "lfo" in lower and "wavetable" in lower:
        put("LFO 1 Rate", 0.18 if "slow" in lower else 0.32)
        put("LFO 1 -> Osc A WT Pos", 0.12 if "subtle" in lower else 0.22)

    if looks_like_serum_intent(lower, target_name):
        for k, v in serum_static_recipe_params(lower).items():
            put(k, v)
    return out


# ---------------------------------------------------------------------------
# Serum vocabulary + sound families
# ---------------------------------------------------------------------------

SERUM_CANONICAL_PARAMETER_NAMES: list[str] = [
    "Osc A On", "Osc A Level", "Osc A Pan", "Osc A WT Pos", "Osc A Unison", "Osc A Detune", "Osc A Blend", "Osc A Phase", "Osc A Rand", "Osc A Warp", "Osc A Warp Mode", "Osc A Octave", "Osc A Semitone", "Osc A Fine",
    "Osc B On", "Osc B Level", "Osc B Pan", "Osc B WT Pos", "Osc B Unison", "Osc B Detune", "Osc B Blend", "Osc B Phase", "Osc B Rand", "Osc B Warp", "Osc B Warp Mode", "Osc B Octave", "Osc B Semitone", "Osc B Fine",
    "Osc C On", "Osc C Level", "Osc C Pan", "Osc C WT Pos", "Osc C Unison", "Osc C Detune", "Osc C Blend", "Osc C Phase", "Osc C Rand", "Osc C Warp", "Osc C Warp Mode", "Osc C Octave", "Osc C Semitone", "Osc C Fine",
    "Sub On", "Sub Level", "Sub Pan", "Sub Octave", "Sub Wave", "Noise On", "Noise Level", "Noise Pan", "Noise Pitch", "Noise Fine", "Noise Start", "Noise Rand",
    "Filter On", "Filter Type", "Filter Cutoff", "Filter Resonance", "Filter Drive", "Filter Fat", "Filter Mix", "Filter Pan", "Filter Keytrack", "Filter A", "Filter B", "Filter C", "Filter Noise", "Filter Sub",
    "Env 1 Attack", "Env 1 Hold", "Env 1 Decay", "Env 1 Sustain", "Env 1 Release", "Env 2 Attack", "Env 2 Hold", "Env 2 Decay", "Env 2 Sustain", "Env 2 Release", "Env 3 Attack", "Env 3 Hold", "Env 3 Decay", "Env 3 Sustain", "Env 3 Release",
    "LFO 1 Rate", "LFO 1 Rise", "LFO 1 Delay", "LFO 1 Smooth", "LFO 1 BPM", "LFO 2 Rate", "LFO 2 Rise", "LFO 2 Delay", "LFO 2 Smooth", "LFO 3 Rate", "LFO 4 Rate", "LFO 5 Rate", "LFO 6 Rate",
    "Env 2 -> Filter Cutoff", "Filter Env Amount", "Velocity -> Filter Env", "Velocity -> Amp", "LFO 1 -> Osc A WT Pos", "LFO 1 -> Filter Cutoff", "LFO 1 -> Fine Pitch",
    "Distortion On", "Distortion Type", "Distortion Drive", "Distortion Mix", "Distortion Tone", "Distortion PrePost",
    "Hyper On", "Hyper Mix", "Hyper Rate", "Hyper Detune", "Dimension On", "Dimension Size", "Dimension Mix",
    "Chorus On", "Chorus Mix", "Chorus Depth", "Chorus Rate", "Chorus Delay", "Chorus Feedback", "Chorus LPF",
    "Delay On", "Delay Mix", "Delay Time", "Delay Time Left", "Delay Time Right", "Delay Feedback", "Delay Ping Pong", "Delay Filter", "Delay Width",
    "Reverb On", "Reverb Mix", "Reverb Size", "Reverb Decay", "Reverb Low Cut", "Reverb High Cut", "Reverb Damp", "Reverb Width",
    "Compressor On", "Compressor Threshold", "Compressor Ratio", "Compressor Attack", "Compressor Release", "Compressor Gain", "Compressor Mix", "Compressor Multiband",
    "EQ On", "EQ Low Freq", "EQ Low Gain", "EQ Mid Freq", "EQ Mid Gain", "EQ Mid Q", "EQ High Freq", "EQ High Gain", "EQ High Shelf Gain", "EQ High Shelf Freq",
    "Phaser On", "Phaser Mix", "Phaser Rate", "Phaser Depth", "Flanger On", "Flanger Mix", "Flanger Rate", "Flanger Depth", "Filter FX On", "Filter FX Cutoff", "Filter FX Resonance",
    "Tremolo On", "Tremolo Mix", "Tremolo Rate", "Tremolo Depth", "LFO 1 -> Amp Level",
    "Macro 1", "Macro 2", "Macro 3", "Macro 4", "Macro 5", "Macro 6", "Macro 7", "Macro 8", "Master Volume", "Polyphony", "Portamento", "Mono", "Legato",
]

SERUM_AGENT_PARAMETER_REFERENCE: str = ", ".join(SERUM_CANONICAL_PARAMETER_NAMES)


def looks_like_serum_intent(lower: str, target_name: Optional[str]) -> bool:
    target = (target_name or "").lower()
    if any(t in target for t in ("serum", "vital", "phase plant", "phaseplant", "sylenth", "omnisphere")):
        return True
    return any(w in lower for w in (
        "serum", "vital", "phase plant", "sylenth", "omnisphere", "synth", "pluck", "pad", "bass", "808", "keys",
        "piano", "rhodes", "electric piano", "epiano", "e-piano", "wurli", "wurlitzer", "tine", "lead", "supersaw",
        "synthwave", "80s", "'80s", "80's"))


# Sound families (Swift ``AgentSoundFamily``).
PLUCK, LEAD, SUPERSAW, FESTIVAL_BASS, BASS, SUB808, ELECTRIC_PIANO, KEYS, PAD, STAB, GENERIC = (
    "pluck", "lead", "supersaw", "festivalBass", "bass", "sub808", "electricPiano", "keys", "pad", "stab", "generic")


def looks_like_festival_bass(lower: str) -> bool:
    if "bass" not in lower:
        return False
    return any(w in lower for w in ("tiesto", "tiësto", "epic", "festival", "progressive", "prog house", "big room",
                                    "edm", "trance", "anthem", "mainstage"))


def agent_sound_family(lower: str) -> str:
    """Swift ``agentSoundFamily(from:)``."""
    if "808" in lower or "sub bass" in lower or "sub-bass" in lower:
        return SUB808
    if any(w in lower for w in ("supersaw", "super saw", "festival saw", "anthem saw")):
        return SUPERSAW
    if "pluck" in lower or "plucky" in lower:
        return PLUCK
    if "stab" in lower:
        return STAB
    if any(w in lower for w in ("rhodes", "electric piano", "e-piano", "epiano", "wurli", "wurlitzer", "tine",
                                "dx7 piano", "fm piano")):
        return ELECTRIC_PIANO
    if any(w in lower for w in ("key", "keys", "chord", "piano")):
        return KEYS
    if looks_like_festival_bass(lower):
        return FESTIVAL_BASS
    if any(w in lower for w in ("bass", "reese", "acid", "donk")):
        return BASS
    if any(w in lower for w in ("pad", "ambient", "lush", "wash")):
        return PAD
    if any(w in lower for w in ("lead", "solo", "hook")):
        return LEAD
    return GENERIC


@dataclass(frozen=True)
class EnvelopeRecipe:
    attack: float
    hold: float
    decay: float
    sustain: float
    release: float
    filter_decay: float
    filter_amount: float


_ENVELOPES: dict[str, EnvelopeRecipe] = {
    PLUCK: EnvelopeRecipe(0.014, 0.035, 0.42, 0.15, 0.30, 0.36, 0.44),
    STAB: EnvelopeRecipe(0.010, 0.045, 0.34, 0.25, 0.20, 0.28, 0.36),
    LEAD: EnvelopeRecipe(0.020, 0.020, 0.26, 0.72, 0.34, 0.34, 0.24),
    SUPERSAW: EnvelopeRecipe(0.030, 0.015, 0.32, 0.82, 0.42, 0.42, 0.28),
    FESTIVAL_BASS: EnvelopeRecipe(0.004, 0.025, 0.22, 0.82, 0.11, 0.22, 0.20),
    BASS: EnvelopeRecipe(0.006, 0.020, 0.30, 0.60, 0.16, 0.24, 0.30),
    SUB808: EnvelopeRecipe(0.004, 0.020, 0.68, 0.36, 0.38, 0.16, 0.12),
    ELECTRIC_PIANO: EnvelopeRecipe(0.006, 0.010, 0.56, 0.26, 0.42, 0.44, 0.18),
    KEYS: EnvelopeRecipe(0.012, 0.018, 0.48, 0.36, 0.28, 0.38, 0.30),
    PAD: EnvelopeRecipe(0.24, 0.020, 0.78, 0.78, 0.70, 0.62, 0.24),
    GENERIC: EnvelopeRecipe(0.018, 0.015, 0.36, 0.55, 0.34, 0.34, 0.28),
}


def envelope_recipe(family: str) -> EnvelopeRecipe:
    return _ENVELOPES[family]


WAVETABLE_CAVEAT = (
    "Heads-up: this timbre's character lives in the oscillator's wavetable (and FM/warp mode), which Serum/Vital "
    "don't expose as host-automatable parameters. LemmingsStudio dialed in everything it CAN control from the host "
    "— sine-leaning oscillator, tine octave, amp envelope, tremolo, chorus, reverb — but for an authentic result, "
    "load an electric-piano/FM (or matching) wavetable, or start from a suitable preset, inside the plug-in. "
    "Parameter automation alone can't swap the core wavetable."
)


def wavetable_timbre_caveat(intent: str, target_name: Optional[str]) -> Optional[str]:
    """Swift ``wavetableTimbreCaveat``: honest note when the timbre lives in a non-automatable wavetable."""
    lower = intent.lower()
    if not looks_like_serum_intent(lower, target_name):
        return None
    table_dependent = any(w in lower for w in (
        "rhodes", "wurli", "wurlitzer", "electric piano", "e-piano", "epiano", "tine", "acoustic piano",
        "grand piano", "real piano", "fm piano", "dx7", "dx-7", "bell", "organ", "choir", "guitar", "strings",
        "brass", "sax", "flute", "vocal"))
    return WAVETABLE_CAVEAT if table_dependent else None


def serum_static_recipe_params(lower: str) -> dict[str, float]:
    """Swift ``serumStaticRecipeParams(fromLowercaseIntent:)`` — broad static Serum control recipe."""
    out: dict[str, float] = {}

    def put(key: str, value: float) -> None:
        out[key] = float(value)

    family = agent_sound_family(lower)
    env = envelope_recipe(family)
    is_pluck = family in (PLUCK, STAB)
    is_synthwave = any(w in lower for w in ("synthwave", "80s", "'80s", "80's", "retro"))
    is_bass = family in (BASS, FESTIVAL_BASS, SUB808)
    is_pad = family == PAD
    is_lead = family == LEAD
    is_supersaw = family == SUPERSAW
    is_festival_bass = family == FESTIVAL_BASS
    is_ep = family == ELECTRIC_PIANO
    is_keys = family == KEYS or is_ep
    wide = "wide" in lower or is_supersaw or is_synthwave

    put("Osc A On", 1.0)
    put("Osc A Level", 0.90 if is_bass else (0.86 if is_pluck else (0.76 if is_ep else 0.82)))
    put("Osc A WT Pos", 0.08 if family == SUB808 else (0.70 if is_festival_bass else (0.52 if family == BASS else (
        0.0 if is_ep else (0.62 if is_synthwave else (0.45 if is_keys else 0.55))))))
    put("Osc A Unison", 2.0 if is_festival_bass else (1.0 if is_ep else (7.0 if is_supersaw else (
        (3.0 if is_pluck else 5.0) if wide else 1.0))))
    put("Osc A Detune", 0.045 if is_festival_bass else (0.012 if is_ep else (0.22 if is_supersaw else (
        (0.08 if is_pluck else 0.16) if wide else 0.04))))
    put("Osc A Blend", 0.46 if is_bass else 0.70)
    put("Osc A Phase", 0.50)
    put("Osc A Rand", 0.0 if (is_pluck or family == SUB808) else 0.32)
    put("Osc A Pan", 0.50)

    if is_synthwave or wide or is_lead or is_keys:
        put("Osc B On", 1.0)
        put("Osc B Level", 0.18 if is_pluck else (0.14 if is_ep else (0.22 if is_keys else 0.38)))
        put("Osc B WT Pos", 0.12 if is_ep else (0.38 if is_keys else 0.58))
        put("Osc B Semitone", 7.0 if is_lead else 12.0)
        put("Osc B Unison", 1.0 if is_ep else (5.0 if is_supersaw else (3.0 if wide else 1.0)))
        put("Osc B Detune", 0.006 if is_ep else (0.16 if is_supersaw else (0.10 if wide else 0.03)))
        put("Osc B Rand", 0.0 if (is_pluck or is_ep) else 0.28)
    elif is_bass:
        put("Osc B On", 1.0)
        put("Osc B Level", 0.18 if family == SUB808 else (0.18 if is_festival_bass else 0.28))
        put("Osc B WT Pos", 0.08 if family == SUB808 else (0.58 if is_festival_bass else 0.32))
        put("Osc B Semitone", 0.0 if is_festival_bass else -12.0)
        put("Osc B Detune", 0.025 if is_festival_bass else 0.0)

    if is_bass:
        put("Sub On", 1.0); put("Sub Level", 0.70 if family == SUB808 else (0.34 if is_festival_bass else 0.46)); put("Sub Octave", -1.0)
    elif is_pluck or is_synthwave or is_keys:
        put("Sub On", 1.0); put("Sub Level", 0.08 if is_keys else 0.12); put("Sub Octave", -1.0)

    if any(w in lower for w in ("noise", "air", "breath", "vinyl")):
        put("Noise On", 1.0); put("Noise Level", 0.025 if is_pluck else (0.035 if is_keys else 0.08)); put("Noise Pitch", 0.42)
    elif not is_ep:
        put("Noise On", 0.0); put("Noise Level", 0.0)

    put("Filter On", 1.0)
    put("Filter Type", 0.30 if is_bass else 0.35)
    put("Filter Cutoff", {
        PLUCK: 0.54, STAB: 0.54, LEAD: 0.62, SUPERSAW: 0.68, FESTIVAL_BASS: 0.48, BASS: 0.36, SUB808: 0.28,
        ELECTRIC_PIANO: 0.64, KEYS: 0.58, PAD: 0.56, GENERIC: 0.50,
    }[family])
    put("Filter Resonance", 0.10 if is_ep else (0.10 if is_festival_bass else (0.14 if is_pluck else (0.12 if is_bass else 0.16))))
    put("Filter Drive", 0.08 if is_ep else (0.24 if is_festival_bass else (0.30 if is_bass else (0.14 if is_pluck else 0.18))))
    put("Filter Fat", 0.05 if is_ep else (0.18 if is_festival_bass else (0.24 if is_bass else 0.12)))
    put("Filter Mix", 1.0)
    put("Filter A", 1.0); put("Filter B", 0.65 if (is_synthwave or is_supersaw or is_keys) else 0.0)
    put("Filter Noise", 1.0 if "noise" in lower else 0.0)

    put("Env 1 Attack", env.attack)
    put("Env 1 Hold", env.hold)
    put("Env 1 Decay", env.decay)
    put("Env 1 Sustain", env.sustain)
    put("Env 1 Release", env.release)
    put("Env 2 Attack", 0.08 if family == PAD else 0.0)
    put("Env 2 Hold", 0.0)
    put("Env 2 Decay", env.filter_decay)
    put("Env 2 Sustain", 0.25 if family == PAD else 0.0)
    put("Env 2 Release", max(0.12, env.release * 0.65))
    put("Env 2 -> Filter Cutoff", env.filter_amount)
    put("Filter Env Amount", env.filter_amount)
    put("Velocity -> Filter Env", 0.34 if is_keys else 0.24)
    if not is_ep:
        put("Velocity -> Amp", 0.32 if is_keys else 0.18)

    if wide or is_synthwave or is_keys:
        put("Chorus On", 1.0); put("Chorus Mix", 0.28 if is_ep else (0.22 if is_keys else 0.30))
        put("Chorus Depth", 0.38 if is_ep else 0.44); put("Chorus Rate", 0.12 if is_ep else 0.18)
        put("Chorus Delay", 0.34 if is_ep else 0.28)
        if not is_ep:
            put("Hyper On", 0.0 if is_keys else 1.0); put("Hyper Mix", 0.0 if is_keys else 0.18); put("Hyper Detune", 0.22)
        put("Dimension On", 1.0); put("Dimension Mix", 0.08 if is_ep else (0.12 if is_keys else 0.18))
        put("Dimension Size", 0.42 if is_ep else 0.55)
    if is_synthwave or "delay" in lower or "echo" in lower or is_lead or (is_keys and not is_ep):
        put("Delay On", 1.0); put("Delay Mix", 0.14 if is_pluck else (0.12 if is_keys else 0.24)); put("Delay Feedback", 0.24)
        put("Delay Ping Pong", 1.0); put("Delay Time", 0.375); put("Delay Width", 0.70)
    if is_synthwave or "reverb" in lower or "space" in lower or is_pad or is_keys:
        put("Reverb On", 1.0); put("Reverb Mix", 0.20 if is_pluck else (0.20 if is_ep else (0.18 if is_keys else 0.36)))
        put("Reverb Decay", 0.42 if is_pluck else (0.46 if is_ep else (0.38 if is_keys else 0.62)))
        put("Reverb Size", 0.48 if is_ep else 0.56); put("Reverb Low Cut", 0.20); put("Reverb High Cut", 0.74)
    if is_bass or "drive" in lower or "saturation" in lower or is_synthwave or is_keys:
        put("Distortion On", 1.0)
        put("Distortion Drive", 0.22 if is_festival_bass else (0.36 if is_bass else (0.07 if is_ep else (0.10 if is_keys else 0.18))))
        put("Distortion Mix", 0.26 if is_festival_bass else (0.42 if is_bass else (0.10 if is_ep else (0.12 if is_keys else 0.20))))
        put("Distortion Tone", 0.48 if is_festival_bass else 0.55)
    put("EQ On", 1.0)
    put("EQ High Shelf Gain", 0.58 if is_synthwave else (0.42 if is_bass else 0.52))
    put("EQ High Shelf Freq", 0.72)
    if is_pluck:
        put("LFO 1 Rate", 0.25); put("LFO 1 -> Osc A WT Pos", 0.10)
    if is_ep:
        put("Tremolo On", 1.0); put("Tremolo Mix", 0.18); put("Tremolo Rate", 0.24); put("Tremolo Depth", 0.22)
        put("LFO 1 Rate", 0.20); put("LFO 1 -> Amp Level", 0.12)
        put("Macro 1", 0.62); put("Macro 2", 0.28); put("Macro 3", 0.30); put("Macro 4", 0.18)
        put("Macro 5", 0.40); put("Macro 6", 0.64); put("Macro 7", 0.20); put("Macro 8", 0.70)
    put("Master Volume", 0.74 if is_festival_bass else (0.78 if is_bass else (0.70 if is_ep else 0.72)))
    put("Polyphony", 1.0 if is_bass else (1.0 if family == SUB808 else (10.0 if is_supersaw else 8.0)))
    put("Mono", 1.0 if is_bass else 0.0)
    put("Legato", 1.0 if (is_lead and "legato" in lower) else 0.0)
    put("Portamento", 0.035 if is_festival_bass else (
        0.16 if ((is_lead or is_bass) and ("glide" in lower or "porta" in lower or "808" in lower)) else 0.0))
    if is_festival_bass:
        put("Macro 1", 0.48); put("Macro 2", 0.22); put("Macro 3", 0.16); put("Macro 4", 0.10)
        put("Macro 5", 0.34); put("Macro 6", 0.18); put("Macro 7", 0.06); put("Macro 8", 0.74)
    return out


def repair_serum_musicality(params: dict[str, float], intent: str, target_name: Optional[str] = None) -> None:
    """Swift ``repairSerumMusicality(_:intent:targetName:)`` — mutates ``params`` in place.

    Keeps envelopes musical per sound family (no collapsed blips), caps FX for
    plucks/basses and removes unrequested noise.
    """
    lower = intent.lower()
    if not looks_like_serum_intent(lower, target_name):
        return
    family = agent_sound_family(lower)
    env = envelope_recipe(family)
    n = normalize_parameter_name

    def set_(key: str, value: float) -> None:
        params[n(key)] = min(max(value, 0.0), 1.0)

    def raise_(key: str, floor: float) -> None:
        k = n(key)
        params[k] = max(params.get(k, floor), floor)

    def cap(key: str, ceiling: float) -> None:
        k = n(key)
        params[k] = min(params.get(k, ceiling), ceiling)

    def put_if_missing(key: str, value: float) -> None:
        k = n(key)
        if k not in params:
            params[k] = value

    put_if_missing("Env 1 Attack", env.attack)
    put_if_missing("Env 1 Hold", env.hold)
    put_if_missing("Env 1 Decay", env.decay)
    put_if_missing("Env 1 Sustain", env.sustain)
    put_if_missing("Env 1 Release", env.release)
    put_if_missing("Env 2 Decay", env.filter_decay)
    put_if_missing("Filter Env Amount", env.filter_amount)
    put_if_missing("Env 2 -> Filter Cutoff", env.filter_amount)

    if family in (PLUCK, STAB):
        raise_("Osc A Level", 0.78); raise_("Filter Cutoff", 0.50); cap("Filter Resonance", 0.22)
        cap("Filter Env Amount", 0.50); cap("Env 2 -> Filter Cutoff", 0.50)
        raise_("Env 1 Attack", 0.012); raise_("Env 1 Hold", 0.030); raise_("Env 1 Decay", 0.38)
        raise_("Env 1 Sustain", 0.12); raise_("Env 1 Release", 0.28); raise_("Env 2 Decay", 0.30)
        raise_("Env 2 Release", 0.18); cap("Reverb Mix", 0.22); cap("Delay Mix", 0.16)
    elif family == LEAD:
        raise_("Env 1 Sustain", 0.62); raise_("Env 1 Release", 0.24); raise_("Filter Cutoff", 0.54)
    elif family == SUPERSAW:
        raise_("Env 1 Sustain", 0.74); raise_("Env 1 Release", 0.34); raise_("Osc A Unison", 5.0); raise_("Filter Cutoff", 0.62)
    elif family == FESTIVAL_BASS:
        raise_("Osc A Level", 0.84); raise_("Osc A WT Pos", 0.62); cap("Osc A Unison", 3.0); cap("Osc A Detune", 0.08)
        cap("Osc B Level", 0.28); raise_("Sub Level", 0.28); raise_("Filter Cutoff", 0.42); cap("Filter Resonance", 0.18)
        cap("Filter Env Amount", 0.30); raise_("Env 1 Sustain", 0.76); cap("Env 1 Release", 0.16)
        cap("Reverb Mix", 0.06); cap("Delay Mix", 0.05); set_("Mono", 1.0); raise_("Portamento", 0.025)
    elif family == BASS:
        raise_("Env 1 Sustain", 0.48); cap("Env 1 Release", 0.24); cap("Reverb Mix", 0.08); cap("Delay Mix", 0.08)
        set_("Mono", 1.0)
    elif family == SUB808:
        raise_("Env 1 Decay", 0.60); raise_("Env 1 Release", 0.30); cap("Filter Cutoff", 0.42)
        cap("Reverb Mix", 0.04); cap("Delay Mix", 0.04); set_("Mono", 1.0); raise_("Portamento", 0.10)
    elif family == ELECTRIC_PIANO:
        cap("Osc A Unison", 1.0); cap("Osc A Detune", 0.04); raise_("Osc A Level", 0.70); raise_("Osc A WT Pos", 0.08)
        cap("Osc A WT Pos", 0.22); cap("Osc B Level", 0.22); raise_("Env 1 Decay", 0.48); cap("Env 1 Sustain", 0.38)
        raise_("Env 1 Release", 0.30); raise_("Filter Cutoff", 0.56); cap("Filter Resonance", 0.16)
        cap("Distortion Mix", 0.14); raise_("Chorus Mix", 0.20); cap("Delay Mix", 0.10); cap("Reverb Mix", 0.24)
        set_("Mono", 0.0)
    elif family == KEYS:
        raise_("Env 1 Decay", 0.42); raise_("Env 1 Sustain", 0.28); raise_("Env 1 Release", 0.22); cap("Reverb Mix", 0.24)
    elif family == PAD:
        raise_("Env 1 Attack", 0.18); raise_("Env 1 Sustain", 0.70); raise_("Env 1 Release", 0.58)
    else:
        raise_("Env 1 Decay", 0.28); raise_("Env 1 Release", 0.22)

    if not any(w in lower for w in ("noise", "air", "breath", "vinyl")):
        set_("Noise On", 0.0); set_("Noise Level", 0.0); set_("Filter Noise", 0.0)
    elif family in (PLUCK, STAB):
        cap("Noise Level", 0.035)
