"""Sound-design agent + instrument targets.

Ports:
* ``Generative/Generative.swift`` — :class:`DescribeASound` (offline heuristic,
  patch system prompt, balanced-JSON extraction, param application).
* ``Generative/Agents.swift`` — :class:`SoundAgent` (dynamic system prompt,
  prose/JSON merge, preset-name sanitiser, prose fallback note).
* ``Plugins/Plugins.swift`` — :class:`SoundDesign`, :class:`PluginParam`,
  :class:`BuiltinAnalogTarget`, :class:`VitalTarget`, :class:`GenericPluginTarget`.
* ``Plugins/AUHosting.swift`` — :class:`HostedPluginTarget` (AU alias/fuzzy
  parameter matching + value scaling) over the abstract
  :class:`HostedParamSurface` so VST3/CLAP hosts can plug in.
* ``App/App.swift`` ``replicateSonicSignature`` prompt builder.

``SoundAgent.design`` is BLOCKING (it calls the LLM); run it in a worker thread.
Targets' ``apply`` do small file I/O at most.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Protocol, runtime_checkable

from ..core.automation import ParamInfo
from ..dsp.instruments import AnalogPreset
from . import translation as T
from .llm import LLMBackend, LLMClient

WAVEFORMS = ("sine", "triangle", "saw", "square")

# ---------------------------------------------------------------------------
# Design records
# ---------------------------------------------------------------------------


@dataclass
class SoundDesign:
    """Backend-agnostic patch description the agent produces and a target realises."""

    preset_name: str = "Lemmings Patch"
    analog: Optional[AnalogPreset] = None
    params: dict[str, float] = field(default_factory=dict)
    notes: str = ""


@dataclass(frozen=True)
class PluginParam:
    id: str
    name: str
    min: float
    max: float


class InstrumentTargetError(Exception):
    """Port of Swift ``InstrumentTargetError``."""

    @classmethod
    def not_hosted(cls) -> "InstrumentTargetError":
        return cls("This plugin isn't currently hosted, so parameters can't be set live.")

    @classmethod
    def preset_write_failed(cls, s: str) -> "InstrumentTargetError":
        return cls(f"Couldn't write preset: {s}")

    @classmethod
    def unsupported(cls, s: str) -> "InstrumentTargetError":
        return cls(s)


class InstrumentTarget:
    """Target protocol: ``display_name``, ``parameters``, ``apply(design) -> summary``."""

    display_name: str = "Instrument"

    @property
    def parameters(self) -> list[PluginParam]:
        return []

    def apply(self, design: SoundDesign) -> str:  # pragma: no cover - abstract
        raise NotImplementedError


# ---------------------------------------------------------------------------
# DescribeASound
# ---------------------------------------------------------------------------

PATCH_SYSTEM_PROMPT = (
    "You are a synth-patch designer. Given a sound description, classify the sound family first, then reply with ONLY a JSON object "
    "with keys: osc1, osc2 (one of sine/triangle/saw/square), osc2Mix (0-1), detuneCents (0-30), "
    "cutoff (20-12000), resonance (0-1), attack, decay, sustain, release (seconds, 0-2), gain (0-1). "
    "Rhodes/electric-piano/Wurli sounds should use sine or triangle body, small osc2Mix, quick attack, medium decay, low sustain, medium release, low resonance, and moderate cutoff. "
    "Leads/saws/basses/plucks/pads should use distinct ADSR and oscillator choices instead of Init-like defaults. "
    "No prose, no markdown, no code fences."
)


def extract_json(text: str) -> Optional[str]:
    """First balanced ``{...}`` object in ``text`` (naive brace counting, like Swift)."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    for idx in range(start, len(text)):
        c = text[idx]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:idx + 1]
    return None


def _parse_json_object(text: str) -> Optional[dict[str, Any]]:
    raw = extract_json(text)
    if raw is None:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


class DescribeASound:
    """Turns a natural-language prompt into :class:`AnalogPreset` parameters."""

    patch_system_prompt = PATCH_SYSTEM_PROMPT
    extract_json = staticmethod(extract_json)

    def local(self, prompt: str) -> AnalogPreset:
        """Fully offline deterministic keyword heuristic (Swift ``local(_:)``)."""
        p = prompt.lower()
        preset = AnalogPreset()

        def has(*words: str) -> bool:
            return any(w in p for w in words)

        if has("bright", "buzzy", "harsh", "aggressive"):
            preset.osc1 = "saw"; preset.osc2 = "square"
        if has("warm", "soft", "mellow", "round", "analog"):
            preset.osc1 = "saw"; preset.osc2 = "triangle"; preset.osc2Mix = 0.35; preset.cutoff = 2400
        if has("hollow", "woody", "reedy", "organ"):
            preset.osc1 = "square"; preset.osc2 = "square"; preset.osc2Mix = 0.42
        if has("pure", "clean", "flute", "sine"):
            preset.osc1 = "sine"; preset.osc2Mix = 0

        if has("pluck", "stab", "percussive", "pizzicato", "marimba"):
            preset.osc1 = "saw"; preset.osc2 = "square"; preset.osc2Mix = 0.22
            preset.attack = 0.003; preset.decay = 0.22; preset.sustain = 0.18; preset.release = 0.18
            preset.cutoff = 2600; preset.resonance = 0.20; preset.detuneCents = 5
        if has("rhodes", "electric piano", "e-piano", "epiano", "wurli", "wurlitzer", "tine piano", "fm piano", "dx7 piano"):
            preset.osc1 = "sine"; preset.osc2 = "triangle"; preset.osc2Mix = 0.18
            preset.attack = 0.004; preset.decay = 0.52; preset.sustain = 0.28; preset.release = 0.46
            preset.cutoff = 4200; preset.resonance = 0.10; preset.detuneCents = 1; preset.gain = 0.58
        elif has("key", "keys", "keyboard", "m1", "house chord"):
            preset.osc1 = "square"; preset.osc2 = "triangle"; preset.osc2Mix = 0.36
            preset.attack = 0.006; preset.decay = 0.34; preset.sustain = 0.46; preset.release = 0.28
            preset.cutoff = 3000; preset.resonance = 0.18
        if has("lead", "screaming", "solo", "hook", "melody"):
            preset.osc1 = "saw"; preset.osc2 = "saw"; preset.osc2Mix = 0.54
            preset.attack = 0.006; preset.decay = 0.22; preset.sustain = 0.74; preset.release = 0.22
            preset.cutoff = 4400; preset.resonance = 0.32; preset.detuneCents = 8
        if has("supersaw", "super saw", "wide saw", "festival", "trance saw", "big saw"):
            preset.osc1 = "saw"; preset.osc2 = "saw"; preset.osc2Mix = 0.82
            preset.attack = 0.018; preset.decay = 0.38; preset.sustain = 0.82; preset.release = 0.55
            preset.cutoff = 6200; preset.resonance = 0.18; preset.detuneCents = 22; preset.gain = 0.42
        if has("saw", "saw bass", "reese") and not has("supersaw", "super saw"):
            preset.osc1 = "saw"; preset.osc2 = "saw"; preset.osc2Mix = 0.62
            preset.attack = 0.004; preset.decay = 0.20; preset.sustain = 0.72; preset.release = 0.12
            preset.cutoff = 1400; preset.resonance = 0.22; preset.detuneCents = 12
        if has("bass", "sub", "low"):
            preset.osc1 = "sine"; preset.osc2 = "saw"; preset.osc2Mix = 0.20
            preset.attack = 0.003; preset.decay = 0.20; preset.sustain = 0.80; preset.release = 0.10
            preset.cutoff = 650; preset.resonance = 0.18; preset.detuneCents = 2; preset.gain = 0.68
        if has("tiesto", "tiësto", "epic bass", "festival bass", "progressive bass", "big room bass",
               "mainstage bass", "trance bass", "edm bass"):
            preset.osc1 = "saw"; preset.osc2 = "sine"; preset.osc2Mix = 0.24
            preset.attack = 0.003; preset.decay = 0.18; preset.sustain = 0.84; preset.release = 0.09
            preset.cutoff = 1250; preset.resonance = 0.12; preset.detuneCents = 4; preset.gain = 0.66
        if has("808", "sub drop", "boomy"):
            preset.osc1 = "sine"; preset.osc2 = "triangle"; preset.osc2Mix = 0.08
            preset.attack = 0.002; preset.decay = 1.20; preset.sustain = 0.0; preset.release = 0.55
            preset.cutoff = 300; preset.resonance = 0.08; preset.detuneCents = 0; preset.gain = 0.78
        if has("pad", "lush", "swell", "ambient", "string", "wash"):
            preset.osc1 = "saw"; preset.osc2 = "triangle"; preset.osc2Mix = 0.60
            preset.attack = 0.65; preset.decay = 0.8; preset.sustain = 0.88; preset.release = 1.4
            preset.cutoff = 2600; preset.resonance = 0.16; preset.detuneCents = 14; preset.gain = 0.38

        if has("dark", "muffled", "dull", "lofi", "lo-fi"):
            preset.cutoff = min(preset.cutoff, 900)
        if has("bright", "open", "airy", "sparkle"):
            preset.cutoff = max(preset.cutoff, 5600)
        if has("squelch", "acid", "resonant", "talky"):
            preset.resonance = 0.78; preset.cutoff = min(max(preset.cutoff, 900), 2200)

        if has("80s", "'80s", "synthwave", "retro wave", "retrowave"):
            preset.osc1 = "saw"; preset.osc2 = "square"; preset.osc2Mix = max(preset.osc2Mix, 0.28)
            preset.cutoff = max(preset.cutoff, 2400); preset.resonance = max(preset.resonance, 0.22)
            preset.detuneCents = max(preset.detuneCents, 9)
            if has("pluck"):
                preset.decay = max(preset.decay, 0.24); preset.sustain = max(preset.sustain, 0.20)
                preset.release = max(preset.release, 0.22)
        if has("detuned", "fat", "wide", "unison", "super"):
            preset.detuneCents = max(preset.detuneCents, 18); preset.osc2Mix = max(preset.osc2Mix, 0.6)
        if has("thin", "tight"):
            preset.detuneCents = min(preset.detuneCents, 2); preset.osc2Mix = min(preset.osc2Mix, 0.18)
        if has("punchy"):
            preset.attack = min(preset.attack, 0.004); preset.decay = max(preset.decay, 0.14)
        return preset

    def apply(self, params: dict[str, Any], base: AnalogPreset) -> AnalogPreset:
        """Apply a parsed JSON param dict onto ``base`` (Swift ``apply(_:onto:)``)."""
        preset = base.copy()
        for key in ("osc1", "osc2"):
            v = params.get(key)
            if isinstance(v, str) and v in WAVEFORMS:
                setattr(preset, key, v)
        for key in ("osc2Mix", "detuneCents", "cutoff", "resonance", "attack", "decay", "sustain", "release", "gain"):
            v = _num(params.get(key))
            if v is not None:
                setattr(preset, key, v)
        return preset

    def _from_model_text(self, prompt: str, text: str) -> AnalogPreset:
        obj = _parse_json_object(text)
        if obj is None:
            return self.local(prompt)
        return self.apply(obj, self.local(prompt))

    def remote(self, prompt: str, api_key: str) -> AnalogPreset:
        """Claude path (max_tokens 400). Falls back to :meth:`local` on any miss. Blocking."""
        if not api_key:
            return self.local(prompt)
        import urllib.request

        from . import llm as _llm
        body = json.dumps({
            "model": _llm.CLAUDE_MODEL, "max_tokens": 400, "system": PATCH_SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
        }).encode()
        req = urllib.request.Request(_llm.CLAUDE_URL, data=body, method="POST")
        req.add_header("x-api-key", api_key)
        req.add_header("anthropic-version", _llm.CLAUDE_API_VERSION)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = LLMClient.parse_claude_response(resp.read())
        except Exception:
            return self.local(prompt)
        return self._from_model_text(prompt, text)

    def ollama(self, prompt: str, client: Any, model: str) -> AnalogPreset:
        """Local Ollama path (``format: json``). Raises Ollama errors like Swift; parse misses fall back."""
        text = client.generate_json(model, PATCH_SYSTEM_PROMPT, prompt)
        return self._from_model_text(prompt, text)


