"""Tests for lemmingsstudio.integrations.splice_oauth (fake transport + real loopback socket)."""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.parse
import urllib.request

import pytest

from lemmingsstudio.core.settings import Settings
from lemmingsstudio.integrations.splice_oauth import (
    SpliceOAuthFlow,
    SpliceOAuthLoopbackServer,
    form_url_encoded,
    pkce_challenge,
    random_base64url,
)

MCP = "https://mcp.splice.com/mcp"
AS = "https://mcp.splice.com"
PORTS = range(53682, 53693)


def test_pkce_challenge_s256():
    # SHA-256("abc") = ba7816bf...; base64url without padding.
    assert pkce_challenge("abc") == "ungWv48Bz-pBQUDeXa4iI7ADYaOWF3qctBD_YfIAFa0"
    v = random_base64url(32)
    assert len(v) == 43 and "=" not in v and "+" not in v and "/" not in v
    expected = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    assert pkce_challenge(v) == expected
    assert len(random_base64url(16)) == 22


def test_form_url_encoded():
    assert form_url_encoded({"a b": "x/y+z", "c": "~-._"}) == "a%20b=x%2Fy%2Bz&c=~-._"


class FakeAuthServer:
    def __init__(self, with_registration=True, www_auth_only=False):
        self.with_registration = with_registration
        self.www_auth_only = www_auth_only
        self.calls = []
        self.registered_redirects = []
        self.token_forms = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers), body))
        if url == MCP and method == "GET":
            meta = {"resource": MCP, "authorization_servers": [AS], "scopes_supported": ["openid", "x"]}
            if self.www_auth_only:
                return 401, {"WWW-Authenticate": 'Bearer resource_metadata="https://mcp.splice.com/.well-known/oauth-protected-resource/mcp"'}, b""
            return 401, {}, json.dumps(meta).encode()
        if url == "https://mcp.splice.com/.well-known/oauth-protected-resource/mcp":
            return 200, {}, json.dumps({"resource": MCP, "authorization_servers": [AS]}).encode()
        if url == AS + "/.well-known/oauth-authorization-server":
            md = {"issuer": AS, "authorization_endpoint": AS + "/authorize", "token_endpoint": AS + "/token",
                  "scopes_supported": ["openid", "profile", "email", "offline_access", "other"]}
            if self.with_registration:
                md["registration_endpoint"] = AS + "/register"
            return 200, {}, json.dumps(md).encode()
        if url == AS + "/register":
            reg = json.loads(body)
            assert headers["Content-Type"] == "application/json"
            self.registered_redirects.append(reg["redirect_uris"][0])
            assert reg["token_endpoint_auth_method"] == "none"
            assert reg["grant_types"] == ["authorization_code", "refresh_token"]
            return 201, {}, json.dumps({"client_id": f"client-{len(self.registered_redirects)}"}).encode()
        if url == AS + "/token":
            assert headers["Content-Type"] == "application/x-www-form-urlencoded"
            form = dict(urllib.parse.parse_qsl(body.decode()))
            self.token_forms.append(form)
            if form["grant_type"] == "authorization_code":
                return 200, {}, json.dumps({"access_token": "AT1", "refresh_token": "RT1", "expires_in": 3600}).encode()
            if form["grant_type"] == "refresh_token":
                if form["refresh_token"] != "RT1":
                    return 400, {}, b'{"error":"invalid_grant"}'
                return 200, {}, json.dumps({"access_token": "AT2", "refresh_token": "RT2"}).encode()
        return 404, {}, b"not found"


@pytest.fixture
def settings(tmp_path):
    return Settings(tmp_path / "settings.json")


def make_flow(settings, transport, opened):
    statuses = []
    flow = SpliceOAuthFlow(settings, transport=transport, open_browser=lambda u: opened.append(u) or True,
                           on_status=statuses.append, ports=PORTS)
    return flow, statuses


def test_discovery_registration_and_exchange(settings):
    fake = FakeAuthServer()
    opened = []
    connected = []
    flow, statuses = make_flow(settings, fake, opened)
    flow.on_connected = connected.append
    try:
        url = flow.begin_login()
        assert url is not None and opened == [url]
        redirect = flow.redirect_uri
        assert redirect.startswith("http://127.0.0.1:") and redirect.endswith("/splice-oauth")
        assert fake.registered_redirects == [redirect]
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        assert url.startswith(AS + "/authorize?")
        assert q["client_id"] == "client-1" and q["redirect_uri"] == redirect
        assert q["code_challenge_method"] == "S256"
        assert q["code_challenge"] == pkce_challenge(flow.code_verifier)
        assert q["scope"] == "openid profile email offline_access"
        assert q["state"] == flow.state
        assert settings.get("spliceOAuthClientID") == "client-1"
        assert settings.get("spliceOAuthTokenURL") == AS + "/token"
        assert settings.get("spliceOAuthRedirectURI") == redirect
        assert any(s.startswith("Using localhost OAuth callback") for s in statuses)
        assert "Splice MCP OAuth client registered. Opening browser login…" in statuses
        assert statuses[-1] == "Opening Splice OAuth login…"

        token = flow.handle_callback(f"{redirect}?code=C0DE&state={flow.state}")
        assert token == "AT1" and connected == ["AT1"]
        form = fake.token_forms[-1]
        assert form == {"grant_type": "authorization_code", "client_id": "client-1", "code": "C0DE",
                        "redirect_uri": redirect, "code_verifier": flow.code_verifier}
        assert settings.get("spliceBearerToken") == "AT1"
        assert settings.get("spliceRefreshToken") == "RT1"
        assert flow.status == "OAuth connected — token saved for MCP requests"

        assert flow.refresh() == "AT2"
        assert fake.token_forms[-1] == {"grant_type": "refresh_token", "refresh_token": "RT1", "client_id": "client-1"}
        assert settings.get("spliceRefreshToken") == "RT2"
        assert flow.status == "OAuth token refreshed — token saved for MCP requests"
        assert flow.refresh() is None and "invalid_grant" in flow.status
    finally:
        flow.close()


