"""Ghost tools: newsletter stats and draft-only posts, key never exposed.

The Ghost Admin key can publish posts and email every subscriber, so the
guarantees here are enforced in code, not in tool descriptions:
- the only write is POST /posts/?source=html with status "draft";
- no tool output, error or log carries the key, an email address or a
  per-member row.
"""

import json

import httpx
import jwt
import pytest

from gsuite_mcp import ghost_ops

KID = "6489d3c2a1b2c3d4e5f60718"
SECRET_HEX = "a" * 16 + "0123456789abcdef" * 3
KEY = f"{KID}:{SECRET_HEX}"
BASE = "https://example.ghost.io"


def _client(handler):
    return ghost_ops.GhostAdmin(KEY, BASE, transport=httpx.MockTransport(handler))


def _dump(result) -> str:
    return json.dumps(result, default=str)


def _assert_clean(result):
    text = _dump(result)
    assert SECRET_HEX not in text
    assert KID not in text
    assert "@" not in text, text


# --- token -----------------------------------------------------------------


def test_token_is_hs256_with_kid_and_admin_audience():
    now = 1_700_000_000
    token = ghost_ops.make_token(KEY, now=now)
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "HS256"
    assert header["kid"] == KID
    claims = jwt.decode(
        token, bytes.fromhex(SECRET_HEX), algorithms=["HS256"],
        audience="/admin/", options={"verify_exp": False},
    )
    assert claims["iat"] == now
    assert claims["exp"] - claims["iat"] <= 300


@pytest.mark.parametrize("bad", ["", "no-colon", ":abc", f"{KID}:", f"{KID}:nothex!"])
def test_malformed_key_refused_without_echoing_it(bad):
    with pytest.raises(ghost_ops.GhostKeyError) as exc:
        ghost_ops.make_token(bad, now=1)
    if bad:
        assert bad not in str(exc.value)


def test_requests_carry_ghost_auth_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["Authorization"]
        seen["version"] = request.headers.get("Accept-Version")
        return httpx.Response(200, json={"members": [], "meta": {"pagination": {"total": 0}}})

    import asyncio
    asyncio.run(ghost_ops.subscriber_counts(_client(handler)))
    assert seen["auth"].startswith("Ghost ")
    assert seen["version"]


def test_not_configured_when_env_unset(monkeypatch):
    monkeypatch.delenv("GHOST_ADMIN_KEY", raising=False)
    assert ghost_ops.client_from_env() is None


# --- draft tool cannot publish or send ---------------------------------------


def _draft_handler(captured, status="draft"):
    def handler(request):
        captured.append(request)
        body = json.loads(request.content)
        post = body["posts"][0]
        return httpx.Response(201, json={"posts": [{
            "id": "post123", "uuid": "u", "title": post["title"],
            "status": status, "url": f"{BASE}/p/u/",
        }]})
    return handler


async def test_create_draft_sends_only_a_draft():
    captured = []
    result = await ghost_ops.create_draft(
        _client(_draft_handler(captured)), title="T", html="<p>x</p>", tags=["AI"],
    )
    assert len(captured) == 1
    req = captured[0]
    assert req.method == "POST"
    assert req.url.path == "/ghost/api/admin/posts/"
    assert dict(req.url.params) == {"source": "html"}
    post = json.loads(req.content)["posts"][0]
    assert post == {"title": "T", "html": "<p>x</p>", "status": "draft",
                    "tags": [{"name": "AI"}]}
    assert result["status"] == "draft"
    assert result["edit_url"] == f"{BASE}/ghost/#/editor/post/post123"
    _assert_clean(result)


@pytest.mark.parametrize("field", [
    "status", "published_at", "newsletter", "email_segment", "email_only",
    "send_email_when_published", "visibility",
])
async def test_create_draft_rejects_any_publish_or_send_argument(field):
    captured = []
    with pytest.raises(TypeError):
        await ghost_ops.create_draft(
            _client(_draft_handler(captured)), title="T", html="<p>x</p>",
            **{field: "published"},
        )
    assert captured == []


async def test_create_draft_tag_cannot_smuggle_fields():
    captured = []
    result = await ghost_ops.create_draft(
        _client(_draft_handler(captured)), title="T", html="<p>x</p>",
        tags=[{"name": "x", "status": "published"}],
    )
    assert result["error"] == "INVALID_TAGS"
    assert captured == []


