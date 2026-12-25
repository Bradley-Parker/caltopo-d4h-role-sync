"""
Load and save audit persistence files (JSON + static Python exceptions).

Default exceptions path is ``./audit_exceptions.json`` (cwd), or an explicit
path / ``CALTOPO_EXCEPTIONS_PATH``. Missing files are not created: load returns
an empty in-memory document; save refuses unless the path already exists.
Guided mode must pass an existing file.

Legacy member_links.json is still read if present. Static shared-account rules
live in audit_exceptions.py and are merged with JSON "ignore" entries at runtime.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from audit_exceptions import (
    EXCEPTION_CALTOPO_IDS as STATIC_CALTOPO_IDS,
    EXCEPTION_EMAILS as STATIC_EMAILS,
    EXCEPTION_NAMES as STATIC_NAMES,
)
from caltopo_client import CalTopoClient
from match_utils import normalize_name_loose

DEFAULT_EXCEPTIONS_PATH = Path("audit_exceptions.json")


def default_exceptions_document() -> dict[str, Any]:
    return {
        "links": {},
        "ignore": {
            "caltopo_ids": [],
            "emails": [],
            "names": [],
        },
    }


def load_exceptions_document(path: Path = DEFAULT_EXCEPTIONS_PATH) -> dict[str, Any]:
    """Load JSON from ``path``. Missing file → empty in-memory doc (does not create)."""
    if not path.is_file():
        return default_exceptions_document()
    raw = json.loads(path.read_text(encoding="utf-8"))
    doc = default_exceptions_document()
    if isinstance(raw.get("links"), dict):
        doc["links"] = raw["links"]
    ignore = raw.get("ignore")
    if isinstance(ignore, dict):
        for key in ("caltopo_ids", "emails", "names"):
            values = ignore.get(key)
            if isinstance(values, list):
                doc["ignore"][key] = values
    return doc


def save_exceptions_document(doc: dict[str, Any], path: Path = DEFAULT_EXCEPTIONS_PATH) -> None:
    """Update an existing exceptions file. Never creates a new path unprompted."""
    if not path.is_file():
        raise FileNotFoundError(
            f"exceptions file does not exist (refusing to create): {path}"
        )
    path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_member_links(
    *,
    links_path: Path | None = None,
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> dict[str, str]:
    """
    Merge d4h_id -> caltopo_id mappings from audit_exceptions.json and optional
    legacy member_links.json.
    """
    links: dict[str, str] = {}

    if links_path and links_path.is_file():
        raw = json.loads(links_path.read_text(encoding="utf-8"))
        links.update(_parse_links_mapping(raw))

    doc = load_exceptions_document(exceptions_path)
    links.update(_parse_links_mapping(doc.get("links", {})))
    return links


def load_exceptions_links(
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> dict[str, str]:
    """Load d4h_id -> caltopo_id links solely from audit_exceptions.json."""
    doc = load_exceptions_document(exceptions_path)
    return _parse_links_mapping(doc.get("links", {}))


def _parse_links_mapping(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    links: dict[str, str] = {}
    for d4h_id, value in raw.items():
        if isinstance(value, str):
            links[str(d4h_id)] = value
        elif isinstance(value, dict) and value.get("caltopo_id"):
            links[str(d4h_id)] = str(value["caltopo_id"])
    return links


def load_ignore_rules(
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Merge static audit_exceptions.py rules with JSON ignore entries."""
    doc = load_exceptions_document(exceptions_path)
    ignore = doc.get("ignore") or {}

    emails = set(STATIC_EMAILS)
    for value in ignore.get("emails") or []:
        emails.add(str(value).strip().lower())

    names = set(STATIC_NAMES)
    for value in ignore.get("names") or []:
        names.add(normalize_name_loose(str(value)))

    caltopo_ids = {value.upper() for value in STATIC_CALTOPO_IDS}
    for value in ignore.get("caltopo_ids") or []:
        caltopo_ids.add(str(value).strip().upper())

    return frozenset(emails), frozenset(names), frozenset(caltopo_ids)


