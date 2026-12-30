"""Singing-voice (RVC) model store + voice-to-voice runner.

Port of ``Sources/LemmingsStudio/Integration/VoiceModelRepository.swift`` and
the voice functions of ``App/App.swift`` (``startVoiceAIRecording`` …
``renderVoiceToVoice``). The conversion itself is done by the bundled
``lemmingsstudio/assets/voice_transform.py`` service, launched with the same
Python that the stem splitter discovers (:func:`stems.discover_python`).

The Windows port persists imported model entries (Swift keeps them in memory
only) in ``<APP_ROOT>/VoiceModels/imported.json``.
"""
from __future__ import annotations

import datetime as _dt
import enum
import json
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from ..core import paths
from . import stems

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

# MARK: - Guide / consent text (VoiceCloneGuide, verbatim)

MINIMUM_GUIDANCE = ("Record at least 10 minutes of clean, consented singing; 30 minutes is recommended and 60 "
                    "minutes is the practical upper target. Keep takes dry/mono, avoid reverb/delay/noise, include "
                    "vowels, pitch ranges, dynamics, and label language/style.")
REQUIRED_CONSENT = ("Only clone your own voice or a vocalist who gave explicit, written permission for voice "
                    "conversion and redistribution terms.")

STARTER_NOTES = "Built-in catalogue slot only. Import a consent-cleared RVC .pth/.index model before rendering."
IMPORTED_NOTES = "User imported this model manually and is responsible for rights/consent."

#: File types accepted by ``selectVoiceAIInputAudio``.
VOICE_INPUT_EXTENSIONS: tuple[str, ...] = ("wav", "wave", "aif", "aiff", "mp3", "m4a", "caf", "flac")

# App.swift status strings (macOS → Windows only where the OS is named).
STATUS_READY = "Voice model system ready"
STATUS_RECORDING = ("Recording dry vocal input inside LemmingsStudio… sing close to the mic, avoid reverb/noise, "
                    "then Stop + Use.")
STATUS_MIC_DENIED = ("Microphone capture could not start. Check Windows microphone permission for LemmingsStudio.")
STATUS_NO_CAPTURE = "Recording stopped, but no capture file was created."
STATUS_RECORDING_CANCELLED = "Voice recording cancelled."
STATUS_PICK_INPUT = "Pick an input vocal first."
STATUS_INPUT_MISSING = "Input vocal does not exist."
STATUS_NO_MODEL = "Import or select a voice model first."
STATUS_NO_PYTHON = "No bundled python3/RVC voice runtime found"
STATUS_SERVICE_MISSING = "Voice transform service missing"
STATUS_TRANSFORM_FAILED = "RVC voice transform failed"


def status_recorded_input(name: str) -> str:
    return f"Recorded input vocal: {name}. Ready for Render + Import."


def status_recorded_saved(name: str) -> str:
    return f"Recorded vocal saved: {name}."


def status_selected_input(name: str) -> str:
    return f"Selected input: {name}"


def status_output_folder(name: str) -> str:
    return f"Voice renders will go to {name}"


def status_training_folder(name: str) -> str:
    return (f"Training dataset selected: {name}. Training/export wiring is scaffolded; use only consented "
            "dry vocals.")


def status_rendering(model_name: str) -> str:
    return f"Rendering voice-to-voice with {model_name}…"


def status_rendered(file_name: str) -> str:
    return f"Rendered singing voice conversion → {file_name}"


# MARK: - Model types

class VoiceModelLicense(str, enum.Enum):
    CONSENT_VERIFIED = "Consent-verified"
    PUBLIC_DOMAIN = "Public domain"
    USER_OWNED = "User-owned import"
    RESEARCH_ONLY = "Research-only"


@dataclass
class SingingVoiceModel:
    id: str
    name: str
    style: str
    language_hints: list[str]
    license: VoiceModelLicense
    source_url: str
    sha256: str | None = None
    installed_path: str | None = None
    notes: str = ""

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["license"] = self.license.value
        return d

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> "SingingVoiceModel":
        try:
            lic = VoiceModelLicense(d.get("license", VoiceModelLicense.USER_OWNED.value))
        except ValueError:
            lic = VoiceModelLicense.USER_OWNED
        return cls(id=str(d["id"]), name=str(d.get("name", d["id"])), style=str(d.get("style", "Imported")),
                   language_hints=list(d.get("language_hints", [])), license=lic,
                   source_url=str(d.get("source_url", "")), sha256=d.get("sha256"),
                   installed_path=d.get("installed_path"), notes=str(d.get("notes", "")))


