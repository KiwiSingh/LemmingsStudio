"""Local Ollama integration (port of ``Generative/Ollama.swift``).

A local, no-API-key backend for "describe a sound" / AI producer / chat. It
talks to a locally running Ollama daemon over its REST API
(http://127.0.0.1:11434), can pull a model on demand with live progress
(explicitly only -- generation never auto-pulls), and respects the model
storage directory the user configured (``OLLAMA_MODELS``).

Everything here is BLOCKING (stdlib ``urllib``; proxies are bypassed because the
daemon is on localhost). UI callers must run these calls on worker threads.
"""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

DEFAULT_HOST = "http://127.0.0.1:11434"

# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OllamaModel:
    """Port of Swift ``OllamaModel``."""

    tag: str
    label: str
    approx_download_gb: float
    min_ram_gb: float
    multimodal: bool
    uncensored: bool

    @property
    def id(self) -> str:
        return self.tag


_GIB = 1_073_741_824.0


def system_ram_bytes() -> int:
    """Physical RAM in bytes. Windows: ``GlobalMemoryStatusEx`` via ctypes; POSIX: sysconf."""
    if sys.platform == "win32":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        try:
            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return int(stat.ullTotalPhys)
        except Exception:  # pragma: no cover - platform specific
            pass
        return 8 * 1_073_741_824
    try:
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except (ValueError, OSError, AttributeError):  # pragma: no cover
        return 8 * 1_073_741_824


class OllamaCatalog:
    """Sound-agent models: all uncensored + multimodal (Qwen3-VL abliterated)."""

    all: list[OllamaModel] = [
        OllamaModel("huihui_ai/qwen3-vl-abliterated:2b",
                    "Qwen3-VL 2B · uncensored · vision  (~1.9 GB)", 1.9, 8, True, True),
        OllamaModel("huihui_ai/qwen3-vl-abliterated:4b",
                    "Qwen3-VL 4B · uncensored · vision  (~3.3 GB)", 3.3, 16, True, True),
        OllamaModel("huihui_ai/qwen3-vl-abliterated:8b",
                    "Qwen3-VL 8B · uncensored · vision  (~6.1 GB)", 6.1, 24, True, True),
        OllamaModel("huihui_ai/qwen3-vl-abliterated:30b",
                    "Qwen3-VL 30B · uncensored · vision  (~20 GB)", 20, 48, True, True),
    ]

    @classmethod
    def recommended(cls, ram_bytes: int) -> OllamaModel:
        """Largest model with weights under ~45% of RAM and RAM >= its floor."""
        gb = float(ram_bytes) / _GIB
        budget = gb * 0.45
        affordable = [m for m in cls.all if m.min_ram_gb <= gb and m.approx_download_gb <= budget]
        if not affordable:
            return cls.all[0]
        return max(affordable, key=lambda m: m.approx_download_gb)

    @classmethod
    def recommended_for_this_machine(cls) -> OllamaModel:
        return cls.recommended(system_ram_bytes())


class OllamaChatCatalog:
    """Dedicated chat-tuned models (separate from the Sound Agent catalog)."""

    all: list[OllamaModel] = [
        OllamaModel("qwen3:1.7b", "Qwen3 1.7B · chat · lightweight", 1.4, 6, False, False),
        OllamaModel("qwen3:4b", "Qwen3 4B · chat · balanced", 2.6, 8, False, False),
        OllamaModel("qwen3:8b", "Qwen3 8B · chat · recommended", 5.2, 16, False, False),
        OllamaModel("qwen3:14b", "Qwen3 14B · chat · high quality", 9.3, 32, False, False),
    ]

    @classmethod
    def recommended(cls, ram_bytes: int) -> OllamaModel:
        gb = float(ram_bytes) / _GIB
        if gb < 8:
            return cls.all[0]
        if gb < 16:
            return cls.all[1]
        if gb < 32:
            return cls.all[2]
        return cls.all[3]

    @classmethod
    def recommended_for_this_machine(cls) -> OllamaModel:
        return cls.recommended(system_ram_bytes())


# ---------------------------------------------------------------------------
# Errors / progress
# ---------------------------------------------------------------------------