def test_www_authenticate_discovery(settings):
    fake = FakeAuthServer(www_auth_only=True)
    flow, _ = make_flow(settings, fake, [])
    assert flow.fetch_protected_resource_metadata()["authorization_servers"] == [AS]


def test_reregisters_when_redirect_changes(settings):
    settings.update({"spliceOAuthClientID": "old", "spliceOAuthRedirectURI": "lemmingsstudio://splice-oauth",
                     "spliceOAuthAuthURL": AS + "/authorize", "spliceOAuthTokenURL": AS + "/token"})
    fake = FakeAuthServer()
    flow, _ = make_flow(settings, fake, [])
    try:
        flow.begin_login()
        assert fake.registered_redirects == [flow.redirect_uri]
        assert flow.client_id == "client-1"
        # Same redirect again: no new registration.
        flow.begin_login()
        assert len(fake.registered_redirects) == 1
    finally:
        flow.close()


def test_no_registration_opens_auth_server(settings):
    fake = FakeAuthServer(with_registration=False)
    opened = []
    flow, _ = make_flow(settings, fake, opened)
    try:
        assert flow.begin_login() is None
        assert opened == [AS]
        assert flow.status.startswith("Splice returned protected-resource metadata, but no public dynamic client")
    finally:
        flow.close()


def test_discovery_failure_opens_landing(settings):
    opened = []
    flow, _ = make_flow(settings, lambda *a: (500, {}, b"down"), opened)
    try:
        flow.discover()
        assert flow.status.startswith("⚠️ Could not auto-discover Splice MCP auth metadata:")
        assert opened == ["https://splice.com/tools/mcp-server"]
    finally:
        flow.close()


def test_callback_validation(settings):
    flow, _ = make_flow(settings, FakeAuthServer(), [])
    flow.redirect_uri = "http://127.0.0.1:53682/splice-oauth"
    flow.state = "S"
    assert flow.handle_callback("http://127.0.0.1:53682/other?code=x") is None
    flow.handle_callback("http://127.0.0.1:53682/splice-oauth?error=access_denied")
    assert flow.status == "⚠️ OAuth error: access_denied"
    flow.handle_callback("http://127.0.0.1:53682/splice-oauth?state=S")
    assert flow.status == "⚠️ OAuth callback had no code."
    flow.handle_callback("http://127.0.0.1:53682/splice-oauth?code=x&state=BAD")
    assert flow.status == "⚠️ OAuth state mismatch."


def test_refresh_without_token(settings):
    flow, _ = make_flow(settings, FakeAuthServer(), [])
    assert flow.refresh() is None
    assert "refresh token" in flow.status


def test_loopback_listener_receives_code():
    got = []
    server = SpliceOAuthLoopbackServer(on_callback=got.append)
    try:
        uri = server.start(PORTS)
        assert uri == f"http://127.0.0.1:{server.port}/splice-oauth"
        # A second server must pick a different free port.
        other = SpliceOAuthLoopbackServer()
        try:
            assert other.start(PORTS) != uri
        finally:
            other.stop()
        with urllib.request.urlopen(uri + "?code=abc&state=xyz", timeout=5) as r:
            assert r.status == 200 and b"Splice login received" in r.read()
        assert server.wait(5) == uri + "?code=abc&state=xyz"
        assert got == [uri + "?code=abc&state=xyz"]
    finally:
        server.stop()
    assert not server.running


def test_full_flow_wait_for_callback_over_socket(settings):
    fake = FakeAuthServer()
    opened = []
    flow, _ = make_flow(settings, fake, opened)

    def browser():
        url = opened[0]
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        urllib.request.urlopen(f"{q['redirect_uri']}?code=LIVE&state={q['state']}", timeout=5).read()

    flow.begin_login()
    t = threading.Thread(target=browser)
    t.start()
    try:
        assert flow.wait_for_callback(timeout=5) == "AT1"
    finally:
        t.join()
        flow.close()
    assert fake.token_forms[-1]["code"] == "LIVE"
    assert flow.loopback is None


def test_wait_for_callback_timeout(settings):
    flow, _ = make_flow(settings, FakeAuthServer(), [])
    flow.prepare_local_callback()
    assert flow.wait_for_callback(timeout=0.2) is None
    assert flow.status == "⚠️ Splice OAuth ended without a callback."