ETHICAL_STARTER_REPOSITORY: tuple[SingingVoiceModel, ...] = (
    SingingVoiceModel("starter-neutral-pop", "Neutral Pop Guide", "clean pop guide vocal", ["en"],
                      VoiceModelLicense.CONSENT_VERIFIED, "builtin://neutral-pop-guide", notes=STARTER_NOTES),
    SingingVoiceModel("starter-classical-a", "Classical Aakar Guide", "open vowel classical guide", ["hi", "sa", "en"],
                      VoiceModelLicense.CONSENT_VERIFIED, "builtin://classical-aakar-guide", notes=STARTER_NOTES),
    SingingVoiceModel("starter-folk-dhol-vocal", "Folk Call Guide", "folk call-and-response", ["pa", "hi"],
                      VoiceModelLicense.CONSENT_VERIFIED, "builtin://folk-call-guide", notes=STARTER_NOTES),
)


# MARK: - Naming helpers

def _stem_name(p: Path) -> str:
    """Swift ``deletingPathExtension().lastPathComponent`` (also for folders)."""
    return p.stem if p.suffix else p.name


def imported_model_id(path: str | Path) -> str:
    return "user-" + _stem_name(Path(path)).lower().replace(" ", "-")


def voice_output_path(input_audio: str | Path, model: SingingVoiceModel, output_directory: str | Path) -> Path:
    """``<outdir>/<input stem>_<Model_Name>.wav`` (Swift ``transform``)."""
    return Path(output_directory) / (_stem_name(Path(input_audio)) + "_" + model.name.replace(" ", "_") + ".wav")