class OllamaError(Exception):
    """Port of Swift ``OllamaError``; ``kind`` mirrors the enum case."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind

    @classmethod
    def binary_not_found(cls) -> "OllamaError":
        return cls("binaryNotFound", "Couldn't find the `ollama` binary. Install from ollama.com, or set its path in settings.")

    @classmethod
    def server_unreachable(cls) -> "OllamaError":
        return cls("serverUnreachable", "Couldn't reach the Ollama server on 127.0.0.1:11434.")

    @classmethod
    def model_not_installed(cls, tag: str) -> "OllamaError":
        return cls("modelNotInstalled", f"The selected Ollama model `{tag}` is not installed yet. Use Download model in the AI engine picker first, then ask again.")

    @classmethod
    def request_timed_out(cls, hint: str) -> "OllamaError":
        return cls("requestTimedOut", f"The model did not respond in time. {hint}")

    @classmethod
    def pull_failed(cls, s: str) -> "OllamaError":
        return cls("pullFailed", f"Model download failed: {s}")

    @classmethod
    def generate_failed(cls, s: str) -> "OllamaError":
        return cls("generateFailed", f"Generation failed: {s}")


@dataclass
class PullProgress:
    status: str
    completed: int
    total: int

    @property
    def fraction(self) -> float:
        return float(self.completed) / float(self.total) if self.total > 0 else 0.0


RETRY_SUFFIX = (
    "\n\nIMPORTANT: Your previous attempt produced no visible final answer. Reply now with a concise final "
    "answer only. Do not include <think> blocks, hidden reasoning, JSON, or markdown code fences."
)
RETRY_SYSTEM_SUFFIX = "\nReturn visible final text only. Do not emit <think> tags."
HINT_FIRST = "Try again once the model is warm, or choose a smaller installed model in the AI engine picker."
HINT_EMPTY_RETRY = "The model produced no visible answer after a retry. Restart Ollama or choose a smaller installed model."
HINT_TRANSIENT_RETRY = "Ollama stayed busy after a retry. Try a smaller model or restart Ollama from Settings."
NO_VISIBLE_ANSWER = ("Ollama returned no visible answer after both /api/generate and /api/chat retries. "
                     "Restart Ollama or choose a smaller/chat-tuned installed model.")
NO_MODEL_SELECTED = "No Ollama model is selected. Pick a model in the AI engine picker and try again."


def clean_model_text(raw: str) -> str:
    """Strip a ``<think>...</think>`` block (Swift ``cleanedModelText``)."""
    trimmed = raw.strip()
    if not trimmed:
        return ""
    start = trimmed.find("<think>")
    if start >= 0:
        end = trimmed.find("</think>", start + len("<think>"))
        if end >= 0:
            before = trimmed[:start]
            after = trimmed[end + len("</think>"):]
            return (before + "\n" + after).strip()
    return trimmed


def find_ollama_executable() -> Optional[str]:
    """Locate the ollama binary: PATH, then the Windows per-user install, then POSIX defaults."""
    found = shutil.which("ollama")
    if found:
        return found
    candidates: list[str] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Programs", "Ollama", "ollama.exe"))
    for env in ("ProgramFiles", "ProgramW6432"):
        pf = os.environ.get(env)
        if pf:
            candidates.append(os.path.join(pf, "Ollama", "ollama.exe"))
    if sys.platform != "win32":
        candidates += ["/usr/local/bin/ollama", "/opt/homebrew/bin/ollama", "/usr/bin/ollama",
                       str(Path.home() / ".ollama" / "bin" / "ollama")]
    for c in candidates:
        if os.path.isfile(c) and (sys.platform == "win32" or os.access(c, os.X_OK)):
            return c
    return None


# Transport: (method, url, body_or_None, timeout) -> (status, bytes).
Transport = Callable[[str, str, Optional[bytes], float], tuple[int, bytes]]

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _default_transport(method: str, url: str, body: Optional[bytes], timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class _TransientError(Exception):
    pass


def _is_transient(err: BaseException) -> bool:
    """Swift ``isTransientGenerationError``: timeouts / connection failures / 'server' text."""
    if isinstance(err, (socket.timeout, TimeoutError, ConnectionError, urllib.error.URLError, _TransientError)):
        return True
    if isinstance(err, OllamaError) and err.kind == "requestTimedOut":
        return True
    text = str(err).lower()
    return any(k in text for k in ("timed out", "timeout", "connection", "server"))


class OllamaClient:
    """Blocking Ollama REST client (port of Swift ``OllamaClient``).

    Thread-safe for concurrent calls (no shared mutable state other than
    ``models_directory`` which the UI may set).
    """

    def __init__(self, host: str = DEFAULT_HOST, models_directory: Optional[str] = None,
                 transport: Optional[Transport] = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.host = host.rstrip("/")
        self.models_directory = models_directory or self.resolve_models_directory()
        self._transport = transport or _default_transport
        self._sleep = sleep
        self._server_proc: Optional[subprocess.Popen] = None

    # -- paths -------------------------------------------------------------
    @staticmethod
    def resolve_models_directory() -> str:
        env = os.environ.get("OLLAMA_MODELS", "")
        if env:
            return os.path.expanduser(env)
        return str(Path.home() / ".ollama" / "models")

    @staticmethod
    def find_binary() -> Optional[str]:
        return find_ollama_executable()

    def _url(self, path: str) -> str:
        return f"{self.host}/{path}"

    # -- server lifecycle ------------------------------------------------------
    def is_server_running(self) -> bool:
        """True if ``/api/version`` answers 200 within 1.5 s."""
        try:
            status, _ = self._transport("GET", self._url("api/version"), None, 1.5)
            return status == 200
        except Exception:
            return False

    is_running = is_server_running

    def ensure_server(self) -> str:
        """Ensure a server is up, spawning ``ollama serve`` with OLLAMA_MODELS if needed."""
        if self.is_server_running():
            return (f"Using the Ollama server that's already running. New models download to *its* configured "
                    f"directory; to force {self.models_directory or 'a custom path'}, quit Ollama and let Lemmings "
                    f"start it, or set the OLLAMA_MODELS user environment variable.")
        binary = self.find_binary()
        if not binary:
            raise OllamaError.binary_not_found()
        env = dict(os.environ)
        if self.models_directory:
            try:
                os.makedirs(self.models_directory, exist_ok=True)
            except OSError:
                pass
            env["OLLAMA_MODELS"] = self.models_directory
        kwargs: dict[str, Any] = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        self._server_proc = subprocess.Popen([binary, "serve"], env=env, stdin=subprocess.DEVNULL,
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)
        for _ in range(24):
            if self.is_server_running():
                return f"Started Ollama with model directory: {self.models_directory or 'default'}."
            self._sleep(0.5)
        raise OllamaError.server_unreachable()

    # -- models --------------------------------------------------------------
    def installed_models(self) -> list[str]:
        try:
            status, data = self._transport("GET", self._url("api/tags"), None, 75)
            root = json.loads(data)
            return [m["name"] for m in root.get("models", []) if isinstance(m.get("name"), str)]
        except Exception:
            return []

    def is_installed(self, tag: str) -> bool:
        return any(n == tag or n.startswith(tag + ":") or tag.startswith(n) for n in self.installed_models())

    def pull(self, tag: str, on_progress: Callable[[PullProgress], None],
             stream_opener: Optional[Callable[[str, bytes], Any]] = None) -> None:
        """Download a model, streaming NDJSON progress from ``/api/pull`` (explicit only)."""
        self.ensure_server()
        body = json.dumps({"model": tag, "stream": True}).encode()
        if stream_opener is not None:
            lines = stream_opener(self._url("api/pull"), body)
            self._consume_pull(lines, on_progress)
            return
        req = urllib.request.Request(self._url("api/pull"), data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(req, timeout=60 * 60) as resp:
                self._consume_pull(resp, on_progress)
        except urllib.error.HTTPError as e:
            raise OllamaError.pull_failed(f"HTTP {e.code}") from e

    @staticmethod
    def _consume_pull(lines: Any, on_progress: Callable[[PullProgress], None]) -> None:
        for raw in lines:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("error"), str):
                raise OllamaError.pull_failed(obj["error"])
            status = obj.get("status") or ""
            on_progress(PullProgress(status, int(obj.get("completed") or 0), int(obj.get("total") or 0)))
            if status == "success":
                return

    # -- generate ------------------------------------------------------------
    def _prepare(self, model: str) -> None:
        selected = model.strip()
        if not selected:
            raise OllamaError.generate_failed(NO_MODEL_SELECTED)
        self.ensure_server()
        # Never silently pull from Chat/Agent generation.
        if not self.is_installed(selected):
            raise OllamaError.model_not_installed(selected)

    @staticmethod
    def generate_body(model: str, system: str, prompt: str, json_only: bool,
                      temperature: float, num_predict: int) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": model.strip(), "prompt": prompt, "system": system, "stream": False,
            "keep_alive": "10m", "options": {"temperature": temperature, "num_predict": num_predict},
        }
        if json_only:
            body["format"] = "json"
        return body

    @staticmethod
    def chat_body(model: str, system: str, prompt: str, temperature: float, num_predict: int) -> dict[str, Any]:
        return {
            "model": model.strip(),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "stream": False, "keep_alive": "10m",
            "options": {"temperature": temperature, "num_predict": num_predict},
        }

    def _post(self, path: str, body: dict[str, Any], timeout: float, hint: str) -> dict[str, Any]:
        try:
            status, data = self._transport("POST", self._url(path), json.dumps(body).encode(), timeout)
        except (socket.timeout, TimeoutError) as e:
            raise OllamaError.request_timed_out(hint) from e
        except urllib.error.URLError as e:
            if isinstance(e.reason, (socket.timeout, TimeoutError)):
                raise OllamaError.request_timed_out(hint) from e
            raise _TransientError(str(e.reason)) from e
        text = data.decode("utf-8", "replace")
        if status != 200:
            raise OllamaError.generate_failed(text or f"HTTP {status}")
        try:
            root = json.loads(data)
        except ValueError:
            raise OllamaError.generate_failed(text or "unparseable response")
        if not isinstance(root, dict):
            raise OllamaError.generate_failed(text or "unparseable response")
        err = root.get("error")
        if isinstance(err, str) and err:
            raise OllamaError.generate_failed(err)
        return root

    def _perform_generate(self, body: dict[str, Any], timeout: float, hint: str) -> str:
        root = self._post("api/generate", body, timeout, hint)
        text = root.get("response")
        if not isinstance(text, str):
            raise OllamaError.generate_failed("no response field")
        return clean_model_text(text)

    def _perform_chat(self, body: dict[str, Any], timeout: float, hint: str) -> str:
        root = self._post("api/chat", body, timeout, hint)
        msg = root.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), str):
            raise OllamaError.generate_failed(json.dumps(root) or "no chat message content")
        return clean_model_text(msg["content"])

    def _generate_response(self, model: str, system: str, prompt: str, json_only: bool,
                           temperature: float, timeout: float) -> str:
        self._prepare(model)
        selected = model.strip()
        body = self.generate_body(selected, system, prompt, json_only, temperature, 1200 if json_only else 700)
        try:
            first = self._perform_generate(body, timeout, HINT_FIRST)
            if first.strip() or json_only:
                return first
            retry_body = self.chat_body(selected, system + RETRY_SYSTEM_SUFFIX, prompt + RETRY_SUFFIX,
                                        min(temperature, 0.4), 900)
            second = self._perform_chat(retry_body, max(timeout, 180), HINT_EMPTY_RETRY)
            if not second.strip():
                raise OllamaError.generate_failed(NO_VISIBLE_ANSWER)
            return second
        except Exception as err:
            if not _is_transient(err):
                raise
            self._sleep(1.25)
            self.ensure_server()
            try:
                return self._perform_generate(body, max(timeout, 180), HINT_TRANSIENT_RETRY)
            except _TransientError as e2:
                raise OllamaError.generate_failed(str(e2)) from e2

    def generate(self, model: str, system: str, prompt: str) -> str:
        """Plain-text completion (temperature 0.7, timeout 180 s). Blocking."""
        return self._generate_response(model, system, prompt, False, 0.7, 180)

    def generate_json(self, model: str, system: str, prompt: str) -> str:
        """Single JSON object completion (``format: json``, temperature 0.6, timeout 240 s). Blocking."""
        return self._generate_response(model, system, prompt, True, 0.6, 240)
