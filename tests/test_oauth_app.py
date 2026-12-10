"""End-to-end auth tests against the real app built by server.build_app.

Only one door: /mcp-oauth, which takes OAuth bearer tokens issued by
oauth_server for josh@josh.is only. The legacy API-key door at /mcp was
removed in phase 2 of the OAuth migration; every path that is not the
OAuth door or a public sign-in endpoint returns 404.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import TestClient

from tests.test_oauth_server import BASE, _cfg

EXPECTED_TOOL_COUNT = 35

API_KEY = "legacy-key-123"
MCP_HEADERS = {
    "accept": "application/json, text/event-stream",
    "content-type": "application/json",
}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


def _rpc_result(response):
    """Parse a JSON or SSE MCP response body into the JSON-RPC result."""
    text = response.text
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
        text = data[-1]
    return json.loads(text)["result"]


@pytest.fixture
def app_client():
    from gsuite_mcp.server import build_app

    cfg = _cfg()
    app = build_app(oauth=cfg)
    with TestClient(app, follow_redirects=False) as client:
        yield client, cfg


def _access_token(cfg, sub="josh@josh.is"):
    from gsuite_mcp.oauth_server import issue_access_token

    return issue_access_token(cfg, sub=sub)


# --- New door: /mcp-oauth ---------------------------------------------------


def test_oauth_door_without_token_returns_401_with_metadata_pointer(app_client):
    client, _ = app_client
    r = client.post("/mcp-oauth", json=TOOLS_LIST, headers=MCP_HEADERS)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == (
        f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp-oauth"'
    )


def test_oauth_door_rejects_garbage_token(app_client):
    client, _ = app_client
    r = client.post(
        "/mcp-oauth",
        json=TOOLS_LIST,
        headers={**MCP_HEADERS, "authorization": "Bearer garbage"},
    )
    assert r.status_code == 401
    assert 'error="invalid_token"' in r.headers["www-authenticate"]


def test_oauth_door_rejects_token_for_another_account(app_client):
    client, cfg = app_client
    token = _access_token(cfg, sub="someone@gmail.com")
    r = client.post(
        "/mcp-oauth",
        json=TOOLS_LIST,
        headers={**MCP_HEADERS, "authorization": f"Bearer {token}"},
    )
    assert r.status_code == 401


def test_oauth_door_rejects_legacy_api_key(app_client):
    client, _ = app_client
    r = client.post(
        "/mcp-oauth",
        json=TOOLS_LIST,
        headers={**MCP_HEADERS, "authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 401
    r = client.post(f"/mcp-oauth?key={API_KEY}", json=TOOLS_LIST, headers=MCP_HEADERS)
    assert r.status_code == 401


def test_oauth_door_with_valid_token_lists_all_tools(app_client):
    client, cfg = app_client
    r = client.post(
        "/mcp-oauth",
        json=TOOLS_LIST,
        headers={**MCP_HEADERS, "authorization": f"Bearer {_access_token(cfg)}"},
    )
    assert r.status_code == 200, r.text
    assert len(_rpc_result(r)["tools"]) == EXPECTED_TOOL_COUNT


def test_oauth_door_with_valid_token_calls_a_tool(app_client):
    client, cfg = app_client
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "get_file_metadata", "arguments": {"file_id": "abc"}},
    }
    fake_meta = {"id": "abc", "name": "x.txt", "mimeType": "text/plain"}
    with patch("gsuite_mcp.server.drive_ops.get_file_metadata", new=AsyncMock(return_value=fake_meta)), \
         patch("gsuite_mcp.server.auth.get_drive_service"):
        r = client.post(
            "/mcp-oauth",
            json=call,
            headers={**MCP_HEADERS, "authorization": f"Bearer {_access_token(cfg)}"},
        )
    assert r.status_code == 200, r.text
    result = _rpc_result(r)
    assert result.get("isError") is not True, result
    assert "x.txt" in json.dumps(result)


def test_oauth_public_endpoints_need_no_credential(app_client):
    client, _ = app_client
    assert client.get("/.well-known/oauth-protected-resource/mcp-oauth").status_code == 200
    assert client.get("/.well-known/oauth-authorization-server/oauth").status_code == 200


# --- Legacy door removed --------------------------------------------------


def test_legacy_door_rejects_query_key(app_client):
    client, _ = app_client
    r = client.post(f"/mcp?key={API_KEY}", json=TOOLS_LIST, headers=MCP_HEADERS)
    assert r.status_code == 404


def test_legacy_door_rejects_bearer_key(app_client):
    client, _ = app_client
    r = client.post(
        "/mcp", json=TOOLS_LIST, headers={**MCP_HEADERS, "authorization": f"Bearer {API_KEY}"}
    )
    assert r.status_code == 404


def test_legacy_door_rejects_even_a_valid_oauth_token(app_client):
    client, cfg = app_client
    r = client.post(
        "/mcp",
        json=TOOLS_LIST,
        headers={**MCP_HEADERS, "authorization": f"Bearer {_access_token(cfg)}"},
    )
    assert r.status_code == 404


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/warmup",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/mcp",
        "/.well-known/oauth-authorization-server",
        "/.well-known/openid-configuration",
    ],
)
def test_every_other_path_404s_without_credential(app_client, path):
    client, _ = app_client
    assert client.get(path).status_code == 404


def test_build_app_requires_oauth_config():
    from gsuite_mcp.server import build_app

    with pytest.raises(ValueError):
        build_app(oauth=None)


# --- Startup ----------------------------------------------------------------


def _clear_env(monkeypatch):
    from gsuite_mcp.oauth_server import OAuthConfig

    for name in [*OAuthConfig.ENV_VARS, "GSUITE_MCP_API_KEY", "GDRIVE_MCP_API_KEY"]:
        monkeypatch.delenv(name, raising=False)


def test_main_starts_with_oauth_config_and_no_api_key(monkeypatch):
    from gsuite_mcp import server
    from gsuite_mcp.oauth_server import OAuthConfig

    _clear_env(monkeypatch)
    monkeypatch.setattr(OAuthConfig, "from_env", classmethod(lambda cls: _cfg()))
    with patch("uvicorn.run") as run:
        server.main()
    run.assert_called_once()


def test_main_refuses_to_start_without_oauth_config(monkeypatch):
    from gsuite_mcp import server

    _clear_env(monkeypatch)
    monkeypatch.setenv("GSUITE_MCP_API_KEY", API_KEY)
    with patch("uvicorn.run") as run, pytest.raises(SystemExit):
        server.main()
    run.assert_not_called()


def test_ghost_tools_listed_and_draft_tool_has_no_publish_inputs(app_client):
    client, cfg = app_client
    r = client.post(
        "/mcp-oauth",
        json=TOOLS_LIST,
        headers={**MCP_HEADERS, "authorization": f"Bearer {_access_token(cfg)}"},
    )
    tools = {t["name"]: t for t in _rpc_result(r)["tools"]}
    assert {"ghost_post_stats", "ghost_subscriber_counts", "ghost_create_draft"} <= set(tools)
    assert not any(n.startswith("ghost_") and n not in {
        "ghost_post_stats", "ghost_subscriber_counts", "ghost_create_draft"} for n in tools)
    props = set(tools["ghost_create_draft"]["inputSchema"]["properties"])
    assert props == {"title", "html", "tags"}
