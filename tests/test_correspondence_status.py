"""correspondence_status: where things stand with a person, never silently cut.

Sessions kept claiming "she never replied" or "no draft exists" from native
Gmail search, which shows only the first messages of a thread.
"""

import pytest

from gsuite_mcp.gmail_ops import correspondence_status

ME = "me@owner.test"


class _Exec:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return self.value


def _m(mid, tid, date, frm, to, labels=(), subject="Hi"):
    return {
        "id": mid, "threadId": tid, "internalDate": str(date),
        "labelIds": list(labels),
        "payload": {"headers": [
            {"name": "From", "value": frm}, {"name": "To", "value": to},
            {"name": "Date", "value": f"d{date}"},
            {"name": "Subject", "value": subject},
        ]},
    }


class FakeGmail:
    """Routes messages.list by query, threads.get by id, drafts by page."""

    def __init__(self, lists=None, threads=None, draft_pages=None, drafts=None):
        self.lists = lists or {}
        self.threads_ = threads or {}
        self.draft_pages = draft_pages or {}
        self.drafts_ = drafts or {}
        self.queries = []

    def users(self):
        return self

    def messages(self):
        return self

    def threads(self):
        return _Threads(self)

    def drafts(self):
        return _Drafts(self)

    def list(self, userId, q, maxResults=None, includeSpamTrash=False):
        self.queries.append(q)
        for needle, ids in self.lists.items():
            if needle in q:
                return _Exec({"messages": [{"id": i, "threadId": t} for i, t in ids]})
        return _Exec({"resultSizeEstimate": 0})


class _Threads:
    def __init__(self, fake):
        self.fake = fake

    def get(self, userId, id, format, metadataHeaders=None):
        return _Exec(self.fake.threads_[id])


class _Drafts:
    def __init__(self, fake):
        self.fake = fake

    def list(self, userId, q, maxResults=None, pageToken=None):
        self.fake.queries.append(q)
        return _Exec(self.fake.draft_pages.get(pageToken, {}))

    def get(self, userId, id, format, metadataHeaders=None):
        return _Exec(self.fake.drafts_[id])


def _draft(did, tid, subject):
    return {"id": did, "message": {"id": f"m-{did}", "threadId": tid,
                                   "internalDate": "5", "payload": {"headers": [
                                       {"name": "Subject", "value": subject},
                                       {"name": "Date", "value": "d5"}]}}}


@pytest.mark.asyncio
async def test_no_messages_is_a_complete_positive_none_found():
    result = await correspondence_status(FakeGmail(), ["nobody@x.com"])
    [entry] = result["addresses"]
    assert entry["address"] == "nobody@x.com"
    assert entry["newest_from_them"] is None
    assert entry["newest_from_me"] is None
    assert entry["drafts"] == []
    assert result["complete"] is True
    assert result["truncated"] is False
    assert result["next_cursor"] is None


@pytest.mark.asyncio
async def test_scheduled_sends_and_exclusions_always_reported():
    result = await correspondence_status(FakeGmail(), ["nobody@x.com"])
    assert result["scheduled_sends"]["status"] == "unknown"
    assert result["scheduled_sends"]["reason"]
    assert "Spam" in result["excluded"] and "Trash" in result["excluded"]


@pytest.mark.asyncio
async def test_newest_from_them_is_checked_against_its_thread():
    # The search hit is m1, but its thread has a newer message from them, m3.
    thread = {"messages": [
        _m("m1", "t1", 100, "Alice <alice@x.com>", ME),
        _m("m2", "t1", 200, ME, "alice@x.com", labels=["SENT"]),
        _m("m3", "t1", 300, "alice@x.com", ME, subject="Re: Hi"),
    ]}
    fake = FakeGmail(lists={"from:alice@x.com": [("m1", "t1")],
                            "in:sent": [("m2", "t1")]},
                     threads={"t1": thread})
    result = await correspondence_status(fake, ["alice@x.com"])
    [entry] = result["addresses"]
    assert entry["newest_from_them"] == {
        "message_id": "m3", "thread_id": "t1", "date": "d300", "subject": "Re: Hi",
    }
    assert entry["newest_from_me"]["message_id"] == "m2"


@pytest.mark.asyncio
async def test_sent_query_covers_to_cc_and_bcc():
    fake = FakeGmail()
    await correspondence_status(fake, ["alice@x.com"])
    sent_q = next(q for q in fake.queries if "in:sent" in q)
    for field in ("to:alice@x.com", "cc:alice@x.com", "bcc:alice@x.com"):
        assert field in sent_q


@pytest.mark.asyncio
async def test_drafts_are_listed_with_subject_and_thread():
    fake = FakeGmail(draft_pages={None: {"drafts": [{"id": "d1"}]}},
                     drafts={"d1": _draft("d1", "t9", "Re: Plan")})
    result = await correspondence_status(fake, ["alice@x.com"])
    assert result["addresses"][0]["drafts"] == [{
        "draft_id": "d1", "message_id": "m-d1", "thread_id": "t9",
        "date": "d5", "subject": "Re: Plan",
    }]


@pytest.mark.asyncio
async def test_more_drafts_than_one_page_truncates_with_cursor():
    fake = FakeGmail(
        draft_pages={
            None: {"drafts": [{"id": "d1"}], "nextPageToken": "p2"},
            "p2": {"drafts": [{"id": "d2"}]},
        },
        drafts={"d1": _draft("d1", "t1", "A"), "d2": _draft("d2", "t2", "B")},
    )
    first = await correspondence_status(fake, ["alice@x.com"])
    assert first["complete"] is False
    assert first["truncated"] is True
    assert first["addresses"][0]["drafts_truncated"] is True
    assert first["next_cursor"]

    second = await correspondence_status(fake, ["alice@x.com"],
                                         cursor=first["next_cursor"])
    assert [d["draft_id"] for d in second["addresses"][0]["drafts"]] == ["d2"]
    assert second["complete"] is True
    assert second["next_cursor"] is None


@pytest.mark.asyncio
async def test_several_addresses_each_get_an_entry():
    result = await correspondence_status(FakeGmail(), ["a@x.com", "b@y.com"])
    assert [e["address"] for e in result["addresses"]] == ["a@x.com", "b@y.com"]


@pytest.mark.asyncio
async def test_invalid_address_is_refused():
    result = await correspondence_status(FakeGmail(), ["not an address"])
    assert result["error"] == "INVALID_ADDRESS"


@pytest.mark.asyncio
async def test_malformed_cursor_is_refused():
    result = await correspondence_status(FakeGmail(), ["a@x.com"], cursor="junk")
    assert result["error"] == "INVALID_CURSOR"
