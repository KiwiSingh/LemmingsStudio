"""Splice MCP integration (port of ``Generative/SpliceMCP.swift``).

This module talks to Splice's official remote MCP server
(``https://mcp.splice.com/mcp``) using the MCP *streamable-HTTP* transport
(JSON-RPC 2.0 over HTTP POST, responses either plain JSON or Server-Sent
Events).  It picks the best search / download / account tool from the
advertised tool list by keyword scoring, maps LemmingsStudio's arguments onto
each tool's JSON schema, and parses whatever comes back (structured JSON,
JSON embedded in text, or the markdown summaries Splice usually returns) into
:class:`SpliceSample` objects.

Threading / blocking
--------------------
Everything here is **synchronous and blocking** (the Swift original is
``async``).  Call :class:`SpliceClient` methods from a worker thread (e.g. a
``QThreadPool`` runnable or ``concurrent.futures`` executor), never from the UI
thread.  A single :class:`SpliceClient` guards its MCP session with a lock, so
it may be shared between worker threads, but calls are serialised.

HTTP
----
Only the standard library (``urllib``) is used.  The HTTP layer is injectable:
pass ``transport=`` to :class:`SpliceClient` / :class:`MCPHTTPClient`.  A
transport is ``transport(method, url, headers, body, timeout) -> (status,
headers, body_bytes)``; it must *return* non-2xx responses (not raise) and may
raise :class:`OSError` for network failures.

URLs are represented as plain ``str``.  Local files are represented as plain
filesystem paths (Swift used ``file://`` URLs); ``file:`` URIs are accepted too.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Protocol, Sequence

__all__ = [
    "Transport",
    "urllib_transport",
    "SpliceSample",
    "SpliceAccountSnapshot",
    "SpliceProviding",
    "SpliceError",
    "SpliceInvalidEndpoint",
    "SpliceAuthRequired",
    "SpliceNoSearchTool",
    "SpliceNoDownloadTool",
    "SpliceBadResponse",
    "SpliceDownloadUnavailable",
    "SpliceNetworkError",
    "MCPTool",
    "SpliceOfficialMCP",
    "MCPHTTPClient",
    "SpliceClient",
    "header_value",
    "first_url",
]

# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------

#: ``(method, url, headers, body, timeout) -> (status, headers, body)``
Transport = Callable[[str, str, Mapping[str, str], Optional[bytes], float],
                     "tuple[int, Mapping[str, str], bytes]"]

USER_AGENT = "LemmingsStudio/1.0 (Windows)"


def urllib_transport(method: str, url: str, headers: Mapping[str, str],
                     body: Optional[bytes], timeout: float) -> tuple[int, dict[str, str], bytes]:
    """Default blocking transport built on :mod:`urllib.request`.

    Non-2xx responses are returned (``HTTPError`` is caught) so callers can
    inspect status, headers and body like ``HTTPURLResponse`` in Swift.
    Network failures propagate as :class:`OSError` (``URLError``).
    """
    hdrs = dict(headers)
    if not any(k.lower() == "user-agent" for k in hdrs):
        hdrs["User-Agent"] = USER_AGENT
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            data = exc.read()
        except Exception:  # pragma: no cover - defensive
            data = b""
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, data


def header_value(headers: Mapping[str, str], key: str) -> Optional[str]:
    """Case-insensitive header lookup (Swift ``MCPHTTPClient.header``)."""
    wanted = key.lower()
    for k, v in headers.items():
        if str(k).lower() == wanted:
            return str(v)
    return None


_FIRST_URL_RE = re.compile(r'https?://[^\s<>"]+')
_URL_TRIM = "\",;'<>)"


def first_url(text: str) -> Optional[str]:
    """First http(s) URL in ``text`` (Swift ``firstURL(in:)`` / ``firstSpliceTextURL``)."""
    m = _FIRST_URL_RE.search(text)
    if not m:
        return None
    raw = m.group(0).strip(_URL_TRIM)
    return raw if _swift_url_ok(raw) else None


# ---------------------------------------------------------------------------
# small URL helpers emulating Foundation.URL semantics on plain strings
# ---------------------------------------------------------------------------

_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_BAD_URL_CHARS = set(' \t\r\n<>"{}|\\^`')


def _swift_url_ok(s: str) -> bool:
    """Rough equivalent of ``URL(string:) != nil``."""
    return bool(s) and not any(c in _BAD_URL_CHARS for c in s)


def _is_local_path(s: str) -> bool:
    return s.startswith("/") or bool(_DRIVE_RE.match(s)) or s.startswith("\\\\")


def _scheme(u: str) -> Optional[str]:
    if _DRIVE_RE.match(u):
        return "file"
    if u.startswith("/") or u.startswith("\\\\"):
        return "file"
    m = _SCHEME_RE.match(u)
    return m.group(1).lower() if m else None


def _is_file_url(u: Optional[str]) -> bool:
    return u is not None and _scheme(u) == "file"


def _is_http(u: Optional[str]) -> bool:
    return u is not None and _scheme(u) in ("http", "https")


def _file_path(u: str) -> str:
    """Filesystem path for a local path or ``file:`` URI (``URL.path``)."""
    if u.lower().startswith("file:"):
        return urllib.request.url2pathname(urllib.parse.urlparse(u).path)
    return u


def _host(u: str) -> Optional[str]:
    try:
        return urllib.parse.urlsplit(u).hostname
    except ValueError:
        return None


def _path_extension(u: str) -> str:
    if _is_local_path(u):
        path = u
    else:
        try:
            path = urllib.parse.unquote(urllib.parse.urlsplit(u).path)
        except ValueError:
            path = ""
    last = re.split(r"[\\/]", path)[-1] if path else ""
    if "." not in last or last.startswith(".") and last.count(".") == 1:
        return ""
    return last.rsplit(".", 1)[1]


def _query_items(u: str) -> list[tuple[str, Optional[str]]]:
    try:
        query = urllib.parse.urlsplit(u).query
    except ValueError:
        return []
    out: list[tuple[str, Optional[str]]] = []
    if not query:
        return out
    for part in query.split("&"):
        if "=" in part:
            k, _, v = part.partition("=")
            out.append((urllib.parse.unquote(k), urllib.parse.unquote(v)))
        else:
            out.append((urllib.parse.unquote(part), None))
    return out


def _swift_double(s: str) -> Optional[float]:
    if re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", s):
        return float(s)
    return None


def _swift_int(s: str) -> Optional[int]:
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    return None


def _nsnumber_string(v: Any) -> str:
    """``NSNumber.stringValue`` for JSON numbers/bools."""
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e16:
            return str(int(v))
        return repr(v)
    return str(v)


def _ordered_unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


# ---------------------------------------------------------------------------
# UUID helpers (SpliceSample variants; SpliceClient variants below)
# ---------------------------------------------------------------------------

_DASHED_UUID_FULL = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_DASHED_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_UNDASHED_UUID = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])")
_HEX32_FULL = re.compile(r"^[0-9a-fA-F]{32}$")


def _undashed_hex_to_uuid(text: str, trim: str) -> Optional[str]:
    cleaned = text.strip(trim)
    if not _HEX32_FULL.match(cleaned):
        return None
    c = cleaned.lower()
    return f"{c[0:8]}-{c[8:12]}-{c[12:16]}-{c[16:20]}-{c[20:32]}"


def _first_asset_uuid(text: str) -> Optional[str]:
    m = _DASHED_UUID.search(text)
    return m.group(0).lower() if m else None


def _first_undashed_asset_uuid_sample(text: str) -> Optional[str]:
    m = _UNDASHED_UUID.search(text)
    return _undashed_hex_to_uuid(m.group(0), " `\"'/?#&=") if m else None


def _first_undashed_asset_uuid_client(text: str) -> Optional[str]:
    m = _UNDASHED_UUID.search(text)
    return _undashed_hex_to_uuid(m.group(0), " `\"'/") if m else None


def _valid_asset_uuid_sample(text: Optional[str]) -> Optional[str]:
    """``SpliceSample.validAssetUUID``."""
    if text is None:
        return None
    trimmed = text.strip(" `\"'/?#&=")
    if _DASHED_UUID_FULL.match(trimmed):
        return trimmed.lower()
    return _first_undashed_asset_uuid_sample(trimmed)


def _valid_asset_uuid_client(text: Optional[str]) -> Optional[str]:
    """``SpliceClient.validAssetUUID`` (stricter: whole-string only)."""
    if text is None:
        return None
    trimmed = text.strip(" `\"'")
    if _DASHED_UUID_FULL.match(trimmed):
        return trimmed.lower()
    return _undashed_hex_to_uuid(trimmed, " `\"'/")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

@dataclass(frozen=True, eq=True)
class SpliceSample:
    """A sound returned by the Splice MCP server (Swift ``SpliceSample``).

    The MCP response shape is not a stable public model, so ``raw`` keeps a
    flat string copy of the source fields (including a hidden ``asset_uuid``
    used only for the official download/license tool).
    """

    id: str
    name: str
    bpm: Optional[int] = None
    key: Optional[str] = None
    preview_url: Optional[str] = None
    page_url: Optional[str] = None
    download_url: Optional[str] = None
    local_file_url: Optional[str] = None
    artwork_url: Optional[str] = None
    waveform_url: Optional[str] = None
    pack_name: Optional[str] = None
    creator_name: Optional[str] = None
    instrument: Optional[str] = None
    sound_type: Optional[str] = None
    duration_seconds: Optional[float] = None
    tags: tuple[str, ...] = ()
    raw: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.tags, tuple):
            object.__setattr__(self, "tags", tuple(self.tags))
        object.__setattr__(self, "raw", dict(self.raw))

    def __hash__(self) -> int:
        return hash((self.id, self.name, self.page_url))

    @property
    def subtitle(self) -> str:
        return " · ".join(v for v in (self.pack_name, self.creator_name, self.sound_type, self.instrument) if v)

    @property
    def duration_text(self) -> Optional[str]:
        if self.duration_seconds is None:
            return None
        d = self.duration_seconds
        rounded = math.floor(d + 0.5) if d >= 0 else math.ceil(d - 0.5)  # Swift .rounded()
        total = max(0, int(rounded))
        return "%d:%02d" % (total // 60, total % 60)

    @property
    def hidden_asset_uuid(self) -> Optional[str]:
        """Swift ``hiddenAssetUUID``."""
        raw = self.raw
        for candidate in (raw.get("asset_uuid"), raw.get("asset_id"), raw.get("uuid"), self.id):
            v = _valid_asset_uuid_sample(candidate)
            if v:
                return v
        v = _first_undashed_asset_uuid_sample(self.id)
        if v:
            return v
        for value in raw.values():
            v = _first_asset_uuid(value) or _first_undashed_asset_uuid_sample(value)
            if v:
                return v
        for u in (self.page_url, self.preview_url, self.download_url):
            if u:
                v = SpliceSample.asset_uuid_from_splice_url(u)
                if v:
                    return v
        return None

    @property
    def with_hidden_asset_uuid_from_page_url(self) -> "SpliceSample":
        """Swift ``withHiddenAssetUUIDFromPageURL``."""
        uuid = self.hidden_asset_uuid
        if "asset_uuid" in self.raw or uuid is None:
            return self
        nxt = dict(self.raw)
        nxt["asset_uuid"] = uuid
        if "page_url" not in nxt and self.page_url:
            nxt["page_url"] = self.page_url
        return replace(self, id=uuid, raw=nxt)

    def with_preview_url(self, url: str) -> "SpliceSample":
        """Copy with a discovered preview-audio URL attached."""
        nxt = dict(self.raw)
        nxt["preview_url"] = url
        return replace(self, preview_url=url, raw=nxt)

    @staticmethod
    def asset_uuid_from_splice_url(url: str) -> Optional[str]:
        """Swift ``assetUUID(fromSpliceURL:)``."""
        absolute = urllib.parse.unquote(url)
        host = (_host(url) or "").lower()
        if not host or "splice.com" not in host:
            return _first_asset_uuid(absolute) or _first_undashed_asset_uuid_sample(absolute)
        for name, value in _query_items(url):
            key = name.lower()
            if not ("uuid" in key or "asset" in key or key == "id" or "sound" in key or "sample" in key):
                continue
            if value is not None:
                uuid = (_valid_asset_uuid_sample(value) or _first_asset_uuid(value)
                        or _first_undashed_asset_uuid_sample(value))
                if uuid:
                    return uuid
        try:
            path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
        except ValueError:
            path = ""
        parts = [p for p in (c.strip("/") for c in path.split("/")) if p]
        for marker in ("sample", "samples", "sound", "sounds"):
            idx = next((i for i, p in enumerate(parts) if p.lower() == marker), None)
            if idx is not None and idx + 1 < len(parts):
                nxt = parts[idx + 1]
                uuid = (_valid_asset_uuid_sample(nxt) or _first_asset_uuid(nxt)
                        or _first_undashed_asset_uuid_sample(nxt))
                if uuid:
                    return uuid
        return _first_asset_uuid(absolute) or _first_undashed_asset_uuid_sample(absolute)

    _HIGH_SIGNAL_PATTERNS = (
        r"""(?i)(?:asset[_-]?uuid|asset[_-]?id|sample[_-]?uuid|sample[_-]?id|sound[_-]?uuid|sound[_-]?id|uuid|id)\s*[:=]\s*["']?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})""",
        r"""(?i)(?:asset[_-]?uuid|asset[_-]?id|sample[_-]?uuid|sample[_-]?id|sound[_-]?uuid|sound[_-]?id|uuid|id)\s*[:=]\s*["']?([0-9a-f]{32})""",
        r"""(?i)/(?:sample|samples|sound|sounds)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/|[?&"'<>]|$)""",
        r"""(?i)/(?:sample|samples|sound|sounds)/([0-9a-f]{32})(?:/|[?&"'<>]|$)""",
    )

    @staticmethod
    def asset_uuid_from_splice_page_html(html: str, preferred_page_url: Optional[str] = None) -> Optional[str]:
        """Swift ``assetUUID(fromSplicePageHTML:preferredPageURL:)``.

        Only promotes UUIDs found in high-signal asset/sample/sound fields or
        URL paths; never a random UUID-like token (build/session ids).
        """
        decoded = urllib.parse.unquote(html)
        if preferred_page_url:
            uuid = SpliceSample.asset_uuid_from_splice_url(preferred_page_url)
            if uuid:
                return uuid
        for pattern in SpliceSample._HIGH_SIGNAL_PATTERNS:
            m = re.search(pattern, decoded)
            if m:
                captured = m.group(1)
                uuid = (_valid_asset_uuid_sample(captured) or _first_asset_uuid(captured)
                        or _first_undashed_asset_uuid_sample(captured))
                if uuid:
                    return uuid
        return None

    _PREVIEW_PATTERNS = (
        r"""(?i)<meta[^>]+property=["']og:audio(?::secure_url)?["'][^>]+content=["']([^"']+)["']""",
        r"""(?i)<meta[^>]+content=["']([^"']+)["'][^>]+property=["']og:audio["']""",
        r"""(?i)<audio[^>]+src=["']([^"']+)["']""",
        r"""(?i)<source[^>]+src=["']([^"']+\.(?:mp3|ogg|m4a|wav)[^"']*)["']""",
        r"""(?i)["'](?:preview_url|previewUrl|audio_url|audioUrl|stream_url|streamUrl|mp3|hls_url)["']\s*:\s*["']([^"']+)["']""",
        r"""(?i)(https?://[^\s"'<>]+\.(?:mp3|ogg|m4a|wav)(?:\?[^\s"'<>]*)?)""",
    )

    @staticmethod
    def preview_audio_url_from_splice_page_html(html: str) -> Optional[str]:
        """Swift ``previewAudioURL(fromSplicePageHTML:)`` – best-effort playable preview URL."""
        for pattern in SpliceSample._PREVIEW_PATTERNS:
            m = re.search(pattern, html)
            if not m:
                continue
            raw = m.group(1).strip(" \"'<>").replace("&amp;", "&")
            if raw.startswith("blob:") or raw.startswith("data:"):
                continue
            if _swift_url_ok(raw) and _is_http(raw):
                return raw
        return None


