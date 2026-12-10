"""Single-user OAuth 2.1 authorization server for Claude's custom connector.

Claude signs in here instead of carrying an API key in the URL. This module:
- publishes protected-resource and authorization-server metadata,
- sends the browser to Google sign-in only to learn who is signing in,
- accepts exactly one Google account (ALLOWED_EMAIL),
- issues its own access and refresh tokens to one pre-registered
  confidential client (Claude), with S256 PKCE.

Every artefact (the Google round-trip state, the authorization code, access
and refresh tokens) is an HS256 JWT signed with OAUTH_SIGNING_KEY, so the
server keeps no storage and any Cloud Run instance can verify any token.
Rotating OAUTH_SIGNING_KEY signs every client out (the kill switch).

Google's tokens are never stored or forwarded; Drive/Docs/Gmail access keeps
using the server's own refresh token (see auth.py).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode

import jwt
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

logger = logging.getLogger(__name__)

ALLOWED_EMAIL = "josh@josh.is"
CLAUDE_REDIRECT_URIS = frozenset({"https://claude.ai/api/mcp/auth_callback"})

MCP_PATH = "/mcp-oauth"
ISSUER_PATH = "/oauth"
PRM_PATH = "/.well-known/oauth-protected-resource" + MCP_PATH
AS_METADATA_PATH = "/.well-known/oauth-authorization-server" + ISSUER_PATH
AUTHORIZE_PATH = ISSUER_PATH + "/authorize"
GOOGLE_CALLBACK_PATH = ISSUER_PATH + "/google/callback"
TOKEN_PATH = ISSUER_PATH + "/token"
PUBLIC_PATHS = frozenset(
    {PRM_PATH, AS_METADATA_PATH, AUTHORIZE_PATH, GOOGLE_CALLBACK_PATH, TOKEN_PATH}
)

ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 60
TX_TTL = 600
_ALG = "HS256"
_MIN_KEY_LEN = 32


class InvalidToken(Exception):
    """A presented token is missing, malformed, expired, or not for us."""


@dataclass(frozen=True)
class OAuthConfig:
    base_url: str
    google_client_id: str
    google_client_secret: str
    signing_key: str
    claude_client_id: str
    claude_client_secret: str

    ENV_VARS = {
        "OAUTH_PUBLIC_BASE_URL": "base_url",
        "OAUTH_GOOGLE_CLIENT_ID": "google_client_id",
        "OAUTH_GOOGLE_CLIENT_SECRET": "google_client_secret",
        "OAUTH_SIGNING_KEY": "signing_key",
        "OAUTH_CLAUDE_CLIENT_ID": "claude_client_id",
        "OAUTH_CLAUDE_CLIENT_SECRET": "claude_client_secret",
    }

    def __post_init__(self) -> None:
        if len(self.signing_key) < _MIN_KEY_LEN:
            raise ValueError(
                f"OAuth signing key must be at least {_MIN_KEY_LEN} characters"
            )
        object.__setattr__(self, "base_url", self.base_url.rstrip("/"))

    @classmethod
    def from_env(cls) -> OAuthConfig | None:
        """None when OAuth is not configured at all; ValueError when partly."""
        values = {name: os.environ.get(name, "").strip() for name in cls.ENV_VARS}
        if not any(values.values()):
            return None
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise ValueError(
                "OAuth is partly configured; missing: " + ", ".join(missing)
            )
        return cls(**{cls.ENV_VARS[name]: value for name, value in values.items()})

    @property
    def resource(self) -> str:
        return self.base_url + MCP_PATH

    @property
    def issuer(self) -> str:
        return self.base_url + ISSUER_PATH

    @property
    def resource_metadata_url(self) -> str:
        return self.base_url + PRM_PATH


# --- Tokens -----------------------------------------------------------------


def _sign(cfg: OAuthConfig, claims: dict[str, Any]) -> str:
    return jwt.encode(claims, cfg.signing_key, algorithm=_ALG)


def _decode(cfg: OAuthConfig, token: str, typ: str, audience: str) -> dict[str, Any]:
    try:
        claims = jwt.decode(
            token,
            cfg.signing_key,
            algorithms=[_ALG],
            audience=audience,
            issuer=cfg.issuer,
            options={"require": ["exp", "iss", "aud", "typ"]},
        )
    except jwt.PyJWTError as exc:
        raise InvalidToken(str(exc)) from exc
    if claims.get("typ") != typ:
        raise InvalidToken(f"expected a {typ} token")
    return claims


def _base_claims(cfg: OAuthConfig, typ: str, aud: str, ttl: int, now: float | None):
    now = time.time() if now is None else now
    return {
        "iss": cfg.issuer,
        "aud": aud,
        "typ": typ,
        "iat": int(now),
        "exp": int(now) + ttl,
        "jti": secrets.token_urlsafe(16),
    }


def issue_access_token(cfg: OAuthConfig, sub: str, now: float | None = None) -> str:
    claims = _base_claims(cfg, "access", cfg.resource, ACCESS_TTL, now)
    claims["sub"] = sub
    return _sign(cfg, claims)


def issue_refresh_token(cfg: OAuthConfig, sub: str, now: float | None = None) -> str:
    claims = _base_claims(cfg, "refresh", cfg.issuer, REFRESH_TTL, now)
    claims.update(sub=sub, client_id=cfg.claude_client_id)
    return _sign(cfg, claims)


def verify_access_token(cfg: OAuthConfig, token: str) -> dict[str, Any]:
    """Return the claims of a valid access token for ALLOWED_EMAIL."""
    claims = _decode(cfg, token, "access", cfg.resource)
    if claims.get("sub") != ALLOWED_EMAIL:
        raise InvalidToken("token is not for the allowed account")
    return claims


class _UsedCodes:
    """Best-effort single-use for authorization codes on this instance.

    Codes live 60s and are bound to the PKCE verifier, so a replay on a
    different instance would still need the verifier; this closes the
    same-instance replay the test suite exercises.
    """

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def claim(self, jti: str, exp: float) -> bool:
        now = time.time()
        with self._lock:
            self._seen = {k: v for k, v in self._seen.items() if v > now}
            if jti in self._seen:
                return False
            self._seen[jti] = exp
            return True


# --- Google sign-in ---------------------------------------------------------


class GoogleIdentity(Protocol):
    def authorize_url(self, state: str, nonce: str) -> str: ...
    async def exchange_code(self, code: str) -> str: ...
    def verify_id_token(self, id_token: str) -> dict[str, Any]: ...


class GoogleSignIn:
    """Real Google OIDC: authorize redirect, code exchange, ID-token check."""

    AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
    TOKEN_URL = "https://oauth2.googleapis.com/token"

    def __init__(self, cfg: OAuthConfig) -> None:
        self._cfg = cfg
        self._redirect_uri = cfg.base_url + GOOGLE_CALLBACK_PATH
        self._response_mode = os.environ.get("OAUTH_GOOGLE_RESPONSE_MODE", "form_post")

    def authorize_url(self, state: str, nonce: str) -> str:
        params = {
            "client_id": self._cfg.google_client_id,
            "redirect_uri": self._redirect_uri,
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "nonce": nonce,
            "login_hint": ALLOWED_EMAIL,
            "prompt": "select_account",
        }
        if self._response_mode == "form_post":
            params["response_mode"] = "form_post"
        return self.AUTH_URL + "?" + urlencode(params)

    async def exchange_code(self, code: str) -> str:
        import httpx

        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(
                self.TOKEN_URL,
                data={
                    "code": code,
                    "client_id": self._cfg.google_client_id,
                    "client_secret": self._cfg.google_client_secret,
                    "redirect_uri": self._redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        if r.status_code != 200:
            raise InvalidToken(f"Google code exchange failed: HTTP {r.status_code}")
        id_token = r.json().get("id_token")
        if not id_token:
            raise InvalidToken("Google returned no id_token")
        return id_token

    def verify_id_token(self, id_token: str) -> dict[str, Any]:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token as google_id_token

        try:
            return google_id_token.verify_oauth2_token(
                id_token, google_requests.Request(), audience=self._cfg.google_client_id
            )
        except ValueError as exc:
            raise InvalidToken(f"Google ID token invalid: {exc}") from exc


# --- Routes -----------------------------------------------------------------


def _s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _redirect(uri: str, params: dict[str, str]) -> RedirectResponse:
    sep = "&" if "?" in uri else "?"
    clean = {k: v for k, v in params.items() if v}
    return RedirectResponse(uri + sep + urlencode(clean), status_code=302)


def _token_error(error: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error}, status_code=status, headers={"Cache-Control": "no-store"}
    )


def _client_credentials(request: Request, form) -> tuple[str, str]:
    header = request.headers.get("authorization", "")
    if header.startswith("Basic "):
        try:
            raw = base64.b64decode(header[6:]).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return "", ""
        client_id, _, client_secret = raw.partition(":")
        return client_id, client_secret
    return form.get("client_id", ""), form.get("client_secret", "")


def build_oauth_routes(cfg: OAuthConfig, google: GoogleIdentity | None = None) -> list[Route]:
    google = google or GoogleSignIn(cfg)
    used_codes = _UsedCodes()

    async def protected_resource_metadata(request: Request) -> Response:
        return JSONResponse(
            {
                "resource": cfg.resource,
                "authorization_servers": [cfg.issuer],
                "bearer_methods_supported": ["header"],
            }
        )

    async def authorization_server_metadata(request: Request) -> Response:
        return JSONResponse(
            {
                "issuer": cfg.issuer,
                "authorization_endpoint": cfg.base_url + AUTHORIZE_PATH,
                "token_endpoint": cfg.base_url + TOKEN_PATH,
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": [
                    "client_secret_post",
                    "client_secret_basic",
                ],
                "authorization_response_iss_parameter_supported": True,
            }
        )

    async def authorize(request: Request) -> Response:
        q = request.query_params
        client_id = q.get("client_id", "")
        redirect_uri = q.get("redirect_uri", "")
        state = q.get("state", "")
        # Unknown client or redirect: never redirect (open-redirect defence).
        if not hmac.compare_digest(client_id, cfg.claude_client_id):
            return PlainTextResponse("unknown client_id", status_code=400)
        if redirect_uri not in CLAUDE_REDIRECT_URIS:
            return PlainTextResponse("redirect_uri not allowed", status_code=400)

        def back(error: str) -> Response:
            return _redirect(redirect_uri, {"error": error, "state": state, "iss": cfg.issuer})

        if q.get("response_type") != "code":
            return back("unsupported_response_type")
        challenge = q.get("code_challenge", "")
        if not challenge or q.get("code_challenge_method") != "S256":
            return back("invalid_request")
        resource = q.get("resource")
        if resource and resource.rstrip("/") != cfg.resource:
            return back("invalid_target")

        nonce = secrets.token_urlsafe(16)
        tx = _base_claims(cfg, "tx", cfg.issuer, TX_TTL, None)
        tx.update(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            code_challenge=challenge,
            nonce=nonce,
        )
        return RedirectResponse(google.authorize_url(_sign(cfg, tx), nonce), status_code=302)

    async def google_callback(request: Request) -> Response:
        params = dict(request.query_params)
        if request.method == "POST":
            params.update(dict(await request.form()))
        try:
            tx = _decode(cfg, params.get("state", ""), "tx", cfg.issuer)
        except InvalidToken:
            return PlainTextResponse("sign-in expired or invalid; start again", status_code=400)

        def back(extra: dict[str, str]) -> Response:
            return _redirect(
                tx["redirect_uri"], {**extra, "state": tx["state"], "iss": cfg.issuer}
            )

        if params.get("error") or not params.get("code"):
            return back({"error": "access_denied"})
        try:
            claims = google.verify_id_token(await google.exchange_code(params["code"]))
        except InvalidToken as exc:
            logger.warning("Google sign-in failed: %s", exc)
            return back({"error": "access_denied"})

        email = str(claims.get("email", "")).lower()
        if (
            claims.get("nonce") != tx["nonce"]
            or claims.get("email_verified") is not True
            or email != ALLOWED_EMAIL
        ):
            logger.warning("Google sign-in refused for a non-allowed identity")
            return back({"error": "access_denied"})

        code = _base_claims(cfg, "code", cfg.issuer, CODE_TTL, None)
        code.update(
            sub=email,
            client_id=tx["client_id"],
            redirect_uri=tx["redirect_uri"],
            code_challenge=tx["code_challenge"],
        )
        return back({"code": _sign(cfg, code)})

    async def token(request: Request) -> Response:
        form = await request.form()
        client_id, client_secret = _client_credentials(request, form)
        if not (
            hmac.compare_digest(client_id, cfg.claude_client_id)
            and hmac.compare_digest(client_secret, cfg.claude_client_secret)
        ):
            return _token_error("invalid_client", status=401)

        grant = form.get("grant_type")
        if grant == "authorization_code":
            try:
                code = _decode(cfg, form.get("code", ""), "code", cfg.issuer)
            except InvalidToken:
                return _token_error("invalid_grant")
            if (
                code.get("client_id") != client_id
                or code.get("redirect_uri") != form.get("redirect_uri")
                or code.get("sub") != ALLOWED_EMAIL
                or not hmac.compare_digest(
                    _s256(form.get("code_verifier", "")), code.get("code_challenge", "")
                )
                or not used_codes.claim(code["jti"], code["exp"])
            ):
                return _token_error("invalid_grant")
            sub = code["sub"]
        elif grant == "refresh_token":
            try:
                refresh = _decode(cfg, form.get("refresh_token", ""), "refresh", cfg.issuer)
            except InvalidToken:
                return _token_error("invalid_grant")
            if refresh.get("client_id") != client_id or refresh.get("sub") != ALLOWED_EMAIL:
                return _token_error("invalid_grant")
            sub = refresh["sub"]
        else:
            return _token_error("unsupported_grant_type")

        return JSONResponse(
            {
                "access_token": issue_access_token(cfg, sub),
                "token_type": "Bearer",
                "expires_in": ACCESS_TTL,
                "refresh_token": issue_refresh_token(cfg, sub),
            },
            headers={"Cache-Control": "no-store"},
        )

    return [
        Route(PRM_PATH, protected_resource_metadata, methods=["GET"]),
        Route(AS_METADATA_PATH, authorization_server_metadata, methods=["GET"]),
        Route(AUTHORIZE_PATH, authorize, methods=["GET"]),
        Route(GOOGLE_CALLBACK_PATH, google_callback, methods=["GET", "POST"]),
        Route(TOKEN_PATH, token, methods=["POST"]),
    ]


def bearer_challenge(cfg: OAuthConfig, error: str | None = None) -> str:
    value = f'Bearer resource_metadata="{cfg.resource_metadata_url}"'
    if error:
        value += f', error="{error}"'
    return value
