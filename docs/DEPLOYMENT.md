# Deployment Runbook

> **Note:** The Python package was renamed from `gdrive-mcp` to `gsuite-mcp`
> (module: `gsuite_mcp`). GCP infrastructure names (project ID
> `gdrive-mcp-492818`, Cloud Run service `gdrive-mcp`, Secret Manager keys,
> service URL) are **not** renamed — changing them would require downtime and
> client reconfiguration.

This document describes how `gsuite-mcp` is deployed and how to operate it.
**Do not commit secret values to this file.** Use the placeholder names as
written and rely on Secret Manager for the real values.

## Topology

```
┌──────────────────┐    HTTPS + Bearer    ┌──────────────────────────────┐
│ MCP client       │ ───────────────────► │ Cloud Run service            │
│ (Claude Desktop  │                      │ gdrive-mcp (us-central1)     │
│  via mcp-remote) │                      │ project: gdrive-mcp-492818   │
└──────────────────┘                      └──────────────┬───────────────┘
                                                         │ OAuth user creds
                                                         ▼
                                            ┌─────────────────────────┐
                                            │ Google Drive / Docs /   │
                                            │ Sheets / Gmail APIs as  │
                                            │ josh@josh.is            │
                                            └─────────────────────────┘
```

- **GCP project:** `gdrive-mcp-492818`
- **Region:** `us-central1`
- **Cloud Run service:** `gdrive-mcp`
- **Service URL:** `https://gdrive-mcp-1055579418514.us-central1.run.app`
- **MCP endpoint:** `POST /mcp` (no trailing slash — `/mcp/` 307-redirects and most curl-style clients drop the body on redirect)
- **Runtime service account:** `1055579418514-compute@developer.gserviceaccount.com` (default Compute SA, granted `secretAccessor` on each secret below)
- **Identity the server acts as:** `josh@josh.is` (Workspace user — the OAuth refresh token was minted by this account)

## Availability (keep-warm)

The service runs at `min-instances=0` (scale-to-zero) — an idle instance is shut
down after ~15 min, and the next connect eats a cold boot (~4–13s to Uvicorn, plus
MCP/OAuth init). MCP clients frequently **time out attaching** against a cold start,
which showed up as the scheduled daily routine failing to connect (once a ~12h
overnight zero-instance gap). Root cause was purely scale-to-zero cold start — not
OOM, not crashes (98/100 instance starts were `AUTOSCALING – no capacity`; no
memory-limit terminations).

Fix: a **Cloud Scheduler keep-warm job** pings the service every 5 min so one
instance always stays warm. Under Cloud Run's request-based billing (CPU throttled,
the default here) this costs ~$0 — far inside the free tier — versus ~$8/mo for
`min-instances=1`.

```bash
# The job (already created — for reference)
gcloud scheduler jobs create http gdrive-mcp-keepwarm \
  --project=gdrive-mcp-492818 --location=us-central1 \
  --schedule="*/5 * * * *" \
  --uri="https://gdrive-mcp-6y4n7a6f2a-uc.a.run.app/" \
  --http-method=GET --attempt-deadline=30s \
  --description="Keep gdrive-mcp warm to avoid scale-to-zero cold starts at scheduled MCP connect"

# Inspect / pause / remove
gcloud scheduler jobs describe gdrive-mcp-keepwarm --location=us-central1 --project=gdrive-mcp-492818
gcloud scheduler jobs pause   gdrive-mcp-keepwarm --location=us-central1 --project=gdrive-mcp-492818
gcloud scheduler jobs delete  gdrive-mcp-keepwarm --location=us-central1 --project=gdrive-mcp-492818
```

- The ping is **unauthenticated**, so the app returns **401** — which still reaches
  the container and keeps it warm. Consequently the Scheduler console shows the job
  as **"Failed" on every run**; that is expected and does **not** mean warming is
  broken. To make it show green, add an unauthenticated `/healthz`→200 endpoint (not
  yet implemented) or point `--uri` at `.../?key=<api-key>` (embeds the key in the
  job config — it already appears in request logs via the `?key=` param either way).
- Every-5-min pings sit ~3× inside the ~15-min idle window, so a single missed/late
  ping won't drop the instance. Don't lengthen past ~5 min. For a hard guarantee
  instead of the margin approach, use `gcloud run services update gdrive-mcp
  --min-instances=1` (~$8/mo).

### OAuth-refresh warmup (`/warmup`)

