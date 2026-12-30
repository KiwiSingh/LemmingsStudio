"""Tests for lemmingsstudio.integrations.splice_mcp (no network: fake transport)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pytest

from lemmingsstudio.integrations.splice_mcp import (
    MCPHTTPClient,
    MCPTool,
    SpliceAccountSnapshot,
    SpliceAuthRequired,
    SpliceBadResponse,
    SpliceClient,
    SpliceDownloadUnavailable,
    SpliceError,
    SpliceNoDownloadTool,
    SpliceNoSearchTool,
    SpliceOfficialMCP,
    SpliceSample,
)

UUID = "3f2a9c1e-8b7d-4e6f-a5c4-1b2c3d4e5f60"
UUID_UNDASHED = UUID.replace("-", "")
UUID2 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"

# Realistic schemas modelled on Splice's remote MCP tools.
DESCRIBE = MCPTool("describe_a_sound", "Search the Splice sample catalog by describing a sound.", {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "type": {"type": "string", "enum": ["loop", "oneshot"]},
        "bpm_min": {"type": "integer"},
        "bpm_max": {"type": "integer"},
        "limit": {"type": "integer"},
    },
    "required": ["description"],
})
DOWNLOAD = MCPTool("download_asset", "Download a Splice sample asset (uses credits).", {
    "type": "object",
    "properties": {"asset_uuid": {"type": "string"}, "download_path": {"type": "string"}},
    "required": ["asset_uuid"],
})
CREDITS = MCPTool("get_credit_balance", "Returns the user's credit balance and plan.", {"type": "object", "properties": {}})
STACKS = MCPTool("create_stack", "Generate a Splice stack from a sample", {"type": "object", "properties": {}})
ALL_TOOLS = [STACKS, DOWNLOAD, CREDITS, DESCRIBE]


class FakeTransport:
    """Records calls; ``handler(method, url, headers, body_json) -> (status, headers, bytes)``."""

    def __init__(self, handler: Callable[..., tuple[int, dict, bytes]]):
        self.handler = handler
        self.calls: list[tuple[str, str, dict, Any]] = []

    def __call__(self, method, url, headers, body, timeout):
        parsed = json.loads(body) if body else None
        self.calls.append((method, url, dict(headers), parsed))
        return self.handler(method, url, dict(headers), parsed)

    def rpc_calls(self, method: str) -> list[dict]:
        return [c[3] for c in self.calls if c[3] and c[3].get("method") == method]


def tool_json(t: MCPTool) -> dict:
    return {"name": t.name, "description": t.description, "inputSchema": dict(t.input_schema)}


def text_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}]}


def mcp_server(tools: list[MCPTool], on_call: Callable[[str, dict], Any],
               files: dict[str, bytes] | None = None, sse: bool = False) -> FakeTransport:
    files = files or {}

    def handler(method, url, headers, body):
        if method == "GET":
            if url in files:
                return 200, {}, files[url]
            return 404, {}, b"nope"
        rid = body.get("id")
        m = body["method"]
        if m == "initialize":
            result: Any = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                           "serverInfo": {"name": "splice"}}
        elif m == "notifications/initialized":
            return 202, {}, b""
        elif m == "tools/list":
            result = {"tools": [tool_json(t) for t in tools]}
        elif m == "tools/call":
            result = on_call(body["params"]["name"], body["params"]["arguments"])
        else:
            raise AssertionError(m)
        payload = json.dumps({"jsonrpc": "2.0", "id": rid, "result": result})
        if sse:
            return 200, {"Content-Type": "text/event-stream", "Mcp-Session-Id": "sess-1"}, \
                f"event: message\ndata: {payload}\n\n".encode()
        return 200, {"content-type": "application/json", "mcp-session-id": "sess-1"}, payload.encode()

    return FakeTransport(handler)


MARKDOWN = f"""Here are 2 samples for "dark trap kick":

### 1. Kick_Dark_808.wav
**Pack:** Trap Essentials by Cr2 · one-shot
**BPM:** 140 | **Duration:** 0:02 | **Type:** oneshot
**Key:** F minor
**Tags:** drums, #trap, 808
**Asset UUID:** {UUID}
**Link:** https://splice.com/sounds/sample/{UUID_UNDASHED}/kick-dark-808

