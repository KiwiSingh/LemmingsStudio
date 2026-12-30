"""Carla plug-in bridge support: OSC parameter control + Windows host discovery.

Port of ``Sources/LemmingsStudio/Integration/CarlaBridgeSupport.swift``.

What is ported faithfully:

* OSC ``/set_parameter_value`` encoding (padded OSC strings, ``,iif`` type tags,
  big-endian int32/float32) sent over UDP to ``127.0.0.1``.
* Agent parameter key -> Carla index mapping (``macro_N`` -> N-1 clamped to
  0..63, ``param_N``/``pN``/bare numbers clamped to 0..2047).
* The 8 macro + 64 param "agentic" parameter list, the handoff JSON written to
  ``PluginHosts/AgentHandoffs/<name>-latest.json`` and all user-facing messages.
* ``carla-single`` argv shape ``native <type> <path> <label>`` and the bridge
  environment variables (existing environment values win, as in Swift's
  ``merging { current, _ in current }``).

Intentional differences:

* Port hashing: Swift used ``String.hashValue`` (randomly seeded per process)
  and persisted the result in ``UserDefaults`` to make it stable. Python uses
  ``zlib.crc32("<name>|<path>")`` which is deterministic across runs/machines;
  a persisted override store is still honoured if supplied. Ports therefore
  differ from the macOS build (range 19000..30999 is the same).
* Discovery is Windows-oriented: ``LEMMINGS_VST3_HOST`` override (from the
  legacy C# port), ``CARLA_SINGLE_BIN`` (mentioned by the Swift error text),
  ``%ProgramFiles%``, ``%ProgramFiles(x86)%``, ``%LOCALAPPDATA%`` and the
  cached ``PluginHosts`` folder. The macOS-only paths (``Carla.app`` bundles,
  Homebrew Cellar/Caskroom, ``brew install carla`` in Terminal, bash launcher
  wrappers, NSWorkspace focus juggling, Info.plist wrapper detection) have no
  Windows equivalent and are omitted; the "Homebrew" status lines are replaced
  with Windows install hints.
* The ``PATH=/opt/homebrew/bin:...`` override is dropped; processes are
  started with ``CREATE_NO_WINDOW`` on Windows and stdout/stderr go straight
  to the bridge log file instead of pipes.
"""
from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
import zlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, MutableMapping, Optional, Sequence

from lemmingsstudio.core import paths

__all__ = [
    "OSC_HOST",
    "PORT_BASE",
    "PORT_SPAN",
    "AgenticParam",
    "CarlaHost",
    "support_root",
    "osc_string",
    "osc_int32",
    "osc_float32",
    "osc_message",
    "set_parameter_value_message",
    "send_osc_parameter_value",
    "parameter_index",
    "agentic_parameters",
    "agent_key",
    "agent_bridge_port",
    "write_agent_handoff",
    "apply_agentic_parameters",
    "safe_bridge_label",
    "carla_bridge_log_path",
    "carla_single_type",
    "carla_candidates",
    "carla_single_candidates",
    "located_custom_host",
    "located_carla",
    "located_carla_single",
    "locate_host",
    "status_line",
    "bridge_environment",
    "build_launch_command",
    "launch_bridge",
]

OSC_HOST = "127.0.0.1"
PORT_BASE = 19000
PORT_SPAN = 12000
_PORT_STORE_PREFIX = "CarlaAgentBridgePort."
_HANDOFF_NOTE = (
    "LemmingsStudio sends numeric Carla parameters over OSC using /set_parameter_value. "
    "Use macro_1..macro_8 or param_0..param_63 for agent-safe VST/VST3 control."
)
CREATE_NO_WINDOW = 0x08000000


def support_root() -> Path:
    """Swift ``supportRoot`` -> ``<APP_ROOT>/PluginHosts`` on Windows."""
    return paths.APP_ROOT / "PluginHosts"


# MARK: - OSC encoding


def osc_string(s: str) -> bytes:
    """UTF-8 + NUL terminator, zero-padded to a multiple of 4 bytes."""
    data = s.encode("utf-8") + b"\x00"
    return data + b"\x00" * (-len(data) % 4)


def osc_int32(v: int) -> bytes:
    return struct.pack(">i", v)


def osc_float32(v: float) -> bytes:
    return struct.pack(">f", v)


