"""Outreach exclusion list: refuse drafts to excluded recipients.

The owner keeps a Markdown file, Exclusion_List_Outreach, that governs who
may receive outbound drafts. This module parses it and checks every To, Cc
and Bcc address on every draft write. It is fail-closed: a list that cannot
be read or parsed refuses the draft.

Sections are found by their "## " headings:
- "Allowlist ...": addresses approved despite their domain.
- "Exclusion_Pending_Classification": excluded until the owner classifies
  them. Every address anywhere in the section counts.
- headings containing "block all": block lists. With "allowlist mode" in
  the heading the Allowlist overrides them; without it (for example
  severed relationships) nothing does, and list items without an address
  are matched by name against the recipient's display name.
- "Domain rules": "`domain`: ALLOWLIST mode" lines. anthropic.com and
  openai.com are always in allowlist mode, whatever the file says.

Addresses are compared in canonical form (see ``canonical_address``), so a
"+tag" or, for Gmail, a dot or googlemail.com cannot slip past a block.
The Allowlist is the exception: it matches only the exact listed address.

In block lists and the Allowlist only the address that starts a list item
counts, so an address mentioned in a note is never treated as listed.

Judging whether someone at a personal address works at one of those
companies needs outside lookups and stays with the caller.
"""

import asyncio
import io
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import getaddresses
from typing import Any, Optional

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

BUILT_IN_ALLOWLIST_DOMAINS = frozenset({"anthropic.com", "openai.com"})
EXCLUSION_LIST_NAME = "Exclusion_List_Outreach"
# An edit to the list takes effect within this many seconds.
CACHE_TTL_SECONDS = 120
GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
TEXT_MIMES = ("text/", "application/json", "application/x-yaml")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_LEADING_EMAIL_RE = re.compile(
    r"^-\s+`?([A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)`?(?=[\s:,;]|$)"
)
_DOMAIN_RULE_RE = re.compile(r"^-\s+`?([a-z0-9.-]+\.[a-z]+)`?\s*:\s*allowlist mode",
                             re.IGNORECASE)
_NAME_ITEM_RE = re.compile(r"^-\s+([^(:.\n]{2,}?)\s*(?:\(|:|\.|$)")


class ExclusionListError(Exception):
    """The exclusion list could not be read or parsed. Drafts are refused."""


@dataclass
class ExclusionList:
    allowlist: set[str] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)
    # address -> heading of the block section it is in
    orbit_blocks: dict[str, str] = field(default_factory=dict)
    absolute_blocks: dict[str, str] = field(default_factory=dict)
    # casefolded name -> heading
    severed_names: dict[str, str] = field(default_factory=dict)
    allowlist_domains: set[str] = field(default_factory=set)


def _sections(text: str) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("## "):
            out.append((line[3:].strip(), []))
        elif out:
            out[-1][1].append(line)
    return out


def canonical_address(address: str) -> str:
    """The mailbox an address delivers to: lowercased, "+tag" dropped, and
    for Gmail dots dropped and googlemail.com read as gmail.com."""
    local, _, host = address.strip().lower().rpartition("@")
    local = local.split("+", 1)[0]
    if host == "googlemail.com":
        host = "gmail.com"
    if host == "gmail.com":
        local = local.replace(".", "")
    return f"{local}@{host}"


def _norm_name(name: str) -> str:
    return " ".join(name.split()).casefold()


def parse_exclusion_list(text: str) -> ExclusionList:
    """Parse the Markdown list. Raises ExclusionListError if a section is missing."""
    lists = ExclusionList(allowlist_domains=set(BUILT_IN_ALLOWLIST_DOMAINS))
    seen_allow = seen_pending = seen_block = False
    for heading, lines in _sections(text or ""):
        h = heading.lower()
        if h.startswith("allowlist"):
            seen_allow = True
            for line in lines:
                m = _LEADING_EMAIL_RE.match(line.strip())
                if m:
                    lists.allowlist.add(m.group(1).lower())
        elif "exclusion_pending_classification" in h:
            seen_pending = True
            for line in lines:
                lists.pending |= {canonical_address(e) for e in _EMAIL_RE.findall(line)}
        elif "block all" in h:
            seen_block = True
            orbit = "allowlist mode" in h
            target = lists.orbit_blocks if orbit else lists.absolute_blocks
            for line in lines:
                item = line.strip()
                m = _LEADING_EMAIL_RE.match(item)
                if m:
                    target[canonical_address(m.group(1))] = heading
                elif not orbit and item.startswith("- "):
                    n = _NAME_ITEM_RE.match(item)
                    if n:
                        lists.severed_names[_norm_name(n.group(1))] = heading
        elif h.startswith("domain rules"):
            for line in lines:
                m = _DOMAIN_RULE_RE.match(line.strip())
                if m:
                    lists.allowlist_domains.add(m.group(1).lower())

    missing = [name for name, seen in (
        ("Allowlist", seen_allow),
        ("Exclusion_Pending_Classification", seen_pending),
    ) if not seen]
    if missing:
        raise ExclusionListError(
            f"Required section(s) not found: {', '.join(missing)}. The list may "
            "have been renamed or restructured."
        )
    if not seen_block:
        raise ExclusionListError(
            "No block list sections found (headings containing 'block all')."
        )
    return lists


