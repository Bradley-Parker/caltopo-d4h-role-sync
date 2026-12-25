# caltopo-d4h-role-sync

Audit **CalTopo team members** against a **D4H** roster for one Ground SAR team.

D4H is the membership source of truth. This project flags CalTopo accounts that cannot be matched to an OPERATIONAL or NON_OPERATIONAL D4H member. It does **not** report D4H people missing from CalTopo.

## Shared D4H client

The D4H API lives in the sibling package [`d4h_client`](../d4h_client/). `requirements.txt` installs it editable:

```
-e ../d4h_client
```

Local `match_utils.py` re-exports name helpers from `name_utils` in the shared package.

## Prerequisites

- Python 3.9+
- Sibling checkout of `../d4h_client`
- D4H PAT + CalTopo service-account credentials

## Setup

```powershell
pip install -r requirements.txt
copy .env.example .env
copy audit_exceptions.example.json audit_exceptions.json   # optional local-only
```

Edit `.env` next to this repo’s scripts (loaded via `env_loader.py` from the
package directory, not your shell cwd — so it works standalone and when
invoked from `sar_service_coordinator`).

**Org links/ignores** are operational config. Resolution order for the JSON path:

1. `--exceptions PATH`
2. `CALTOPO_EXCEPTIONS_PATH`
3. `./audit_exceptions.json` (cwd only — not the package directory)

The tool never creates that file. If it is missing, report mode warns and
continues with empty links/ignores (more unmatched). `--guided` refuses to run
until an existing file is provided (create it yourself or use the coordinator
copy under `sar_service_coordinator/config/caltopo/`).

```powershell
# preferred: same map the coordinator uses
python audit_members.py --exceptions ..\sar_service_coordinator\config\caltopo\audit_exceptions.json

# or put audit_exceptions.json in the cwd (gitignored local copy)
copy audit_exceptions.example.json audit_exceptions.json
python audit_members.py
```

| Variable | Purpose |
|----------|---------|
| `D4H_PAT` | D4H API token |
| `D4H_CONTEXT` / `D4H_CONTEXT_ID` | Optional fixed API context |
| `CALTOPO_CREDENTIAL_ID` / `CALTOPO_CREDENTIAL_SECRET` | Team service account (`Read` permission is sufficient; `Admin` also supported for full email matching) |
| `CALTOPO_TEAM_ID` | CalTopo team id (e.g. `AZ001`) |
| `D4H_TEAM` | D4H team title substring filter |
| `D4H_CALTOPO_FIELD` | Optional D4H `Member` custom field title or numeric ID storing CalTopo IDs (opt-in; JSON-only when unset) |

## Run

```powershell
python audit_members.py --exceptions ..\sar_service_coordinator\config\caltopo\audit_exceptions.json
python audit_members.py --d4h-field "CalTopo ID" --exceptions ..\sar_service_coordinator\config\caltopo\audit_exceptions.json
python audit_members.py --d4h-field "CalTopo ID" --sync-links --dry-run --exceptions ..\sar_service_coordinator\config\caltopo\audit_exceptions.json
python audit_members.py --d4h-field "CalTopo ID" --sync-links --exceptions ..\sar_service_coordinator\config\caltopo\audit_exceptions.json
python audit_members.py --guided --exceptions ..\sar_service_coordinator\config\caltopo\audit_exceptions.json
python caltopo_probe.py
```

| Flag | Purpose |
|------|---------|
| `--team-id` | CalTopo team (default: `CALTOPO_TEAM_ID`) |
| `--d4h-team` | D4H team title filter (default: `D4H_TEAM`) |
| `--d4h-field` | Opt-in D4H `Member` custom field title or numeric ID (default: `D4H_CALTOPO_FIELD`). Numeric ID deconflicts duplicate titles. |
| `--sync-links` | Backfill missing D4H field values for `matched_email`, `matched_email_local`, and JSON-sourced `matched_link` (never `probable_name`), and prune migrated links from `audit_exceptions.json` while keeping `ignore` rules. Requires `--d4h-field`. |
| `--dry-run` | Preview `--sync-links` writes and JSON prunes without mutating D4H or files (safe with read-only D4H keys). |
| `--exceptions` | Existing links + ignore JSON (`CALTOPO_EXCEPTIONS_PATH` or `./audit_exceptions.json`) |
| `--guided` | Interactive resolve into `--d4h-field` when configured, or `--exceptions` otherwise (must already exist for JSON links or `[i] ignore` entries) |

