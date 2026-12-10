"""create_new_draft: drafts that start a new thread, same rules as replies."""

import base64
import email
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gsuite_mcp.gmail_ops import create_new_draft


def _service():
    svc = MagicMock()
    svc.users().drafts().create.return_value.execute.return_value = {
        "id": "d1", "message": {"id": "m1", "threadId": "t-new"},
    }
    return svc


def _sent(svc):
    body = svc.users().drafts().create.call_args.kwargs["body"]
    return body, email.message_from_bytes(
        base64.urlsafe_b64decode(body["message"]["raw"] + "=="))


@pytest.mark.asyncio
async def test_new_draft_has_no_thread_or_reply_headers():
    svc = _service()
    result = await create_new_draft(svc, to="a@x.com", subject="Hello",
                                    body="Hi", cc="b@x.com", bcc="c@x.com")
    body, msg = _sent(svc)
    assert "threadId" not in body["message"]
    assert msg["In-Reply-To"] is None and msg["References"] is None
    assert (msg["To"], msg["Cc"], msg["Bcc"]) == ("a@x.com", "b@x.com", "c@x.com")
    assert msg["Subject"] == "Hello"
    assert result["draft_id"] == "d1"
    assert result["thread_id"] == "t-new"


@pytest.mark.asyncio
async def test_new_draft_is_text_html_with_converted_body():
    svc = _service()
    await create_new_draft(svc, to="a@x.com", subject="S", body="All best,\nJosh")
    _, msg = _sent(svc)
    assert msg.get_content_type() == "text/html"
    assert msg.get_payload(decode=True).decode() == "<p>All best,<br>Josh</p>"


@pytest.mark.asyncio
async def test_em_dash_in_new_draft_is_refused():
    svc = _service()
    result = await create_new_draft(svc, to="a@x.com", subject="A—B", body="x")
    assert result["error"] == "EM_DASH_IN_BODY"
    svc.users().drafts().create.assert_not_called()


@pytest.mark.asyncio
async def test_tool_delegates():
    with patch("gsuite_mcp.auth.get_gmail_service", return_value=MagicMock()), \
         patch("gsuite_mcp.gmail_ops.create_new_draft", new_callable=AsyncMock,
               return_value={"draft_id": "d1"}) as m:
        from gsuite_mcp.server import create_new_draft as tool

        await tool(to="a@x.com", subject="S", body="B")

    assert m.call_args.kwargs["to"] == "a@x.com"
    assert m.call_args.kwargs["subject"] == "S"
