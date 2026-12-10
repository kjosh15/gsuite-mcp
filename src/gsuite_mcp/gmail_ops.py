"""Gmail API operations: thread-aware draft creation and inbox delivery."""

import asyncio
import base64
import html
import re
from email.mime.text import MIMEText
from email.utils import formatdate, getaddresses
from typing import Any, Optional

from googleapiclient.errors import HttpError

from gsuite_mcp import gmail_quotes, pagination


def _get_header(headers: list[dict], name: str) -> str:
    """Extract a header value from Gmail's payload.headers list."""
    for h in headers:
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _make_reply_subject(original_subject: str) -> str:
    """Add 'Re: ' prefix, avoiding duplication."""
    stripped = re.sub(r"^(Re:\s*)+", "", original_subject, flags=re.IGNORECASE)
    return f"Re: {stripped}"


_HTML_TAG_RE = re.compile(
    r"</?(?:p|br|div|ul|ol|li|a|b|i|strong|em|span|table)\b[^>]*>", re.IGNORECASE
)
_BULLET_RE = re.compile(r"^(?:[-*] |\u2022)\s*")
# A line at least this long that ends in a newline was hard-wrapped, not broken.
_HARD_WRAP_MIN_CHARS = 60


def _join_lines(lines: list[str]) -> str:
    """Join escaped lines: hard wraps become spaces, short-line breaks <br>."""
    out = lines[0]
    for prev, line in zip(lines, lines[1:]):
        out += (" " if len(prev) >= _HARD_WRAP_MIN_CHARS else "<br>") + line
    return out


def _html_body(body: str, content_type: str) -> str:
    """Return body as HTML, converting plain text so Gmail never shows hard wraps.

    A body containing common HTML tags passes through unchanged. Anything else is
    treated as plain text whatever content_type says, because "html" is the
    default and callers omitting it still send hard-wrapped plain text. Plain
    text: blank lines separate <p> paragraphs; inside a paragraph a break
    after a 60+ char line is a hard wrap (joined with a space) and a break after
    a shorter line becomes <br>; paragraphs starting with "- ", "* " or "\u2022"
    become a <ul>, continuation lines joining onto the previous <li>.
    """
    if _HTML_TAG_RE.search(body):
        return body
    text = body.replace("\r\n", "\n").strip()
    parts = []
    for para in re.split(r"\n\s*\n", text):
        lines = [line.strip() for line in para.split("\n") if line.strip()]
        if not lines:
            continue
        if _BULLET_RE.match(lines[0]):
            items: list[str] = []
            for line in lines:
                if _BULLET_RE.match(line):
                    items.append(html.escape(_BULLET_RE.sub("", line, count=1)))
                else:
                    items[-1] += " " + html.escape(line)
            parts.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
        else:
            parts.append("<p>" + _join_lines([html.escape(x) for x in lines]) + "</p>")
    return "".join(parts)


# U+2014 itself plus its HTML entity spellings.
_EM_DASH_RE = re.compile(r"—|&mdash;|&#8212;|&#x2014;", re.IGNORECASE)


def find_em_dashes(text: str) -> list[dict[str, Any]]:
    """Return line, column (1-based) and a short excerpt for each em-dash."""
    hits = []
    for m in _EM_DASH_RE.finditer(text or ""):
        line_start = text.rfind("\n", 0, m.start()) + 1
        hits.append({
            "line": text.count("\n", 0, m.start()) + 1,
            "column": m.start() - line_start + 1,
            "excerpt": text[max(0, m.start() - 20):m.end() + 20],
        })
    return hits


def em_dash_refusal(body: str, subject: Optional[str]) -> Optional[dict[str, Any]]:
    """EM_DASH_IN_BODY error for a draft's body or subject, or None if clean.

    Refuses rather than rewrites: the replacement punctuation is a writing
    decision for the caller.
    """
    occurrences = [
        {"field": field, **hit}
        for field, text in (("subject", subject or ""), ("body", body or ""))
        for hit in find_em_dashes(text)
    ]
    if not occurrences:
        return None
    return {
        "error": "EM_DASH_IN_BODY",
        "retryable": False,
        "occurrences": occurrences,
        "message": (
            "Drafts may not contain em-dashes (U+2014). Rewrite each listed "
            "occurrence with other punctuation and call again."
        ),
    }


