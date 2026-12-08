"""Loading the exclusion list (fail-closed, short cache) and the override gate."""

import re

import httplib2
import pytest
from googleapiclient.errors import HttpError

from gsuite_mcp import outreach_exclusion as ox
from tests.test_outreach_exclusion import DOC

LIST_ID = "list-file"
LOG_ID = "log-file"


class _Exec:
    def __init__(self, value=None, error=None):
        self.value, self.error = value, error

    def execute(self):
        if self.error:
            raise self.error
        return self.value


def _http(status):
    return HttpError(httplib2.Response({"status": status}), b"err")


class FakeDrive:
    """Files by id with content; name search; records uploads."""

    def __init__(self, files=None, by_name=None):
        self.files_ = files or {}
        self.by_name = by_name if by_name is not None else []
        self.downloads = 0
        self.uploads = {}
        self.queries = []

    def files(self):
        return self

    def get(self, fileId, fields=None, supportsAllDrives=None):
        f = self.files_.get(fileId)
        if f is None:
            return _Exec(error=_http(404))
        return _Exec({"id": fileId, "name": f.get("name", "x"),
                      "mimeType": f["mime"], "trashed": f.get("trashed", False),
                      "size": str(len(f.get("content", b"")))})

    def get_media(self, fileId, supportsAllDrives=None):
        f = self.files_[fileId]
        if f.get("media_error"):
            return _Exec(error=f["media_error"])
        self.downloads += 1
        return _Exec(f["content"])

    def export(self, fileId, mimeType):
        self.downloads += 1
        return _Exec(self.files_[fileId]["content"])

    def list(self, q, fields=None, pageSize=None, supportsAllDrives=None,
             includeItemsFromAllDrives=None, corpora=None):
        self.queries.append(q)
        return _Exec({"files": [{"id": i} for i in self.by_name]})

    def update(self, fileId, media_body=None, fields=None, supportsAllDrives=None):
        if self.files_[fileId].get("upload_error"):
            return _Exec(error=self.files_[fileId]["upload_error"])
        data = media_body.getbytes(0, media_body.size())
        self.uploads[fileId] = data
        self.files_[fileId]["content"] = data
        return _Exec({"id": fileId, "name": "log", "modifiedTime": "t"})


def _drive(**extra):
    files = {LIST_ID: {"mime": "text/markdown", "content": DOC.encode()},
             LOG_ID: {"mime": "text/markdown", "content": b"# log\n"}}
    files.update(extra)
    return FakeDrive(files)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OUTREACH_EXCLUSION_FILE_ID", LIST_ID)
    monkeypatch.setenv("OUTREACH_OVERRIDE_LOG_FILE_ID", LOG_ID)
    ox.clear_cache()
    yield
    ox.clear_cache()


# ---- loading ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_loads_by_file_id():
    lists = await ox.load_exclusion_list(_drive())
    assert "amy@bigco.com" in lists.orbit_blocks


@pytest.mark.asyncio
async def test_set_id_that_fails_does_not_fall_back_to_name(monkeypatch):
    monkeypatch.setenv("OUTREACH_EXCLUSION_FILE_ID", "gone")
    drive = _drive()
    drive.by_name = [LIST_ID]
    with pytest.raises(ox.ExclusionListError, match="gone"):
        await ox.load_exclusion_list(drive)
    assert drive.queries == []


@pytest.mark.asyncio
async def test_name_search_only_considers_files_the_account_owns(monkeypatch):
    monkeypatch.delenv("OUTREACH_EXCLUSION_FILE_ID")
    drive = _drive()
    drive.by_name = [LIST_ID]
    await ox.load_exclusion_list(drive)
    assert "'me' in owners" in drive.queries[0]


@pytest.mark.asyncio
async def test_resolves_by_name_when_id_unset(monkeypatch):
    monkeypatch.delenv("OUTREACH_EXCLUSION_FILE_ID")
    drive = _drive()
    drive.by_name = [LIST_ID]
    assert await ox.load_exclusion_list(drive)


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [[], ["a", "b"]])
async def test_name_fallback_needs_exactly_one_match(monkeypatch, matches):
    monkeypatch.delenv("OUTREACH_EXCLUSION_FILE_ID")
    drive = _drive()
    drive.by_name = matches
    with pytest.raises(ox.ExclusionListError, match="name"):
        await ox.load_exclusion_list(drive)


@pytest.mark.asyncio
async def test_trashed_list_is_not_used(monkeypatch):
    drive = _drive(**{LIST_ID: {"mime": "text/markdown", "content": DOC.encode(),
                                "trashed": True}})
    with pytest.raises(ox.ExclusionListError):
        await ox.load_exclusion_list(drive)


@pytest.mark.asyncio
async def test_download_failure_fails_closed():
    drive = _drive(**{LIST_ID: {"mime": "text/markdown", "media_error": _http(500)}})
    with pytest.raises(ox.ExclusionListError, match="read"):
        await ox.load_exclusion_list(drive)


@pytest.mark.asyncio
async def test_non_utf8_content_fails_closed():
    drive = _drive(**{LIST_ID: {"mime": "text/markdown", "content": b"\xff\xfe\x00"}})
    with pytest.raises(ox.ExclusionListError):
        await ox.load_exclusion_list(drive)


@pytest.mark.asyncio
async def test_google_doc_list_is_exported_as_text():
    drive = _drive(**{LIST_ID: {"mime": "application/vnd.google-apps.document",
                                "content": DOC.encode()}})
    assert "amy@bigco.com" in (await ox.load_exclusion_list(drive)).orbit_blocks