def osc_message(address: str, ints: Sequence[int] = (), floats: Sequence[float] = ()) -> bytes:
    """Swift ``oscMessage``: all int args first, then all float args."""
    out = osc_string(address) + osc_string("," + "i" * len(ints) + "f" * len(floats))
    out += b"".join(osc_int32(i) for i in ints)
    out += b"".join(osc_float32(f) for f in floats)
    return out


def set_parameter_value_message(plugin_index: int, parameter_index: int, value: float) -> bytes:
    """``/set_parameter_value ,iif <plugin> <param> <value>``."""
    return osc_message("/set_parameter_value", [plugin_index, parameter_index], [value])


def send_osc_parameter_value(port: int, plugin_index: int, parameter_index: int, value: float, host: str = OSC_HOST) -> bool:
    """Fire-and-forget UDP send (Swift ``sendOSCParameterValue``). Never raises."""
    import socket

    port = max(1, min(65535, int(port)))
    payload = set_parameter_value_message(plugin_index, parameter_index, value)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(payload, (host, port))
        return True
    except OSError:
        return False


# MARK: - Parameter mapping

_INT_RE = re.compile(r"[+-]?[0-9]+")


def _swift_int(s: str) -> Optional[int]:
    """Swift ``Int(String)``: optional sign + ASCII digits, nothing else."""
    return int(s) if _INT_RE.fullmatch(s) else None


def _whole_number(s: str, prefixes: Iterable[str]) -> Optional[int]:
    for prefix in prefixes:
        if s.startswith(prefix):
            value = _swift_int(s[len(prefix):].strip())
            if value is not None:
                return value
    return None


def parameter_index(key: str) -> Optional[int]:
    """Swift ``parameterIndex(from:)``: agent key -> Carla parameter index."""
    lowered = key.lower().strip()
    macro = _whole_number(lowered, ["macro_", "macro ", "m"])
    if macro is not None:
        return max(0, min(63, macro - 1))
    index = _whole_number(lowered, ["param_", "parameter_", "parameter ", "index_", "index ", "p"])
    if index is not None:
        return max(0, min(2047, index))
    direct = _swift_int(lowered)
    if direct is not None:
        return max(0, min(2047, direct))
    return None


@dataclass(frozen=True)
class AgenticParam:
    """Subset of Swift ``PluginParam`` used for agent-controllable Carla params."""

    id: str
    name: str
    min: float = 0.0
    max: float = 1.0


def agentic_parameters(plugin_name: Optional[str] = None) -> list[AgenticParam]:
    """Swift ``agenticParameters(for:)``: macro_1..8 then param_0..63."""
    params = [AgenticParam(f"macro_{i}", f"Macro {i}") for i in range(1, 9)]
    params += [AgenticParam(f"param_{i}", f"Carla Param {i}") for i in range(64)]
    return params


# MARK: - Ports


def agent_key(plugin_name: Optional[str], plugin_path: Optional[str]) -> str:
    """Swift ``agentKey``: percent-encode everything except alphanumerics."""
    raw = f"{plugin_name if plugin_name is not None else 'plugin'}|{plugin_path if plugin_path is not None else 'no-path'}"
    out = []
    for ch in raw:
        if ch.isalnum():
            out.append(ch)
        else:
            out.extend(f"%{b:02X}" for b in ch.encode("utf-8"))
    return "".join(out)


def agent_bridge_port(
    plugin_name: Optional[str],
    plugin_path: Optional[str],
    store: Optional[MutableMapping[str, Any]] = None,
) -> int:
    """Stable per-plug-in OSC UDP port in ``19000..30999``.

    Uses ``zlib.crc32`` (deterministic) instead of Swift's seeded ``hashValue``.
    If ``store`` (e.g. the settings dict) is given, a previously persisted port
    in ``19000..39000`` under ``CarlaAgentBridgePort.<key>`` wins, and a newly
    computed port is written back, matching Swift's UserDefaults behaviour.
    """
    store_key = _PORT_STORE_PREFIX + agent_key(plugin_name, plugin_path)
    if store is not None:
        try:
            existing = int(store.get(store_key, 0) or 0)
        except (TypeError, ValueError):
            existing = 0
        if 19000 <= existing <= 39000:
            return existing
    seed_src = f"{plugin_name if plugin_name is not None else 'plugin'}|{plugin_path if plugin_path is not None else 'path'}"
    port = PORT_BASE + (zlib.crc32(seed_src.encode("utf-8")) % PORT_SPAN)
    if store is not None:
        store[store_key] = port
    return port


# MARK: - Handoff / apply


def _format_raw(fmt: Any) -> str:
    if fmt is None:
        return ""
    return str(getattr(fmt, "value", fmt))


