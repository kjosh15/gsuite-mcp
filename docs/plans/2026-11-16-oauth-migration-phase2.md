# OAuth migration, phase 2: move the routines, retire the URL key

Status on 2026-11-16: **phase 1 is done and proven. Phase 2 has not started.** It is paused while the owner travels.

The account-specific details are kept outside this public repo, in Claude Code memory: the routine IDs, connector UUIDs and revision names. See the memory file `oauth-migration-paused.md`, which is loaded automatically in this project.

## Why this work exists

The claude.ai connector authenticated with `?key=<API key>` in its URL. Cloud Run request logs record request URLs in plain text, so the key sat in the logs. Phase 1 added an OAuth door at `/mcp-oauth`. Phase 2 moves everything onto it, removes the key path, and destroys the key.

## Constraints from the original brief (these still bind)

- Single user only: `josh@josh.is`. Any other identity is rejected. This is already enforced in `oauth_server.py`.
- Every existing tool keeps its behaviour. This is an auth change only.
- Remove the `?key=` path in its own, clearly labelled commit.
- No secrets in code, logs, commits or docs. Secrets live in Secret Manager.
- **Ask the owner for a yes before any deploy, rotation or deletion.** Show the plan first.
- Every question to the owner goes in one numbered list at the end of the message. Use plain language. The owner prefers short, numbered, action-first answers.

## State at the pause

- Cloud Run serves both doors: `/mcp` (legacy key) and `/mcp-oauth` (OAuth).
- The two tests from brief step 6 have passed:
  - A normal chat, on 2026-11-14.
  - A one-off scheduled task fired on its timer, on 2026-11-14 at 19:39 UTC. The Cloud Run logs show only `/mcp-oauth` requests for it.
- claude.ai has two connectors:
  - `gsuite-mcp`: old, `?key=` URL.
  - `gsuite-mcp (sign-in)`: new. Routines store its name as `gsuite-mcp_sign-in`.
- All 31 real routines still use the OLD connector.
- Branch `feat/oauth-connector` has 2 commits that are not pushed. The repo is public and not on the git-sync auto-push list. Ask before any merge or push.
- The gdrive-mcp-warmup Scheduler job was deleted. The keepwarm job is paused. min-instances is 0.

## Steps

### A. Check the routine prompts before moving anything (about 10 minutes)

1. Run RemoteTrigger `get` on each of the 31 routines. The IDs are in memory.
2. Look in each prompt for hard-coded references to the connector name or tool prefix, for example `mcp__gsuite-mcp__`, `gsuite-mcp is attached`, or STARTUP GUARD lines.
   - Known guards: daily-briefing, opportunity-learn-monthly and gsuite-attach-probe.
   - The new connector's tool prefix differs while it is still named `gsuite-mcp (sign-in)`.
3. Pick the order from what you find:
   - **Order 1, if no prompt names the connector or prefix:**
     1. Move the routines to the new connector.
     2. Watch real fires.
     3. Then the owner removes the old connector and renames the new one.
     - This keeps the old connector as an instant fallback during the test.
   - **Order 2, if any prompt does name it:**
     1. The owner removes the old connector and renames the new one to `gsuite-mcp` first.
     2. Then attach it to every routine under the old name.
     - Prompts then see the same names as before. Rollback becomes "re-add the old `?key=` connector", which is possible until the key is destroyed.
4. Tell the owner the result and the order you chose. Get a yes.

### B. Move the 31 routines (about 45 minutes, needs a yes)

For each routine:
1. Run `get`.
2. Replace only the old connector entry in `mcp_connections` with the new one. Keep every other connector.
3. Run `update`, then `get` again and diff.
   - A known platform defect: editing a task can silently drop its connectors. The 2026-11-14 test showed an API update kept them, but verify every routine anyway.
4. If a prompt edit is needed (Order 1 guards), follow the `routine-edit` skill rules.

Notes:
- RemoteTrigger `list` pagination is broken: it returns the same first 20 routines. Use the ID list in memory.
- A routine created with no `mcp_connections` gets all account connectors.

### C. Watch real fires (6 to 12 hours, nobody needed)

1. Wait for at least these to run on their timers: gsuite-attach-probe (every 6 hours), daily-briefing (05:30), daily-digest (07:00) and health-sentinel (07:30).
2. Check each one with `list_runs` and `get_run_log`.
3. Check the Cloud Run request logs and confirm that requests after the cut-over reach only `/mcp-oauth`:
   ```
   gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="gdrive-mcp" AND httpRequest.requestUrl:"/mcp"' \
     --project=gdrive-mcp-492818 --freshness=1d --format='value(timestamp,httpRequest.status,httpRequest.requestUrl)' | grep -v mcp-oauth
   ```
   - Do not print full URLs that still contain a key. Pipe them through `sed 's/key=[^&]*/key=REDACTED/'`.
4. Report to the owner and ask for the yes to retire the key.

### D. Remove the key path in code (about 20 minutes, TDD)

Use its own branch commit, labelled for example `feat(auth)!: remove legacy ?key= API-key door`.

1. RED: change the tests first.
   - In `tests/test_oauth_app.py`, the old-door tests flip:
     - `/mcp?key=` returns 401 or 404.
     - A Bearer API key on `/mcp` is rejected.
   - The server starts without `GSUITE_MCP_API_KEY`.
   - `test_api_key_middleware.py` is deleted or rewritten.