def voice_capture_path(now: _dt.datetime | None = None, folder: Path | None = None) -> Path:
    """``Voice Captures/voice-capture-<ISO8601 with ':'→'-'>.wav`` (``startVoiceAIRecording``)."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if now.tzinfo is not None:
        now = now.astimezone(_dt.timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ").replace(":", "-")
    return (folder or paths.VOICE_CAPTURES) / f"voice-capture-{stamp}.wav"


def default_output_root(settings: Any = None) -> Path:
    """``voiceAIOutputFolder`` setting, else ``Music/Lemmings Studio/Voice Renders``."""
    folder = ""
    if settings is not None:
        try:
            folder = str(settings.get("voiceAIOutputFolder") or "")
        except Exception:
            folder = ""
    return Path(folder) if folder.strip() else paths.VOICE_RENDERS


def voice_transform_script() -> Path:
    return paths.asset("voice_transform.py")


# MARK: - Store

VoiceRunner = Callable[[list[str]], "tuple[int, str, str]"]


def default_voice_runner(cmd: list[str]) -> tuple[int, str, str]:
    """Run the transform hidden; returns (exit code, stdout, stderr)."""
    res = subprocess.run(cmd, capture_output=True, creationflags=_NO_WINDOW, stdin=subprocess.DEVNULL)
    return (res.returncode, res.stdout.decode("utf-8", "replace"), res.stderr.decode("utf-8", "replace"))


class VoiceModelStore:
    """Swift ``VoiceModelStore`` with JSON persistence of imported models."""

    def __init__(self, root: Path | None = None, settings: Any = None,
                 runner: VoiceRunner | None = None,
                 python_finder: Callable[[], list[str] | None] | None = None):
        self.root = Path(root) if root else paths.APP_ROOT / "VoiceModels"
        self.settings = settings
        self.runner: VoiceRunner = runner or default_voice_runner
        self.python_finder = python_finder or (lambda: stems.discover_python(self.settings))
        self.repository: list[SingingVoiceModel] = list(ETHICAL_STARTER_REPOSITORY)
        self.imported: list[SingingVoiceModel] = []
        self.status = STATUS_READY
        self.clone_consent_checked = False
        self.clone_dataset_guidance_accepted = False
        self.load()

    @property
    def index_file(self) -> Path:
        return self.root / "imported.json"

    @property
    def all_models(self) -> list[SingingVoiceModel]:
        return self.repository + self.imported

    def load(self) -> None:
        try:
            raw = json.loads(self.index_file.read_text(encoding="utf-8"))
            self.imported = [SingingVoiceModel.from_json(d) for d in raw if isinstance(d, dict) and "id" in d]
        except (OSError, ValueError, KeyError, TypeError):
            self.imported = []

    def save(self) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            tmp = self.index_file.with_suffix(".tmp")
            tmp.write_text(json.dumps([m.to_json() for m in self.imported], indent=2), encoding="utf-8")
            tmp.replace(self.index_file)
        except OSError:
            pass

    def import_model(self, path: str | Path, copy_into_store: bool = False) -> SingingVoiceModel:
        """Register an RVC ``.pth`` file or model folder (Swift ``importModel(at:)``).

        ``copy_into_store=True`` copies it into ``<root>/Models`` first (Windows
        extra, so the model survives the original being moved). Re-importing the
        same id replaces the previous entry.
        """
        src = Path(path).resolve()
        if copy_into_store:
            dest = self.root / "Models" / src.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src != dest:
                if dest.exists():
                    shutil.rmtree(dest) if dest.is_dir() else dest.unlink()
                shutil.copytree(src, dest) if src.is_dir() else shutil.copy2(src, dest)
            src = dest
        model = SingingVoiceModel(id=imported_model_id(src), name=_stem_name(src), style="Imported",
                                  language_hints=[], license=VoiceModelLicense.USER_OWNED,
                                  source_url=src.as_uri(), installed_path=str(src), notes=IMPORTED_NOTES)
        self.imported = [m for m in self.imported if m.id != model.id] + [model]
        self.save()
        self.status = f"Imported voice model: {model.name}"
        return model

    def remove_model(self, model_id: str) -> None:
        self.imported = [m for m in self.imported if m.id != model_id]
        self.save()

    def find(self, model_id: str | None) -> SingingVoiceModel | None:
        models = self.all_models
        return next((m for m in models if m.id == model_id), None) or (models[0] if models else None)

    def build_command(self, python_cmd: Sequence[str], script: Path, input_audio: Path,
                      model: SingingVoiceModel, out: Path) -> list[str]:
        return [*python_cmd, str(script), "--input", str(input_audio),
                "--model", model.installed_path or model.source_url, "--output", str(out)]

    def transform(self, input_audio: str | Path, model: SingingVoiceModel, output_directory: str | Path,
                  python_cmd: Sequence[str] | None = None) -> Path | None:
        """Run ``voice_transform.py`` (blocking). Returns the output WAV or None; see ``status``."""
        input_audio = Path(input_audio)
        out = voice_output_path(input_audio, model, output_directory)
        python = list(python_cmd) if python_cmd else self.python_finder()
        if not python:
            self.status = STATUS_NO_PYTHON
            return None
        script = voice_transform_script()
        if not script.is_file():
            self.status = STATUS_SERVICE_MISSING
            return None
        try:
            code, _stdout, stderr = self.runner(self.build_command(python, script, input_audio, model, out))
        except (OSError, subprocess.SubprocessError) as exc:
            self.status = str(exc)
            return None
        stderr = stderr.strip()
        if code == 0:
            self.status = (f"Rendered RVC voice transform: {out.name}" if not stderr
                           else f"Rendered RVC voice transform: {out.name} — {stderr}")
            return out
        self.status = stderr or STATUS_TRANSFORM_FAILED
        return None

    def render_voice_to_voice(self, input_path: str | None, selected_model_id: str | None,
                              output_folder: str | Path | None = None,
                              status_cb: Callable[[str], None] | None = None) -> tuple[Path | None, str]:
        """App.swift ``renderVoiceToVoice`` (blocking). Returns (output or None, final status).

        The caller imports the returned file into the project on success.
        """
        def report(s: str) -> str:
            if status_cb:
                status_cb(s)
            return s

        if not input_path:
            return None, report(STATUS_PICK_INPUT)
        src = Path(input_path)
        if not src.exists():
            return None, report(STATUS_INPUT_MISSING)
        model = self.find(selected_model_id)
        if model is None:
            return None, report(STATUS_NO_MODEL)
        root = Path(output_folder) if output_folder and str(output_folder).strip() else default_output_root(self.settings)
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        report(status_rendering(model.name))
        result = self.transform(src, model, root)
        if result is not None:
            return result, report(status_rendered(result.name))
        return None, report(self.status)
