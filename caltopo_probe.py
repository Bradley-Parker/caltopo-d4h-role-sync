"""
Probe CalTopo API connectivity, service-account permissions, and candidate
read-only vs admin team membership endpoints.

Uses service-account signed requests (CALTOPO_CREDENTIAL_ID / CALTOPO_CREDENTIAL_SECRET).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any

from caltopo_client import CalTopoAPIError, CalTopoClient
from env_loader import load_env


@dataclass
class ProbeOutcome:
    label: str
    endpoint: str
    ok: bool
    status_code: int | None = None
    detail: str = ""


def collect_keys(items: list[dict[str, Any]]) -> list[str]:
    keys: set[str] = set()
    for item in items:
        keys.update(item.keys())
    return sorted(keys)


def non_empty_count(items: list[dict[str, Any]], key: str) -> int:
    count = 0
    for item in items:
        val = item.get(key)
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        count += 1
    return count


def print_member_collection_analysis(
    items: list[dict[str, Any]],
    *,
    shape: str,
    limit: int,
    raw_sample: bool,
) -> None:
    total = len(items)
    keys = collect_keys(items)
    print(f"OK — {total} rows (container: {shape})")
    print(f"  item keys: {keys}")

    if not items:
        return

    id_count = non_empty_count(items, "id")
    full_name_count = non_empty_count(items, "fullName")
    name_count = non_empty_count(items, "name")
    email_count = non_empty_count(items, "email")
    perm_count = sum(1 for m in items if m.get("permission") is not None)

    print(
        "  coverage: "
        f"id={id_count}/{total}, "
        f"fullName={full_name_count}/{total}"
        + (f", name={name_count}/{total}" if name_count else "")
        + f", email={email_count}/{total}, "
        f"permission={perm_count}/{total}"
    )

    if any("direct" in m for m in items):
        direct_true = sum(1 for m in items if m.get("direct") is True)
        direct_false = sum(1 for m in items if m.get("direct") is False)
        direct_other = total - direct_true - direct_false
        direct_line = f"  direct breakdown: direct=True ({direct_true}), direct=False ({direct_false})"
        if direct_other:
            direct_line += f", unset ({direct_other})"
        print(direct_line)

    perm_counts = Counter(m.get("permission") for m in items)
    perm_parts = [
        f"{CalTopoClient.permission_label(perm)}: {cnt}"
        for perm, cnt in sorted(
            perm_counts.items(),
            key=lambda kv: (kv[0] is None, -(kv[0] if isinstance(kv[0], int) else -1)),
        )
    ]
    print(f"  permissions: {', '.join(perm_parts)}")

    print(f"  sample rows (up to {limit}):")
    for member in items[:limit]:
        email = member.get("email")
        email_str = f"<{email}>" if email else "<no email>"
        direct_suffix = (
            f" direct={member.get('direct')}" if "direct" in member else ""
        )
        guest_suffix = f" guest={member.get('guest')}" if "guest" in member else ""
        print(
            f"    {member.get('id')}: {CalTopoClient.member_name(member)!r} "
            f"{email_str} permission={CalTopoClient.permission_label(member.get('permission'))}"
            f"{direct_suffix}{guest_suffix}"
        )
    if total > limit:
        print(f"    ... and {total - limit} more")

    if raw_sample:
        print("  raw first item JSON:")
        print("    " + json.dumps(items[0], indent=2, sort_keys=True).replace("\n", "\n    "))


def compare_summaries_and_members(
    summaries: list[dict[str, Any]],
    members: list[dict[str, Any]],
) -> None:
    print("\n=== Comparison: memberSummaries vs members ===")
    sum_by_id = {str(m.get("id")): m for m in summaries if m.get("id")}
    mem_by_id = {str(m.get("id")): m for m in members if m.get("id")}

    only_in_summaries = sorted(set(sum_by_id) - set(mem_by_id))
    only_in_members = sorted(set(mem_by_id) - set(sum_by_id))
    shared_ids = sorted(set(sum_by_id) & set(mem_by_id))

    direct_sum_ids = {
        str(m.get("id")) for m in summaries if m.get("id") and m.get("direct") is True
    }

    print(
        f"  counts: memberSummaries={len(summaries)} "
        f"(direct=True: {len(direct_sum_ids)}), members={len(members)}"
    )
    print(
        f"  id overlap: shared={len(shared_ids)}, "
        f"only_in_memberSummaries={len(only_in_summaries)}, "
        f"only_in_members={len(only_in_members)}"
    )
    if only_in_summaries:
        print(f"    only in memberSummaries (up to 10): {only_in_summaries[:10]}")
    if only_in_members:
        print(f"    only in members (up to 10): {only_in_members[:10]}")

    if shared_ids:
        name_mismatches = sum(
            1
            for mid in shared_ids
            if CalTopoClient.member_name(sum_by_id[mid])
            != CalTopoClient.member_name(mem_by_id[mid])
        )
        email_mismatches = sum(
            1
            for mid in shared_ids
            if CalTopoClient.member_email(sum_by_id[mid])
            != CalTopoClient.member_email(mem_by_id[mid])
        )
        perm_mismatches = sum(
            1
            for mid in shared_ids
            if sum_by_id[mid].get("permission") != mem_by_id[mid].get("permission")
        )
        print(
            f"  field diffs across {len(shared_ids)} shared IDs: "
            f"name={name_mismatches}, email={email_mismatches}, permission={perm_mismatches}"
        )


def format_account_entry(acct: dict[str, Any]) -> str:
    props = acct.get("properties") if isinstance(acct.get("properties"), dict) else acct
    acct_class = props.get("class") or "?"
    title = props.get("title") or props.get("alias")
    if not title:
        first = (props.get("firstName") or "").strip()
        last = (props.get("lastName") or "").strip()
        title = f"{first} {last}".strip() or "(untitled)"
    return f"{acct.get('id')}: {title!r} (class={acct_class})"


def main() -> int:
    load_env()
    parser = argparse.ArgumentParser(
        description=(
            "Probe CalTopo API auth, permission visibility, and read-only vs "
            "admin group membership endpoints"
        )
    )
    parser.add_argument(
        "--team-id",
        default=os.environ.get("CALTOPO_TEAM_ID", ""),
        help="CalTopo team/group id (default: CALTOPO_TEAM_ID env)",
    )
    parser.add_argument(
        "--skip-v1",
        action="store_true",
        help="Skip v1 endpoints (/api/v1/acct/... and /api/v1/accounts/queryNames)",
    )
    parser.add_argument(
        "--skip-v0",
        action="store_true",
        help="Skip v0 group endpoints (/api/v0/group/...)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=5,
        help="Max sample rows to display per endpoint (default: 5)",
    )
    parser.add_argument(
        "--raw-sample",
        action="store_true",
        help="Print raw JSON of the first item from member/query endpoints",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 if any non-skipped probe fails (even expected admin-only 403s)",
    )
    args = parser.parse_args()

    if not args.team_id:
        print("Error: pass --team-id or set CALTOPO_TEAM_ID", file=sys.stderr)
        return 2

    try:
        client = CalTopoClient()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    cred_preview = (
        f"{client.credential_id[:4]}...{client.credential_id[-2:]}"
        if len(client.credential_id) > 6
        else client.credential_id
    )
    print(f"Target team: {args.team_id} | Credential ID: {cred_preview}")

    outcomes: list[ProbeOutcome] = []
    summaries_data: list[dict[str, Any]] | None = None
    members_data: list[dict[str, Any]] | None = None
    discovered_account_ids: list[str] = []

    # 1. Official v1 account data
    if not args.skip_v1:
        ep = f"/api/v1/acct/{args.team_id}/since/0"
        print(f"\n=== 1. Official v1 account data: GET {ep} ===")
        try:
            data = client.get_account_data(args.team_id)
            features = data.get("features") or []
            accounts = data.get("accounts") or []
            groups = data.get("groups") or []
            rels = data.get("rels") or []
            ids_map = data.get("ids") or {}
            print(
                f"OK — {len(features)} features, {len(accounts)} accounts, "
                f"{len(groups)} groups, {len(rels)} rels"
            )
            if isinstance(ids_map, dict) and ids_map:
                non_empty_ids = {
                    k: len(v) for k, v in ids_map.items() if isinstance(v, list) and v
                }
                print(f"  ids counts (non-empty): {non_empty_ids}")
            for acct in accounts[: args.limit]:
                print(f"  account {format_account_entry(acct)}")
                if acct.get("id"):
                    discovered_account_ids.append(str(acct["id"]))
            if len(accounts) > args.limit:
                print(f"  ... and {len(accounts) - args.limit} more accounts")
            for grp in groups[: args.limit]:
                gprops = grp.get("properties") if isinstance(grp, dict) else {}
                if isinstance(gprops, dict):
                    print(
                        f"  groupRel {gprops.get('accountId')} -> "
                        f"{gprops.get('referenceAccountId')} "
                        f"type={CalTopoClient.permission_label(gprops.get('type'))}"
                    )
            outcomes.append(
                ProbeOutcome(
                    "v1 account data",
                    f"GET {ep}",
                    True,
                    200,
                    f"{len(features)} features, {len(accounts)} accounts",
                )
            )
        except CalTopoAPIError as exc:
            print(f"FAIL — {exc}")
            outcomes.append(
                ProbeOutcome(
                    "v1 account data",
                    f"GET {ep}",
                    False,
                    exc.status_code,
                    exc.body[:120].strip(),
                )
            )

    member_sample_ids: list[str] = []

    if not args.skip_v0:
        # 2. v0 visible groups list (shows credential's effective permission on team)
        ep_groups = "/api/v0/group"
        print(f"\n=== 2. Visible groups / team tree: GET {ep_groups} ===")
        try:
            groups_list, shape = client.fetch_collection_with_shape(ep_groups)
            print(
                f"OK — {len(groups_list)} visible group(s) (container: {shape}), "
                f"keys={collect_keys(groups_list)}"
            )
            target = next(
                (
                    g
                    for g in groups_list
                    if str(g.get("id", "")).upper() == args.team_id.upper()
                ),
                None,
            )
            if target:
                print(
                    f"  target team {target.get('id')}: title={target.get('title')!r} "
                    f"permission={CalTopoClient.permission_label(target.get('permission'))} "
                    f"parentId={target.get('parentId')} "
                    f"quotaUsed={target.get('quotaUsed')} "
                    f"isWorkspace={target.get('isWorkspace')} "
                    f"isDedicatedWorkspace={target.get('isDedicatedWorkspace')}"
                )
            else:
                print(f"  (team {args.team_id} not found in /api/v0/group response)")
            for g in groups_list[: args.limit]:
                if g is target:
                    continue
                print(
                    f"  other group {g.get('id')}: title={g.get('title')!r} "
                    f"permission={CalTopoClient.permission_label(g.get('permission'))} "
                    f"parentId={g.get('parentId')}"
                )
            outcomes.append(
                ProbeOutcome(
                    "v0 visible groups",
                    f"GET {ep_groups}",
                    True,
                    200,
                    (
                        f"{len(groups_list)} groups; team perm="
                        f"{CalTopoClient.permission_label(target.get('permission'))}"
                        if target
                        else f"{len(groups_list)} groups"
                    ),
                )
            )
        except CalTopoAPIError as exc:
            print(f"FAIL — {exc}")
            outcomes.append(
                ProbeOutcome(
                    "v0 visible groups",
                    f"GET {ep_groups}",
                    False,
                    exc.status_code,
                    exc.body[:120].strip(),
                )
            )

        # 3. v0 group memberSummaries (read-only Details candidate!)
        ep_sum = f"/api/v0/group/{args.team_id}/memberSummaries"
        print(f"\n=== 3. Read-only roster candidate: GET {ep_sum} ===")
        try:
            summaries_data, shape = client.fetch_collection_with_shape(ep_sum)
            print_member_collection_analysis(
                summaries_data,
                shape=shape,
                limit=args.limit,
                raw_sample=args.raw_sample,
            )
            for m in summaries_data:
                if m.get("id"):
                    member_sample_ids.append(str(m["id"]))
            email_cnt = non_empty_count(summaries_data, "email")
            outcomes.append(
                ProbeOutcome(
                    "v0 memberSummaries",
                    f"GET {ep_sum}",
                    True,
                    200,
                    f"{len(summaries_data)} rows (email={email_cnt}/{len(summaries_data)})",
                )
            )
        except CalTopoAPIError as exc:
            print(f"FAIL — {exc}")
            outcomes.append(
                ProbeOutcome(
                    "v0 memberSummaries",
                    f"GET {ep_sum}",
                    False,
                    exc.status_code,
                    exc.body[:120].strip(),
                )
            )

        # 4. v0 group members (current Admin-only endpoint)
        ep_mem = f"/api/v0/group/{args.team_id}/members"
        print(f"\n=== 4. Admin group members (current): GET {ep_mem} ===")
        try:
            members_data, shape = client.fetch_collection_with_shape(ep_mem)
            print_member_collection_analysis(
                members_data,
                shape=shape,
                limit=args.limit,
                raw_sample=args.raw_sample,
            )
            for m in members_data:
                if m.get("id"):
                    member_sample_ids.append(str(m["id"]))
            email_cnt = non_empty_count(members_data, "email")
            outcomes.append(
                ProbeOutcome(
                    "v0 members (admin)",
                    f"GET {ep_mem}",
                    True,
                    200,
                    f"{len(members_data)} rows (email={email_cnt}/{len(members_data)})",
                )
            )
        except CalTopoAPIError as exc:
            print(f"FAIL — {exc}")
            outcomes.append(
                ProbeOutcome(
                    "v0 members (admin)",
                    f"GET {ep_mem}",
                    False,
                    exc.status_code,
                    exc.body[:120].strip(),
                )
            )

        if summaries_data is not None and members_data is not None:
            compare_summaries_and_members(summaries_data, members_data)

        # 5. Companion group endpoints (subteams + collaborators)
        for sub_label, suffix in (
            ("v0 subteams", "subteams"),
            ("v0 collaborators", "collaborators"),
            ("v0 linkedCollaborators", "linkedCollaborators"),
        ):
            ep_sub = f"/api/v0/group/{args.team_id}/{suffix}"
            print(f"\n=== 5. Companion endpoint: GET {ep_sub} ===")
            try:
                sub_items, shape = client.fetch_collection_with_shape(ep_sub)
                print(
                    f"OK — {len(sub_items)} row(s) (container: {shape}), "
                    f"keys={collect_keys(sub_items)}"
                )
                for row in sub_items[: args.limit]:
                    title = (
                        row.get("title")
                        or row.get("groupName")
                        or row.get("fullName")
                        or row.get("id")
                    )
                    perm = row.get("permission", row.get("type"))
                    print(
                        f"  {row.get('id') or row.get('groupId')}: {title!r} "
                        f"perm/type={CalTopoClient.permission_label(perm)}"
                    )
                outcomes.append(
                    ProbeOutcome(
                        sub_label,
                        f"GET {ep_sub}",
                        True,
                        200,
                        f"{len(sub_items)} rows",
                    )
                )
            except CalTopoAPIError as exc:
                print(f"FAIL — {exc}")
                outcomes.append(
                    ProbeOutcome(
                        sub_label,
                        f"GET {ep_sub}",
                        False,
                        exc.status_code,
                        exc.body[:120].strip(),
                    )
                )

    # 6. v1 accounts/queryNames (undocumented lookup by known account IDs)
    if not args.skip_v1:
        ep_qn = "/api/v1/accounts/queryNames"
        # Prefer member IDs first, then fall back to v1 account IDs; deduplicate up to 3
        sample_ids: list[str] = []
        for aid in [*member_sample_ids, *discovered_account_ids]:
            if aid and aid not in sample_ids:
                sample_ids.append(aid)
            if len(sample_ids) >= 3:
                break

        print(f"\n=== 6. Account name lookup: POST {ep_qn} ===")
        if not sample_ids:
            print("SKIP — no account IDs discovered from earlier endpoints to query")
        else:
            try:
                resolved = client.query_account_names(sample_ids)
                print(
                    f"OK — queried {sample_ids}, got {len(resolved)} entry/entries"
                )
                for aid in sample_ids:
                    entry = resolved.get(aid)
                    if isinstance(entry, dict):
                        print(
                            f"  {aid}: keys={sorted(entry.keys())} "
                            f"firstName={entry.get('firstName')!r} "
                            f"lastName={entry.get('lastName')!r}"
                        )
                    else:
                        print(f"  {aid}: {entry!r}")
                if args.raw_sample:
                    first_entry = next(
                        (resolved[aid] for aid in sample_ids if resolved.get(aid) is not None),
                        None,
                    )
                    print("  raw first non-null queryNames entry JSON:")
                    print(
                        "    "
                        + json.dumps(first_entry, indent=2, sort_keys=True).replace(
                            "\n", "\n    "
                        )
                    )
                outcomes.append(
                    ProbeOutcome(
                        "v1 queryNames",
                        f"POST {ep_qn}",
                        True,
                        200,
                        f"resolved {len(resolved)}/{len(sample_ids)} IDs",
                    )
                )
            except CalTopoAPIError as exc:
                print(f"FAIL — {exc}")
                outcomes.append(
                    ProbeOutcome(
                        "v1 queryNames",
                        f"POST {ep_qn}",
                        False,
                        exc.status_code,
                        exc.body[:120].strip(),
                    )
                )

    # Summary matrix
    print("\n=== Probe Summary ===")
    for item in outcomes:
        status_str = "OK  " if item.ok else f"HTTP {item.status_code}"
        print(f"  [{status_str:<8}] {item.label:<24} {item.endpoint} — {item.detail}")

    if summaries_data is not None:
        emails_present = non_empty_count(summaries_data, "email")
        print("\nAudit takeaway:")
        print(
            f"  - /memberSummaries succeeded ({len(summaries_data)} rows) -> "
            "organization membership CAN be listed with this credential."
        )
        if emails_present > 0:
            print(
                f"  - email is populated on {emails_present}/{len(summaries_data)} rows -> "
                "Tier 2 email matching in audit_members.py can continue to work."
            )
        else:
            print(
                "  - email is NOT populated on /memberSummaries -> "
                "audit_members.py would rely on Tier 1 (stored caltopo_id links) "
                "and Tier 3 (fullName matching)."
            )

    if args.strict:
        return 1 if any(not o.ok for o in outcomes) else 0

    if not args.skip_v0:
        if summaries_data is None and members_data is None:
            return 1
        return 0

    return 1 if any(not o.ok for o in outcomes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