The keep-warm ping above only warms the container process — it's unauthenticated,
so it never calls `auth.get_credentials()`. That function caches OAuth credentials
in a process-global (`auth._cached_credentials`), refreshed via a real network
round-trip to `oauth2.googleapis.com/token` on first use per process. Even with
the container warm, the *first authenticated tool call* on a given process still
pays that refresh cost — this showed up as the daily-briefing routine (03:05 UTC,
the earliest scheduled caller) taking 2–4s on its first tool call while nothing
else in the run saw it.

Fix: `GET /warmup` (API-key gated like every other path) calls
`auth.get_credentials()` and nothing else — no Drive/Docs/Gmail API call — so it
stays a cheap ping. A second Scheduler job hits it ~10 min ahead of the earliest
caller:

```bash
gcloud scheduler jobs create http gdrive-mcp-warmup \
  --project=gdrive-mcp-492818 --location=us-central1 \
  --schedule="55 2 * * *" --time-zone="UTC" \
  --uri="https://gdrive-mcp-6y4n7a6f2a-uc.a.run.app/warmup" \
  --http-method=GET \
  --update-headers="Authorization=Bearer <GSUITE_MCP_API_KEY>" \
  --attempt-deadline=30s \
  --description="Pre-warm OAuth credential cache ahead of the 03:05 UTC daily-briefing run"
```

## Auth model

Two layers, both required on every request:

1. **Caller → server:** shared-secret API key, accepted via either `Authorization: Bearer <api-key>` header or `?key=<api-key>` query parameter. Enforced by `APIKeyMiddleware` (`src/gsuite_mcp/api_key_middleware.py`). Constant-time comparison via `hmac.compare_digest`. The header is checked first; the query param is a fallback for clients (like Claude.ai) that can't set custom headers. Missing/wrong key → `401 {"error": "unauthorized"}`.
2. **Server → Google APIs:** OAuth user credentials (client id + client secret + long-lived refresh token). On every Drive call the server exchanges the refresh token for a short-lived access token via the standard OAuth refresh flow.

The server **refuses to start** if neither `GSUITE_MCP_API_KEY` nor `GDRIVE_MCP_API_KEY` is set (see `server.py:main`). There is no mode that runs unauthenticated.

### OAuth discovery probes must 404, not 401

This server authenticates callers with the API key above — it is **not** an OAuth authorization server. But MCP clients (claude.ai in particular) probe the OAuth discovery paths on connect: `/.well-known/oauth-protected-resource` (and a `/mcp`-suffixed variant), `/.well-known/oauth-authorization-server`, and `/.well-known/openid-configuration`. `APIKeyMiddleware` returns **`404`** for these paths **before** the key check.

Why it matters: a `401` on those paths makes claude.ai conclude the server *is* OAuth-protected and attempt RFC 7591 Dynamic Client Registration against a sign-in service that doesn't exist. That fails with *"Couldn't register with gsuite-mcp's sign-in service"* and **drops the connector** — recurring every time claude.ai re-probes. A `404` cleanly signals "no OAuth here," so the client falls back to the `?key=` URL. Verify after any middleware change:

```bash
BASE="https://gdrive-mcp-1055579418514.us-central1.run.app"
curl -s -o /dev/null -w "%{http_code}\n" "$BASE/.well-known/oauth-protected-resource"   # expect 404
curl -s -o /dev/null -w "%{http_code}\n" "$BASE/mcp"                                      # expect 401 (key still enforced)
```

If claude.ai ever drops the connector *again* with the same "sign-in service" popup after this, the likely cause is claude.ai making OAuth **mandatory** for custom connectors — a larger change (server would need to actually speak OAuth, or migrate to the official connector flow), not a regression of this fix.

## OAuth connector (`/mcp-oauth`)

Added 2026-11 to stop the API key travelling in the URL (`?key=` lands in Cloud
Run request logs). The server is its own OAuth 2.1 authorization server for one
pre-registered confidential client (Claude) and uses Google sign-in only to
learn who is signing in. Only `josh@josh.is` (verified email) gets a code; every
token is also checked for that subject on every request. Codes, tokens and the
Google round-trip state are HS256 JWTs — no storage, any instance verifies any
token.

| Path | Purpose |
|---|---|
| `/mcp-oauth` | MCP endpoint, `Authorization: Bearer <access token>` only |
| `/.well-known/oauth-protected-resource/mcp-oauth` | RFC 9728 metadata |
| `/.well-known/oauth-authorization-server/oauth` | RFC 8414 metadata (issuer `…/oauth`) |
| `/oauth/authorize` | client + exact redirect (`https://claude.ai/api/mcp/auth_callback`) + S256 PKCE, then Google |
| `/oauth/google/callback` | Google ID token → email check → 60s code |
| `/oauth/token` | code / refresh grant; client secret required |

