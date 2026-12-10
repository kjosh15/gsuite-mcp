"""Find meeting transcripts in the configured Drive folder tree.

Transcripts are named YYYY-MM-DD_HHMM_<name>_<org>.md. Dates come from the
filename prefix, never modifiedTime, because files are often edited later.
Returns metadata only; callers read content with download_file,
read_document or text_read_range.
"""

import asyncio
import os
import re
from typing import Any, Optional

from gsuite_mcp import pagination

FOLDER_MIME = "application/vnd.google-apps.folder"
TRANSCRIPT_MIMES = ("text/markdown", "text/plain", "application/vnd.google-apps.document")
_NAME_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})_")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXCLUDE_NAME = "Notes by Gemini"
_SHARED = {"supportsAllDrives": True, "includeItemsFromAllDrives": True}


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": code, "retryable": False, "message": message}


async def _list_all(drive, q: str, fields: str) -> list[dict]:
    out: list[dict] = []
    token: Optional[str] = None
    while True:
        page = await asyncio.to_thread(
            lambda: drive.files()
            .list(q=q, fields=f"nextPageToken, files({fields})", pageSize=1000,
                  pageToken=token, corpora="allDrives", **_SHARED)
            .execute()
        )
        out.extend(page.get("files", []))
        token = page.get("nextPageToken")
        if not token:
            return out


async def _folder_tree(drive, root: str) -> list[str]:
    """Root plus every folder beneath it."""
    seen, queue = [root], [root]
    while queue:
        parent = queue.pop(0)
        children = await _list_all(
            drive,
            f"'{_escape(parent)}' in parents and mimeType = '{FOLDER_MIME}' "
            "and trashed = false",
            "id",
        )
        for child in children:
            if child["id"] not in seen:
                seen.append(child["id"])
                queue.append(child["id"])
    return seen


async def find_transcript(
    drive,
    date: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    keyword: Optional[str] = None,
    max_results: int = 20,
    cursor: Optional[str] = None,
) -> dict[str, Any]:
    """Find transcripts by filename date (or range) and/or keyword."""
    root = os.environ.get("TRANSCRIPTS_FOLDER_ID", "").strip()
    if not root:
        return _error("TRANSCRIPTS_NOT_CONFIGURED",
                      "TRANSCRIPTS_FOLDER_ID is not set on the server.")
    if date:
        date_from = date_to = date
    for value in (date_from, date_to):
        if value is not None and not _DATE_RE.match(value):
            return _error("INVALID_DATE", f"Dates must be YYYY-MM-DD, got {value!r}.")
    keyword = (keyword or "").strip()
    if not (keyword or date_from or date_to):
        return _error("MISSING_CRITERIA", "Pass date, date_from/date_to, or keyword.")

    offset = 0
    if cursor is not None:
        try:
            payload = pagination.decode_cursor(cursor)
            if payload.get("kind") != "transcripts":
                raise ValueError("wrong cursor kind")
            offset = int(payload["offset"])
        except (ValueError, KeyError, TypeError):
            return _error("INVALID_CURSOR", "Cursor is malformed or unrecognized.")

    folders = await _folder_tree(drive, root)
    parents = " or ".join(f"'{_escape(f)}' in parents" for f in folders)
    mimes = " or ".join(f"mimeType = '{m}'" for m in TRANSCRIPT_MIMES)
    q = f"({parents}) and ({mimes}) and trashed = false"
    if keyword:
        kw = _escape(keyword)
        q += f" and (fullText contains '{kw}' or name contains '{kw}')"
    files = await _list_all(drive, q, "id, name, mimeType, webViewLink")

    results = []
    for f in files:
        name = f.get("name", "")
        if _EXCLUDE_NAME.lower() in name.lower():
            continue
        m = _NAME_RE.match(name)
        file_date = m.group(1) if m else None
        if date_from or date_to:
            if file_date is None:
                continue
            if date_from and file_date < date_from:
                continue
            if date_to and file_date > date_to:
                continue
        results.append({
            "name": name,
            "file_id": f["id"],
            "date": file_date,
            "time": f"{m.group(2)}:{m.group(3)}" if m else None,
            "mime_type": f.get("mimeType", ""),
            "link": f.get("webViewLink", ""),
        })
    results.sort(key=lambda r: (r["date"] or "", r["time"] or ""), reverse=True)

    limit = max(1, max_results)
    page = results[offset:offset + limit]
    end = offset + len(page)
    truncated = end < len(results)
    return {
        "results": page,
        "total": len(results),
        "truncated": truncated,
        "next_cursor": (
            pagination.encode_cursor({"kind": "transcripts", "offset": end})
            if truncated else None
        ),
    }