Exit codes: `0` clean, `1` rows need review, `2` config/API failure.

## D4H custom-field member linking (`--d4h-field` / `D4H_CALTOPO_FIELD`)

When configured, the audit reads each member's immutable uppercase CalTopo ID from a `TEXT` or `TEXT_AREA` D4H `Member` custom field:
- **Resolution**: all-digits looks up by numeric ID; otherwise matches case-insensitively on exact stripped title among unarchived `Member` fields. In an `organisation` context, name lookup is scoped to organisation-owned fields and the filtered `--d4h-team` (ignoring unrelated sibling teams). Fails fast with matching IDs and owners if ambiguous.
- **Permissions**: checks `GET /v3/{context}/{contextId}/whoami` upfront against `Member.READ`/`Member.UPDATE` (plus `READ_SECURE`/`UPDATE_SECURE` for `RESTRICTED` fields):
  - Read-only D4H keys work normally in default audit mode and `--sync-links --dry-run`.
  - Both `--sync-links` (without `--dry-run`) and link-saving (`[a]`/`[y]`) in `--guided` refuse to write and **never fall back to JSON** if write permission is missing or `PATCH` returns `HTTP 403`.
- **Precedence & conflicts**: D4H custom field is the primary link store; `audit_exceptions.json` remains for `ignore` rules and legacy/fallback links, with **D4H winning on conflict**. If two D4H members claim the same CalTopo ID, the row is flagged `ambiguous`. Existing non-empty field values are never silently overwritten (skipped with a warning in `--sync-links`; confirmation required in `--guided`).

## CalTopo permission auto-detection & Matching order (CalTopo → D4H)

On startup, `CalTopoClient.get_team_roster` checks `GET /api/v0/group` for the service account's effective permission on `CALTOPO_TEAM_ID`:
- **`Admin` (`40`)**: fetches `GET /api/v0/group/{team_id}/members` (includes full `user@domain` emails).
- **`Read` (`10`) through `Manage` (`30`)**: fetches `GET /api/v0/group/{team_id}/memberSummaries` directly without triggering `403` errors (includes email local-parts before `@`).

Both endpoints feed the same unified matching pipeline:

1. Stored link (D4H custom field when configured, falling back to `audit_exceptions.json` / legacy `member_links.json`)
2. Full email (`user@domain`, when available)
3. Email username (local-part before `@`) + loose name match
4. Loose name keys (`probable_name`)
5. Else `extra_in_caltopo` (operator action)

## File index

| File | Role |
|------|------|
| `audit_members.py` | Main audit CLI |
| `d4h_link_field.py` | D4H custom field resolution, permission detection, extraction, and link merging |
| `caltopo_client.py` | CalTopo signed API client (local; not yet shared) |
| `caltopo_probe.py` | Auth / shape probe |
| `audit_store.py` / `audit_exceptions.py` | Exceptions + links persistence (including migrated link pruning) |
| `match_utils.py` | Re-export of shared `name_utils` |
| `env_loader.py` | `.env` loader |
| `../sar_d4h_client/` | Shared D4H client + probe |

## Read-only credentials and email-only ignore rules

A `Read` service account only sees domain-less emails (`ops`, not `ops@example.org`), so an
`ignore.emails` entry can never match it. The audit prints a warning naming each affected member and
the `caltopo_id` to add under `ignore.caltopo_ids` (the stable 6-character id works with every
credential level). The warning is informational and does not change the exit code.

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

No network or credentials needed. `tests/conftest.py` supplies small stand-ins for `name_utils` /
`d4h_client` when `sar_d4h_client` isn't installed.

| File | Covers |
|------|--------|
| `tests/test_matching.py` | Every matching tier (happy + negative), ambiguity, and documented edge cases: same username on a different domain auto-matches when the name agrees; a username hint for a *different* D4H member is dropped when the name matches someone else |
| `tests/test_exceptions.py` | Ignore rules by id / full email / name, domain-less usernames never match or persist as emails, and the email-only-ignore warning |
| `tests/test_client.py` | Permission detection (`Read` vs `Admin`), 401/403 fallback, response-shape parsing |
| `tests/test_d4h_link_field.py` | D4H custom field resolution (ID & scoped title), permission matrix, D4H-over-JSON precedence, duplicate claims, `--sync-links` + `--dry-run` + JSON pruning, and `--guided` write / read-only refusal paths |
