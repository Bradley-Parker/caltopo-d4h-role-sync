"""
D4H named custom-field resolution, permission checking, and link merging.

Supports storing each member's immutable 6-character CalTopo account ID in a
D4H Team Manager Member custom field (`TEXT` or `TEXT_AREA`), configured via
``--d4h-field`` or ``D4H_CALTOPO_FIELD``:
- All-digits resolves directly by numeric custom field ID.
- Any other string resolves by case-insensitive exact title match across
  unarchived Member custom fields (scoped to the organisation and filtered
  ``--d4h-team`` when running in an organisation context).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from d4h_client import D4HAPIError, D4HClient

TEXT_COMPATIBLE_FIELD_TYPES = frozenset({"TEXT", "TEXT_AREA"})


@dataclass(frozen=True)
class D4HLinkField:
    """Resolved D4H custom field metadata plus effective credential access."""

    id: int
    title: str
    field_type: str
    restricted: str
    owner_type: str
    owner_id: str
    can_read: bool
    can_write: bool
    read_reason: str = ""
    write_reason: str = ""

    @property
    def is_restricted(self) -> bool:
        return self.restricted.upper() == "RESTRICTED"

    @property
    def access_label(self) -> str:
        if self.can_read and self.can_write:
            return "read-write"
        if self.can_read:
            return "read-only"
        return "no-access"


def normalize_caltopo_id(raw: Any) -> str:
    """Normalize a CalTopo account ID to trimmed uppercase, or empty string."""
    if not isinstance(raw, str):
        return ""
    return raw.strip().upper()


def extract_member_custom_field_value(member: dict[str, Any], field_id: int) -> str:
    """Read and normalize one custom field value from a normalized or raw D4H member."""
    if "customFieldValues" in member:
        items = member.get("customFieldValues")
    else:
        items = member.get("_custom_field_values")
    if not isinstance(items, list):
        return ""
    raw = D4HClient.extract_custom_field_value({"customFieldValues": items}, field_id)
    return normalize_caltopo_id(raw)


def _upsert_custom_field_entry(items: list[dict[str, Any]], field_id: int, value: str) -> None:
    target = str(field_id)
    for item in items:
        if not isinstance(item, dict):
            continue
        cf = item.get("customField")
        if isinstance(cf, dict) and cf.get("id") is not None and str(cf.get("id")) == target:
            item["value"] = value
            return
    items.append(
        {
            "customField": {"id": field_id, "resourceType": "CustomField"},
            "value": value,
        }
    )


def set_member_custom_field_in_memory(member: dict[str, Any], field_id: int, value: str) -> None:
    """Update a member dict's cached custom field values in place after a successful PATCH."""
    normalized = normalize_caltopo_id(value)
    updated_list_ids: set[int] = set()

    if not isinstance(member.get("_custom_field_values"), list):
        member["_custom_field_values"] = []
    _upsert_custom_field_entry(member["_custom_field_values"], field_id, normalized)
    updated_list_ids.add(id(member["_custom_field_values"]))

    raw_list = member.get("customFieldValues")
    if isinstance(raw_list, list) and id(raw_list) not in updated_list_ids:
        _upsert_custom_field_entry(raw_list, field_id, normalized)


def _owner_label(
    field: dict[str, Any],
    team_titles: dict[str, str] | None = None,
) -> str:
    owner = field.get("owner") or {}
    owner_type = str(owner.get("resourceType") or "Unknown")
    owner_id = str(owner.get("id") if owner.get("id") is not None else "?")
    if owner_type == "Team" and team_titles and owner_id in team_titles:
        return f"Team {owner_id} ({team_titles[owner_id]})"
    return f"{owner_type} {owner_id}"


def _validate_field_compatibility(field: dict[str, Any], *, field_label: str) -> None:
    target = str(field.get("targetResourceType") or "")
    if target != "Member":
        raise ValueError(
            f"D4H custom field {field_label} targets {target!r}, expected 'Member'."
        )
    if field.get("archivedAt") is not None:
        raise ValueError(f"D4H custom field {field_label} is archived.")
    field_type = str(field.get("type") or "")
    if field_type not in TEXT_COMPATIBLE_FIELD_TYPES:
        allowed = ", ".join(sorted(TEXT_COMPATIBLE_FIELD_TYPES))
        raise ValueError(
            f"D4H custom field {field_label} has unsupported type {field_type!r}; "
            f"expected one of: {allowed}."
        )


