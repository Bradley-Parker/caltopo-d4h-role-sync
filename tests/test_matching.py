"""
Tests for the CalTopo -> D4H matching pipeline (``audit_members``).

How to read these tests
-----------------------
Every CalTopo member is run through tiers, in order. The first tier that
produces an answer wins:

  1. Stored link        -> ``matched_link`` / ``broken_link``
  2a. Full email        -> ``matched_email``        (needs "user@domain")
  2b. Username + name   -> ``matched_email_local``  (BOTH must agree)
  3. Name only          -> ``probable_name``        (human should confirm)
  4. Nothing safe       -> ``extra_in_caltopo``     (may carry hint candidates)
  (ties at any tier)    -> ``ambiguous``

"Username" = the part of an email before the "@". Admin credentials give full
emails; Read credentials give only the username (``jane.doe``).

Fixture roster (D4H):
  1  Jane Doe    jane.doe@example.org
  2  John Smith  jsmith@example.org
  3  John Smith  john.smith@example.org   (same name as 2 -> name alone is ambiguous)
  4  Sam Lee     sam.lee@example.org
"""

from __future__ import annotations

import pytest

from audit_members import (
    audit_caltopo_members,
    classify_caltopo_member,
    email_local_part,
    index_d4h_roster,
)

D4H_ROSTER = [
    {"_d4h_id": "1", "Name": "Doe, Jane", "Email": "jane.doe@example.org"},
    {"_d4h_id": "2", "Name": "Smith, John", "Email": "jsmith@example.org"},
    {"_d4h_id": "3", "Name": "Smith, John", "Email": "john.smith@example.org"},
    {"_d4h_id": "4", "Name": "Lee, Sam", "Email": "sam.lee@example.org"},
]


def classify(caltopo: dict, links: dict[str, str] | None = None, roster=None):
    """
    Classify one CalTopo member against the fixture roster.

    ``links`` is {caltopo_id: d4h_id} (already reversed from the stored
    d4h_id -> caltopo_id file format, as `audit_caltopo_members` does).
    """
    by_id, by_email, by_local, by_name = index_d4h_roster(roster or D4H_ROSTER)
    return classify_caltopo_member(
        caltopo,
        d4h_by_id=by_id,
        d4h_by_email=by_email,
        d4h_by_email_local=by_local,
        d4h_by_name_key=by_name,
        links_by_caltopo_id=links or {},
    )


def ct(member_id: str, name: str, email: str) -> dict:
    return {"id": member_id, "fullName": name, "email": email}


def d4h_ids(rows) -> list[str]:
    return sorted(str(m["_d4h_id"]) for m in rows)


# --------------------------------------------------------------------------
# email_local_part helper
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Jane.Doe@Example.org", "jane.doe"),  # full email, case-folded
        ("jane.doe", "jane.doe"),  # already a username (Read credential)
        ("  jane.doe  ", "jane.doe"),  # whitespace trimmed
        ("", ""),  # empty stays empty
        (None, ""),  # None is tolerated
    ],
)
def test_email_local_part(raw, expected):
    assert email_local_part(raw) == expected


# --------------------------------------------------------------------------
# Happy paths: one test per tier
# --------------------------------------------------------------------------
def test_tier1_stored_link_wins_over_everything():
    """An operator-confirmed link beats a conflicting email/name."""
    row = classify(ct("ABC123", "Totally Different", "jane.doe@example.org"), {"ABC123": "4"})
    assert row.status == "matched_link"
    assert row.d4h["_d4h_id"] == "4"


def test_tier1_broken_link_is_flagged_not_silently_rematched():
    """Link points at a D4H member that is no longer on the roster."""
    row = classify(ct("ABC123", "Jane Doe", "jane.doe@example.org"), {"ABC123": "999"})
    assert row.status == "broken_link"


def test_tier2a_exact_full_email_matches_admin_credential():
    row = classify(ct("A1", "Whatever Name", "Jane.Doe@example.org"))
    assert row.status == "matched_email"
    assert row.d4h["_d4h_id"] == "1"


def test_tier2b_username_plus_name_matches_read_credential():
    """Read credential: email is just 'jane.doe', name confirms it."""
    row = classify(ct("A1", "Jane Doe", "jane.doe"))
    assert row.status == "matched_email_local"
    assert row.d4h["_d4h_id"] == "1"


def test_tier2b_username_plus_name_resolves_duplicate_names():
    """Two D4H 'John Smith's: the username picks the right one."""
    row = classify(ct("A2", "John Smith", "jsmith"))
    assert row.status == "matched_email_local"
    assert row.d4h["_d4h_id"] == "2"


def test_tier3_name_only_is_probable_name():
    row = classify(ct("A1", "Sam Lee", "someone.else"))
    assert row.status == "probable_name"
    assert row.d4h["_d4h_id"] == "4"


