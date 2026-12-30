"""Stem splitter (Demucs) for the Windows port.

Port of ``Sources/LemmingsStudio/Generative/StemSplitter.swift`` plus the
Windows-specific pieces of the legacy C# port (``backend/stem_runner.py``,
``backend/provider_select.py``, ``scripts/setup-backend.ps1``).

Separation runs official PyTorch Demucs in a Python subprocess through the same
inline bootstrap the macOS app uses (torchaudio I/O routed through soundfile so
TorchCodec/FFmpeg-shared is never needed). On Windows the device is passed
explicitly with ``-d cuda|cpu`` (only CUDA has real PyTorch acceleration on
Windows; DirectML/QNN/OpenVINO are ONNX Runtime concepts, see
:func:`select_onnx_providers`).

Everything that touches the OS (Python discovery, probes, the separation
process) is injectable so the module can be tested without Python/Demucs.
"""
from __future__ import annotations

import datetime as _dt
import enum
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol, Sequence

import numpy as np

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW

#: Backend venv flavours created by ``scripts/setup-backend.ps1`` under
#: ``%LOCALAPPDATA%\LemmingsStudio\Backends\<flavor>``, in discovery order.
BACKEND_FLAVORS: tuple[str, ...] = ("cuda", "directml", "cpu", "openvino", "qnn")

STEM_LOG_FILENAME = "lemmingsstudio-stem-debug.log"
TRANSCRIPT_CAP = 20_000
TAIL_FOR_USER_CAP = 4_000

ProgressCallback = Callable[[float], None]


# MARK: - Enums / results (StemSplitter.swift)

class StemBackend(str, enum.Enum):
    """Windows subset of Swift ``StemBackend`` (MLX / Core ML are Apple-only)."""

    AUTO = "auto"
    DEMUCS_PYTORCH = "demucs-pytorch"

    @property
    def label(self) -> str:
        return {
            StemBackend.AUTO: "Auto — prefer the installed GPU backend, then Demucs on CPU",
            StemBackend.DEMUCS_PYTORCH: "Demucs / PyTorch — official-compatible",
        }[self]

    @property
    def short_label(self) -> str:
        return {StemBackend.AUTO: "Auto", StemBackend.DEMUCS_PYTORCH: "Demucs"}[self]

    @property
    def note(self) -> str:
        return {
            StemBackend.AUTO: ("Chooses the fastest available backend on this PC. CUDA is used when the installed "
                               "PyTorch can see an NVIDIA GPU; otherwise official Demucs runs on the CPU."),
            StemBackend.DEMUCS_PYTORCH: ("Most compatible path. Uses official Demucs models; acceleration depends on "
                                         "the user's PyTorch/CUDA install and can fall back to CPU."),
        }[self]

    @classmethod
    def from_raw(cls, raw: str | None) -> "StemBackend":
        """Parse a settings value; unknown (e.g. macOS-only ``demucs-mlx``) → AUTO."""
        try:
            return cls(raw or "auto")
        except ValueError:
            return cls.AUTO


class StemModel(str, enum.Enum):
    """Swift ``StemModel`` with identical raw values / labels / stems."""

    HTDEMUCS = "htdemucs"
    HTDEMUCS_FT = "htdemucs_ft"
    HTDEMUCS_6S = "htdemucs_6s"

    @property
    def label(self) -> str:
        return {
            StemModel.HTDEMUCS: "htdemucs — drums/bass/other/vocals (fast)",
            StemModel.HTDEMUCS_FT: "htdemucs_ft — 4 stems, fine-tuned (best quality)",
            StemModel.HTDEMUCS_6S: "htdemucs_6s — + guitar + piano (6 stems)",
        }[self]

    @property
    def stems(self) -> list[str]:
        if self is StemModel.HTDEMUCS_6S:
            return ["drums", "bass", "other", "vocals", "guitar", "piano"]
        return ["drums", "bass", "other", "vocals"]

    @property
    def isolates_guitar(self) -> bool:
        return self is StemModel.HTDEMUCS_6S


@dataclass
class StemResult:
    """Swift ``StemResult`` (``stems`` renamed ``files``)."""

    files: dict[str, Path] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