Lifetimes: access 1h, refresh 30 days (re-issued on every refresh).
**Kill switch:** add a new version to `gsuite-mcp-oauth-signing-key` and redeploy —
every connector is signed out and must reconnect.

Secrets (`roles/secretmanager.secretAccessor` for the runtime SA on each):
`gsuite-mcp-google-web-client-secret`, `gsuite-mcp-oauth-signing-key`,
`gsuite-mcp-claude-client-secret`. Plain env: `OAUTH_PUBLIC_BASE_URL`,
`OAUTH_GOOGLE_CLIENT_ID`, `OAUTH_CLAUDE_CLIENT_ID`.

## Secret Manager secrets

All four are in project `gdrive-mcp-492818` with automatic replication. The runtime SA has `roles/secretmanager.secretAccessor` on each.

| Secret name                  | Mounted as env var            | Purpose                                               |
| ---------------------------- | ----------------------------- | ----------------------------------------------------- |
| `gdrive-oauth-client-id`     | `GOOGLE_OAUTH_CLIENT_ID`      | OAuth Desktop client ID                                |
| `gdrive-oauth-client-secret` | `GOOGLE_OAUTH_CLIENT_SECRET`  | OAuth Desktop client secret                            |
| `gdrive-oauth-refresh-token` | `GOOGLE_OAUTH_REFRESH_TOKEN`  | Long-lived refresh token for josh@josh.is              |
| `gdrive-mcp-api-key`         | `GDRIVE_MCP_API_KEY`          | Shared secret for the bearer-token middleware (server also accepts `GSUITE_MCP_API_KEY`) |

The legacy `gdrive-sa` service-account secret is **kept** for rollback only — it is no longer mounted by the current revision.

## Plain environment variables

These are set directly on the Cloud Run service (not via Secret Manager):

| Env var                    | Purpose                                                                 |
| -------------------------- | ----------------------------------------------------------------------- |
| `GDOC_REVIEW_DOC_IDS`     | Comma-separated file IDs for hand-review docs that `gdoc_batch_replace` will refuse without `allow_review_docs=True`. **Required** — the tool fails-closed if unset or empty. |
| `BLAST_RADIUS_MIN_DELTA`  | Minimum `chars_deleted - chars_inserted` before blast-radius guard trips (default: `200`). Optional. |
| `BLAST_RADIUS_MAX_RATIO`  | Minimum `chars_deleted / chars_inserted` ratio before blast-radius guard trips (default: `2`). Optional. |
| `BACKUP_FOLDER_ID`        | Drive folder ID for auto-snapshot copies. If unset, copies go to the same parent folder as the original file. Optional. |

Set/update via (use `^;^` delimiter because the value contains commas):
```bash
gcloud run services update gdrive-mcp \
  --region=us-central1 --project=gdrive-mcp-492818 \
  --update-env-vars='^;^GDOC_REVIEW_DOC_IDS=<id1>,<id2>,<id3>'
```

## Initial deployment (already done — for reference)