def inspect_field_permissions(
    d4h: D4HClient,
    field: dict[str, Any],
) -> tuple[bool, str, bool, str]:
    """
    Check effective Member read/write permissions for ``field`` via context whoami.

    Does not gate on ``EntityToCustomField.UPDATE``; relies on ``Member.UPDATE``
    (and ``Member.UPDATE_SECURE`` when ``RESTRICTED``) plus runtime HTTP 403 handling.
    """
    try:
        permissions = d4h.get_context_permissions()
    except D4HAPIError as exc:
        raise ValueError(
            f"Failed to check D4H permissions via context whoami: {exc}"
        ) from exc

    restricted = str(field.get("restricted") or "UNRESTRICTED").upper() == "RESTRICTED"

    can_read = D4HClient.has_permission(permissions, "Member", "READ")
    read_missing: list[str] = []
    if not can_read:
        read_missing.append("Member.READ")
    if restricted and not D4HClient.has_permission(permissions, "Member", "READ_SECURE"):
        can_read = False
        read_missing.append("Member.READ_SECURE")

    can_write = D4HClient.has_permission(permissions, "Member", "UPDATE")
    write_missing: list[str] = []
    if not can_write:
        write_missing.append("Member.UPDATE")
    if restricted and not D4HClient.has_permission(permissions, "Member", "UPDATE_SECURE"):
        can_write = False
        write_missing.append("Member.UPDATE_SECURE")

    suffix = " for RESTRICTED field" if restricted else ""
    read_reason = (
        f"missing D4H {' and '.join(read_missing)} permission{suffix}"
        if read_missing
        else ""
    )
    write_reason = (
        f"missing D4H {' and '.join(write_missing)} permission{suffix}"
        if write_missing
        else ""
    )
    return can_read, read_reason, can_write, write_reason


