"""Unified LLM backend (port of ``Generative/LLM.swift``).

One small surface the sound-agent, AI producer and general chat share, so
"the model the user selected" (Claude API key or local Ollama) drives every
AI feature uniformly. Offline raises :class:`LLMError` so callers can fall
back to deterministic logic.

All calls are BLOCKING; UI callers must run them on a worker thread.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:  # pragma: no cover
    from .ollama import OllamaClient

#: Claude model id. Matches the Swift reference; override at runtime if needed
#: (e.g. ``lemmingsstudio.ai.llm.CLAUDE_MODEL = "..."``).
CLAUDE_MODEL: str = "claude-sonnet-4-6"
CLAUDE_URL: str = "https://api.anthropic.com/v1/messages"
CLAUDE_API_VERSION: str = "2023-06-01"
CLAUDE_MAX_TOKENS: int = 1500
CLAUDE_TIMEOUT_S: float = 180.0
JSON_ONLY_SUFFIX: str = "\nReply with ONLY a single JSON object. No prose, no code fences."


class LLMError(Exception):
    """Port of Swift ``LLMError`` (.offline / .badResponse)."""

    def __init__(self, message: str, *, offline: bool = False) -> None:
        super().__init__(message)
        self.offline = offline

    @classmethod
    def offline_error(cls) -> "LLMError":
        return cls("No AI backend selected.", offline=True)

    @classmethod
    def bad_response(cls, detail: str) -> "LLMError":
        return cls(f"Model response error: {detail}")


@dataclass
class LLMBackend:
    """Port of Swift ``enum LLMBackend`` (offline / claude(apiKey) / ollama(client, model))."""

    kind: str = "offline"  # "offline" | "claude" | "ollama"
    api_key: str = ""
    client: Optional["OllamaClient"] = None
    model: str = ""

    @classmethod
    def offline(cls) -> "LLMBackend":
        return cls("offline")

    @classmethod
    def claude(cls, api_key: str) -> "LLMBackend":
        return cls("claude", api_key=api_key)

    @classmethod
    def ollama(cls, client: "OllamaClient", model: str) -> "LLMBackend":
        return cls("ollama", client=client, model=model)

    @property
    def is_offline(self) -> bool:
        return self.kind == "offline"

    @property
    def label(self) -> str:
        if self.kind == "claude":
            return "Claude API"
        if self.kind == "ollama":
            return f"Ollama ({self.model})"
        return "Offline"


class LLMClient:
    """Port of Swift ``LLMClient``. ``complete`` is blocking."""

    def __init__(self, backend: LLMBackend) -> None:
        self.backend = backend

    def complete(self, system: str, user: str, json_only: bool) -> str:
        """Complete a prompt. ``json_only`` nudges the backend toward a single JSON object."""
        b = self.backend
        if b.kind == "ollama" and b.client is not None:
            if json_only:
                return b.client.generate_json(b.model, system, user)
            return b.client.generate(b.model, system, user)
        if b.kind == "claude":
            return self._claude(b.api_key, system, user, json_only)
        raise LLMError.offline_error()

    @staticmethod
    def claude_request_body(system: str, user: str, json_only: bool) -> dict[str, Any]:
        sys_prompt = system + JSON_ONLY_SUFFIX if json_only else system
        return {
            "model": CLAUDE_MODEL,
            "max_tokens": CLAUDE_MAX_TOKENS,
            "system": sys_prompt,
            "messages": [{"role": "user", "content": user}],
        }

    def _claude(self, api_key: str, system: str, user: str, json_only: bool) -> str:
        body = json.dumps(self.claude_request_body(system, user, json_only)).encode("utf-8")
        req = urllib.request.Request(CLAUDE_URL, data=body, method="POST")
        req.add_header("x-api-key", api_key)
        req.add_header("anthropic-version", CLAUDE_API_VERSION)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=CLAUDE_TIMEOUT_S) as resp:
                data = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            raw = e.read()
            raise LLMError.bad_response(raw.decode("utf-8", "replace") or f"HTTP {e.code}") from e
        except (urllib.error.URLError, OSError) as e:
            raise LLMError.bad_response(str(e)) from e
        text = data.decode("utf-8", "replace")
        if status != 200:
            raise LLMError.bad_response(text or f"HTTP {status}")
        return self.parse_claude_response(data)

    @staticmethod
    def parse_claude_response(data: bytes) -> str:
        try:
            root = json.loads(data)
            for item in root.get("content", []):
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    return item["text"]
        except (ValueError, AttributeError):
            pass
        raise LLMError.bad_response(data.decode("utf-8", "replace") or "unparseable")