def is_audit_exception(
    member: dict[str, Any],
    *,
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> bool:
    """
    Return True if this CalTopo account matches an ignore rule.

    Check immutable `caltopo_id` first, then full `user@domain` email (only when
    '@' is present so domain-less usernames from `/memberSummaries` cannot
    accidentally collide with a full-email ignore entry), then loose display name.
    """
    emails, names, caltopo_ids = load_ignore_rules(exceptions_path)

    # Immutable 6-character CalTopo account ID works identically across Admin and Read+.
    member_id = (member.get("id") or "").strip().upper()
    if member_id and member_id in caltopo_ids:
        return True

    # Only match email ignore rules when CalTopo provided a full address with domain.
    email = CalTopoClient.member_email(member)
    if "@" in email and email in emails:
        return True

    name = normalize_name_loose(CalTopoClient.member_name(member))
    if name and name in names:
        return True

    return False


def append_tracked_link(
    d4h_id: str,
    caltopo_id: str,
    *,
    note: str = "",
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> None:
    """Persist a confirmed D4H member id -> CalTopo member id mapping."""
    doc = load_exceptions_document(exceptions_path)
    links = doc.setdefault("links", {})
    entry: dict[str, str] = {"caltopo_id": caltopo_id}
    if note:
        entry["note"] = note
    links[str(d4h_id)] = entry
    save_exceptions_document(doc, exceptions_path)


def remove_tracked_links(
    d4h_ids: Iterable[str],
    *,
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> list[str]:
    """
    Remove migrated D4H member IDs from ``links`` in ``audit_exceptions.json``.

    Preserves ``ignore`` untouched and never creates a missing file.
    Returns the sorted list of removed D4H IDs.
    """
    if not exceptions_path.is_file():
        return []
    doc = load_exceptions_document(exceptions_path)
    links = doc.get("links")
    if not isinstance(links, dict) or not links:
        return []

    removed: list[str] = []
    for d4h_id in sorted({str(x) for x in d4h_ids}):
        if d4h_id in links:
            del links[d4h_id]
            removed.append(d4h_id)

    if removed:
        save_exceptions_document(doc, exceptions_path)
    return removed


def find_unenforceable_email_ignores(
    members: list[dict[str, Any]],
    *,
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> list[tuple[str, dict[str, Any]]]:
    """
    Find CalTopo members whose email-only ignore rule cannot fire.

    Read-level credentials get domain-less emails (``ops``) from
    ``/memberSummaries``, so an ``ignore.emails`` entry like ``ops@example.org``
    never matches them. Returns ``(ignore_email, member)`` pairs where the
    member's username equals the ignore entry's local-part, the member has no
    ``@`` in its email, and the member's id is not already in ``caltopo_ids``.
    The fix for each pair is to add the member's 6-char id to ``caltopo_ids``.
    """
    emails, _names, caltopo_ids = load_ignore_rules(exceptions_path)
    by_local: dict[str, list[str]] = {}
    for email in emails:
        if "@" in email:
            by_local.setdefault(email.partition("@")[0], []).append(email)

    pairs: list[tuple[str, dict[str, Any]]] = []
    for member in members:
        email = CalTopoClient.member_email(member)
        if not email or "@" in email:
            continue
        member_id = (member.get("id") or "").strip().upper()
        if member_id and member_id in caltopo_ids:
            continue
        for ignore_email in by_local.get(email, []):
            pairs.append((ignore_email, member))
    return pairs


def append_ignore_entry(
    caltopo_member: dict[str, Any],
    *,
    note: str = "",
    exceptions_path: Path = DEFAULT_EXCEPTIONS_PATH,
) -> None:
    """Persist a CalTopo account that should never be flagged as extra."""
    doc = load_exceptions_document(exceptions_path)
    ignore = doc.setdefault("ignore", default_exceptions_document()["ignore"])

    # Always record caltopo_id as the primary key (available in both Admin and Read+).
    caltopo_id = (caltopo_member.get("id") or "").strip().upper()
    if caltopo_id and caltopo_id not in {v.upper() for v in ignore.get("caltopo_ids", [])}:
        ignore.setdefault("caltopo_ids", []).append(caltopo_id)

    # Only record full emails with '@' so domain-less usernames from `/memberSummaries`
    # are not persisted into `ignore.emails`.
    email = CalTopoClient.member_email(caltopo_member)
    if "@" in email and email not in {str(v).lower() for v in ignore.get("emails", [])}:
        ignore.setdefault("emails", []).append(email)

    if note:
        ignore.setdefault("notes", []).append(
            {
                "caltopo_id": caltopo_id,
                "email": email,
                "note": note,
            }
        )

    save_exceptions_document(doc, exceptions_path)