@pytest.mark.asyncio
async def test_cache_serves_within_ttl_then_reloads(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ox, "_now", lambda: clock[0])
    drive = _drive()
    await ox.load_exclusion_list(drive)
    clock[0] += ox.CACHE_TTL_SECONDS - 1
    await ox.load_exclusion_list(drive)
    assert drive.downloads == 1
    clock[0] += 2
    await ox.load_exclusion_list(drive)
    assert drive.downloads == 2


def test_cache_ttl_is_a_few_minutes_at_most():
    assert 0 < ox.CACHE_TTL_SECONDS <= 300


@pytest.mark.asyncio
async def test_failed_reload_is_not_served_from_stale_cache(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ox, "_now", lambda: clock[0])
    drive = _drive()
    await ox.load_exclusion_list(drive)
    clock[0] += ox.CACHE_TTL_SECONDS + 1
    drive.files_[LIST_ID]["media_error"] = _http(500)
    with pytest.raises(ox.ExclusionListError):
        await ox.load_exclusion_list(drive)


# ---- gate ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_gate_passes_clean_recipients():
    gate = ox.ExclusionGate(_drive(), override_reason=None)
    assert await gate.check("friend@example.com", None, None) is None
    assert await gate.record_override("d1") is None
    assert gate.override_summary is None


@pytest.mark.asyncio
async def test_gate_refuses_blocked_address_naming_address_and_rule():
    gate = ox.ExclusionGate(_drive(), override_reason=None)
    err = await gate.check("friend@example.com", "amy@bigco.com", None)
    assert err["error"] == "OUTREACH_EXCLUDED"
    assert err["violations"][0]["address"] == "amy@bigco.com"
    assert err["violations"][0]["rule"] == "BLOCK_LIST"
    assert "amy@bigco.com" in err["message"]
    assert "exclusion_override_reason" in err["message"]


@pytest.mark.asyncio
async def test_gate_fails_closed_when_list_unreadable():
    drive = _drive(**{LIST_ID: {"mime": "text/markdown", "media_error": _http(403)}})
    gate = ox.ExclusionGate(drive, override_reason="I know")
    err = await gate.check("friend@example.com", None, None)
    assert err["error"] == "EXCLUSION_LIST_UNAVAILABLE"
    assert err["message"]


@pytest.mark.asyncio
async def test_gate_fails_closed_when_list_unparseable():
    drive = _drive(**{LIST_ID: {"mime": "text/markdown", "content": b"# empty\n"}})
    err = await ox.ExclusionGate(drive, None).check("a@b.com", None, None)
    assert err["error"] == "EXCLUSION_LIST_UNAVAILABLE"
    assert "section" in err["message"]


@pytest.mark.asyncio
async def test_blank_reason_is_not_an_override():
    gate = ox.ExclusionGate(_drive(), override_reason="   ")
    err = await gate.check("amy@bigco.com", None, None)
    assert err["error"] == "OUTREACH_EXCLUDED"


@pytest.mark.asyncio
async def test_override_without_log_configured_is_refused(monkeypatch):
    monkeypatch.delenv("OUTREACH_OVERRIDE_LOG_FILE_ID")
    gate = ox.ExclusionGate(_drive(), override_reason="Owner asked in person")
    err = await gate.check("amy@bigco.com", None, None)
    assert err["error"] == "OVERRIDE_LOG_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_override_allows_and_logs_one_line_per_address():
    drive = _drive()
    gate = ox.ExclusionGate(drive, override_reason="Owner asked\tin person\n")
    assert await gate.check("amy@bigco.com", "dee@rivalai.com", None) is None
    assert await gate.record_override("draft-9") is None
    lines = drive.uploads[LOG_ID].decode().splitlines()
    assert lines[0] == "# log"
    assert len(lines) == 3
    pattern = (r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00\t"
               r"amy@bigco\.com\tBLOCK_LIST\tdraft-9\tOwner asked in person$")
    assert re.match(pattern, lines[1])
    assert "dee@rivalai.com" in lines[2]
    assert gate.override_summary["draft_id"] == "draft-9"
    assert gate.override_summary["addresses"] == ["amy@bigco.com", "dee@rivalai.com"]


@pytest.mark.asyncio
async def test_log_write_failure_is_reported():
    drive = _drive(**{LOG_ID: {"mime": "text/markdown", "content": b"",
                               "upload_error": _http(500)}})
    gate = ox.ExclusionGate(drive, override_reason="ok")
    assert await gate.check("amy@bigco.com", None, None) is None
    err = await gate.record_override("d1")
    assert err["error"] == "OVERRIDE_LOG_FAILED"


@pytest.mark.asyncio
async def test_log_must_be_a_text_file():
    drive = _drive(**{LOG_ID: {"mime": "application/vnd.google-apps.spreadsheet",
                               "content": b""}})
    gate = ox.ExclusionGate(drive, override_reason="ok")
    assert await gate.check("amy@bigco.com", None, None) is None
    err = await gate.record_override("d1")
    assert err["error"] == "OVERRIDE_LOG_FAILED"


@pytest.mark.asyncio
async def test_unparseable_recipient_cannot_be_overridden():
    gate = ox.ExclusionGate(_drive(), override_reason="owner said")
    err = await gate.check("amy@bigco.com\tfake\nline", None, None)
    assert err["error"] == "OUTREACH_EXCLUDED"
    assert "UNPARSEABLE_RECIPIENT" in err["message"]


@pytest.mark.asyncio
async def test_logged_fields_cannot_add_lines_or_columns():
    drive = _drive()
    gate = ox.ExclusionGate(drive, override_reason="ok")
    assert await gate.check("amy@bigco.com", None, None) is None
    assert await gate.record_override("d1\n2026-01-01\tfake\tline") is None
    lines = drive.uploads[LOG_ID].decode().splitlines()
    assert len(lines) == 2
    assert lines[1].count("\t") == 4