```bash
# 1. Create OAuth Desktop client in Cloud Console
#    https://console.cloud.google.com/apis/credentials?project=gdrive-mcp-492818
#    → Internal consent screen, Desktop application type
#    → Download JSON to ~/.config/gdrive-mcp/oauth-client.json (chmod 600)

# 2. Mint the refresh token (interactive — opens browser)
GOOGLE_OAUTH_CLIENT_ID='<client-id>' \
GOOGLE_OAUTH_CLIENT_SECRET='<client-secret>' \
  uv run python -m gsuite_mcp.auth_setup
# → Sign in as josh@josh.is, allow Drive/Docs/Sheets/Gmail scopes
# → Captures GOOGLE_OAUTH_REFRESH_TOKEN

# 3. Generate the API key
python3 -c "import secrets; print(secrets.token_urlsafe(32))"

# 4. Create the four secrets
printf '%s' '<client-id>'      | gcloud secrets create gdrive-oauth-client-id     --project=gdrive-mcp-492818 --data-file=- --replication-policy=automatic
printf '%s' '<client-secret>'  | gcloud secrets create gdrive-oauth-client-secret --project=gdrive-mcp-492818 --data-file=- --replication-policy=automatic
printf '%s' '<refresh-token>'  | gcloud secrets create gdrive-oauth-refresh-token --project=gdrive-mcp-492818 --data-file=- --replication-policy=automatic
printf '%s' '<api-key>'        | gcloud secrets create gdrive-mcp-api-key         --project=gdrive-mcp-492818 --data-file=- --replication-policy=automatic

# 5. Grant runtime SA accessor on each
for SECRET in gdrive-oauth-client-id gdrive-oauth-client-secret gdrive-oauth-refresh-token gdrive-mcp-api-key; do
  gcloud secrets add-iam-policy-binding "$SECRET" \
    --member='serviceAccount:1055579418514-compute@developer.gserviceaccount.com' \
    --role='roles/secretmanager.secretAccessor' \
    --project=gdrive-mcp-492818
done

# 6. Enable required APIs
gcloud services enable drive.googleapis.com docs.googleapis.com sheets.googleapis.com gmail.googleapis.com \
  --project=gdrive-mcp-492818

# 7. Deploy
gcloud run deploy gdrive-mcp \
  --source=. \
  --region=us-central1 \
  --project=gdrive-mcp-492818 \
  --update-secrets=GOOGLE_OAUTH_CLIENT_ID=gdrive-oauth-client-id:latest,GOOGLE_OAUTH_CLIENT_SECRET=gdrive-oauth-client-secret:latest,GOOGLE_OAUTH_REFRESH_TOKEN=gdrive-oauth-refresh-token:latest,GDRIVE_MCP_API_KEY=gdrive-mcp-api-key:latest
```

## Redeploying after a code change

Use the two-step build+deploy flow. The single-command `gcloud run deploy --source=.` hits a known gcloud CLI bug (`ZIP does not support timestamps before 1980`) and should be avoided.

```bash
cd /Users/josh/Desktop/CODING/gsuite-mcp

# 1. Build and push the image via Cloud Build
gcloud builds submit \
  --tag us-central1-docker.pkg.dev/gdrive-mcp-492818/cloud-run-source-deploy/gdrive-mcp:latest \
  --project=gdrive-mcp-492818 --quiet

# 2. Deploy the pre-built image to Cloud Run
gcloud run deploy gdrive-mcp \
  --image=us-central1-docker.pkg.dev/gdrive-mcp-492818/cloud-run-source-deploy/gdrive-mcp:latest \
  --region=us-central1 \
  --project=gdrive-mcp-492818 \
  --quiet
```

The `--update-secrets` flags from the initial deploy persist on the service, so you don't need to repeat them.

## Rotating the API key

```bash
# 1. Generate a new key
NEW_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")

# 2. Add a new version to the secret
printf '%s' "$NEW_KEY" | gcloud secrets versions add gdrive-mcp-api-key \
  --project=gdrive-mcp-492818 --data-file=-

# 3. Trigger a redeploy so the new version is picked up
gcloud run deploy gdrive-mcp --source=. --region=us-central1 \
  --project=gdrive-mcp-492818 --quiet

# 4. Update Claude Desktop config (and any other clients)
#    ~/Library/Application Support/Claude/claude_desktop_config.json
#    → replace the bearer token in the gsuite-mcp entry's --header arg
#    → Cmd+Q Claude Desktop and reopen
```

## Rotating the OAuth refresh token

Refresh tokens for **Internal** Workspace OAuth clients don't expire on a fixed schedule, but they can be invalidated by the user (revoking access in account settings) or by Google for inactivity. To mint a fresh one:

```bash
# 1. Reuse the existing client id + secret (or create a new client)
GOOGLE_OAUTH_CLIENT_ID='<from-secret-or-~/.config/gdrive-mcp/oauth-client.json>' \
GOOGLE_OAUTH_CLIENT_SECRET='<from-secret-or-~/.config/gdrive-mcp/oauth-client.json>' \
  uv run python -m gsuite_mcp.auth_setup

# 2. Add a new version to the secret with the printed token
printf '%s' '<new-refresh-token>' | gcloud secrets versions add gdrive-oauth-refresh-token \
  --project=gdrive-mcp-492818 --data-file=-

# 3. Redeploy
gcloud run deploy gdrive-mcp --source=. --region=us-central1 \
  --project=gdrive-mcp-492818 --quiet
```

The local OAuth client JSON lives at `~/.config/gdrive-mcp/oauth-client.json` (mode 600, outside the repo, defended by `.gitignore` patterns: `oauth-client.json`, `client_secret*.json`).

## Smoke testing the deployed service

