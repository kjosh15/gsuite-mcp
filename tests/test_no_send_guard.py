"""The server must never send mail or send calendar invitations.

The gmail.compose scope technically allows messages.send and drafts.send, and
Google offers no drafts-only scope, so this rule can only live in code. These
tests fail if anything under src/gsuite_mcp calls a send method.
"""

import ast
import pathlib
import re

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "gsuite_mcp"

_FORBIDDEN_STRINGS = (".send(", "drafts().send", "sendUpdates=\"all\"",
                      "sendUpdates='all'", "sendUpdates=\"externalOnly\"",
                      "sendUpdates='externalOnly'")


def find_send_calls(source: str) -> list[str]:
    """Return a description of every send call or send string in source."""
    hits = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "send"
        ):
            hits.append(f"line {node.lineno}: call to .send()")
    for needle in _FORBIDDEN_STRINGS:
        for m in re.finditer(re.escape(needle), source):
            line = source.count("\n", 0, m.start()) + 1
            hits.append(f"line {line}: string {needle!r}")
    return hits


def test_scanner_catches_messages_send():
    sample = "svc.users().messages().send(userId='me', body={}).execute()\n"
    assert find_send_calls(sample)


def test_scanner_catches_drafts_send():
    sample = "svc.users().drafts().send(userId='me', body={}).execute()\n"
    assert find_send_calls(sample)


def test_scanner_catches_calendar_invites():
    sample = "svc.events().insert(calendarId='primary', sendUpdates='all')\n"
    assert find_send_calls(sample)


def test_scanner_ignores_clean_code():
    sample = "svc.users().drafts().create(userId='me', body={}).execute()\n"
    assert find_send_calls(sample) == []


def test_no_module_calls_a_send_method():
    offenders = {}
    for path in sorted(SRC.rglob("*.py")):
        hits = find_send_calls(path.read_text(encoding="utf-8"))
        if hits:
            offenders[str(path.relative_to(SRC))] = hits
    assert offenders == {}, f"send paths found: {offenders}"