def write_agent_handoff(
    plugin_name: Optional[str],
    plugin_path: Optional[str],
    fmt: Any,
    port: int,
    params: Mapping[str, float],
    skipped: Sequence[str],
    root: Optional[Path] = None,
) -> Optional[Path]:
    """Swift ``writeAgentHandoff``: pretty, key-sorted JSON. Returns path or None."""
    directory = (root or support_root()) / "AgentHandoffs"
    safe = (plugin_name or "CarlaPlugin").replace("/", "-").replace("\\", "-")
    path = directory / f"{safe}-latest.json"
    obj = {
        "pluginName": plugin_name or "",
        "pluginPath": plugin_path or "",
        "format": _format_raw(fmt),
        "oscUDPPort": port,
        "carlaPluginIndex": 0,
        "params": dict(params),
        "skippedUnnamedControls": list(skipped),
        "note": _HANDOFF_NOTE,
    }
    try:
        directory.mkdir(parents=True, exist_ok=True)
        # Apple's .prettyPrinted uses 2-space indents and " : " separators.
        path.write_text(json.dumps(obj, indent=2, sort_keys=True, separators=(",", " : "), ensure_ascii=False), encoding="utf-8")
    except (OSError, TypeError, ValueError):
        return None
    return path


def apply_agentic_parameters(
    plugin_name: Optional[str],
    plugin_path: Optional[str],
    fmt: Any,
    params: Mapping[str, float],
    *,
    store: Optional[MutableMapping[str, Any]] = None,
    handoff_root: Optional[Path] = None,
    sender: Callable[[int, int, int, float], Any] = send_osc_parameter_value,
) -> str:
    """Swift ``applyAgenticParameters``: send OSC updates, write handoff, return message."""
    port = agent_bridge_port(plugin_name, plugin_path, store)
    sent = 0
    skipped: list[str] = []
    for key in sorted(params):
        index = parameter_index(key)
        if index is None:
            skipped.append(key)
            continue
        value = max(0.0, min(1.0, float(params[key])))
        sender(port, 0, index, value)
        sent += 1
    path = write_agent_handoff(plugin_name, plugin_path, fmt, port, params, skipped, handoff_root)
    message = f"Sent {sent} Carla OSC parameter update(s) to {plugin_name or 'bridged plug-in'} on UDP port {port}."
    if skipped:
        message += f" Skipped unnamed controls: {', '.join(skipped[:6])}{'…' if len(skipped) > 6 else ''}."
    if path is not None:
        message += f" Handoff: {path}"
    return message


# MARK: - Labels / logs


def safe_bridge_label(plugin_name: Optional[str], plugin_path: Optional[str]) -> str:
    """Swift ``safeBridgeLabel``: alphanumerics and `` -_().`` kept, others -> ``_``."""
    base = (plugin_name or "").strip()
    if not base:
        if plugin_path is not None:
            base = Path(plugin_path.replace("\\", "/").rstrip("/")).stem
        else:
            base = "Lemmings Plugin"
    cleaned = "".join(c if (c.isalnum() or c in " -_().") else "_" for c in base)
    return cleaned or "Lemmings Plugin"


def carla_bridge_log_path(plugin_name: Optional[str], plugin_path: Optional[str], root: Optional[Path] = None) -> Path:
    label = safe_bridge_label(plugin_name, plugin_path).replace(" ", "_")
    return (root or support_root()) / "Logs" / f"CarlaBridge-{label}.log"


def carla_single_type(fmt: Any) -> str:
    """Swift ``carlaSingleType(for:)``; CLAP added (Carla >= 2.6 accepts ``clap``)."""
    raw = _format_raw(fmt).strip().lower()
    if raw in ("vst3",):
        return "vst3"
    if raw in ("vst", "vst2"):
        return "vst"
    if raw in ("au", "audio unit", "audiounit"):
        return "au"
    if raw == "clap":
        return "clap"
    raise ValueError(f"Carla cannot host plug-in format {raw!r}")


# MARK: - Windows discovery


@dataclass(frozen=True)
class CarlaHost:
    """A discovered external host. ``kind`` is ``custom`` | ``single`` | ``carla``."""

    kind: str
    path: Path


def _env(env: Optional[Mapping[str, str]]) -> Mapping[str, str]:
    return os.environ if env is None else env


def _is_file(p: Path) -> bool:
    try:
        return p.is_file()
    except OSError:
        return False


