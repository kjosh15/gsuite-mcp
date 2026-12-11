# Enforce the owner's email rules in gsuite-mcp

Status on 2026-12-11: **deployed and merged to main** (PR #1, 2026-12-10; live revision `gdrive-mcp-00047-twf`). Not built: attachments on reply drafts, and calendar guest protection (needs a new OAuth consent). (Status on 2026-12-07 was: items 0 to 5 and the item 6 new-thread draft tool built on branch `feat/gmail-rules-enforcement`, plus the outreach exclusion gate, not deployed. Status on 2026-11-16 was: approved, not started.) Build it on its own branch. Deploy it only after the OAuth migration ([2026-11-16-oauth-migration-phase2.md](2026-11-16-oauth-migration-phase2.md)) is finished. Building can start before that, because building changes nothing live.

## Why

The owner keeps a ledger of AI failures: 292 entries since July. About 86 of them are things this server could prevent. The rules behind them already exist as written instructions and keep being broken. A rule the server enforces cannot be forgotten, and it holds on every surface: claude.ai, iPhone, desktop, Claude Code and scheduled tasks. The model to follow is the hard-wrap fix in `gmail_ops._html_body`: the server produces the right result whatever the caller sends.

## Hard rules for this work

1. **The server never sends mail.** No `messages.send` or `drafts.send` on any code path. Drafts only; the owner sends.
   - Add a test, written first, that fails if anything under `src/gsuite_mcp` calls a send method. Scan the AST for attribute calls named `send` on Gmail resources, and also grep for the strings `.send(` and `drafts().send`.
   - Why this has to live in code: the `gmail.compose` scope technically allows sending, and Google offers no drafts-only scope.
2. **No em-dashes (U+2014)** anywhere in this work: code, comments, docstrings, tests (except as test input, written with the Python escape for U+2014), commit messages and docs.
3. TDD for every item: write the failing test, watch it fail, then write the code (see the global AGENTS.md rules).
4. One commit per item, each with tests. `uv run pytest -q` and `uv run ruff check .` must be clean before every commit.
5. **Do not deploy.** The owner deploys with `scripts/deploy.sh`. Do not push without asking.
6. Tool descriptions are written for an LLM choosing between these tools and the native Gmail and Drive connectors' tools. State plainly what each tool guarantees that the native one does not, such as complete thread data or correct anchoring.

## Checks already done (2026-11-16)

- **Scopes:** `auth.py` requests `drive`, `documents`, `spreadsheets`, `gmail.compose`, `gmail.readonly` and `gmail.insert`.
  - `gmail.readonly` covers listing and searching messages.
  - `gmail.compose` covers `drafts.list`, `drafts.get` and `drafts.update`.
  - **No new consent is needed.**
- **Scheduled sends:** the Gmail API does not expose them. The account's label list has no SCHEDULED label. Tools must report scheduled sends as `"unknown"` and never omit them or guess.
- **Drive full-text search works on the transcript `.md` files.** `fullText contains` matched text/markdown files in the transcripts folder, so item 4 needs no index workaround.
- **Transcripts folder** ("Meetings") is in a **shared drive**. Its ID is in Claude Code memory (`gmail-rules-enforcement-plan.md`). It has a `2026` subfolder, so search recursively. Some transcripts are native Google Docs whose names still end in `.md`, so include both MIME types.
- `scripts/deploy.sh` expects 25 tools, which is stale; the server has 28. The OAuth phase 2 plan rewrites that smoke test. If this work lands after phase 2, update the count there. If it lands before, update it here.

## Items, in order

### 0. No-send guard test

Commit this first, so every later commit runs under it.

### 1. Reply drafts anchor to the right message (14 logged failures)

The owner's rule: a reply attaches to the **newest message in the thread that is from or to the person being written to**. That is not simply the newest message in the thread, because threads have side branches that leave that person out.

- `create_reply_draft`: make `in_reply_to_message_id` optional. The server code is in `gmail_ops.create_reply_draft` (around line 76), and the tool wrapper is in `server.py` (around line 1517).
- Resolution:
  1. Run `threads.get` with `format=metadata` and the headers From, To, Cc, Date, Message-ID and References.
  2. Drop messages labelled `DRAFT`.
  3. Keep messages where any address in `to` appears in From, To or Cc. Compare addresses case-insensitively, after parsing with `email.utils.getaddresses`.
  4. Pick the one with the highest `internalDate`.
  5. If none matches, refuse with `NO_MESSAGE_WITH_RECIPIENT` and list the thread's participants.
- If `in_reply_to_message_id` is supplied and is not the resolved anchor, refuse with `ANCHOR_MISMATCH`.
  - The error names the correct message's id, sender and date.
  - The caller can pass `override_anchor=True` to proceed anyway.
- The response gains an `anchored_to` field: `{message_id, from, date, snippet}`, where the snippet is the first few words. The caller shows this to the owner.
- `References` becomes the parent's `References` plus the parent's `Message-ID`. Today it carries only the parent's id (`gmail_ops.py` around line 132).
- Tests to cover:
  - The side-branch thread, where the newest message overall excludes the recipient.
  - Several `to` addresses.
  - Draft messages in the thread.
  - The mismatch refusal and the override.
  - No matching message.
  - Building the References chain.
  - The response field.

### 2. `update_reply_draft` (4 logged failures)

The native connector's `update_draft` strips the reply headers and turns the draft into a standalone message. The new tool fixes that.

- Inputs: `draft_id` and `body`. Optional: `to`, `cc`, `bcc` and `subject`.
- Steps:
  1. `drafts.get` with `format=full`.
  2. Keep `threadId`, `In-Reply-To`, `References` and `Subject` unless they are overridden.
  3. Rebuild the MIME with the same `_html_body` conversion.
  4. `drafts.update` with `message.threadId` set.
- Refuse with `DRAFT_NOT_FOUND` when the draft does not exist. Refuse with `NOT_A_REPLY_DRAFT` when the draft has no `In-Reply-To`; point to the new-thread draft tool (item 6) or the native connector.
- The em-dash rule (item 5) applies.

### 3. Where things stand with a person (about 30 logged failures, the most valuable item)

Sessions keep claiming "she never replied" or "no draft exists" based on native Gmail search, which shows only the first 5 messages of a thread.

- One tool. A working name is `correspondence_status`. Input: one or more email addresses.
- For each address, return:
  - **The newest message from them:** `messages.list` with `q="from:<addr>"`, plus a `threads.get` check so it is truly the newest one in its thread.
  - **The newest message from the owner to them:** `q="from:me (to:<addr> OR cc:<addr>)"` with `in:sent` semantics.
  - **Every draft addressed to them:** `drafts.list` with `q="to:<addr>"`. Paginate fully, or return a cursor.
  - Each entry has its date, subject, thread id and message or draft id.
- Every response carries:
  - `complete: true/false`.
  - `scheduled_sends: "unknown"`, with a short reason.
  - The same `truncated` and `next_cursor` contract as `read_thread`. Nothing is ever silently cut.
- State what is excluded, for example spam and trash, in the response itself.
- Tests to cover: no messages at all (a positive "none found, complete: true"), drafts pagination, several addresses, and the scheduled-sends field always being present.

### 4. `find_transcript` (about 10 logged failures)

Granola transcripts are named `YYYY-MM-DD_HHMM_<name>_<org>.md` and are often titled by topic, not by person.

- Configuration: a new environment variable `TRANSCRIPTS_FOLDER_ID`. If it is unset, the tool returns `TRANSCRIPTS_NOT_CONFIGURED`. Add it to the Cloud Run env (the value is in memory) and to `CLAUDE.md`.
- Inputs: `date` or `date_from`/`date_to`, `keyword`, and an optional `max_results` and `cursor`.
- Steps:
  1. Walk the subfolders of the transcripts folder, using `supportsAllDrives` and `includeItemsFromAllDrives`.
  2. Query `('<f1>' in parents or ...) and (fullText contains '<kw>' or name contains '<kw>') and trashed = false`.
  3. Filter dates on the **filename prefix**, not `modifiedTime`. Files are often edited later.
  4. Exclude anything whose name contains `Notes by Gemini`.
  5. Include `text/markdown`, `text/plain` and native Google Docs.
- Escape quotes in the keyword before putting it in the query.
- Return name, file id, date and time parsed from the name, mime type and link. Never return file content; callers use `download_file`, `read_document` or `text_read_range`.

### 5. No em-dashes in drafts (3 logged failures, non-negotiable)

- `create_reply_draft` and `update_reply_draft` refuse a body (and subject) containing U+2014 with `EM_DASH_IN_BODY`. The error gives the line, the column and a short excerpt around each occurrence.
- **Refuse; never rewrite.** The replacement punctuation is a writing decision for the caller.
- This is a shared helper, so the item 6 new-thread tool reuses it.

### 6. Later, only after the owner has reviewed items 1 to 5

- Attachments on reply drafts, given by Drive file id. A session recently made a standalone email because the reply tool refused attachments.
- A new-thread draft tool, with the same HTML and em-dash rules.

## Done means

- Tests for every new behaviour and every refusal path. pytest and ruff are clean.
- `CLAUDE.md` is updated: the tool list, the tool count (28 plus 3 for items 2 to 4, so 31; plus 1 more after item 6), the new environment variable, and the no-send constraint.
- The tool-count assertion in `tests/test_oauth_app.py` and the smoke test count in `scripts/deploy.sh` are both updated.
- A short summary for the owner covering:
  - What shipped.
  - What was not built, and why.
  - Anything that needs the owner. Ideally that is nothing, since the scopes and folder are already resolved.
  - Questions in one numbered list at the end.