class StemError(Exception):
    """Swift ``StemError``. ``kind`` is one of python_not_found,
    backend_not_available, demucs_not_installed, run_failed, cancelled."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind
        self.message = message

    def __str__(self) -> str:
        return self.message

    @classmethod
    def python_not_found(cls) -> "StemError":
        return cls("python_not_found",
                   "Couldn't find Python 3. Install Python 3 (python.org) or run Tools → Install / Repair Backend.")

    @classmethod
    def backend_not_available(cls, s: str) -> "StemError":
        return cls("backend_not_available", s)

    @classmethod
    def demucs_not_installed(cls) -> "StemError":
        return cls("demucs_not_installed",
                   "No stem-separation backend is available. Install official Demucs (`pip install demucs`) "
                   "or run Tools → Install / Repair Backend (CUDA / DirectML / CPU).")

    @classmethod
    def run_failed(cls, s: str) -> "StemError":
        return cls("run_failed", f"Separation failed: {s}")

    @classmethod
    def cancelled(cls) -> "StemError":
        return cls("cancelled", "Separation cancelled.")


# MARK: - Strings (verbatim from Swift)

NOTE_DOWNGRADED_6S = ("Requested stems only needed the 4-stem model, so LemmingsStudio used htdemucs "
                      "instead of fragile htdemucs_6s.")
NOTE_BACKEND_PYTORCH = "Backend: official Demucs / PyTorch (soundfile I/O)."
NOTE_GUITAR_PIANO = ("Guitar + piano requested via htdemucs_6s. If the selected backend only returns 4 stems, "
                     "switch to official Demucs or an MLX runner with 6-source weights.")
NOTE_SAXOPHONE = ("Saxophone has no dedicated open-source model — the 'other' stem is the closest; "
                  "a custom-trained Demucs target is the real path.")

#: Inline Python that patches torchaudio I/O onto soundfile, then runs Demucs.
#: sys.argv after ``-c`` is [<flags...>], so a fake program name is prepended.
#: Verbatim from ``StemSplitter.demucsSoundfileBootstrap``.
DEMUCS_SOUNDFILE_BOOTSTRAP = """import sys
try:
    import torch, torchaudio, soundfile as _sf
    def _ld(fp, frame_offset=0, num_frames=-1, normalize=True, channels_first=True, format=None, buffer_size=4096, backend=None):
        data, sr = _sf.read(str(fp), dtype='float32', always_2d=True)
        w = torch.from_numpy(data)
        if frame_offset or (num_frames is not None and num_frames > 0):
            end = (frame_offset + num_frames) if (num_frames is not None and num_frames > 0) else None
            w = w[frame_offset:end]
        if channels_first:
            w = w.t().contiguous()
        return w, sr
    def _sv(fp, src, sample_rate, channels_first=True, format=None, encoding=None, bits_per_sample=None, buffer_size=4096, backend=None, compression=None):
        t = src.detach().cpu().float()
        if channels_first:
            t = t.t()
        _sf.write(str(fp), t.contiguous().numpy(), int(sample_rate))
    torchaudio.load = _ld
    torchaudio.save = _sv
    try:
        import demucs.audio as _da
        _da.ta.load = _ld
        _da.ta.save = _sv
    except Exception:
        pass
    sys.stderr.write('[lemmings] torchaudio I/O routed through soundfile (torchcodec bypass)\\n')
except Exception as _e:
    sys.stderr.write('[lemmings] soundfile bypass unavailable (%r); rebuild the app to bundle soundfile\\n' % (_e,))
