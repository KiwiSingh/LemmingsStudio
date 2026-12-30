"""VST3 / CLAP discovery for Windows.

Ports ``PluginScanner`` / ``KnownPlugins`` (Plugins/Plugins.swift) and the root
list + manufacturer rule of legacy-csharp ``Vst3PluginService.cs``.

* Roots: %ProgramFiles%\\Common Files\\VST3, %ProgramFiles(x86)%\\Common Files\\VST3,
  %APPDATA%\\VST3, %LOCALAPPDATA%\\Programs\\Common\\VST3, env ``LEMMINGS_VST3_PATHS``
  (os.pathsep separated) and the Settings key ``pluginScanFoldersText`` (one folder
  per line, ``;`` also accepted). CLAP roots: ...\\Common Files\\CLAP,
  %LOCALAPPDATA%\\Programs\\Common\\CLAP, env ``CLAP_PATH``.
* ``*.vst3`` files and bundle directories are both plug-ins; the walker never
  descends into a ``.vst3``/``.clap`` bundle (the C# scanner did, producing
  duplicates from ``Contents\\x86_64-win\\X.vst3``).
* Deduped case-insensitively by absolute path. ids are ``"VST3.file.<abs path>"``
  (``"CLAP.file.<abs path>"`` for CLAP, which is listed but not hostable).
* Optional deep probe via pedalboard runs in a SUBPROCESS with a timeout so a
  crashing plug-in cannot take the app down::

      python -m lemmingsstudio.plugins.scanner --probe "C:\\...\\X.vst3"
      LemmingsStudio.exe --lemmings-probe-plugin "C:\\...\\X.vst3"   (frozen)

  Frozen builds must call :func:`maybe_run_probe_from_argv` at the very top of
  their entry point (before Qt is created).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from ..core.model import DiscoveredPlugin, PluginFormat, PluginRole

log = logging.getLogger(__name__)

PROBE_FLAG = "--lemmings-probe-plugin"
CACHE_KEY = "pluginCache"
FOLDERS_KEY = "pluginScanFoldersText"
PROBE_CACHE_KEY = "pluginProbeCache"  # Windows-only: {lower(path): probe result + mtime}
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

KNOWN_SYNTHS = ["Built-in Analog", "Vital", "Serum", "Serum 2", "Massive", "Massive X", "Omnisphere"]

INSTRUMENT_HINTS = ["synth", "serum", "vital", "massive", "omnisphere", "kontakt", "instrument", "piano", "keys",
                    "organ", "bass", "drum", "sampler", "rompler", "fm", "wavetable", "uhe", "diva", "pigments",
                    "spire", "sylenth"]
EFFECT_HINTS = ["eq", "compress", "limiter", "reverb", "delay", "echo", "chorus", "flanger", "phaser", "distortion",
                "saturat", "filter", "gate", "de-esser", "clipper", "shaper", "pan", "widen", "meter", "analyzer",
                "tuner", "kickstart", "sidechain"]


def classify_plugin_role(name: str, path: str | None = None) -> PluginRole:
    """Keyword classifier from ``PluginScanner.classifyPluginRole`` (instrument hints win)."""
    lower = " ".join([name, path or ""]).lower()
    if any(h in lower for h in INSTRUMENT_HINTS):
        return PluginRole.instrument
    if any(h in lower for h in EFFECT_HINTS):
        return PluginRole.effect
    return PluginRole.unknown


def is_known_synth(name: str) -> bool:
    lower = name.lower()
    return any(k.lower() in lower for k in KNOWN_SYNTHS)


def guess_manufacturer(path: str, root: str) -> str:
    """C# ``GuessManufacturer``: first path component under the root unless it is the plug-in itself."""
    try:
        rel = os.path.relpath(path, root)
        first = rel.replace("\\", "/").split("/")[0]
        if first and first not in (".", "..") and not first.lower().endswith((".vst3", ".clap")):
            return first
    except ValueError:  # different drive on Windows
        pass
    return "VST3"


