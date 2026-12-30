"""General music-production chat.

Port of App.swift ``runGeneralChat`` (~1977-2035), ``currentChatBackend``
(~1038), ``struct GeneralChatMessage`` (~30) and the ``generalChatLog`` intro
message (~685).

Pure builders (:func:`build_chat_user_prompt`, :func:`recent_chat_lines`) are
separated from the blocking :func:`run_general_chat` so the UI can run the LLM
call on a worker thread.

Intentional change vs Swift: Swift appends the ``"Thinking…"`` placeholder to
the log *before* it builds the RECENT CHAT history, so the placeholder leaked
into the prompt. Here history is built first.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..core.model import Project
from .llm import LLMBackend, LLMClient
from .producer import project_summary

CHAT_INTRO_TEXT = ("Ask me general production questions, key/mashup planning, arrangement ideas, mixing notes, "
                   "or LemmingsStudio workflow help.")
CHAT_OFFLINE_TEXT = "Pick Local Ollama, or enter a Claude API key, then ask again."
CHAT_THINKING_TEXT = "Thinking…"
CHAT_EMPTY_REPLY_TEXT = "⚠️ The model returned an empty response."
CHAT_HISTORY_LIMIT = 10
NO_PROJECT_CONTEXT = "(no project open)"

CHAT_SYSTEM_PROMPT = """You are the general music-production chat assistant inside LemmingsStudio. Answer conversationally,
practically, and with enough technical detail to be useful in a real studio session. You may help with
music theory, harmony, chord progressions, synthesis, sound design, plugin choices, MIDI, recording,
arrangement, mixing, mastering, acoustics, loudness, workflow, troubleshooting, and production history.
Ask for missing context only when it materially changes the recommendation. Prefer actionable settings,
ranges, signal-chain order, and listening tests over vague advice. Do not emit project-edit JSON unless
the user explicitly asks to modify the project; this chat is for normal conversation and guidance."""

#: Swift ``AIBackendChoice`` raw values.
AI_BACKEND_CLAUDE = "Claude API"
AI_BACKEND_OLLAMA = "Local (Ollama)"


@dataclass
class ChatMessage:
    """Port of ``GeneralChatMessage`` (role is ``"You"`` or ``"AI"``)."""

    role: str
    text: str
    id: uuid.UUID = field(default_factory=uuid.uuid4)


def initial_chat_log() -> list[ChatMessage]:
    """The default ``generalChatLog`` (one AI intro message)."""
    return [ChatMessage("AI", CHAT_INTRO_TEXT)]


def recent_chat_lines(log: list[ChatMessage], limit: int = CHAT_HISTORY_LIMIT) -> str:
    """``generalChatLog.suffix(10).map { "role: text" }.joined("\\n")``."""
    tail = log[-limit:] if limit > 0 else []
    return "\n".join(f"{m.role}: {m.text}" for m in tail)


def build_chat_user_prompt(question: str, recent: str, project_context: str) -> str:
    """The user message sent to the LLM (verbatim Swift layout)."""
    return (f"CURRENT PROJECT SNAPSHOT:\n{project_context}\n\n"
            f"RECENT CHAT:\n{recent}\n\n"
            f"USER QUESTION:\n{question}")


def chat_error_text(error: BaseException) -> str:
    """``"⚠️ \\(error.localizedDescription)"``."""
    return f"⚠️ {error}"


def current_chat_backend(ai_backend: str, claude_api_key: str = "", *,
                         ollama_client: Any = None, chat_model_tag: str = "",
                         default_chat_tag: Optional[Callable[[], str]] = None) -> LLMBackend:
    """Port of ``currentChatBackend``: General Chat uses the chat-tuned Ollama model.

    ``ai_backend`` is the ``AIBackendChoice`` raw value. Persisting a defaulted
    tag (Swift writes ``ollamaChatModelTag`` to UserDefaults) is left to the caller.
    ``ollama_client`` / ``default_chat_tag`` are injectable; otherwise they are
    resolved lazily from :mod:`lemmingsstudio.ai.ollama`.
    """
    if ai_backend == AI_BACKEND_CLAUDE:
        key = claude_api_key.strip()
        return LLMBackend.claude(key) if key else LLMBackend.offline()
    tag = chat_model_tag.strip()
    if not tag:
        tag = default_chat_tag() if default_chat_tag is not None else _default_chat_tag()
    client = ollama_client
    if client is None:
        from . import ollama as _ollama  # type: ignore[attr-defined]

        client = _ollama.OllamaClient()
    return LLMBackend.ollama(client, tag)


#: Fallback when the Ollama catalog module is unavailable (Swift's 16-32 GB pick).
FALLBACK_CHAT_TAG = "qwen3:8b"


def _default_chat_tag() -> str:
    """``OllamaChatCatalog.recommendedForThisMac.tag`` resolved defensively."""
    try:
        from . import ollama as _ollama  # type: ignore[attr-defined]
    except ImportError:
        return FALLBACK_CHAT_TAG
    catalog = getattr(_ollama, "OllamaChatCatalog", None)
    for name in ("recommended_for_this_machine", "recommended_for_this_mac", "recommended_for_this_pc"):
        rec = getattr(catalog, name, None)
        if rec is None:
            continue
        model = rec() if callable(rec) else rec
        tag = getattr(model, "tag", None)
        if isinstance(tag, str) and tag:
            return tag
    return FALLBACK_CHAT_TAG


def prepare_chat_request(log: list[ChatMessage], prompt: str,
                         project: Optional[Project] = None) -> Optional[tuple[str, str]]:
    """Pure: ``(system, user)`` for ``prompt`` given the log *including* the new user line.

    Returns None for an empty prompt.
    """
    trimmed = prompt.strip()
    if not trimmed:
        return None
    context = project_summary(project) if project is not None else NO_PROJECT_CONTEXT
    return CHAT_SYSTEM_PROMPT, build_chat_user_prompt(trimmed, recent_chat_lines(log), context)


def run_general_chat(log: list[ChatMessage], prompt: str, backend: LLMBackend,
                     project: Optional[Project] = None, *, client: Any = None) -> str:
    """Blocking port of ``runGeneralChat``. Mutates ``log`` and returns the AI reply text.

    Appends ``You: <prompt>``; if offline appends the pick-a-backend message;
    otherwise appends a ``Thinking…`` placeholder (after building the prompt)
    and replaces it with the reply or a ``⚠️`` error. Empty prompt -> ``""``, log untouched.
    Not thread-safe: a UI should call :func:`prepare_chat_request` and mutate
    its log on the UI thread instead if the log is shared.
    """
    trimmed = prompt.strip()
    if not trimmed:
        return ""
    log.append(ChatMessage("You", trimmed))
    if backend.is_offline:
        log.append(ChatMessage("AI", CHAT_OFFLINE_TEXT))
        return CHAT_OFFLINE_TEXT
    request = prepare_chat_request(log, trimmed, project)
    assert request is not None
    system, user = request
    pending = ChatMessage("AI", CHAT_THINKING_TEXT)
    log.append(pending)
    try:
        text = (client or LLMClient(backend)).complete(system, user, False)
        clean = (text or "").strip()
        reply = clean if clean else CHAT_EMPTY_REPLY_TEXT
    except Exception as e:  # Swift catches every error here
        reply = chat_error_text(e)
    _replace_pending(log, pending.id, reply)
    return reply


def _replace_pending(log: list[ChatMessage], pending_id: uuid.UUID, text: str) -> None:
    for m in log:
        if m.id == pending_id:
            m.text = text
            return
    log.append(ChatMessage("AI", text))