2. GREEN: change the code.
   - Remove the key logic from `api_key_middleware.py`. Rename the module to something like `auth_middleware.py` only if the change stays small.
   - Remove the API-key requirement from `server.main()`.
   - Decide what `/mcp` does. Recommended: return 404, or redirect clients to `/mcp-oauth`. The connector URL stays `/mcp-oauth`.
   - The legacy discovery-404 logic is no longer needed. Make sure the path-suffixed OAuth metadata still works.
3. Fix `scripts/deploy.sh`. Its smoke test reads `gdrive-mcp-api-key` and calls `/mcp` with it, so it breaks once the key is gone. Its expected tool count is also stale: it says 25, the real count is 28.
   - Make it check that `/mcp-oauth` with no token returns 401 with `WWW-Authenticate: Bearer resource_metadata=...`.
   - Make it check that both metadata documents return 200.
4. Update `CLAUDE.md`:
   - The middleware line and the "Two doors" constraint.
   - Remove the `GSUITE_MCP_API_KEY` environment variable.
   - Fix the stale warmup and "held warm by a 5-minute Cloud Scheduler ping" text. Both jobs are gone or paused, and min-instances is 0.
     - That ping claim is in the "silent scheduled morning" paragraph, which is partly HISTORICAL evidence. Amend it with a dated note; do not rewrite the evidence.
5. Update `docs/DEPLOYMENT.md` for the same changes. Also correct its claim that gdrive-sa is not mounted, because it still is.
6. Run `uv run pytest -q` and `uv run ruff check .`. Both must be clean.

### E. Deploy and retire the key (about 15 minutes, needs a yes)

1. Deploy. Remove the `GDRIVE_MCP_API_KEY` secret from the service's environment in the same deploy.
2. Run the new smoke test. Then ask the owner to run one chat that uses gsuite-mcp.
3. Disable the current version of the `gdrive-mcp-api-key` secret.
4. Destroy it, either at once or after 7 days, as the owner decides. This was still unanswered at the pause. If it is 7 days, create a reminder in `~/.claude/reminders.md`.
5. Remove the `gdrive-mcp` entry from `~/.claude.json`. This is the local Claude Code duplicate that uses `?key=`, and the owner approved removing it.
   - Claude Code still gets the tools through the claude.ai connector (`mcp__claude_ai_gsuite-mcp__*`).
   - The OAuth server allows only the claude.ai redirect URI, so a local direct entry cannot use OAuth.

### F. Rename and final check (about 30 minutes)

1. The owner removes the old `gsuite-mcp` connector and renames `gsuite-mcp (sign-in)` to `gsuite-mcp`, in Customize > Connectors. Give click-by-click steps.
   - Warn the owner: the Disconnect dialog lists every task that uses the connector. That is expected only for the OLD one, after step B.
2. Run `get` on a few routines and check whether their stored connector name updated. If not, update them through the API.
3. Watch one more real fire.
4. Brief step 7: search the Cloud Run request logs since the cut-over and confirm no request URL carries a credential (`key=`, `token=`, `code=`).
   - The Google callback uses `form_post`, so Google's code is not in the URL.
   - The `/oauth/authorize` URL carries only the PKCE challenge and state, which are not credentials.

### G. Wrap-up

1. Write the SYSTEM_REGISTRY.md handover note (template below). It is a Drive file. Back it up, then edit it with `text_replace`.
2. Ask the owner whether to merge `feat/oauth-connector` into main, and whether to push.
3. Remind the owner to delete the throwaway test routine at claude.ai/code/routines. Routines cannot be deleted through the API.

## Rollback

- **Before step E (the key still exists):**
  1. Point the routines back at the old connector.
  2. If the server itself is at fault, route traffic to the pre-OAuth revision. Its name is in memory.
     ```
     gcloud run services update-traffic gdrive-mcp --to-revisions=<pre-oauth-revision>=100 --region=us-central1 --project=gdrive-mcp-492818
     ```
- **After the key is destroyed:**
  1. Create a new version of `gdrive-mcp-api-key`.
  2. Redeploy the phase-1 revision, which has both doors.
  3. Re-add a `?key=` connector.
  - This puts a key back in the URL, so use it only as a last resort.
- **Sign everyone out (kill switch):** rotate `gsuite-mcp-oauth-signing-key`. Every token becomes invalid, and Claude asks to sign in again.

## SYSTEM_REGISTRY handover note (template)

> **gsuite-mcp auth, changed <date>.** The claude.ai connector now signs in with OAuth (Google sign-in, josh@josh.is only) instead of an API key in its URL. Connector URL: `https://gdrive-mcp-1055579418514.us-central1.run.app/mcp-oauth`. The old `?key=` path and its key were removed on <date> (key destroyed <date>). Cron-fired scheduled task test: passed, 2026-11-14 19:39 UTC, through `/mcp-oauth` only. Rollback: see `docs/plans/2026-11-16-oauth-migration-phase2.md` in the gsuite-mcp repo. If Claude says the connector needs to reconnect, click Connect in Customize > Connectors and sign in with josh@josh.is. Sign-ins last 30 days without use.