@dataclass(frozen=True)
class SpliceAccountSnapshot:
    """Swift ``SpliceAccountSnapshot`` – non-sensitive account/credits summary."""

    status_text: str
    tool_name: Optional[str] = None
    credits_text: Optional[str] = None
    downloads_text: Optional[str] = None
    plan_text: Optional[str] = None

    @property
    def display_text(self) -> str:
        parts = [p for p in (self.credits_text, self.downloads_text, self.plan_text) if p]
        if not parts:
            parts.append(self.status_text)
        return " • ".join(parts)


class SpliceProviding(Protocol):
    """Swift ``SpliceProviding`` protocol (blocking in Python)."""

    def connect(self) -> list["MCPTool"]: ...
    def search(self, query: str, limit: int = 12) -> list[SpliceSample]: ...
    def download(self, sample: SpliceSample, directory: "str | os.PathLike[str]") -> Path: ...
    def account_snapshot(self) -> SpliceAccountSnapshot: ...


# ---------------------------------------------------------------------------
# Errors (Swift ``SpliceError``)
# ---------------------------------------------------------------------------

class SpliceError(Exception):
    """Base class mirroring Swift ``enum SpliceError``.

    ``kind`` is one of ``invalidEndpoint``, ``authRequired``, ``noSearchTool``,
    ``noDownloadTool``, ``badResponse``, ``downloadUnavailable`` (and the
    Python-only ``network``).  ``str(err)`` is the Swift ``errorDescription``.
    """

    kind: str = "badResponse"

    def __init__(self, message: str, *, login_url: Optional[str] = None,
                 tools: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.login_url = login_url
        self.tools = list(tools)

    @property
    def error_description(self) -> str:
        return self.message


class SpliceInvalidEndpoint(SpliceError):
    kind = "invalidEndpoint"

    def __init__(self) -> None:
        super().__init__("The Splice MCP URL is invalid.")


class SpliceAuthRequired(SpliceError):
    kind = "authRequired"

    def __init__(self, message: str, login_url: Optional[str] = None) -> None:
        super().__init__(message, login_url=login_url)


class SpliceNoSearchTool(SpliceError):
    kind = "noSearchTool"

    def __init__(self, tools: Sequence[str]) -> None:
        super().__init__("Connected to MCP, but no Splice search tool was found. Tools: " + ", ".join(tools),
                         tools=tools)


class SpliceNoDownloadTool(SpliceError):
    kind = "noDownloadTool"

    def __init__(self, tools: Sequence[str]) -> None:
        super().__init__("Connected to MCP, but no Splice download tool was found. Tools: " + ", ".join(tools),
                         tools=tools)


class SpliceBadResponse(SpliceError):
    kind = "badResponse"


class SpliceDownloadUnavailable(SpliceError):
    kind = "downloadUnavailable"


class SpliceNetworkError(SpliceError):
    """Python-only: wraps transport ``OSError``s (Swift surfaced ``URLError``)."""

    kind = "network"


# ---------------------------------------------------------------------------
# MCP tool + constants
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MCPTool:
    """Swift ``MCPTool``; ``input_schema`` is the raw JSON schema dict."""

    name: str
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.name

    @property
    def property_names(self) -> list[str]:
        props = self.input_schema.get("properties")
        return sorted(props.keys()) if isinstance(props, dict) else []

    def __hash__(self) -> int:
        return hash((self.name, self.description))


class SpliceOfficialMCP:
    """Swift ``enum SpliceOfficialMCP`` constants."""

    endpoint = "https://mcp.splice.com/mcp"
    authorization_server = "https://mcp.splice.com"
    protected_resource_metadata = "https://mcp.splice.com/.well-known/oauth-protected-resource/mcp"
    authorization_server_metadata = "https://mcp.splice.com/.well-known/oauth-authorization-server"
    openid_configuration = "https://mcp.splice.com/.well-known/openid-configuration"
    docs = "https://support.splice.com/en/articles/14442749-getting-started-with-the-splice-mcp-server-beta"
    landing = "https://splice.com/tools/mcp-server"
    default_scope = "openid profile email offline_access"
    cursor_config = (
        "{\n"
        "  \"mcpServers\": {\n"
        "    \"splice\": {\n"
        "      \"type\": \"streamable-http\",\n"
        "      \"url\": \"https://mcp.splice.com/mcp\"\n"
        "    }\n"
        "  }\n"
        "}"
    )


# ---------------------------------------------------------------------------
# MCP HTTP client
# ---------------------------------------------------------------------------

MCP_PROTOCOL_VERSION = "2025-03-26"


class MCPHTTPClient:
    """MCP streamable-HTTP JSON-RPC client (Swift ``MCPHTTPClient``). Blocking."""

    def __init__(self, endpoint: str, bearer_token: str = "",
                 transport: Optional[Transport] = None, timeout: float = 60.0) -> None:
        self.endpoint = endpoint
        self.bearer_token = bearer_token
        self.transport: Transport = transport or urllib_transport
        self.timeout = timeout
        self._next_id = 1
        self.initialized = False
        self.session_id: Optional[str] = None
        self._lock = threading.RLock()

    # -- public API -------------------------------------------------------
    def initialize_if_needed(self) -> None:
        with self._lock:
            if self.initialized:
                return
            self._request("initialize", {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "clientInfo": {"name": "LemmingsStudio", "version": "1.0"},
            })
            try:
                self._notification("notifications/initialized", {})
            except Exception:
                pass  # Swift: try? await notification(...)
            self.initialized = True

    def list_tools(self) -> list[MCPTool]:
        with self._lock:
            self.initialize_if_needed()
            result = self._request("tools/list", {})
        if not isinstance(result, dict):
            return []
        raw_tools = result.get("tools")
        if not isinstance(raw_tools, list) or not all(isinstance(t, dict) for t in raw_tools):
            return []
        tools: list[MCPTool] = []
        for raw in raw_tools:
            name = raw.get("name")
            if not isinstance(name, str):
                continue
            desc = raw.get("description")
            schema = raw.get("inputSchema")
            tools.append(MCPTool(name=name, description=desc if isinstance(desc, str) else "",
                                 input_schema=schema if isinstance(schema, dict) else {}))
        return tools

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        with self._lock:
            self.initialize_if_needed()
            return self._request("tools/call", {"name": name, "arguments": dict(arguments)})

    # -- JSON-RPC ---------------------------------------------------------
    def _notification(self, method: str, params: Mapping[str, Any]) -> None:
        envelope: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            envelope["params"] = dict(params)
        self._post(envelope)

    def _request(self, method: str, params: Mapping[str, Any]) -> Any:
        rid = self._next_id
        self._next_id += 1
        envelope: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params:
            envelope["params"] = dict(params)
        root = self._post(envelope)
        error = root.get("error")
        if isinstance(error, dict):
            message = error.get("message") if isinstance(error.get("message"), str) else "MCP error"
            raise self.classify_rpc_error(message)
        if "result" in root:
            return root["result"]
        return root

    @staticmethod
    def classify_rpc_error(message: str) -> SpliceError:
        """Map a JSON-RPC error message to a :class:`SpliceError` (Swift ``request``)."""
        lower = message.lower()
        if "login" in lower or "auth" in lower or "unauthorized" in lower or "session" in lower:
            return SpliceAuthRequired(
                f"Splice MCP says the browser/session login is not valid for this download yet: {message}",
                SpliceOfficialMCP.landing)
        if "credit" in lower or "quota" in lower or "license" in lower or "subscription" in lower:
            return SpliceDownloadUnavailable(
                f"Splice MCP rejected the license/download request: {message}. This can happen when the MCP "
                "session is stale even if your account has credits; reconnect the official MCP login, then retry.")
        return SpliceBadResponse(message)

    def _post(self, envelope: Mapping[str, Any]) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.bearer_token:
            headers["Authorization"] = f"Bearer {self.bearer_token}"
        body = json.dumps(envelope).encode("utf-8")
        try:
            status, resp_headers, data = self.transport("POST", self.endpoint, headers, body, self.timeout)
        except SpliceError:
            raise
        except OSError as exc:
            raise SpliceNetworkError(f"Could not reach the Splice MCP server: {exc}") from exc
        sid = header_value(resp_headers, "mcp-session-id")
        if sid:
            self.session_id = sid
        if status in (401, 403):
            login = self.auth_url(resp_headers, data, self.endpoint) or SpliceOfficialMCP.landing
            raise SpliceAuthRequired(
                "Splice MCP needs browser login through the official remote MCP flow. Open Splice login, "
                f"finish the browser sign-in, then retry. HTTP {status}.", login)
        if not 200 <= status < 300:
            text = data.decode("utf-8", errors="replace")
            raise SpliceBadResponse(f"MCP HTTP {status}: {text}")
        obj = self.parse_mcp_response(data)
        if obj is None:
            raise SpliceBadResponse("Could not parse MCP response: " + data.decode("utf-8", errors="replace"))
        return obj

    @staticmethod
    def auth_url(headers: Mapping[str, str], body: bytes, endpoint: str) -> Optional[str]:
        """Swift ``authURL(from:body:endpoint:)`` – where to send the user to log in."""
        for key in ("location", "link", "www-authenticate", "WWW-Authenticate"):
            raw = header_value(headers, key)
            if raw:
                u = first_url(raw)
                if u:
                    return u
        try:
            js = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            js = None
        keys = ("authorization_url", "authorizationUrl", "auth_url", "authUrl", "login_url", "loginUrl", "url")
        if isinstance(js, dict):
            for key in keys:
                raw = js.get(key)
                if isinstance(raw, str) and _swift_url_ok(raw):
                    return raw
            servers = js.get("authorization_servers")
            if isinstance(servers, list) and servers and all(isinstance(s, str) for s in servers) \
                    and _swift_url_ok(servers[0]):
                return servers[0]
            if isinstance(js.get("resource"), str) and js["resource"] == endpoint:
                return SpliceOfficialMCP.authorization_server
            err = js.get("error")
            if isinstance(err, dict):
                for key in keys:
                    raw = err.get(key)
                    if isinstance(raw, str) and _swift_url_ok(raw):
                        return raw
                servers = err.get("authorization_servers")
                if isinstance(servers, list) and servers and all(isinstance(s, str) for s in servers) \
                        and _swift_url_ok(servers[0]):
                    return servers[0]
        return SpliceOfficialMCP.authorization_server

    @staticmethod
    def parse_mcp_response(data: bytes) -> Optional[dict[str, Any]]:
        """Plain JSON object, else first parseable SSE ``data:`` JSON object."""
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        for line in text.splitlines():
            trimmed = line.strip(" \t")
            if not trimmed.startswith("data:"):
                continue
            payload = trimmed[5:].strip(" \t")
            if payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
        return None


# ---------------------------------------------------------------------------
# Markdown draft
# ---------------------------------------------------------------------------

@dataclass
class _MarkdownSampleDraft:
    name: Optional[str] = None
    asset_uuid: Optional[str] = None
    bpm: Optional[int] = None
    key: Optional[str] = None
    duration: Optional[float] = None
    type: Optional[str] = None
    pack: Optional[str] = None
    creator: Optional[str] = None
    instrument: Optional[str] = None
    page: Optional[str] = None
    preview: Optional[str] = None
    download: Optional[str] = None
    tags: list[str] = field(default_factory=list)

    @property
    def has_real_sample(self) -> bool:
        if self.name:
            return True
        if self.asset_uuid:
            return True
        return self.page is not None or self.preview is not None or self.download is not None

    def make_sample(self, index: int) -> Optional[SpliceSample]:
        if not self.has_real_sample:
            return None
        fallback_type = " ".join(w.capitalize() for w in self.type.split()) if self.type is not None else "Sample"
        fallback_tempo = f" {self.bpm} BPM" if self.bpm is not None else ""
        fallback_pack = f" · {self.pack}" if self.pack is not None else ""
        stripped = self.name.strip() if self.name is not None else None
        display = stripped if stripped else f"Splice {fallback_type}{fallback_tempo}{fallback_pack}"
        identity = self.asset_uuid or self.page or self.preview or self.download or f"markdown-{index}-{display}"
        raw: dict[str, str] = {}
        if self.asset_uuid:
            raw["asset_uuid"] = self.asset_uuid
        if self.page:
            raw["page_url"] = self.page
        if self.preview:
            raw["preview_url"] = self.preview
        if self.download:
            raw["download_url"] = self.download
        return SpliceSample(id=identity, name=display, bpm=self.bpm, key=self.key, preview_url=self.preview,
                            page_url=self.page, download_url=self.download, pack_name=self.pack,
                            creator_name=self.creator, instrument=self.instrument, sound_type=self.type,
                            duration_seconds=self.duration, tags=tuple(_ordered_unique(self.tags)), raw=raw)


# ---------------------------------------------------------------------------
# Splice client
# ---------------------------------------------------------------------------

_SAMPLE_WORD_RE = re.compile(r"sample|loop|kick|snare|hat|bass|vocal|fx|build|drop|lead|perc|808", re.IGNORECASE)
_MD_FALLBACK_RE = re.compile(r"\.(wav|aif|aiff|mp3|m4a|flac|ogg)\b|\b(kick|snare|hat|loop|sample|vocal|fx|build|drop|808|bass)\b")
_HEADING_FILE_RE = re.compile(r"^\d+[.)]\s+.+\.(wav|aif|aiff|mp3|m4a|flac|ogg)\b", re.IGNORECASE)
_HEADING_RE = re.compile(r"^\d+[.)]\s+.+")
_METADATA_LINE_RE = re.compile(r"^(asset uuid|asset id|uuid|id|bpm|tempo|duration|length|type|pack|creator|label|artist|instrument|key|link|url|preview|download|tags|genre|genres)\s*:")
_MD_LINK_RE = re.compile(r"\((https?://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)

_DOWNLOAD_FAILURE_PHRASES = (
    "download failed",
    "failed to download",
    "could not download",
    "unable to download",
    "please try again",
    "license failed",
    "licensing failed",
)


def _detect_links(s: str) -> list[str]:
    """Approximation of ``NSDataDetector(.link)`` for http(s) URLs in prose."""
    out: list[str] = []
    for m in _BARE_URL_RE.finditer(s):
        u = m.group(0)
        while u:
            last = u[-1]
            if last in ".,;:!?'\"":
                u = u[:-1]
            elif last == ")" and u.count(")") > u.count("("):
                u = u[:-1]
            elif last == "]" and u.count("]") > u.count("["):
                u = u[:-1]
            elif last == "}" and u.count("}") > u.count("{"):
                u = u[:-1]
            else:
                break
        if _is_http(u) and _host(u):
            out.append(u)
    return out


class SpliceClient:
    """High-level Splice MCP client (Swift ``SpliceClient``). All methods block."""

    def __init__(self, endpoint: str = SpliceOfficialMCP.endpoint, bearer_token: str = "",
                 transport: Optional[Transport] = None, timeout: float = 60.0) -> None:
        self.endpoint = endpoint
        self.bearer_token = bearer_token
        self.transport: Transport = transport or urllib_transport
        self.mcp = MCPHTTPClient(endpoint, bearer_token, transport=self.transport, timeout=timeout)
        self._cached_tools: list[MCPTool] = []
        self._lock = threading.RLock()

    # -- public API -------------------------------------------------------
    def connect(self) -> list[MCPTool]:
        """Initialise the MCP session and list tools."""
        with self._lock:
            self.mcp.endpoint = self.endpoint
            self.mcp.bearer_token = self.bearer_token
            self.mcp.initialize_if_needed()
            self._cached_tools = self.mcp.list_tools()
            return list(self._cached_tools)

    def search(self, query: str, limit: int = 12, sample_type: Optional[str] = None,
               bpm_min: Optional[int] = None, bpm_max: Optional[int] = None) -> list[SpliceSample]:
        """Search Splice. ``sample_type`` is ``"loop"``/``"oneshot"`` or None."""
        tools = self._tools()
        tool = self.best_search_tool(tools)
        if tool is None:
            raise SpliceNoSearchTool([t.name for t in tools])
        args = self.arguments(tool, query=query, sample=None, directory=None, limit=limit,
                              sample_type=sample_type, bpm_min=bpm_min, bpm_max=bpm_max)
        result = self.mcp.call_tool(tool.name, args)
        samples = self.samples_from_tool_result(result)
        if not samples:
            raise SpliceBadResponse(
                f"Splice returned no parseable samples for ‘{query}’. Raw response: {self.short_text(result)}")
        return samples

    def account_snapshot(self) -> SpliceAccountSnapshot:
        tools = self._tools()
        tool = self.best_account_tool(tools)
        if tool is None:
            return SpliceAccountSnapshot(status_text=(
                "Splice MCP did not advertise an account/credits tool. Downloads can still use credits when "
                "the official download tool is available."))
        try:
            result = self.mcp.call_tool(tool.name, {})
            return self.account_snapshot_from_tool_result(result, tool.name)
        except Exception as exc:  # Swift catches everything here
            return SpliceAccountSnapshot(tool_name=tool.name,
                                         status_text=f"Account/credits probe unavailable: {exc}")

    def download(self, sample: SpliceSample, directory: "str | os.PathLike[str]") -> Path:
        """Download ``sample`` into ``directory`` and return the local file path."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)

        if sample.local_file_url and os.path.exists(_file_path(sample.local_file_url)):
            return Path(_file_path(sample.local_file_url))
        first = sample.download_url or sample.preview_url
        if first and _is_file_url(first):
            return Path(_file_path(first))
        if sample.download_url and _is_http(sample.download_url):
            return self._download_http_file(sample.download_url, sample.name, directory)

        tools = self._tools()
        tool = self.best_download_tool(tools)
        if tool is None:
            if sample.page_url:
                raise SpliceDownloadUnavailable(
                    f"No MCP download tool was advertised. Open the sample page instead: {sample.page_url}")
            raise SpliceNoDownloadTool([t.name for t in tools])

        if self.tool_requires_asset_uuid(tool) and self.asset_uuid_in(sample) is None:
            sample_for_download = self._resolve_asset_uuid(sample) or sample
            if self.asset_uuid_in(sample_for_download) is None:
                raise SpliceDownloadUnavailable(
                    "Splice returned this as a page-only result. I could not resolve a hidden asset UUID from the "
                    "official MCP response yet, so LemmingsStudio will not send a fake asset_uuid to the download tool.")
        else:
            sample_for_download = sample

        args = self.arguments(tool, query=None, sample=sample_for_download, directory=directory, limit=None)
        id_keys = ("asset_uuid", "assetuuid", "uuid", "asset_id", "assetid", "id")
        if self.tool_requires_asset_uuid(tool) and not any(k.lower() in id_keys for k in args):
            raise SpliceDownloadUnavailable(
                "Splice's download tool requires an asset UUID, but the search result did not expose one.")
        result = self.mcp.call_tool(tool.name, args)
        f = self._downloaded_file(result, sample.name, directory)
        if f is not None:
            return f

        if self.is_explicit_download_failure(result):
            resolved = self._resolve_asset_uuid(sample)
            if resolved is not None and self.asset_uuid_in(resolved) != self.asset_uuid_in(sample_for_download):
                retry_args = self.arguments(tool, query=None, sample=resolved, directory=directory, limit=None)
                retry = self.mcp.call_tool(tool.name, retry_args)
                f = self._downloaded_file(retry, sample.name, directory)
                if f is not None:
                    return f
                raise SpliceDownloadUnavailable(
                    "Splice's official download tool still failed after re-resolving the asset through MCP search. "
                    f"Raw response: {self.short_text(retry)}")
            raise SpliceDownloadUnavailable(
                f"Splice's official download tool said: {self.short_text(result)}. Try again, check Splice "
                "credits/login, or use Web Preview / Splice Sounds as the fallback.")

        raise SpliceBadResponse(
            "The Splice download tool ran, but no local file path or downloadable URL was returned. "
            f"Raw response: {self.short_text(result)}")

    # -- internals --------------------------------------------------------
    def _downloaded_file(self, result: Any, name: str, directory: Path) -> Optional[Path]:
        local = self.local_file_url_from_tool_result(result)
        if local is not None:
            return Path(_file_path(local))
        remote = self.remote_download_url_from_tool_result(result)
        if remote is not None:
            return self._download_http_file(remote, name, directory)
        return None

    def _resolve_asset_uuid(self, sample: SpliceSample) -> Optional[SpliceSample]:
        tools = self._tools()
        search_tool = self.best_search_tool(tools)
        if search_tool is None:
            return None
        bpm_part = f"{sample.bpm} bpm" if sample.bpm is not None else ""
        queries = [q.strip() for q in (sample.page_url, f"{sample.name} {bpm_part} {sample.key or ''}", sample.name)
                   if q is not None]
        queries = _ordered_unique(q for q in queries if q)[:3]
        for query in queries:
            args = self.arguments(search_tool, query=query, sample=None, directory=None, limit=10)
            result = self.mcp.call_tool(search_tool.name, args)
            candidates = [c for c in self.samples_from_tool_result(result) if self.asset_uuid_in(c) is not None]
            exact = next((c for c in candidates
                          if c.page_url == sample.page_url or c.name.lower() == sample.name.lower()), None)
            if exact is not None:
                return self.merging(sample, exact)
            close = next((c for c in candidates
                          if sample.name.lower() in c.name.lower() or c.name.lower() in sample.name.lower()), None)
            if close is not None:
                return self.merging(sample, close)
            if candidates:
                return self.merging(sample, candidates[0])
        return None

    def _tools(self) -> list[MCPTool]:
        with self._lock:
            if not self._cached_tools:
                return self.connect()
            return list(self._cached_tools)

    def _download_http_file(self, url: str, name: str, directory: Path) -> Path:
        try:
            status, _headers, data = self.transport("GET", url, {}, None, 300.0)
        except OSError as exc:
            raise SpliceNetworkError(f"Download failed: {exc}") from exc
        if not 200 <= status < 300:
            raise SpliceDownloadUnavailable(f"Download failed with HTTP {status}.")
        ext = _path_extension(url) or "wav"
        safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)
        dst = directory / f"{safe_name}.{ext}"
        tmp = dst.with_name(dst.name + ".part")
        tmp.write_bytes(data)
        os.replace(tmp, dst)
        return dst

    # -- tool picking / argument mapping ----------------------------------
    @staticmethod
    def _rank(tools: Sequence[MCPTool], scorer: Callable[[MCPTool, str], int]) -> Optional[MCPTool]:
        ranked = [(t, scorer(t, (t.name + " " + t.description).lower())) for t in tools]
        ranked.sort(key=lambda p: p[1], reverse=True)  # stable, like Swift's sort in practice
        return next((t for t, s in ranked if s > 0), None)

    @staticmethod
    def best_search_tool(tools: Sequence[MCPTool]) -> Optional[MCPTool]:
        def score(_t: MCPTool, hay: str) -> int:
            s = 0
            if "search" in hay:
                s += 10
            if "sample" in hay or "sound" in hay:
                s += 7
            if "catalog" in hay:
                s += 4
            if "find" in hay or "describe" in hay:
                s += 3
            if "download" in hay:
                s -= 8
            if "stack" in hay:
                s -= 2
            return s
        return SpliceClient._rank(tools, score)

    @staticmethod
    def best_account_tool(tools: Sequence[MCPTool]) -> Optional[MCPTool]:
        def score(t: MCPTool, hay: str) -> int:
            s = 0
            if "credit" in hay or "balance" in hay:
                s += 14
            if "account" in hay or "subscription" in hay or "plan" in hay:
                s += 10
            if "quota" in hay or "usage" in hay or "limit" in hay:
                s += 8
            if hay == "me" or " user" in hay or "profile" in hay:
                s += 4
            if "search" in hay or "download" in hay or "sample" in hay or "stack" in hay:
                s -= 10
            if SpliceClient.has_required_inputs(t):
                s -= 8
            return s
        return SpliceClient._rank(tools, score)

    @staticmethod
    def best_download_tool(tools: Sequence[MCPTool]) -> Optional[MCPTool]:
        def score(_t: MCPTool, hay: str) -> int:
            s = 0
            if "download" in hay:
                s += 12
            if "asset" in hay or "sample" in hay or "sound" in hay:
                s += 5
            if "save" in hay:
                s += 3
            if "search" in hay:
                s -= 8
            return s
        return SpliceClient._rank(tools, score)

    @staticmethod
    def has_required_inputs(tool: MCPTool) -> bool:
        req = tool.input_schema.get("required")
        return isinstance(req, list) and len(req) > 0

    @staticmethod
    def required_property_names(tool: MCPTool) -> list[str]:
        req = tool.input_schema.get("required")
        if isinstance(req, list):
            return [v for v in req if isinstance(v, str)]
        return []

    @staticmethod
    def tool_requires_asset_uuid(tool: MCPTool) -> bool:
        return any(n.lower() in ("asset_uuid", "assetuuid", "uuid", "asset_id", "assetid")
                   for n in SpliceClient.required_property_names(tool))

    @staticmethod
    def arguments(tool: MCPTool, query: Optional[str] = None, sample: Optional[SpliceSample] = None,
                  directory: "str | os.PathLike[str] | None" = None, limit: Optional[int] = None,
                  sample_type: Optional[str] = None, bpm_min: Optional[int] = None,
                  bpm_max: Optional[int] = None) -> dict[str, Any]:
        """Map LemmingsStudio inputs onto ``tool``'s JSON-schema property names."""
        props = tool.input_schema.get("properties")
        props = props if isinstance(props, dict) else {}
        property_keys = list(props.keys())
        keys = [k.lower() for k in property_keys]

        def actual(names: Sequence[str]) -> Optional[str]:
            for n in names:
                if n.lower() in keys:
                    return property_keys[keys.index(n.lower())]
            return None

        args: dict[str, Any] = {}
        if query is not None:
            k = actual(["query", "q", "prompt", "description", "search", "searchQuery", "search_query", "text"])
            args[k or "query"] = query
        if limit is not None:
            k = actual(["limit", "count", "numResults", "num_results", "maxResults", "max_results"])
            if k:
                args[k] = limit
        if sample_type:
            k = actual(["type", "sample_type", "sampleType", "sound_type", "soundType", "kind", "asset_type"])
            if k:
                args[k] = sample_type
        if bpm_min is not None:
            k = actual(["bpm_min", "bpmMin", "min_bpm", "minBpm"])
            if k:
                args[k] = bpm_min
        if bpm_max is not None:
            k = actual(["bpm_max", "bpmMax", "max_bpm", "maxBpm"])
            if k:
                args[k] = bpm_max
        if sample is not None:
            asset_id = SpliceClient.asset_uuid_in(sample)
            if asset_id:
                k = actual(["asset_uuid", "assetUUID", "uuid", "assetId", "asset_id", "sampleId", "sample_id",
                            "soundId", "sound_id", "id"])
                if k:
                    args[k] = asset_id
            k = actual(["name", "title", "filename"])
            if k:
                args[k] = sample.name
            # Page links are not asset UUIDs: never pass them to asset_url/assetUrl.
            if sample.page_url:
                k = actual(["pageUrl", "page_url", "samplePageUrl", "sample_page_url", "url"])
                if k:
                    args[k] = sample.page_url
        if directory is not None:
            k = actual(["download_path", "downloadPath", "path", "directory", "downloadDirectory",
                        "download_directory", "output", "outputDir", "output_dir"])
            if k:
                args[k] = str(directory)
        return args

    @staticmethod
    def asset_uuid_in(sample: SpliceSample) -> Optional[str]:
        return sample.hidden_asset_uuid

    @staticmethod
    def merging(sample: SpliceSample, resolved: SpliceSample) -> SpliceSample:
        """Swift ``merging(_:hiddenAssetFrom:)``."""
        raw = dict(sample.raw)
        uuid = SpliceClient.asset_uuid_in(resolved)
        if uuid:
            raw["asset_uuid"] = uuid
        if "page_url" not in raw and resolved.page_url:
            raw["page_url"] = resolved.page_url

        def pick(a: Any, b: Any) -> Any:
            return a if a is not None else b

        return SpliceSample(
            id=raw.get("asset_uuid", sample.id), name=sample.name,
            bpm=pick(sample.bpm, resolved.bpm), key=pick(sample.key, resolved.key),
            preview_url=pick(sample.preview_url, resolved.preview_url),
            page_url=pick(sample.page_url, resolved.page_url),
            download_url=pick(sample.download_url, resolved.download_url),
            local_file_url=pick(sample.local_file_url, resolved.local_file_url),
            artwork_url=pick(sample.artwork_url, resolved.artwork_url),
            waveform_url=pick(sample.waveform_url, resolved.waveform_url),
            pack_name=pick(sample.pack_name, resolved.pack_name),
            creator_name=pick(sample.creator_name, resolved.creator_name),
            instrument=pick(sample.instrument, resolved.instrument),
            sound_type=pick(sample.sound_type, resolved.sound_type),
            duration_seconds=pick(sample.duration_seconds, resolved.duration_seconds),
            tags=resolved.tags if not sample.tags else sample.tags,
            raw=raw)

    # -- account summary ----------------------------------------------------
    @staticmethod
    def account_snapshot_from_tool_result(result: Any, tool_name: str) -> SpliceAccountSnapshot:
        flattened: dict[str, str] = {}
        SpliceClient._flatten_account_result(result, "", flattened)

        def first_value(wanted: Sequence[str]) -> Optional[str]:
            for key, value in flattened.items():
                lower = key.lower()
                if SpliceClient.is_sensitive_account_key(lower) or not value:
                    continue
                if any(w in lower for w in wanted):
                    return value
            return None

        c = first_value(["credits_remaining", "remaining_credits", "credit_balance", "credits", "balance"])
        credits = f"Credits: {c}" if c is not None else None
        remaining = first_value(["downloads_remaining", "remaining_downloads", "daily_remaining",
                                 "download_quota_remaining", "remaining"])
        limit = first_value(["download_limit", "daily_limit", "limit"])
        used = first_value(["downloads_used", "used_downloads", "used"])
        if remaining is not None and limit is not None:
            downloads: Optional[str] = f"Downloads left today: {remaining}/{limit}"
        elif remaining is not None:
            downloads = f"Downloads left today: {remaining}"
        elif used is not None and limit is not None:
            downloads = f"Downloads today: {used}/{limit}"
        else:
            downloads = None
        p = first_value(["plan", "subscription", "tier", "product"])
        plan = f"Plan: {p}" if p is not None else None
        if credits is None and downloads is None and plan is None:
            status = f"Account tool ‘{tool_name}’ did not expose credits/download quota in a non-sensitive field."
        else:
            status = "Account summary loaded without exposing email or username."
        return SpliceAccountSnapshot(tool_name=tool_name, credits_text=credits, downloads_text=downloads,
                                     plan_text=plan, status_text=status)

    @staticmethod
    def _flatten_account_result(value: Any, prefix: str, out: dict[str, str]) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                nxt = key if not prefix else f"{prefix}.{key}"
                SpliceClient._flatten_account_result(child, nxt, out)
        elif isinstance(value, list):
            for i, child in enumerate(value):
                SpliceClient._flatten_account_result(child, f"{prefix}[{i}]", out)
        elif isinstance(value, (bool, int, float)):
            # JSON bools are NSNumbers in Foundation, so Swift's NSNumber branch wins.
            out[prefix] = _nsnumber_string(value)
        elif isinstance(value, str):
            out[prefix] = value

    @staticmethod
    def is_sensitive_account_key(key: str) -> bool:
        return ("email" in key or "username" in key or "user_name" in key or "display_name" in key
                or "full_name" in key or key.endswith(".name") or key == "name")

    # -- response parsing ----------------------------------------------------
    @staticmethod
    def samples_from_tool_result(result: Any) -> list[SpliceSample]:
        """Recursive structured parse, falling back to text/markdown; de-duplicated by id."""
        parsed: list[SpliceSample] = []
        SpliceClient._collect_samples(result, parsed)
        if not parsed:
            for text in SpliceClient.text_blocks(result):
                parsed.extend(SpliceClient.samples_from_text(text))
        seen: set[str] = set()
        out: list[SpliceSample] = []
        for s in parsed:
            if s.id not in seen:
                seen.add(s.id)
                out.append(s)
        return out

    @staticmethod
    def _collect_samples(value: Any, samples: list[SpliceSample]) -> None:
        if isinstance(value, dict):
            s = SpliceClient.sample_from_dict(value)
            if s is not None:
                samples.append(s)
            for child in value.values():
                SpliceClient._collect_samples(child, samples)
        elif isinstance(value, list):
            for child in value:
                SpliceClient._collect_samples(child, samples)

    @staticmethod
    def sample_from_dict(d: Mapping[str, Any]) -> Optional[SpliceSample]:
        S = SpliceClient
        name = S._string(d, ["name", "title", "displayName", "display_name", "filename", "fileName"])
        ident = S._string(d, ["id", "assetId", "asset_id", "sampleId", "sample_id", "soundId", "sound_id", "uuid"]) or name
        if name is None or ident is None:
            return None
        preview = S._url(d, ["previewURL", "previewUrl", "preview_url", "audioPreviewUrl", "audio_preview_url",
                             "preview", "audio", "audio_url", "mp3", "ogg", "stream_url", "streamUrl"])
        page = S._url(d, ["url", "pageURL", "pageUrl", "page_url", "permalink", "splice_url", "spliceUrl",
                          "web_url", "webUrl"])
        download = S._url(d, ["downloadURL", "downloadUrl", "download_url", "fileURL", "fileUrl", "file_url",
                              "download", "asset_url", "assetUrl"])
        local = S._url(d, ["path", "filePath", "file_path", "localPath", "local_path"])
        artwork = S._url(d, ["artworkURL", "artworkUrl", "artwork_url", "imageURL", "imageUrl", "image_url",
                             "coverURL", "coverUrl", "cover_url", "thumbnail", "thumbnail_url", "thumbnailUrl"])
        waveform = S._url(d, ["waveformURL", "waveformUrl", "waveform_url", "waveform", "waveform_image",
                              "waveformImage"])
        raw: dict[str, str] = {}
        for k, v in d.items():
            if isinstance(v, str):
                raw[k] = v
            elif isinstance(v, (bool, int, float)):
                raw[k] = _nsnumber_string(v)
        if "asset_uuid" not in raw:
            raw_uuid = S._string(d, ["asset_uuid", "assetUUID", "assetId", "asset_id", "uuid", "id", "sampleId",
                                     "sample_id", "soundId", "sound_id"])
            uuid = _valid_asset_uuid_client(raw_uuid) or _first_undashed_asset_uuid_client(raw_uuid or "")
            if uuid is None:
                for v in raw.values():
                    uuid = _first_asset_uuid(v) or _first_undashed_asset_uuid_client(v)
                    if uuid:
                        break
            if uuid is None:
                for u in (page, preview, download):
                    if u:
                        uuid = SpliceSample.asset_uuid_from_splice_url(u)
                        if uuid:
                            break
            if uuid:
                raw["asset_uuid"] = uuid
        return SpliceSample(
            id=ident, name=name, bpm=S._int(d, ["bpm", "tempo"]),
            key=S._string(d, ["key", "musicalKey", "musical_key"]),
            preview_url=preview, page_url=page, download_url=download, local_file_url=local,
            artwork_url=artwork, waveform_url=waveform,
            pack_name=S._string(d, ["pack", "packName", "pack_name", "collection", "collectionName", "samplePack",
                                    "sample_pack"]),
            creator_name=S._string(d, ["creator", "creatorName", "creator_name", "artist", "author", "vendor", "label"]),
            instrument=S._string(d, ["instrument", "instrumentName", "instrument_name", "category"]),
            sound_type=S._string(d, ["type", "soundType", "sound_type", "assetType", "asset_type", "kind"]),
            duration_seconds=S._double(d, ["duration", "durationSeconds", "duration_seconds", "length", "seconds"]),
            tags=tuple(S._string_array(d, ["tags", "labels", "genres", "instruments", "categories", "descriptors"])),
            raw=raw)

    @staticmethod
    def samples_from_text(text: str) -> list[SpliceSample]:
        js = SpliceClient.balanced_json(text)
        if js is not None:
            try:
                obj = json.loads(js)
            except ValueError:
                obj = None
            if obj is not None:
                return SpliceClient.samples_from_tool_result(obj)

        md = SpliceClient.samples_from_markdown_summary(text)
        if md:
            return md

        out: list[SpliceSample] = []
        for raw_line in text.splitlines():
            line = SpliceClient.cleaned_markdown_line(raw_line)
            if not line:
                continue
            if SpliceClient.is_splice_metadata_line(line):
                continue
            if len(line) > 3 and _SAMPLE_WORD_RE.search(line):
                page = first_url(line)
                name = SpliceClient.strip_urls(line)
                raw: dict[str, str] = {}
                if page:
                    raw["page_url"] = page
                    uuid = SpliceSample.asset_uuid_from_splice_url(page)
                    if uuid:
                        raw["asset_uuid"] = uuid
                identity = raw.get("asset_uuid") or page or f"text-{len(out)}-{abs(hash(line))}"
                out.append(SpliceSample(id=identity, name=name or "Splice sample", page_url=page, raw=raw))
        return out

    @staticmethod
    def samples_from_markdown_summary(text: str) -> list[SpliceSample]:
        """Parse Splice's markdown result summaries (numbered headings + metadata rows)."""
        drafts: list[_MarkdownSampleDraft] = []
        current = _MarkdownSampleDraft()

        def flush() -> None:
            nonlocal current
            if current.has_real_sample:
                drafts.append(current)
            current = _MarkdownSampleDraft()

        for raw in text.splitlines():
            line = SpliceClient.cleaned_markdown_line(raw)
            if not line:
                continue
            lower = line.lower()
            if SpliceClient.is_splice_header_or_noise_line(line):
                continue
            if SpliceClient.is_markdown_sample_heading(line):
                if current.has_real_sample:
                    flush()
                current.name = SpliceClient.sample_name_from_heading(line)
                continue
            if current.has_real_sample or SpliceClient.is_line_likely_sample_metadata(line):
                SpliceClient._parse_metadata_line(line, current)
                continue
            if _MD_FALLBACK_RE.search(lower):
                current.name = SpliceClient.strip_urls(line)
        flush()
        out = []
        for i, d in enumerate(drafts):
            s = d.make_sample(i)
            if s is not None:
                out.append(s)
        return out

    @staticmethod
    def _parse_metadata_line(line: str, draft: _MarkdownSampleDraft) -> None:
        normalized = line.replace("**", "").replace("__", "").strip()
        parts = [p.strip() for p in normalized.split("|")]
        parts = [p for p in parts if p]
        for part in parts or [normalized]:
            SpliceClient._parse_metadata_part(part, draft)

    @staticmethod
    def _parse_metadata_part(part: str, draft: _MarkdownSampleDraft) -> None:
        cleaned = part.strip()
        if not cleaned:
            return
        lower = cleaned.lower()
        url = first_url(cleaned)
        if url:
            if "preview" in lower or "stream" in lower or "audio" in lower:
                draft.preview = url
            elif "download" in lower or "file" in lower:
                draft.download = url
            else:
                draft.page = url
            if draft.asset_uuid is None:
                uuid = SpliceSample.asset_uuid_from_splice_url(url)
                if uuid:
                    draft.asset_uuid = uuid

        def value(label: str) -> Optional[str]:
            m = re.search(r"(?i)^" + re.escape(label) + r"\s*[:：]\s*(.+)$", cleaned)
            return m.group(1).strip() if m else None

        def first_of(*labels: str) -> Optional[str]:
            for lb in labels:
                v = value(lb)
                if v is not None:
                    return v
            return None

        v = first_of("asset uuid", "asset id", "uuid", "id")
        if v is not None:
            uuid = _valid_asset_uuid_client(v) or _first_asset_uuid(v) or _first_undashed_asset_uuid_client(v)
            if uuid:
                draft.asset_uuid = uuid
            else:
                u = first_url(v)
                if u:
                    # A page URL labelled "Asset UUID": never pass it as asset_uuid.
                    draft.page = u
                    uuid = SpliceSample.asset_uuid_from_splice_url(u)
                    if uuid:
                        draft.asset_uuid = uuid
            return
        v = first_of("name", "title", "sample", "sound")
        if v is not None:
            draft.name = SpliceClient.strip_urls(v)
            return
        v = first_of("pack", "collection")
        if v is not None:
            pieces = SpliceClient.strip_urls(v).split(" by ")
            draft.pack = pieces[0].strip()
            if len(pieces) > 1:
                draft.creator = " by ".join(pieces[1:]).strip()
            return
        v = first_of("creator", "artist", "label", "vendor")
        if v is not None:
            draft.creator = SpliceClient.strip_urls(v)
            return
        v = value("instrument")
        if v is not None:
            draft.instrument = SpliceClient.strip_urls(v)
            return
        v = first_of("type", "sound type", "kind")
        if v is not None:
            draft.type = SpliceClient.strip_urls(v).lower()
            return
        v = value("key")
        if v is not None:
            draft.key = SpliceClient.strip_urls(v)
            return
        v = first_of("tags", "genre", "genres")
        if v is not None:
            draft.tags.extend(SpliceClient.split_tags(SpliceClient.strip_urls(v)))
            return
        v = first_of("bpm", "tempo")
        if v is not None:
            draft.bpm = _swift_int(re.sub(r"[^0-9]", "", v))
            return
        v = first_of("duration", "length")
        if v is not None:
            draft.duration = SpliceClient.duration_seconds_from(v)
            return

        # Compact subtitle rows: "Sample Tools by Cr2 · loop".
        if draft.pack is None and ":" not in cleaned and (" · " in lower or " by " in lower):
            segments = [s.strip() for s in cleaned.split(" · ")]
            segments = [s for s in segments if s]
            if segments:
                by_parts = segments[0].split(" by ")
                draft.pack = by_parts[0].strip()
                if len(by_parts) > 1:
                    draft.creator = " by ".join(by_parts[1:]).strip()
            if len(segments) > 1:
                draft.type = segments[1].lower()
            return

        if draft.name is None and not SpliceClient.is_splice_metadata_line(cleaned) and "splice.com" not in lower:
            draft.name = SpliceClient.strip_urls(cleaned)

    @staticmethod
    def cleaned_markdown_line(raw: str) -> str:
        # Strip ** / __ BEFORE the leading bullet (see Swift comment): otherwise
        # "**Asset UUID:**" keeps a stray "*" and the anchored matcher fails.
        s = raw.strip().replace("**", "").replace("__", "")
        s = re.sub(r"^#{1,6}\s*", "", s)
        s = re.sub(r"^[-*•]+\s*", "", s)
        return s.strip()

    @staticmethod
    def sample_name_from_heading(line: str) -> str:
        return re.sub(r"^\d+[.)]\s*", "", line).strip()

    @staticmethod
    def is_markdown_sample_heading(line: str) -> bool:
        t = line.strip()
        return bool(_HEADING_FILE_RE.search(t)) or (bool(_HEADING_RE.search(t)) and "sample" not in t.lower())

    @staticmethod
    def is_line_likely_sample_metadata(line: str) -> bool:
        lower = line.lower()
        return (SpliceClient.is_splice_metadata_line(line) or " · loop" in lower or " · one-shot" in lower
                or " by " in lower or "asset uuid" in lower or "splice.com/sounds/sample" in lower)

    @staticmethod
    def is_splice_header_or_noise_line(line: str) -> bool:
        lower = line.lower()
        return (lower.startswith("search results") or lower.startswith("results for") or lower.startswith("here are")
                or lower == "samples" or lower == "search results")

    @staticmethod
    def split_tags(text: str) -> list[str]:
        pieces = re.split(r"[,/|·]", text.replace("#", ""))
        out = [p.strip().lower() for p in pieces]
        return [p for p in out if p and len(p) < 32]

    @staticmethod
    def strip_urls(text: str) -> str:
        return re.sub(r"https?://\S+", "", text).strip(" \t\n\r-–—|")

    @staticmethod
    def is_splice_metadata_line(line: str) -> bool:
        return bool(_METADATA_LINE_RE.search(line.lower()))

    @staticmethod
    def duration_seconds_from(text: str) -> Optional[float]:
        cleaned = text.strip().lower()
        if ":" in cleaned:
            parts = [_swift_double(p.strip(" \t")) for p in cleaned.split(":") if p]
            nums = [p for p in parts if p is not None]
            if len(nums) == 2:
                return nums[0] * 60 + nums[1]
            if len(nums) == 3:
                return nums[0] * 3600 + nums[1] * 60 + nums[2]
        numeric = re.sub(r"[^0-9.]", "", cleaned)
        return _swift_double(numeric)

    @staticmethod
    def text_blocks(value: Any) -> list[str]:
        """All text in a tool result (Swift ``textBlocks``; mirrors its duplicate walking)."""
        out: list[str] = []

        def walk(v: Any) -> None:
            if isinstance(v, dict):
                if v.get("type") == "text" and isinstance(v.get("text"), str):
                    out.append(v["text"])
                for child in v.values():
                    walk(child)
            elif isinstance(v, list):
                for child in v:
                    walk(child)
            elif isinstance(v, str):
                out.append(v)

        walk(value)
        return out

    @staticmethod
    def local_file_url_from_tool_result(result: Any) -> Optional[str]:
        for c in SpliceClient.urls_from(result):
            if _is_file_url(c) or _scheme(c) is None:
                if os.path.exists(_file_path(c)):
                    return c
        return None

    @staticmethod
    def remote_download_url_from_tool_result(result: Any) -> Optional[str]:
        """Prefer presigned/file URLs over splice.com sample *page* links."""
        candidates = [u for u in SpliceClient.urls_from(result) if _is_http(u)]
        for u in candidates:
            if SpliceClient.is_likely_download_url(u):
                return u
        for u in candidates:
            if "splice.com" not in (_host(u) or "").lower():
                return u
        return candidates[0] if candidates else None

    @staticmethod
    def is_likely_download_url(url: str) -> bool:
        s = url.lower()
        if ("x-amz-" in s or "amazonaws.com" in s or "cloudfront" in s or "googleapis" in s
                or "/download" in s or "response-content-disposition" in s):
            return True
        return _path_extension(url).lower() in ("wav", "mp3", "aif", "aiff", "flac", "ogg", "m4a", "zip")

    @staticmethod
    def is_explicit_download_failure(result: Any) -> bool:
        lower = SpliceClient.short_text(result).lower()
        return any(p in lower for p in _DOWNLOAD_FAILURE_PHRASES)

    @staticmethod
    def urls_from(value: Any) -> list[str]:
        """Every URL / absolute path found in a tool result, de-duplicated, in order."""
        out: list[str] = []
        seen: set[str] = set()

        def push(u: str) -> None:
            if u not in seen:
                seen.add(u)
                out.append(u)

        def add_raw(s: str) -> None:
            t = s.strip(" \n\t\"'<>")
            if not t:
                return
            if (t.startswith("/") or _DRIVE_RE.match(t)) and " " not in t:
                push(t)
                return
            if " " not in t and _swift_url_ok(t) and _scheme(t) is not None:
                push(t)

        def extract_embedded(s: str) -> None:
            for m in _MD_LINK_RE.finditer(s):
                if _swift_url_ok(m.group(1)):
                    push(m.group(1))
            for u in _detect_links(s):
                push(u)

        def walk(v: Any) -> None:
            if isinstance(v, str):
                add_raw(v)
                extract_embedded(v)
            elif isinstance(v, dict):
                for c in v.values():
                    walk(c)
            elif isinstance(v, list):
                for c in v:
                    walk(c)

        walk(value)
        return out

    @staticmethod
    def short_text(result: Any) -> str:
        text = " ".join(SpliceClient.text_blocks(result))
        return text[:500] + "…" if len(text) > 500 else text

    # -- dict accessors -------------------------------------------------------
    @staticmethod
    def _string(d: Mapping[str, Any], keys: Sequence[str]) -> Optional[str]:
        for k in keys:
            v = d.get(k)
            if isinstance(v, str) and v:
                return v
        return None

    @staticmethod
    def _int(d: Mapping[str, Any], keys: Sequence[str]) -> Optional[int]:
        for k in keys:
            v = d.get(k)
            if isinstance(v, bool):
                continue
            if isinstance(v, int):
                return v
            if isinstance(v, float):
                return int(math.floor(v + 0.5) if v >= 0 else math.ceil(v - 0.5))
            if isinstance(v, str):
                i = _swift_int(v)
                if i is not None:
                    return i
        return None

    @staticmethod
    def _double(d: Mapping[str, Any], keys: Sequence[str]) -> Optional[float]:
        for k in keys:
            v = d.get(k)
            if isinstance(v, bool):
                continue
            if isinstance(v, (int, float)):
                return float(v)
            if isinstance(v, str):
                f = _swift_double(v)
                if f is not None:
                    return f
        return None

    @staticmethod
    def _url(d: Mapping[str, Any], keys: Sequence[str]) -> Optional[str]:
        for k in keys:
            v = d.get(k)
            if isinstance(v, str):
                if _is_local_path(v):
                    return v
                if _swift_url_ok(v):
                    return v
        return None

    @staticmethod
    def _string_array(d: Mapping[str, Any], keys: Sequence[str]) -> list[str]:
        for k in keys:
            v = d.get(k)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, str)]
            if isinstance(v, str):
                return [p.strip(" \t") for p in v.split(",") if p]
        return []

    @staticmethod
    def balanced_json(text: str) -> Optional[str]:
        start = next((i for i, c in enumerate(text) if c in "{["), None)
        if start is None:
            return None
        open_c = text[start]
        close_c = "}" if open_c == "{" else "]"
        depth = 0
        in_string = False
        escaped = False
        for i in range(start, len(text)):
            c = text[i]
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = not in_string
            elif not in_string:
                if c == open_c:
                    depth += 1
                if c == close_c:
                    depth -= 1
                    if depth == 0:
                        return text[start:i + 1]
        return None
