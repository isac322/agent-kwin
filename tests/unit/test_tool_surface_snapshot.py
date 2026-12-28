"""``snapshots/tool_surface.json`` is the ``tools/list`` result of a server without flags.

``AGENT_KWIN_UPDATE_SNAPSHOT=1`` rewrites it after an intended change.
"""

from __future__ import annotations

import difflib
import json
import os
import re
from pathlib import Path

import pytest

from ._server import published

SNAPSHOT = Path(__file__).parent / "snapshots" / "tool_surface.json"


@pytest.mark.qa("QA-SURF-017")
def test_listing_equals_committed_snapshot() -> None:
    current = json.dumps(published(), indent=1, ensure_ascii=False) + "\n"
    if os.environ.get("AGENT_KWIN_UPDATE_SNAPSHOT") == "1":
        SNAPSHOT.write_text(current, encoding="utf-8")
    committed = SNAPSHOT.read_text(encoding="utf-8")
    diff = "".join(
        difflib.unified_diff(
            committed.splitlines(keepends=True),
            current.splitlines(keepends=True),
            "snapshots/tool_surface.json",
            "tools/list",
        )
    )
    assert current == committed, (
        "tools/list changed; review the diff and rerun with AGENT_KWIN_UPDATE_SNAPSHOT=1:\n" + diff
    )


def _null_mentions(schema: object, path: str) -> list[str]:
    """Paths of input descriptions that mention null on a schema without a null arm."""
    found: list[str] = []
    if isinstance(schema, dict):
        description = schema.get("description")
        accepts_null = schema.get("type") == "null" or {"type": "null"} in schema.get("anyOf", [])
        mentions_null = isinstance(description, str) and re.search(r"\bnull\b", description, re.I)
        if mentions_null and not accepts_null:
            found.append(path)
        for key, value in schema.items():
            found.extend(_null_mentions(value, f"{path}/{key}"))
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            found.extend(_null_mentions(value, f"{path}/{index}"))
    return found


def test_input_descriptions_name_null_only_where_published() -> None:
    # Optional nullable fields are published without their null arm, so their
    # descriptions say "omit", not "null".
    assert [
        path for tool in published() for path in _null_mentions(tool["inputSchema"], tool["name"])
    ] == []