def _env_dir(var: str, *parts: str) -> str | None:
    base = os.environ.get(var)
    return os.path.join(base, *parts) if base else None


def parse_folder_text(text: str | None) -> list[str]:
    out: list[str] = []
    for line in (text or "").replace(";", "\n").splitlines():
        s = line.strip().strip('"')
        if s and not s.startswith("#"):
            out.append(os.path.expandvars(os.path.expanduser(s)))
    return out


def vst3_roots(extra: Iterable[str] = ()) -> list[str]:
    roots = [
        _env_dir("ProgramFiles", "Common Files", "VST3"),
        _env_dir("ProgramFiles(x86)", "Common Files", "VST3"),
        _env_dir("APPDATA", "VST3"),
        _env_dir("LOCALAPPDATA", "Programs", "Common", "VST3"),
    ]
    env = os.environ.get("LEMMINGS_VST3_PATHS")
    if env:
        roots += [p.strip() for p in env.split(os.pathsep) if p.strip()]
    roots += list(extra)
    return _dedupe_paths(r for r in roots if r)


def clap_roots(extra: Iterable[str] = ()) -> list[str]:
    roots = [
        _env_dir("ProgramFiles", "Common Files", "CLAP"),
        _env_dir("ProgramFiles(x86)", "Common Files", "CLAP"),
        _env_dir("LOCALAPPDATA", "Programs", "Common", "CLAP"),
    ]
    env = os.environ.get("CLAP_PATH")
    if env:
        roots += [p.strip() for p in env.split(os.pathsep) if p.strip()]
    roots += list(extra)
    return _dedupe_paths(r for r in roots if r)


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path)).lower()


