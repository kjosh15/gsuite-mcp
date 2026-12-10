"""Tests for the single-user OAuth authorization server (oauth_server.py).

The server is its own OAuth authorization server for Claude's connector and
uses Google sign-in only to learn who is signing in. Every artefact (Google
round-trip state, authorization code, access token, refresh token) is a
signed JWT, so there is no storage. Only josh@josh.is may ever get a token.
"""

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

BASE = "https://mcp.example.test"
CLAUDE_CALLBACK = "https://claude.ai/api/mcp/auth_callback"
SIGNING_KEY = "k" * 48


def _cfg(**overrides):
    from gsuite_mcp.oauth_server import OAuthConfig

    values = dict(
        base_url=BASE,
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        signing_key=SIGNING_KEY,
        claude_client_id="claude-ai",
        claude_client_secret="claude-secret",
    )
    values.update(overrides)
    return OAuthConfig(**values)


class FakeGoogle:
    """Stands in for Google: returns an ID token whose claims the test sets."""

    def __init__(self, email="josh@josh.is", email_verified=True):
        self.email = email
        self.email_verified = email_verified
        self.last_nonce = None
        self.exchanged_codes = []

    def authorize_url(self, state: str, nonce: str) -> str:
        self.last_nonce = nonce
        return f"https://accounts.google.test/auth?state={state}&nonce={nonce}"

    async def exchange_code(self, code: str) -> str:
        self.exchanged_codes.append(code)
        return "fake-id-token"

    def verify_id_token(self, id_token: str) -> dict:
        assert id_token == "fake-id-token"
        return {
            "email": self.email,
            "email_verified": self.email_verified,
            "nonce": self.last_nonce,
        }


def _client(google=None, cfg=None):
    from gsuite_mcp.oauth_server import build_oauth_routes

    cfg = cfg or _cfg()
    google = google or FakeGoogle()
    app = Starlette(routes=build_oauth_routes(cfg, google))
    return TestClient(app, follow_redirects=False), cfg, google


def _pkce():
    verifier = "v" * 64
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def _authorize_params(challenge, **overrides):
    params = {
        "response_type": "code",
        "client_id": "claude-ai",
        "redirect_uri": CLAUDE_CALLBACK,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "claude-state",
        "resource": f"{BASE}/mcp-oauth",
    }
    params.update(overrides)
    return params


def _sign_in(client, google_state_via="form"):
    """Run authorize -> Google callback. Returns (claude redirect URL, verifier)."""
    verifier, challenge = _pkce()
    r = client.get("/oauth/authorize", params=_authorize_params(challenge))
    assert r.status_code == 302, r.text
    google_url = urlparse(r.headers["location"])
    state = parse_qs(google_url.query)["state"][0]
    if google_state_via == "form":
        r = client.post(
            "/oauth/google/callback", data={"state": state, "code": "g-code"}
        )
    else:
        r = client.get(
            "/oauth/google/callback", params={"state": state, "code": "g-code"}
        )
    return r, verifier


def _get_tokens(client):
    r, verifier = _sign_in(client)
    assert r.status_code == 302, r.text
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    r = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE_CALLBACK,
            "code_verifier": verifier,
            "client_id": "claude-ai",
            "client_secret": "claude-secret",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


# --- Config -----------------------------------------------------------------


def test_from_env_returns_none_when_nothing_configured(monkeypatch):
    from gsuite_mcp.oauth_server import OAuthConfig

    for name in OAuthConfig.ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    assert OAuthConfig.from_env() is None


def test_from_env_fails_fast_when_partly_configured(monkeypatch):
    from gsuite_mcp.oauth_server import OAuthConfig

    for name in OAuthConfig.ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OAUTH_PUBLIC_BASE_URL", BASE)
    with pytest.raises(ValueError, match="OAUTH_SIGNING_KEY"):
        OAuthConfig.from_env()


def test_short_signing_key_is_refused():
    with pytest.raises(ValueError, match="signing key"):
        _cfg(signing_key="short")


# --- Discovery metadata -----------------------------------------------------


def test_protected_resource_metadata_points_at_our_authorization_server():
    client, cfg, _ = _client()
    r = client.get("/.well-known/oauth-protected-resource/mcp-oauth")
    assert r.status_code == 200
    body = r.json()
    assert body["resource"] == f"{BASE}/mcp-oauth"
    assert body["authorization_servers"] == [f"{BASE}/oauth"]