_ANCHOR_HEADERS = ["From", "To", "Cc", "Date", "Message-ID", "References", "Subject"]


def _addresses(*values: str) -> set[str]:
    """Lower-cased bare addresses parsed from one or more header values."""
    # Parse each value on its own: strict parsing rejects the whole batch
    # when any one value is empty.
    found: set[str] = set()
    for value in values:
        if value and value.strip():
            found |= {a.lower() for _, a in getaddresses([value]) if "@" in a}
    return found


def _message_addresses(msg: dict) -> set[str]:
    headers = msg.get("payload", {}).get("headers", [])
    return _addresses(*(_get_header(headers, h) for h in ("From", "To", "Cc")))


def resolve_reply_anchor(thread: dict, to: str) -> Optional[dict]:
    """Return the newest non-draft message from or to any address in ``to``.

    The newest message in a thread can belong to a side branch that leaves
    the recipient out, so the anchor is the newest message whose From, To or
    Cc includes one of the recipients. Returns None when no message matches.
    """
    wanted = _addresses(to)
    candidates = [
        m for m in thread.get("messages", [])
        if "DRAFT" not in m.get("labelIds", []) and wanted & _message_addresses(m)
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda m: int(m.get("internalDate", "0")))


def _snippet(msg: dict, words: int = 12) -> str:
    return " ".join(html.unescape(msg.get("snippet", "")).split()[:words])


def _anchor_summary(msg: dict) -> dict[str, str]:
    headers = msg.get("payload", {}).get("headers", [])
    return {
        "message_id": msg.get("id", ""),
        "from": _get_header(headers, "From"),
        "date": _get_header(headers, "Date"),
        "snippet": _snippet(msg),
    }


def _thread_participants(thread: dict) -> list[str]:
    found: set[str] = set()
    for m in thread.get("messages", []):
        if "DRAFT" not in m.get("labelIds", []):
            found |= _message_addresses(m)
    return sorted(found)


