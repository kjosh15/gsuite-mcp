"""update_reply_draft keeps a reply draft threaded when its body changes.

The native connector's update_draft strips In-Reply-To and References and
turns the draft into a standalone message.
"""

import base64
import email
from unittest.mock import MagicMock

import httplib2
import pytest
from googleapiclient.errors import HttpError

from gsuite_mcp.gmail_ops import update_reply_draft


def _draft(headers):
    return {
        "id": "d1",
        "message": {
            "id": "dm1", "threadId": "t1",
            "payload": {"headers": headers},
        },
    }


REPLY_HEADERS = [
    {"name": "To", "value": "alice@x.com"},
    {"name": "Cc", "value": "carol@x.com"},
    {"name": "Subject", "value": "Re: Plan"},
    {"name": "In-Reply-To", "value": "<m2@mail>"},
    {"name": "References", "value": "<m1@mail> <m2@mail>"},
]


def _service(draft=None, get_error=None):
    svc = MagicMock()
    get = svc.users().drafts().get.return_value
    if get_error:
        get.execute.side_effect = get_error
    else:
        get.execute.return_value = draft
    svc.users().drafts().update.return_value.execute.return_value = {
        "id": "d1", "message": {"id": "dm2", "threadId": "t1"},
    }
    return svc


def _updated(svc):
    kwargs = svc.users().drafts().update.call_args.kwargs
    raw = kwargs["body"]["message"]["raw"]
    return kwargs, email.message_from_bytes(base64.urlsafe_b64decode(raw + "=="))


@pytest.mark.asyncio
async def test_update_keeps_reply_headers_and_thread():
    svc = _service(_draft(REPLY_HEADERS))
    result = await update_reply_draft(svc, draft_id="d1", body="New text")
    kwargs, msg = _updated(svc)
    assert kwargs["id"] == "d1"
    assert kwargs["body"]["message"]["threadId"] == "t1"
    assert msg["In-Reply-To"] == "<m2@mail>"
    assert msg["References"] == "<m1@mail> <m2@mail>"
    assert msg["Subject"] == "Re: Plan"
    assert msg["To"] == "alice@x.com"
    assert msg["Cc"] == "carol@x.com"
    assert result["draft_id"] == "d1"
    assert result["thread_id"] == "t1"


@pytest.mark.asyncio
async def test_update_body_is_converted_to_html():
    svc = _service(_draft(REPLY_HEADERS))
    await update_reply_draft(svc, draft_id="d1", body="All best,\nJosh")
    _, msg = _updated(svc)
    assert msg.get_content_type() == "text/html"
    assert msg.get_payload(decode=True).decode() == "<p>All best,<br>Josh</p>"


@pytest.mark.asyncio
async def test_overrides_replace_recipients_and_subject():
    svc = _service(_draft(REPLY_HEADERS))
    await update_reply_draft(svc, draft_id="d1", body="x", to="bob@y.com",
                             cc="", bcc="dan@z.com", subject="Re: Other")
    _, msg = _updated(svc)
    assert msg["To"] == "bob@y.com"
    assert msg["Cc"] is None
    assert msg["Bcc"] == "dan@z.com"
    assert msg["Subject"] == "Re: Other"


@pytest.mark.asyncio
async def test_missing_draft_is_refused():
    err = HttpError(httplib2.Response({"status": 404}), b"not found")
    svc = _service(get_error=err)
    result = await update_reply_draft(svc, draft_id="nope", body="x")
    assert result["error"] == "DRAFT_NOT_FOUND"
    svc.users().drafts().update.assert_not_called()


@pytest.mark.asyncio
async def test_draft_without_in_reply_to_is_refused():
    headers = [h for h in REPLY_HEADERS if h["name"] != "In-Reply-To"]
    svc = _service(_draft(headers))
    result = await update_reply_draft(svc, draft_id="d1", body="x")
    assert result["error"] == "NOT_A_REPLY_DRAFT"
    assert "create_new_draft" in result["message"]
    svc.users().drafts().update.assert_not_called()


@pytest.mark.asyncio
async def test_em_dash_in_update_is_refused():
    svc = _service(_draft(REPLY_HEADERS))
    result = await update_reply_draft(svc, draft_id="d1", body="a—b")
    assert result["error"] == "EM_DASH_IN_BODY"
    svc.users().drafts().update.assert_not_called()