def resolve_d4h_link_field(
    d4h: D4HClient,
    field_spec: str,
    *,
    team_ids: set[str] | None = None,
    team_titles: dict[str, str] | None = None,
) -> D4HLinkField:
    """
    Resolve ``--d4h-field`` / ``D4H_CALTOPO_FIELD`` and inspect permissions.

    - All-digits resolves directly by numeric custom field ID.
    - Any other value matches case-insensitively on exact stripped ``title``
      among unarchived ``Member`` fields. In an ``organisation`` context with
      ``team_ids``, unrelated sibling teams' fields are excluded.
    """
    spec = (field_spec or "").strip()
    if not spec:
        raise ValueError("D4H custom field identifier cannot be empty.")

    chosen: dict[str, Any]
    if spec.isdigit():
        field_id = int(spec)
        if field_id <= 0:
            raise ValueError(f"D4H custom field ID must be positive, got {spec!r}.")
        try:
            chosen = d4h.get_custom_field(field_id)
        except D4HAPIError as exc:
            raise ValueError(
                f"Failed to load D4H custom field id={field_id}: {exc}"
            ) from exc
        label = f"{chosen.get('title')!r} (id={field_id})"
        _validate_field_compatibility(chosen, field_label=label)
    else:
        try:
            all_fields = d4h.list_custom_fields(
                target_resource_type="Member",
                archived=False,
            )
        except D4HAPIError as exc:
            raise ValueError(
                f"Failed to list D4H Member custom fields: {exc}"
            ) from exc

        scoped_fields = all_fields
        if getattr(d4h, "context", "") == "organisation" and team_ids:
            allowed_team_ids = {str(tid) for tid in team_ids}
            scoped_fields = []
            for field in all_fields:
                owner = field.get("owner") or {}
                owner_type = str(owner.get("resourceType") or "")
                owner_id = str(owner.get("id") if owner.get("id") is not None else "")
                if owner_type == "Organisation" or (
                    owner_type == "Team" and owner_id in allowed_team_ids
                ):
                    scoped_fields.append(field)

        needle = spec.lower()
        matches = [
            field
            for field in scoped_fields
            if (field.get("title") or "").strip().lower() == needle
        ]

        if not matches:
            available = [
                f"id={f.get('id')} {f.get('title')!r} ({_owner_label(f, team_titles)})"
                for f in scoped_fields
            ]
            available_suffix = (
                "\nAvailable unarchived Member custom fields in scope:\n  - "
                + "\n  - ".join(available)
                if available
                else ""
            )
            raise ValueError(
                f"No unarchived D4H Member custom field titled {spec!r} found."
                f"{available_suffix}"
            )

        if len(matches) > 1:
            details = "\n  - ".join(
                (
                    f"id={f.get('id')} title={f.get('title')!r} "
                    f"owner={_owner_label(f, team_titles)} "
                    f"type={f.get('type')} restricted={f.get('restricted')}"
                )
                for f in matches
            )
            raise ValueError(
                f"Multiple unarchived D4H Member custom fields match {spec!r}:\n"
                f"  - {details}\n"
                "Pass --d4h-field <id> (or set D4H_CALTOPO_FIELD=<id>) to deconflict."
            )

        chosen = matches[0]
        label = f"{chosen.get('title')!r} (id={chosen.get('id')})"
        _validate_field_compatibility(chosen, field_label=label)

    can_read, read_reason, can_write, write_reason = inspect_field_permissions(d4h, chosen)
    title = str(chosen.get("title") or "")
    fid = int(chosen["id"])
    if not can_read:
        raise ValueError(
            f"Cannot read D4H custom field {title!r} (id={fid}): {read_reason}"
        )

    owner = chosen.get("owner") or {}
    return D4HLinkField(
        id=fid,
        title=title,
        field_type=str(chosen.get("type") or ""),
        restricted=str(chosen.get("restricted") or "UNRESTRICTED"),
        owner_type=str(owner.get("resourceType") or ""),
        owner_id=str(owner.get("id") if owner.get("id") is not None else ""),
        can_read=can_read,
        can_write=can_write,
        read_reason=read_reason,
        write_reason=write_reason,
    )


def extract_d4h_member_links(
    roster: list[dict[str, Any]],
    field_id: int,
) -> dict[str, str]:
    """Build ``{d4h_id: CALTOPO_ID}`` from custom field values on the D4H roster."""
    links: dict[str, str] = {}
    for member in roster:
        d4h_id = str(member.get("_d4h_id") or member.get("id") or "")
        if not d4h_id:
            continue
        value = extract_member_custom_field_value(member, field_id)
        if value:
            links[d4h_id] = value
    return links


def merge_member_links(
    d4h_links: dict[str, str],
    json_links: dict[str, str],
) -> tuple[dict[str, str], dict[str, str]]:
    """
    Merge D4H custom-field links and JSON fallback links; D4H wins on conflict.

    A JSON entry is skipped when its ``d4h_id`` already has a D4H link OR when
    its ``caltopo_id`` is already claimed by any D4H link.

    Returns ``(merged_links, link_sources_by_d4h_id)``.
    """
    merged: dict[str, str] = {}
    sources: dict[str, str] = {}
    d4h_claimed_caltopo_ids: set[str] = set()

    for d4h_id, raw_ct_id in d4h_links.items():
        ct_id = normalize_caltopo_id(raw_ct_id)
        key = str(d4h_id)
        if not key or not ct_id:
            continue
        merged[key] = ct_id
        sources[key] = "d4h"
        d4h_claimed_caltopo_ids.add(ct_id)

    for d4h_id, raw_ct_id in json_links.items():
        ct_id = normalize_caltopo_id(raw_ct_id)
        key = str(d4h_id)
        if not key or not ct_id:
            continue
        if key in merged or ct_id in d4h_claimed_caltopo_ids:
            continue
        merged[key] = ct_id
        sources[key] = "json"

    return merged, sources
