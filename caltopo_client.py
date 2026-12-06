"""
CalTopo API client.

Official v1 endpoints use HMAC-signed requests (service account credential id +
secret). v0 endpoints are undocumented but use the same signing scheme in practice.
"""

from __future__ import annotations

import base64
import hmac
import json
from dataclasses import dataclass
import os
import time
from typing import Any
from urllib.parse import urlencode

import requests

DEFAULT_TIMEOUT_MS = 2 * 60 * 1000
BASE_URL = "https://caltopo.com"

READ_PERMISSION = 10
ADMIN_PERMISSION = 40

PERMISSION_NAMES: dict[int, str] = {
    0: "None",
    10: "Read",
    11: "Share Location",
    12: "Create",
    16: "Update",
    20: "Write",
    30: "Manage",
    40: "Admin",
}


@dataclass(frozen=True)
class TeamRosterResult:
    """Members fetched for a CalTopo team plus how they were retrieved."""

    members: list[dict[str, Any]]
    source: str  # "members" (admin, full emails) or "memberSummaries" (read+, local-part emails)
    viewer_permission: int | None = None
    team_title: str | None = None


class CalTopoClient:
    READ_PERMISSION = READ_PERMISSION
    ADMIN_PERMISSION = ADMIN_PERMISSION
    PERMISSION_NAMES = PERMISSION_NAMES

    def __init__(
        self,
        credential_id: str | None = None,
        credential_secret: str | None = None,
        *,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ):
        self.credential_id = credential_id or os.environ.get("CALTOPO_CREDENTIAL_ID", "")
        self.credential_secret = (
            credential_secret or os.environ.get("CALTOPO_CREDENTIAL_SECRET", "")
        )
        if not self.credential_id or not self.credential_secret:
            raise ValueError(
                "CalTopo credentials required: pass credential_id/credential_secret "
                "or set CALTOPO_CREDENTIAL_ID and CALTOPO_CREDENTIAL_SECRET"
            )
        self.timeout_ms = timeout_ms

    @staticmethod
    def sign(
        method: str,
        endpoint: str,
        expires: int,
        payload_string: str,
        credential_secret: str,
    ) -> str:
        """HMAC-SHA256 signature per CalTopo team API docs."""
        message = f"{method.upper()} {endpoint}\n{expires}\n{payload_string}"
        secret = base64.b64decode(credential_secret)
        digest = hmac.new(secret, message.encode(), "sha256").digest()
        return base64.b64encode(digest).decode()

    def request(
        self,
        method: str,
        endpoint: str,
        payload: dict[str, Any] | None = None,
        *,
        return_full_response: bool = False,
    ) -> Any:
        """
        Send a signed CalTopo API request.

        endpoint is the path only, e.g. /api/v1/acct/PJ04RF/since/0
        """
        if not endpoint.startswith("/"):
            endpoint = "/" + endpoint

        method = method.upper()
        payload_string = json.dumps(payload) if payload is not None else ""
        expires = int(time.time() * 1000) + self.timeout_ms
        signature = self.sign(
            method,
            endpoint,
            expires,
            payload_string,
            self.credential_secret,
        )

        params = {
            "id": self.credential_id,
            "expires": expires,
            "signature": signature,
        }

        url = BASE_URL + endpoint
        if method == "POST" and payload is not None:
            params["json"] = payload_string
            resp = requests.post(
                url,
                data=urlencode(params),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=60,
            )
        else:
            resp = requests.request(
                method,
                url,
                params=params,
                timeout=60,
            )

        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError:
            raise CalTopoAPIError(resp.status_code, resp.text) from None

        if not resp.text:
            return None

        body = resp.json()
        if isinstance(body, dict) and str(body.get("status", "")).lower() == "error":
            raise CalTopoAPIError(resp.status_code, resp.text)
        if return_full_response:
            return body
        return body.get("result")

    @staticmethod
    def flatten_geojson_item(item: Any) -> dict[str, Any]:
        """
        Flatten a GeoJSON-style item ({id, properties, ...}) into a plain dict.

        Matches CalTopo's web client isGeoJson() (`"properties" in item`), which
        handles both full GeoJSON Features and `/api/v0/group` items that omit
        `"type": "Feature"`.
        """
        if not isinstance(item, dict):
            raise CalTopoAPIError(0, f"Expected item dict, got {type(item)}")
        props = item.get("properties")
        if isinstance(props, dict):
            merged = dict(props)
            for key, value in item.items():
                if key in ("properties", "type", "geometry"):
                    continue
                if value is not None or key not in merged:
                    merged[key] = value
            return merged
        return item

    @classmethod
    def unwrap_collection(
        cls,
        response: Any,
    ) -> tuple[list[dict[str, Any]], str]:
        """
        Unwrap a CalTopo list/collection response, returning (items, shape_label).

        Matches CalTopo's web client getList(): supports GeoJSON FeatureCollection,
        result.list, or a direct result list.
        """
        if not isinstance(response, dict):
            raise CalTopoAPIError(0, f"Expected response dict, got {type(response)}")

        inner = response.get("result", response)
        if isinstance(inner, dict):
            if inner.get("type") == "FeatureCollection" and isinstance(
                inner.get("features"), list
            ):
                raw_items = inner["features"]
                shape = "result.FeatureCollection"
            elif isinstance(inner.get("list"), list):
                raw_items = inner["list"]
                shape = "result.list"
            else:
                raise CalTopoAPIError(
                    0,
                    f"Unexpected collection payload: {json.dumps(response)[:500]}",
                )
        elif isinstance(inner, list):
            raw_items = inner
            shape = "result[]"
        else:
            raise CalTopoAPIError(
                0,
                f"Unexpected collection payload: {json.dumps(response)[:500]}",
            )

        return [cls.flatten_geojson_item(item) for item in raw_items], shape

    def fetch_collection_with_shape(
        self,
        endpoint: str,
    ) -> tuple[list[dict[str, Any]], str]:
        """GET a v0/v1 list endpoint and return (flattened_items, container_shape)."""
        raw = self.request("GET", endpoint, return_full_response=True)
        return self.unwrap_collection(raw)

    # --- Official v1 API ---

    def get_account_data(
        self,
        team_id: str,
        since_ms: int = 0,
    ) -> dict[str, Any]:
        """GET /api/v1/acct/{team_id}/since/{timestamp}"""
        result = self.request("GET", f"/api/v1/acct/{team_id}/since/{since_ms}")
        if not isinstance(result, dict):
            raise CalTopoAPIError(0, f"Expected account dict, got {type(result)}")
        return result

    def get_map_data(self, map_id: str, since_ms: int = 0) -> dict[str, Any]:
        """GET /api/v1/map/{map_id}/since/{timestamp}"""
        result = self.request("GET", f"/api/v1/map/{map_id}/since/{since_ms}")
        if not isinstance(result, dict):
            raise CalTopoAPIError(0, f"Expected map dict, got {type(result)}")
        return result

    # --- Undocumented v1 / v0 API ---

    def query_account_names(self, account_ids: list[str]) -> dict[str, Any]:
        """
        POST /api/v1/accounts/queryNames

        Undocumented; resolves known 6-char account IDs to name metadata.
        """
        result = self.request(
            "POST",
            "/api/v1/accounts/queryNames",
            {"accountIds": list(account_ids)},
        )
        if not isinstance(result, dict):
            raise CalTopoAPIError(0, f"Expected queryNames dict, got {type(result)}")
        return result

    def get_groups(self) -> list[dict[str, Any]]:
        """
        GET /api/v0/group

        Undocumented; lists teams/subteams/workspaces visible to the credential,
        including the credential's numeric `permission` on each group.
        """
        items, _ = self.fetch_collection_with_shape("/api/v0/group")
        return items

    def get_team_info(self, team_id: str) -> dict[str, Any] | None:
        """Return the visible `/api/v0/group` entry for `team_id`, or None if absent."""
        needle = team_id.strip().upper()
        for group in self.get_groups():
            if str(group.get("id", "")).strip().upper() == needle:
                return group
        return None

    def get_team_permission(self, team_id: str) -> int | None:
        """Return our numeric CalTopo permission on `team_id` via `GET /api/v0/group`."""
        group = self.get_team_info(team_id)
        if not group:
            return None
        perm = group.get("permission")
        return perm if isinstance(perm, int) else None

    def get_group_member_summaries(self, team_id: str) -> list[dict[str, Any]]:
        """
        GET /api/v0/group/{team_id}/memberSummaries

        Undocumented; backs the read-only Your Data -> Team -> Details view
        available to any team member (Read / 10+). Returns `email` as local-part
        only (without `@domain`).
        """
        items, _ = self.fetch_collection_with_shape(
            f"/api/v0/group/{team_id}/memberSummaries"
        )
        return items

    def get_group_members(self, team_id: str) -> list[dict[str, Any]]:
        """
        GET /api/v0/group/{team_id}/members

        Undocumented; returns team member list with id, full email, fullName,
        permission. Requires Admin (40) permission on permanent teams.
        """
        items, _ = self.fetch_collection_with_shape(f"/api/v0/group/{team_id}/members")
        return items

    def get_team_roster(
        self,
        team_id: str,
        *,
        direct_only: bool = True,
    ) -> TeamRosterResult:
        """
        Fetch team members using the highest-detail endpoint allowed for our
        current permission level, without triggering 401/403 errors first.

        1. Checks `GET /api/v0/group` for our effective permission on `team_id`.
        2. Uses `/members` (full emails) only when `permission >= 40` (Admin).
        3. Uses `/memberSummaries` (username-only emails) for Read/Update/Write/Manage.
        """
        group = self.get_team_info(team_id)
        perm = group.get("permission") if isinstance(group, dict) else None
        viewer_perm = perm if isinstance(perm, int) else None
        team_title = (
            str(group["title"]).strip()
            if isinstance(group, dict) and group.get("title")
            else None
        )

        if viewer_perm is not None and viewer_perm >= self.ADMIN_PERMISSION:
            try:
                members = self.get_group_members(team_id)
                return TeamRosterResult(
                    members=members,
                    source="members",
                    viewer_permission=viewer_perm,
                    team_title=team_title,
                )
            except CalTopoAPIError as exc:
                if exc.status_code not in (401, 403):
                    raise

        summaries = self.get_group_member_summaries(team_id)
        if direct_only:
            summaries = [m for m in summaries if m.get("direct", True) is not False]
        return TeamRosterResult(
            members=summaries,
            source="memberSummaries",
            viewer_permission=viewer_perm,
            team_title=team_title,
        )

    def get_group_subteams(self, team_id: str) -> list[dict[str, Any]]:
        """GET /api/v0/group/{team_id}/subteams (undocumented)."""
        items, _ = self.fetch_collection_with_shape(
            f"/api/v0/group/{team_id}/subteams"
        )
        return items

    def get_group_collaborators(self, team_id: str) -> list[dict[str, Any]]:
        """GET /api/v0/group/{team_id}/collaborators (undocumented)."""
        items, _ = self.fetch_collection_with_shape(
            f"/api/v0/group/{team_id}/collaborators"
        )
        return items

    def get_group_linked_collaborators(self, team_id: str) -> list[dict[str, Any]]:
        """GET /api/v0/group/{team_id}/linkedCollaborators (undocumented)."""
        items, _ = self.fetch_collection_with_shape(
            f"/api/v0/group/{team_id}/linkedCollaborators"
        )
        return items

    @classmethod
    def permission_label(cls, permission: Any) -> str:
        """Format a numeric CalTopo permission code (e.g. '10 (Read)')."""
        if isinstance(permission, int):
            name = cls.PERMISSION_NAMES.get(permission)
            return f"{permission} ({name})" if name else str(permission)
        return str(permission)

    @staticmethod
    def member_email(member: dict[str, Any]) -> str:
        return (member.get("email") or "").strip().lower()

    @classmethod
    def member_email_local(cls, member: dict[str, Any]) -> str:
        """Return the email local-part (before '@'), lowercased."""
        email = cls.member_email(member)
        if not email:
            return ""
        return email.partition("@")[0].strip()

    @staticmethod
    def member_name(member: dict[str, Any]) -> str:
        return (member.get("fullName") or member.get("name") or "").strip()


class CalTopoAPIError(Exception):
    def __init__(self, status_code: int, body: str):
        self.status_code = status_code
        self.body = body
        super().__init__(f"CalTopo API {status_code}: {body[:500]}")
