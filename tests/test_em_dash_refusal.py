"""Drafts containing an em-dash (U+2014) are refused, never rewritten.

The replacement punctuation is a writing decision for the caller.
"""

from unittest.mock import MagicMock

import pytest

from gsuite_mcp.gmail_ops import create_reply_draft, find_em_dashes

DASH = "—"


def test_clean_text_has_no_findings():
    assert find_em_dashes("Hi there, all good.") == []


def test_finding_reports_line_column_and_excerpt():
    text = f"Hello\nThis is it{DASH}really it."
    [hit] = find_em_dashes(text)
    assert hit["line"] == 2
    assert hit["column"] == 11
    assert DASH in hit["excerpt"]


def test_every_occurrence_is_reported():
    assert len(find_em_dashes(f"a{DASH}b{DASH}c\nd{DASH}")) == 3


def _service():
    svc = MagicMock()
    svc.users().threads().get.return_value.execute.return_value = {"messages": [{
        "id": "m1", "internalDate": "1", "labelIds": [], "snippet": "",
        "payload": {"headers": [{"name": "From", "value": "a@x.com"}]},
    }]}
    return svc


@pytest.mark.asyncio
async def test_reply_draft_body_with_em_dash_is_refused():
    svc = _service()
    result = await create_reply_draft(svc, thread_id="t1", to="a@x.com",
                                      body=f"Yes{DASH}let's go")
    assert result["error"] == "EM_DASH_IN_BODY"
    assert result["occurrences"][0]["field"] == "body"
    svc.users().drafts().create.assert_not_called()


@pytest.mark.asyncio
async def test_reply_draft_subject_with_em_dash_is_refused():
    svc = _service()
    result = await create_reply_draft(svc, thread_id="t1", to="a@x.com",
                                      body="Fine", subject=f"Plan{DASH}v2")
    assert result["error"] == "EM_DASH_IN_BODY"
    assert result["occurrences"][0]["field"] == "subject"
    svc.users().drafts().create.assert_not_called()


@pytest.mark.asyncio
async def test_html_entity_em_dash_is_refused_too():
    svc = _service()
    result = await create_reply_draft(svc, thread_id="t1", to="a@x.com",
                                      body="<p>Yes&mdash;go</p>")
    assert result["error"] == "EM_DASH_IN_BODY"