async def create_reply_draft(
    gmail_service,
    thread_id: str,
    to: str,
    body: str,
    in_reply_to_message_id: Optional[str] = None,
    override_anchor: bool = False,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    subject: Optional[str] = None,
    content_type: str = "html",
    gate=None,
) -> dict[str, Any]:
    """Create a Gmail draft replying in a thread, anchored to the right message.

    The parent is the newest non-draft message in the thread from or to any
    address in ``to`` (see resolve_reply_anchor). A supplied
    ``in_reply_to_message_id`` that differs from that anchor is refused with
    ANCHOR_MISMATCH unless ``override_anchor`` is True.

    Args:
        gmail_service: Authenticated Gmail API service object.
        thread_id: Gmail thread ID to attach the draft to.
        to: Recipient address(es), comma separated.
        body: Draft body, HTML or plain text (plain is converted to HTML).
        in_reply_to_message_id: Optional Gmail message ID the caller expects
            to reply to. Checked against the resolved anchor.
        override_anchor: Use ``in_reply_to_message_id`` even when it is not
            the resolved anchor.
        cc: Optional CC recipients.
        bcc: Optional BCC recipients.
        subject: Optional subject override. Auto-generates 'Re: <original>'.
        content_type: Advisory only: the draft is always text/html.

    Returns:
        dict with draft_id, message_id, thread_id, in_reply_to, subject, to,
        anchored_to, confirmation; or an error dict
        (EM_DASH_IN_BODY, NO_MESSAGE_WITH_RECIPIENT, ANCHOR_MISMATCH,
        MESSAGE_NOT_IN_THREAD).
    """
    refusal = em_dash_refusal(body, subject)
    if refusal:
        return refusal
    if gate is not None:
        refusal = await gate.check(to, cc, bcc)
        if refusal:
            return refusal
    thread = await asyncio.to_thread(
        lambda: gmail_service.users()
        .threads()
        .get(userId="me", id=thread_id, format="metadata",
             metadataHeaders=_ANCHOR_HEADERS)
        .execute()
    )
    anchor = resolve_reply_anchor(thread, to)
    if anchor is None:
        return {
            "error": "NO_MESSAGE_WITH_RECIPIENT",
            "retryable": False,
            "participants": _thread_participants(thread),
            "message": (
                f"No message in thread {thread_id} is from or to {to}. "
                "Check the recipient against the participants listed."
            ),
        }

    parent = anchor
    if in_reply_to_message_id and in_reply_to_message_id != anchor.get("id"):
        if not override_anchor:
            correct = _anchor_summary(anchor)
            return {
                "error": "ANCHOR_MISMATCH",
                "retryable": False,
                "correct_anchor": correct,
                "message": (
                    f"The newest message from or to {to} is {correct['message_id']}"
                    f" from {correct['from']} on {correct['date']}, not "
                    f"{in_reply_to_message_id}. Omit in_reply_to_message_id, or "
                    "pass override_anchor=True to reply to it anyway."
                ),
            }
        parent = next(
            (m for m in thread.get("messages", [])
             if m.get("id") == in_reply_to_message_id),
            None,
        )
        if parent is None:
            return {
                "error": "MESSAGE_NOT_IN_THREAD",
                "retryable": False,
                "message": (
                    f"Message {in_reply_to_message_id} is not in thread {thread_id}."
                ),
            }

    headers = parent.get("payload", {}).get("headers", [])
    rfc_message_id = _get_header(headers, "Message-ID")
    references = " ".join(
        x for x in (_get_header(headers, "References"), rfc_message_id) if x
    )
    if subject is None:
        subject = _make_reply_subject(_get_header(headers, "Subject"))

    raw = _build_raw_draft(body, content_type, to, subject, cc, bcc,
                           rfc_message_id, references)
    draft = await asyncio.to_thread(
        lambda: gmail_service.users()
        .drafts()
        .create(
            userId="me",
            body={"message": {"raw": raw, "threadId": thread_id}},
        )
        .execute()
    )

    return await _finish_created(gmail_service, gate, draft, {
        "draft_id": draft["id"],
        "message_id": draft["message"]["id"],
        "thread_id": draft["message"]["threadId"],
        "in_reply_to": rfc_message_id,
        "subject": subject,
        "to": to,
        "anchored_to": _anchor_summary(parent),
        "confirmation": f"Draft created in thread {thread_id}",
    })


async def _finish_created(gmail_service, gate, draft: dict, result: dict) -> dict:
    """Log any exclusion override for a new draft; delete the draft if that fails.

    An override that cannot be logged must not leave a draft behind, so the
    draft is deleted (drafts.delete, never a send) and the error returned.
    """
    if gate is None:
        return result
    log_error = await gate.record_override(draft["id"])
    if log_error:
        await asyncio.to_thread(
            lambda: gmail_service.users().drafts()
            .delete(userId="me", id=draft["id"]).execute()
        )
        return {**log_error, "draft_deleted": True}
    if gate.override_summary:
        result["exclusion_override"] = gate.override_summary
    return result


def _build_raw_draft(
    body: str,
    content_type: str,
    to: str,
    subject: str,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    in_reply_to: str = "",
    references: str = "",
) -> str:
    """Base64url MIME for a draft. Always text/html: plain drafts render hard-wrapped."""
    msg = MIMEText(_html_body(body, content_type), "html", "utf-8")
    msg["To"] = to
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    return base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")