```bash
URL="https://gdrive-mcp-1055579418514.us-central1.run.app/mcp"
KEY=$(gcloud secrets versions access latest --secret=gdrive-mcp-api-key --project=gdrive-mcp-492818)

# 1. No header → expect 401
curl -s -X POST "$URL" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"smoke","version":"0.0"}}}' \
  -w "\nHTTP %{http_code}\n"

# 2. Correct key → expect 200 + initialize response
curl -s -X POST "$URL" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "Authorization: Bearer $KEY" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"smoke","version":"0.0"}}}' \
  -w "\nHTTP %{http_code}\n"

# 3. tools/list → expect 28 tools
curl -s -X POST "$URL" \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -H "Authorization: Bearer $KEY" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' \
  | sed -n 's/^data: //p' \
  | python3 -c "import sys, json; r=json.loads(sys.stdin.read()); print(len(r['result']['tools']), 'tools')"
```

Expected output of (3): `28 tools`.

## Connecting an MCP client

Any MCP client that supports streamable HTTP with custom headers will work. The reference client setup uses `mcp-remote` (a stdio↔HTTP bridge that ships via npx), which is what Claude Desktop uses.

### Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json` and add (or update) the `gsuite-mcp` entry:

```json
{
  "mcpServers": {
    "gsuite-mcp": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "https://gdrive-mcp-1055579418514.us-central1.run.app/mcp",
        "--header",
        "Authorization:Bearer <api-key>"
      ]
    }
  }
}
```

Note the `Header-Name:Header-Value` format with **no space** around the colon — that is `mcp-remote`'s required syntax. The literal value passed to the server is `Bearer <api-key>` (the space between `Bearer` and the token is part of the value).

After editing, fully quit Claude Desktop (Cmd+Q) and reopen it. The config is only read at startup.

### Claude.ai

Add a remote MCP integration in **Settings → Integrations → Add More** with this URL:

```
https://gdrive-mcp-1055579418514.us-central1.run.app/mcp?key=<api-key>
```

Claude.ai doesn't support custom auth headers on MCP servers, so the API key is passed as a query parameter instead.

### Other MCP clients

Point them at `https://gdrive-mcp-1055579418514.us-central1.run.app/mcp` and inject `Authorization: Bearer <api-key>` on every request. If the client doesn't natively support headers, either:
- Append `?key=<api-key>` to the URL, or
- Wrap with `npx mcp-remote ... --header Authorization:Bearer <api-key>`

## Logs

```bash
# Tail last 50 lines
gcloud run services logs read gdrive-mcp --region=us-central1 \
  --project=gdrive-mcp-492818 --limit=50

# Stream live
gcloud run services logs tail gdrive-mcp --region=us-central1 \
  --project=gdrive-mcp-492818
```

## Rollback

```bash
# List recent revisions
gcloud run revisions list --service=gdrive-mcp --region=us-central1 \
  --project=gdrive-mcp-492818 --limit=10

# Roll traffic back to a previous revision
gcloud run services update-traffic gdrive-mcp --region=us-central1 \
  --project=gdrive-mcp-492818 --to-revisions=gdrive-mcp-00005-zp5=100
```

The pre-OAuth-expansion revision (`gdrive-mcp-00004-2sw`) and the pre-API-key revision (`gdrive-mcp-00005-zp5`) still exist and can be served if needed. The legacy `gdrive-sa` secret is also still in Secret Manager for the same reason.

## Local development

```bash
uv sync --all-extras
uv run pytest -q              # 285 tests
uv run ruff check .

# Run the server locally (requires all 4 env vars + denylist)
GDRIVE_MCP_API_KEY=$(gcloud secrets versions access latest --secret=gdrive-mcp-api-key --project=gdrive-mcp-492818) \
GOOGLE_OAUTH_CLIENT_ID=$(gcloud secrets versions access latest --secret=gdrive-oauth-client-id --project=gdrive-mcp-492818) \
GOOGLE_OAUTH_CLIENT_SECRET=$(gcloud secrets versions access latest --secret=gdrive-oauth-client-secret --project=gdrive-mcp-492818) \
GOOGLE_OAUTH_REFRESH_TOKEN=$(gcloud secrets versions access latest --secret=gdrive-oauth-refresh-token --project=gdrive-mcp-492818) \
GDOC_REVIEW_DOC_IDS='1UbTGtPbaY2OZhu0d3JuXeO_FXMqIb2gUjSgC2u5lV8o,1LZSvG9hkAbwdmYZzOKDEhwvHzTgdYZJDjjkK-HZ1Ytc,1XnaAWOjjy_QIL1TS9k5BZu3V15SLIvQqCCrRw3qOKLE' \
  uv run python -m gsuite_mcp
```
