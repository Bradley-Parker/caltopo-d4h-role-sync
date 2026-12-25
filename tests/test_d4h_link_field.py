"""
Tests for D4H named custom-field member linking, permissions, --sync-links,
and --guided D4H write / read-only refusal paths.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from audit_members import (
    AuditRow,
    audit_caltopo_members,
    confirm_and_save_link,
    execute_sync_links,
    main,
    plan_sync_links,
    reverse_member_links,
    run_guided_mode,
)
from audit_store import load_exceptions_document
from caltopo_client import TeamRosterResult
from d4h_client import D4HAPIError
from d4h_link_field import (
    D4HLinkField,
    extract_d4h_member_links,
    extract_member_custom_field_value,
    inspect_field_permissions,
    merge_member_links,
    normalize_caltopo_id,
    resolve_d4h_link_field,
)


def _field(
    field_id: int = 42,
    title: str = "CalTopo ID",
    *,
    target: str = "Member",
    field_type: str = "TEXT",
    restricted: str = "UNRESTRICTED",
    archived_at: str | None = None,
    owner_type: str = "Organisation",
    owner_id: int = 4,
) -> dict[str, Any]:
    return {
        "id": field_id,
        "title": title,
        "targetResourceType": target,
        "type": field_type,
        "restricted": restricted,
        "archivedAt": archived_at,
        "owner": {"resourceType": owner_type, "id": owner_id},
    }


def _member_perms(
    *,
    read: bool = True,
    read_secure: bool = False,
    update: bool = True,
    update_secure: bool = False,
) -> dict[str, dict[str, bool]]:
    return {
        "Member": {
            "READ": read,
            "READ_SECURE": read_secure,
            "UPDATE": update,
            "UPDATE_SECURE": update_secure,
        }
    }


class FakeD4H:
    def __init__(
        self,
        *,
        context: str = "organisation",
        fields: list[dict[str, Any]] | None = None,
        permissions: dict[str, dict[str, bool]] | None = None,
        members_by_id: dict[str, dict[str, Any]] | None = None,
        raw_roster: list[dict[str, Any]] | None = None,
        patch_error: D4HAPIError | None = None,
        get_field_error: D4HAPIError | None = None,
    ):
        self.context = context
        self.OPERATIONAL_STATUS = "OPERATIONAL"
        self.NON_OPERATIONAL_STATUS = "NON_OPERATIONAL"
        self.EXCLUDED_TEAMS = ()
        self._fields = fields or []
        self._permissions = permissions if permissions is not None else _member_perms()
        self._members_by_id = members_by_id or {}
        self._raw_roster = raw_roster or []
        self._patch_error = patch_error
        self._get_field_error = get_field_error
        self.patched: list[tuple[str, int, str | None]] = []

    def get_custom_field(self, custom_field_id: int | str) -> dict[str, Any]:
        if self._get_field_error:
            raise self._get_field_error
        target = int(custom_field_id)
        for f in self._fields:
            if int(f["id"]) == target:
                return f
        raise D4HAPIError(404, f"Custom field {custom_field_id} not found")

    def list_custom_fields(self, *, target_resource_type=None, archived=None, **_kw):
        result = list(self._fields)
        if target_resource_type is not None:
            result = [f for f in result if f.get("targetResourceType") == target_resource_type]
        if archived is False:
            result = [f for f in result if f.get("archivedAt") is None]
        elif archived is True:
            result = [f for f in result if f.get("archivedAt") is not None]
        return result

    def get_context_permissions(self) -> dict[str, dict[str, bool]]:
        return self._permissions

    def get_member(self, member_id: int | str) -> dict[str, Any]:
        key = str(member_id)
        if key not in self._members_by_id:
            raise D4HAPIError(404, f"Member {key} not found")
        return self._members_by_id[key]

    def get_team_id_to_title(self, team_ids):
        return {str(tid): f"Team {tid}" for tid in team_ids}

    def list_members(self, *, status=None, **_kw):
        return [m for m in self._raw_roster if status is None or m.get("status") == status]

    def _parse_starts_at(self, _value):
        return None

    def _normalize_member_for_sync(self, member, _excluded, team_titles):
        owner = member.get("owner") or {}
        team_id = owner.get("id")
        return {
            "Name": member.get("name", ""),
            "Email": (member.get("email") or {}).get("value", ""),
            "Team": team_titles.get(str(team_id), "York Sunbury Search and Rescue - RSC 11"),
            "_d4h_id": member.get("id"),
            "_team_id": team_id,
        }

    def set_member_custom_field(self, member_id: int | str, field_id: int | str, value):
        if self._patch_error:
            raise self._patch_error
        self.patched.append((str(member_id), int(field_id), value))
        return {"id": int(member_id)}


def _roster_member(
    d4h_id: int | str,
    name: str,
    email: str,
    *,
    field_id: int = 42,
    field_value: str | None = None,
) -> dict[str, Any]:
    cf_vals = []
    if field_value is not None:
        cf_vals.append(
            {"customField": {"id": field_id, "type": "TEXT"}, "value": field_value}
        )
    return {
        "_d4h_id": str(d4h_id),
        "id": int(d4h_id),
        "Name": name,
        "Email": email,
        "Team": "York Sunbury Search and Rescue - RSC 11",
        "_team_id": 11,
        "_d4h_status": "OPERATIONAL",
        "_custom_field_values": cf_vals,
    }


def _raw_d4h_member(
    d4h_id: int,
    name: str,
    email: str,
    *,
    field_id: int = 42,
    field_value: str | None = None,
    team_id: int = 11,
) -> dict[str, Any]:
    cf_vals = []
    if field_value is not None:
        cf_vals.append(
            {"customField": {"id": field_id, "type": "TEXT"}, "value": field_value}
        )
    return {
        "id": d4h_id,
        "name": name,
        "email": {"value": email},
        "status": "OPERATIONAL",
        "owner": {"resourceType": "Team", "id": team_id},
        "customFieldValues": cf_vals,
    }


def _ct(member_id: str, name: str, email: str) -> dict[str, Any]:
    return {"id": member_id, "fullName": name, "email": email, "permission": 10}


def _rw_field(field_id: int = 42, *, can_write: bool = True) -> D4HLinkField:
    return D4HLinkField(
        id=field_id,
        title="CalTopo ID",
        field_type="TEXT",
        restricted="UNRESTRICTED",
        owner_type="Organisation",
        owner_id="4",
        can_read=True,
        can_write=can_write,
        write_reason="" if can_write else "missing D4H Member.UPDATE permission",
    )


def _write_exceptions(path, *, links=None, ignore_ids=None):
    doc = {
        "links": links or {},
        "ignore": {
            "caltopo_ids": ignore_ids or [],
            "emails": [],
            "names": [],
        },
    }
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Field resolution & validation
# --------------------------------------------------------------------------
def test_resolve_by_numeric_id_valid():
    d4h = FakeD4H(fields=[_field(42, "CalTopo ID", field_type="TEXT_AREA")])
    resolved = resolve_d4h_link_field(d4h, "42")
    assert resolved.id == 42
    assert resolved.title == "CalTopo ID"
    assert resolved.field_type == "TEXT_AREA"
    assert resolved.can_read is True
    assert resolved.can_write is True
    assert resolved.access_label == "read-write"


@pytest.mark.parametrize(
    ("field_kwargs", "match"),
    [
        ({"target": "Equipment"}, "targets 'Equipment'"),
        ({"archived_at": "2026-01-01T00:00:00Z"}, "archived"),
        ({"field_type": "SINGLE_CHOICE"}, "unsupported type 'SINGLE_CHOICE'"),
    ],
)
def test_resolve_by_numeric_id_rejects_incompatible_fields(field_kwargs, match):
    d4h = FakeD4H(fields=[_field(42, "CalTopo ID", **field_kwargs)])
    with pytest.raises(ValueError, match=match):
        resolve_d4h_link_field(d4h, "42")


def test_resolve_by_numeric_id_wraps_api_404():
    d4h = FakeD4H(fields=[])
    with pytest.raises(ValueError, match="404"):
        resolve_d4h_link_field(d4h, "999")


def test_resolve_by_title_case_insensitive_and_org_team_scoping():
    fields = [
        _field(10, "CalTopo ID", owner_type="Team", owner_id=99),  # sibling team -> ignored
        _field(42, "CalTopo ID", owner_type="Team", owner_id=11),  # filtered team -> kept
    ]
    d4h = FakeD4H(context="organisation", fields=fields)
    resolved = resolve_d4h_link_field(
        d4h,
        "caltopo id",
        team_ids={"11"},
        team_titles={"11": "YSSR"},
    )
    assert resolved.id == 42


def test_resolve_by_title_ambiguous_org_and_team_lists_ids_and_owners():
    fields = [
        _field(4, "CalTopo ID", owner_type="Organisation", owner_id=4),
        _field(42, "CalTopo ID", owner_type="Team", owner_id=11),
    ]
    d4h = FakeD4H(context="organisation", fields=fields)
    with pytest.raises(ValueError) as exc_info:
        resolve_d4h_link_field(
            d4h,
            "CalTopo ID",
            team_ids={"11"},
            team_titles={"11": "YSSR"},
        )
    msg = str(exc_info.value)
    assert "id=4" in msg
    assert "Organisation 4" in msg
    assert "id=42" in msg
    assert "Team 11 (YSSR)" in msg
    assert "--d4h-field <id>" in msg


def test_resolve_by_title_missing_lists_available_fields():
    fields = [_field(7, "Radio Callsign", owner_type="Organisation", owner_id=4)]
    d4h = FakeD4H(context="organisation", fields=fields)
    with pytest.raises(ValueError) as exc_info:
        resolve_d4h_link_field(d4h, "CalTopo ID", team_ids={"11"})
    msg = str(exc_info.value)
    assert "No unarchived D4H Member custom field titled 'CalTopo ID'" in msg
    assert "Radio Callsign" in msg
    assert "id=7" in msg


# --------------------------------------------------------------------------
# Permissions matrix
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("restricted", "perms", "expect_read", "expect_write"),
    [
        ("UNRESTRICTED", _member_perms(read=True, update=True), True, True),
        ("UNRESTRICTED", _member_perms(read=True, update=False), True, False),
        ("UNRESTRICTED", _member_perms(read=False, update=False), False, False),
        (
            "RESTRICTED",
            _member_perms(read=True, read_secure=True, update=True, update_secure=True),
            True,
            True,
        ),
        (
            "RESTRICTED",
            _member_perms(read=True, read_secure=True, update=True, update_secure=False),
            True,
            False,
        ),
        (
            "RESTRICTED",
            _member_perms(read=True, read_secure=False, update=True, update_secure=True),
            False,
            True,
        ),
    ],
)
def test_inspect_field_permissions_matrix(restricted, perms, expect_read, expect_write):
    d4h = FakeD4H(permissions=perms)
    can_read, read_reason, can_write, write_reason = inspect_field_permissions(
        d4h, _field(42, restricted=restricted)
    )
    assert can_read is expect_read
    assert bool(read_reason) is (not expect_read)
    assert can_write is expect_write
    assert bool(write_reason) is (not expect_write)


def test_resolve_fails_fast_when_restricted_field_unreadable():
    d4h = FakeD4H(
        fields=[_field(42, "CalTopo ID", restricted="RESTRICTED")],
        permissions=_member_perms(read=True, read_secure=False, update=False),
    )
    with pytest.raises(ValueError, match="Member.READ_SECURE"):
        resolve_d4h_link_field(d4h, "42")


def test_resolve_allows_read_only_field_with_clear_label():
    d4h = FakeD4H(
        fields=[_field(42, "CalTopo ID", restricted="UNRESTRICTED")],
        permissions=_member_perms(read=True, update=False),
    )
    resolved = resolve_d4h_link_field(d4h, "42")
    assert resolved.can_read is True
    assert resolved.can_write is False
    assert resolved.access_label == "read-only"
    assert "Member.UPDATE" in resolved.write_reason


# --------------------------------------------------------------------------
# Extraction, normalization, D4H-over-JSON precedence, duplicate claims
# --------------------------------------------------------------------------
def test_normalize_and_extract_member_custom_field():
    assert normalize_caltopo_id("  abc123 ") == "ABC123"
    assert normalize_caltopo_id(None) == ""
    assert normalize_caltopo_id(123) == ""

    roster = [
        _roster_member(1, "Doe, Jane", "jane@example.org", field_value="  ab12cd "),
        _roster_member(2, "Lee, Sam", "sam@example.org", field_value=""),
        _roster_member(3, "Roe, Pat", "pat@example.org", field_value=None),
    ]
    assert extract_member_custom_field_value(roster[0], 42) == "AB12CD"
    assert extract_d4h_member_links(roster, 42) == {"1": "AB12CD"}


def test_merge_member_links_d4h_wins_on_d4h_id_and_caltopo_id_conflicts():
    d4h_links = {"1": "abc123", "2": "def456"}
    json_links = {
        "1": "zzz999",  # conflicts on d4h_id -> ignored
        "3": "DEF456",  # conflicts on caltopo_id -> ignored
        "4": "ghi789",  # no conflict -> kept
    }
    merged, sources = merge_member_links(d4h_links, json_links)
    assert merged == {"1": "ABC123", "2": "DEF456", "4": "GHI789"}
    assert sources == {"1": "d4h", "2": "d4h", "4": "json"}


def test_duplicate_d4h_claims_for_same_caltopo_id_is_ambiguous(tmp_path):
    exc = tmp_path / "audit_exceptions.json"
    _write_exceptions(exc)
    roster = [
        _roster_member(1, "Doe, Jane", "jane@example.org", field_value="DUP111"),
        _roster_member(2, "Roe, Pat", "pat@example.org", field_value="dup111"),
    ]
    merged, sources = merge_member_links(extract_d4h_member_links(roster, 42), {})
    assert reverse_member_links(merged) == {"DUP111": ["1", "2"]}

    rows = audit_caltopo_members(
        roster,
        [_ct("dup111", "Someone", "someone")],
        merged,
        exceptions_path=exc,
        link_sources_by_d4h_id=sources,
    )
    assert rows[0].status == "ambiguous"
    assert "multiple D4H members claim CalTopo DUP111" in rows[0].detail


# --------------------------------------------------------------------------
# --sync-links planning & execution
# --------------------------------------------------------------------------
def test_plan_and_execute_sync_links_writes_prunes_skips_conflicts(tmp_path):
    exc = tmp_path / "audit_exceptions.json"
    _write_exceptions(
        exc,
        links={
            "3": {"caltopo_id": "CT3333"},  # JSON-only link -> write + prune
            "4": {"caltopo_id": "CT4444"},  # already in D4H -> prune only
        },
        ignore_ids=["KEEPME"],
    )
    m1 = _roster_member(1, "Email, Full", "full@example.org")
    m2 = _roster_member(2, "Local, Match", "local@example.org")
    m3 = _roster_member(3, "Json, Link", "json@example.org")
    m4 = _roster_member(4, "Already, Synced", "done@example.org", field_value="CT4444")
    m5 = _roster_member(5, "Has, Conflict", "conflict@example.org", field_value="OTHER9")
    m6 = _roster_member(6, "Name, Only", "other@example.org")
    m7 = _roster_member(7, "Double, Target", "double@example.org")
    roster = [m1, m2, m3, m4, m5, m6, m7]
    roster_by_id = {m["_d4h_id"]: m for m in roster}

    rows = [
        AuditRow(status="matched_email", caltopo=_ct("ct1111", "Full Email", "full@example.org"), d4h=m1),
        AuditRow(status="matched_email_local", caltopo=_ct("ct2222", "Local Match", "local"), d4h=m2),
        AuditRow(status="matched_link", caltopo=_ct("CT3333", "Json Link", "x"), d4h=m3, link_source="json"),
        AuditRow(status="matched_link", caltopo=_ct("CT4444", "Already Synced", "x"), d4h=m4, link_source="d4h"),
        AuditRow(status="matched_email", caltopo=_ct("CT5555", "Has Conflict", "conflict@example.org"), d4h=m5),
        AuditRow(status="probable_name", caltopo=_ct("CT6666", "Name Only", "x"), d4h=m6),
        AuditRow(status="matched_email", caltopo=_ct("CT777A", "Double A", "double@example.org"), d4h=m7),
        AuditRow(status="matched_email", caltopo=_ct("CT777B", "Double B", "double@example.org"), d4h=m7),
    ]

    link_field = _rw_field(42)
    actions = plan_sync_links(
        rows,
        link_field=link_field,
        exceptions_links={"3": "CT3333", "4": "CT4444"},
    )
    by_pair = {(a.d4h_id, a.caltopo_id): a for a in actions}
    assert by_pair[("1", "CT1111")].action == "write"
    assert by_pair[("2", "CT2222")].action == "write"
    assert by_pair[("3", "CT3333")].action == "write"
    assert by_pair[("3", "CT3333")].prune_from_json is True
    assert by_pair[("4", "CT4444")].action == "prune_only"
    assert by_pair[("5", "CT5555")].action == "skip_conflict"
    assert by_pair[("7", "CT777A")].action == "skip_conflict"
    assert by_pair[("7", "CT777B")].action == "skip_conflict"
    assert not any(a.d4h_id == "6" for a in actions)  # probable_name excluded

    # Dry run does not mutate D4H or JSON
    d4h = FakeD4H()
    written, pruned, conflicts, errors = execute_sync_links(
        actions,
        d4h_client=d4h,
        link_field=link_field,
        d4h_roster_by_id=roster_by_id,
        exceptions_path=exc,
        dry_run=True,
    )
    assert (written, pruned, conflicts, errors) == (3, 2, 3, 0)
    assert d4h.patched == []
    assert set(load_exceptions_document(exc)["links"]) == {"3", "4"}

    # Live run writes 3, prunes 3 & 4, preserves ignore
    written, pruned, conflicts, errors = execute_sync_links(
        actions,
        d4h_client=d4h,
        link_field=link_field,
        d4h_roster_by_id=roster_by_id,
        exceptions_path=exc,
        dry_run=False,
    )
    assert (written, pruned, conflicts, errors) == (3, 2, 3, 0)
    assert d4h.patched == [("1", 42, "CT1111"), ("2", 42, "CT2222"), ("3", 42, "CT3333")]
    assert extract_member_custom_field_value(m1, 42) == "CT1111"
    after_doc = load_exceptions_document(exc)
    assert after_doc["links"] == {}
    assert after_doc["ignore"]["caltopo_ids"] == ["KEEPME"]


def test_sync_links_403_does_not_prune_json(tmp_path):
    exc = tmp_path / "audit_exceptions.json"
    _write_exceptions(exc, links={"3": {"caltopo_id": "CT3333"}})
    m3 = _roster_member(3, "Json, Link", "json@example.org")
    actions = plan_sync_links(
        [AuditRow(status="matched_link", caltopo=_ct("CT3333", "Json Link", "x"), d4h=m3)],
        link_field=_rw_field(42),
        exceptions_links={"3": "CT3333"},
    )
    d4h = FakeD4H(patch_error=D4HAPIError(403, "Forbidden"))
    written, pruned, conflicts, errors = execute_sync_links(
        actions,
        d4h_client=d4h,
        link_field=_rw_field(42),
        d4h_roster_by_id={"3": m3},
        exceptions_path=exc,
        dry_run=False,
    )
    assert (written, pruned, conflicts, errors) == (0, 0, 0, 1)
    assert set(load_exceptions_document(exc)["links"]) == {"3"}


# --------------------------------------------------------------------------
# Guided mode with D4H custom field
# --------------------------------------------------------------------------
def test_guided_writes_to_d4h_and_confirms_overwrite(tmp_path, monkeypatch):
    exc = tmp_path / "missing_exceptions.json"  # intentionally does not exist
    m1 = _roster_member(1, "Jane Doe", "jane@example.org")
    raw_m1 = _raw_d4h_member(1, "Jane Doe", "jane@example.org", field_value="OLD999")
    d4h = FakeD4H(members_by_id={"1": raw_m1})
    row = AuditRow(status="probable_name", caltopo=_ct("new123", "Jane Doe", "x"), d4h=m1)

    # Decline overwrite -> no write
    answers = iter(["n"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    saved = confirm_and_save_link(
        row,
        "1",
        d4h_client=d4h,
        team_filter="",
        exceptions_path=exc,
        link_field=_rw_field(42),
        d4h_roster_by_id={"1": m1},
    )
    assert saved is False
    assert d4h.patched == []

    # Accept overwrite + confirm save -> PATCH called and in-memory updated
    answers = iter(["y", "y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    saved = confirm_and_save_link(
        row,
        "1",
        d4h_client=d4h,
        team_filter="",
        exceptions_path=exc,
        link_field=_rw_field(42),
        d4h_roster_by_id={"1": m1},
    )
    assert saved is True
    assert d4h.patched == [("1", 42, "NEW123")]
    assert extract_member_custom_field_value(m1, 42) == "NEW123"
    assert not exc.exists()


def test_guided_read_only_refuses_link_saving_but_allows_ignore(tmp_path, monkeypatch):
    exc = tmp_path / "audit_exceptions.json"
    _write_exceptions(exc)
    m1 = _roster_member(1, "Jane Doe", "jane@example.org")
    d4h = FakeD4H(members_by_id={"1": _raw_d4h_member(1, "Jane Doe", "jane@example.org")})
    row = AuditRow(status="probable_name", caltopo=_ct("ABC123", "Jane Doe", "x"), d4h=m1)

    # Try [a], try [y], then [i] ignore with note
    answers = iter(["a", "y", "i", "shared account"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    changed = run_guided_mode(
        [row],
        d4h_client=d4h,
        team_filter="",
        exceptions_path=exc,
        link_field=_rw_field(42, can_write=False),
        d4h_roster_by_id={"1": m1},
        exceptions_loaded=True,
    )
    assert changed is True
    assert d4h.patched == []
    doc = load_exceptions_document(exc)
    assert doc["links"] == {}
    assert "ABC123" in doc["ignore"]["caltopo_ids"]


def test_guided_runtime_403_does_not_fall_back_to_json(tmp_path, monkeypatch):
    exc = tmp_path / "audit_exceptions.json"
    _write_exceptions(exc)
    m1 = _roster_member(1, "Jane Doe", "jane@example.org")
    d4h = FakeD4H(
        members_by_id={"1": _raw_d4h_member(1, "Jane Doe", "jane@example.org")},
        patch_error=D4HAPIError(403, "Forbidden"),
    )
    row = AuditRow(status="probable_name", caltopo=_ct("ABC123", "Jane Doe", "x"), d4h=m1)

    answers = iter(["y"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    saved = confirm_and_save_link(
        row,
        "1",
        d4h_client=d4h,
        team_filter="",
        exceptions_path=exc,
        link_field=_rw_field(42, can_write=True),
        d4h_roster_by_id={"1": m1},
    )
    assert saved is False
    assert load_exceptions_document(exc)["links"] == {}


# --------------------------------------------------------------------------
# CLI main() flag validation & read-only fail-fast
# --------------------------------------------------------------------------
def test_cli_sync_links_fails_fast_when_read_only_without_dry_run(tmp_path, monkeypatch, capsys):
    exc = tmp_path / "audit_exceptions.json"
    _write_exceptions(exc)
    fake_d4h = FakeD4H(
        fields=[_field(42, "CalTopo ID")],
        permissions=_member_perms(read=True, update=False),
        raw_roster=[_raw_d4h_member(1, "Jane Doe", "jane@example.org")],
    )

    from caltopo_client import CalTopoClient

    monkeypatch.setattr("audit_members.D4HClient", lambda **_kw: fake_d4h)
    monkeypatch.setattr(CalTopoClient, "__init__", lambda self: None)
    monkeypatch.setattr(
        CalTopoClient,
        "get_team_roster",
        lambda self, _team_id: TeamRosterResult(
            members=[_ct("ABC123", "Jane Doe", "jane")],
            source="memberSummaries",
            viewer_permission=10,
            team_title="Test",
        ),
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "audit_members.py",
            "--team-id", "T1",
            "--d4h-team", "Team 11",
            "--d4h-field", "CalTopo ID",
            "--exceptions", str(exc),
            "--sync-links",
        ],
    )
    assert main() == 2
    assert "Member.UPDATE" in capsys.readouterr().err

    # With --dry-run, read-only key succeeds and previews the planned write
    monkeypatch.setattr(
        "sys.argv",
        [
            "audit_members.py",
            "--team-id", "T1",
            "--d4h-team", "Team 11",
            "--d4h-field", "CalTopo ID",
            "--exceptions", str(exc),
            "--sync-links",
            "--dry-run",
        ],
    )
    assert main() == 0
    out = capsys.readouterr().out
    assert "[DRY RUN]" in out
    assert "Would write:" in out
    assert fake_d4h.patched == []


def test_cli_guided_read_only_without_exceptions_fails_fast(tmp_path, monkeypatch, capsys):
    missing = tmp_path / "nope.json"
    fake_d4h = FakeD4H(
        fields=[_field(42, "CalTopo ID")],
        permissions=_member_perms(read=True, update=False),
        raw_roster=[_raw_d4h_member(1, "Jane Doe", "jane@example.org")],
    )
    monkeypatch.setattr("audit_members.D4HClient", lambda **_kw: fake_d4h)
    monkeypatch.setattr("audit_members.CalTopoClient", lambda: object())
    monkeypatch.setattr(
        "sys.argv",
        [
            "audit_members.py",
            "--team-id", "T1",
            "--d4h-team", "York Sunbury",
            "--d4h-field", "42",
            "--exceptions", str(missing),
            "--guided",
        ],
    )
    assert main() == 2
    assert "read-only" in capsys.readouterr().err


def test_cli_invalid_flag_combinations(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["audit_members.py", "--team-id", "T1", "--dry-run"])
    assert main() == 2
    assert "--dry-run requires --sync-links" in capsys.readouterr().err

    monkeypatch.setattr("sys.argv", ["audit_members.py", "--team-id", "T1", "--sync-links"])
    assert main() == 2
    assert "--sync-links requires --d4h-field" in capsys.readouterr().err
