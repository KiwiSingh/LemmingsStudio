"""Tests for ai/llm.py and ai/ollama.py with a fake HTTP transport (no network)."""
from __future__ import annotations

import json
import socket

import pytest

from lemmingsstudio.ai import llm
from lemmingsstudio.ai.llm import LLMBackend, LLMClient, LLMError
from lemmingsstudio.ai.ollama import (
    RETRY_SUFFIX, OllamaCatalog, OllamaChatCatalog, OllamaClient, OllamaError, PullProgress, clean_model_text,
)

GB = 1_073_741_824


def test_catalog_recommendations():
    assert OllamaCatalog.recommended(8 * GB).tag.endswith(":2b")
    assert OllamaCatalog.recommended(16 * GB).tag.endswith(":4b")
    assert OllamaCatalog.recommended(24 * GB).tag.endswith(":8b")
    assert OllamaCatalog.recommended(64 * GB).tag.endswith(":30b")
    assert OllamaCatalog.recommended(2 * GB).tag.endswith(":2b")
    assert OllamaChatCatalog.recommended(4 * GB).tag == "qwen3:1.7b"
    assert OllamaChatCatalog.recommended(8 * GB).tag == "qwen3:4b"
    assert OllamaChatCatalog.recommended(16 * GB).tag == "qwen3:8b"
    assert OllamaChatCatalog.recommended(32 * GB).tag == "qwen3:14b"


def test_clean_model_text():
    assert clean_model_text("<think>hmm</think>\nHello") == "Hello"
    assert clean_model_text("  <think>only</think> ") == ""
    assert clean_model_text("plain") == "plain"


def test_backend_labels():
    assert LLMBackend.offline().is_offline and LLMBackend.offline().label == "Offline"
    assert LLMBackend.claude("k").label == "Claude API"
    assert LLMBackend.ollama(None, "qwen3:8b").label == "Ollama (qwen3:8b)"
    with pytest.raises(LLMError) as e:
        LLMClient(LLMBackend.offline()).complete("s", "u", False)
    assert e.value.offline and str(e.value) == "No AI backend selected."


def test_claude_body_and_parse(monkeypatch):
    body = LLMClient.claude_request_body("SYS", "hi", True)
    assert body["model"] == llm.CLAUDE_MODEL and body["max_tokens"] == 1500
    assert body["system"].endswith("Reply with ONLY a single JSON object. No prose, no code fences.")
    data = json.dumps({"content": [{"type": "tool_use"}, {"type": "text", "text": "ok"}]}).encode()
    assert LLMClient.parse_claude_response(data) == "ok"
    with pytest.raises(LLMError, match="Model response error"):
        LLMClient.parse_claude_response(b"{}")


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes  # path -> list of responses (status, obj|bytes|Exception)
        self.calls = []

    def __call__(self, method, url, body, timeout):
        path = url.split("11434/", 1)[1]
        self.calls.append((method, path, json.loads(body) if body else None, timeout))
        queue = self.routes[path]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        status, payload = item
        return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()


def _client(routes):
    t = FakeTransport(routes)
    return OllamaClient(models_directory="/tmp/none", transport=t, sleep=lambda s: None), t


BASE = {"api/version": [(200, {"version": "0.9"})], "api/tags": [(200, {"models": [{"name": "qwen3:8b"}]})]}


def test_generate_json_request_shape():
    c, t = _client({**BASE, "api/generate": [(200, {"response": '{"a":1}'})]})
    assert c.generate_json("qwen3:8b", "S", "P") == '{"a":1}'
    gen = [x for x in t.calls if x[1] == "api/generate"][0]
    body = gen[2]
    assert body["format"] == "json" and body["keep_alive"] == "10m" and body["stream"] is False
    assert body["options"] == {"temperature": 0.6, "num_predict": 1200}
    assert gen[3] == 240


def test_generate_empty_then_chat_retry():
    c, t = _client({**BASE, "api/generate": [(200, {"response": "<think>x</think>"})],
                    "api/chat": [(200, {"message": {"content": "Final answer"}})]})
    assert c.generate("qwen3:8b", "S", "P") == "Final answer"
    chat = [x for x in t.calls if x[1] == "api/chat"][0][2]
    assert chat["messages"][1]["content"] == "P" + RETRY_SUFFIX
    assert chat["messages"][0]["content"].endswith("Do not emit <think> tags.")
    assert chat["options"] == {"temperature": 0.4, "num_predict": 900}


def test_generate_both_empty_fails():
    c, _ = _client({**BASE, "api/generate": [(200, {"response": ""})], "api/chat": [(200, {"message": {"content": ""}})]})
    with pytest.raises(OllamaError, match="no visible answer after both"):
        c.generate("qwen3:8b", "S", "P")


def test_transient_retry():
    c, t = _client({**BASE, "api/generate": [socket.timeout("timed out"), (200, {"response": "ok"})]})
    assert c.generate("qwen3:8b", "S", "P") == "ok"
    timeouts = [x[3] for x in t.calls if x[1] == "api/generate"]
    assert timeouts == [180, 180]


def test_model_not_installed_never_pulls():
    c, t = _client({**BASE, "api/generate": [(200, {"response": "x"})]})
    with pytest.raises(OllamaError) as e:
        c.generate("other:1b", "S", "P")
    assert e.value.kind == "modelNotInstalled"
    assert "Use Download model in the AI engine picker first" in str(e.value)
    assert not any(x[1] in ("api/pull", "api/generate") for x in t.calls)


def test_empty_model_name():
    c, _ = _client(BASE)
    with pytest.raises(OllamaError, match="No Ollama model is selected"):
        c.generate("  ", "S", "P")


def test_http_error_body_surfaced():
    c, _ = _client({**BASE, "api/generate": [(500, b"model crashed")]})
    with pytest.raises(OllamaError, match="Generation failed: model crashed"):
        c.generate("qwen3:8b", "S", "P")


def test_pull_progress_stream():
    c, _ = _client(BASE)
    lines = [b'{"status":"pulling manifest"}\n', b'{"status":"downloading","completed":5,"total":10}\n',
             b'garbage\n', b'{"status":"success"}\n', b'{"status":"never"}\n']
    seen: list[PullProgress] = []
    c.pull("qwen3:8b", seen.append, stream_opener=lambda url, body: iter(lines))
    assert [p.status for p in seen] == ["pulling manifest", "downloading", "success"]
    assert seen[1].fraction == 0.5
    with pytest.raises(OllamaError, match="Model download failed: nope"):
        c.pull("x", lambda p: None, stream_opener=lambda u, b: iter([b'{"error":"nope"}']))


def test_is_installed_loose_match():
    c, _ = _client({**BASE, "api/tags": [(200, {"models": [{"name": "qwen3:8b"}, {"name": "llama3:latest"}]})]})
    assert c.is_installed("qwen3:8b") and c.is_installed("llama3")
    assert not c.is_installed("mistral")


def test_llmclient_routes_to_ollama():
    c, _ = _client({**BASE, "api/generate": [(200, {"response": "hey"})]})
    assert LLMClient(LLMBackend.ollama(c, "qwen3:8b")).complete("s", "u", False) == "hey"
