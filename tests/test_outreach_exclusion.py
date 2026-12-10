"""Outreach exclusion list: parsing and recipient checks (pure functions).

The list is a Markdown file owned by the owner. Sections are found by their
"## " headings. A written gate told sessions to check it before drafting;
the server now does the deterministic part on every draft write.
"""

import pytest

from gsuite_mcp.outreach_exclusion import (
    ExclusionListError,
    check_recipients,
    parse_exclusion_list,
)

DOC = """# Exclusion_List_Outreach

**Purpose:** governs outbound drafting.

## Domain rules
- `bigco.com`: ALLOWLIST mode. Block all by default.
- `rivalai.com`: ALLOWLIST mode. Same.

## Enforcement
1. Exact email match against block lists.

## BigCo orbit (block all; allowlist mode)
- amy@bigco.com: Amy One
- bo@bigco.com: Bo Two (moved to allowlist)
- cal@bigco.com: Cal Three (corresponded via owner@other.test)

Role / automated accounts:
- support@bigco.com

## RivalAI orbit (block all; allowlist mode)
- dee@rivalai.com: Dee Four

## Allowlist (contacts approved for OUTBOUND drafting despite domain)
(empty by default)

- bo@bigco.com: Bo Two. Added on the owner's instruction, moved here from the
  block list above where amy@bigco.com still is.
- eve@rivalai.com: Eve Five.
- Name Only (address not yet resolved). HOLD.

## Exclusion_Pending_Classification
(The maintenance scan writes new correspondents here.)
- fay@bigco.com
- New person gus@elsewhere.test, seen 2026-12-01

## Severed relationships (block all, ANY domain)
MATCH ON NAME AS WELL AS EMAIL.

- Hal Severed (SomeOrg): relationship over. Inbound only.
- ivy@personal.test: Ivy Gone

## Provenance / scope notes
- Source: sent folder.
"""


@pytest.fixture
def lists():
    return parse_exclusion_list(DOC)


def _rules(violations):
    return {v["address"]: v["rule"] for v in violations}


def test_ordinary_address_passes(lists):
    assert check_recipients(lists, to="friend@example.com") == []


def test_orbit_block_list_address_is_refused(lists):
    [v] = check_recipients(lists, to="Amy <amy@bigco.com>")
    assert v["address"] == "amy@bigco.com"
    assert v["rule"] == "BLOCK_LIST"
    assert "BigCo orbit" in v["detail"]


def test_role_account_is_refused(lists):
    assert _rules(check_recipients(lists, to="support@bigco.com")) == {
        "support@bigco.com": "BLOCK_LIST"}


def test_email_in_list_item_prose_is_not_treated_as_listed(lists):
    assert check_recipients(lists, to="owner@other.test") == []


def test_allowlist_overrides_orbit_block_list(lists):
    assert check_recipients(lists, to="bo@bigco.com") == []


def test_domain_rule_blocks_unlisted_address(lists):
    [v] = check_recipients(lists, to="new@bigco.com")
    assert v["rule"] == "DOMAIN_ALLOWLIST_ONLY"
    assert "bigco.com" in v["detail"]


def test_allowlisted_address_on_domain_passes(lists):
    assert check_recipients(lists, to="eve@rivalai.com") == []


def test_built_in_domains_always_blocked_even_if_rules_section_lacks_them(lists):
    assert _rules(check_recipients(lists, to="x@anthropic.com, y@openai.com")) == {
        "x@anthropic.com": "DOMAIN_ALLOWLIST_ONLY",
        "y@openai.com": "DOMAIN_ALLOWLIST_ONLY",
    }


def test_subdomain_counts_as_the_domain(lists):
    assert _rules(check_recipients(lists, to="z@mail.bigco.com")) == {
        "z@mail.bigco.com": "DOMAIN_ALLOWLIST_ONLY"}


def test_pending_classification_is_refused_even_off_domain(lists):
    assert _rules(check_recipients(lists, to="gus@elsewhere.test")) == {
        "gus@elsewhere.test": "PENDING_CLASSIFICATION"}