async def test_create_draft_flags_a_non_draft_response_loudly():
    captured = []
    result = await ghost_ops.create_draft(
        _client(_draft_handler(captured, status="published")), title="T", html="<p>x</p>",
    )
    assert result["error"] == "NOT_A_DRAFT"


async def test_create_draft_requires_title_and_html():
    captured = []
    for kwargs in ({"title": " ", "html": "<p>x</p>"}, {"title": "T", "html": ""}):
        result = await ghost_ops.create_draft(_client(_draft_handler(captured)), **kwargs)
        assert result["error"] == "INVALID_INPUT"
    assert captured == []


@pytest.mark.parametrize("method,path,params", [
    ("PUT", "posts/abc/", {}),
    ("DELETE", "posts/abc/", {}),
    ("POST", "posts/", {"source": "html", "newsletter": "weekly"}),
    ("POST", "posts/", {"source": "html", "email_segment": "all"}),
    ("POST", "posts/abc/copy/", {}),
    ("POST", "members/", {}),
    ("GET", "members/", {"limit": "all"}),
    ("GET", "members/", {"limit": "15"}),
    ("GET", "settings/", {}),
    ("GET", "db/", {}),
])
async def test_client_refuses_anything_outside_the_allowlist(method, path, params):
    calls = []
    client = _client(lambda r: calls.append(r) or httpx.Response(200, json={}))
    with pytest.raises(ghost_ops.GhostRefused):
        await client.request(method, path, params)
    assert calls == []


def test_module_has_no_other_write_paths():
    source = open(ghost_ops.__file__).read()
    for word in ('"PUT"', '"DELETE"', '"PATCH"', '"newsletter"', "email_segment="):
        assert word not in source, word


# --- stats: aggregates only ------------------------------------------------


POSTS = {"posts": [
    {"id": "p1", "title": "Nobody's Quitting", "published_at": "2026-12-04T09:00:00.000Z",
     "url": f"{BASE}/nobodys-quitting/", "status": "published",
     "count": {"clicks": 41},
     "email": {"email_count": 1000, "delivered_count": 990, "opened_count": 495,
               "failed_count": 10, "track_opens": True, "status": "submitted",
               "from": "josh@example.com", "reply_to": "reply@example.com",
               "html": "<p>secret body josh@example.com</p>", "recipient_filter": "all"}},
    {"id": "p2", "title": "Web only", "published_at": "2026-11-27T09:00:00.000Z",
     "url": f"{BASE}/web-only/", "status": "published", "email": None},
], "meta": {"pagination": {"total": 2}}}


async def test_post_stats_returns_numbers_only():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=POSTS)

    result = await ghost_ops.post_stats(_client(handler), limit=5, since="2026-11-01")
    params = dict(seen[0].url.params)
    assert params["filter"] == "status:published+published_at:>='2026-11-01'"
    assert params["limit"] == "5"
    assert "email" in params["include"]
    first, second = result["posts"]
    assert first == {
        "title": "Nobody's Quitting", "published_at": "2026-12-04T09:00:00.000Z",
        "url": f"{BASE}/nobodys-quitting/", "emailed": True,
        "recipients": 1000, "delivered": 990, "failed": 10, "opens": 495,
        "open_rate": 0.5, "clicks": 41,
    }
    assert second["emailed"] is False and second["recipients"] is None
    assert "not_provided" in result
    _assert_clean(result)


async def test_post_stats_open_rate_none_when_tracking_off():
    data = json.loads(json.dumps(POSTS))
    data["posts"][0]["email"]["track_opens"] = False
    data["posts"][0]["email"]["opened_count"] = 0
    result = await ghost_ops.post_stats(_client(lambda r: httpx.Response(200, json=data)), limit=5)
    assert result["posts"][0]["opens"] is None
    assert result["posts"][0]["open_rate"] is None


async def test_post_stats_retries_without_clicks_when_unsupported():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        if "count.clicks" in request.url.params["include"]:
            return httpx.Response(400, json={"errors": [{"message": "bad include"}]})
        data = json.loads(json.dumps(POSTS))
        del data["posts"][0]["count"]
        return httpx.Response(200, json=data)

    result = await ghost_ops.post_stats(_client(handler), limit=5)
    assert len(seen) == 2
    assert result["posts"][0]["clicks"] is None
    assert "clicks" in result["not_provided"]