import runpy
sys.argv = ['demucs'] + sys.argv[1:]
runpy.run_module('demucs', run_name='__main__')
"""

#: Probe printing the torch device for the PyTorch path (provider_select.torch_device).
TORCH_DEVICE_PROBE = ("import sys\ntry:\n    import torch\n    ok = torch.cuda.is_available()\n"
                      "except Exception:\n    ok = False\nsys.stdout.write('cuda' if ok else 'cpu')\n")


# MARK: - Debug log

_log_lock = threading.Lock()


def stem_log_file() -> Path:
    """``LS_STEM_LOG_FILE`` (``~`` expanded) else ``%TEMP%\\lemmingsstudio-stem-debug.log``.

    (Swift prefers ``~/Desktop``; on Windows the temp folder is used instead.)
    """
    explicit = os.environ.get("LS_STEM_LOG_FILE", "").strip()
    if explicit:
        return Path(os.path.expanduser(explicit))
    return Path(tempfile.gettempdir()) / STEM_LOG_FILENAME


def stem_debug_log(message: str) -> None:
    stamp = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"[LemmingsStudio StemSplit {stamp}] {message}\n"
    with _log_lock:
        err = sys.stderr
        if err is not None:  # None in a windowed (pythonw / frozen) app
            try:
                err.write(line)
            except Exception:
                pass
        try:
            path = stem_log_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


def stem_debug_log_multiline(title: str, body: str) -> None:
    trimmed = body.strip()
    if not trimmed:
        return
    for line in trimmed.replace("\r", "\n").split("\n"):
        if line:
            stem_debug_log(f"{title}: {line}")


# MARK: - Pure helpers

def first_match_percent(token: str) -> float | None:
    """Percentage (0…100) from a tqdm-style token: digits/dots right before the first ``%``."""
    idx = token.find("%")
    if idx < 0:
        return None
    i = idx
    while i > 0 and (token[i - 1].isdigit() or token[i - 1] == "."):
        i -= 1
    digits = token[i:idx]
    try:
        return float(digits)
    except ValueError:
        return None


def parse_progress(chunk: str) -> list[float]:
    """All progress fractions (0…1) found in an output chunk, split on CR/LF like Swift."""
    out: list[float] = []
    for token in chunk.replace("\r", "\n").split("\n"):
        if not token:
            continue
        pct = first_match_percent(token)
        if pct is not None:
            out.append(pct / 100.0)
    return out


def tail_for_user(text: str, max_characters: int = TAIL_FOR_USER_CAP) -> str:
    trimmed = text.strip()
    if not trimmed:
        return "<no backend output captured>"
    if len(trimmed) <= max_characters:
        return trimmed
    return "…" + trimmed[-max_characters:]


def _ci(hay: str, needle: str) -> bool:
    return needle.lower() in hay.lower()


def failure_summary(exit_code: int, command: str, transcript: str) -> str:
    """Verbatim port of ``StemSplitter.failureSummary``."""
    tail = tail_for_user(transcript)
    if _ci(transcript, "No module named demucs") or _ci(transcript, "ModuleNotFoundError"):
        hint = ("\n\nHint: the selected backend is installed incompletely. Use Auto, or rebuild with the bundled "
                "Demucs dependencies enabled.")
    elif _ci(transcript, "htdemucs_6s") and (_ci(transcript, "not found") or _ci(transcript, "unknown")
                                             or _ci(transcript, "unsupported")):
        hint = ("\n\nHint: this backend likely does not support htdemucs_6s. Auto will now try official Demucs "
                "first for 6-stem jobs.")
    elif _ci(transcript, "No Stream(gpu") or _ci(transcript, "current thread"):
        hint = ("\n\nHint: the MLX Demucs runner hit an MLX GPU stream/thread bug. LemmingsStudio will "
                "automatically retry official Demucs when it is installed.")
    elif _ci(transcript, "No such file") or _ci(transcript, "does not exist"):
        hint = "\n\nHint: the selected clip source may have moved, or the temp rendered clip could not be read."
    else:
        hint = ""
    return f"stem backend exit {exit_code}\n\nCommand:\n{command}\n\nBackend output:\n{tail}{hint}"


def effective_model(requested: StemModel, selected_stems: Iterable[str] | None) -> StemModel:
    """htdemucs_6s is only kept if guitar or piano is actually requested (Swift ``effectiveModel``)."""
    if requested is not StemModel.HTDEMUCS_6S:
        return requested
    selected = set(selected_stems) if selected_stems is not None else set(requested.stems)
    return StemModel.HTDEMUCS_6S if ("guitar" in selected or "piano" in selected) else StemModel.HTDEMUCS


def stem_search_roots(out_dir: Path, model: StemModel, input_path: Path) -> list[Path]:
    base = input_path.stem
    return [out_dir / model.value / base, out_dir / base, out_dir]


def discover_outputs(out_dir: Path, model: StemModel, input_path: Path,
                     selected_stems: Iterable[str] | None) -> dict[str, Path]:
    """Find ``<stem>.wav|flac|m4a`` under the Demucs output roots (model order preserved)."""
    wanted = set(selected_stems) if selected_stems is not None else set(model.stems)
    roots = stem_search_roots(out_dir, model, input_path)
    found: dict[str, Path] = {}
    for stem in model.stems:
        if stem not in wanted:
            continue
        for root in roots:
            hit = next((root / f"{stem}.{ext}" for ext in ("wav", "flac", "m4a")
                        if (root / f"{stem}.{ext}").exists()), None)
            if hit is not None:
                found[stem] = hit
                break
    return found


# MARK: - ONNX provider / torch device selection (legacy provider_select.py)

_FLAVOR_PRIORITY: dict[str, list[str]] = {
    "cuda": ["CUDAExecutionProvider", "DmlExecutionProvider"],
    "directml": ["DmlExecutionProvider"],
    "openvino": ["OpenVINOExecutionProvider", "DmlExecutionProvider"],
    "qnn": ["QNNExecutionProvider", "DmlExecutionProvider"],
    "cpu": [],
    "auto": ["CUDAExecutionProvider", "QNNExecutionProvider", "OpenVINOExecutionProvider", "DmlExecutionProvider"],
}


def select_onnx_providers(flavor: str, available: Sequence[str]) -> list[str]:
    """Ordered ONNX Runtime providers for ``flavor`` filtered to ``available``, always ending in CPU."""
    preferred = _FLAVOR_PRIORITY.get((flavor or "auto").lower(), _FLAVOR_PRIORITY["auto"])
    ordered = [p for p in dict.fromkeys(preferred) if p in available]
    if "CPUExecutionProvider" not in ordered:
        ordered.append("CPUExecutionProvider")
    return ordered


def torch_device_for_flavor(flavor: str, cuda_available: bool) -> str:
    """``cuda`` only for the cuda/auto flavours with a visible GPU, else ``cpu``."""
    return "cuda" if cuda_available and (flavor or "auto").lower() in ("cuda", "auto") else "cpu"


def flavor_for_python(python_cmd: Sequence[str]) -> str:
    """Infer the backend flavour from a ``...\\Backends\\<flavor>\\...`` interpreter path, else ``auto``."""
    if not python_cmd:
        return "auto"
    parts = [p.lower() for p in Path(python_cmd[0]).parts]
    if "backends" in parts:
        i = parts.index("backends")
        if i + 1 < len(parts) and parts[i + 1] in BACKEND_FLAVORS:
            return parts[i + 1]
    return "auto"


# MARK: - Python discovery

def _local_appdata() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) if base else Path.home() / "AppData" / "Local"


def backend_venv_python(flavor: str) -> list[Path]:
    """Candidate interpreter paths inside ``%LOCALAPPDATA%\\LemmingsStudio\\Backends\\<flavor>``."""
    root = _local_appdata() / "LemmingsStudio" / "Backends" / flavor
    return [root / "Scripts" / "python.exe", root / "bin" / "python"]


def _is_store_stub(path: str) -> bool:
    # The Microsoft Store "python.exe" alias just opens the Store; never use it.
    return "windowsapps" in path.lower().replace("/", "\\")


def discover_python(settings: Any = None) -> list[str] | None:
    """Return a command prefix for the Python to run Demucs/RVC with, or None.

    Order: settings ``stemPython`` → ``LEMMINGS_BUNDLED_PYTHON`` →
    ``%LOCALAPPDATA%\\LemmingsStudio\\Backends\\<flavor>\\Scripts\\python.exe`` for
    cuda, directml, cpu, openvino, qnn → ``py -3`` → ``python`` / ``python3`` on PATH.
    (Swift ``findPython`` equivalent.)
    """
    if settings is not None:
        try:
            configured = str(settings.get("stemPython") or "").strip().strip('"')
        except Exception:
            configured = ""
        if configured:
            if Path(configured).is_file():
                return [configured]
            resolved = shutil.which(configured)
            if resolved:
                return [resolved]
    env = os.environ.get("LEMMINGS_BUNDLED_PYTHON", "").strip().strip('"')
    if env and Path(env).is_file():
        return [env]
    for flavor in BACKEND_FLAVORS:
        for cand in backend_venv_python(flavor):
            if cand.is_file():
                return [str(cand)]
    py_launcher = shutil.which("py")
    if py_launcher:
        return [py_launcher, "-3"]
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found and not _is_store_stub(found):
            return [found]
    return None


# MARK: - Process plumbing (injectable)

class ProcessRunner(Protocol):
    """Runs ``cmd`` to completion, feeding decoded stdout/stderr chunks to ``on_output``.

    Must poll ``cancel_event`` and kill the process when it is set (then raise
    :class:`StemError` ``cancelled``). Returns the exit code.
    """

    def __call__(self, cmd: list[str], env: dict[str, str], on_output: Callable[[str], None],
                 cancel_event: threading.Event | None) -> int: ...


ProbeFn = Callable[[list[str]], "tuple[int, str]"]


def default_probe(cmd: list[str]) -> tuple[int, str]:
    """Run a short helper command hidden; returns (exit code, stdout)."""
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=120, creationflags=_NO_WINDOW,
                             stdin=subprocess.DEVNULL)
        return res.returncode, res.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def default_runner(cmd: list[str], env: dict[str, str], on_output: Callable[[str], None],
                   cancel_event: threading.Event | None) -> int:
    """subprocess runner: hidden window, both pipes drained by reader threads."""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                env=env, creationflags=_NO_WINDOW)
    except OSError as exc:
        raise StemError.run_failed(str(exc)) from exc

    def pump(stream: Any) -> None:
        try:
            while True:
                data = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
                if not data:
                    break
                on_output(data.decode("utf-8", "replace"))
        except (OSError, ValueError):
            pass

    threads = [threading.Thread(target=pump, args=(s,), daemon=True) for s in (proc.stderr, proc.stdout)]
    for t in threads:
        t.start()
    while True:
        try:
            code = proc.wait(timeout=0.2)
            break
        except subprocess.TimeoutExpired:
            if cancel_event is not None and cancel_event.is_set():
                proc.kill()
                proc.wait()
                for t in threads:
                    t.join(timeout=2)
                raise StemError.cancelled()
    for t in threads:
        t.join(timeout=5)
    return int(code)


def app_root() -> Path:
    """Windows port root in dev (``Ports/Windows``) or the frozen exe directory."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def setup_script_path() -> Path:
    root = app_root()
    # PyInstaller one-folder builds keep bundled data under _internal\.
    internal = root / "_internal" / "scripts" / "setup-backend.ps1"
    return internal if internal.exists() else root / "scripts" / "setup-backend.ps1"


