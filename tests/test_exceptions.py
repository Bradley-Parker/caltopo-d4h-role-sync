"""
Tests for ignore rules (``audit_store``).

Ignore rules live in ``audit_exceptions.json`` under ``ignore``:
``caltopo_ids`` (best: stable 6-char id), ``emails`` (full user@domain only),
``names``.

Why this matters: a Read credential only sees domain-less emails ('ops'), so
an ``emails`` rule such as 'ops@example.org' can never fire for it. These tests
lock in (a) that domain-less usernames never match/persist as emails and
(b) the warning that tells the operator to add ``caltopo_ids`` instead.
"""

from __future__ import annotations

import json

from audit_members import print_unenforceable_email_ignores
from audit_store import (
    append_ignore_entry,
    find_unenforceable_email_ignores,
    is_audit_exception,
)


def write_exceptions(tmp_path, *, ids=(), emails=(), names=()):
    path = tmp_path / "audit_exceptions.json"
    path.write_text(
        json.dumps(
            {
                "links": {},
                "ignore": {"caltopo_ids": list(ids), "emails": list(emails), "names": list(names)},
            }
        )
    )
    return path


# ---- is_audit_exception ----------------------------------------------------
def test_ignored_by_caltopo_id_works_for_read_and_admin(tmp_path):
    path = write_exceptions(tmp_path, ids=["abc123"])  # case-insensitive
    assert is_audit_exception({"id": "ABC123", "email": "ops"}, exceptions_path=path)
    assert is_audit_exception({"id": "ABC123", "email": "ops@example.org"}, exceptions_path=path)


def test_ignored_by_full_email_for_admin(tmp_path):
    path = write_exceptions(tmp_path, emails=["ops@example.org"])
    assert is_audit_exception({"id": "X1", "email": "OPS@example.org"}, exceptions_path=path)


def test_email_rule_does_not_match_domainless_username(tmp_path):
    """NEGATIVE: 'ops' (Read) must not match the 'ops@example.org' rule."""
    path = write_exceptions(tmp_path, emails=["ops@example.org"])
    assert not is_audit_exception({"id": "X1", "email": "ops"}, exceptions_path=path)


def test_domainless_username_cannot_match_a_domainless_email_rule(tmp_path):
    """NEGATIVE: even a hand-written 'ops' rule is not honoured (needs '@')."""
    path = write_exceptions(tmp_path, emails=["ops"])
    assert not is_audit_exception({"id": "X1", "email": "ops"}, exceptions_path=path)


def test_ignored_by_loose_name(tmp_path):
    path = write_exceptions(tmp_path, names=["Ops Desk"])
    assert is_audit_exception({"id": "X1", "fullName": "ops  desk", "email": "x"}, exceptions_path=path)


def test_not_ignored_when_nothing_matches(tmp_path):
    path = write_exceptions(tmp_path, ids=["AAA111"], emails=["a@b.org"], names=["Someone"])
    assert not is_audit_exception(
        {"id": "ZZZ999", "fullName": "Other", "email": "other"}, exceptions_path=path
    )


# ---- append_ignore_entry ---------------------------------------------------
def test_append_ignore_persists_id_and_full_email(tmp_path):
    path = write_exceptions(tmp_path)
    append_ignore_entry(
        {"id": "abc123", "email": "Ops@Example.org", "fullName": "Ops"}, note="", exceptions_path=path
    )
    ignore = json.loads(path.read_text())["ignore"]
    assert ignore["caltopo_ids"] == ["ABC123"]
    assert ignore["emails"] == ["ops@example.org"]


def test_append_ignore_does_not_persist_domainless_username(tmp_path):
    """NEGATIVE: 'ops' from /memberSummaries is not written to ignore.emails."""
    path = write_exceptions(tmp_path)
    append_ignore_entry({"id": "abc123", "email": "ops", "fullName": "Ops"}, note="", exceptions_path=path)
    ignore = json.loads(path.read_text())["ignore"]
    assert ignore["caltopo_ids"] == ["ABC123"]
    assert ignore["emails"] == []


# ---- Issue 1: flag email-only exceptions -----------------------------------
def test_flags_email_only_rule_that_read_credential_cannot_enforce(tmp_path):
    path = write_exceptions(tmp_path, emails=["ops@example.org"])
    member = {"id": "ABC123", "fullName": "Ops Desk", "email": "ops"}
    assert find_unenforceable_email_ignores([member], exceptions_path=path) == [
        ("ops@example.org", member)
    ]


def test_no_flag_when_caltopo_id_already_covers_member(tmp_path):
    """Email rule is redundant but harmless once the id is listed."""
    path = write_exceptions(tmp_path, ids=["ABC123"], emails=["ops@example.org"])
    member = {"id": "abc123", "fullName": "Ops Desk", "email": "ops"}
    assert find_unenforceable_email_ignores([member], exceptions_path=path) == []


def test_no_flag_for_admin_credential_full_emails(tmp_path):
    """Admin sees 'ops@example.org', so the email rule works; nothing to warn."""
    path = write_exceptions(tmp_path, emails=["ops@example.org"])
    member = {"id": "ABC123", "fullName": "Ops Desk", "email": "ops@example.org"}
    assert find_unenforceable_email_ignores([member], exceptions_path=path) == []


def test_no_flag_when_username_does_not_correspond_to_an_email_rule(tmp_path):
    path = write_exceptions(tmp_path, emails=["ops@example.org"])
    member = {"id": "ABC123", "fullName": "Someone", "email": "someone"}
    assert find_unenforceable_email_ignores([member], exceptions_path=path) == []


def test_no_flag_when_there_are_no_email_rules(tmp_path):
    path = write_exceptions(tmp_path)
    member = {"id": "ABC123", "fullName": "Ops Desk", "email": "ops"}
    assert find_unenforceable_email_ignores([member], exceptions_path=path) == []


def test_warning_text_names_the_id_to_add(tmp_path, capsys):
    path = write_exceptions(tmp_path, emails=["ops@example.org"])
    member = {"id": "ABC123", "fullName": "Ops Desk", "email": "ops"}
    count = print_unenforceable_email_ignores([member], exceptions_path=path)
    out = capsys.readouterr().out
    assert count == 1
    assert "ops@example.org" in out and "ABC123" in out and "caltopo_ids" in out


def test_warning_is_silent_when_nothing_to_flag(tmp_path, capsys):
    path = write_exceptions(tmp_path, ids=["ABC123"])
    member = {"id": "ABC123", "fullName": "Ops Desk", "email": "ops"}
    assert print_unenforceable_email_ignores([member], exceptions_path=path) == 0
    assert capsys.readouterr().out == ""