def test_authorization_server_metadata():
    client, _, _ = _client()
    r = client.get("/.well-known/oauth-authorization-server/oauth")
    assert r.status_code == 200
    body = r.json()
    assert body["issuer"] == f"{BASE}/oauth"
    assert body["authorization_endpoint"] == f"{BASE}/oauth/authorize"
    assert body["token_endpoint"] == f"{BASE}/oauth/token"
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert "none" not in body["token_endpoint_auth_methods_supported"]
    assert "registration_endpoint" not in body
    assert body["authorization_response_iss_parameter_supported"] is True


# --- Authorize --------------------------------------------------------------


def test_authorize_redirects_to_google():
    client, _, google = _client()
    _, challenge = _pkce()
    r = client.get("/oauth/authorize", params=_authorize_params(challenge))
    assert r.status_code == 302
    assert r.headers["location"].startswith("https://accounts.google.test/auth")
    assert google.last_nonce


@pytest.mark.parametrize(
    "override",
    [{"client_id": "someone-else"}, {"redirect_uri": "https://evil.test/cb"}],
)
def test_authorize_refuses_unknown_client_or_redirect_without_redirecting(override):
    client, _, _ = _client()
    _, challenge = _pkce()
    r = client.get("/oauth/authorize", params=_authorize_params(challenge, **override))
    assert r.status_code == 400


@pytest.mark.parametrize(
    "override,error",
    [
        ({"code_challenge_method": "plain"}, "invalid_request"),
        ({"code_challenge": ""}, "invalid_request"),
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"resource": "https://other.test/mcp"}, "invalid_target"),
    ],
)
def test_authorize_bad_params_redirect_back_with_error(override, error):
    client, _, _ = _client()
    _, challenge = _pkce()
    r = client.get("/oauth/authorize", params=_authorize_params(challenge, **override))
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert r.headers["location"].startswith(CLAUDE_CALLBACK)
    assert q["error"] == [error]
    assert q["state"] == ["claude-state"]


# --- Google callback --------------------------------------------------------


@pytest.mark.parametrize("via", ["form", "query"])
def test_google_callback_for_josh_returns_code_to_claude(via):
    client, _, _ = _client()
    r, _ = _sign_in(client, google_state_via=via)
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith(CLAUDE_CALLBACK)
    q = parse_qs(urlparse(loc).query)
    assert q["state"] == ["claude-state"]
    assert q["iss"] == [f"{BASE}/oauth"]
    assert q["code"][0]


def test_google_callback_rejects_any_other_account():
    client, _, _ = _client(google=FakeGoogle(email="someone@gmail.com"))
    r, _ = _sign_in(client)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["access_denied"]
    assert "code" not in q


def test_google_callback_rejects_unverified_email():
    client, _, _ = _client(google=FakeGoogle(email_verified=False))
    r, _ = _sign_in(client)
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["access_denied"]


def test_google_callback_rejects_nonce_mismatch():
    google = FakeGoogle()
    client, _, _ = _client(google=google)
    _, challenge = _pkce()
    r = client.get("/oauth/authorize", params=_authorize_params(challenge))
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    google.last_nonce = "a-different-nonce"
    r = client.post("/oauth/google/callback", data={"state": state, "code": "g"})
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["access_denied"]


def test_google_callback_rejects_forged_state():
    client, _, _ = _client()
    forged = jwt.encode({"typ": "tx"}, "wrong-key" * 6, algorithm="HS256")
    r = client.post("/oauth/google/callback", data={"state": forged, "code": "g"})
    assert r.status_code == 400


def test_google_callback_passes_google_error_back_to_claude():
    client, _, _ = _client()
    _, challenge = _pkce()
    r = client.get("/oauth/authorize", params=_authorize_params(challenge))
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = client.post(
        "/oauth/google/callback", data={"state": state, "error": "access_denied"}
    )
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["access_denied"]


# --- Token endpoint ---------------------------------------------------------


def test_code_exchange_returns_access_and_refresh_tokens():
    client, cfg, _ = _client()
    tokens = _get_tokens(client)
    assert tokens["token_type"] == "Bearer"
    assert tokens["expires_in"] == 3600
    assert tokens["refresh_token"]
    from gsuite_mcp.oauth_server import verify_access_token

    assert verify_access_token(cfg, tokens["access_token"])["sub"] == "josh@josh.is"


def test_token_response_is_not_cached():
    client, _, _ = _client()
    r, verifier = _sign_in(client)
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    r = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CLAUDE_CALLBACK,
            "code_verifier": verifier,
        },
        auth=("claude-ai", "claude-secret"),
    )
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"


def _exchange(client, code, verifier, **overrides):
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CLAUDE_CALLBACK,
        "code_verifier": verifier,
        "client_id": "claude-ai",
        "client_secret": "claude-secret",
    }
    data.update(overrides)
    return client.post("/oauth/token", data=data)