def _powershell() -> str:
    return "pwsh" if shutil.which("pwsh") else "powershell.exe"


def backend_setup_command(flavor: str, runtime: str = "auto") -> list[str]:
    """PowerShell command line that installs/repairs a backend venv via ``scripts/setup-backend.ps1``.

    Mirrors legacy ``MainForm.RunBackendSetup`` + ``BackendRunner.RunPowerShellAsync``.
    """
    flavor = flavor.lower()
    if flavor not in BACKEND_FLAVORS:
        raise ValueError(f"Unknown backend flavor {flavor!r}; expected one of {', '.join(BACKEND_FLAVORS)}")
    return [_powershell(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(setup_script_path()),
            "-Backend", flavor, "-Runtime", runtime]


def stem_backend_environment(python_cmd: Sequence[str], probe: ProbeFn | None = None) -> dict[str, str]:
    """Process environment for the backend (Swift ``stemBackendEnvironment``, Windows layout).

    Seeds ``TORCH_HOME`` from a bundled ``model-cache\\torch`` next to the app (what
    setup-backend.ps1 installs), and points SSL at certifi when not configured.
    """
    env = dict(os.environ)
    bundled_torch = app_root() / "model-cache" / "torch"
    if "TORCH_HOME" not in env and bundled_torch.is_dir():
        env["TORCH_HOME"] = str(bundled_torch)
    if ("SSL_CERT_FILE" not in env or "REQUESTS_CA_BUNDLE" not in env) and probe is not None and python_cmd:
        code, out = probe([*python_cmd, "-c", "import certifi; print(certifi.where())"])
        cert = out.strip()
        if code == 0 and cert and Path(cert).exists():
            env["SSL_CERT_FILE"] = cert
            env["REQUESTS_CA_BUNDLE"] = cert
            env["CURL_CA_BUNDLE"] = cert
    env["PYTHONUNBUFFERED"] = "1"
    env["TOKENIZERS_PARALLELISM"] = "false"
    return env


def _quote(arg: str) -> str:
    return subprocess.list2cmdline([arg]) if sys.platform == "win32" else (arg if " " not in arg else f'"{arg}"')


# MARK: - StemSplitter

class StemSplitter:
    """Blocking port of Swift ``StemSplitter`` (call from a worker thread)."""

    def __init__(self, settings: Any = None, runner: ProcessRunner | None = None,
                 python_finder: Callable[[], list[str] | None] | None = None,
                 probe: ProbeFn | None = None, temp_dir: Path | None = None):
        self.settings = settings
        self.runner: ProcessRunner = runner or default_runner
        self.python_finder = python_finder or (lambda: discover_python(self.settings))
        self.probe: ProbeFn = probe or default_probe
        self.temp_dir = Path(temp_dir) if temp_dir else Path(tempfile.gettempdir())

    # -- availability --
    def is_available(self, backend: StemBackend = StemBackend.AUTO) -> bool:
        """``python -c "import demucs"`` succeeds with the discovered interpreter."""
        py = self.python_finder()
        if not py:
            return False
        code, _ = self.probe([*py, "-c", "import demucs"])
        return code == 0

    def detect_device(self, python_cmd: Sequence[str]) -> str:
        flavor = flavor_for_python(python_cmd)
        if flavor not in ("cuda", "auto"):
            return "cpu"
        code, out = self.probe([*python_cmd, "-c", TORCH_DEVICE_PROBE])
        return torch_device_for_flavor(flavor, code == 0 and out.strip() == "cuda")

    # -- main entry --
    def separate(self, input_path: str | Path, model: StemModel = StemModel.HTDEMUCS,
                 stems: Iterable[str] | None = None, backend: StemBackend = StemBackend.AUTO,
                 progress_cb: ProgressCallback | None = None, cancel_event: threading.Event | None = None,
                 device: str | None = None) -> StemResult:
        """Separate ``input_path`` into stems. ``progress_cb`` receives 0…1.

        Raises :class:`StemError`. ``stems`` restricts which stems are returned
        (None = all stems of the model). ``device`` forces ``cuda``/``cpu``.
        """
        input_path = Path(input_path)
        model = StemModel(model)
        backend = StemBackend(backend)
        selected = set(stems) if stems is not None else None
        progress = progress_cb or (lambda _f: None)
        wanted_str = ",".join(sorted(selected if selected is not None else model.stems))
        stem_debug_log(f"separate requested input={input_path} requestedBackend={backend.value} "
                       f"requestedModel={model.value} selectedStems={wanted_str}")
        eff = effective_model(model, selected)

        if backend is StemBackend.AUTO:
            stem_debug_log(f"auto mode effectiveModel={eff.value}")
            backends = [b for b in (StemBackend.DEMUCS_PYTORCH,) if self.is_available(b)]
            if not backends:
                raise StemError.demucs_not_installed()
            stem_debug_log("auto backend order=" + ",".join(b.value for b in backends))
            failures: list[str] = []
            for b in backends:
                try:
                    stem_debug_log(f"trying backend={b.value}")
                    progress(0.02)
                    result = self._run_official_demucs(input_path, eff, selected, progress, cancel_event, device)
                    if eff is not model:
                        result.notes.insert(0, NOTE_DOWNGRADED_6S)
                    return result
                except StemError as exc:
                    if exc.kind == "cancelled":
                        raise
                    stem_debug_log(f"backend failed backend={b.value} error={exc}")
                    failures.append(f"{b.short_label}: {exc}")
                    progress(0.0)
            raise StemError.run_failed("Auto tried all available backends and none completed.\n"
                                       + "\n\n".join(failures))

        if not self.is_available(backend):
            raise StemError.backend_not_available(
                f"{backend.short_label} was selected, but that backend is not available in this build/runtime.")
        stem_debug_log(f"manual backend={backend.value} effectiveModel={eff.value}")
        try:
            return self._run_official_demucs(input_path, eff, selected, progress, cancel_event, device)
        except StemError as exc:
            stem_debug_log(f"manual backend failed backend={backend.value} error={exc}")
            raise

    # -- process --
    def build_command(self, python_cmd: Sequence[str], model: StemModel, device: str,
                      out_dir: Path, input_path: Path) -> list[str]:
        return [*python_cmd, "-c", DEMUCS_SOUNDFILE_BOOTSTRAP, "-n", model.value, "-d", device,
                "-o", str(out_dir), str(input_path)]

    def _run_official_demucs(self, input_path: Path, model: StemModel, selected: set[str] | None,
                             progress: ProgressCallback, cancel_event: threading.Event | None,
                             device: str | None) -> StemResult:
        py = self.python_finder()
        if not py:
            raise StemError.python_not_found()
        out_dir = self.temp_dir / f"LemmingsStems-{str(uuid.uuid4()).upper()}"
        out_dir.mkdir(parents=True, exist_ok=True)
        dev = device or self.detect_device(py)
        cmd = self.build_command(py, model, dev, out_dir, input_path)
        return self._run_separation_process(cmd, py, input_path, model, out_dir, selected, progress,
                                            cancel_event, NOTE_BACKEND_PYTORCH)

    def _run_separation_process(self, cmd: list[str], python_cmd: Sequence[str], input_path: Path,
                                model: StemModel, out_dir: Path, selected: set[str] | None,
                                progress: ProgressCallback, cancel_event: threading.Event | None,
                                backend_note: str) -> StemResult:
        env = stem_backend_environment(python_cmd, self.probe)
        # Log the command with the (long) bootstrap elided.
        command_line = " ".join(_quote(a) if a != DEMUCS_SOUNDFILE_BOOTSTRAP else "<bootstrap>" for a in cmd)
        stem_debug_log(f"launch command={command_line}")
        stem_debug_log(f"input={input_path}")
        stem_debug_log(f"outputDir={out_dir}")
        stem_debug_log(f"model={model.value} requestedStems="
                       + ",".join(sorted(selected if selected is not None else model.stems)))
        stem_debug_log(f"logFile={stem_log_file()}")

        lock = threading.Lock()
        transcript: list[str] = [""]

        def append(s: str) -> None:
            if not s:
                return
            with lock:
                t = transcript[0] + s
                if len(t) > TRANSCRIPT_CAP:
                    t = t[-TRANSCRIPT_CAP:]
                transcript[0] = t
            stem_debug_log_multiline("backend", s)
            for frac in parse_progress(s):
                progress(frac)

        if cancel_event is not None and cancel_event.is_set():
            raise StemError.cancelled()
        progress(0.03)
        try:
            code = self.runner(cmd, env, append, cancel_event)
        except StemError:
            raise
        except Exception as exc:  # launch/capture error
            stem_debug_log(f"process launch/capture error={exc}")
            raise StemError.run_failed(str(exc)) from exc
        with lock:
            final = transcript[0].strip()
        stem_debug_log(f"process exited status={code}")
        if code != 0:
            details = failure_summary(code, command_line, final)
            stem_debug_log_multiline("failure", details)
            raise StemError.run_failed(details)

        files = discover_outputs(out_dir, model, input_path, selected)
        if not files:
            roots = "\n".join(str(r) for r in stem_search_roots(out_dir, model, input_path))
            raise StemError.run_failed(
                "Backend completed but produced no requested stem files.\nSearched:\n"
                f"{roots}\n\nCommand:\n{command_line}\n\nBackend output:\n{tail_for_user(final)}")
        result = StemResult(files=files)
        result.notes.append(backend_note)
        if model.isolates_guitar:
            result.notes.append(NOTE_GUITAR_PIANO)
        result.notes.append(NOTE_SAXOPHONE)
        stem_debug_log("separation succeeded stems=" + ",".join(sorted(files)))
        progress(1.0)
        return result


# MARK: - Clip render

def render_clip_to_wav(samples: np.ndarray | Sequence[float], sr: float, path: str | Path) -> Path:
    """Write ``samples`` as a 24-bit PCM mono WAV (stereo/multichannel input is averaged)."""
    import soundfile as sf

    data = np.asarray(samples, dtype=np.float32)
    if data.ndim == 2:
        data = data.mean(axis=1) if data.shape[1] <= data.shape[0] else data.mean(axis=0)
    data = np.clip(np.nan_to_num(data), -1.0, 1.0)
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out), data, int(round(sr)), subtype="PCM_24", format="WAV")
    return out
