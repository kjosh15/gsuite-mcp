"""find_transcript: locate meeting transcripts by date and keyword.

Transcripts are named YYYY-MM-DD_HHMM_<name>_<org>.md, live in nested
folders of a shared drive, and are often titled by topic, not by person.
"""

import pytest

from gsuite_mcp.transcripts_ops import find_transcript

FOLDER = "root-folder"
MD = "text/markdown"
GDOC = "application/vnd.google-apps.document"


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


class FakeDrive:
    def __init__(self, subfolders, files):
        self.subfolders = subfolders  # parent id -> [child ids]
        self.files_ = files
        self.calls = []

    def files(self):
        return self

    def list(self, q, fields=None, pageSize=None, pageToken=None,
             supportsAllDrives=None, includeItemsFromAllDrives=None,
             corpora=None):
        self.calls.append({"q": q, "supportsAllDrives": supportsAllDrives,
                           "includeItemsFromAllDrives": includeItemsFromAllDrives})
        if "mimeType = 'application/vnd.google-apps.folder'" in q:
            parent = q.split("'")[1]
            return _Exec({"files": [{"id": c} for c in self.subfolders.get(parent, [])]})
        return _Exec({"files": list(self.files_)})


def _f(name, fid, mime=MD):
    return {"id": fid, "name": name, "mimeType": mime,
            "webViewLink": f"https://link/{fid}"}


FILES = [
    _f("2026-11-03_1400_Ana_Acme.md", "f1"),
    _f("2026-11-05_0930_Budget review.md", "f2", mime=GDOC),
    _f("2026-11-05_0930_Notes by Gemini.md", "f3"),
    _f("2026-10-01_1000_Old_Co.md", "f4"),
    _f("random notes.md", "f5"),
]


@pytest.fixture(autouse=True)
def _folder(monkeypatch):
    monkeypatch.setenv("TRANSCRIPTS_FOLDER_ID", FOLDER)


def _drive():
    return FakeDrive({FOLDER: ["y2026"], "y2026": ["nov"]}, FILES)


@pytest.mark.asyncio
async def test_unconfigured_folder_is_refused(monkeypatch):
    monkeypatch.delenv("TRANSCRIPTS_FOLDER_ID")
    result = await find_transcript(_drive(), keyword="Ana")
    assert result["error"] == "TRANSCRIPTS_NOT_CONFIGURED"


@pytest.mark.asyncio
async def test_needs_a_date_or_keyword():
    result = await find_transcript(_drive())
    assert result["error"] == "MISSING_CRITERIA"


@pytest.mark.asyncio
async def test_walks_subfolders_recursively_across_shared_drives():
    drive = _drive()
    await find_transcript(drive, keyword="Ana")
    search_q = drive.calls[-1]["q"]
    for folder in (FOLDER, "y2026", "nov"):
        assert f"'{folder}' in parents" in search_q
    assert all(c["supportsAllDrives"] and c["includeItemsFromAllDrives"]
               for c in drive.calls)


@pytest.mark.asyncio
async def test_query_searches_content_and_name_and_includes_gdocs():
    drive = _drive()
    await find_transcript(drive, keyword="Ana")
    q = drive.calls[-1]["q"]
    assert "fullText contains 'Ana'" in q
    assert "name contains 'Ana'" in q
    assert GDOC in q and MD in q and "trashed = false" in q


@pytest.mark.asyncio
async def test_keyword_quotes_are_escaped():
    drive = _drive()
    await find_transcript(drive, keyword="O'Brien")
    assert "fullText contains 'O\\'Brien'" in drive.calls[-1]["q"]


@pytest.mark.asyncio
async def test_date_filters_on_filename_and_drops_gemini_notes():
    result = await find_transcript(_drive(), date="2026-11-05")
    assert [r["file_id"] for r in result["results"]] == ["f2"]
    assert result["results"][0] == {
        "name": "2026-11-05_0930_Budget review.md", "file_id": "f2",
        "date": "2026-11-05", "time": "09:30", "mime_type": GDOC,
        "link": "https://link/f2",
    }


@pytest.mark.asyncio
async def test_date_range_is_inclusive_and_newest_first():
    result = await find_transcript(_drive(), date_from="2026-10-01",
                                   date_to="2026-11-03")
    assert [r["file_id"] for r in result["results"]] == ["f1", "f4"]


@pytest.mark.asyncio
async def test_keyword_only_keeps_undated_names():
    result = await find_transcript(_drive(), keyword="notes")
    assert "f5" in [r["file_id"] for r in result["results"]]
    assert "f3" not in [r["file_id"] for r in result["results"]]


@pytest.mark.asyncio
async def test_results_paginate_with_cursor():
    first = await find_transcript(_drive(), date_from="2026-01-01",
                                  date_to="2026-12-31", max_results=1)
    assert first["truncated"] is True
    second = await find_transcript(_drive(), date_from="2026-01-01",
                                   date_to="2026-12-31", max_results=1,
                                   cursor=first["next_cursor"])
    assert second["results"][0]["file_id"] != first["results"][0]["file_id"]


@pytest.mark.asyncio
async def test_bad_date_is_refused():
    result = await find_transcript(_drive(), date="Nov 5")
    assert result["error"] == "INVALID_DATE"


@pytest.mark.asyncio
async def test_no_content_is_returned():
    result = await find_transcript(_drive(), keyword="Ana")
    assert all("content" not in r for r in result["results"])


@pytest.mark.asyncio
async def test_tool_delegates():
    from unittest.mock import AsyncMock, MagicMock, patch

    with patch("gsuite_mcp.auth.get_drive_service", return_value=MagicMock()), \
         patch("gsuite_mcp.transcripts_ops.find_transcript",
               new_callable=AsyncMock, return_value={"results": []}) as m:
        from gsuite_mcp.server import find_transcript as tool

        await tool(keyword="Ana", date_from="2026-11-01")

    assert m.call_args.kwargs["keyword"] == "Ana"
    assert m.call_args.kwargs["date_from"] == "2026-11-01"
