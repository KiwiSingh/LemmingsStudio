"""General chat (port of App.swift runGeneralChat / currentChatBackend)."""
from __future__ import annotations

from lemmingsstudio.ai import chat as C
from lemmingsstudio.ai.llm import LLMBackend, LLMError
from lemmingsstudio.core.model import InstrumentKind, Project, Track


class FakeClient:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def complete(self, system, user, json_only):
        self.calls.append((system, user, json_only))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def test_initial_log_and_constants():
    log = C.initial_chat_log()
    assert len(log) == 1 and log[0].role == "AI" and log[0].text == C.CHAT_INTRO_TEXT
    assert C.CHAT_SYSTEM_PROMPT.startswith("You are the general music-production chat assistant inside LemmingsStudio.")
    assert C.CHAT_SYSTEM_PROMPT.endswith("this chat is for normal conversation and guidance.")


def test_recent_lines_last_ten():
    log = [C.ChatMessage("You" if i % 2 else "AI", f"m{i}") for i in range(15)]
    lines = C.recent_chat_lines(log).split("\n")
    assert len(lines) == 10 and lines[0] == "You: m5" and lines[-1] == "AI: m14"


def test_message_builder_excludes_placeholder():
    project = Project()
    project.tracks.append(Track("Lead", InstrumentKind.analog))
    log = [C.ChatMessage("You", f"q{i}") for i in range(12)]
    client = FakeClient("  Use a high-pass at 30 Hz.  ")
    reply = C.run_general_chat(log, "  how do I mix kick?  ", LLMBackend.claude("k"), project, client=client)
    assert reply == "Use a high-pass at 30 Hz."
    system, user, json_only = client.calls[0]
    assert system == C.CHAT_SYSTEM_PROMPT and json_only is False
    assert "Thinking…" not in user
    assert user.startswith("CURRENT PROJECT SNAPSHOT:\ntempo=124 key=0 scale=Major (Ionian) bars=32\ntrack \"Lead\"")
    recent = user.split("RECENT CHAT:\n")[1].split("\n\nUSER QUESTION:\n")[0].split("\n")
    assert len(recent) == 10 and recent[0] == "You: q3" and recent[-1] == "You: how do I mix kick?"
    assert user.endswith("USER QUESTION:\nhow do I mix kick?")
    # placeholder replaced in-place
    assert log[-2].role == "You" and log[-1].role == "AI" and log[-1].text == reply
    assert all(m.text != C.CHAT_THINKING_TEXT for m in log)


def test_offline_empty_and_error():
    log = C.initial_chat_log()
    assert C.run_general_chat(log, "   ", LLMBackend.claude("k")) == ""
    assert len(log) == 1
    assert C.run_general_chat(log, "hi", LLMBackend.offline()) == C.CHAT_OFFLINE_TEXT
    assert [m.text for m in log[-2:]] == ["hi", C.CHAT_OFFLINE_TEXT]
    r = C.run_general_chat(log, "hi", LLMBackend.claude("k"), client=FakeClient("   "))
    assert r == C.CHAT_EMPTY_REPLY_TEXT
    r = C.run_general_chat(log, "hi", LLMBackend.claude("k"), client=FakeClient(LLMError("HTTP 401")))
    assert r == "⚠️ HTTP 401" and log[-1].text == r
    assert "(no project open)" in C.prepare_chat_request(log, "x")[1]


def test_current_chat_backend():
    assert C.current_chat_backend("Claude API", "  ").is_offline
    b = C.current_chat_backend("Claude API", " sk-1 ")
    assert b.kind == "claude" and b.api_key == "sk-1"
    client = object()
    o = C.current_chat_backend("Local (Ollama)", ollama_client=client, default_chat_tag=lambda: "qwen3:4b")
    assert o.kind == "ollama" and o.model == "qwen3:4b" and o.client is client
    o2 = C.current_chat_backend("Local (Ollama)", ollama_client=client, chat_model_tag="llama3:8b")
    assert o2.model == "llama3:8b"