def _fresh_code(client):
    r, verifier = _sign_in(client)
    return parse_qs(urlparse(r.headers["location"]).query)["code"][0], verifier


def test_code_exchange_rejects_wrong_client_secret():
    client, _, _ = _client()
    code, verifier = _fresh_code(client)
    r = _exchange(client, code, verifier, client_secret="nope")
    assert r.status_code == 401
    assert r.json()["error"] == "invalid_client"


def test_code_exchange_rejects_wrong_pkce_verifier():
    client, _, _ = _client()
    code, _ = _fresh_code(client)
    r = _exchange(client, code, "w" * 64)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


def test_code_exchange_rejects_redirect_mismatch():
    client, _, _ = _client()
    code, verifier = _fresh_code(client)
    r = _exchange(client, code, verifier, redirect_uri="https://claude.ai/other")
    assert r.json()["error"] == "invalid_grant"


def test_code_cannot_be_used_twice():
    client, _, _ = _client()
    code, verifier = _fresh_code(client)
    assert _exchange(client, code, verifier).status_code == 200
    r = _exchange(client, code, verifier)
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


def test_refresh_token_cannot_be_used_as_code():
    client, _, _ = _client()
    tokens = _get_tokens(client)
    _, verifier = _pkce()
    r = _exchange(client, tokens["refresh_token"], verifier)
    assert r.json()["error"] == "invalid_grant"


def test_refresh_returns_new_tokens():
    client, cfg, _ = _client()
    tokens = _get_tokens(client)
    r = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": "claude-ai",
            "client_secret": "claude-secret",
        },
    )
    assert r.status_code == 200, r.text
    from gsuite_mcp.oauth_server import verify_access_token

    assert verify_access_token(cfg, r.json()["access_token"])["sub"] == "josh@josh.is"
    assert r.json()["refresh_token"]


def test_refresh_rejects_access_token_and_garbage():
    client, _, _ = _client()
    tokens = _get_tokens(client)
    for bad in (tokens["access_token"], "garbage"):
        r = client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": bad,
                "client_id": "claude-ai",
                "client_secret": "claude-secret",
            },
        )
        assert r.status_code == 400
        assert r.json()["error"] == "invalid_grant"


def test_refresh_token_for_another_account_is_rejected():
    from gsuite_mcp.oauth_server import issue_refresh_token

    cfg = _cfg()
    client, _, _ = _client(cfg=cfg)
    forged = issue_refresh_token(cfg, sub="someone@gmail.com")
    r = client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": forged,
            "client_id": "claude-ai",
            "client_secret": "claude-secret",
        },
    )
    assert r.json()["error"] == "invalid_grant"


def test_unsupported_grant_type():
    client, _, _ = _client()
    r = client.post(
        "/oauth/token",
        data={
            "grant_type": "client_credentials",
            "client_id": "claude-ai",
            "client_secret": "claude-secret",
        },
    )
    assert r.json()["error"] == "unsupported_grant_type"


# --- Access token verification ----------------------------------------------


def test_verify_access_token_rejects_other_account():
    from gsuite_mcp.oauth_server import InvalidToken, issue_access_token, verify_access_token

    cfg = _cfg()
    token = issue_access_token(cfg, sub="someone@gmail.com")
    with pytest.raises(InvalidToken):
        verify_access_token(cfg, token)


def test_verify_access_token_rejects_expired():
    from gsuite_mcp.oauth_server import InvalidToken, issue_access_token, verify_access_token

    cfg = _cfg()
    token = issue_access_token(cfg, sub="josh@josh.is", now=time.time() - 7200)
    with pytest.raises(InvalidToken):
        verify_access_token(cfg, token)


def test_verify_access_token_rejects_wrong_signing_key():
    from gsuite_mcp.oauth_server import InvalidToken, issue_access_token, verify_access_token

    token = issue_access_token(_cfg(signing_key="x" * 48), sub="josh@josh.is")
    with pytest.raises(InvalidToken):
        verify_access_token(_cfg(), token)


def test_verify_access_token_rejects_refresh_token():
    from gsuite_mcp.oauth_server import InvalidToken, issue_refresh_token, verify_access_token

    cfg = _cfg()
    with pytest.raises(InvalidToken):
        verify_access_token(cfg, issue_refresh_token(cfg, sub="josh@josh.is"))


def test_verify_access_token_rejects_wrong_audience():
    from gsuite_mcp.oauth_server import InvalidToken, issue_access_token, verify_access_token

    token = issue_access_token(_cfg(base_url="https://other.test"), sub="josh@josh.is")
    with pytest.raises(InvalidToken):
        verify_access_token(_cfg(), token)
