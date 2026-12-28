"""The published schemas are valid and inside the subset that MCP clients accept."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ._server import published
from .schema_subset_rules import RULES, violations

NEGATIVE_FIXTURES = Path(__file__).parent / "fixtures" / "schema_subset_negative"


@pytest.mark.qa("QA-CLT-007")
def test_client_schema_subset_lint() -> None:
    """All 29 input schemas pass every subset rule and the 2020-12 metaschema; each
    negative fixture breaks exactly its own rule."""
    for tool in published():
        assert violations(tool["inputSchema"]) == {}, tool["name"]
        Draft202012Validator.check_schema(tool["inputSchema"])
        Draft202012Validator.check_schema(tool["outputSchema"])

    fixtures = {path.stem: path for path in NEGATIVE_FIXTURES.glob("*.json")}
    assert set(fixtures) == {rule.id for rule in RULES}
    for rule in RULES:
        assert rule.source, rule.id
        schema = json.loads(fixtures[rule.id].read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        assert list(violations(schema)) == [rule.id], rule.id