def _domain_rule(address: str, domains: set[str]) -> Optional[str]:
    host = address.rsplit("@", 1)[-1]
    for d in domains:
        if host == d or host.endswith("." + d):
            return d
    return None


def _violation(address: str, field_name: str, rule: str, detail: str) -> dict[str, str]:
    return {"address": address, "field": field_name, "rule": rule, "detail": detail}


def _check_one(lists: ExclusionList, name: str, addr: str, fld: str):
    key = canonical_address(addr)
    if key in lists.pending:
        return _violation(addr, fld, "PENDING_CLASSIFICATION",
                          "Listed in Exclusion_Pending_Classification.")
    if key in lists.absolute_blocks:
        return _violation(addr, fld, "BLOCK_LIST",
                          f"Listed under '{lists.absolute_blocks[key]}'.")
    if name and _norm_name(name) in lists.severed_names:
        return _violation(addr, fld, "SEVERED_NAME",
                          f"Display name '{name}' is listed under "
                          f"'{lists.severed_names[_norm_name(name)]}'.")
    # Exact match only: canonical forms widen blocks, never the exception.
    if addr in lists.allowlist:
        return None
    if key in lists.orbit_blocks:
        return _violation(addr, fld, "BLOCK_LIST",
                          f"Listed under '{lists.orbit_blocks[key]}' and not "
                          "on the Allowlist.")
    domain = _domain_rule(addr, lists.allowlist_domains)
    if domain:
        return _violation(addr, fld, "DOMAIN_ALLOWLIST_ONLY",
                          f"Domain {domain} is allowlist-only and this address "
                          "is not on the Allowlist.")
    return None


