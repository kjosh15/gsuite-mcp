"""create_reply_draft anchors to the newest message from or to the recipient.

The newest message in a thread is not always the right parent: side branches
leave the person being written to out. 14 logged failures came from replying
to the wrong message.
"""

import base64
import email
from unittest.mock import MagicMock

import pytest

from gsuite_mcp.gmail_ops import create_reply_draft, resolve_reply_anchor

ME = "me@owner.test"


def _msg(mid, internal_date, frm, to="", cc="", labels=None, msgid=None,
         refs="", subject="Plan", snippet="hello there friend"):
    headers = [
        {"name": "From", "value": frm},
        {"name": "To", "value": to},
        {"name": "Cc", "value": cc},
        {"name": "Date", "value": f"date-{mid}"},
        {"name": "Message-ID", "value": msgid or f"<{mid}@mail>"},
        {"name": "Subject", "value": subject},
    ]
    if refs:
        headers.append({"name": "References", "value": refs})
    return {
        "id": mid,
        "internalDate": str(internal_date),
        "labelIds": labels or [],
        "snippet": snippet,
        "payload": {"headers": headers},
    }


# Alice and the owner talk; then the owner and Bob branch off without Alice.
SIDE_BRANCH = {"messages": [
    _msg("m1", 100, "Alice <alice@x.com>", to=ME),
    _msg("m2", 200, ME, to="Alice <alice@x.com>", refs="<m1@mail>"),
    _msg("m3", 300, "Bob <bob@y.com>", to=ME),
    _msg("m4", 400, ME, to="bob@y.com"),
]}


def _service(thread):
    svc = MagicMock()
    svc.users().threads().get.return_value.execute.return_value = thread
    svc.users().drafts().create.return_value.execute.return_value = {
        "id": "d1", "message": {"id": "dm1", "threadId": "t1"},
    }
    return svc


def _sent(svc):
    raw = svc.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw + "=="))


def test_side_branch_anchor_skips_newest_message_without_recipient():
    anchor = resolve_reply_anchor(SIDE_BRANCH, "alice@x.com")
    assert anchor["id"] == "m2"


def test_recipient_match_is_case_insensitive_and_parses_display_names():
    anchor = resolve_reply_anchor(SIDE_BRANCH, "ALICE@X.COM")
    assert anchor["id"] == "m2"


def test_several_to_addresses_match_any():
    anchor = resolve_reply_anchor(SIDE_BRANCH, "nobody@z.com, Bob <bob@y.com>")
    assert anchor["id"] == "m4"


def test_cc_counts_as_a_match():
    thread = {"messages": [
        _msg("m1", 100, "a@x.com", to=ME, cc="carol@c.com"),
        _msg("m2", 200, "a@x.com", to=ME),
    ]}
    assert resolve_reply_anchor(thread, "carol@c.com")["id"] == "m1"


def test_draft_messages_are_ignored():
    thread = {"messages": [
        _msg("m1", 100, "alice@x.com", to=ME),
        _msg("m2", 200, ME, to="alice@x.com", labels=["DRAFT"]),
    ]}
    assert resolve_reply_anchor(thread, "alice@x.com")["id"] == "m1"


def test_no_matching_message_returns_none():
    assert resolve_reply_anchor(SIDE_BRANCH, "stranger@z.com") is None


@pytest.mark.asyncio
async def test_draft_without_message_id_anchors_to_resolved_message():
    svc = _service(SIDE_BRANCH)
    result = await create_reply_draft(svc, thread_id="t1", to="alice@x.com",
                                      body="Hi")
    assert result["anchored_to"]["message_id"] == "m2"
    assert _sent(svc)["In-Reply-To"] == "<m2@mail>"


@pytest.mark.asyncio
async def test_no_matching_message_refuses_and_lists_participants():
    svc = _service(SIDE_BRANCH)
    result = await create_reply_draft(svc, thread_id="t1", to="stranger@z.com",
                                      body="Hi")
    assert result["error"] == "NO_MESSAGE_WITH_RECIPIENT"
    assert "alice@x.com" in result["participants"]
    assert "bob@y.com" in result["participants"]
    svc.users().drafts().create.assert_not_called()


@pytest.mark.asyncio
async def test_mismatched_message_id_refuses_with_correct_anchor():
    svc = _service(SIDE_BRANCH)
    result = await create_reply_draft(svc, thread_id="t1", to="alice@x.com",
                                      body="Hi", in_reply_to_message_id="m4")
    assert result["error"] == "ANCHOR_MISMATCH"
    assert result["correct_anchor"]["message_id"] == "m2"
    assert result["correct_anchor"]["from"] == ME
    assert result["correct_anchor"]["date"] == "date-m2"
    svc.users().drafts().create.assert_not_called()


@pytest.mark.asyncio
async def test_override_anchor_uses_supplied_message():
    svc = _service(SIDE_BRANCH)
    result = await create_reply_draft(svc, thread_id="t1", to="alice@x.com",
                                      body="Hi", in_reply_to_message_id="m4",
                                      override_anchor=True)
    assert result["anchored_to"]["message_id"] == "m4"
    assert _sent(svc)["In-Reply-To"] == "<m4@mail>"


@pytest.mark.asyncio
async def test_supplied_id_not_in_thread_refuses():
    svc = _service(SIDE_BRANCH)
    result = await create_reply_draft(svc, thread_id="t1", to="alice@x.com",
                                      body="Hi", in_reply_to_message_id="nope",
                                      override_anchor=True)
    assert result["error"] == "MESSAGE_NOT_IN_THREAD"


@pytest.mark.asyncio
async def test_references_chain_is_parent_references_plus_parent_id():
    svc = _service(SIDE_BRANCH)
    await create_reply_draft(svc, thread_id="t1", to="alice@x.com", body="Hi")
    assert _sent(svc)["References"] == "<m1@mail> <m2@mail>"


@pytest.mark.asyncio
async def test_response_carries_anchored_to_with_snippet():
    svc = _service(SIDE_BRANCH)
    result = await create_reply_draft(svc, thread_id="t1", to="alice@x.com",
                                      body="Hi")
    assert result["anchored_to"] == {
        "message_id": "m2", "from": ME, "date": "date-m2",
        "snippet": "hello there friend",
    }