async def create_new_draft(
    gmail_service,
    to: str,
    subject: str,
    body: str,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    content_type: str = "html",
    gate=None,
) -> dict[str, Any]:
    """Create a Gmail draft that starts a new thread. Never sends.

    Returns:
        dict with draft_id, message_id, thread_id, subject, to; or
        EM_DASH_IN_BODY.
    """
    refusal = em_dash_refusal(body, subject)
    if refusal:
        return refusal
    if gate is not None:
        refusal = await gate.check(to, cc, bcc)
        if refusal:
            return refusal
    raw = _build_raw_draft(body, content_type, to, subject, cc, bcc)
    draft = await asyncio.to_thread(
        lambda: gmail_service.users()
        .drafts()
        .create(userId="me", body={"message": {"raw": raw}})
        .execute()
    )
    return await _finish_created(gmail_service, gate, draft, {
        "draft_id": draft["id"],
        "message_id": draft["message"]["id"],
        "thread_id": draft["message"].get("threadId", ""),
        "subject": subject,
        "to": to,
        "confirmation": "New-thread draft created",
    })


def _http_status(exc: HttpError) -> int:
    return exc.resp.status if exc.resp else 0


async def update_reply_draft(
    gmail_service,
    draft_id: str,
    body: str,
    to: Optional[str] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
    subject: Optional[str] = None,
    content_type: str = "html",
    gate=None,
) -> dict[str, Any]:
    """Replace a reply draft's body, keeping its thread and reply headers.

    ``gate`` (an outreach_exclusion.ExclusionGate) checks the final To, Cc
    and Bcc before writing; the same applies to the two create functions.

    threadId, In-Reply-To, References, Subject and recipients are carried over
    from the existing draft unless overridden. Passing an empty string for
    cc or bcc removes it.

    Returns:
        dict with draft_id, message_id, thread_id, in_reply_to, subject, to;
        or an error dict (EM_DASH_IN_BODY, DRAFT_NOT_FOUND, NOT_A_REPLY_DRAFT).
    """
    refusal = em_dash_refusal(body, subject)
    if refusal:
        return refusal
    try:
        existing = await asyncio.to_thread(
            lambda: gmail_service.users()
            .drafts()
            .get(userId="me", id=draft_id, format="full")
            .execute()
        )
    except HttpError as exc:
        if _http_status(exc) in (400, 404):
            return {
                "error": "DRAFT_NOT_FOUND",
                "retryable": False,
                "message": f"No draft with id {draft_id}.",
            }
        raise

    message = existing.get("message", {})
    headers = message.get("payload", {}).get("headers", [])
    in_reply_to = _get_header(headers, "In-Reply-To")
    if not in_reply_to:
        return {
            "error": "NOT_A_REPLY_DRAFT",
            "retryable": False,
            "message": (
                f"Draft {draft_id} has no In-Reply-To header, so it is not a "
                "reply. Use create_new_draft for a new thread."
            ),
        }

    thread_id = message.get("threadId", "")
    to = _get_header(headers, "To") if to is None else to
    cc = _get_header(headers, "Cc") if cc is None else cc
    bcc = _get_header(headers, "Bcc") if bcc is None else bcc
    subject = _get_header(headers, "Subject") if subject is None else subject
    if gate is not None:
        # Check the recipients the draft will have after this update, and
        # log any override before writing, since an update cannot be undone.
        refusal = await gate.check(to, cc, bcc)
        if refusal:
            return refusal
        log_error = await gate.record_override(draft_id)
        if log_error:
            return log_error
    raw = _build_raw_draft(body, content_type, to, subject, cc, bcc,
                           in_reply_to, _get_header(headers, "References"))
    updated = await asyncio.to_thread(
        lambda: gmail_service.users()
        .drafts()
        .update(
            userId="me",
            id=draft_id,
            body={"id": draft_id, "message": {"raw": raw, "threadId": thread_id}},
        )
        .execute()
    )
    result = {
        "draft_id": updated["id"],
        "message_id": updated["message"]["id"],
        "thread_id": updated["message"].get("threadId", thread_id),
        "in_reply_to": in_reply_to,
        "subject": subject,
        "to": to,
        "confirmation": f"Draft {draft_id} updated in thread {thread_id}",
    }
    if gate is not None and gate.override_summary:
        result["exclusion_override"] = gate.override_summary
    return result


