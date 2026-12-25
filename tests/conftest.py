"""
Shared pytest setup.

The audit code imports two modules that live in the sibling ``sar_d4h_client``
package (``name_utils`` and ``d4h_client``). When that package is installed
(``pip install -r requirements.txt``) the real modules are used. When it is
not, tiny stand-ins are registered so the tests still run in isolation (CI,
fresh clones). The stand-ins only implement what these tests need:
"Last, First" <-> "First Last" loose name matching.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _have(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


if not _have("name_utils"):
    stub = types.ModuleType("name_utils")

    def normalize_name_loose(name: str) -> str:
        return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", "", (name or "").lower())).strip()

    def name_match_keys(name: str) -> set[str]:
        name = name or ""
        if "," in name:
            last, first = (part.strip() for part in name.split(",", 1))
            name = f"{first} {last}"
        key = normalize_name_loose(name)
        return {key} if key else set()

    def names_loosely_match(a: str, b: str) -> bool:
        return bool(name_match_keys(a) & name_match_keys(b))

    stub.normalize_name_loose = normalize_name_loose
    stub.name_match_keys = name_match_keys
    stub.names_loosely_match = names_loosely_match
    sys.modules["name_utils"] = stub

if not _have("d4h_client"):
    stub = types.ModuleType("d4h_client")

    class D4HAPIError(Exception):
        def __init__(self, status_code: int = 0, body: str = ""):
            self.status_code = status_code
            self.body = body
            super().__init__(f"D4H API {status_code}: {body[:500]}")

    class D4HClient:
        OPERATIONAL_STATUS = "OPERATIONAL"
        NON_OPERATIONAL_STATUS = "NON_OPERATIONAL"

        @staticmethod
        def has_permission(permissions: dict, resource: str, action: str) -> bool:
            if not isinstance(permissions, dict):
                return False
            block = permissions.get(resource)
            return bool(block.get(action)) if isinstance(block, dict) else False

        @staticmethod
        def extract_custom_field_value(resource: dict, custom_field_id: int | str):
            target = str(custom_field_id)
            items = resource.get("customFieldValues")
            if not isinstance(items, list):
                return None
            for item in items:
                if not isinstance(item, dict):
                    continue
                cf = item.get("customField")
                if isinstance(cf, dict) and cf.get("id") is not None and str(cf.get("id")) == target:
                    return item.get("value")
            return None

    stub.D4HAPIError = D4HAPIError
    stub.D4HClient = D4HClient
    sys.modules["d4h_client"] = stub