def check_recipients(
    lists: ExclusionList,
    to: Optional[str] = None,
    cc: Optional[str] = None,
    bcc: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Return one violation per blocked or unparseable recipient; [] if all pass."""
    violations = []
    for fld, value in (("to", to), ("cc", cc), ("bcc", bcc)):
        if not value or not value.strip():
            continue
        parsed = [(n, a) for n, a in getaddresses([value]) if n or a]
        if not parsed or any("@" not in a for _, a in parsed):
            violations.append(_violation(
                value.strip(), fld, "UNPARSEABLE_RECIPIENT",
                "Could not parse every recipient as an email address."))
            continue
        for name, addr in parsed:
            v = _check_one(lists, name.strip(), addr.strip().lower(), fld)
            if v:
                violations.append(v)
    return violations


# ---- loading, fail-closed, with a short cache ------------------------------

_cache: Optional[tuple[float, ExclusionList]] = None


def _now() -> float:
    return time.monotonic()


def clear_cache() -> None:
    global _cache
    _cache = None


async def _call(request_fn):
    return await asyncio.to_thread(lambda: request_fn().execute())


async def _resolve_list_file(drive) -> dict:
    """Metadata of the list file.

    With OUTREACH_EXCLUSION_FILE_ID set, only that file is used: if it cannot
    be opened the draft is refused rather than trusting a file found by name,
    which anyone could share into the account. Unset, the file is found by
    exact name among files the account owns.
    """
    file_id = os.environ.get("OUTREACH_EXCLUSION_FILE_ID", "").strip()
    if file_id:
        try:
            meta = await _call(lambda: drive.files().get(
                fileId=file_id, fields="id,name,mimeType,trashed",
                supportsAllDrives=True))
        except HttpError as exc:
            raise ExclusionListError(
                f"OUTREACH_EXCLUSION_FILE_ID file {file_id} could not be opened "
                f"({exc}).") from exc
        if meta.get("trashed"):
            raise ExclusionListError(
                f"OUTREACH_EXCLUSION_FILE_ID file {file_id} is in the trash.")
        return meta
    id_problem = "OUTREACH_EXCLUSION_FILE_ID is not set"
    try:
        found = await _call(lambda: drive.files().list(
            q=(f"name = '{EXCLUSION_LIST_NAME}' and 'me' in owners "
               "and trashed = false"),
            fields="files(id)", pageSize=10, corpora="allDrives",
            supportsAllDrives=True, includeItemsFromAllDrives=True))
    except HttpError as exc:
        raise ExclusionListError(
            f"{id_problem}, and the search by name failed: {exc}") from exc
    files = found.get("files", [])
    if len(files) != 1:
        raise ExclusionListError(
            f"{id_problem}, and the search by name '{EXCLUSION_LIST_NAME}' among "
            f"files the account owns found "
            f"{len(files)} files instead of exactly one."
        )
    return await _call(lambda: drive.files().get(
        fileId=files[0]["id"], fields="id,name,mimeType,trashed",
        supportsAllDrives=True))


async def load_exclusion_list(drive) -> ExclusionList:
    """Return the parsed list, from cache if younger than CACHE_TTL_SECONDS.

    Raises ExclusionListError when it cannot be found, read or parsed. A
    failed reload never falls back to an expired cache.
    """
    global _cache
    if _cache is not None and _now() - _cache[0] < CACHE_TTL_SECONDS:
        return _cache[1]
    _cache = None
    meta = await _resolve_list_file(drive)
    try:
        if meta.get("mimeType") == GOOGLE_DOC_MIME:
            raw = await _call(lambda: drive.files().export(
                fileId=meta["id"], mimeType="text/plain"))
        else:
            raw = await _call(lambda: drive.files().get_media(
                fileId=meta["id"], supportsAllDrives=True))
    except HttpError as exc:
        raise ExclusionListError(
            f"Could not read {EXCLUSION_LIST_NAME} ({meta['id']}): {exc}") from exc
    try:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    except UnicodeDecodeError as exc:
        raise ExclusionListError(
            f"{EXCLUSION_LIST_NAME} is not valid UTF-8 text.") from exc
    lists = parse_exclusion_list(text)
    _cache = (_now(), lists)
    return lists


# ---- the gate every draft write goes through -------------------------------

def _one_line(text: str) -> str:
    return " ".join(text.split())


class ExclusionGate:
    """Checks a draft's recipients and logs any override.

    Usage by a draft-writing function: ``err = await gate.check(to, cc, bcc)``
    before writing (return err if set), then
    ``err = await gate.record_override(draft_id)`` once the draft id is known.
    """

    def __init__(self, drive, override_reason: Optional[str]):
        self.drive = drive
        self.reason = _one_line(override_reason or "")
        self._overridden: list[dict[str, Any]] = []
        self.override_summary: Optional[dict[str, Any]] = None

    async def check(self, to, cc, bcc) -> Optional[dict[str, Any]]:
        try:
            lists = await load_exclusion_list(self.drive)
        except ExclusionListError as exc:
            return {
                "error": "EXCLUSION_LIST_UNAVAILABLE",
                "retryable": True,
                "message": (
                    f"Draft refused: the outreach exclusion list could not be "
                    f"checked. {exc}"
                ),
            }
        violations = check_recipients(lists, to=to, cc=cc, bcc=bcc)
        if not violations:
            return None
        unoverridable = any(v["rule"] == "UNPARSEABLE_RECIPIENT" for v in violations)
        if not self.reason or unoverridable:
            listed = "; ".join(
                f"{v['address']} ({v['field']}): {v['rule']}. {v['detail']}"
                for v in violations
            )
            return {
                "error": "OUTREACH_EXCLUDED",
                "retryable": False,
                "violations": violations,
                "message": (
                    f"Draft refused by {EXCLUSION_LIST_NAME}: {listed} Tell the "
                    "owner the address and rule. Only the owner can approve an "
                    "exception; if they have, in this conversation, call again "
                    "with exclusion_override_reason stating their reason. "
                    "Overrides are logged. An unparseable recipient can never "
                    "be overridden; fix the address."
                ),
            }
        if not os.environ.get("OUTREACH_OVERRIDE_LOG_FILE_ID", "").strip():
            return {
                "error": "OVERRIDE_LOG_NOT_CONFIGURED",
                "retryable": False,
                "violations": violations,
                "message": (
                    "An override was requested but OUTREACH_OVERRIDE_LOG_FILE_ID "
                    "is not set, so it cannot be logged. Draft refused."
                ),
            }
        self._overridden = violations
        return None

    async def record_override(self, draft_id: str) -> Optional[dict[str, Any]]:
        if not self._overridden:
            return None
        log_id = os.environ.get("OUTREACH_OVERRIDE_LOG_FILE_ID", "").strip()
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        lines = "".join(
            "\t".join(_one_line(str(x)) for x in (
                stamp, v["address"], v["rule"], draft_id, self.reason)) + "\n"
            for v in self._overridden
        )
        try:
            meta = await _call(lambda: self.drive.files().get(
                fileId=log_id, fields="mimeType,trashed", supportsAllDrives=True))
            mime = meta.get("mimeType", "")
            if meta.get("trashed") or not mime.startswith(TEXT_MIMES):
                raise ValueError(f"log file must be an untrashed text file, got {mime}")
            current = await _call(lambda: self.drive.files().get_media(
                fileId=log_id, supportsAllDrives=True))
            if current and not current.endswith(b"\n"):
                current += b"\n"
            media = MediaIoBaseUpload(io.BytesIO(current + lines.encode("utf-8")),
                                      mimetype=mime, resumable=False)
            await _call(lambda: self.drive.files().update(
                fileId=log_id, media_body=media, fields="id",
                supportsAllDrives=True))
        except (HttpError, ValueError) as exc:
            return {
                "error": "OVERRIDE_LOG_FAILED",
                "retryable": True,
                "message": f"The override could not be logged: {exc}",
            }
        self.override_summary = {
            "draft_id": draft_id,
            "addresses": [v["address"] for v in self._overridden],
            "reason": self.reason,
            "logged_at": stamp,
        }
        return None
