"""Ghost Admin API: newsletter stats and draft-only posts.

The Ghost Admin key can publish posts and email every subscriber. It comes
from the GHOST_ADMIN_KEY env var (mounted from Secret Manager secret
ghost-admin-key) and never appears in tool output, errors or logs.

Guardrails, enforced here rather than in tool descriptions:
- GhostAdmin.request is the only way to reach Ghost, and it allows exactly
  three calls: GET posts/ (published stats), GET members/ with limit=1
  (totals from pagination, rows discarded), and POST posts/ with only
  source=html. Anything else raises GhostRefused before any network call.
- create_draft builds the post body itself with status hard-coded to
  "draft"; it takes no status, date, newsletter or email argument, and a
  response that is not a draft is reported as NOT_A_DRAFT.
- Stats are copied field by field from an allowlist of counts, so sender
  addresses, email bodies and member rows never reach the caller.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urlsplit
from typing import Any, Optional

import httpx
import jwt

logger = logging.getLogger(__name__)

DEFAULT_ADMIN_URL = "https://ai-newsletter.ghost.io"
ACCEPT_VERSION = "v5.0"
TOKEN_LIFETIME_S = 300
TIMEOUT_S = 30.0

# Fields Ghost does not provide through the Admin API for posts.
NOT_PROVIDED_ALWAYS = ["unique_clicks", "unsubscribes_per_post", "per_link_clicks"]

_EMAIL_RE = re.compile(r"[^\s@<>\"']+@[^\s@<>\"']+")
_KID_RE = re.compile(r"^[0-9a-fA-F]{6,}$")


class GhostKeyError(ValueError):
    """The configured key is malformed. The message never contains the key."""


class GhostRefused(Exception):
    """A call outside the allowlist was attempted. Nothing was sent."""


def _split_key(raw: str) -> tuple[str, bytes]:
    if not raw or raw.count(":") != 1:
        raise GhostKeyError("Ghost Admin key must look like <id>:<hex secret>")
    kid, secret_hex = raw.split(":")
    if not kid or not _KID_RE.match(kid) or not secret_hex:
        raise GhostKeyError("Ghost Admin key must look like <id>:<hex secret>")
    try:
        secret = bytes.fromhex(secret_hex)
    except ValueError:
        raise GhostKeyError("Ghost Admin key secret is not hex") from None
    return kid, secret


def make_token(raw_key: str, now: Optional[int] = None) -> str:
    """Short-lived Admin API JWT: HS256, kid header, aud /admin/, 5 minutes."""
    kid, secret = _split_key(raw_key)
    iat = int(time.time()) if now is None else int(now)
    return jwt.encode(
        {"iat": iat, "exp": iat + TOKEN_LIFETIME_S, "aud": "/admin/"},
        secret,
        algorithm="HS256",
        headers={"kid": kid, "typ": "JWT"},
    )


def _allowed(method: str, path: str, params: dict[str, str]) -> bool:
    if method == "GET" and path == "posts/":
        return set(params) <= {"filter", "order", "limit", "include"} and \
            params.get("filter", "").startswith("status:published")
    if method == "GET" and path == "members/":
        return params.get("limit") == "1" and set(params) <= {"limit", "filter"}
    if method == "POST" and path == "posts/":
        return params == {"source": "html"}
    return False


class GhostAdmin:
    """Minimal Admin API client. request() refuses anything not allowlisted."""

    def __init__(self, raw_key: str, base_url: str,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        _split_key(raw_key)  # fail fast on a malformed key
        self._key = raw_key
        self._base = base_url.rstrip("/")
        self._transport = transport

    @property
    def base_url(self) -> str:
        return self._base

    def scrub(self, text: str) -> str:
        kid, _ = _split_key(self._key)
        secret_hex = self._key.split(":", 1)[1]
        for s in (self._key, secret_hex, kid):
            text = text.replace(s, "[redacted]")
        text = re.sub(r"Ghost\s+[\w\-\.]+", "Ghost [redacted]", text)
        return _EMAIL_RE.sub("[address]", text)

    async def request(self, method: str, path: str, params: dict[str, str],
                      json_body: Optional[dict] = None) -> httpx.Response:
        if not _allowed(method, path, params):
            raise GhostRefused(f"{method} {path} is not allowed")
        headers = {
            "Authorization": f"Ghost {make_token(self._key)}",
            "Accept-Version": ACCEPT_VERSION,
        }
        async with httpx.AsyncClient(transport=self._transport, timeout=TIMEOUT_S) as http:
            return await http.request(
                method, f"{self._base}/ghost/api/admin/{path}",
                params=params, headers=headers, json=json_body,
            )


def client_from_env() -> Optional[GhostAdmin]:
    raw = os.environ.get("GHOST_ADMIN_KEY", "").strip()
    if not raw:
        return None
    base = os.environ.get("GHOST_ADMIN_URL", "").strip() or DEFAULT_ADMIN_URL
    return GhostAdmin(raw, base)


def _not_configured() -> dict[str, Any]:
    return {"error": "GHOST_NOT_CONFIGURED",
            "message": "GHOST_ADMIN_KEY is not set on the server."}


async def _call(client: GhostAdmin, method: str, path: str, params: dict[str, str],
                json_body: Optional[dict] = None) -> tuple[Optional[dict], Optional[dict]]:
    """Return (data, None) on success or (None, error dict). Errors are scrubbed."""
    try:
        resp = await client.request(method, path, params, json_body)
    except GhostRefused:
        raise
    except httpx.HTTPError as exc:
        msg = client.scrub(f"{type(exc).__name__}: {exc}")
        logger.warning("ghost %s %s unreachable: %s", method, path, msg)
        return None, {"error": "GHOST_UNREACHABLE", "message": msg}
    if resp.status_code >= 400:
        try:
            errs = resp.json().get("errors") or [{}]
            detail = str(errs[0].get("message") or errs[0].get("context") or "")
        except ValueError:
            detail = ""
        msg = client.scrub(detail)[:300]
        logger.warning("ghost %s %s failed %s: %s", method, path, resp.status_code, msg)
        return None, {"error": "GHOST_API_ERROR", "status": resp.status_code, "message": msg}
    try:
        return resp.json(), None
    except ValueError:
        return None, {"error": "GHOST_API_ERROR", "status": resp.status_code,
                      "message": "response was not JSON"}


def _int_or_none(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _post_row(p: dict) -> dict[str, Any]:
    email = p.get("email") if isinstance(p.get("email"), dict) else None
    counts = p.get("count") if isinstance(p.get("count"), dict) else {}
    row: dict[str, Any] = {
        "title": str(p.get("title") or ""),
        "published_at": p.get("published_at"),
        "url": p.get("url"),
        "emailed": email is not None,
        "recipients": None, "delivered": None, "failed": None,
        "opens": None, "open_rate": None,
        "clicks": _int_or_none(counts.get("clicks")),
    }
    if email:
        row["recipients"] = _int_or_none(email.get("email_count"))
        row["delivered"] = _int_or_none(email.get("delivered_count"))
        row["failed"] = _int_or_none(email.get("failed_count"))
        if email.get("track_opens") is not False:
            row["opens"] = _int_or_none(email.get("opened_count"))
        if row["opens"] is not None and row["delivered"]:
            row["open_rate"] = round(row["opens"] / row["delivered"], 4)
    return row


async def post_stats(client: Optional[GhostAdmin], limit: int = 10,
                     since: Optional[str] = None) -> dict[str, Any]:
    if client is None:
        return _not_configured()
    if not isinstance(limit, int) or not 1 <= limit <= 100:
        return {"error": "INVALID_INPUT", "message": "limit must be 1 to 100"}
    flt = "status:published"
    if since is not None:
        try:
            day = date.fromisoformat(since)
        except (TypeError, ValueError):
            return {"error": "INVALID_DATE", "message": "since must be YYYY-MM-DD"}
        flt += f"+published_at:>='{day.isoformat()}'"
    params = {"filter": flt, "order": "published_at desc", "limit": str(limit),
              "include": "email,count.clicks"}
    data, err = await _call(client, "GET", "posts/", params)
    clicks_supported = True
    if err and err.get("status") in (400, 422):
        params["include"] = "email"
        clicks_supported = False
        data, err = await _call(client, "GET", "posts/", params)
    if err:
        return err
    rows = [_post_row(p) for p in (data or {}).get("posts") or [] if isinstance(p, dict)]
    not_provided = list(NOT_PROVIDED_ALWAYS)
    if not clicks_supported or all(r["clicks"] is None for r in rows):
        not_provided.insert(0, "clicks")
    return {"posts": rows, "count": len(rows), "since": since,
            "not_provided": not_provided}


_MEMBER_FILTERS = {
    "all": None,
    "free": "status:free",
    "paid": "status:paid",
    "comped": "status:comped",
    "newsletter_subscribers": "subscribed:true",
}


async def subscriber_counts(client: Optional[GhostAdmin]) -> dict[str, Any]:
    if client is None:
        return _not_configured()
    counts: dict[str, Optional[int]] = {}
    for name, flt in _MEMBER_FILTERS.items():
        params = {"limit": "1"}
        if flt:
            params["filter"] = flt
        data, err = await _call(client, "GET", "members/", params)
        if err:
            return err
        pag = ((data or {}).get("meta") or {}).get("pagination") or {}
        counts[name] = _int_or_none(pag.get("total"))
    return {"counts": counts}


# Draft HTML is checked against an allowlist. Active content in a draft
# (script, event handlers, javascript: links, raw HTML cards) would run in
# Ghost admin preview with the owner's session, which can publish and send,
# so it would defeat the draft-only guarantee. Refused, never rewritten.
_ALLOWED_TAGS = frozenset("""
    p br h1 h2 h3 h4 h5 h6 a strong b em i u s del ins blockquote ul ol li hr
    img figure figcaption code pre span div sub sup table thead tbody tfoot tr
    th td small mark caption
