"""
CalTopo team member audit against a D4H roster.

Purpose
-------
Find CalTopo team members who should not be there: anyone on the CalTopo team
who cannot be matched to a D4H member for the configured team.

D4H members count as a valid match when status is OPERATIONAL or NON_OPERATIONAL.
(OBSERVER and RETIRED do not satisfy the audit.)

We intentionally do *not* report D4H members missing from CalTopo. D4H is the
membership source of truth; this script only flags unexplained CalTopo accounts.

Data flow
---------
1. Fetch D4H roster: operational + non-operational (filtered by --d4h-team).
2. Check effective CalTopo permission via GET /api/v0/group:
   - Admin (40+)       -> GET /api/v0/group/{team_id}/members (full emails)
   - Read..Manage (<40)-> GET /api/v0/group/{team_id}/memberSummaries (email local-parts)
3. Walk each CalTopo member through one unified matching pipeline.

Matching (CalTopo -> D4H), in order
-----------------------------------
1. Stored link          audit_exceptions.json (and legacy member_links.json) map d4h_id -> caltopo_id.
2. Full email           case-insensitive exact match when CalTopo provides user@domain.
3. Email part + Name    email local-part (before '@') + loose name match (works with Read or Admin).
4. Name                 loose match on name variants (D4H "Last, First" vs CalTopo free text).
5. No match             extra_in_caltopo — primary outcome that needs operator action.

Exceptions (audit_exceptions.py + audit_exceptions.json ignore section) skip shared
accounts (keyed primarily by 6-char CalTopo account id) that legitimately exist in
CalTopo without a D4H roster row.

Guided mode (--guided)
----------------------
After the report, prompts for each row needing review. When the audit found a
probable name match, guided mode offers that D4H member as the default mapping
(press a or y, then accept). Operator can also:
  y  Enter a different D4H member id (validated via API); saved to links.
  i  Mark CalTopo account as ignore-only (service/shared account).
  n  Skip this row.
  q  Stop guided mode.

Exit codes
----------
0  no extra, ambiguous, or broken-link rows
1  one or more CalTopo members need review
2  configuration or API failure
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from audit_store import (
    DEFAULT_EXCEPTIONS_PATH,
    append_ignore_entry,
    append_tracked_link,
    find_unenforceable_email_ignores,
    is_audit_exception,
    load_exceptions_links,
    load_member_links,
    remove_tracked_links,
)
from caltopo_client import CalTopoAPIError, CalTopoClient
from d4h_client import D4HAPIError, D4HClient
from d4h_link_field import (
    D4HLinkField,
    extract_d4h_member_links,
    extract_member_custom_field_value,
    merge_member_links,
    normalize_caltopo_id,
    resolve_d4h_link_field,
    set_member_custom_field_in_memory,
)
from env_loader import load_env
from match_utils import name_match_keys

# Rows where a CalTopo member matched D4H; informational only.
MATCHED_STATUSES = frozenset(
    {
        "matched_email",
        "matched_email_local",
        "matched_link",
        "probable_name",
    }
)

# High-confidence matches eligible for --sync-links backfill into D4H.
# Explicitly excludes `probable_name` (requires operator confirmation in --guided).
SYNC_ELIGIBLE_STATUSES = frozenset(
    {
        "matched_email",
        "matched_email_local",
        "matched_link",
    }
)

# Rows that fail the audit and yield exit code 1.
REVIEW_STATUSES = frozenset({"extra_in_caltopo", "ambiguous", "broken_link"})

# D4H statuses that count as "on roster" for this audit.
ALLOWED_D4H_STATUSES = frozenset(
    {
        D4HClient.OPERATIONAL_STATUS,
        D4HClient.NON_OPERATIONAL_STATUS,
    }
)


@dataclass
class AuditRow:
    """One CalTopo member classified against the D4H roster."""

    status: str
    caltopo: dict[str, Any]
    d4h: dict[str, Any] | None = None
    d4h_candidates: list[dict[str, Any]] = field(default_factory=list)
    detail: str = ""
    link_source: str = ""


def reverse_member_links(links: dict[str, str]) -> dict[str, list[str]]:
    """
    Invert ``d4h_id -> caltopo_id`` for lookup while iterating CalTopo members.

    Maps normalized uppercase ``caltopo_id`` to a sorted list of distinct
    ``d4h_id`` strings so duplicate claims are surfaced as ``ambiguous``
    instead of silently overwriting one another.
    """
    grouped: dict[str, set[str]] = {}
    for d4h_id, raw_caltopo_id in links.items():
        ct_id = normalize_caltopo_id(raw_caltopo_id)
        key = str(d4h_id).strip()
        if not ct_id or not key:
            continue
        grouped.setdefault(ct_id, set()).add(key)
    return {ct_id: sorted(d4h_ids) for ct_id, d4h_ids in grouped.items()}


def filter_d4h_team(
    members: list[dict[str, Any]],
    team_filter: str,
) -> list[dict[str, Any]]:
    """Keep members whose Team title contains team_filter (case-insensitive)."""
    needle = team_filter.strip().lower()
    if not needle:
        return members
    return [
        m
        for m in members
        if needle in (m.get("Team") or "").lower()
    ]


def build_d4h_audit_roster(
    client: D4HClient,
    team_filter: str,
) -> list[dict[str, Any]]:
    """
    Build the D4H side of the audit: operational + non-operational members.

    Uses D4HClient list/normalize helpers only (no changes to the shared client).
    Operational members still respect the same join-date filter as get_operational_members().
    """
    from datetime import date

    today = date.today()
    raw_members: dict[str, dict[str, Any]] = {}

    operational = client.list_members(status=client.OPERATIONAL_STATUS)
    operational = [
        row
        for row in operational
        if client._parse_starts_at(row.get("startsAt")) is None
        or client._parse_starts_at(row.get("startsAt")) < today
    ]
    for row in operational:
        raw_members[str(row["id"])] = row

    for row in client.list_members(status=client.NON_OPERATIONAL_STATUS):
        raw_members[str(row["id"])] = row

    team_ids = sorted(
        {
            (row.get("owner") or {}).get("id")
            for row in raw_members.values()
            if (row.get("owner") or {}).get("id") is not None
        }
    )
    team_titles = client.get_team_id_to_title(team_ids)

    roster: list[dict[str, Any]] = []
    for row in raw_members.values():
        normalized = client._normalize_member_for_sync(
            row,
            client.EXCLUDED_TEAMS,
            team_titles,
        )
        if not normalized:
            continue
        normalized["_d4h_status"] = row.get("status")
        normalized["_custom_field_values"] = row.get("customFieldValues") or []
        roster.append(normalized)

    return filter_d4h_team(roster, team_filter)


def email_local_part(email: str) -> str:
    """
    Extract the lowercase email username (local-part before '@').

    Admin `/members` returns full addresses (e.g. `jane.doe@example.org`), while
    Read+ `/memberSummaries` strips the domain and returns only `jane.doe`.
    Normalizing both down to the local-part lets both endpoints share one pipeline.
    """
    raw = (email or "").strip().lower()
    if not raw:
        return ""
    return raw.partition("@")[0].strip()


def index_d4h_roster(
    members: list[dict[str, Any]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
]:
    """
    Build lookup indexes over the normalized D4H roster.

    Returns `(by_id, by_email, by_email_local, by_name_key)`:
    - `by_id`: direct lookup for Tier 1 operator-confirmed links (`d4h_id -> caltopo_id`).
    - `by_email`: full `user@domain` lookup for Tier 2a exact email matching.
    - `by_email_local`: username-only (before `@`) lookup for Tier 2b and Tier 4 hints.
    - `by_name_key`: loose normalized name variants (including flipped forms so
      D4H `"Doe, Jane"` matches CalTopo `"Jane Doe"`) for Tier 2b and Tier 3.
    """
    by_id: dict[str, dict[str, Any]] = {}
    by_email: dict[str, list[dict[str, Any]]] = {}
    by_email_local: dict[str, list[dict[str, Any]]] = {}
    by_name_key: dict[str, list[dict[str, Any]]] = {}

    for member in members:
        d4h_id = str(member.get("_d4h_id") or member.get("id") or "")
        if d4h_id:
            by_id[d4h_id] = member

        email = (member.get("Email") or "").strip().lower()
        if email:
            by_email.setdefault(email, []).append(member)
            # Also index the prefix before '@' so domain-less CalTopo usernames
            # (or mismatched email domains) can still be correlated in Tier 2b/4.
            local = email_local_part(email)
            if local:
                by_email_local.setdefault(local, []).append(member)

        name = member.get("Name") or ""
        for key in name_match_keys(name):
            by_name_key.setdefault(key, []).append(member)

    return by_id, by_email, by_email_local, by_name_key


def dedupe_d4h_by_id(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate D4H hits that share the same member id."""
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for member in candidates:
        member_id = str(member.get("_d4h_id") or member.get("id") or "")
        if not member_id or member_id in seen:
            continue
        seen.add(member_id)
        unique.append(member)
    return unique