# ---------------------------------------------------------------------------
# SoundAgent
# ---------------------------------------------------------------------------


def _capitalized(word: str) -> str:
    """Approximation of Foundation ``String.capitalized`` for one token (digits start a new word)."""
    out = []
    prev_letter = False
    for ch in word:
        if ch.isalpha():
            out.append(ch.lower() if prev_letter else ch.upper())
            prev_letter = True
        else:
            out.append(ch)
            prev_letter = ch in "'’"
    return "".join(out)


_PRESET_VERB_RE = re.compile(r"^\s*(create|make|give|design|build)\s+(me\s+)?(an?\s+)?", re.IGNORECASE)
_STYLE_RE = re.compile(r"\bstyle\b", re.IGNORECASE)
_TOKEN_TRIM = "'`‘’.,;:!?"


def sanitized_preset_name(proposed: Optional[str], fallback: str) -> str:
    """Swift ``sanitizedPresetName``: short patch name, never the literal prompt."""
    source = proposed if (proposed is not None and proposed.strip()) else fallback
    source = source.replace("’", "'")
    stripped = _PRESET_VERB_RE.sub("", source, count=1)
    stripped = _STYLE_RE.sub("", stripped)
    stripped = stripped.replace("'80s", "80s").replace("‘80s", "80s").replace('"', "").strip()
    words: list[str] = []
    for token in stripped.split()[:8]:
        raw = token.strip(_TOKEN_TRIM).lower()
        if raw in ("80s", "'80s"):
            words.append("80s")
        elif raw == "ai":
            words.append("AI")
        else:
            words.append(_capitalized(raw))
    name = " ".join(words).strip()
    return name or "Lemmings Patch"


def _fmt(d: float) -> str:
    return str(int(d)) if abs(d) >= 100 else f"{d:.2f}"


def prose_fallback_note(description: str, model_text: str, target_name: str,
                        prompt_param_count: int, response_param_count: int) -> str:
    """Swift ``proseFallbackNote``."""
    combined = (description + "\n" + model_text + "\n" + target_name).lower()

    def c(*w: str) -> bool:
        return any(x in combined for x in w)

    if c("rhodes", "electric piano", "e-piano", "epiano", "wurli", "wurlitzer", "tine", "dx7 piano", "fm piano"):
        family = "Rhodes/electric-piano"
    elif c("supersaw", "super saw"):
        family = "supersaw"
    elif c("tiesto", "tiësto", "mainstage", "festival", "big room", "epic"):
        family = "festival/progressive"
    elif c("pluck", "plucky"):
        family = "pluck"
    elif c("808", "sub bass", "subbass"):
        family = "808/sub-bass"
    elif c("bass"):
        family = "bass"
    elif c("lead"):
        family = "lead"
    elif c("pad", "ambient", "wash"):
        family = "pad"
    elif c("keys", "piano", "stab"):
        family = "keys/stab"
    else:
        family = "generic synth"
    if prompt_param_count > 0 or response_param_count > 0:
        if prompt_param_count > 0 and response_param_count > 0:
            source = "the user prompt and the AI prose"
        elif response_param_count > 0:
            source = "the AI prose"
        else:
            source = "the user prompt"
        return (f"AI returned prose instead of JSON; parsed {source} as a {family} sound-family recipe and "
                f"translated it into concrete plug-in parameter moves.")
    return ("AI returned prose instead of JSON; LemmingsStudio could not find a concrete sound-family recipe in "
            "the prompt or response.")