_ADDRESS_RE = re.compile(r"^[^\s@\"'()<>,;:]+@[^\s@\"'()<>,;:]+\.[^\s@\"'()<>,;:]+$")
_STATUS_HEADERS = ["From", "To", "Cc", "Bcc", "Date", "Subject"]
_DRAFTS_PAGE_SIZE = 50
_SCHEDULED_SENDS = {
    "status": "unknown",
    "reason": (
        "The Gmail API does not expose scheduled sends, so a scheduled "
        "message to this person may exist and is not reported here."
    ),
}
_EXCLUDED = "Spam and Trash are not searched."


def _headers_of(msg: dict) -> list[dict]:
    return msg.get("payload", {}).get("headers", [])


def _from_them(addr: str):
    return lambda m: (
        "DRAFT" not in m.get("labelIds", [])
        and addr in _addresses(_get_header(_headers_of(m), "From"))
    )


def _from_me_to(addr: str):
    def match(m: dict) -> bool:
        h = _headers_of(m)
        return "SENT" in m.get("labelIds", []) and addr in _addresses(
            _get_header(h, "To"), _get_header(h, "Cc"), _get_header(h, "Bcc")
        )
    return match


async def _newest_matching(gmail_service, query: str, match) -> Optional[dict]:
    """Newest message matching ``match``, found via search then thread check.

    Search finds the most recent hit; its thread is then read in full so a
    newer message in the same thread is not missed.
    """
    found = await asyncio.to_thread(
        lambda: gmail_service.users().messages()
        .list(userId="me", q=query, maxResults=1, includeSpamTrash=False)
        .execute()
    )
    hits = found.get("messages", [])
    if not hits:
        return None
    thread_id = hits[0]["threadId"]
    thread = await asyncio.to_thread(
        lambda: gmail_service.users().threads()
        .get(userId="me", id=thread_id, format="metadata",
             metadataHeaders=_STATUS_HEADERS)
        .execute()
    )
    matches = [m for m in thread.get("messages", []) if match(m)]
    if not matches:
        return None
    newest = max(matches, key=lambda m: int(m.get("internalDate", "0")))
    h = _headers_of(newest)
    return {
        "message_id": newest.get("id", ""),
        "thread_id": newest.get("threadId", thread_id),
        "date": _get_header(h, "Date"),
        "subject": _get_header(h, "Subject"),
    }


async def _drafts_to(gmail_service, addr: str, page_token: Optional[str]):
    """One page of drafts addressed to addr. Returns (drafts, next_page_token)."""
    query = f"to:{addr} OR cc:{addr} OR bcc:{addr}"
    page = await asyncio.to_thread(
        lambda: gmail_service.users().drafts()
        .list(userId="me", q=query, maxResults=_DRAFTS_PAGE_SIZE,
              pageToken=page_token)
        .execute()
    )
    out = []
    for stub in page.get("drafts", []):
        draft = await asyncio.to_thread(
            lambda: gmail_service.users().drafts()
            .get(userId="me", id=stub["id"], format="metadata",
                 metadataHeaders=["Subject", "Date"])
            .execute()
        )
        msg = draft.get("message", {})
        h = _headers_of(msg)
        out.append({
            "draft_id": draft.get("id", stub["id"]),
            "message_id": msg.get("id", ""),
            "thread_id": msg.get("threadId", ""),
            "date": _get_header(h, "Date"),
            "subject": _get_header(h, "Subject"),
        })
    return out, page.get("nextPageToken")


