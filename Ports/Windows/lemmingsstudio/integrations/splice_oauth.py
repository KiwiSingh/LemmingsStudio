"""Splice MCP OAuth 2.1 (PKCE) login – port of the OAuth code in ``App/App.swift``.

Swift sources: ``SpliceOAuthLoopbackServer`` (App.swift ~L55-158) and the
``// MARK: Splice MCP`` / ``// MARK: Splice OAuth`` sections of ``AppState``
(``prepareSpliceLocalOAuthCallback``, ``prepareSpliceMCPBrowserLogin``,
``fetchSpliceProtectedResourceMetadata``,
``fetchSpliceAuthorizationServerMetadata``, ``applySpliceAuthorizationMetadata``,
``registerSpliceMCPClientIfPossible``, ``beginSpliceOAuthLogin``,
``handleSpliceOAuthCallback``, ``exchangeSpliceOAuthCode``,
``persistSpliceOAuthSettings``, ``randomBase64URL``, ``pkceChallenge``,
``formURLEncoded``).

Flow (Windows):

1. :meth:`SpliceOAuthFlow.begin_login` starts a loopback HTTP listener on the
   first free port in 53682–53692 (path ``/splice-oauth``), so the redirect URI
   is ``http://127.0.0.1:<port>/splice-oauth``.  If that differs from the
   stored redirect URI the stored client id is dropped and the client is
   dynamically re-registered.
2. Discovery: protected-resource metadata (from the MCP endpoint's 401 body /
   ``WWW-Authenticate``) → authorization-server metadata → dynamic client
   registration (RFC 7591, public client, ``token_endpoint_auth_method=none``).
3. The browser is opened on the authorize URL (PKCE S256 + state).
4. :meth:`SpliceOAuthFlow.wait_for_callback` blocks until the browser hits the
   loopback listener, validates the callback and exchanges the code.
5. Access **and refresh** tokens are persisted in :class:`Settings`
   (``spliceBearerToken`` / ``spliceRefreshToken``); :meth:`refresh` renews the
   access token (the Swift app did not keep the refresh token).

Everything here is **blocking**; run it on a worker thread.  Status strings
are reported through ``on_status`` (called from whichever thread is running the
flow) and mirror the Swift ``spliceStatus`` messages.
"""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import queue
import secrets
import socket
import threading
import time
import urllib.parse
import webbrowser
from typing import Any, Callable, Iterable, Mapping, Optional

from .splice_mcp import (
    SpliceAuthRequired,
    SpliceBadResponse,
    SpliceError,
    SpliceNetworkError,
    SpliceOfficialMCP,
    Transport,
    first_url,
    header_value,
    urllib_transport,
)

__all__ = [
    "DEFAULT_LOOPBACK_PORTS",
    "CALLBACK_PATH",
    "random_base64url",
    "pkce_challenge",
    "form_url_encoded",
    "SpliceOAuthLoopbackServer",
    "SpliceOAuthFlow",
]

DEFAULT_LOOPBACK_PORTS: range = range(53682, 53693)  # Swift 53682...53692
CALLBACK_PATH = "/splice-oauth"

_CALLBACK_HTML = (
    "<!doctype html><html><head><meta charset=\"utf-8\"><title>LemmingsStudio Splice Login</title></head>"
    "<body style=\"font-family:'Segoe UI',-apple-system,BlinkMacSystemFont,sans-serif;padding:32px;"
    "background:#111;color:#eee\"><h2>Splice login received</h2><p>You can return to LemmingsStudio.</p>"
    "<script>setTimeout(function(){window.close();}, 900);</script></body></html>"
)


# ---------------------------------------------------------------------------
# PKCE / encoding helpers
# ---------------------------------------------------------------------------