def _program_roots(env: Mapping[str, str]) -> list[Path]:
    roots: list[Path] = []
    for key, fallback in (("ProgramFiles", r"C:\Program Files"), ("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        value = env.get(key) or (fallback if sys.platform == "win32" else "")
        if value:
            roots.append(Path(value) / "Carla")
    local = env.get("LOCALAPPDATA")
    if local:
        roots.append(Path(local) / "Programs" / "Carla")
        roots.append(Path(local) / "Carla")
    roots.append(support_root() / "Carla")
    return roots


def carla_candidates(env: Optional[Mapping[str, str]] = None) -> list[Path]:
    """Main ``Carla.exe`` candidates in priority order."""
    return [root / "Carla.exe" for root in _program_roots(_env(env))]


def carla_single_candidates(env: Optional[Mapping[str, str]] = None) -> list[Path]:
    """``carla-single.exe`` candidates; ``CARLA_SINGLE_BIN`` first."""
    e = _env(env)
    out: list[Path] = []
    if e.get("CARLA_SINGLE_BIN"):
        out.append(Path(e["CARLA_SINGLE_BIN"]))
    for root in _program_roots(e):
        out += [root / "carla-single.exe", root / "resources" / "carla-single.exe"]
    return out


def located_custom_host(env: Optional[Mapping[str, str]] = None, is_file: Callable[[Path], bool] = _is_file) -> Optional[Path]:
    """``LEMMINGS_VST3_HOST`` override (legacy C# port), if it points at a file."""
    value = (_env(env).get("LEMMINGS_VST3_HOST") or "").strip().strip('"')
    if value and is_file(Path(value)):
        return Path(value)
    return None


def located_carla(env: Optional[Mapping[str, str]] = None, is_file: Callable[[Path], bool] = _is_file) -> Optional[Path]:
    return next((p for p in carla_candidates(env) if is_file(p)), None)


def located_carla_single(env: Optional[Mapping[str, str]] = None, is_file: Callable[[Path], bool] = _is_file) -> Optional[Path]:
    """Swift ``locatedCarlaSingleExecutable``; also checks next to ``Carla.exe``."""
    found = next((p for p in carla_single_candidates(env) if is_file(p)), None)
    if found is not None:
        return found
    carla = located_carla(env, is_file)
    if carla is not None:
        sibling = carla.parent / "carla-single.exe"
        if is_file(sibling):
            return sibling
    return None


def locate_host(env: Optional[Mapping[str, str]] = None, is_file: Callable[[Path], bool] = _is_file) -> Optional[CarlaHost]:
    """Priority: custom override > carla-single > main Carla."""
    custom = located_custom_host(env, is_file)
    if custom is not None:
        return CarlaHost("custom", custom)
    single = located_carla_single(env, is_file)
    if single is not None:
        return CarlaHost("single", single)
    carla = located_carla(env, is_file)
    if carla is not None:
        return CarlaHost("carla", carla)
    return None


def status_line(env: Optional[Mapping[str, str]] = None, is_file: Callable[[Path], bool] = _is_file) -> str:
    """Swift ``statusLine()`` adapted to Windows discovery."""
    custom = located_custom_host(env, is_file)
    if custom is not None:
        return f"Custom VST3 host ready (LEMMINGS_VST3_HOST): {custom}"
    single = located_carla_single(env, is_file)
    if single is not None:
        return f"Carla single-plugin host ready: {single}"
    carla = located_carla(env, is_file)
    if carla is not None:
        return f"System Carla detected, but single-plug-in auto-load helper carla-single was not found: {carla}"
    return (
        "Carla bridge not installed. Install Carla for Windows (Program Files\\Carla) "
        "or set LEMMINGS_VST3_HOST, then use Prepare Carla Bridge."
    )


# MARK: - Launch


def bridge_environment(
    plugin_name: Optional[str],
    plugin_path: Optional[str],
    base: Optional[Mapping[str, str]] = None,
    store: Optional[MutableMapping[str, Any]] = None,
) -> dict[str, str]:
    """Environment for ``carla-single``; existing values win (Swift merge rule)."""
    env = dict(os.environ if base is None else base)
    extra = {
        "CARLA_BRIDGE_UI": "1",
        "CARLA_BRIDGE_PLUGIN_BINARY_TYPE": "native",
        "CARLA_OSC_UDP_PORT": str(agent_bridge_port(plugin_name, plugin_path, store)),
        "CARLA_CLIENT_NAME": safe_bridge_label(plugin_name, plugin_path),
    }
    for k, v in extra.items():
        env.setdefault(k, v)
    return env


def build_launch_command(host: CarlaHost, plugin_name: Optional[str], plugin_path: Optional[str], fmt: Any) -> list[str]:
    """argv for a host.

    * ``single``: ``carla-single native <type> <path> <label>`` (Swift shape)
    * ``custom``: ``<host> <path>`` (legacy C# ``LEMMINGS_VST3_HOST`` behaviour)
    * ``carla``: ``Carla.exe`` with no args (main Carla treats argv as projects)
    """
    if host.kind == "single":
        if plugin_path is None or fmt is None:
            return [str(host.path)]
        return [str(host.path), "native", carla_single_type(fmt), plugin_path, safe_bridge_label(plugin_name, plugin_path)]
    if host.kind == "custom":
        return [str(host.path)] + ([plugin_path] if plugin_path else [])
    return [str(host.path)]


def _describe(prefix: str, plugin_name: Optional[str], plugin_path: Optional[str], fmt: Any) -> str:
    message = prefix
    if plugin_name:
        message += f" for {plugin_name}"
    if fmt is not None:
        message += f" ({_format_raw(fmt)})"
    if plugin_path:
        message += f" \u00b7 {plugin_path}"
    return message


def launch_bridge(
    plugin_name: Optional[str] = None,
    plugin_path: Optional[str] = None,
    fmt: Any = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    store: Optional[MutableMapping[str, Any]] = None,
    is_file: Callable[[Path], bool] = _is_file,
    popen: Callable[..., Any] = subprocess.Popen,
    log_root: Optional[Path] = None,
) -> tuple[str, Optional[Any]]:
    """Swift ``openBridge`` for Windows. Returns ``(status message, process|None)``.

    Never raises; launch errors are reported in the message.
    """
    host = locate_host(env, is_file)
    if host is None:
        return status_line(env, is_file), None
    if plugin_path and fmt is not None and host.kind == "carla":
        return (
            f"Could not auto-load {plugin_name or 'plug-in'} in Carla: carla-single was not found. "
            f"{status_line(env, is_file)}. Install a Carla build that ships carla-single, or set "
            f"CARLA_SINGLE_BIN=C:\\path\\to\\carla-single.exe. Plug-in path: {plugin_path} ({_format_raw(fmt)})"
        ), None
    if plugin_path and host.kind in ("single", "custom") and not os.path.exists(plugin_path):
        return f"Could not open Carla bridge for {plugin_name or 'plug-in'}: plug-in bundle is not readable at {plugin_path}", None
    try:
        argv = build_launch_command(host, plugin_name, plugin_path, fmt)
    except ValueError as exc:
        return f"Could not launch Carla single-plug-in bridge: {exc}", None

    proc_env = bridge_environment(plugin_name, plugin_path, env, store) if host.kind == "single" else dict(os.environ if env is None else env)
    log_path = carla_bridge_log_path(plugin_name, plugin_path, log_root)
    log_file = None
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "ab")  # noqa: SIM115 - handed to the child
        log_file.write(
            f"\n--- {datetime.now()} ---\nexecutable: {argv[0]}\narguments: {' | '.join(argv[1:])}\n".encode("utf-8")
        )
        log_file.flush()
    except OSError:
        log_file = None
    kwargs: dict[str, Any] = {
        "cwd": str(Path(argv[0]).parent),
        "env": proc_env,
        "stdin": subprocess.DEVNULL,
        "stdout": log_file if log_file is not None else subprocess.DEVNULL,
        "stderr": subprocess.STDOUT if log_file is not None else subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        proc = popen(argv, **kwargs)
    except (OSError, ValueError) as exc:
        label = "single-plug-in bridge" if host.kind == "single" else "bridge"
        return f"Could not launch Carla {label}: {exc}", None
    finally:
        if log_file is not None:
            log_file.close()

    if host.kind == "single":
        port = agent_bridge_port(plugin_name, plugin_path, store)
        message = f"Opened {plugin_name or 'plug-in'} in Carla single-plug-in bridge"
        if fmt is not None:
            message += f" ({_format_raw(fmt)})"
        message += f" \u00b7 agent OSC UDP {port}"
        if plugin_path:
            message += f" \u00b7 {plugin_path}"
        message += f" \u00b7 log: {log_path}"
    elif host.kind == "custom":
        message = _describe("Opened custom VST3 host", plugin_name, plugin_path, fmt)
    else:
        message = _describe("Opened Carla bridge", plugin_name, plugin_path, fmt)
    return message, proc