def _dedupe_paths(paths: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for p in paths:
        k = _key(p)
        if k not in seen:
            seen.add(k)
            out.append(os.path.abspath(p))
    return out


def _walk_bundles(root: str, exts: tuple[str, ...]) -> Iterable[str]:
    """Yield plug-in files/bundle dirs with one of ``exts`` below ``root`` (no descent into bundles)."""
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            name = e.name
            if name.startswith("."):
                continue
            low = name.lower()
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if low.endswith(exts):
                yield e.path
            elif is_dir:
                stack.append(e.path)


@dataclass
class ProbeResult:
    ok: bool
    names: list[str]
    name: str = ""
    manufacturer: str = ""
    is_instrument: bool = False
    is_effect: bool = False
    category: str = ""
    error: str = ""

    @property
    def role(self) -> PluginRole:
        if self.is_instrument:
            return PluginRole.instrument
        if self.is_effect:
            return PluginRole.effect
        return PluginRole.unknown


def sort_plugins(plugins: list[DiscoveredPlugin]) -> list[DiscoveredPlugin]:
    """macOS order: role raw value, then format raw value, then case-insensitive name."""
    return sorted(plugins, key=lambda p: (p.role.value, p.format.value, p.name.casefold()))


def plugin_to_json(p: DiscoveredPlugin, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    d = {"id": p.id, "name": p.name, "manufacturer": p.manufacturer, "isKnownSynth": p.is_known_synth,
         "format": p.format.value, "role": p.role.value, "path": p.path}
    if extra:
        d.update(extra)
    return d


def plugin_from_json(d: dict[str, Any]) -> DiscoveredPlugin | None:
    try:
        return DiscoveredPlugin(id=str(d["id"]), name=str(d["name"]), manufacturer=str(d.get("manufacturer", "")),
                                is_known_synth=bool(d.get("isKnownSynth", False)),
                                format=PluginFormat.from_raw(str(d.get("format", "VST3"))),
                                role=PluginRole.from_raw(str(d.get("role", "Unknown"))), path=d.get("path"))
    except (KeyError, TypeError):
        return None


def scan_plugins(extra_folders: Iterable[str] = (), *, include_clap: bool = True, probe: bool = False,
                 probe_timeout: float = 20.0, probe_cache: dict[str, dict] | None = None,
                 progress: Callable[[str], None] | None = None,
                 roots_override: list[str] | None = None) -> list[DiscoveredPlugin]:
    """Blocking scan (call from a worker thread). Returns sorted, deduped plug-ins.

    ``probe=True`` runs :func:`probe_plugin` per VST3 in a subprocess, reusing
    ``probe_cache`` entries (keyed by lower-cased path, validated by mtime).
    """
    extra = list(extra_folders)
    vroots = roots_override if roots_override is not None else vst3_roots(extra)
    croots = (roots_override if roots_override is not None else clap_roots(extra)) if include_clap else []
    found: dict[str, DiscoveredPlugin] = {}
    probe_cache = probe_cache if probe_cache is not None else {}

    def add(path: str, root: str, fmt: PluginFormat) -> None:
        k = _key(path)
        if k in found:
            return
        abs_path = os.path.abspath(path)
        stem = Path(abs_path).stem or Path(abs_path).name
        manufacturer = guess_manufacturer(abs_path, root)
        if fmt is PluginFormat.clap and manufacturer == "VST3":
            manufacturer = "CLAP"
        role = classify_plugin_role(stem, abs_path)
        name = stem
        if probe and fmt is PluginFormat.vst3:
            res = _cached_probe(abs_path, probe_cache, probe_timeout)
            if res and res.get("ok"):
                pr = ProbeResult(**{k2: res[k2] for k2 in ProbeResult.__dataclass_fields__ if k2 in res})
                if pr.role is not PluginRole.unknown:
                    role = pr.role
                if pr.manufacturer:
                    manufacturer = pr.manufacturer
                if pr.name:
                    name = pr.name
        found[k] = DiscoveredPlugin(id=f"{fmt.value}.file.{abs_path}", name=name, manufacturer=manufacturer,
                                    is_known_synth=is_known_synth(name), format=fmt, role=role, path=abs_path)
        if progress:
            progress(f"Found {name}")

    for root in vroots:
        if os.path.isdir(root):
            for p in _walk_bundles(root, (".vst3",)):
                add(p, root, PluginFormat.vst3)
    for root in croots:
        if os.path.isdir(root):
            for p in _walk_bundles(root, (".clap",)):
                add(p, root, PluginFormat.clap)
    return sort_plugins(list(found.values()))


def _mtime(path: str) -> float:
    try:
        return round(os.stat(path).st_mtime, 0)
    except OSError:
        return 0.0


def _cached_probe(path: str, cache: dict[str, dict], timeout: float) -> dict | None:
    k = _key(path)
    mt = _mtime(path)
    hit = cache.get(k)
    if hit and hit.get("mtime") == mt:
        return hit
    res = probe_plugin(path, timeout=timeout)
    d = res.__dict__.copy()
    d["mtime"] = mt
    cache[k] = d
    return d


# -- settings cache ----------------------------------------------------------------

def load_cached(settings: Any) -> list[DiscoveredPlugin]:
    raw = settings.get(CACHE_KEY) or []
    out = [p for p in (plugin_from_json(d) for d in raw if isinstance(d, dict)) if p]
    return sort_plugins(out)


def save_cache(settings: Any, plugins: list[DiscoveredPlugin]) -> None:
    settings.set(CACHE_KEY, [plugin_to_json(p) for p in plugins])


def scan_and_cache(settings: Any, *, probe: bool = False, **kw: Any) -> list[DiscoveredPlugin]:
    """Scan roots + ``pluginScanFoldersText`` and store the result in ``pluginCache``."""
    extra = parse_folder_text(settings.get(FOLDERS_KEY))
    probe_cache = settings.get(PROBE_CACHE_KEY) or {} if probe else None
    plugins = scan_plugins(extra, probe=probe, probe_cache=probe_cache, **kw)
    if probe:
        settings.set(PROBE_CACHE_KEY, probe_cache, persist=False)
    save_cache(settings, plugins)
    return plugins


def hostable(p: DiscoveredPlugin) -> bool:
    """Only VST3 can be hosted in-process (via pedalboard). CLAP/VST2 are list-only."""
    return p.format is PluginFormat.vst3 and bool(p.path)


# -- subprocess probe -----------------------------------------------------------------

def probe_command(path: str) -> list[str]:
    """Command line for the isolated probe; frozen-app aware."""
    if getattr(sys, "frozen", False):
        return [sys.executable, PROBE_FLAG, path]
    return [sys.executable, "-m", "lemmingsstudio.plugins.scanner", "--probe", path]


def probe_plugin(path: str, timeout: float = 20.0) -> ProbeResult:
    """Load ``path`` with pedalboard in a child process and report its metadata."""
    env = dict(os.environ)
    pkg_root = str(Path(__file__).resolve().parents[2])
    if not getattr(sys, "frozen", False):
        env["PYTHONPATH"] = pkg_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        cp = subprocess.run(probe_command(path), capture_output=True, text=True, timeout=timeout, env=env,
                            creationflags=_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return ProbeResult(False, [], error=f"probe timed out after {timeout:.0f}s")
    except OSError as exc:
        return ProbeResult(False, [], error=str(exc))
    for line in reversed(cp.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                d = json.loads(line)
                return ProbeResult(**{k: d[k] for k in ProbeResult.__dataclass_fields__ if k in d})
            except (ValueError, TypeError):
                break
    err = (cp.stderr or "").strip().splitlines()
    return ProbeResult(False, [], error=f"probe exited {cp.returncode}: {err[-1] if err else 'no output'}")


def _probe_in_process(path: str) -> dict[str, Any]:
    """Runs INSIDE the child process. Never call from the app process."""
    try:
        import pedalboard  # type: ignore
    except Exception as exc:  # pragma: no cover - depends on install
        return {"ok": False, "names": [], "error": f"pedalboard unavailable: {exc}"}
    try:
        names = list(pedalboard.VST3Plugin.get_plugin_names_for_file(path))
    except Exception as exc:
        return {"ok": False, "names": [], "error": str(exc)}
    try:
        plug = pedalboard.VST3Plugin(path, plugin_name=names[0] if len(names) > 1 else None)
        return {"ok": True, "names": names, "name": str(getattr(plug, "name", "") or (names[0] if names else "")),
                "manufacturer": str(getattr(plug, "manufacturer_name", "") or ""),
                "is_instrument": bool(getattr(plug, "is_instrument", False)),
                "is_effect": bool(getattr(plug, "is_effect", False)),
                "category": str(getattr(plug, "category", "") or "")}
    except Exception as exc:
        return {"ok": False, "names": names, "error": str(exc)}


def maybe_run_probe_from_argv(argv: list[str] | None = None, flags: tuple[str, ...] = (PROBE_FLAG,)) -> None:
    """If ``argv`` contains the probe flag, run the probe, print JSON, and exit.

    Call first thing in the frozen app's ``main`` (before any Qt/audio init).
    """
    argv = sys.argv if argv is None else argv
    for flag in flags:
        if flag in argv:
            i = argv.index(flag)
            path = argv[i + 1] if i + 1 < len(argv) else ""
            print(json.dumps(_probe_in_process(path)), flush=True)
            sys.stdout.flush()
            os._exit(0)  # skip plug-in destructors that may crash on teardown


if __name__ == "__main__":  # pragma: no cover - CLI
    if "--probe" in sys.argv or PROBE_FLAG in sys.argv:
        maybe_run_probe_from_argv(flags=(PROBE_FLAG, "--probe"))
    else:
        for p in scan_plugins([a for a in sys.argv[1:] if a != "--deep"], probe="--deep" in sys.argv):
            print(f"{p.role.value:10} {p.format.value:5} {p.manufacturer:20} {p.name}  [{p.path}]")
