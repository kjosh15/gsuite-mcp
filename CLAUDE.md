# CLAUDE.md

## Current work (read first)

Both planned pieces of work are deployed and merged to main (PR #1, 2026-12-10):
1. `docs/plans/2026-11-16-oauth-migration-phase2.md`: OAuth migration. Steps A to E done; the `?key=` door was removed 2026-12-09. Left: step G handover note, and from 2026-12-16 retiring the old API key secret and the service-account mount. Ask the owner for a yes before every deploy, rotation or deletion.
2. `docs/plans/2026-11-16-gmail-rules-enforcement.md`: the owner's email rules enforced in code (items 0 to 5, new-thread draft tool, outreach exclusion gate). Not built: attachments on reply drafts, and calendar guest protection (needs a new OAuth consent).

Open work lives in the local, untracked `BACKLOG.md`. Account-specific IDs (routines, connectors, revisions, folder) are in Claude Code project memory, not in this public repo.

## Commands

```bash
# Install
uv sync --all-extras

# Test
uv run pytest -q

# Lint
uv run ruff check .

# Run locally
uv run python -m gsuite_mcp

# One-time OAuth setup (generates GOOGLE_OAUTH_REFRESH_TOKEN)
uv run python -m gsuite_mcp.auth_setup
```

## Project Structure

- `src/gsuite_mcp/auth.py` — OAuth user credential loader + service factories
- `src/gsuite_mcp/auth_setup.py` — one-time OAuth consent CLI
- `src/gsuite_mcp/drive_ops.py` — Drive v3 operations (download, upload, search, metadata, comments, trash/untrash, backup copy, rename/move via update_file_metadata)
- `src/gsuite_mcp/docs_ops.py` — Docs v1 operations (append, replace_text, replace_section, read_paragraph_at_path, read_document_body)
- `src/gsuite_mcp/sheets_ops.py` — Sheets v4 operations (append rows)
- `src/gsuite_mcp/docx_edits.py` — OOXML tracked-changes (pure functions)
- `src/gsuite_mcp/gdoc_ops.py` — Google Doc operations (template populate, suggest edit via .docx export, batch replace with revision IDs)
- `src/gsuite_mcp/gmail_ops.py` — Gmail v1 operations (thread-aware draft creation, inbox delivery via messages.insert, read_thread)
- `src/gsuite_mcp/pagination.py` — opaque cursor codec + byte-budget windowing (pure functions)
- `src/gsuite_mcp/upload_session.py` — in-process chunked-upload session state (upload_id -> temp file), a scoped exception to the "no state" constraint; 30-min TTL, never persisted
- `src/gsuite_mcp/text_ops.py` — plain-text Drive file editing (matching, UTF-8/line-ending handling, guarded read-match-write core shared by text_replace/text_batch_replace, bounded read_range)
- `src/gsuite_mcp/gmail_quotes.py` — quoted-history stripping + html-to-text (pure functions)
- `src/gsuite_mcp/retry.py` — retry helper with exponential backoff for transient Google API errors (5xx, 429)
- `src/gsuite_mcp/auth_middleware.py`: Starlette auth middleware. Public sign-in endpoints pass; `/mcp-oauth` needs an OAuth access token from `oauth_server`; every other path (including the removed `/mcp` key door) returns 404
- `src/gsuite_mcp/oauth_server.py` — single-user OAuth 2.1 authorization server for the Claude connector (Google sign-in decides identity; only `josh@josh.is`; all codes/tokens are signed JWTs, no storage). Serves `/mcp-oauth`, `/.well-known/oauth-protected-resource/mcp-oauth`, `/.well-known/oauth-authorization-server/oauth`, `/oauth/{authorize,google/callback,token}`
- `src/gsuite_mcp/transcripts_ops.py`: find_transcript over the `TRANSCRIPTS_FOLDER_ID` folder tree (filename dates, metadata only)
- `src/gsuite_mcp/outreach_exclusion.py`: parses Exclusion_List_Outreach, checks draft recipients, fail-closed loader with a 2-minute cache, `ExclusionGate` that logs overrides
- `src/gsuite_mcp/ghost_ops.py`: Ghost Admin API client for the newsletter (ai-newsletter.ghost.io). Short-lived HS256 JWT from `GHOST_ADMIN_KEY`; `GhostAdmin.request` allowlists exactly GET posts/, GET members/ with limit=1, and POST posts/?source=html; output copied from count allowlists and scrubbed of the key and addresses
- `src/gsuite_mcp/server.py`: FastMCP server exposing 35 tools at `/mcp-oauth` only (refuses to start without the OAuth env vars)
- `tests/`: pytest suite mirroring the module split (745 tests)
- `docs/DEPLOYMENT.md` — deployment runbook (Cloud Run topology, Secret Manager layout, key rotation, smoke tests, client config)

## Tools

1. `download_file` — download or export a file
2. `upload_file` — create or update a file (returns `bytes_uploaded` + `file_size` for truncation detection). Also accepts `expected_bytes`/`expected_sha256` to reject a truncated/corrupted content_base64 payload before writing.
3. `upload_file_start` — start a chunked upload session, declaring `total_bytes` (+ optional `expected_sha256`). Returns a unique `upload_id`.
4. `upload_file_chunk` — upload a single chunk with sequential `chunk_index` starting at 0. Returns `chunk_index` and `bytes_received` so far.
5. `upload_file_finish` — assemble, verify, and write the uploaded chunks. Returns the final file metadata. Sessions are in-process only, 30-min TTL, `UPLOAD_NOT_FOUND` on loss (never silent).
6. `search_files` — Drive query syntax search. Zero-result responses carry `status`: `results` | `empty` | `unresolved` (a `'<id>' in parents` clause referencing a nonexistent folder). Known Drive API limitation: `name contains 'X'` won't match a mid-word substring — documented in the tool description with the `name = 'exact'` workaround.
7. `get_file_metadata` — single-file metadata. For native Google formats (Docs, Sheets, Slides), `size_bytes` is `null` with `size_unavailable: true` instead of Drive's misleading storage-quota number. Exposes `md5_checksum` when Drive provides one.
8. `get_files_metadata` — batch metadata for N files
9. `append_to_file` — native append for Docs/Sheets; roundtrip fallback for plain files. Returns `revision_id_before`/`revision_id_after` for Docs/Sheets (monotonic, unlike `modified_time`, which the tool already re-reads post-write but which can still lag under Drive API eventual consistency). Also accepts `expected_bytes`/`expected_sha256` to reject a corrupted payload before writing.
10. `replace_text` — exact + regex replace in Google Docs. Supports `expected_count` (pre-check before mutation), `preceded_by`/`followed_by` (context-anchored filtering within 200-char window)
11. `replace_section` — replace content by heading/section in Google Docs (heading detection + positional delete/insert). Supports `dry_run` (returns section span without writing), `expected_delete_chars` (precision check), `confirm_delete_chars` (bypass blast-radius guard). Returns `chars_deleted`, `chars_inserted`, `net_change`, `section_span`, `anchor_is_styled_heading`. NORMAL_TEXT fallback anchors flagged with `anchor_is_styled_heading: false`.
12. `format_document` — batch paragraph formatting: set_style, set_text_style (bold/italic/underline/strikethrough), set_list/clear_list (bullets via createParagraphBullets/deleteParagraphBullets — `preset` is any Docs BulletGlyphPreset, default `BULLET_DISC_CIRCLE_SQUARE`, `NUMBERED_DECIMAL_ALPHA_ROMAN` for ordered; optional `nesting_level` indents 36pt/level; `from_text`/`to_text` range form bullets a run of consecutive paragraphs inclusive), delete, delete_by_index, delete_empty_after, insert_paragraph (by index, inherits list formatting), insert_paragraph_after_match (by text match). Multi-match protection: >1 match fails unless `match_all: true`. `preview: true` for dry-run.
13. `manage_comments` — list/create/reply/resolve on Drive comments
14. `docx_suggest_edit` — tracked-change revision marks in .docx files
15. `create_reply_draft`: thread-aware Gmail draft creation (draft only, human sends). `in_reply_to_message_id` is optional (2026-12): the server anchors to the newest non-draft message from or to any `to` address, refuses `ANCHOR_MISMATCH` (override with `override_anchor=True`), `NO_MESSAGE_WITH_RECIPIENT` (lists participants), `MESSAGE_NOT_IN_THREAD`; sets the full References chain; returns `anchored_to`. Refuses em-dashes (`EM_DASH_IN_BODY`) and excluded recipients (see outreach exclusion under Key Constraints). **Always text/html** (2026-11-03): `content_type` defaults to `"html"` and is advisory; any body without HTML tags goes through `gmail_ops._html_body`, which unwraps hard-wrapped lines (a break after a 60+ char line becomes a space, after a shorter line `<br>`), turns blank-line paragraphs into `<p>` and `- `/`* `/`•` paragraphs into `<ul>`. Enforced server-side because caller rules to pass `html` failed twice (plain drafts rendered hard-wrapped mid-sentence).
16. `gdoc_template_populate` — copy template → native Google Doc, replace placeholders. `post_styles` takes exactly the same operation schema as `format_document`'s `operations` (same actions, same matching rules, set_list included).
17. `gdoc_suggest_edit` — export Google Doc as .docx, apply tracked change, re-upload as new .docx
18. `trash_file` — move a file to Drive trash (reversible within 30 days)
19. `untrash_file` — restore a trashed file from Drive trash
20. `read_paragraph_at_path` — navigate Google Doc heading/list structure via path syntax (e.g. `TASKS / Career / #2`), returns text + indices
21. `gdoc_batch_replace` — batch find/replace in a live Google Doc. Each edit accepts either `{find_text, replace_text}` or `{find, replace}` (text_batch_replace's key names) as an alias.
22. `deliver_to_inbox` — insert a message into the authenticated user's own Gmail inbox via `messages.insert` (NOT send). From/To hard-coded to `josh@josh.is`. Inputs: `subject`, `body`, `content_type`. Cannot email third parties. (in-place, atomic, cross-paragraph, count verification, dry-run, review-doc denylist). Edits default to `expected_count: 1` (breaking: pass explicit count for multi-match). Supports `confirm_delete_chars` for blast-radius guard bypass. Returns aggregate `chars_deleted`, `chars_inserted`, `net_change`.
23. `read_thread` — bounded Gmail thread read: strip_quoted_history, message_limit/cursor pagination, never-silent truncation (truncated + next_cursor), thread_changed flag on append.
24. `read_document` — bounded Google Doc read: fields projection (["body"]/["comments"]/both), structural-element pagination, STALE_CURSOR on mid-pagination edits.
25. `text_replace` — surgical find/replace in a plain-text Drive file (.md/.txt/.csv/.json/.yaml), server-side roundtrip (no base64 payload from caller). `expected_count` checked pre-write, `dry_run`, blast-radius guard + autobackup, optimistic-concurrency check, CRLF-preserving.
26. `text_batch_replace` — atomic multi-edit version of `text_replace`: one download/upload for N sequential find/replace pairs (edit N sees edit N-1's result), all-or-nothing on any `expected_count` mismatch. Each edit accepts either `{find, replace}` or `{find_text, replace_text}` (gdoc_batch_replace's key names) as an alias.
27. `text_read_range` — bounded line-range read of a plain-text Drive file, for building `text_replace`/`text_batch_replace` find strings without downloading the whole file.
28. `update_file_metadata` — rename a file and/or move it between folders via a single Drive `files.update` call, preserving its file ID (unlike copy+trash). Guardrails: `NO_CHANGES_REQUESTED` if all three optional args are `None` (no API call made); `TRASHED_FILE`; `CANNOT_RENAME`/`CANNOT_MOVE` when `capabilities.canRename`/`capabilities.canMoveItemWithinDrive` is false; `NOT_A_PARENT` when `remove_parent_id` isn't currently a parent (returns actual `parents`). Returns `previous_name`/`previous_parents` for verification/reversal.
29. `create_new_draft`: Gmail draft that starts a new thread. Same always-HTML conversion, em-dash refusal and outreach exclusion check as the reply tools.
30. `update_reply_draft`: replace a reply draft's body keeping threadId, In-Reply-To, References, subject and recipients (the native `update_draft` strips them). Refuses `DRAFT_NOT_FOUND`, `NOT_A_REPLY_DRAFT`, `EM_DASH_IN_BODY`, excluded final recipients.
31. `correspondence_status`: per address, newest message from them (checked against its whole thread), newest sent to them, every draft to them. 50 drafts per address per call with `truncated`/`next_cursor`; `scheduled_sends` always `"unknown"`; states that Spam and Trash are excluded.
32. `find_transcript`: transcripts by filename date or range and/or keyword (name or full text), recursive over `TRANSCRIPTS_FOLDER_ID` across shared drives, drops "Notes by Gemini", metadata only.
33. `ghost_post_stats`: per published Ghost post, newest first: title, published_at, url, emailed, recipients, delivered, failed, opens, open_rate, clicks (null where Ghost does not provide it), plus `not_provided`. Read-only, no member data.
34. `ghost_subscriber_counts`: member totals only (all, free, paid, comped, newsletter_subscribers) from pagination totals; rows are discarded.
35. `ghost_create_draft`: creates a Ghost post with status hard-coded to draft (inputs title, html, tags only) and returns its editor link. Cannot publish, schedule or email; `NOT_A_DRAFT` if Ghost reports any other status. HTML is checked against a tag/attribute allowlist (`ghost_ops.html_problems`); scripts, iframes, forms, styles, `on*` attributes, non-http(s)/mailto URLs and comments (Ghost HTML cards) are refused as `UNSAFE_HTML`, because active content would run in Ghost admin preview with the owner's session.

## Environment Variables

Required:
- `GOOGLE_OAUTH_CLIENT_ID` — OAuth 2.0 client ID from GCP console
- `GOOGLE_OAUTH_CLIENT_SECRET` — OAuth 2.0 client secret
- `GOOGLE_OAUTH_REFRESH_TOKEN` — long-lived refresh token (generate via `auth_setup`)

Required for `gdoc_batch_replace`:
- `GDOC_REVIEW_DOC_IDS` — comma-separated file IDs for hand-review docs. `gdoc_batch_replace` **fails-closed** if this is unset or empty (returns `DENYLIST_NOT_CONFIGURED`). Docs in the list are refused unless `allow_review_docs=True`.

Required (OAuth, the only way in; missing or partial config refuses to start):
- `OAUTH_PUBLIC_BASE_URL` — public origin, e.g. `https://gdrive-mcp-1055579418514.us-central1.run.app`
- `OAUTH_GOOGLE_CLIENT_ID` / `OAUTH_GOOGLE_CLIENT_SECRET` — Google **Web** OAuth client used only for sign-in
- `OAUTH_SIGNING_KEY` — HS256 key for every code/token (≥32 chars); rotating it signs every client out
- `OAUTH_CLAUDE_CLIENT_ID` / `OAUTH_CLAUDE_CLIENT_SECRET` — the one pre-registered client (Claude's connector)
- `OAUTH_GOOGLE_RESPONSE_MODE` — `form_post` (default, keeps Google's code out of request URLs) or `query`

Gmail rules enforcement:
- `TRANSCRIPTS_FOLDER_ID`: root of the transcripts folder tree. Unset makes `find_transcript` return `TRANSCRIPTS_NOT_CONFIGURED`. Value in Claude Code memory.
- `OUTREACH_EXCLUSION_FILE_ID`: Drive id of Exclusion_List_Outreach. If set but unusable every draft is refused (no name fallback, so a file shared in by someone else can never be used). If unset the server resolves the file by that exact name among files the account owns (exactly one match required), else every draft is refused. Value in Claude Code memory.
- `OUTREACH_OVERRIDE_LOG_FILE_ID`: plain-text Drive file that gets one tab-separated line per exclusion override (UTC time, address, rule, draft id, reason). Unset makes every override refuse `OVERRIDE_LOG_NOT_CONFIGURED`.

Ghost newsletter tools:
- `GHOST_ADMIN_KEY`: Ghost Admin API key (`id:secret`), mounted from Secret Manager secret `ghost-admin-key`. Unset makes the three Ghost tools return `GHOST_NOT_CONFIGURED`. Never logged or returned.
- `GHOST_ADMIN_URL`: optional, defaults to `https://ai-newsletter.ghost.io`.

Optional:
- `PORT` — HTTP port for the FastMCP server (default 8080)
- `BLAST_RADIUS_MIN_DELTA` — min chars difference to trigger blast-radius guard (default 200)
- `BLAST_RADIUS_MAX_RATIO` — min deletion/insertion ratio to trigger blast-radius guard (default 2)
- `BACKUP_FOLDER_ID` — Drive folder for auto-snapshots on confirmed blast-radius trips (defaults to same folder as file)

## Key Constraints

- **The server never publishes or emails through Ghost.** The only Ghost write is a draft post; `ghost_ops.GhostAdmin.request` refuses every other method, path and query parameter before any network call (`tests/test_ghost_ops.py`).
- **The server never sends mail and never sends calendar invitations.** Drafts only; the owner sends. `gmail.compose` technically allows `messages.send`/`drafts.send` and Google has no drafts-only scope, so `tests/test_no_send_guard.py` fails if any module under `src/gsuite_mcp` calls `.send(` or passes `sendUpdates` of `all`/`externalOnly`.
- **Outreach exclusion on every draft write** (`create_reply_draft`, `create_new_draft`, `update_reply_draft`): every To/Cc/Bcc is checked against Exclusion_List_Outreach. Refused (`OUTREACH_EXCLUDED`, naming address and rule) when in `Exclusion_Pending_Classification`, in a "block all" section without "allowlist mode" (severed; also matched by display name), in an "allowlist mode" block section and not on the Allowlist, or on an allowlist-only domain (anthropic.com and openai.com always, plus any in "Domain rules") and not on the Allowlist. Only the address that starts a list item counts, so addresses in notes are ignored. Block and pending lists compare addresses canonically ("+tag" dropped; for Gmail, dots dropped and googlemail.com read as gmail.com); the Allowlist matches only the exact listed address. The tool descriptions tell the session to report every refusal to the owner and never to override unless the owner approved it in that conversation; scheduled runs must never override. Fail-closed (`EXCLUSION_LIST_UNAVAILABLE`); cache 120s; a failed reload never reuses the old cache. Override only via `exclusion_override_reason` (never for `UNPARSEABLE_RECIPIENT`), logged with tabs and line breaks stripped from every field to `OUTREACH_OVERRIDE_LOG_FILE_ID`; a new draft whose override cannot be logged is deleted. Whether someone at a personal address works at Anthropic or OpenAI is not checked here; that stays in the josh-email skill.

- **A silent scheduled morning is NOT a problem with this service. Do not debug it here.**
  Established 2026-08-25, re-confirmed 2026-09-04. On every affected morning Cloud Run
  logged zero errors **and zero inbound requests** — the client never dialled. Cold start
  was tested against the request logs and ruled out: the service is held warm by a
  5-minute Cloud Scheduler ping (12/hour, no gaps), `/warmup` answered 200 in 2.6ms at
  02:55, and measured p99 is 5.1s. The failure is upstream, in Claude Code's
  connector-attach step, and is a known platform defect (~15 issues on
  `anthropics/claude-code`, most closed "not planned"; #43397, #35899, #36327, and #40835
  — editing any scheduled task silently disables connectors on existing tasks).
  **When a scheduled run goes silent, check `derived_state.permission_mode` and the run's
  duration first, then the HEARTBEATS ledger — not this service.** A ~74s run matches
  health-sentinel's preflight-abort arithmetic; a frozen run sits at
  `worker_status = requires_action` on an unanswered permission prompt.
  To falsify this: find an affected morning where Cloud Run logs a request that errored or
  timed out. None has been found. Roughly a month of local debugging here preceded the one
  web search that found the defect already documented.
  (Note 2026-12-08: the warm-up evidence above describes the setup at the time. Since
  then the keepwarm job was paused (2026-09-29), the `gdrive-mcp-warmup` job deleted
  (2026-11-14), min-instances is 0, and the `/warmup` route was removed with the key door.
  The conclusion stands: Cloud Run still logged no request on those mornings.)

- One door (phase 2 of the OAuth migration, 2026-12): `/mcp-oauth` takes only OAuth access tokens from `oauth_server`, for `josh@josh.is` only. The legacy `/mcp` door with `?key=` was removed because Cloud Run request logs recorded the key in plain text; `/mcp` and every other non-public path now return 404. The OAuth discovery documents live only at the path-suffixed URLs (`/.well-known/oauth-protected-resource/mcp-oauth`, `/.well-known/oauth-authorization-server/oauth`); the bare discovery paths 404.
- No database, no state, no LLM calls
- `upload_file_start`/`upload_file_chunk`/`upload_file_finish` are a deliberate, scoped exception to "no database, no state": chunked-upload sessions live only in process memory plus a per-session temp file, with a 30-minute TTL. They do not survive a Cloud Run instance restart or a scale event that routes a later call to a different instance — that surfaces as a loud `UPLOAD_NOT_FOUND`, never silent data loss. Added because the server has no shared filesystem with any caller (confirmed HTTP-only transport, see `server.py:main()`), so a `source_path`-style parameter cannot work here; large `content_base64` payloads must instead be split across multiple tool calls.
- `search_threads`-style thread search and Gmail mailbox defaults are **out of scope for this repo** — this codebase has no `search_threads` tool and no Gmail-search-with-mailbox-default tool. Those behaviors belong to the separate built-in Gmail connector, not `gsuite-mcp`.
- Single-user OAuth only (service accounts removed)
- Streamable HTTP transport for Cloud Run
- `docx_suggest_edit` requires matches to fit within one paragraph (v1)
- Gmail scopes: `gmail.compose` + `gmail.readonly` + `gmail.insert` (narrowest for drafts + inbox delivery). Users must re-run `auth_setup` after upgrade to grant new scopes.
- Mutation tools refuse trashed files with `error: TRASHED_FILE`. Use `untrash_file` to restore first.
- Read tools return `trashed: true` with `trashed_time` for files in Drive trash.
- `gdoc_batch_replace` uses client-side matching with `deleteContentRange`+`insertText` (not `replaceAllText`), so cross-paragraph find/replace works. Always case-sensitive. Pure deletions (`replace_text=""`) emit only `deleteContentRange` (no empty `insertText`).
- `gdoc_batch_replace` requires `GDOC_REVIEW_DOC_IDS` to be set — fails-closed with `DENYLIST_NOT_CONFIGURED` if unset or empty. This is the safety guarantee for in-place edits: hand-review docs are walled off by the denylist.
- **Blast-radius guard** on `replace_section` and `gdoc_batch_replace`: large deletions (delta > `BLAST_RADIUS_MIN_DELTA` AND ratio > `BLAST_RADIUS_MAX_RATIO`) are refused with `BLAST_RADIUS_EXCEEDED`. Pass `confirm_delete_chars=<N>` to proceed. Confirmed blast-radius trips auto-create a backup copy before executing (returned as `backup_file_id`).
- `read_thread`/`read_document` never truncate silently — every response carries `truncated` + `next_cursor`; Docs pagination returns `STALE_CURSOR` when the doc changes mid-read, Gmail sets `thread_changed` and continues (threads are append-only).
- `read_document` comment projection fetches the first Drive comments page (pageSize 100) and sets an explicit `comments_truncated: true` when more exist; following the comment page token (full comment pagination) is out of scope for v1. Comments are returned on the first read page only (`cursor is None`); later body pages omit them (the list doesn't change across pages). A `cursor` passed to a comments-only request (`fields=["comments"]`) returns `INVALID_CURSOR` — cursors paginate the body only.
- `read_thread` decodes/quote-strips only the messages on the returned page (lazy walk from the cursor offset), so a full paginated walk is O(N) total, not O(N²).
- `text_replace`/`text_batch_replace`/`text_read_range` operate only on `text/*`, `application/json`, and `application/x-yaml` MIME types — refuse `application/vnd.google-apps.*` with a pointer to `replace_text`/`gdoc_batch_replace`, and refuse any other MIME with `UNSUPPORTED_MIME`. 5MB size ceiling (`FILE_TOO_LARGE` above that). Non-UTF-8 content is refused with `NOT_TEXT_FILE` — no lossy fallback codec.
- `text_replace`/`text_batch_replace` share one core (`text_ops.apply_edits_to_file`) with the Google Docs tools' safety guarantees: `expected_count` checked before any write, blast-radius guard (same env vars as `replace_section`/`gdoc_batch_replace`) with autobackup on a confirmed trip, and an optimistic-concurrency check (`CONCURRENT_MODIFICATION`) comparing `modifiedTime`/`md5Checksum` at read-time vs. immediately before write.
- `text_ops.ALWAYS_BACKUP_ON_WRITE` (currently `True`) makes every `text_replace`/`text_batch_replace` mutation snapshot an autobackup copy before writing, not just confirmed blast-radius trips — pending confirmation that Drive's `revisions()` API gives a reliable rollback point for plain-text files the way it does for Google Docs (see `docs/superpowers/specs/2026-07-11-text-file-editing-design.md` §8).
- `text_ops.detect_line_ending` returns `"\n"`, `"\r\n"`, or `"mixed"` (the last for files that don't use one convention uniformly, e.g. a bare `\n` alongside `\r\n`, or any lone `\r`). Only `"\n"`/`"\r\n"` files get their line endings normalized-then-restored around an edit; `"mixed"` files are decoded/encoded byte-for-byte unmodified so lines an edit didn't touch are never silently rewritten. `text_read_range`'s `line_ending` field can return `"mixed"`.
- `text_replace`/`text_batch_replace`'s `match_case=False` matching always goes through `re.IGNORECASE` (never a separately-casefolded string), so match offsets are always computed directly against the original file content — avoids corruption on inputs where casefolding changes length (e.g. German `ß`→`ss`).
- `text_read_range`'s `next_cursor` carries the original `end_line` bound (as `hard_end`) when one was given, so paginating through a budget-truncated bounded read via `next_cursor` stops at the caller's requested `end_line` rather than continuing to end-of-file.

## Session Tracking
Total Claude sessions: 88
Last session: 2026-08-27 13:49:51
