"""Starlette middleware: OAuth bearer tokens on /mcp-oauth, 404 everywhere else.

The legacy API-key door (/mcp with `?key=` or a bearer API key) was removed in
phase 2 of the OAuth migration, because Cloud Run request logs recorded the key
in plain text. The only way in is now an access token issued by oauth_server.
"""

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from gsuite_mcp import oauth_server


class OAuthMiddleware(BaseHTTPMiddleware):
    """Gate every request.

    - The public sign-in endpoints (oauth_server.PUBLIC_PATHS) pass through.
    - /mcp-oauth needs a valid access token for the one allowed account.
    - Every other path, including the old /mcp door, returns 404 without
      looking at any credential.
    """

    def __init__(self, app, oauth: "oauth_server.OAuthConfig") -> None:
        super().__init__(app)
        self._oauth = oauth

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if path in oauth_server.PUBLIC_PATHS:
            return await call_next(request)
        if path == oauth_server.MCP_PATH or path.startswith(
            oauth_server.MCP_PATH + "/"
        ):
            return await self._dispatch_oauth(request, call_next)
        return JSONResponse({"error": "not_found"}, status_code=404)

    async def _dispatch_oauth(self, request: Request, call_next) -> Response:
        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={
                    "WWW-Authenticate": oauth_server.bearer_challenge(self._oauth)
                },
            )
        try:
            oauth_server.verify_access_token(
                self._oauth, auth_header[len("Bearer ") :]
            )
        except oauth_server.InvalidToken:
            return JSONResponse(
                {"error": "invalid_token"},
                status_code=401,
                headers={
                    "WWW-Authenticate": oauth_server.bearer_challenge(
                        self._oauth, error="invalid_token"
                    )
                },
            )
        return await call_next(request)