async def test_post_stats_rejects_bad_input():
    client = _client(lambda r: httpx.Response(200, json=POSTS))
    assert (await ghost_ops.post_stats(client, limit=0))["error"] == "INVALID_INPUT"
    assert (await ghost_ops.post_stats(client, limit=101))["error"] == "INVALID_INPUT"
    bad = await ghost_ops.post_stats(client, limit=5, since="2026-11-01'+status:draft")
    assert bad["error"] == "INVALID_DATE"


async def test_subscriber_counts_are_totals_only():
    seen = []
    totals = {None: 1200, "status:free": 1100, "status:paid": 90,
              "status:comped": 10, "subscribed:true": 1150}

    def handler(request):
        seen.append(dict(request.url.params))
        f = request.url.params.get("filter")
        return httpx.Response(200, json={
            "members": [{"id": "m1", "email": "reader@example.com", "name": "A Reader"}],
            "meta": {"pagination": {"total": totals[f], "limit": 1}},
        })

    result = await ghost_ops.subscriber_counts(_client(handler))
    assert result["counts"] == {"all": 1200, "free": 1100, "paid": 90,
                                "comped": 10, "newsletter_subscribers": 1150}
    assert all(p["limit"] == "1" for p in seen)
    _assert_clean(result)
    assert "reader" not in _dump(result).lower()


async def test_api_error_is_scrubbed():
    def handler(request):
        return httpx.Response(401, json={"errors": [{
            "message": f"Invalid token {KEY} for josh@example.com"}]})

    result = await ghost_ops.subscriber_counts(_client(handler))
    assert result["error"] == "GHOST_API_ERROR"
    assert result["status"] == 401
    _assert_clean(result)


async def test_network_error_is_scrubbed():
    def handler(request):
        raise httpx.ConnectError(f"boom {KEY}")

    result = await ghost_ops.post_stats(_client(handler), limit=1)
    assert result["error"] == "GHOST_UNREACHABLE"
    _assert_clean(result)


def test_key_never_logged(caplog):
    import asyncio
    caplog.set_level("DEBUG")

    def handler(request):
        return httpx.Response(500, json={"errors": [{"message": KEY}]})

    asyncio.run(ghost_ops.post_stats(_client(handler), limit=1))
    assert SECRET_HEX not in caplog.text
    assert "Ghost " + "ey" not in caplog.text


# --- draft HTML: refuse active content (a script in a draft runs in Ghost
# admin preview with the owner's session, which could publish or send) -----


@pytest.mark.parametrize("html", [
    "<p>x</p><script>fetch('/ghost/api/admin/posts/')</script>",
    "<SCRIPT src=//evil.example/x.js></SCRIPT>",
    "<iframe src='https://evil.example'></iframe>",
    "<object data='x'></object>",
    "<embed src='x'>",
    "<form action='x'><input></form>",
    "<img src=x onerror=alert(1)>",
    "<p ONCLICK='x()'>hi</p>",
    "<a href='javascript:alert(1)'>x</a>",
    "<a href=' JaVaScRiPt:alert(1)'>x</a>",
    "<a href='data:text/html;base64,PHNjcmlwdD4='>x</a>",
    "<svg><script>x</script></svg>",
    "<!--kg-card-begin: html--><div>raw</div><!--kg-card-end: html-->",
    "<meta http-equiv='refresh' content='0;url=https://evil.example'>",
    "<base href='https://evil.example/'>",
    "<link rel=stylesheet href=x>",
    "<style>body{}</style>",
])
async def test_create_draft_refuses_active_html(html):
    captured = []
    result = await ghost_ops.create_draft(_client(_draft_handler(captured)), title="T", html=html)
    assert result["error"] == "UNSAFE_HTML"
    assert captured == []


async def test_create_draft_allows_ordinary_newsletter_html():
    captured = []
    html = ("<h2>Nobody's Quitting</h2><p>Text with <a href='https://bls.gov/jolts'>a link</a>,"
            " <strong>bold</strong>, <em>em</em>.</p><ul><li>one</li></ul>"
            "<figure><img src='https://images.example/x.png' alt='chart'></figure>"
            "<blockquote>quote</blockquote><hr>")
    result = await ghost_ops.create_draft(_client(_draft_handler(captured)), title="T", html=html)
    assert "error" not in result
    assert len(captured) == 1