def sound_agent_system_prompt(target_display_name: str, params: list[PluginParam]) -> str:
    """The dynamic Sound Agent system prompt (Swift ``SoundAgent.design``)."""
    if not params:
        param_list = "(this target exposes no introspectable parameters; use generic synth terms)"
    else:
        param_list = "\n".join(f"{p.id} [{p.name}] range {_fmt(p.min)}…{_fmt(p.max)}" for p in params)
    return f"""You are a synthesis sound-designer driving {target_display_name}. Translate the
FULL user request into concrete parameter values. Do not shorten, paraphrase,
or truncate the request before deciding the patch.

Use these exact host parameter ids/display names when they are useful:
{param_list}

If the target is Serum or Serum 2, do NOT collapse the patch to generic
macros. Use the Serum/Serum 2 synthesis vocabulary directly. The agentic
layer knows a broad static Serum map and will fuzzy-map these names to
whatever AU parameters Serum actually exposes in this host instance.
For festival/progressive/epic/mainstage bass requests, especially Tiesto-like
references, avoid hollow square-wave patches: use a saw-forward mono bass
with controlled sub, modest detune, low resonance, tight release, and mostly
dry FX.

For Rhodes/electric-piano/Wurli/tine/FM-piano requests, do not leave the
target near Init. Use a dedicated electric-piano recipe: sine/triangle
oscillator body, small octave-up tine layer, low resonance, percussive
attack, medium decay, low sustain, playable release, chorus/tremolo, and
subtle room. This is a different family from generic piano/keys.
Good Serum control names include:
{T.SERUM_AGENT_PARAMETER_REFERENCE}

If the target is a LemmingsStudio stock synth / analog device, use the
stock analog vocabulary directly. Good stock control names include:
cutoff, resonance, attack, decay, sustain, release, detuneCents, osc2Mix, gain.
For stock synth ADSR, use seconds for attack/decay/release and normalized
0...1 for sustain/gain/osc2Mix/resonance; do not use click-length envelopes
for leads, saws, keys, supersaws, basses, 808s, or pads.

Prefer normalized 0...1 for continuous plug-in controls, small integers for unison,
semitone/polyphony, and 0/1 for on/off switches.

Reply with a JSON object: {{"presetName": string, "notes": string,
"params": {{ "<param_id_or_serum_style_name>": number, ... }}}}. Pick musical,
in-range values. Prefer normalized 0...1 values when the exact AU range is unknown.
The presetName should be a short patch name like "80s Synthwave Pluck", not
the literal prompt and not the first few words of the prompt.

IMPORTANT: never claim that you changed a control the host cannot access. When an important
control, mode, wavetable, routing switch, modulation assignment, or FX setting is unavailable,
include concise manual completion steps in the notes field. Name the exact knob/control path,
give a direction or approximate value/range, and state the listening goal."""


class SoundAgent:
    """Designs a patch for a target using the selected LLM backend (Swift ``SoundAgent``)."""

    def __init__(self, backend: LLMBackend, client: Optional[LLMClient] = None) -> None:
        self.backend = backend
        self._client = client or LLMClient(backend)

    def design(self, description: str, target: InstrumentTarget) -> SoundDesign:
        """BLOCKING. Never raises: falls back to the offline heuristic on any LLM failure."""
        if self.backend.is_offline:
            return SoundDesign(sanitized_preset_name(None, description), DescribeASound().local(description),
                               notes="Offline heuristic patch.")
        system = sound_agent_system_prompt(target.display_name, target.parameters)
        try:
            text = self._client.complete(system, description, True)
        except Exception:
            return self._fallback(description)
        return self.merge(description, text, target)

    @staticmethod
    def merge(description: str, text: str, target: InstrumentTarget) -> SoundDesign:
        """Prose/JSON merge of the model reply with the user's own request (pure; testable)."""
        name = target.display_name
        request_params = T.normalized_plugin_params_from_natural_language(description, name)
        natural_params = T.normalized_plugin_params_from_natural_language(text, name)
        obj = _parse_json_object(text)
        intent = description + "\n" + text
        if obj is None:
            design = SoundDesign(sanitized_preset_name(None, description),
                                 notes=prose_fallback_note(description, text, name,
                                                           len(request_params), len(natural_params)))
            design.params.update(request_params)
            design.params.update(natural_params)
            if not design.params:
                design.params.update(T.fallback_macro_params(intent, name))
                design.notes += ("\nNo direct sound-family recipe or prose knobs were found, so LemmingsStudio "
                                 "used macro fallback parameters.")
            T.repair_serum_musicality(design.params, intent, name)
            design.analog = DescribeASound().local(description)
            caveat = T.wavetable_timbre_caveat(intent, name)
            if caveat:
                design.notes += ("" if not design.notes else "\n") + caveat
            return design

        proposed = obj.get("presetName")
        notes = obj.get("notes")
        design = SoundDesign(sanitized_preset_name(proposed if isinstance(proposed, str) else None, description),
                             notes=notes if isinstance(notes, str) else "")
        translated = T.normalized_plugin_params(obj)
        design.params.update(request_params)
        design.params.update(natural_params)
        design.params.update(translated)
        if not translated and isinstance(obj.get("params"), dict):
            for k, v in obj["params"].items():
                d = _num(v)
                if d is not None:
                    design.params[k] = d
        if not design.params:
            design.params.update(T.fallback_macro_params(intent, name))
            design.notes += ("" if not design.notes else "\n") + (
                "No explicit usable knobs were found in JSON/prose, so LemmingsStudio generated a conservative "
                "macro patch instead of reporting a fake success.")
        elif (natural_params or request_params) and "natural" not in design.notes.lower():
            design.notes += ("" if not design.notes else "\n") + \
                "Also parsed natural-language patch details from the prompt/response."
        T.repair_serum_musicality(design.params, intent, name)
        if isinstance(target, BuiltinAnalogTarget):
            design.analog = DescribeASound().local(description)
        caveat = T.wavetable_timbre_caveat(intent, name)
        if caveat:
            design.notes += ("" if not design.notes else "\n") + caveat
        return design

    @staticmethod
    def _fallback(d: str) -> SoundDesign:
        return SoundDesign(sanitized_preset_name(None, d), DescribeASound().local(d),
                           notes="Fell back to offline heuristic.")


# ---------------------------------------------------------------------------
# Built-in analog target
# ---------------------------------------------------------------------------

STOCK_ANALOG_ALIASES: dict[str, str] = {
    "filtercutoff": "cutoff", "cutoff": "cutoff", "filcutoff": "cutoff", "brightness": "cutoff", "tone": "cutoff",
    "filterresonance": "resonance", "resonance": "resonance", "reso": "resonance", "q": "resonance",
    "env1attack": "attack", "ampattack": "attack", "attack": "attack", "atk": "attack",
    "env1decay": "decay", "ampdecay": "decay", "decay": "decay", "dec": "decay",
    "env1sustain": "sustain", "ampsustain": "sustain", "sustain": "sustain", "sus": "sustain",
    "env1release": "release", "amprelease": "release", "release": "release", "rel": "release",
    "osc2mix": "osc2Mix", "oscbmix": "osc2Mix", "oscmix": "osc2Mix", "blend": "osc2Mix", "oscblevel": "osc2Mix",
    "detune": "detuneCents", "detunecents": "detuneCents", "fine": "detuneCents", "spread": "detuneCents", "width": "detuneCents",
    "gain": "gain", "volume": "gain", "level": "gain", "output": "gain", "mastervolume": "gain",
}


