"""Every draft write goes through the outreach exclusion gate."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gsuite_mcp import gmail_ops
from gsuite_mcp.outreach_exclusion import ExclusionGate

REFUSAL = {"error": "OUTREACH_EXCLUDED", "violations": []}


class FakeGate:
    def __init__(self, check_result=None, record_result=None, summary=None):
        self.check_result = check_result
        self.record_result = record_result
        self.override_summary = summary
        self.checked = None
        self.recorded = None
        self.events = []

    async def check(self, to, cc, bcc):
        self.checked = (to, cc, bcc)
        self.events.append("check")
        return self.check_result

    async def record_override(self, draft_id):
        self.recorded = draft_id
        self.events.append("record")
        return self.record_result


def _svc():
    svc = MagicMock()
    svc.users().drafts().create.return_value.execute.return_value = {
        "id": "d1", "message": {"id": "m1", "threadId": "t1"}}
    svc.users().threads().get.return_value.execute.return_value = {"messages": [{
        "id": "p1", "internalDate": "1", "labelIds": [], "snippet": "",
        "payload": {"headers": [{"name": "From", "value": "a@x.com"},
                                {"name": "Message-ID", "value": "<p1@m>"}]}}]}
    svc.users().drafts().get.return_value.execute.return_value = {
        "id": "d1", "message": {"id": "m1", "threadId": "t1", "payload": {
            "headers": [{"name": "To", "value": "a@x.com"},
                        {"name": "Cc", "value": "old-cc@x.com"},
                        {"name": "Subject", "value": "Re: S"},
                        {"name": "In-Reply-To", "value": "<p1@m>"}]}}}
    svc.users().drafts().update.return_value.execute.return_value = {
        "id": "d1", "message": {"id": "m2", "threadId": "t1"}}
    return svc


# ---- create_new_draft ------------------------------------------------------

@pytest.mark.asyncio
async def test_new_draft_refused_by_gate_creates_nothing():
    svc, gate = _svc(), FakeGate(check_result=REFUSAL)
    result = await gmail_ops.create_new_draft(svc, to="a@x.com", subject="S",
                                              body="B", cc="c@x.com", gate=gate)
    assert result == REFUSAL
    assert gate.checked == ("a@x.com", "c@x.com", None)
    svc.users().drafts().create.assert_not_called()


@pytest.mark.asyncio
async def test_new_draft_override_is_recorded_with_draft_id():
    svc = _svc()
    gate = FakeGate(summary={"draft_id": "d1", "reason": "r"})
    result = await gmail_ops.create_new_draft(svc, to="a@x.com", subject="S",
                                              body="B", gate=gate)
    assert gate.recorded == "d1"
    assert result["exclusion_override"] == {"draft_id": "d1", "reason": "r"}


@pytest.mark.asyncio
async def test_new_draft_deleted_when_override_cannot_be_logged():
    svc = _svc()
    gate = FakeGate(record_result={"error": "OVERRIDE_LOG_FAILED", "message": "x"})
    result = await gmail_ops.create_new_draft(svc, to="a@x.com", subject="S",
                                              body="B", gate=gate)
    assert result["error"] == "OVERRIDE_LOG_FAILED"
    assert result["draft_deleted"] is True
    svc.users().drafts().delete.assert_called_once_with(userId="me", id="d1")


# ---- create_reply_draft ----------------------------------------------------

@pytest.mark.asyncio
async def test_reply_draft_refused_by_gate_creates_nothing():
    svc, gate = _svc(), FakeGate(check_result=REFUSAL)
    result = await gmail_ops.create_reply_draft(
        svc, thread_id="t1", to="a@x.com", body="B", bcc="b@x.com", gate=gate)
    assert result == REFUSAL
    assert gate.checked == ("a@x.com", None, "b@x.com")
    svc.users().drafts().create.assert_not_called()


@pytest.mark.asyncio
async def test_reply_draft_records_override():
    svc, gate = _svc(), FakeGate()
    await gmail_ops.create_reply_draft(svc, thread_id="t1", to="a@x.com",
                                       body="B", gate=gate)
    assert gate.recorded == "d1"


@pytest.mark.asyncio
async def test_reply_draft_deleted_when_override_cannot_be_logged():
    svc = _svc()
    gate = FakeGate(record_result={"error": "OVERRIDE_LOG_FAILED", "message": "x"})
    result = await gmail_ops.create_reply_draft(svc, thread_id="t1", to="a@x.com",
                                                body="B", gate=gate)
    assert result["draft_deleted"] is True
    svc.users().drafts().delete.assert_called_once_with(userId="me", id="d1")


# ---- update_reply_draft ----------------------------------------------------

@pytest.mark.asyncio
async def test_update_checks_the_final_merged_recipients():
    svc, gate = _svc(), FakeGate()
    await gmail_ops.update_reply_draft(svc, draft_id="d1", body="B",
                                       bcc="new-bcc@x.com", gate=gate)
    assert gate.checked == ("a@x.com", "old-cc@x.com", "new-bcc@x.com")


@pytest.mark.asyncio
async def test_update_refused_by_gate_changes_nothing():
    svc, gate = _svc(), FakeGate(check_result=REFUSAL)
    result = await gmail_ops.update_reply_draft(svc, draft_id="d1", body="B",
                                                gate=gate)
    assert result == REFUSAL
    svc.users().drafts().update.assert_not_called()


@pytest.mark.asyncio
async def test_update_logs_override_before_writing():
    svc, gate = _svc(), FakeGate(record_result={"error": "OVERRIDE_LOG_FAILED"})
    result = await gmail_ops.update_reply_draft(svc, draft_id="d1", body="B",
                                                gate=gate)
    assert gate.recorded == "d1"
    assert result["error"] == "OVERRIDE_LOG_FAILED"
    svc.users().drafts().update.assert_not_called()


# ---- server tools always pass a real gate ----------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name, kwargs", [
    ("create_new_draft", {"to": "a@x.com", "subject": "S", "body": "B"}),
    ("create_reply_draft", {"thread_id": "t1", "to": "a@x.com", "body": "B"}),
    ("update_reply_draft", {"draft_id": "d1", "body": "B"}),
])
async def test_tools_pass_an_exclusion_gate_with_the_reason(tool_name, kwargs):
    import gsuite_mcp.server as server

    with patch("gsuite_mcp.auth.get_gmail_service", return_value=MagicMock()), \
         patch("gsuite_mcp.auth.get_drive_service", return_value=MagicMock()), \
         patch(f"gsuite_mcp.gmail_ops.{tool_name}", new_callable=AsyncMock,
               return_value={}) as m:
        await getattr(server, tool_name)(**kwargs,
                                         exclusion_override_reason="owner said")

    gate = m.call_args.kwargs["gate"]
    assert isinstance(gate, ExclusionGate)
    assert gate.reason == "owner said"


@pytest.mark.parametrize("tool_name", [
    "create_new_draft", "create_reply_draft", "update_reply_draft"])
def test_tool_descriptions_state_the_exclusion_guarantee(tool_name):
    import gsuite_mcp.server as server

    doc = getattr(server, tool_name).__doc__
    assert "{_EXCLUSION_DOC}" not in doc
    assert "OUTREACH_EXCLUDED" in doc
    assert "exclusion_override_reason" in doc


@pytest.mark.parametrize("tool_name", [
    "create_new_draft", "create_reply_draft", "update_reply_draft"])
def test_tool_descriptions_require_telling_the_owner_and_no_self_override(tool_name):
    import gsuite_mcp.server as server

    doc = " ".join(getattr(server, tool_name).__doc__.split())
    assert "tell the owner" in doc
    assert "never override" in doc.lower()