def find_d4h_name_candidates(
    caltopo_name: str,
    by_name_key: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """All D4H roster rows whose name keys overlap with this CalTopo display name."""
    candidates: list[dict[str, Any]] = []
    for key in name_match_keys(caltopo_name):
        candidates.extend(by_name_key.get(key, []))
    return dedupe_d4h_by_id(candidates)


def classify_caltopo_member(
    caltopo: dict[str, Any],
    *,
    d4h_by_id: dict[str, dict[str, Any]],
    d4h_by_email: dict[str, list[dict[str, Any]]],
    d4h_by_email_local: dict[str, list[dict[str, Any]]] | None = None,
    d4h_by_name_key: dict[str, list[dict[str, Any]]],
    links_by_caltopo_id: dict[str, str | list[str]],
    link_sources_by_d4h_id: dict[str, str] | None = None,
) -> AuditRow:
    """
    Decide how one CalTopo member relates to the D4H roster.

    Runs the exact same tiered pipeline whether CalTopo supplied full `user@domain`
    emails (Admin `/members`) or domain-stripped usernames (Read+ `/memberSummaries`):
      1. Stored link           -> `matched_link`, `broken_link`, or `ambiguous`
      2a. Exact full email     -> `matched_email` (only when '@' is present)
      2b. Email local + name   -> `matched_email_local` (two-factor signal)
      3. Loose name only       -> `probable_name` (human confirmation suggested)
      4. No safe match         -> `extra_in_caltopo` (with prefix candidates, if any)

    At any automated tier, multiple distinct D4H matches are reported as `ambiguous`
    rather than guessing.
    """
    caltopo_id = (caltopo.get("id") or "").strip()
    caltopo_id_key = normalize_caltopo_id(caltopo_id)
    caltopo_name = CalTopoClient.member_name(caltopo)
    caltopo_email = CalTopoClient.member_email(caltopo)
    caltopo_local = CalTopoClient.member_email_local(caltopo)

    # Tier 1: Explicit operator-confirmed link (D4H custom field and/or
    # `audit_exceptions.json` / legacy `member_links.json`). Always takes
    # precedence over heuristic matching.
    # If two D4H members claim the same CalTopo ID, flag as `ambiguous`.
    # If the linked D4H member is no longer on the filtered roster (e.g. retired),
    # surface `broken_link` loudly instead of silently falling through to Tiers 2-4.
    link_hits: list[str] = []
    if caltopo_id:
        raw_hits: list[Any] = []
        if caltopo_id in links_by_caltopo_id:
            val = links_by_caltopo_id[caltopo_id]
            raw_hits.extend(val if isinstance(val, list) else [val])
        if caltopo_id_key and caltopo_id_key != caltopo_id and caltopo_id_key in links_by_caltopo_id:
            val = links_by_caltopo_id[caltopo_id_key]
            raw_hits.extend(val if isinstance(val, list) else [val])
        link_hits = sorted({str(x).strip() for x in raw_hits if str(x).strip()})

    if len(link_hits) > 1:
        candidates = [d4h_by_id[i] for i in link_hits if i in d4h_by_id]
        return AuditRow(
            status="ambiguous",
            caltopo=caltopo,
            d4h_candidates=candidates,
            detail=(
                f"multiple D4H members claim CalTopo {caltopo_id_key or caltopo_id}: "
                f"{', '.join(link_hits)}"
            ),
        )
    if len(link_hits) == 1:
        d4h_id = link_hits[0]
        source = (link_sources_by_d4h_id or {}).get(d4h_id, "json")
        d4h = d4h_by_id.get(d4h_id)
        if d4h:
            detail = (
                f"D4H custom field link d4h_id {d4h_id}"
                if source == "d4h"
                else f"stored link d4h_id {d4h_id}"
            )
            return AuditRow(
                status="matched_link",
                caltopo=caltopo,
                d4h=d4h,
                detail=detail,
                link_source=source,
            )
        return AuditRow(
            status="broken_link",
            caltopo=caltopo,
            detail=(
                f"stored link maps CalTopo {caltopo_id} to D4H {d4h_id}, "
                "but that D4H member is not on the filtered roster"
            ),
            link_source=source,
        )

    # Tier 2a: Exact full-email match (`user@domain`).
    # Strongest automated signal when available (Admin `/members`). Automatically
    # skipped when `/memberSummaries` omits the domain part.
    if "@" in caltopo_email:
        email_hits = dedupe_d4h_by_id(d4h_by_email.get(caltopo_email, []))
        if len(email_hits) == 1:
            return AuditRow(
                status="matched_email",
                caltopo=caltopo,
                d4h=email_hits[0],
            )
        if len(email_hits) > 1:
            return AuditRow(
                status="ambiguous",
                caltopo=caltopo,
                d4h_candidates=email_hits,
                detail="multiple D4H roster members share this email",
            )

    # Pre-compute name and email local-part candidates once for reuse across Tiers 2b-4.
    name_hits = find_d4h_name_candidates(caltopo_name, d4h_by_name_key)

    # Build the local-part index lazily if a caller passed only `d4h_by_email`.
    if d4h_by_email_local is None:
        d4h_by_email_local = {}
        for full_addr, rows in d4h_by_email.items():
            loc = email_local_part(full_addr)
            if loc:
                d4h_by_email_local.setdefault(loc, []).extend(rows)

    local_hits = (
        dedupe_d4h_by_id(d4h_by_email_local.get(caltopo_local, []))
        if caltopo_local
        else []
    )

    # Tier 2b: Email local-part + loose name match (two-factor confirmation).
    # We do NOT auto-match on a bare username alone because generic prefixes can
    # collide across domains. Requiring both the local-part (e.g. `jane.doe`) and
    # a loose display-name match (`"Jane Doe"` <-> `"Doe, Jane"`) safely handles:
    #   - domain-stripped rows from Read+ `/memberSummaries`, and
    #   - same-handle personal vs. org addresses (e.g. `jane.doe@gmail.com` vs
    #     `jane.doe@example.org`) under Admin `/members`.
    if local_hits and name_hits:
        name_hit_ids = {
            str(m.get("_d4h_id") or m.get("id") or "") for m in name_hits
        }
        # Intersect local-part hits with name hits by D4H member id.
        combined_hits = [
            m
            for m in local_hits
            if str(m.get("_d4h_id") or m.get("id") or "") in name_hit_ids
        ]
        if len(combined_hits) == 1:
            return AuditRow(
                status="matched_email_local",
                caltopo=caltopo,
                d4h=combined_hits[0],
                detail=f"email username {caltopo_local!r} + name match",
            )
        if len(combined_hits) > 1:
            return AuditRow(
                status="ambiguous",
                caltopo=caltopo,
                d4h_candidates=combined_hits,
                detail="multiple D4H roster members match this email username and name",
            )

    # Tier 3: Name-only fallback (e.g. private-relay or mismatched personal email,
    # where the display name still lines up with D4H). Treated as `probable_name`
    # so an operator can confirm and persist a permanent Tier 1 link via `--guided`.
    if len(name_hits) == 1:
        return AuditRow(
            status="probable_name",
            caltopo=caltopo,
            d4h=name_hits[0],
            detail="name-only match - confirm with --guided or edit audit_exceptions.json",
        )
    if len(name_hits) > 1:
        return AuditRow(
            status="ambiguous",
            caltopo=caltopo,
            d4h_candidates=name_hits,
            detail="multiple D4H roster name matches",
        )

    # Tier 4: Unmatched (`extra_in_caltopo`).
    # If the email username matched a D4H prefix without a matching display name
    # (for example a nickname paired with a recognizable handle), keep it flagged
    # for safety rather than auto-accepting, and attach the candidate(s) as hints.
    if local_hits:
        return AuditRow(
            status="extra_in_caltopo",
            caltopo=caltopo,
            d4h_candidates=local_hits,
            detail=(
                f"email username {caltopo_local!r} matches D4H email prefix, "
                "but display name did not match"
            ),
        )

    return AuditRow(status="extra_in_caltopo", caltopo=caltopo)


def audit_caltopo_members(
    d4h_roster: list[dict[str, Any]],
    caltopo_members: list[dict[str, Any]],
    links: dict[str, str],
    *,
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
    link_sources_by_d4h_id: dict[str, str] | None = None,
) -> list[AuditRow]:
    """
    Classify every CalTopo team member against the D4H roster.

    Iteration is CalTopo-centric: we only emit rows for CalTopo accounts.
    """
    d4h_by_id, d4h_by_email, d4h_by_email_local, d4h_by_name_key = index_d4h_roster(
        d4h_roster
    )
    links_by_caltopo_id = reverse_member_links(links)
    rows: list[AuditRow] = []

    for caltopo in caltopo_members:
        if is_audit_exception(caltopo, exceptions_path=exceptions_path):
            rows.append(AuditRow(status="exception", caltopo=caltopo))
            continue

        rows.append(
            classify_caltopo_member(
                caltopo,
                d4h_by_id=d4h_by_id,
                d4h_by_email=d4h_by_email,
                d4h_by_email_local=d4h_by_email_local,
                d4h_by_name_key=d4h_by_name_key,
                links_by_caltopo_id=links_by_caltopo_id,
                link_sources_by_d4h_id=link_sources_by_d4h_id,
            )
        )

    return rows


def format_d4h_member(member: dict[str, Any]) -> str:
    status = member.get("_d4h_status")
    status_suffix = f" status={status}" if status else ""
    return (
        f"D4H {member.get('_d4h_id') or member.get('id')}: "
        f"{member.get('Name')} <{member.get('Email')}>{status_suffix}"
    )


def format_caltopo_member(member: dict[str, Any]) -> str:
    perm = CalTopoClient.permission_label(member.get("permission"))
    return (
        f"CalTopo {member.get('id')}: "
        f"{member.get('fullName')} <{member.get('email')}> "
        f"permission={perm}"
    )


def format_member_line(row: AuditRow) -> str:
    parts = [format_caltopo_member(row.caltopo)]
    if row.d4h:
        parts.append(format_d4h_member(row.d4h))
    return "  " + " | ".join(parts)


def print_section(title: str, rows: list[AuditRow]) -> None:
    print(f"\n{title} ({len(rows)})")
    if not rows:
        print("  (none)")
        return
    for row in rows:
        print(format_member_line(row))
        if row.detail:
            print(f"    {row.detail}")
        for candidate in row.d4h_candidates:
            print(f"    candidate: {format_d4h_member(candidate)}")


def summarize(rows: list[AuditRow]) -> dict[str, list[AuditRow]]:
    buckets: dict[str, list[AuditRow]] = {}
    for row in rows:
        buckets.setdefault(row.status, []).append(row)
    return buckets


def print_audit_report(
    *,
    d4h_team: str,
    d4h_roster_size: int,
    caltopo_team_id: str,
    caltopo_size: int,
    links_count: int,
    buckets: dict[str, list[AuditRow]],
    caltopo_team_title: str | None = None,
    caltopo_source: str | None = None,
    caltopo_viewer_permission: int | None = None,
    exceptions_path: Path | None = None,
    exceptions_loaded: bool = True,
    link_field: D4HLinkField | None = None,
    d4h_links_count: int = 0,
    json_links_count: int = 0,
) -> None:
    print("=== CalTopo member audit (vs D4H operational + non-operational roster) ===")
    print(
        f"D4H team filter: {d4h_team!r} -> {d4h_roster_size} members "
        "(OPERATIONAL or NON_OPERATIONAL)"
    )
    if link_field is not None:
        print(
            f"D4H link field: {link_field.title!r} (id={link_field.id}, "
            f"type={link_field.field_type}, restricted={link_field.restricted}, "
            f"access: {link_field.access_label})"
        )
        if not link_field.can_write and link_field.write_reason:
            print(f"  (read-only: {link_field.write_reason})")
    title_part = f" ({caltopo_team_title!r})" if caltopo_team_title else ""
    meta_parts: list[str] = []
    if caltopo_viewer_permission is not None:
        meta_parts.append(
            f"access: {CalTopoClient.permission_label(caltopo_viewer_permission)}"
        )
    if caltopo_source:
        meta_parts.append(f"source: {caltopo_source}")
    meta_suffix = f" [{', '.join(meta_parts)}]" if meta_parts else ""
    print(
        f"CalTopo team: {caltopo_team_id}{title_part} -> "
        f"{caltopo_size} members{meta_suffix}"
    )
    if exceptions_path is not None:
        if exceptions_loaded:
            print(f"Exceptions file: {exceptions_path} (loaded)")
        else:
            print(
                f"Exceptions file: {exceptions_path} (MISSING — running with empty "
                "links/ignores; more members may show as unmatched / extra_in_caltopo)"
            )
    if link_field is not None:
        print(
            f"Stored links: {links_count} "
            f"(d4h={d4h_links_count}, json_fallback={json_links_count})"
        )
    else:
        print(f"Stored links: {links_count}")

    print_section("Extra in CalTopo (not on D4H roster)", buckets.get("extra_in_caltopo", []))
    print_section("Ambiguous match", buckets.get("ambiguous", []))
    print_section("Broken stored link", buckets.get("broken_link", []))
    print_section("Matched by email", buckets.get("matched_email", []))
    print_section(
        "Matched by email username + name",
        buckets.get("matched_email_local", []),
    )
    print_section("Matched by stored link", buckets.get("matched_link", []))
    print_section(
        "Probable name match (confirm via --guided)",
        buckets.get("probable_name", []),
    )
    print_section("Exceptions (ignored)", buckets.get("exception", []))

    matched = sum(len(buckets.get(status, [])) for status in MATCHED_STATUSES)
    review = sum(len(buckets.get(status, [])) for status in REVIEW_STATUSES)
    print(
        f"\nSummary: {matched} CalTopo members explained, "
        f"{review} need review, "
        f"{len(buckets.get('exception', []))} exceptions"
    )


@dataclass(frozen=True)
class SyncLinkAction:
    """One planned action for ``--sync-links``."""

    action: str  # "write" | "prune_only" | "skip_conflict"
    d4h_id: str
    d4h_name: str
    caltopo_id: str
    caltopo_name: str
    match_status: str
    existing_value: str = ""
    prune_from_json: bool = False
    reason: str = ""


def plan_sync_links(
    rows: list[AuditRow],
    *,
    link_field: D4HLinkField,
    exceptions_links: dict[str, str],
) -> list[SyncLinkAction]:
    """
    Build the list of D4H custom-field writes, JSON prunes, and conflicts.

    Eligible statuses are ``matched_email``, ``matched_email_local``, and
    ``matched_link`` (never ``probable_name``). Never overwrites a different
    existing non-empty value, and skips any D4H member targeted by two
    different CalTopo IDs in the same run.
    """
    exc_ids = {str(k).strip() for k in exceptions_links}

    # First pass: detect multiple distinct CalTopo IDs targeting the same D4H member.
    caltopo_ids_by_d4h: dict[str, set[str]] = {}
    for row in rows:
        if row.status not in SYNC_ELIGIBLE_STATUSES or not row.d4h:
            continue
        d4h_id = str(row.d4h.get("_d4h_id") or row.d4h.get("id") or "").strip()
        ct_id = normalize_caltopo_id(row.caltopo.get("id"))
        if d4h_id and ct_id:
            caltopo_ids_by_d4h.setdefault(d4h_id, set()).add(ct_id)

    actions: list[SyncLinkAction] = []
    seen_writes: set[tuple[str, str]] = set()
    for row in rows:
        if row.status not in SYNC_ELIGIBLE_STATUSES or not row.d4h:
            continue
        d4h_id = str(row.d4h.get("_d4h_id") or row.d4h.get("id") or "").strip()
        ct_id = normalize_caltopo_id(row.caltopo.get("id"))
        if not d4h_id or not ct_id:
            continue
        pair = (d4h_id, ct_id)
        if pair in seen_writes:
            continue
        seen_writes.add(pair)

        d4h_name = str(row.d4h.get("Name") or "")
        ct_name = CalTopoClient.member_name(row.caltopo)
        existing = extract_member_custom_field_value(row.d4h, link_field.id)
        in_exc_json = d4h_id in exc_ids

        targeted = caltopo_ids_by_d4h.get(d4h_id, set())
        if len(targeted) > 1:
            actions.append(
                SyncLinkAction(
                    action="skip_conflict",
                    d4h_id=d4h_id,
                    d4h_name=d4h_name,
                    caltopo_id=ct_id,
                    caltopo_name=ct_name,
                    match_status=row.status,
                    existing_value=existing,
                    reason=(
                        f"multiple CalTopo accounts match D4H {d4h_id}: "
                        f"{', '.join(sorted(targeted))}"
                    ),
                )
            )
            continue

        if existing == ct_id:
            if in_exc_json:
                actions.append(
                    SyncLinkAction(
                        action="prune_only",
                        d4h_id=d4h_id,
                        d4h_name=d4h_name,
                        caltopo_id=ct_id,
                        caltopo_name=ct_name,
                        match_status=row.status,
                        existing_value=existing,
                        prune_from_json=True,
                        reason="already in D4H custom field",
                    )
                )
            continue

        if existing:
            actions.append(
                SyncLinkAction(
                    action="skip_conflict",
                    d4h_id=d4h_id,
                    d4h_name=d4h_name,
                    caltopo_id=ct_id,
                    caltopo_name=ct_name,
                    match_status=row.status,
                    existing_value=existing,
                    reason=(
                        f"D4H field already holds {existing!r} "
                        f"(refusing to overwrite with {ct_id!r})"
                    ),
                )
            )
            continue

        actions.append(
            SyncLinkAction(
                action="write",
                d4h_id=d4h_id,
                d4h_name=d4h_name,
                caltopo_id=ct_id,
                caltopo_name=ct_name,
                match_status=row.status,
                prune_from_json=in_exc_json,
                reason=f"from {row.status}",
            )
        )

    return actions


def execute_sync_links(
    actions: list[SyncLinkAction],
    *,
    d4h_client: D4HClient,
    link_field: D4HLinkField,
    d4h_roster_by_id: dict[str, dict[str, Any]],
    exceptions_path: Path,
    dry_run: bool = False,
) -> tuple[int, int, int, int]:
    """
    Execute (or preview with ``dry_run=True``) planned D4H link sync actions.

    Returns ``(written_count, pruned_count, conflict_count, error_count)``.
    """
    mode_tag = " [DRY RUN]" if dry_run else ""
    print(
        f"\n=== Sync links to D4H ({link_field.title!r}, id={link_field.id}){mode_tag} ==="
    )
    if not actions:
        print("  Nothing to sync (all eligible links are already up to date).")
        return 0, 0, 0, 0

    written = 0
    conflicts = 0
    errors = 0
    to_prune: list[str] = []

    for action in actions:
        label = (
            f"D4H {action.d4h_id} ({action.d4h_name}) <- "
            f"CalTopo {action.caltopo_id} ({action.caltopo_name}) [{action.match_status}]"
        )
        if action.action == "skip_conflict":
            conflicts += 1
            print(f"  WARNING (conflict, skipped): {label}: {action.reason}")
            continue

        if action.action == "prune_only":
            if dry_run:
                print(f"  Would prune migrated link from {exceptions_path}: {label}")
            to_prune.append(action.d4h_id)
            continue

        if dry_run:
            suffix = (
                f" (and prune from {exceptions_path})" if action.prune_from_json else ""
            )
            print(f"  Would write: {label}{suffix}")
            written += 1
            if action.prune_from_json:
                to_prune.append(action.d4h_id)
            continue

        try:
            d4h_client.set_member_custom_field(
                action.d4h_id,
                link_field.id,
                action.caltopo_id,
            )
        except D4HAPIError as exc:
            errors += 1
            if getattr(exc, "status_code", None) == 403:
                print(
                    f"  ERROR (HTTP 403 permission denied, not written or pruned): "
                    f"{label}: {exc}"
                )
            else:
                print(f"  ERROR (not written or pruned): {label}: {exc}")
            continue

        roster_member = d4h_roster_by_id.get(action.d4h_id)
        if roster_member is not None:
            set_member_custom_field_in_memory(
                roster_member,
                link_field.id,
                action.caltopo_id,
            )
        written += 1
        print(f"  Wrote: {label}")
        if action.prune_from_json:
            to_prune.append(action.d4h_id)

    pruned = 0
    if dry_run:
        pruned = len(set(to_prune))
        print(
            f"Summary [DRY RUN]: {written} would write, "
            f"{pruned} would prune from {exceptions_path}, "
            f"{conflicts} conflicts skipped"
        )
    else:
        if to_prune:
            removed = remove_tracked_links(to_prune, exceptions_path=exceptions_path)
            pruned = len(removed)
            if removed:
                print(
                    f"  Pruned {pruned} migrated link(s) from {exceptions_path}: "
                    f"{', '.join(removed)}"
                )
        print(
            f"Summary: {written} written, {pruned} pruned from {exceptions_path}, "
            f"{conflicts} conflicts skipped, {errors} errors"
        )

    return written, pruned, conflicts, errors


def fetch_d4h_member_raw(client: D4HClient, d4h_id: str) -> dict[str, Any]:
    """Load one D4H member by id; raises ValueError when id is invalid."""
    d4h_id = d4h_id.strip()
    if not d4h_id.isdigit():
        raise ValueError("D4H member id must be numeric")
    try:
        return client.get_member(d4h_id)
    except D4HAPIError as exc:
        raise ValueError(f"D4H API rejected id {d4h_id}: {exc}") from exc


def validate_d4h_member_for_tracking(
    client: D4HClient,
    d4h_id: str,
    *,
    team_filter: str,
) -> tuple[dict[str, Any], str | None]:
    """
    Validate a D4H id for guided linking.

    Returns (raw_member, warning_message). Raises ValueError when unusable.
    """
    member = fetch_d4h_member_raw(client, d4h_id)
    status = member.get("status")
    if status not in ALLOWED_D4H_STATUSES:
        raise ValueError(
            f"Member {d4h_id} has status {status!r}; "
            f"expected one of {sorted(ALLOWED_D4H_STATUSES)}"
        )

    warning: str | None = None
    owner = member.get("owner") or {}
    if owner.get("resourceType") == "Team":
        team_id = str(owner.get("id", ""))
        team_titles = client.get_team_id_to_title([team_id])
        team_name = team_titles.get(team_id, team_id)
        needle = team_filter.strip().lower()
        if needle and needle not in team_name.lower():
            warning = (
                f"Member team {team_name!r} does not match filter {team_filter!r}"
            )

    return member, warning


def prompt_yes_no(message: str, *, default: bool | None = None) -> bool:
    suffix = " [y/n]: "
    if default is True:
        suffix = " [Y/n]: "
    elif default is False:
        suffix = " [y/N]: "

    while True:
        answer = input(message + suffix).strip().lower()
        if not answer and default is not None:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please enter y or n.")


def probable_d4h_match(row: AuditRow) -> dict[str, Any] | None:
    """Return the single D4H roster row from a probable_name audit match, if any."""
    if row.status == "probable_name" and row.d4h:
        return row.d4h
    return None


def confirm_and_save_link(
    row: AuditRow,
    d4h_id: str,
    *,
    d4h_client: D4HClient,
    team_filter: str,
    exceptions_path: Path,
    link_field: D4HLinkField | None = None,
    d4h_roster_by_id: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """
    Validate a D4H id and persist the link to the D4H custom field (when configured)
    or to audit_exceptions.json (when D4H custom field mode is not active).

    When ``link_field`` is configured and read-only (or PATCH returns HTTP 403),
    refuses to write and never falls back to JSON. Returns True when a link was saved.
    """
    if link_field is not None and not link_field.can_write:
        print(
            f"Cannot save link to D4H custom field {link_field.title!r} "
            f"(id={link_field.id}): {link_field.write_reason}. "
            "Refusing to fall back to JSON."
        )
        return False

    try:
        member, warning = validate_d4h_member_for_tracking(
            d4h_client,
            d4h_id,
            team_filter=team_filter,
        )
    except ValueError as exc:
        print(f"Invalid: {exc}")
        return False

    email_obj = member.get("email") or {}
    email = email_obj.get("value") if isinstance(email_obj, dict) else email_obj
    print(
        f"Found D4H {member.get('id')}: {member.get('name')} "
        f"<{email}> status={member.get('status')}"
    )
    if warning:
        print(f"Warning: {warning}")
        if not prompt_yes_no("Use this member anyway?", default=False):
            return False

    resolved_d4h_id = str(member.get("id"))
    if link_field is not None:
        caltopo_id = normalize_caltopo_id(row.caltopo.get("id"))
        existing = extract_member_custom_field_value(member, link_field.id)
        if existing and existing == caltopo_id:
            print(
                f"Already linked: D4H {resolved_d4h_id} field {link_field.title!r} "
                f"already holds {caltopo_id}."
            )
            return False
        if existing and existing != caltopo_id:
            print(
                f"Warning: D4H {resolved_d4h_id} field {link_field.title!r} "
                f"already holds {existing!r}."
            )
            if not prompt_yes_no(
                f"Overwrite existing D4H {link_field.title!r} value "
                f"{existing!r} with {caltopo_id!r}?",
                default=False,
            ):
                return False
        if not prompt_yes_no(
            f"Save CalTopo {caltopo_id} to D4H field "
            f"{link_field.title!r} (id={link_field.id})?",
            default=True,
        ):
            return False
        try:
            d4h_client.set_member_custom_field(
                resolved_d4h_id,
                link_field.id,
                caltopo_id,
            )
        except D4HAPIError as exc:
            if getattr(exc, "status_code", None) == 403:
                print(
                    f"Permission denied (HTTP 403) writing D4H field "
                    f"{link_field.title!r} (id={link_field.id}): {exc}. "
                    "Refusing to fall back to JSON."
                )
            else:
                print(
                    f"Failed to write D4H field {link_field.title!r} "
                    f"(id={link_field.id}): {exc}. Refusing to fall back to JSON."
                )
            return False
        if d4h_roster_by_id is not None and resolved_d4h_id in d4h_roster_by_id:
            set_member_custom_field_in_memory(
                d4h_roster_by_id[resolved_d4h_id],
                link_field.id,
                caltopo_id,
            )
        print(
            f"Saved D4H {resolved_d4h_id} field {link_field.title!r} "
            f"(id={link_field.id}) = {caltopo_id}"
        )
        return True

    if not prompt_yes_no("Save link to audit_exceptions.json?", default=True):
        return False

    note = input("Optional note: ").strip()
    caltopo_id = str(row.caltopo.get("id"))
    append_tracked_link(
        resolved_d4h_id,
        caltopo_id,
        note=note,
        exceptions_path=exceptions_path,
    )
    print(f"Saved link D4H {resolved_d4h_id} -> CalTopo {caltopo_id}")
    return True


def run_guided_mode(
    review_rows: list[AuditRow],
    *,
    d4h_client: D4HClient,
    team_filter: str,
    exceptions_path: Path,
    link_field: D4HLinkField | None = None,
    d4h_roster_by_id: dict[str, dict[str, Any]] | None = None,
    exceptions_loaded: bool = True,
) -> bool:
    """
    Walk review rows interactively. Returns True when any link or ignore changed.
    """
    if not review_rows:
        print("\nGuided mode: nothing to review.")
        return False

    print("\n=== Guided mode ===")
    if link_field is not None and not link_field.can_write:
        print(
            f"Warning: D4H custom field {link_field.title!r} (id={link_field.id}) "
            f"is read-only ({link_field.write_reason}). "
            "Link saving ([a]/[y]) is disabled and will NOT fall back to JSON."
        )
    print(
        "For each CalTopo member: [a] accept probable name match  "
        "[y] enter D4H id  [i] ignore  [n] skip  [q] quit"
    )
    changed = False

    for row in review_rows:
        print(f"\n{format_member_line(row)}")
        if row.detail:
            print(f"  {row.detail}")
        for candidate in row.d4h_candidates:
            print(f"  candidate: {format_d4h_member(candidate)}")

        suggestion = probable_d4h_match(row)
        if suggestion:
            print(f"  suggested: {format_d4h_member(suggestion).strip()}")

        while True:
            if suggestion:
                prompt = "Action [a/y/i/n/q]: "
            else:
                prompt = "Action [y/i/n/q]: "
            choice = input(prompt).strip().lower()
            if choice in {"n", ""}:
                break
            if choice == "q":
                return changed
            if choice == "i":
                if not exceptions_loaded:
                    print(
                        f"Cannot save ignore entry: exceptions file does not exist "
                        f"at {exceptions_path}. Pass --exceptions PATH pointing to "
                        "an existing JSON file."
                    )
                    continue
                note = input("Optional note: ").strip()
                append_ignore_entry(row.caltopo, note=note, exceptions_path=exceptions_path)
                print(f"Saved ignore entry to {exceptions_path}")
                changed = True
                break
            if choice == "a":
                if not suggestion:
                    print("No probable name suggestion for this row.")
                    continue
                if link_field is not None and not link_field.can_write:
                    print(
                        f"Cannot save link: D4H field {link_field.title!r} is read-only "
                        f"({link_field.write_reason}). Refusing to fall back to JSON."
                    )
                    continue
                d4h_id = str(suggestion.get("_d4h_id") or suggestion.get("id") or "")
                if prompt_yes_no(
                    f"Accept probable name match (D4H {d4h_id})?",
                    default=True,
                ) and confirm_and_save_link(
                    row,
                    d4h_id,
                    d4h_client=d4h_client,
                    team_filter=team_filter,
                    exceptions_path=exceptions_path,
                    link_field=link_field,
                    d4h_roster_by_id=d4h_roster_by_id,
                ):
                    changed = True
                    break
                continue
            if choice == "y":
                if link_field is not None and not link_field.can_write:
                    print(
                        f"Cannot save link: D4H field {link_field.title!r} is read-only "
                        f"({link_field.write_reason}). Refusing to fall back to JSON."
                    )
                    continue
                if suggestion and prompt_yes_no(
                    f"Use probable name match (D4H "
                    f"{suggestion.get('_d4h_id') or suggestion.get('id')})?",
                    default=True,
                ):
                    d4h_id = str(suggestion.get("_d4h_id") or suggestion.get("id") or "")
                    if confirm_and_save_link(
                        row,
                        d4h_id,
                        d4h_client=d4h_client,
                        team_filter=team_filter,
                        exceptions_path=exceptions_path,
                        link_field=link_field,
                        d4h_roster_by_id=d4h_roster_by_id,
                    ):
                        changed = True
                        break
                    continue

                if not prompt_yes_no("Track this CalTopo member with a D4H id?"):
                    break
                d4h_id = input("D4H member id: ").strip()
                if confirm_and_save_link(
                    row,
                    d4h_id,
                    d4h_client=d4h_client,
                    team_filter=team_filter,
                    exceptions_path=exceptions_path,
                    link_field=link_field,
                    d4h_roster_by_id=d4h_roster_by_id,
                ):
                    changed = True
                break

            print("Please enter a valid action.")

    return changed


def collect_guided_rows(buckets: dict[str, list[AuditRow]]) -> list[AuditRow]:
    """Review queue for guided mode: failures first, then probable name matches."""
    rows: list[AuditRow] = []
    for status in ("extra_in_caltopo", "ambiguous", "broken_link", "probable_name"):
        rows.extend(buckets.get(status, []))
    return rows


def print_unenforceable_email_ignores(
    members: list[dict[str, Any]],
    *,
    exceptions_path: Path,
) -> int:
    """
    Warn about email-only ignore rules that a Read credential cannot enforce.

    Returns the number of affected members. Informational only; does not
    change the exit code (the affected members already show as unmatched).
    """
    pairs = find_unenforceable_email_ignores(members, exceptions_path=exceptions_path)
    if not pairs:
        return 0
    print(
        "\nWarning: email-only ignore entries cannot match domain-less emails "
        "from /memberSummaries (Read credential).\n"
        "Add the CalTopo id to ignore.caltopo_ids in "
        f"{exceptions_path} for:"
    )
    for ignore_email, member in pairs:
        print(
            f"  - ignore.emails {ignore_email!r} -> add caltopo_ids "
            f"{str(member.get('id'))!r} ({CalTopoClient.member_name(member)})"
        )
    return len(pairs)


def main() -> int:
    load_env()

    parser = argparse.ArgumentParser(
        description=(
            "Report CalTopo team members who are not on the D4H roster "
            "(operational or non-operational)"
        ),
    )
    parser.add_argument(
        "--team-id",
        default=os.environ.get("CALTOPO_TEAM_ID", ""),
        help="CalTopo team id (default: CALTOPO_TEAM_ID)",
    )
    parser.add_argument(
        "--d4h-team",
        default=os.environ.get(
            "D4H_TEAM",
            "York Sunbury Search and Rescue - RSC 11",
        ),
        help="D4H team title filter, case-insensitive substring",
    )
    parser.add_argument(
        "--d4h-field",
        default=os.environ.get("D4H_CALTOPO_FIELD", "").strip(),
        help=(
            "Opt-in D4H Member custom field title or numeric ID storing each "
            "member's CalTopo ID (default: D4H_CALTOPO_FIELD). When unset, "
            "links are read from JSON only."
        ),
    )
    parser.add_argument(
        "--sync-links",
        action="store_true",
        help=(
            "Backfill missing D4H custom field values for matched_email, "
            "matched_email_local, and JSON-sourced matched_link rows, and "
            "remove migrated links from audit_exceptions.json (requires --d4h-field)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview --sync-links writes and JSON prunes without modifying D4H or files",
    )
    parser.add_argument(
        "--links",
        default="member_links.json",
        help="Optional legacy d4h_id -> caltopo_id link file",
    )
    parser.add_argument(
        "--exceptions",
        default=(
            os.environ.get("CALTOPO_EXCEPTIONS_PATH")
            or str(DEFAULT_EXCEPTIONS_PATH)
        ),
        help=(
            "Existing audit_exceptions.json (links + ignore). "
            "Default: CALTOPO_EXCEPTIONS_PATH or ./audit_exceptions.json (cwd). "
            "Does not create the file."
        ),
    )
    parser.add_argument(
        "--guided",
        action="store_true",
        help=(
            "Prompt interactively for review rows. Saves links to --d4h-field "
            "when configured, or to --exceptions otherwise (file must already exist "
            "for JSON links or [i] ignore entries)"
        ),
    )
    args = parser.parse_args()

    if not args.team_id:
        print("Error: pass --team-id or set CALTOPO_TEAM_ID", file=sys.stderr)
        return 2

    if args.dry_run and not args.sync_links:
        print("Error: --dry-run requires --sync-links", file=sys.stderr)
        return 2

    d4h_field_spec = (args.d4h_field or "").strip()
    if args.sync_links and not d4h_field_spec:
        print(
            "Error: --sync-links requires --d4h-field or D4H_CALTOPO_FIELD",
            file=sys.stderr,
        )
        return 2

    exceptions_path = Path(args.exceptions)
    exceptions_loaded = exceptions_path.is_file()
    links_path = Path(args.links) if args.links else None

    if args.guided and not d4h_field_spec and not exceptions_loaded:
        print(
            "Error: --guided requires an existing exceptions file to store links/"
            f"ignores (refusing to create one):\n  {exceptions_path.resolve()}\n"
            "Pass --exceptions PATH or create the JSON first, or configure "
            "--d4h-field / D4H_CALTOPO_FIELD, then re-run.",
            file=sys.stderr,
        )
        return 2

    if not exceptions_loaded:
        print(
            f"Warning: no exceptions file at {exceptions_path.resolve()}; "
            "continuing with empty JSON links/ignores. More CalTopo members may be "
            "marked unmatched / extra_in_caltopo. Pass --exceptions PATH or "
            "place audit_exceptions.json in the cwd.",
            file=sys.stderr,
        )

    try:
        d4h = D4HClient(
            context=os.environ.get("D4H_CONTEXT") or None,
            context_id=os.environ.get("D4H_CONTEXT_ID") or None,
        )
        caltopo = CalTopoClient()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    try:
        d4h_roster = build_d4h_audit_roster(d4h, args.d4h_team)
    except D4HAPIError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    d4h_roster_by_id = {
        str(m.get("_d4h_id") or m.get("id") or ""): m
        for m in d4h_roster
        if (m.get("_d4h_id") or m.get("id")) is not None
    }

    link_field: D4HLinkField | None = None
    if d4h_field_spec:
        roster_team_ids = {
            str(m["_team_id"])
            for m in d4h_roster
            if m.get("_team_id") is not None
        }
        roster_team_titles = {
            str(m["_team_id"]): str(m["Team"])
            for m in d4h_roster
            if m.get("_team_id") is not None and m.get("Team")
        }
        try:
            link_field = resolve_d4h_link_field(
                d4h,
                d4h_field_spec,
                team_ids=roster_team_ids,
                team_titles=roster_team_titles,
            )
        except (ValueError, D4HAPIError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        if args.sync_links and not args.dry_run and not link_field.can_write:
            print(
                f"Error: cannot run --sync-links against D4H field "
                f"{link_field.title!r} (id={link_field.id}): {link_field.write_reason}. "
                "Re-run with --dry-run to preview, or use a D4H API key with write access.",
                file=sys.stderr,
            )
            return 2

        if args.guided and not link_field.can_write and not exceptions_loaded:
            print(
                f"Error: D4H field {link_field.title!r} (id={link_field.id}) is "
                f"read-only ({link_field.write_reason}) and no --exceptions file "
                f"exists at {exceptions_path.resolve()} for ignore entries. "
                "Nothing can be saved in --guided mode.",
                file=sys.stderr,
            )
            return 2

    try:
        ct_roster = caltopo.get_team_roster(args.team_id)
    except CalTopoAPIError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    def _compute_links() -> tuple[dict[str, str], dict[str, str], int, int]:
        d4h_links = (
            extract_d4h_member_links(d4h_roster, link_field.id)
            if link_field is not None
            else {}
        )
        json_links = load_member_links(
            links_path=links_path,
            exceptions_path=exceptions_path,
        )
        merged, sources = merge_member_links(d4h_links, json_links)
        d4h_count = sum(1 for src in sources.values() if src == "d4h")
        json_count = sum(1 for src in sources.values() if src == "json")
        return merged, sources, d4h_count, json_count

    links, link_sources, d4h_links_count, json_links_count = _compute_links()
    ct_members = ct_roster.members
    rows = audit_caltopo_members(
        d4h_roster,
        ct_members,
        links,
        exceptions_path=exceptions_path,
        link_sources_by_d4h_id=link_sources,
    )
    buckets = summarize(rows)
    print_audit_report(
        d4h_team=args.d4h_team,
        d4h_roster_size=len(d4h_roster),
        caltopo_team_id=args.team_id,
        caltopo_size=len(ct_members),
        links_count=len(links),
        buckets=buckets,
        caltopo_team_title=ct_roster.team_title,
        caltopo_source=ct_roster.source,
        caltopo_viewer_permission=ct_roster.viewer_permission,
        exceptions_path=exceptions_path,
        exceptions_loaded=exceptions_loaded,
        link_field=link_field,
        d4h_links_count=d4h_links_count,
        json_links_count=json_links_count,
    )
    print_unenforceable_email_ignores(ct_members, exceptions_path=exceptions_path)

    if args.sync_links and link_field is not None:
        exceptions_links = load_exceptions_links(exceptions_path=exceptions_path)
        actions = plan_sync_links(
            rows,
            link_field=link_field,
            exceptions_links=exceptions_links,
        )
        written, pruned, _conflicts, errors = execute_sync_links(
            actions,
            d4h_client=d4h,
            link_field=link_field,
            d4h_roster_by_id=d4h_roster_by_id,
            exceptions_path=exceptions_path,
            dry_run=args.dry_run,
        )
        if errors:
            return 2
        if not args.dry_run and (written or pruned):
            links, link_sources, d4h_links_count, json_links_count = _compute_links()
            rows = audit_caltopo_members(
                d4h_roster,
                ct_members,
                links,
                exceptions_path=exceptions_path,
                link_sources_by_d4h_id=link_sources,
            )
            buckets = summarize(rows)

    if args.guided:
        guided_rows = collect_guided_rows(buckets)
        if run_guided_mode(
            guided_rows,
            d4h_client=d4h,
            team_filter=args.d4h_team,
            exceptions_path=exceptions_path,
            link_field=link_field,
            d4h_roster_by_id=d4h_roster_by_id,
            exceptions_loaded=exceptions_loaded,
        ):
            links, link_sources, d4h_links_count, json_links_count = _compute_links()
            rows = audit_caltopo_members(
                d4h_roster,
                ct_members,
                links,
                exceptions_path=exceptions_path,
                link_sources_by_d4h_id=link_sources,
            )
            buckets = summarize(rows)
            print("\n=== After guided updates ===")
            print_audit_report(
                d4h_team=args.d4h_team,
                d4h_roster_size=len(d4h_roster),
                caltopo_team_id=args.team_id,
                caltopo_size=len(ct_members),
                links_count=len(links),
                buckets=buckets,
                caltopo_team_title=ct_roster.team_title,
                caltopo_source=ct_roster.source,
                caltopo_viewer_permission=ct_roster.viewer_permission,
                exceptions_path=exceptions_path,
                exceptions_loaded=exceptions_loaded,
                link_field=link_field,
                d4h_links_count=d4h_links_count,
                json_links_count=json_links_count,
            )

    review = sum(len(buckets.get(status, [])) for status in REVIEW_STATUSES)
    if review:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
