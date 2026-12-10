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

> **Status 2026-12-08: historical.** The keepwarm job was paused on 2026-09-29
> (every ping 401d), the `gdrive-mcp-warmup` job was deleted on 2026-11-14, and the
> `/warmup` route was removed with the API-key door. min-instances is 0. Since the
> key door is gone, an unauthenticated ping to `/` now gets 404. The text below is
> kept as the record of what was set up and why.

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

1. **Caller to server:** an OAuth access token on `/mcp-oauth`, issued by this server's own OAuth server (next section) to `josh@josh.is` only. Enforced by `OAuthMiddleware` (`src/gsuite_mcp/auth_middleware.py`). No token: `401` with `WWW-Authenticate: Bearer resource_metadata="<base>/.well-known/oauth-protected-resource/mcp-oauth"`. Bad token: `401` with `error="invalid_token"`. The public sign-in endpoints pass without a credential. **Every other path returns 404**, including the old `/mcp` door and the bare discovery paths.
2. **Server to Google APIs:** OAuth user credentials (client id + client secret + long-lived refresh token). The server exchanges the refresh token for a short-lived access token via the standard refresh flow.

The legacy API-key door (`/mcp` with `?key=` or a bearer API key) was removed in phase 2 of the OAuth migration (2026-12), because Cloud Run request logs recorded the key in plain text. The server **refuses to start** without the six `OAUTH_*` variables (see `server.py:main`). There is no mode that runs unauthenticated.

Verify after any middleware change (also done by `scripts/deploy.sh`):

```bash
BASE="https://gdrive-mcp-1055579418514.us-central1.run.app"
curl -s -o /dev/null -w "%{http_code}\n" -X POST "$BASE/mcp-oauth"                                  # expect 401
curl -s -o /dev/null -w "%{http_code}\n" -X POST "$BASE/mcp"                                        # expect 404
curl -s -o /dev/null -w "%{http_code}\n" "$BASE/.well-known/oauth-protected-resource/mcp-oauth"   # expect 200
curl -s -o /dev/null -w "%{http_code}\n" "$BASE/.well-known/oauth-authorization-server/oauth"     # expect 200
```

## OAuth connector (`/mcp-oauth`)

Added 2026-11 to stop the API key travelling in the URL (`?key=` lands in Cloud
Run request logs). Since 2026-12 it is the only door. The server is its own OAuth 2.1 authorization server for one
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

All are in project `gdrive-mcp-492818` with automatic replication. The runtime SA has `roles/secretmanager.secretAccessor` on each.

| Secret name                  | Mounted as env var            | Purpose                                               |
| ---------------------------- | ----------------------------- | ----------------------------------------------------- |
| `gdrive-oauth-client-id`     | `GOOGLE_OAUTH_CLIENT_ID`      | OAuth Desktop client ID                                |
| `gdrive-oauth-client-secret` | `GOOGLE_OAUTH_CLIENT_SECRET`  | OAuth Desktop client secret                            |
| `gdrive-oauth-refresh-token` | `GOOGLE_OAUTH_REFRESH_TOKEN`  | Long-lived refresh token for josh@josh.is              |
| `ghost-admin-key`            | `GHOST_ADMIN_KEY`             | Ghost Admin API key (`id:secret`) for the three Ghost tools |

The three OAuth-connector secrets are listed in the section above.

`ghost-admin-key` is mounted as `GHOST_ADMIN_KEY`, pinned to an explicit version (version 3 since the 2026-12-10 key cycle; versions 1 and 2 are disabled). Cloud Run reads an env-var secret when an instance starts, so a pinned version makes it certain which key is live. To cycle the key:

1. Ghost admin, Settings, Integrations, open the custom integration (click its name), hover the Admin API key, Regenerate. The old key dies at once; the Content key is unchanged.
2. Copy the new key, then add it as a new version without it appearing on screen:
   `pbpaste | tr -d '\n ' | gcloud secrets versions add ghost-admin-key --data-file=- --project=gdrive-mcp-492818`
3. Point the service at the new version N (creates a new revision):
   ```bash
   gcloud run services update gdrive-mcp --region=us-central1 --project=gdrive-mcp-492818 \
     --update-secrets=GHOST_ADMIN_KEY=ghost-admin-key:N
   ```
4. Disable the old version: `gcloud secrets versions disable <old> --secret=ghost-admin-key --project=gdrive-mcp-492818`

`gdrive-mcp-api-key` held the legacy API key. The code no longer reads it; it is retired in step E of `docs/plans/2026-11-16-oauth-migration-phase2.md` (removed from the service, then disabled and destroyed).

The legacy `gdrive-sa` service-account secret is **still mounted** as `GOOGLE_SERVICE_ACCOUNT_JSON` (checked 2026-12-08), although no code reads that variable. It is kept for rollback to the pre-OAuth revisions.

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

## Initial deployment (already done, for reference)

> Historical: this is how the service was first set up, with the API key that has
> since been removed. A fresh setup today skips steps 3 and the API-key secret, and
> needs the OAuth-connector secrets and plain env vars listed above.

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

## Signing every client out

There is no API key to rotate any more. To invalidate every OAuth token (for example after a suspected leak), add a new version to `gsuite-mcp-oauth-signing-key` and redeploy. Claude then asks to sign in again.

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

`scripts/deploy.sh` runs the smoke test after every deploy. It needs no credential: it checks that `/mcp-oauth` without a token returns 401 with the metadata pointer, that the old `/mcp` door returns 404, and that both metadata documents return 200. The tool count is checked by `tests/test_oauth_app.py`. The final check is a real chat that uses the connector.

## Connecting an MCP client

The only supported client is the claude.ai connector, because the OAuth server accepts exactly one pre-registered client and one redirect URI (`https://claude.ai/api/mcp/auth_callback`).

### Claude.ai

In **Customize > Connectors**, add a custom connector with the URL below and the OAuth client id and secret from the `OAUTH_CLAUDE_CLIENT_ID` env var and the `gsuite-mcp-claude-client-secret` secret:

```
https://gdrive-mcp-1055579418514.us-central1.run.app/mcp-oauth
```

Claude Code sessions get the tools through this connector (`mcp__claude_ai_<connector name>__*`). A direct entry in `~/.claude.json` or Claude Desktop's config cannot sign in, since its redirect URI is not allowed.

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
uv run pytest -q
uv run ruff check .
```

The tests build the full app with a fake OAuth config, so they cover the auth layer end to end. Running the server locally needs the three `GOOGLE_OAUTH_*` secrets, `GDOC_REVIEW_DOC_IDS`, and all six `OAUTH_*` variables; with no allowed redirect other than claude.ai, a local server is useful only for manual checks of the public endpoints.