### 2. Vocal Chop Loop.wav
Sample Tools by Cr2 · loop
- **BPM:** 128
- **Duration:** 1:05
- **Preview:** https://cdn.splice.com/previews/abc.mp3
"""


# ---------------------------------------------------------------------------
# Markdown + UUID parsing
# ---------------------------------------------------------------------------

def test_markdown_result_parser():
    samples = SpliceClient.samples_from_markdown_summary(MARKDOWN)
    assert len(samples) == 2
    a, b = samples
    assert a.name == "Kick_Dark_808.wav"
    # Swift splits "Pack:" values only on " by ", so the "· one-shot" suffix stays on the creator.
    assert a.pack_name == "Trap Essentials" and a.creator_name == "Cr2 · one-shot"
    assert a.bpm == 140 and a.duration_seconds == 2.0 and a.sound_type == "oneshot"
    assert a.key == "F minor"
    assert a.tags == ("drums", "trap", "808")
    assert a.id == UUID and a.raw["asset_uuid"] == UUID
    assert a.page_url == f"https://splice.com/sounds/sample/{UUID_UNDASHED}/kick-dark-808"
    assert a.subtitle == "Trap Essentials · Cr2 · one-shot · oneshot"
    assert a.duration_text == "0:02"

    assert b.name == "Vocal Chop Loop.wav"
    assert b.pack_name == "Sample Tools" and b.creator_name == "Cr2" and b.sound_type == "loop"
    assert b.bpm == 128 and b.duration_seconds == 65.0
    assert b.preview_url == "https://cdn.splice.com/previews/abc.mp3"
    assert b.duration_text == "1:05"


def test_markdown_asset_uuid_label_with_page_url_is_not_passed_as_uuid():
    text = f"### 1. Snare Crack.wav\n**Asset UUID:** https://splice.com/sounds/sample/{UUID_UNDASHED}/snare\n"
    [s] = SpliceClient.samples_from_markdown_summary(text)
    assert s.raw["asset_uuid"] == UUID
    assert s.page_url.startswith("https://splice.com/sounds/sample/")


def test_markdown_metadata_lines_never_become_cards():
    text = "BPM: 128 | Duration: 0:15\nLink: https://splice.com/sounds/x\n"
    samples = SpliceClient.samples_from_text(text)
    assert all(not s.name.startswith("BPM") for s in samples)


def test_cleaned_markdown_line_strips_bold_before_bullet():
    assert SpliceClient.cleaned_markdown_line("- **Asset UUID:** abc") == "Asset UUID: abc"
    assert SpliceClient.cleaned_markdown_line("### 2. Foo.wav") == "2. Foo.wav"


def test_uuid_extraction_from_urls_and_html():
    f = SpliceSample.asset_uuid_from_splice_url
    assert f(f"https://splice.com/sounds/sample/{UUID_UNDASHED}/slug") == UUID
    assert f(f"https://splice.com/sounds/s?asset_uuid={UUID.upper()}") == UUID
    assert f(f"https://example.com/x/{UUID}") == UUID
    assert f("https://splice.com/sounds/packs/foo") is None

    html = ('<script>window.__BUILD__="11111111-2222-3333-4444-555555555555"</script>'
            f'<div data-asset-uuid="{UUID}"></div>')
    assert SpliceSample.asset_uuid_from_splice_page_html(html) == UUID
    # Quoted JSON keys ("asset_uuid": ...) are not matched by Swift's high-signal regexes either.
    html = f'{{"asset_uuid": "{UUID}"}}'
    assert SpliceSample.asset_uuid_from_splice_page_html(html) is None
    # Random build UUID alone is never promoted.
    assert SpliceSample.asset_uuid_from_splice_page_html(
        '<script>build="11111111-2222-3333-4444-555555555555"</script>') is None
    assert SpliceSample.asset_uuid_from_splice_page_html(f'<a href="/sounds/{UUID_UNDASHED}?x=1">') == UUID
    assert SpliceSample.asset_uuid_from_splice_page_html(
        "", preferred_page_url=f"https://splice.com/sounds/sample/{UUID}/x") == UUID


def test_preview_audio_url_from_html():
    html = '<meta property="og:audio" content="https://a.splice.com/p.mp3?x=1&amp;y=2">'
    assert SpliceSample.preview_audio_url_from_splice_page_html(html) == "https://a.splice.com/p.mp3?x=1&y=2"
    assert SpliceSample.preview_audio_url_from_splice_page_html('<audio src="blob:abc">') is None
    assert SpliceSample.preview_audio_url_from_splice_page_html('{"previewUrl": "https://x.io/a.ogg"}') == "https://x.io/a.ogg"


def test_hidden_asset_uuid_and_with_page_url():
    s = SpliceSample(id="card-1", name="Kick", page_url=f"https://splice.com/sounds/sample/{UUID}/kick")
    assert s.hidden_asset_uuid == UUID
    t = s.with_hidden_asset_uuid_from_page_url
    assert t.id == UUID and t.raw["asset_uuid"] == UUID and t.raw["page_url"] == s.page_url
    assert s.with_preview_url("https://p/x.mp3").raw["preview_url"] == "https://p/x.mp3"


# ---------------------------------------------------------------------------
# Tool scoring / argument mapping
# ---------------------------------------------------------------------------

def test_tool_scoring():
    assert SpliceClient.best_search_tool(ALL_TOOLS).name == "describe_a_sound"
    assert SpliceClient.best_download_tool(ALL_TOOLS).name == "download_asset"
    assert SpliceClient.best_account_tool(ALL_TOOLS).name == "get_credit_balance"
    assert SpliceClient.best_search_tool([CREDITS]) is None
    assert SpliceClient.tool_requires_asset_uuid(DOWNLOAD)
    assert not SpliceClient.tool_requires_asset_uuid(DESCRIBE)
    assert DOWNLOAD.property_names == ["asset_uuid", "download_path"]


def test_argument_mapping_search():
    args = SpliceClient.arguments(DESCRIBE, query="dark kick", limit=12, sample_type="loop", bpm_min=120, bpm_max=140)
    assert args == {"description": "dark kick", "limit": 12, "type": "loop", "bpm_min": 120, "bpm_max": 140}
    bare = MCPTool("search", "", {"properties": {"Q": {}}})
    assert SpliceClient.arguments(bare, query="x", limit=5, sample_type="loop") == {"Q": "x"}
    assert SpliceClient.arguments(MCPTool("s", "", {}), query="x") == {"query": "x"}


def test_argument_mapping_download(tmp_path):
    s = SpliceSample(id="c", name="Kick", page_url=f"https://splice.com/sounds/sample/{UUID}/kick")
    args = SpliceClient.arguments(DOWNLOAD, sample=s, directory=tmp_path)
    assert args == {"asset_uuid": UUID, "download_path": str(tmp_path)}
    tool = MCPTool("dl", "", {"properties": {"sampleId": {}, "title": {}, "url": {}, "asset_url": {}}})
    args = SpliceClient.arguments(tool, sample=s)
    assert args == {"sampleId": UUID, "title": "Kick", "url": s.page_url}  # never asset_url


# ---------------------------------------------------------------------------
# Structured result parsing / account
# ---------------------------------------------------------------------------

def test_structured_result_parsing_recursive_and_dedup():
    result = {"structuredContent": {"results": [
        {"uuid": UUID, "name": "Bass Loop", "bpm": 120.4, "key": "C", "preview_url": "https://cdn/x.mp3",
         "pack": "Pack A", "tags": ["bass", "house"], "duration": "3.5", "type": "loop"},
        {"id": UUID2, "title": "Hat", "tempo": "128", "waveform_url": "https://w/x.png", "tags": "a, b"},
        {"uuid": UUID, "name": "Bass Loop"},
    ]}}
    samples = SpliceClient.samples_from_tool_result(result)
    assert [s.name for s in samples] == ["Bass Loop", "Hat"]
    a, b = samples
    assert a.id == UUID and a.bpm == 120 and a.duration_seconds == 3.5 and a.tags == ("bass", "house")
    assert a.raw["asset_uuid"] == UUID and a.raw["bpm"] == "120.4"
    assert b.bpm == 128 and b.tags == ("a", "b") and b.raw["asset_uuid"] == UUID2


def test_json_embedded_in_text_block():
    result = text_result('Results: [{"name": "Snare", "asset_id": "%s"}] done' % UUID_UNDASHED)
    [s] = SpliceClient.samples_from_tool_result(result)
    assert s.name == "Snare" and s.raw["asset_uuid"] == UUID


def test_account_snapshot_hides_sensitive_fields():
    snap = SpliceClient.account_snapshot_from_tool_result(
        {"email": "me@x.com", "username": "me", "credits": 42, "plan": "Sounds+",
         "downloads_remaining": 7, "download_limit": 10}, "get_credit_balance")
    assert snap.credits_text == "Credits: 42"
    assert snap.downloads_text == "Downloads left today: 7/10"
    assert snap.plan_text == "Plan: Sounds+"
    assert snap.display_text == "Credits: 42 • Downloads left today: 7/10 • Plan: Sounds+"
    assert "me@x.com" not in snap.display_text
    empty = SpliceClient.account_snapshot_from_tool_result({"email": "x"}, "me")
    assert empty.display_text == empty.status_text and "did not expose" in empty.status_text
    assert SpliceAccountSnapshot(status_text="s").display_text == "s"


# ---------------------------------------------------------------------------
# MCP HTTP client: SSE, session id, headers, errors
# ---------------------------------------------------------------------------

def test_sse_parsing_and_session_id_and_headers():
    t = mcp_server(ALL_TOOLS, lambda n, a: text_result(MARKDOWN), sse=True)
    c = MCPHTTPClient("https://mcp.splice.com/mcp", "tok", transport=t)
    tools = c.list_tools()
    assert [x.name for x in tools] == [x.name for x in ALL_TOOLS]
    assert c.session_id == "sess-1"
    init_headers = t.calls[0][2]
    assert init_headers["Accept"] == "application/json, text/event-stream"
    assert init_headers["Content-Type"] == "application/json"
    assert init_headers["MCP-Protocol-Version"] == "2025-03-26"
    assert init_headers["Authorization"] == "Bearer tok"
    assert "Mcp-Session-Id" not in init_headers
    assert all(call[2]["Mcp-Session-Id"] == "sess-1" for call in t.calls[1:])
    init = t.calls[0][3]
    assert init["params"]["clientInfo"] == {"name": "LemmingsStudio", "version": "1.0"}
    note = t.calls[1][3]
    assert note == {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert "params" not in t.rpc_calls("tools/list")[0]


def test_parse_mcp_response_variants():
    p = MCPHTTPClient.parse_mcp_response
    assert p(b'{"a": 1}') == {"a": 1}
    assert p(b"event: message\ndata: [DONE]\ndata: {\"b\": 2}\ndata: {\"c\": 3}\n") == {"b": 2}
    assert p(b"garbage") is None
    assert p(b"[1,2]") is None


@pytest.mark.parametrize("message,cls", [
    ("Unauthorized: login required", SpliceAuthRequired),
    ("Session expired", SpliceAuthRequired),
    ("Not enough credits", SpliceDownloadUnavailable),
    ("License quota exceeded", SpliceDownloadUnavailable),
    ("Internal error", SpliceBadResponse),
])
def test_rpc_error_classification(message, cls):
    def handler(method, url, headers, body):
        return 200, {}, json.dumps({"jsonrpc": "2.0", "id": body.get("id"),
                                    "error": {"code": -32000, "message": message}}).encode()
    c = MCPHTTPClient("https://mcp.splice.com/mcp", transport=FakeTransport(handler))
    with pytest.raises(cls) as ei:
        c.initialize_if_needed()
    assert message in str(ei.value)
    if cls is SpliceAuthRequired:
        assert ei.value.login_url == SpliceOfficialMCP.landing


def test_http_401_auth_url_from_protected_resource_metadata():
    body = json.dumps({"resource": "https://mcp.splice.com/mcp",
                       "authorization_servers": ["https://auth.splice.example"]}).encode()
    t = FakeTransport(lambda *a: (401, {}, body))
    c = MCPHTTPClient("https://mcp.splice.com/mcp", transport=t)
    with pytest.raises(SpliceAuthRequired) as ei:
        c.initialize_if_needed()
    assert ei.value.login_url == "https://auth.splice.example"
    assert "HTTP 401" in str(ei.value)
    hdr = {"WWW-Authenticate": 'Bearer resource_metadata="https://mcp.splice.com/.well-known/oauth-protected-resource/mcp"'}
    assert MCPHTTPClient.auth_url(hdr, b"", "x") == "https://mcp.splice.com/.well-known/oauth-protected-resource/mcp"
    assert MCPHTTPClient.auth_url({}, b"{}", "x") == SpliceOfficialMCP.authorization_server


def test_http_500_and_unparseable():
    c = MCPHTTPClient("u", transport=FakeTransport(lambda *a: (500, {}, b"boom")))
    with pytest.raises(SpliceBadResponse, match="MCP HTTP 500: boom"):
        c.initialize_if_needed()
    c = MCPHTTPClient("u", transport=FakeTransport(lambda *a: (200, {}, b"<html>")))
    with pytest.raises(SpliceBadResponse, match="Could not parse MCP response"):
        c.initialize_if_needed()


def test_network_oserror_wrapped():
    def boom(*a):
        raise OSError("offline")
    with pytest.raises(SpliceError, match="offline"):
        MCPHTTPClient("u", transport=boom).initialize_if_needed()


# ---------------------------------------------------------------------------
# SpliceClient search / download flows
# ---------------------------------------------------------------------------

def test_search_end_to_end():
    seen = {}

    def on_call(name, args):
        seen[name] = args
        return text_result(MARKDOWN)

    client = SpliceClient(bearer_token="tok", transport=mcp_server(ALL_TOOLS, on_call))
    samples = client.search("dark kick", limit=12, sample_type="oneshot", bpm_min=130)
    assert len(samples) == 2
    assert seen["describe_a_sound"] == {"description": "dark kick", "limit": 12, "type": "oneshot", "bpm_min": 130}


def test_search_errors():
    client = SpliceClient(transport=mcp_server([CREDITS], lambda n, a: {}))
    with pytest.raises(SpliceNoSearchTool, match="get_credit_balance"):
        client.search("x")
    client = SpliceClient(transport=mcp_server([DESCRIBE], lambda n, a: text_result("Nothing here.")))
    with pytest.raises(SpliceBadResponse, match="no parseable samples"):
        client.search("x")


def test_account_snapshot_flow():
    client = SpliceClient(transport=mcp_server(ALL_TOOLS, lambda n, a: {"structuredContent": {"credits": 5}}))
    assert client.account_snapshot().credits_text == "Credits: 5"
    client = SpliceClient(transport=mcp_server([DESCRIBE], lambda n, a: {}))
    assert "did not advertise" in client.account_snapshot().status_text


def test_download_prefers_presigned_url(tmp_path):
    presigned = "https://splice-assets.s3.amazonaws.com/a/b?X-Amz-Signature=abc"
    page = f"https://splice.com/sounds/sample/{UUID}/kick"
    calls = []

    def on_call(name, args):
        calls.append((name, args))
        return text_result(f"Sample page: {page}. Here is your download link: {presigned} (expires in 1 hour).")

    t = mcp_server(ALL_TOOLS, on_call, files={presigned: b"RIFFdata"})
    client = SpliceClient(transport=t)
    s = SpliceSample(id=UUID, name="Kick Dark #1", page_url=page, raw={"asset_uuid": UUID})
    out = client.download(s, tmp_path / "dl")
    assert out == tmp_path / "dl" / "Kick_Dark_1.wav"
    assert out.read_bytes() == b"RIFFdata"
    assert calls == [("download_asset", {"asset_uuid": UUID, "download_path": str(tmp_path / "dl")})]


def test_remote_download_url_preference():
    r = SpliceClient.remote_download_url_from_tool_result
    assert r(text_result("see https://splice.com/sounds/x and https://cdn.example.com/f.wav")) == "https://cdn.example.com/f.wav"
    assert r(text_result("see https://splice.com/sounds/x and https://other.example.com/page")) == "https://other.example.com/page"
    assert r(text_result("[dl](https://splice.com/a)")) == "https://splice.com/a"
    assert r(text_result("nothing")) is None


def test_download_failure_phrase_triggers_reresolve_and_retry(tmp_path):
    good_url = "https://cdn.example.com/files/kick.wav"
    bad_uuid = UUID2
    download_args = []

    def on_call(name, args):
        if name == "describe_a_sound":
            return text_result(f"### 1. Kick Dark.wav\n**Asset UUID:** {UUID}\n")
        download_args.append(args["asset_uuid"])
        if args["asset_uuid"] == bad_uuid:
            return text_result("Download failed; please try again.")
        return text_result(f"Here is your download link: {good_url}")

    client = SpliceClient(transport=mcp_server(ALL_TOOLS, on_call, files={good_url: b"ok"}))
    s = SpliceSample(id=bad_uuid, name="Kick Dark.wav", raw={"asset_uuid": bad_uuid})
    out = client.download(s, tmp_path)
    assert download_args == [bad_uuid, UUID]
    assert out.name == "Kick_Dark.wav.wav" and out.read_bytes() == b"ok"


def test_download_explicit_failure_without_better_uuid(tmp_path):
    def on_call(name, args):
        if name == "describe_a_sound":
            return text_result(f"### 1. Kick.wav\n**Asset UUID:** {UUID}\n")
        return text_result("Unable to download this asset.")

    client = SpliceClient(transport=mcp_server(ALL_TOOLS, on_call))
    s = SpliceSample(id=UUID, name="Kick.wav", raw={"asset_uuid": UUID})
    with pytest.raises(SpliceDownloadUnavailable, match="official download tool said: .*Unable to download"):
        client.download(s, tmp_path)
    assert SpliceClient.is_explicit_download_failure(text_result("Licensing failed"))
    assert not SpliceClient.is_explicit_download_failure(text_result("ok"))


def test_download_page_only_result_is_rejected(tmp_path):
    client = SpliceClient(transport=mcp_server(ALL_TOOLS, lambda n, a: text_result("Nothing")))
    s = SpliceSample(id="x", name="Mystery", page_url="https://splice.com/sounds/packs/foo")
    with pytest.raises(SpliceDownloadUnavailable, match="page-only result"):
        client.download(s, tmp_path)


def test_download_no_tool_and_no_url(tmp_path):
    client = SpliceClient(transport=mcp_server([DESCRIBE], lambda n, a: {}))
    with pytest.raises(SpliceNoDownloadTool):
        client.download(SpliceSample(id="x", name="n"), tmp_path)
    with pytest.raises(SpliceDownloadUnavailable, match="Open the sample page"):
        client.download(SpliceSample(id="x", name="n", page_url="https://splice.com/p"), tmp_path)
    client = SpliceClient(transport=mcp_server(ALL_TOOLS, lambda n, a: text_result("Queued.")))
    with pytest.raises(SpliceBadResponse, match="no local file path"):
        client.download(SpliceSample(id=UUID, name="n"), tmp_path)


def test_download_local_and_direct(tmp_path):
    f = tmp_path / "a.wav"
    f.write_bytes(b"x")
    client = SpliceClient(transport=FakeTransport(lambda *a: (404, {}, b"")))
    assert client.download(SpliceSample(id="1", name="a", local_file_url=str(f)), tmp_path) == f
    with pytest.raises(SpliceDownloadUnavailable, match="HTTP 404"):
        client.download(SpliceSample(id="1", name="a", download_url="https://cdn.x/a.mp3"), tmp_path)

    # Tool returns a local path that exists.
    client = SpliceClient(transport=mcp_server(ALL_TOOLS, lambda n, a: {"structuredContent": {"path": str(f)}}))
    assert client.download(SpliceSample(id=UUID, name="a"), tmp_path / "o") == Path(str(f))