def _b64url(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii").replace("+", "-").replace("/", "_").replace("=", "")


def random_base64url(byte_count: int) -> str:
    """Swift ``randomBase64URL(byteCount:)`` (CSPRNG bytes, base64url, no padding)."""
    return _b64url(secrets.token_bytes(byte_count))


def pkce_challenge(verifier: str) -> str:
    """Swift ``pkceChallenge(for:)`` – RFC 7636 S256 challenge."""
    return _b64url(hashlib.sha256(verifier.encode("utf-8")).digest())


def form_url_encoded(fields: Mapping[str, str]) -> str:
    """Swift ``formURLEncoded`` (unreserved chars ``A-Za-z0-9-._~`` left as-is)."""
    return "&".join(
        f"{urllib.parse.quote(k, safe='-._~')}={urllib.parse.quote(v, safe='-._~')}" for k, v in fields.items()
    )


# ---------------------------------------------------------------------------
# Loopback listener
# ---------------------------------------------------------------------------

class _ExclusiveHTTPServer(http.server.HTTPServer):
    # HTTPServer defaults to SO_REUSEADDR, which on Windows lets us bind a port
    # another process already owns.  We want "first *free* port" semantics.
    allow_reuse_address = False

    def server_bind(self) -> None:
        excl = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if excl is not None:
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, excl, 1)
            except OSError:
                pass
        super().server_bind()


class SpliceOAuthLoopbackServer:
    """Loopback OAuth redirect listener (Swift ``SpliceOAuthLoopbackServer``).

    Serves on ``127.0.0.1`` in a daemon thread.  Every ``GET /splice-oauth…``
    gets the "Splice login received" page, and its full URL is queued (see
    :meth:`wait`) and passed to ``on_callback`` (called on the server thread).
    """

    def __init__(self, on_callback: Optional[Callable[[str], None]] = None) -> None:
        self.on_callback = on_callback
        self._server: Optional[_ExclusiveHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._queue: "queue.Queue[str]" = queue.Queue()
        self.port: Optional[int] = None

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def redirect_uri(self) -> Optional[str]:
        return f"http://127.0.0.1:{self.port}{CALLBACK_PATH}" if self.port is not None else None

    def start(self, preferred_ports: Iterable[int] = DEFAULT_LOOPBACK_PORTS) -> str:
        """Bind the first free port and return ``http://127.0.0.1:<port>/splice-oauth``."""
        self.stop()
        owner = self
        last_error: Optional[BaseException] = None

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (stdlib API)
                path = urllib.parse.urlsplit(self.path).path
                if path.rstrip("/") != CALLBACK_PATH:
                    self._respond(404, "Not found")
                    return
                self._respond(200, _CALLBACK_HTML)
                url = f"http://127.0.0.1:{owner.port}{self.path}"
                owner._queue.put(url)
                if owner.on_callback is not None:
                    try:
                        owner.on_callback(url)
                    except Exception:
                        pass

            def _respond(self, status: int, body: str) -> None:
                data = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:  # silence stderr logging
                pass

        for port in preferred_ports:
            try:
                server = _ExclusiveHTTPServer(("127.0.0.1", port), Handler)
            except OSError as exc:
                last_error = exc
                continue
            self._server = server
            self.port = port
            self._thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2},
                                            name="SpliceOAuthLoopback", daemon=True)
            self._thread.start()
            return self.redirect_uri  # type: ignore[return-value]
        if last_error is not None:
            raise SpliceBadResponse(f"No localhost callback port was available: {last_error}")
        raise SpliceBadResponse("No localhost callback port was available.")

    def wait(self, timeout: Optional[float] = None) -> Optional[str]:
        """Block until a callback URL arrives (or ``timeout`` seconds pass)."""
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        self.port = None


# ---------------------------------------------------------------------------
# OAuth flow
# ---------------------------------------------------------------------------