async def correspondence_status(
    gmail_service,
    addresses: list[str],
    cursor: Optional[str] = None,
) -> dict[str, Any]:
    """Where things stand with each address: newest each way, and every draft.

    For each address: the newest message from them, the newest message the
    owner sent to them (To, Cc or Bcc), and every draft addressed to them.
    Drafts come 50 per address per call; more set ``truncated`` and a
    ``next_cursor`` that continues only the addresses with drafts left.
    """
    wanted = [a.strip().lower() for a in addresses]
    bad = [a for a in wanted if not _ADDRESS_RE.match(a)]
    if bad or not wanted:
        return {
            "error": "INVALID_ADDRESS",
            "retryable": False,
            "message": f"Not a plain email address: {bad or addresses}",
        }

    tokens: dict[str, Optional[str]] = {a: None for a in wanted}
    if cursor is not None:
        try:
            payload = pagination.decode_cursor(cursor)
            if payload.get("kind") != "correspondence":
                raise ValueError("wrong cursor kind")
            tokens = dict(payload["draft_tokens"])
            if not set(tokens) <= set(wanted):
                raise ValueError("cursor addresses differ from request")
        except (ValueError, KeyError, TypeError):
            return {
                "error": "INVALID_CURSOR",
                "retryable": False,
                "message": "Cursor is malformed or does not match these addresses.",
            }

    entries = []
    pending: dict[str, str] = {}
    for addr in tokens:
        them = await _newest_matching(gmail_service, f"from:{addr}", _from_them(addr))
        mine = await _newest_matching(
            gmail_service,
            f"in:sent (to:{addr} OR cc:{addr} OR bcc:{addr})",
            _from_me_to(addr),
        )
        drafts, next_token = await _drafts_to(gmail_service, addr, tokens[addr])
        if next_token:
            pending[addr] = next_token
        entries.append({
            "address": addr,
            "newest_from_them": them,
            "newest_from_me": mine,
            "drafts": drafts,
            "drafts_truncated": bool(next_token),
        })

    truncated = bool(pending)
    return {
        "addresses": entries,
        "complete": not truncated,
        "truncated": truncated,
        "next_cursor": (
            pagination.encode_cursor({"kind": "correspondence", "draft_tokens": pending})
            if truncated else None
        ),
        "scheduled_sends": dict(_SCHEDULED_SENDS),
        "excluded": _EXCLUDED,
    }


def _decode_part(data: str) -> str:
    """Base64url-decode a Gmail message part body, tolerating missing padding."""
    if not data:
        return ""
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")


def _extract_plain_and_html(payload: dict) -> tuple[str, str]:
    """Walk a message payload's MIME tree; return (plain_text, html_text)."""
    mime = payload.get("mimeType", "")
    data = payload.get("body", {}).get("data", "")
    if mime == "text/plain":
        return _decode_part(data), ""
    if mime == "text/html":
        return "", _decode_part(data)
    plain, html = "", ""
    for part in payload.get("parts", []):
        p, h = _extract_plain_and_html(part)
        plain = plain or p
        html = html or h
    return plain, html


def _message_body(payload: dict, strip_quotes: bool) -> tuple[str, bool]:
    """Return (body_text, quoted_history_stripped) for one message payload."""
    plain, html = _extract_plain_and_html(payload)
    text = plain if plain else gmail_quotes.html_to_text(html)
    if strip_quotes:
        return gmail_quotes.strip_quoted_history(text)
    return text, False


def _build_message_item(msg: dict, strip_quotes: bool) -> tuple[dict[str, Any], int]:
    """Build one message's response item and its UTF-8 body size in bytes."""
    payload = msg.get("payload", {})
    headers = payload.get("headers", [])
    body_text, stripped = _message_body(payload, strip_quotes)
    item = {
        "id": msg.get("id", ""),
        "from": _get_header(headers, "From"),
        "to": _get_header(headers, "To"),
        "date": _get_header(headers, "Date"),
        "subject": _get_header(headers, "Subject"),
        "body": body_text,
        "quoted_history_stripped": stripped,
    }
    return item, len(body_text.encode("utf-8"))