def test_pending_beats_allowlist():
    doc = DOC.replace("- fay@bigco.com", "- eve@rivalai.com")
    lists = parse_exclusion_list(doc)
    assert _rules(check_recipients(lists, to="eve@rivalai.com")) == {
        "eve@rivalai.com": "PENDING_CLASSIFICATION"}


def test_severed_address_is_refused(lists):
    assert _rules(check_recipients(lists, to="ivy@personal.test")) == {
        "ivy@personal.test": "BLOCK_LIST"}


def test_severed_name_matches_display_name_on_any_address(lists):
    [v] = check_recipients(lists, to="HAL SEVERED <hal@new-job.test>")
    assert v["rule"] == "SEVERED_NAME"
    assert v["address"] == "hal@new-job.test"


def test_severed_beats_allowlist():
    doc = DOC.replace("- eve@rivalai.com: Eve Five.",
                      "- eve@rivalai.com: Eve Five.\n- ivy@personal.test: Ivy")
    lists = parse_exclusion_list(doc)
    assert _rules(check_recipients(lists, to="ivy@personal.test")) == {
        "ivy@personal.test": "BLOCK_LIST"}


def test_cc_and_bcc_are_checked_and_field_reported(lists):
    violations = check_recipients(lists, to="friend@example.com",
                                  cc="amy@bigco.com", bcc="dee@rivalai.com")
    assert {(v["address"], v["field"]) for v in violations} == {
        ("amy@bigco.com", "cc"), ("dee@rivalai.com", "bcc")}


def test_matching_is_case_insensitive(lists):
    assert _rules(check_recipients(lists, to="AMY@BigCo.com")) == {
        "amy@bigco.com": "BLOCK_LIST"}


def test_unparseable_recipient_is_refused(lists):
    [v] = check_recipients(lists, to="not an address")
    assert v["rule"] == "UNPARSEABLE_RECIPIENT"


@pytest.mark.parametrize("heading", [
    "## Allowlist (contacts approved for OUTBOUND drafting despite domain)",
    "## Exclusion_Pending_Classification",
])
def test_missing_required_section_fails_closed(heading):
    with pytest.raises(ExclusionListError, match="section"):
        parse_exclusion_list(DOC.replace(heading, "## Renamed"))


def test_no_block_sections_fails_closed():
    doc = DOC.replace("(block all; allowlist mode)", "").replace(
        "(block all, ANY domain)", "")
    with pytest.raises(ExclusionListError, match="block"):
        parse_exclusion_list(doc)


def test_empty_document_fails_closed():
    with pytest.raises(ExclusionListError):
        parse_exclusion_list("")


# ---- address variants reach the same mailbox ------------------------------

VARIANT_DOC = """## Allowlist
- ok@bigco.com: Ok
## Exclusion_Pending_Classification
- new@elsewhere.test
## Severed (block all)
- j.doe@gmail.com: J Doe
- ivy@personal.test: Ivy
"""


@pytest.mark.parametrize("address", [
    "ivy+news@personal.test",
    "jdoe@gmail.com",
    "J.D.O.E+x@gmail.com",
    "jdoe@googlemail.com",
])
def test_variants_of_a_blocked_address_are_refused(address):
    v = check_recipients(parse_exclusion_list(VARIANT_DOC), to=address)
    assert [x["rule"] for x in v] == ["BLOCK_LIST"]
    assert v[0]["address"] == address.lower()


def test_plus_variant_of_pending_address_is_refused():
    v = check_recipients(parse_exclusion_list(VARIANT_DOC), to="new+1@elsewhere.test")
    assert [x["rule"] for x in v] == ["PENDING_CLASSIFICATION"]


def test_allowlist_matches_only_the_exact_listed_address(lists):
    assert check_recipients(lists, to="Bo@BigCo.com") == []
    assert _rules(check_recipients(lists, to="bo+x@bigco.com")) == {
        "bo+x@bigco.com": "BLOCK_LIST"}


def test_dots_are_significant_outside_gmail(lists):
    assert _rules(check_recipients(lists, to="i.vy@personal.test")) == {}