def _alnum_lower(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


class BuiltinAnalogTarget(InstrumentTarget):
    """Drives a live ``StockAnalogPatchable`` synth and mirrors values into the track's built-in DeviceModel.

    ``synth`` may be None when the engine has no live instrument yet; in that
    case values are only written to the DeviceModel (if any).
    """

    def __init__(self, synth: Any = None, track: Any = None) -> None:
        self.synth = synth
        self.track = track

    @property
    def display_name(self) -> str:  # type: ignore[override]
        name = getattr(self.synth, "stock_analog_display_name", "") if self.synth is not None else ""
        return name or "Built-in Analog"

    def _available(self) -> list[ParamInfo]:
        if self.synth is not None:
            return list(self.synth.stock_analog_parameters)
        dev = self._device_model()
        if dev is not None:
            from ..dsp.registry import params_for_device
            return list(params_for_device(dev.kind))
        from ..dsp.instruments import ANALOG_PARAMS
        return list(ANALOG_PARAMS)

    @property
    def parameters(self) -> list[PluginParam]:
        return [PluginParam(p.id, p.name, p.min, p.max) for p in self._available()]

    def _device_model(self) -> Any:
        if self.track is None:
            return None
        for d in getattr(self.track, "devices", []):
            if getattr(d.kind, "is_builtin_track_instrument", False):
                return d
        return None

    @staticmethod
    def map_stock_analog_param(key: str, available: list[ParamInfo]) -> Optional[ParamInfo]:
        n = _alnum_lower(key)
        pid = STOCK_ANALOG_ALIASES.get(n)
        if pid is not None:
            for p in available:
                if p.id == pid:
                    return p
        for p in available:
            if _alnum_lower(p.id) == n or _alnum_lower(p.name) == n:
                return p
        return None

    @staticmethod
    def scale_stock_analog_value(value: float, p: ParamInfo) -> float:
        v = value if math.isfinite(value) else p.min
        if p.max > 1.0 and 0.0 <= v <= 1.0:
            return p.min + (p.max - p.min) * v
        return min(max(v, p.min), p.max)

    def apply(self, design: SoundDesign) -> str:
        changed = 0
        written: dict[str, float] = {}
        available = self._available()
        if design.analog is not None:
            if self.synth is not None:
                self.synth.apply_stock_analog_preset(design.analog)
            for p in available:
                if hasattr(design.analog, p.id):
                    written[p.id] = float(getattr(design.analog, p.id))
            changed += 1
        for raw_key, raw_value in design.params.items():
            mapped = self.map_stock_analog_param(raw_key, available)
            if mapped is None:
                continue
            value = self.scale_stock_analog_value(float(raw_value), mapped)
            if self.synth is not None:
                self.synth.set_stock_analog_param(mapped.id, value)
            written[mapped.id] = value
            changed += 1
        if changed == 0:
            raise InstrumentTargetError.unsupported(
                f"The Sound Agent produced no usable stock-synth parameters for {self.display_name}.")
        dev = self._device_model()
        if dev is not None:
            for pid in list(dev.params.keys()) + [k for k in written if k not in dev.params]:
                if self.synth is not None:
                    try:
                        dev.params[pid] = float(self.synth.get_stock_analog_param(pid))
                        continue
                    except Exception:
                        pass
                if pid in written:
                    dev.params[pid] = written[pid]
        return (f"Applied “{design.preset_name}” to {self.display_name} using stock analog "
                f"ADSR/filter/oscillator controls.")


# ---------------------------------------------------------------------------
# Vital target
# ---------------------------------------------------------------------------


def _music_dir() -> Path:
    home = Path.home()
    if sys.platform == "win32":
        user = os.environ.get("USERPROFILE")
        if user:
            home = Path(user)
    return home / "Music"


def _documents_dir() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / "Documents"


class VitalTarget(InstrumentTarget):
    """Writes a real ``.vital`` JSON preset under ``Music/Vital/Presets/Lemmings``.

    On Windows Vital's default user folder is ``Documents\\Vital``; we use that
    when it exists, otherwise ``~/Music/Vital`` like macOS.
    """

    display_name = "Vital"

    def __init__(self, preset_dir: Optional[Path] = None) -> None:
        self._preset_dir = preset_dir

    @property
    def parameters(self) -> list[PluginParam]:
        return [PluginParam("osc_1_wave", "Osc 1 Wave", 0, 1),
                PluginParam("filter_1_cutoff", "Filter Cutoff", 8, 136),
                PluginParam("filter_1_resonance", "Filter Resonance", 0, 1),
                PluginParam("env_1_attack", "Env Attack", 0, 2),
                PluginParam("env_1_release", "Env Release", 0, 4)]

    @property
    def preset_dir(self) -> Path:
        if self._preset_dir is not None:
            return self._preset_dir
        docs_vital = _documents_dir() / "Vital"
        if sys.platform == "win32" and docs_vital.exists():
            return docs_vital / "Presets" / "Lemmings"
        return _music_dir() / "Vital" / "Presets" / "Lemmings"

    def apply(self, design: SoundDesign) -> str:
        path = self.write_preset(design)
        return f"Wrote Vital preset → {path}. Open it from Vital's browser (Lemmings folder)."

    @staticmethod
    def preset_json(design: SoundDesign) -> dict[str, Any]:
        a = design.analog or AnalogPreset()
        cutoff_midi = 12 * math.log2(max(a.cutoff, 20) / 440) + 69
        settings: dict[str, Any] = {
            "osc_1_on": 1, "osc_1_transpose": 0, "filter_1_on": 1,
            "filter_1_cutoff": min(max(cutoff_midi, 8), 136),
            "filter_1_resonance": min(max(a.resonance, 0), 1),
            "env_1_attack": a.attack, "env_1_decay": a.decay, "env_1_sustain": a.sustain,
            "env_1_release": a.release, "volume": float(a.gain) * 10000, "polyphony": 8,
        }
        for k, v in design.params.items():
            settings[k] = v
        return {"synth_version": "1.5.5", "preset_name": design.preset_name, "author": "Lemmings Studio",
                "comments": design.notes, "settings": settings}

    def write_preset(self, design: SoundDesign) -> Path:
        data = json.dumps(self.preset_json(design), indent=2, sort_keys=True)
        try:
            self.preset_dir.mkdir(parents=True, exist_ok=True)
            safe = design.preset_name.replace("/", "-").replace("\\", "-")
            path = self.preset_dir / f"{safe}.vital"
            path.write_text(data, encoding="utf-8")
        except OSError as e:
            raise InstrumentTargetError.preset_write_failed(str(e)) from e
        return path


# ---------------------------------------------------------------------------
# Generic proprietary-plugin handoff
# ---------------------------------------------------------------------------


def _swift_double(v: float) -> str:
    return repr(float(v))


class GenericPluginTarget(InstrumentTarget):
    """Writes a markdown sound-design handoff for synths with closed preset formats."""

    def __init__(self, name: str, preset_folder_hint: Optional[str] = None) -> None:
        self.display_name = name
        self.preset_folder_hint = preset_folder_hint

    def apply(self, design: SoundDesign) -> str:
        path = self.write_design_handoff(design)
        return (f"Saved a sound-design handoff for {self.display_name} → {path}. To apply it live, host "
                f"{self.display_name} on the selected track as a plug-in and the agent will drive its exposed "
                f"parameters directly.")

    def write_design_handoff(self, design: SoundDesign) -> Path:
        if self.preset_folder_hint:
            base = Path(os.path.expanduser(self.preset_folder_hint))
        else:
            base = _music_dir() / "LemmingsStudio" / "Sound Designs" / self.display_name
        base.mkdir(parents=True, exist_ok=True)
        safe = design.preset_name.replace("/", "-").replace("\\", "-")
        path = base / f"{safe}.lemmings-sounddesign.md"
        params = "\n".join(f"- {k}: {_swift_double(design.params[k])}" for k in sorted(design.params))
        if design.analog is not None:
            a = design.analog
            analog = "\n".join(f"- {k}: {_swift_double(getattr(a, k))}"
                               for k in ("cutoff", "resonance", "attack", "decay", "sustain", "release", "gain"))
        else:
            analog = "- no built-in analog macro block"
        body = (
            f"# {design.preset_name}\n\n"
            f"Target: {self.display_name}\n\n"
            f"{design.notes}\n\n"
            f"## Macro / parameter plan\n"
            f"{params if params else '- no explicit plugin parameters'}\n\n"
            f"## Built-in synth reference\n"
            f"{analog}\n\n"
            f"## How to use\n"
            f"Proprietary synth preset files are not written blindly. Load/host {self.display_name} as a plug-in "
            f"inside LemmingsStudio, then run the Sound Agent again so it can drive exposed parameters live. Use "
            f"this note as a manual recipe or macro-mapping reference."
        )
        path.write_text(body, encoding="utf-8")
        return path


# ---------------------------------------------------------------------------
# Hosted plug-in target (AUHosting.swift alias/fuzzy matcher over an abstract surface)
# ---------------------------------------------------------------------------


@runtime_checkable
class HostedParamSurface(Protocol):
    """Abstract parameter surface of a live hosted plug-in (VST3/CLAP/AU)."""

    def parameters(self) -> list[tuple[str, str, float, float]]:
        """``[(id, name, min, max), ...]``."""
        ...

    def set_value(self, id: str, value: float) -> None:
        ...


@dataclass(frozen=True)
class _HP:
    address: str      # the surface id (numeric ids play the AU "address" role)
    identifier: str   # textual id ("" when the id is purely numeric)
    display_name: str
    min: float
    max: float


def _compact_search_text(text: str) -> str:
    return _alnum_lower(text)


def _compact_parameter_text(p: _HP) -> str:
    return _alnum_lower(" ".join([p.display_name, p.identifier]))


def _strip_seps(s: str, chars: str = " _-") -> str:
    for c in chars:
        s = s.replace(c, "")
    return s


SERUM_ALIAS_MAP: dict[str, list[str]] = {
    "oscaon": ["A On", "Osc A On", "Oscillator A On"],
    "oscalevel": ["A Vol", "A Volume", "A Level", "Osc A Vol", "Osc A Volume", "Osc A Level", "Oscillator A Level", "Osc 1 Level", "Osc1 Level"],
    "oscapan": ["A Pan", "Osc A Pan"],
    "oscawtpos": ["A WTPos", "A WT Pos", "A Wavetable Pos", "A Position", "Osc A WTPos", "Osc A WT Pos", "WT Pos A", "Wavetable Position A"],
    "oscaunison": ["A Uni", "A Unison", "Osc A Uni", "Osc A Unison", "Unison A", "Osc 1 Unison"],
    "oscadetune": ["A Det", "A Detune", "Osc A Det", "Osc A Detune", "Detune A", "Osc 1 Detune"],
    "oscablend": ["A Blend", "Osc A Blend", "Blend A"],
    "oscaphase": ["A Phase", "Osc A Phase", "Phase A"],
    "oscarand": ["A Rand", "A Random", "Osc A Rand", "Rand A"],
    "oscawarp": ["A Warp", "Osc A Warp", "Warp A"],
    "oscawarpmode": ["A Warp Mode", "Osc A Warp Mode", "Warp Mode A"],
    "oscaoctave": ["A Oct", "A Octave", "Osc A Oct", "Osc A Octave"],
    "oscasemitone": ["A Semi", "A Semitone", "Osc A Semi", "Osc A Semitone"],
    "oscafine": ["A Fine", "Osc A Fine", "Fine A"],

    "oscbon": ["B On", "Osc B On", "Oscillator B On"],
    "oscblevel": ["B Vol", "B Volume", "B Level", "Osc B Vol", "Osc B Volume", "Osc B Level", "Oscillator B Level", "Osc 2 Level", "Osc2 Level"],
    "oscbpan": ["B Pan", "Osc B Pan"],
    "oscbwtpos": ["B WTPos", "B WT Pos", "B Wavetable Pos", "B Position", "Osc B WTPos", "Osc B WT Pos", "WT Pos B"],
    "oscbunison": ["B Uni", "B Unison", "Osc B Uni", "Osc B Unison", "Unison B", "Osc 2 Unison"],
    "oscbdetune": ["B Det", "B Detune", "Osc B Det", "Osc B Detune", "Detune B", "Osc 2 Detune"],
    "oscbblend": ["B Blend", "Osc B Blend", "Blend B"],
    "oscbphase": ["B Phase", "Osc B Phase", "Phase B"],
    "oscbrand": ["B Rand", "B Random", "Osc B Rand", "Rand B"],
    "oscbwarp": ["B Warp", "Osc B Warp", "Warp B"],
    "oscbwarpmode": ["B Warp Mode", "Osc B Warp Mode", "Warp Mode B"],
    "oscboctave": ["B Oct", "B Octave", "Osc B Oct", "Osc B Octave"],
    "oscbsemitone": ["B Semi", "B Semitone", "Osc B Semi", "Osc B Semitone"],
    "oscbfine": ["B Fine", "Osc B Fine", "Fine B"],

    "subon": ["Sub On", "Sub Enable"],
    "sublevel": ["Sub Vol", "Sub Volume", "Sub Level"],
    "subpan": ["Sub Pan"],
    "suboctave": ["Sub Oct", "Sub Octave"],
    "subwave": ["Sub Wave", "Sub Shape"],
    "noiseon": ["Noise On", "Nse On"],
    "noiselevel": ["Noise Vol", "Noise Volume", "Noise Level", "Nse Vol", "Nse Level"],
    "noisepitch": ["Noise Pitch", "Nse Pitch"],
    "noisestart": ["Noise Start", "Nse Start"],
    "noiserand": ["Noise Rand", "Nse Rand"],

    "filteron": ["Filter On", "Fil On", "Flt On"],
    "filtertype": ["Filter Type", "Fil Type", "Flt Type"],
    "filtercutoff": ["Cutoff", "Filter Cutoff", "Fil Cutoff", "Flt Cutoff", "Filter Freq", "Fil Freq", "Frequency"],
    "filterresonance": ["Res", "Reso", "Resonance", "Filter Res", "Fil Res", "Filter Resonance", "Flt Res"],
    "filterdrive": ["Filter Drive", "Fil Drive", "Flt Drive", "Drive"],
    "filterfat": ["Filter Fat", "Fil Fat", "Flt Fat", "Fat"],
    "filtermix": ["Filter Mix", "Fil Mix", "Flt Mix"],
    "filterpan": ["Filter Pan", "Fil Pan"],
    "filterkeytrack": ["Filter Keytrack", "Fil Keytrack", "Keytrack"],
    "filtera": ["Filter A", "Fil A", "A to Filter", "Osc A Filter"],
    "filterb": ["Filter B", "Fil B", "B to Filter", "Osc B Filter"],
    "filterc": ["Filter C", "Fil C", "C to Filter", "Osc C Filter"],
    "filternoise": ["Filter Noise", "Fil Noise", "Noise to Filter"],
    "filtersub": ["Filter Sub", "Fil Sub", "Sub to Filter"],

    "env1attack": ["Env1 Atk", "Env 1 Atk", "Env1 Attack", "Env 1 Attack", "Amp Attack", "Attack"],
    "env1hold": ["Env1 Hold", "Env 1 Hold", "Hold"],
    "env1decay": ["Env1 Dec", "Env 1 Dec", "Env1 Decay", "Env 1 Decay", "Decay"],
    "env1sustain": ["Env1 Sus", "Env 1 Sus", "Env1 Sustain", "Env 1 Sustain", "Sustain"],
    "env1release": ["Env1 Rel", "Env 1 Rel", "Env1 Release", "Env 1 Release", "Amp Release", "Release"],
    "env2attack": ["Env2 Atk", "Env 2 Atk", "Env2 Attack", "Env 2 Attack"],
    "env2hold": ["Env2 Hold", "Env 2 Hold"],
    "env2decay": ["Env2 Dec", "Env 2 Dec", "Env2 Decay", "Env 2 Decay"],
    "env2sustain": ["Env2 Sus", "Env 2 Sus", "Env2 Sustain", "Env 2 Sustain"],
    "env2release": ["Env2 Rel", "Env 2 Rel", "Env2 Release", "Env 2 Release"],
    "env3attack": ["Env3 Atk", "Env 3 Atk", "Env3 Attack", "Env 3 Attack"],
    "env3decay": ["Env3 Dec", "Env 3 Dec", "Env3 Decay", "Env 3 Decay"],
    "env3sustain": ["Env3 Sus", "Env 3 Sus", "Env3 Sustain", "Env 3 Sustain"],
    "env3release": ["Env3 Rel", "Env 3 Rel", "Env3 Release", "Env 3 Release"],

    "lfo1rate": ["LFO1 Rate", "LFO 1 Rate", "LFO1 Speed", "LFO 1 Speed"],
    "lfo1rise": ["LFO1 Rise", "LFO 1 Rise"],
    "lfo1delay": ["LFO1 Delay", "LFO 1 Delay"],
    "lfo1smooth": ["LFO1 Smooth", "LFO 1 Smooth"],
    "lfo2rate": ["LFO2 Rate", "LFO 2 Rate", "LFO2 Speed", "LFO 2 Speed"],
    "lfo3rate": ["LFO3 Rate", "LFO 3 Rate"],
    "lfo4rate": ["LFO4 Rate", "LFO 4 Rate"],
    "lfo5rate": ["LFO5 Rate", "LFO 5 Rate"],
    "lfo6rate": ["LFO6 Rate", "LFO 6 Rate"],

    "distortionon": ["Dist On", "Distortion On", "Dist Enable"],
    "distortiondrive": ["Dist Drive", "Distortion Drive", "Drive"],
    "distortionmix": ["Dist Mix", "Distortion Mix", "Dist Wet"],
    "distortiontone": ["Dist Tone", "Distortion Tone"],
    "hyperon": ["Hyper On"], "hypermix": ["Hyper Mix"], "hyperdetune": ["Hyper Detune", "Hyp Det"],
    "dimensionon": ["Dimension On", "Dim On"], "dimensionsize": ["Dimension Size", "Dim Size"], "dimensionmix": ["Dimension Mix", "Dim Mix"],
    "choruson": ["Chorus On", "Cho On"],
    "chorusmix": ["Chorus Mix", "Cho Mix", "Chorus Wet", "Cho Wet"],
    "chorusdepth": ["Chorus Depth", "Cho Depth"],
    "chorusrate": ["Chorus Rate", "Cho Rate"],
    "chorusdelay": ["Chorus Delay", "Cho Delay"],
    "chorusfeedback": ["Chorus Feedback", "Cho Feedback", "Cho FB"],
    "delayon": ["Delay On", "Dly On"],
    "delaymix": ["Delay Mix", "Dly Mix", "Delay Wet", "Dly Wet"],
    "delaytime": ["Delay Time", "Dly Time"],
    "delaytimeleft": ["Delay Time Left", "Dly L", "Delay Left"],
    "delaytimeright": ["Delay Time Right", "Dly R", "Delay Right"],
    "delayfeedback": ["Delay Feedback", "Dly Feedback", "Dly FB"],
    "delaypingpong": ["Delay Ping Pong", "Delay PingPong", "Dly PingPong", "Dly Ping Pong"],
    "delaywidth": ["Delay Width", "Dly Width"],
    "reverbon": ["Reverb On", "Verb On", "Rev On"],
    "reverbmix": ["Reverb Mix", "Verb Mix", "Rev Mix", "Reverb Wet", "Verb Wet", "Rev Wet"],
    "reverbsize": ["Reverb Size", "Verb Size", "Rev Size"],
    "reverbdecay": ["Reverb Decay", "Verb Decay", "Rev Decay"],
    "reverblowcut": ["Reverb Low Cut", "Verb Low Cut", "Rev Low Cut"],
    "reverbhighcut": ["Reverb High Cut", "Verb High Cut", "Rev High Cut"],
    "compressoron": ["Compressor On", "Comp On"],
    "compressorgain": ["Compressor Gain", "Comp Gain"],
    "compressormix": ["Compressor Mix", "Comp Mix"],
    "compressormultiband": ["Compressor Multiband", "Comp MB", "Multiband"],
    "eqon": ["EQ On", "Equalizer On"],
    "eqhighshelfgain": ["EQ High Shelf Gain", "EQ High Gain", "High Shelf Gain", "High Gain"],
    "eqhighshelffreq": ["EQ High Shelf Freq", "EQ High Freq", "High Shelf Freq", "High Freq"],
    "mastervolume": ["MasterVol", "Master Vol", "Master Volume", "Output", "Output Volume", "Volume"],
    "polyphony": ["Poly", "Polyphony", "Voices"],
    "portamento": ["Porta", "Portamento", "Glide"],
    "mono": ["Mono"], "legato": ["Legato"],
}

CROSS_SYNTH_ALIAS_MAP: dict[str, list[str]] = {
    "macro1": ["Macro 1", "Macro1", "M1", "Performance Macro 1", "Perform Macro 1", "Orb", "Omni Macro 1"],
    "macro2": ["Macro 2", "Macro2", "M2", "Performance Macro 2", "Perform Macro 2", "Omni Macro 2"],
    "macro3": ["Macro 3", "Macro3", "M3", "Performance Macro 3", "Perform Macro 3", "Omni Macro 3"],
    "macro4": ["Macro 4", "Macro4", "M4", "Performance Macro 4", "Perform Macro 4", "Omni Macro 4"],
    "macro5": ["Macro 5", "Macro5", "M5", "Performance Macro 5", "Perform Macro 5"],
    "macro6": ["Macro 6", "Macro6", "M6", "Performance Macro 6", "Perform Macro 6"],
    "macro7": ["Macro 7", "Macro7", "M7", "Performance Macro 7", "Perform Macro 7"],
    "macro8": ["Macro 8", "Macro8", "M8", "Performance Macro 8", "Perform Macro 8"],
    "oscalevel": ["Osc 1 Level", "Oscillator 1 Level", "OSC1 Volume", "Osc1 Vol", "Part A Level", "Layer A Level", "Source 1 Level", "Generator 1 Level", "Oscillator A Volume"],
    "oscblevel": ["Osc 2 Level", "Oscillator 2 Level", "OSC2 Volume", "Osc2 Vol", "Part B Level", "Layer B Level", "Source 2 Level", "Generator 2 Level", "Oscillator B Volume"],
    "oscawtpos": ["Wavetable Position", "WT Position", "Wave Position", "Frame", "Osc 1 Position", "Oscillator 1 WT Pos", "Wavetable 1 Position"],
    "oscbwtpos": ["Osc 2 Position", "Oscillator 2 WT Pos", "Wavetable 2 Position", "Wave 2 Position"],
    "oscaunison": ["Unison Voices", "Voice Count", "Osc 1 Unison", "Oscillator 1 Unison", "Unison 1"],
    "oscadetune": ["Unison Detune", "Osc 1 Detune", "Oscillator 1 Detune", "Detune 1", "Spread Detune"],
    "oscbdetune": ["Osc 2 Detune", "Oscillator 2 Detune", "Detune 2"],
    "filtercutoff": ["Filter 1 Cutoff", "Filter1 Cutoff", "Filter Freq", "Filter Frequency", "Cutoff 1", "LP Cutoff", "Layer A Filter Cutoff", "Part Filter Cutoff", "VCF Cutoff"],
    "filterresonance": ["Filter 1 Resonance", "Filter1 Resonance", "Filter Q", "Cutoff Resonance", "Resonance 1", "VCF Resonance"],
    "filterdrive": ["Filter 1 Drive", "Filter Drive", "Filter Saturation", "VCF Drive"],
    "filterenvamount": ["Filter Env Amount", "Env To Filter", "Env->Filter", "Mod Env To Filter", "Filter Mod Amount", "ENV1 Filter", "ENV2 Filter", "Contour Amount"],
    "env2filtercutoff": ["Env To Cutoff", "Envelope To Cutoff", "Mod Env To Cutoff", "Filter Envelope Amount"],
    "env1attack": ["Amp Env Attack", "Amplitude Attack", "Volume Env Attack", "ENV1 Attack", "Envelope 1 Attack", "Attack 1", "A Attack"],
    "env1decay": ["Amp Env Decay", "Amplitude Decay", "Volume Env Decay", "ENV1 Decay", "Envelope 1 Decay", "Decay 1", "A Decay"],
    "env1sustain": ["Amp Env Sustain", "Amplitude Sustain", "Volume Env Sustain", "ENV1 Sustain", "Envelope 1 Sustain", "Sustain 1", "A Sustain"],
    "env1release": ["Amp Env Release", "Amplitude Release", "Volume Env Release", "ENV1 Release", "Envelope 1 Release", "Release 1", "A Release"],
    "env2attack": ["Mod Env Attack", "Filter Env Attack", "ENV2 Attack", "Envelope 2 Attack"],
    "env2decay": ["Mod Env Decay", "Filter Env Decay", "ENV2 Decay", "Envelope 2 Decay"],
    "env2sustain": ["Mod Env Sustain", "Filter Env Sustain", "ENV2 Sustain", "Envelope 2 Sustain"],
    "env2release": ["Mod Env Release", "Filter Env Release", "ENV2 Release", "Envelope 2 Release"],
    "chorusmix": ["Chorus Wet", "Chorus Mix", "Chorus Amount", "Ensemble Mix"],
    "reverbmix": ["Reverb Wet", "Reverb Mix", "Reverb Amount", "Space Amount", "Verb Wet"],
    "delaymix": ["Delay Wet", "Delay Mix", "Echo Wet", "Echo Mix"],
    "tremolomix": ["Tremolo Mix", "Tremolo Depth", "Trem Amount", "Amp Tremolo", "Amplitude Modulation"],
    "tremolorate": ["Tremolo Rate", "Trem Rate", "Amp Tremolo Rate", "Amplitude Mod Rate"],
    "lfo1amplevel": ["LFO 1 Amp", "LFO1 Amp", "LFO 1 Volume", "LFO 1 -> Amp", "LFO 1 -> Amp Level"],
    "distortiondrive": ["Distortion Drive", "Drive", "Saturation", "Tube Drive", "Overdrive"],
    "mastervolume": ["Master Volume", "Output Gain", "Output Level", "Main Volume", "Volume", "Level"],
    "portamento": ["Glide", "Portamento", "Porta Time"],
    "polyphony": ["Polyphony", "Voices", "Voice Limit"],
}

HOSTED_PARAMETER_ALIASES: dict[str, list[str]] = {
    "cutoff": ["cutoff", "filter cutoff", "flt cutoff", "filter freq", "frequency"],
    "filter cutoff": ["cutoff", "filter cutoff", "fil cutoff", "flt cutoff", "filter freq", "frequency"],
    "resonance": ["resonance", "reso", "q"],
    "filter resonance": ["resonance", "reso", "q"],
    "attack": ["attack", "env attack", "env1 attack", "amp attack"],
    "env attack": ["attack", "env attack", "env1 attack", "amp attack"],
    "decay": ["decay", "env decay", "env1 decay"],
    "sustain": ["sustain", "env sustain", "env1 sustain"],
    "release": ["release", "env release", "env1 release", "amp release"],
    "env release": ["release", "env release", "env1 release", "amp release"],
    "volume": ["volume", "level", "master", "output", "mastervol"],
    "level": ["volume", "level", "master", "output"],
    "filtercutoff": ["cutoff", "filter cutoff", "fil cutoff", "flt cutoff", "filter freq", "freq"],
    "osc a level": ["osc a level", "osc a vol", "a vol", "a volume", "osc a", "oscillator a level", "osc 1 level", "osc1 level", "a level"],
    "osc b level": ["osc b level", "osc b vol", "b vol", "b volume", "osc b", "oscillator b level", "osc 2 level", "osc2 level", "b level"],
    "osc a wt pos": ["wt pos", "wtpos", "wavetable pos", "osc a wt", "osc a wtpos", "a wtpos", "osc 1 wt"],
    "osc b wt pos": ["osc b wt", "osc b wtpos", "b wtpos", "osc 2 wt", "wavetable pos"],
    "env 1 attack": ["env 1 attack", "env1 attack", "env1 atk", "env 1 atk", "amp attack", "attack", "atk"],
    "env 1 decay": ["env 1 decay", "env1 decay", "env1 dec", "env 1 dec", "decay", "dec"],
    "env 1 sustain": ["env 1 sustain", "env1 sustain", "env1 sus", "env 1 sus", "sustain", "sus"],
    "env 1 release": ["env 1 release", "env1 release", "env1 rel", "env 1 rel", "amp release", "release", "rel"],
    "lfo 1 rate": ["lfo 1 rate", "lfo1 rate", "lfo speed", "rate"],
    "distortion drive": ["drive", "distortion drive", "dist drive", "distortion drv", "dist drv"],
    "reverb mix": ["reverb mix", "reverb wet", "verb mix", "verb wet", "rev wet"],
    "delay mix": ["delay mix", "delay wet", "echo mix", "echo wet"],
    "chorus mix": ["chorus mix", "chorus wet"],
    "filter drive": ["filter drive", "fil drive", "flt drive"],
    "osc a unison": ["osc a unison", "a unison", "unison", "uni"],
    "osc a detune": ["osc a detune", "a detune", "detune", "det"],
    "sub level": ["sub level", "sub vol", "sub volume"],
    "noise level": ["noise level", "noise vol", "noise volume"],
    "env 2 decay": ["env 2 decay", "env2 decay", "env2 dec", "env 2 dec"],
    "env 2 -> filter cutoff": ["env 2 filter cutoff", "env2 filter cutoff", "env2 fil cutoff", "filter env", "filter envelope"],
    "filter env amount": ["filter env amount", "env amt", "env amount", "mod amount"],
    "master volume": ["master volume", "mastervol", "master vol", "out volume", "output"],
}

_SERUM_TOKEN_DICTIONARY = ["osc", "osca", "oscb", "oscc", "sub", "noise", "filter", "fil", "cutoff", "res", "drive",
                           "fat", "mix", "env1", "env2", "env3", "attack", "decay", "sustain", "release", "lfo1",
                           "rate", "dist", "chorus", "delay", "reverb", "verb", "eq", "high", "gain", "master",
                           "volume", "poly", "porta", "glide", "macro", "wavetable", "unison", "detune", "amp", "mod",
                           "filter1"]


def _parse_int(s: str) -> Optional[int]:
    return int(s) if re.fullmatch(r"[-+]?\d+", s) else None


def serum_alias_candidates(raw: str) -> list[str]:
    canonical = T.normalize_parameter_name(raw)
    compact = _compact_search_text(canonical)
    aliases = list(SERUM_ALIAS_MAP.get(compact, []))
    if compact.startswith("macro"):
        number = _parse_int(compact[len("macro"):])
        if number is not None:
            aliases += [f"Macro {number}", f"Macro{number}", f"Perf Macro {number}", f"Perform Macro {number}"]
    aliases.append(canonical)
    aliases.append(raw)
    return aliases


def cross_synth_alias_candidates(raw: str) -> list[str]:
    canonical = T.normalize_parameter_name(raw)
    compact = _compact_search_text(canonical)
    aliases = list(CROSS_SYNTH_ALIAS_MAP.get(compact, []))
    if compact.startswith("macro"):
        number = _parse_int(compact[len("macro"):])
        if number is not None:
            aliases += [f"Macro {number}", f"Macro{number}", f"M{number}", f"Performance Macro {number}",
                        f"Perform Macro {number}"]
    aliases.append(canonical)
    aliases.append(raw)
    return aliases


def _serum_tokens(compact: str) -> list[str]:
    return [w for w in _SERUM_TOKEN_DICTIONARY if w in compact]


def macro_number(raw: str) -> Optional[int]:
    compact = _alnum_lower(raw)
    for prefix in ("macro", "mac", "performancemacro", "performmacro"):
        if compact.startswith(prefix):
            n = _parse_int(compact[len(prefix):])
            if n is not None and n > 0:
                return n
    return None


def scaled_value(raw: float, lo: float, hi: float) -> float:
    """AUHosting ``scaledValue``: 0…1 inputs are denormalised onto wide ranges, then clamped."""
    rng = hi - lo
    if 0 <= raw <= 1 and rng > 1.0001 and not (lo == 0 and hi == 1):
        value = lo + raw * rng
    else:
        value = raw
    return min(max(value, lo), hi)


class HostedPluginTarget(InstrumentTarget):
    """Drives a live hosted plug-in's parameters (port of ``HostedAUInstrument.apply``)."""

    def __init__(self, name: str, surface: Optional[HostedParamSurface]) -> None:
        self.display_name = name
        self.surface = surface

    def _params(self) -> list[_HP]:
        if self.surface is None:
            return []
        out = []
        for pid, name, lo, hi in self.surface.parameters():
            pid = str(pid)
            ident = "" if pid.strip().isdigit() else pid
            out.append(_HP(pid, ident, name or "", float(lo), float(hi)))
        return out

    @property
    def parameters(self) -> list[PluginParam]:
        return [PluginParam(p.address, p.display_name, p.min, p.max) for p in self._params()]

    @staticmethod
    def normalized_parameter_plan(design: SoundDesign) -> list[tuple[str, float]]:
        plan: list[tuple[str, float]] = list(design.params.items())
        a = design.analog
        if a is not None:
            cutoff_n = min(max(math.log2(max(a.cutoff, 20) / 20.0) / math.log2(20000.0 / 20.0), 0.0), 1.0)
            plan += [
                ("Cutoff", cutoff_n), ("Filter Cutoff", cutoff_n),
                ("Resonance", float(a.resonance)), ("Filter Resonance", float(a.resonance)),
                ("Attack", float(a.attack)), ("Env Attack", float(a.attack)),
                ("Decay", float(a.decay)), ("Sustain", float(a.sustain)),
                ("Release", float(a.release)), ("Env Release", float(a.release)),
                ("Volume", float(a.gain)), ("Level", float(a.gain)),
            ]
        return plan

    @staticmethod
    def _find_macro(number: int, params: list[_HP]) -> Optional[_HP]:
        if not 1 <= number <= 32:
            return None
        w = str(number)
        cands = [p for p in params if "macro" in _compact_parameter_text(p) or "perform" in _compact_parameter_text(p)]
        for p in cands:
            hay = _compact_parameter_text(p)
            if hay in (f"macro{w}", f"macro0{w}", f"performmacro{w}"):
                return p
        for p in cands:
            hay = _compact_parameter_text(p)
            if f"macro{w}" in hay or f"macro0{w}" in hay or f"performmacro{w}" in hay or f"mac{w}" in hay:
                return p
        return None

    @staticmethod
    def _best_fuzzy(raw: str, params: list[_HP]) -> Optional[_HP]:
        normalized = _compact_search_text(T.normalize_parameter_name(raw))
        if len(normalized) < 4:
            return None
        best: Optional[tuple[_HP, int]] = None
        tokens = _serum_tokens(normalized)
        for p in params:
            hay = _compact_parameter_text(p)
            score = 0
            if hay == normalized:
                score += 100
            if normalized in hay or hay in normalized:
                score += 70
            for tok in tokens:
                if tok in hay:
                    score += max(4, len(tok))
            if score > (best[1] if best else 0):
                best = (p, score)
        if best is None or best[1] < 14:
            return None
        return best[0]

    @classmethod
    def find_parameter(cls, key: str, params: list[_HP]) -> Optional[_HP]:
        """AUHosting ``findParameter(named:in:)`` — id, macro, exact, compact, alias tables, fuzzy score."""
        for p in params:
            if p.address == key:
                return p
        m = macro_number(key)
        if m is not None:
            hit = cls._find_macro(m, params)
            if hit is not None:
                return hit
        normalized_key = T.normalize_parameter_name(key)
        for candidate in (key, normalized_key):
            m = macro_number(candidate)
            if m is not None:
                hit = cls._find_macro(m, params)
                if hit is not None:
                    return hit
            needle = candidate.lower().strip()
            for p in params:
                if p.display_name.lower() == needle or p.identifier.lower() == needle:
                    return p
            simplified = _strip_seps(needle)
            for p in params:
                dn = _strip_seps(p.display_name.lower())
                pid = _strip_seps(p.identifier.lower())
                if simplified in dn or (p.identifier and simplified in pid):
                    return p
            aliases = HOSTED_PARAMETER_ALIASES.get(needle) or HOSTED_PARAMETER_ALIASES.get(simplified) or []
            for alias in aliases:
                a = alias.lower().replace(" ", "")
                for p in params:
                    dn = p.display_name.lower().replace(" ", "")
                    pid = p.identifier.lower().replace(" ", "")
                    if a in dn or (p.identifier and a in pid):
                        return p
        for table in (serum_alias_candidates, cross_synth_alias_candidates):
            for alias in table(key) + table(normalized_key):
                ca = _compact_search_text(alias)
                if not ca:
                    continue
                for p in params:
                    hay = _compact_parameter_text(p)
                    if hay and (hay == ca or ca in hay or hay in ca):
                        return p
        scored = cls._best_fuzzy(key, params)
        if scored is not None:
            return scored
        if normalized_key != key:
            return cls._best_fuzzy(normalized_key, params)
        return None

    def apply(self, design: SoundDesign) -> str:
        if self.surface is None:
            raise InstrumentTargetError.not_hosted()
        params = self._params()
        applied: list[str] = []
        scheduled = 0
        missed: list[str] = []
        for raw_key, raw_value in self.normalized_parameter_plan(design):
            p = self.find_parameter(raw_key, params)
            if p is None:
                missed.append(raw_key)
                continue
            self.surface.set_value(p.address, scaled_value(float(raw_value), p.min, p.max))
            scheduled += 1
            applied.append(p.display_name or p.identifier or p.address)
        if scheduled == 0:
            exposed = ", ".join(f"{p.address}:{p.display_name or p.identifier}" for p in params[:24])
            raise InstrumentTargetError.unsupported(
                f"Hosted {self.display_name}, but no plug-in parameter events were delivered for "
                f"‘{design.preset_name}’. Refusing to report false success. Unmatched requested knobs: "
                f"{', '.join(missed[:12])}. Exposed plug-in params: {exposed or 'none'}")
        unique = sorted(set(applied))
        missed_note = f" Skipped unmatched knobs: {', '.join(missed[:8])}." if missed else ""
        return (f"Applied ‘{design.preset_name}’ to the live {self.display_name} plug-in by scheduling {scheduled} "
                f"host automation event(s): {', '.join(unique[:10])}{'…' if len(unique) > 10 else ''}.{missed_note}")


# ---------------------------------------------------------------------------
# Known synths + sonic-signature replication prompt
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KnownSynth:
    name: str
    preset_folder_hint: Optional[str]
    writable_presets: bool


KNOWN_SYNTHS: list[KnownSynth] = [
    KnownSynth("Built-in Analog", None, True),
    KnownSynth("Vital", "~/Music/Vital", True),
    KnownSynth("Serum", "~/Music/Xfer/Serum Presets", False),
    KnownSynth("Serum 2", "~/Music/Xfer/Serum 2 Presets", False),
    KnownSynth("Massive", None, False),
    KnownSynth("Massive X", None, False),
    KnownSynth("Omnisphere", None, False),
]


def replicate_sonic_signature_prompt(clip_name: str, target_display_name: str,
                                     detected_tempo: Optional[float], length_beats: float) -> str:
    """Prompt from App.swift ``replicateSonicSignature(from:targetPluginName:)``."""
    tempo_hint = f"Detected tempo: {int(detected_tempo)} BPM." if detected_tempo is not None else "Tempo unknown."
    return (
        f"Replicate the sonic signature of the reference audio clip “{clip_name}” on {target_display_name}.\n"
        f"{tempo_hint} Clip length: {length_beats:.2f} beats.\n\n"
        "Recreate the perceived timbre, envelope, brightness, harmonic density, stereo character, transient shape,\n"
        "movement, and FX character as closely as the available target allows. Set every parameter you can actually\n"
        "access through the host. For any important knob, mode, wavetable, routing switch, matrix assignment, FX\n"
        "setting, or modulation connection that the host cannot access or map reliably, DO NOT pretend it was changed.\n"
        "Put explicit manual instructions in the notes: exact control name/path, direction or approximate value/range,\n"
        "and the listening goal. Keep those instructions concise and ordered so the user can finish the patch by hand."
    )


def replicate_sonic_signature(clip: Any, target: InstrumentTarget, backend: LLMBackend) -> tuple[SoundDesign, str]:
    """BLOCKING: design + apply for a reference AudioClip. Returns ``(design, summary)``; raises target errors."""
    name = getattr(clip, "display_name", None) or getattr(clip, "name", "clip")
    prompt = replicate_sonic_signature_prompt(name, target.display_name, getattr(clip, "detected_tempo", None),
                                              float(getattr(clip, "length_beats", 0.0) or 0.0))
    design = SoundAgent(backend).design(prompt, target)
    summary = target.apply(design)
    return design, summary