async def read_thread(
    gmail_service,
    thread_id: str,
    strip_quoted_history: bool = False,
    message_limit: int | None = None,
    cursor: str | None = None,
    max_bytes: int = 100_000,
) -> dict[str, Any]:
    """Read a Gmail thread with bounded, cursor-based pagination.

    Threads are append-only: existing messages never change, so an offset
    cursor stays valid. If new messages arrived since the cursor was issued
    the response sets ``thread_changed: true`` and continues.

    Args:
        gmail_service: Authenticated Gmail API service object.
        thread_id: Gmail thread ID.
        strip_quoted_history: When True, return only each message's net-new
            body text; each message reports ``quoted_history_stripped``.
        message_limit: Optional max messages per page (in addition to max_bytes).
        cursor: Opaque page token from a prior call.
        max_bytes: Response body size budget (default 100_000).

    Returns:
        dict with thread_id, messages, truncated, next_cursor, thread_changed;
        or an INVALID_CURSOR error dict.
    """
    thread = await asyncio.to_thread(
        lambda: gmail_service.users()
        .threads()
        .get(userId="me", id=thread_id, format="full")
        .execute()
    )
    messages = thread.get("messages", [])
    history_id = thread.get("historyId", "")

    start = 0
    prev_history = None
    if cursor is not None:
        try:
            payload = pagination.decode_cursor(cursor)
            start = pagination.offset_from(payload, len(messages))
        except ValueError:
            return {
                "error": "INVALID_CURSOR",
                "retryable": False,
                "message": "Cursor is malformed or unrecognized.",
            }
        prev_history = payload.get("history_id")

    limit = message_limit if (message_limit is None or message_limit >= 1) else 1

    # Walk only this page's messages: extract/quote-strip lazily from `start`,
    # accumulating UTF-8 body bytes, and stop at the message-count or byte
    # budget. Messages before `start` and beyond the page are never decoded, so
    # a full paginated walk is O(N) total rather than O(N^2). The first message
    # is always included (forward-progress guarantee) even if it alone exceeds
    # the budget.
    n = len(messages)
    page: list[dict[str, Any]] = []
    total = 0
    idx = start
    while idx < n:
        if limit is not None and len(page) >= limit:
            break
        item, size = _build_message_item(messages[idx], strip_quoted_history)
        if page and total + size > max_bytes:
            break
        page.append(item)
        total += size
        idx += 1

    truncated = idx < n
    next_cursor = (
        pagination.encode_cursor(
            {"kind": "thread", "offset": idx, "history_id": history_id}
        )
        if truncated
        else None
    )

    return {
        "thread_id": thread_id,
        "messages": page,
        "truncated": truncated,
        "next_cursor": next_cursor,
        "thread_changed": prev_history is not None and prev_history != history_id,
    }


_SELF_ADDRESS = "josh@josh.is"


async def deliver_to_inbox(
    gmail_service,
    subject: str,
    body: str,
    content_type: str = "plain",
) -> dict[str, Any]:
    """Insert a message directly into the authenticated user's own inbox.

    Uses Gmail API users.messages.insert (NOT send). This method can only
    write to the authenticated user's mailbox — it cannot transmit to
    third parties.

    Args:
        gmail_service: Authenticated Gmail API service object.
        subject: Email subject line.
        body: Message body (plain text or HTML).
        content_type: 'plain' (default) or 'html'.

    Returns:
        dict with message_id and thread_id.
    """
    mime_subtype = "html" if content_type == "html" else "plain"
    msg = MIMEText(body, mime_subtype)
    msg["From"] = _SELF_ADDRESS
    msg["To"] = _SELF_ADDRESS
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)

    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")

    result = await asyncio.to_thread(
        lambda: gmail_service.users()
        .messages()
        .insert(
            userId="me",
            body={
                "raw": raw,
                "labelIds": ["INBOX", "UNREAD"],
            },
            internalDateSource="dateHeader",
        )
        .execute()
    )

    return {
        "message_id": result["id"],
        "thread_id": result["threadId"],
    }