""".split())
_ALLOWED_ATTRS = frozenset(
    "href src alt title class width height colspan rowspan target rel".split())
_URL_ATTRS = frozenset({"href", "src"})
_SAFE_SCHEMES = frozenset({"", "http", "https", "mailto"})
_CTRL_RE = re.compile(r"[\x00-\x20\x7f]+")


class _HtmlCheck(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []

    def _tag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag not in _ALLOWED_TAGS:
            self.problems.append(f"<{tag}> is not allowed")
            return
        for name, value in attrs:
            if name not in _ALLOWED_ATTRS:
                self.problems.append(f"attribute {name} on <{tag}> is not allowed")
            elif name in _URL_ATTRS:
                scheme = urlsplit(_CTRL_RE.sub("", value or "")).scheme.lower()
                if scheme not in _SAFE_SCHEMES:
                    self.problems.append(f"{scheme}: URL in {name} is not allowed")

    def handle_starttag(self, tag, attrs):
        self._tag(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        self._tag(tag, attrs)

    def handle_endtag(self, tag):
        if tag not in _ALLOWED_TAGS:
            self.problems.append(f"</{tag}> is not allowed")

    def handle_comment(self, data):
        self.problems.append("HTML comments (including Ghost HTML cards) are not allowed")

    def handle_decl(self, decl):
        self.problems.append("declarations are not allowed")

    def handle_pi(self, data):
        self.problems.append("processing instructions are not allowed")

    def unknown_decl(self, data):
        self.problems.append("CDATA and unknown declarations are not allowed")


def html_problems(html: str) -> list[str]:
    """Reasons this draft HTML is refused; empty means it is allowed."""
    check = _HtmlCheck()
    check.feed(html)
    check.close()
    return sorted(set(check.problems))


async def create_draft(client: Optional[GhostAdmin], title: str, html: str,
                       tags: Optional[list[str]] = None) -> dict[str, Any]:
    if client is None:
        return _not_configured()
    if not isinstance(title, str) or not title.strip() \
            or not isinstance(html, str) or not html.strip():
        return {"error": "INVALID_INPUT", "message": "title and html are required"}
    problems = html_problems(html)
    if problems:
        return {"error": "UNSAFE_HTML",
                "message": "Draft HTML may only use plain formatting tags, "
                           "links and images: " + "; ".join(problems[:5])}
    post: dict[str, Any] = {"title": title, "html": html, "status": "draft"}
    if tags:
        if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
            return {"error": "INVALID_TAGS", "message": "tags must be a list of tag names"}
        post["tags"] = [{"name": t.strip()} for t in tags]
    data, err = await _call(client, "POST", "posts/", {"source": "html"}, {"posts": [post]})
    if err:
        return err
    created = ((data or {}).get("posts") or [{}])[0]
    post_id = str(created.get("id") or "")
    result = {
        "id": post_id,
        "title": created.get("title"),
        "status": created.get("status"),
        "edit_url": f"{client.base_url}/ghost/#/editor/post/{post_id}",
    }
    if created.get("status") != "draft":
        result["error"] = "NOT_A_DRAFT"
        result["message"] = ("Ghost reports this post is not a draft. Check it in "
                             "Ghost admin now.")
        logger.error("ghost create_draft returned status %r for %s",
                     created.get("status"), post_id)
    return result
