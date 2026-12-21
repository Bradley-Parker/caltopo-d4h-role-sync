"""
Tests for ``caltopo_client`` permission detection and response parsing.
No network: HTTP methods are replaced with in-memory fakes.

Rule under test: look up our permission on the team first; only Admin (>= 40)
calls ``/members`` (full emails). Everyone else calls ``/memberSummaries``
directly so no 401/403 is ever provoked.
"""

from __future__ import annotations

import pytest

from caltopo_client import CalTopoAPIError, CalTopoClient

GROUPS = {"result": {"list": [{"id": "TEAM01", "properties": {"title": "Alpha SAR", "permission": 10}}]}}


def make_client(permission, *, members_error=None, groups=None):
    """Client whose `request` records the endpoints it is asked for."""
    client = CalTopoClient("CRED123", "c2VjcmV0")
    calls: list[str] = []
    if groups is None:
        groups = {
            "result": {
                "list": [{"id": "TEAM01", "properties": {"title": "Alpha SAR", "permission": permission}}]
            }
        }

    def fake_request(method, endpoint, payload=None, return_full_response=False):
        calls.append(endpoint)
        if endpoint == "/api/v0/group":
            return groups
        if endpoint.endswith("/members"):
            if members_error:
                raise members_error
            return {"result": {"list": [{"id": "A1", "fullName": "Jane Doe", "email": "jane@example.org"}]}}
        if endpoint.endswith("/memberSummaries"):
            return {
                "result": {
                    "list": [
                        {"id": "A1", "fullName": "Jane Doe", "email": "jane", "direct": True},
                        {"id": "A2", "fullName": "Inherited", "email": "inh", "direct": False},
                    ]
                }
            }
        raise AssertionError(f"unexpected endpoint {endpoint}")

    client.request = fake_request  # type: ignore[method-assign]
    client.calls = calls  # type: ignore[attr-defined]
    return client


# ---- permission-aware roster ----------------------------------------------
def test_read_permission_uses_member_summaries_and_never_touches_members():
    client = make_client(10)
    roster = client.get_team_roster("TEAM01")
    assert roster.source == "memberSummaries"
    assert roster.viewer_permission == 10
    assert roster.team_title == "Alpha SAR"
    assert not any(c.endswith("/members") for c in client.calls)


def test_member_summaries_drops_indirect_members_by_default():
    roster = make_client(10).get_team_roster("TEAM01")
    assert [m["id"] for m in roster.members] == ["A1"]


def test_admin_permission_uses_members_with_full_emails():
    client = make_client(40)
    roster = client.get_team_roster("TEAM01")
    assert roster.source == "members"
    assert roster.members[0]["email"] == "jane@example.org"
    assert not any(c.endswith("/memberSummaries") for c in client.calls)


@pytest.mark.parametrize("permission", [10, 16, 20, 30])
def test_every_sub_admin_level_uses_member_summaries(permission):
    assert make_client(permission).get_team_roster("TEAM01").source == "memberSummaries"


@pytest.mark.parametrize("status", [401, 403])
def test_admin_falls_back_to_summaries_if_members_is_denied(status):
    client = make_client(40, members_error=CalTopoAPIError(status, "denied"))
    assert client.get_team_roster("TEAM01").source == "memberSummaries"


def test_admin_does_not_swallow_other_errors():
    client = make_client(40, members_error=CalTopoAPIError(500, "boom"))
    with pytest.raises(CalTopoAPIError):
        client.get_team_roster("TEAM01")


def test_team_not_visible_still_returns_summaries_with_unknown_permission():
    client = make_client(10, groups={"result": {"list": []}})
    roster = client.get_team_roster("TEAM01")
    assert roster.viewer_permission is None
    assert roster.source == "memberSummaries"


def test_team_id_lookup_is_case_insensitive():
    assert make_client(10).get_team_permission("team01") == 10


# ---- parsing helpers --------------------------------------------------------
def test_flatten_handles_items_without_type_feature():
    """/api/v0/group items have `properties` but no `"type": "Feature"`."""
    flat = CalTopoClient.flatten_geojson_item({"id": "T1", "properties": {"title": "X", "permission": 40}})
    assert flat == {"title": "X", "permission": 40, "id": "T1"}


def test_flatten_passes_plain_dicts_through():
    assert CalTopoClient.flatten_geojson_item({"id": "A1", "fullName": "J"}) == {"id": "A1", "fullName": "J"}


def test_flatten_rejects_non_dict():
    with pytest.raises(CalTopoAPIError):
        CalTopoClient.flatten_geojson_item("nope")


@pytest.mark.parametrize(
    ("payload", "shape"),
    [
        ({"result": {"type": "FeatureCollection", "features": [{"id": "1"}]}}, "result.FeatureCollection"),
        ({"result": {"list": [{"id": "1"}]}}, "result.list"),
        ({"result": [{"id": "1"}]}, "result[]"),
    ],
)
def test_unwrap_collection_supports_all_three_shapes(payload, shape):
    items, got_shape = CalTopoClient.unwrap_collection(payload)
    assert got_shape == shape
    assert items == [{"id": "1"}]


def test_unwrap_collection_rejects_unknown_shape():
    with pytest.raises(CalTopoAPIError):
        CalTopoClient.unwrap_collection({"result": {"something": "else"}})


@pytest.mark.parametrize(
    ("permission", "label"),
    [(10, "10 (Read)"), (40, "40 (Admin)"), (77, "77"), (None, "None")],
)
def test_permission_label(permission, label):
    assert CalTopoClient.permission_label(permission) == label


def test_member_email_local():
    assert CalTopoClient.member_email_local({"email": "Jane.Doe@Example.org"}) == "jane.doe"
    assert CalTopoClient.member_email_local({"email": "jane.doe"}) == "jane.doe"
    assert CalTopoClient.member_email_local({}) == ""