class SpliceOAuthFlow:
    """High-level Splice OAuth login/refresh (AppState Splice OAuth methods).

    ``settings`` is a :class:`lemmingsstudio.core.settings.Settings` (or any
    object with ``get``/``set``/``update``/``remove``).  ``transport`` is the
    same injectable HTTP callable used by :mod:`splice_mcp`; ``open_browser``
    defaults to :func:`webbrowser.open`.
    """

    def __init__(self, settings: Any, transport: Optional[Transport] = None,
                 open_browser: Callable[[str], Any] = webbrowser.open,
                 on_status: Optional[Callable[[str], None]] = None,
                 on_connected: Optional[Callable[[str], None]] = None,
                 ports: Iterable[int] = DEFAULT_LOOPBACK_PORTS, timeout: float = 30.0) -> None:
        self.settings = settings
        self.transport: Transport = transport or urllib_transport
        self.open_browser = open_browser
        self.on_status = on_status
        self.on_connected = on_connected
        self.ports = list(ports)
        self.timeout = timeout
        self.status = ""
        self.state = ""
        self.code_verifier = ""
        self.loopback: Optional[SpliceOAuthLoopbackServer] = None
        self.reload_settings()

    # -- settings ---------------------------------------------------------
    def _s(self, key: str, default: str = "") -> str:
        v = self.settings.get(key)
        return default if v is None else str(v)

    def reload_settings(self) -> None:
        self.mcp_url = self._s("spliceMCPURL", SpliceOfficialMCP.endpoint) or SpliceOfficialMCP.endpoint
        self.client_id = self._s("spliceOAuthClientID")
        self.authorization_server = self._s("spliceOAuthAuthorizationServer", SpliceOfficialMCP.authorization_server)
        self.auth_url = self._s("spliceOAuthAuthURL")
        self.token_url = self._s("spliceOAuthTokenURL")
        self.registration_url = self._s("spliceOAuthRegistrationURL")
        self.redirect_uri = self._s("spliceOAuthRedirectURI")
        self.scope = self._s("spliceOAuthScope", SpliceOfficialMCP.default_scope) or SpliceOfficialMCP.default_scope
        self.last_auth_url = self._s("spliceLastAuthURL", SpliceOfficialMCP.landing)

    def persist_settings(self) -> None:
        """Swift ``persistSpliceOAuthSettings``."""
        self.settings.update({
            "spliceOAuthClientID": self.client_id,
            "spliceOAuthAuthorizationServer": self.authorization_server,
            "spliceOAuthAuthURL": self.auth_url,
            "spliceOAuthTokenURL": self.token_url,
            "spliceOAuthRegistrationURL": self.registration_url,
            "spliceOAuthRedirectURI": self.redirect_uri,
            "spliceOAuthScope": self.scope,
        })

    @property
    def bearer_token(self) -> str:
        return self._s("spliceBearerToken")

    @property
    def refresh_token(self) -> str:
        return self._s("spliceRefreshToken")

    def access_token_expires_soon(self, margin: float = 60.0) -> bool:
        """True if a stored expiry (``spliceTokenExpiresAt``) is within ``margin`` seconds."""
        exp = self.settings.get("spliceTokenExpiresAt")
        try:
            return bool(exp) and float(exp) - time.time() < margin
        except (TypeError, ValueError):
            return False

    def reset_to_official_remote_mcp(self) -> None:
        """Swift ``resetSpliceToOfficialRemoteMCP``."""
        self.mcp_url = SpliceOfficialMCP.endpoint
        self.last_auth_url = SpliceOfficialMCP.landing
        self.settings.set("spliceMCPURL", self.mcp_url)
        self.settings.remove("spliceBearerToken")
        self.settings.set("spliceLastAuthURL", self.last_auth_url)
        self._set_status("Using official Splice remote MCP endpoint")

    def _set_status(self, message: str) -> None:
        self.status = message
        if self.on_status is not None:
            self.on_status(message)

    # -- HTTP -------------------------------------------------------------
    def _http(self, method: str, url: str, headers: Mapping[str, str], body: Optional[bytes] = None
              ) -> tuple[int, Mapping[str, str], bytes]:
        try:
            return self.transport(method, url, headers, body, self.timeout)
        except SpliceError:
            raise
        except OSError as exc:
            raise SpliceNetworkError(f"Could not reach {url}: {exc}") from exc

    def fetch_json(self, url: str) -> dict[str, Any]:
        """Swift ``fetchJSON``."""
        status, _h, data = self._http("GET", url, {"Accept": "application/json"})
        if not 200 <= status < 300:
            raise SpliceBadResponse(f"HTTP {status} for {url}: {data.decode('utf-8', errors='replace')}")
        try:
            js = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            js = None
        if not isinstance(js, dict):
            raise SpliceBadResponse(f"Expected JSON from {url}.")
        return js

    # -- loopback -----------------------------------------------------------
    def prepare_local_callback(self) -> Optional[str]:
        """Start (or reuse) the loopback listener; swap the redirect URI if it changed.

        Swift ``prepareSpliceLocalOAuthCallback``: on macOS it switched to the
        ``lemmingsstudio://`` scheme; on Windows the loopback URI *is* the
        redirect URI.  Returns the redirect URI or None if no port was free.
        """
        if self.loopback is None or not self.loopback.running:
            server = SpliceOAuthLoopbackServer()
            try:
                server.start(self.ports)
            except SpliceError as exc:
                self._set_status(f"⚠️ Local OAuth callback listener failed: {exc}. "
                                 "The browser login cannot return to LemmingsStudio.")
                return None
            self.loopback = server
        uri = self.loopback.redirect_uri
        assert uri is not None
        if self.redirect_uri != uri:
            self.redirect_uri = uri
            self.client_id = ""
            self.settings.set("spliceOAuthRedirectURI", uri)
            self.settings.remove("spliceOAuthClientID")
            self._set_status(f"Using localhost OAuth callback {uri}. Re-registering OAuth client…")
        return uri

    def close(self) -> None:
        """Stop the loopback listener."""
        if self.loopback is not None:
            self.loopback.stop()
            self.loopback = None

    # -- discovery / registration -----------------------------------------
    def fetch_protected_resource_metadata(self) -> dict[str, Any]:
        """Swift ``fetchSpliceProtectedResourceMetadata``.

        GETs the MCP endpoint (Splice answers 401 with RFC 9728 metadata) and
        falls back to the ``resource_metadata`` URL in ``WWW-Authenticate``.
        Python addition: finally tries the RFC 9728 well-known URL.
        """
        url = self.mcp_url or SpliceOfficialMCP.endpoint
        status, headers, data = self._http("GET", url, {"Accept": "application/json"})
        try:
            js = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            js = None
        if isinstance(js, dict) and "authorization_servers" in js:
            return js
        raw = header_value(headers, "www-authenticate")
        if raw:
            meta = first_url(raw)
            if meta:
                return self.fetch_json(meta)
        parts = urllib.parse.urlsplit(url)
        if parts.scheme in ("http", "https") and parts.netloc:
            well_known = f"{parts.scheme}://{parts.netloc}/.well-known/oauth-protected-resource{parts.path.rstrip('/')}"
            try:
                js = self.fetch_json(well_known)
                if "authorization_servers" in js:
                    return js
            except SpliceError:
                pass
        raise SpliceBadResponse("Splice MCP did not return OAuth protected-resource metadata.")

    def fetch_authorization_server_metadata(self, auth_server: str) -> Optional[dict[str, Any]]:
        """Swift ``fetchSpliceAuthorizationServerMetadata`` (RFC 8414, then OIDC)."""
        if not auth_server or not urllib.parse.urlsplit(auth_server).scheme:
            return None
        base = auth_server.rstrip("/")
        for url in (base + "/.well-known/oauth-authorization-server", base + "/.well-known/openid-configuration"):
            try:
                js = self.fetch_json(url)
            except SpliceError:
                continue
            if "authorization_endpoint" in js:
                return js
        return None

    def apply_authorization_metadata(self, metadata: Mapping[str, Any]) -> None:
        """Swift ``applySpliceAuthorizationMetadata``."""
        if isinstance(metadata.get("authorization_endpoint"), str):
            self.auth_url = metadata["authorization_endpoint"]
        if isinstance(metadata.get("token_endpoint"), str):
            self.token_url = metadata["token_endpoint"]
        if isinstance(metadata.get("registration_endpoint"), str):
            self.registration_url = metadata["registration_endpoint"]
        scopes = metadata.get("scopes_supported")
        if isinstance(scopes, list) and scopes and all(isinstance(s, str) for s in scopes):
            wanted = [s for s in ("openid", "profile", "email", "offline_access") if s in scopes]
            self.scope = " ".join(wanted) if wanted else " ".join(scopes)
        self.persist_settings()

    def register_client_if_possible(self, metadata: Mapping[str, Any]) -> Optional[str]:
        """Swift ``registerSpliceMCPClientIfPossible`` (RFC 7591 dynamic registration)."""
        reg = metadata.get("registration_endpoint")
        registration = reg if isinstance(reg, str) else self.registration_url
        if not registration or not urllib.parse.urlsplit(registration).scheme:
            return None
        self._set_status("Registering LemmingsStudio as a Splice MCP OAuth client…")
        body = {
            "client_name": "LemmingsStudio",
            "redirect_uris": [self.redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": self.scope,
        }
        status, _h, data = self._http("POST", registration,
                                      {"Content-Type": "application/json", "Accept": "application/json"},
                                      json.dumps(body).encode("utf-8"))
        if not 200 <= status < 300:
            raise SpliceBadResponse(
                f"Dynamic client registration HTTP {status}: {data.decode('utf-8', errors='replace')}")
        try:
            js = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            js = None
        client_id = js.get("client_id") if isinstance(js, dict) else None
        if not isinstance(client_id, str) or not client_id:
            raise SpliceBadResponse("Dynamic client registration did not return client_id.")
        self.client_id = client_id
        self.settings.set("spliceOAuthClientID", client_id)
        self._set_status("Splice MCP OAuth client registered. Opening browser login…")
        return client_id

    def _is_configured(self) -> bool:
        return bool(self.client_id.strip()) and bool(self.auth_url) and bool(self.token_url)

    def discover(self, open_when_ready: bool = True) -> Optional[str]:
        """Swift ``prepareSpliceMCPBrowserLogin(openWhenReady:)``.

        Returns the authorize URL when it proceeded into :meth:`begin_login`.
        """
        self.prepare_local_callback()
        if not self.status.startswith("Using localhost"):
            self._set_status("Discovering Splice MCP OAuth metadata…")
        try:
            resource = self.fetch_protected_resource_metadata()
            servers = resource.get("authorization_servers")
            auth_server = (servers[0] if isinstance(servers, list) and servers and isinstance(servers[0], str)
                           else SpliceOfficialMCP.authorization_server)
            self.authorization_server = auth_server
            self.settings.set("spliceOAuthAuthorizationServer", auth_server)
            self.last_auth_url = auth_server
            self.settings.set("spliceLastAuthURL", auth_server)
            scopes = resource.get("scopes_supported")
            if isinstance(scopes, list) and scopes and all(isinstance(s, str) for s in scopes):
                self.scope = " ".join(scopes)

            metadata = self.fetch_authorization_server_metadata(auth_server)
            if metadata is not None:
                self.apply_authorization_metadata(metadata)
                if not self.client_id.strip():
                    self.register_client_if_possible(metadata)

            if not open_when_ready:
                self._set_status("Splice MCP auth metadata discovered.")
                return None
            if not self._is_configured():
                url = self.authorization_server or SpliceOfficialMCP.authorization_server
                self.last_auth_url = url
                self.settings.set("spliceLastAuthURL", url)
                self.open_browser(url)
                self._set_status(
                    "Splice returned protected-resource metadata, but no public dynamic client registration was "
                    "advertised. Opened the Splice authorization server; use the Splice Sounds plug-in or partner "
                    "credentials until Splice exposes native-app registration.")
                return None
            return self.begin_login()
        except SpliceError as exc:
            self._set_status(f"⚠️ Could not auto-discover Splice MCP auth metadata: {exc}. "
                             "Opening Splice MCP page instead.")
            self.open_browser(self.last_auth_url or SpliceOfficialMCP.landing)
            return None

    # -- login -----------------------------------------------------------------
    def build_authorization_url(self) -> Optional[str]:
        """Create fresh PKCE verifier/state and return the authorize URL."""
        parts = urllib.parse.urlsplit(self.auth_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return None
        self.code_verifier = random_base64url(32)
        self.state = random_base64url(16)
        challenge = pkce_challenge(self.code_verifier)
        self.persist_settings()
        items = [
            ("response_type", "code"),
            ("client_id", self.client_id),
            ("redirect_uri", self.redirect_uri),
            ("scope", self.scope),
            ("state", self.state),
            ("code_challenge", challenge),
            ("code_challenge_method", "S256"),
        ]
        query = urllib.parse.urlencode(items, quote_via=urllib.parse.quote, safe="")
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))

    def begin_login(self) -> Optional[str]:
        """Swift ``beginSpliceOAuthLogin`` – opens the browser; returns the authorize URL.

        Runs discovery/registration first if the client is not configured.
        Follow with :meth:`wait_for_callback`.
        """
        self.prepare_local_callback()
        if not self._is_configured():
            return self.discover(open_when_ready=True)
        url = self.build_authorization_url()
        if url is None:
            self._set_status("⚠️ OAuth authorize URL is invalid.")
            return None
        self._set_status("Opening Splice OAuth login…")
        try:
            opened = self.open_browser(url)
        except Exception as exc:  # webbrowser can raise on broken handlers
            self._set_status(f"⚠️ Splice OAuth cancelled or failed: {exc}")
            return None
        if opened is False:
            self._set_status("⚠️ Could not start Splice OAuth browser session.")
        return url

    def wait_for_callback(self, timeout: Optional[float] = 300.0) -> Optional[str]:
        """Block until the browser redirects back, then exchange the code.

        Returns the access token, or None (timeout / error; see ``status``).
        Stops the loopback listener afterwards.
        """
        if self.loopback is None:
            self._set_status("⚠️ Splice OAuth ended without a callback.")
            return None
        try:
            url = self.loopback.wait(timeout)
            if url is None:
                self._set_status("⚠️ Splice OAuth ended without a callback.")
                return None
            return self.handle_callback(url)
        finally:
            self.close()

    def handle_callback(self, url: str) -> Optional[str]:
        """Swift ``handleSpliceOAuthCallback``. Returns the access token on success."""
        expected = urllib.parse.urlsplit(self.redirect_uri)
        got = urllib.parse.urlsplit(url)
        if not expected.scheme:
            return None
        if expected.scheme in ("http", "https"):
            if (got.scheme, got.hostname, got.path) != (expected.scheme, expected.hostname, expected.path):
                return None
        elif got.scheme != expected.scheme:
            return None
        items = urllib.parse.parse_qsl(got.query, keep_blank_values=True)

        def first(name: str) -> Optional[str]:
            return next((v for k, v in items if k == name), None)

        error = first("error")
        if error is not None:
            self._set_status(f"⚠️ OAuth error: {error}")
            return None
        code = first("code") or ""
        returned_state = first("state") or ""
        if not code:
            self._set_status("⚠️ OAuth callback had no code.")
            return None
        if self.state and returned_state != self.state:
            self._set_status("⚠️ OAuth state mismatch.")
            return None
        return self.exchange_code(code)

    def exchange_code(self, code: str) -> Optional[str]:
        """Swift ``exchangeSpliceOAuthCode``; also stores the refresh token."""
        self.persist_settings()
        if urllib.parse.urlsplit(self.token_url).scheme not in ("http", "https"):
            self._set_status("⚠️ OAuth token URL is invalid.")
            return None
        self._set_status("Exchanging OAuth code…")
        try:
            access = self._token_request({
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": self.code_verifier,
            }, "OAuth token")
        except SpliceError as exc:
            self._set_status(f"⚠️ {exc}")
            return None
        self._set_status("OAuth connected — token saved for MCP requests")
        if self.on_connected is not None:
            self.on_connected(access)
        return access

    def refresh_access_token(self) -> str:
        """Use the stored refresh token to get a new access token (raises :class:`SpliceError`).

        Windows improvement: the Swift app dropped the refresh token.
        """
        refresh = self.refresh_token
        if not refresh:
            raise SpliceAuthRequired("No Splice refresh token is saved. Log in to Splice again.",
                                     SpliceOfficialMCP.landing)
        if urllib.parse.urlsplit(self.token_url).scheme not in ("http", "https"):
            raise SpliceBadResponse("OAuth token URL is invalid.")
        fields = {"grant_type": "refresh_token", "refresh_token": refresh}
        if self.client_id:
            fields["client_id"] = self.client_id
        return self._token_request(fields, "OAuth refresh")

    def refresh(self) -> Optional[str]:
        """Status-reporting wrapper around :meth:`refresh_access_token`."""
        self._set_status("Refreshing Splice OAuth token…")
        try:
            token = self.refresh_access_token()
        except SpliceError as exc:
            self._set_status(f"⚠️ {exc}")
            return None
        self._set_status("OAuth token refreshed — token saved for MCP requests")
        return token

    def _token_request(self, fields: Mapping[str, str], label: str) -> str:
        status, _h, data = self._http("POST", self.token_url,
                                      {"Content-Type": "application/x-www-form-urlencoded",
                                       "Accept": "application/json"},
                                      form_url_encoded(fields).encode("utf-8"))
        if not 200 <= status < 300:
            raise SpliceBadResponse(f"{label} HTTP {status}: {data.decode('utf-8', errors='replace')}")
        try:
            js = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            js = None
        access = js.get("access_token") if isinstance(js, dict) else None
        if not isinstance(access, str) or not access:
            raise SpliceBadResponse("OAuth token response did not contain access_token.")
        values: dict[str, Any] = {"spliceBearerToken": access}
        refresh = js.get("refresh_token")
        if isinstance(refresh, str) and refresh:
            values["spliceRefreshToken"] = refresh
        expires = js.get("expires_in")
        if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0:
            values["spliceTokenExpiresAt"] = time.time() + float(expires)
        self.settings.update(values)
        return access