# --------------------------------------------------------------------------
# Negative paths
# --------------------------------------------------------------------------
def test_unknown_person_is_extra_in_caltopo():
    row = classify(ct("Z9", "Nobody Known", "nobody"))
    assert row.status == "extra_in_caltopo"
    assert row.d4h is None
    assert row.d4h_candidates == []


def test_bare_username_without_name_is_never_auto_matched():
    """Username alone is too weak (generic handles collide) -> stays unmatched."""
    row = classify(ct("Z9", "Unrelated Person", "jane.doe"))
    assert row.status == "extra_in_caltopo"


def test_username_match_with_wrong_name_surfaces_candidate_hint():
    """Unmatched, but the operator is shown who the username points to."""
    row = classify(ct("Z9", "Unrelated Person", "jane.doe"))
    assert d4h_ids(row.d4h_candidates) == ["1"]
    assert "display name did not match" in row.detail


def test_name_shared_by_two_d4h_members_is_ambiguous():
    row = classify(ct("A2", "John Smith", "no.hint"))
    assert row.status == "ambiguous"
    assert d4h_ids(row.d4h_candidates) == ["2", "3"]


def test_full_email_shared_by_two_d4h_members_is_ambiguous():
    roster = [
        {"_d4h_id": "10", "Name": "A One", "Email": "shared@example.org"},
        {"_d4h_id": "11", "Name": "B Two", "Email": "shared@example.org"},
    ]
    row = classify(ct("A1", "Any Name", "shared@example.org"), roster=roster)
    assert row.status == "ambiguous"


def test_domainless_email_is_not_treated_as_full_email():
    """'jane.doe' (no @) must skip tier 2a entirely, never `matched_email`."""
    row = classify(ct("A1", "Unrelated Person", "jane.doe"))
    assert row.status != "matched_email"


# --------------------------------------------------------------------------
# Edge cases called out in the PR review
# --------------------------------------------------------------------------
def test_edge_same_username_different_domain_now_auto_matches():
    """
    BEHAVIOUR CHANGE: CalTopo has jane.doe@gmail.com, D4H has
    jane.doe@example.org, and the display name is 'Jane Doe'.

    Before this PR: tier 2 email missed, fell to name-only -> `probable_name`
    (needed human confirmation). Now: username + name agree -> automatic
    `matched_email_local`.
    """
    row = classify(ct("A1", "Jane Doe", "jane.doe@gmail.com"))
    assert row.status == "matched_email_local"
    assert row.d4h["_d4h_id"] == "1"


def test_edge_same_username_different_domain_but_wrong_name_is_not_matched():
    """Guard for the above: a gmail handle alone must not auto-match."""
    row = classify(ct("A1", "Unrelated Person", "jane.doe@gmail.com"))
    assert row.status == "extra_in_caltopo"
    assert d4h_ids(row.d4h_candidates) == ["1"]  # hint only


def test_edge_username_hint_for_other_member_is_dropped_when_name_matches():
    """
    KNOWN BEHAVIOUR: username 'jsmith' points at D4H 2 (John Smith) but the
    display name is 'Jane Doe' (D4H 1). Name-only wins -> `probable_name` for
    D4H 1, and the conflicting username hint (D4H 2) is NOT shown as a
    candidate. If you decide that hint should be surfaced, change this test.
    """
    row = classify(ct("A1", "Jane Doe", "jsmith"))
    assert row.status == "probable_name"
    assert row.d4h["_d4h_id"] == "1"
    assert row.d4h_candidates == []


def test_edge_username_and_name_pointing_at_different_people_is_not_two_factor():
    """The two factors must agree on the SAME D4H member, not just both hit."""
    row = classify(ct("A1", "Sam Lee", "jane.doe"))
    assert row.status == "probable_name"  # name only, not matched_email_local
    assert row.d4h["_d4h_id"] == "4"


# --------------------------------------------------------------------------
# End-to-end over a whole roster, with exceptions (ignore) applied
# --------------------------------------------------------------------------
def test_audit_skips_ignored_ids_and_reports_the_rest(tmp_path):
    exceptions = tmp_path / "audit_exceptions.json"
    exceptions.write_text('{"ignore": {"caltopo_ids": ["SHARED"], "emails": [], "names": []}, "links": {}}')
    members = [
        ct("SHARED", "Ops Desk", "ops"),
        ct("A1", "Jane Doe", "jane.doe"),
        ct("Z9", "Nobody Known", "nobody"),
    ]
    rows = audit_caltopo_members(D4H_ROSTER, members, {}, exceptions_path=exceptions)
    statuses = {r.caltopo["id"]: r.status for r in rows}
    assert statuses == {
        "SHARED": "exception",  # ignored by id: reported as informational only
        "A1": "matched_email_local",
        "Z9": "extra_in_caltopo",
    }
