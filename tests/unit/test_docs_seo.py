"""The documentation check of the CI workflow counts the tools."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import check_docs_seo
import pytest

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.qa("QA-PKG-006")
def test_a_missing_tool_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert not check_docs_seo.check_tool_count().missing

    tools = json.loads((check_docs_seo.ROOT / check_docs_seo.TOOLS_JSON).read_text())["tools"]
    listing = tmp_path / check_docs_seo.TOOLS_JSON
    listing.parent.mkdir(parents=True)
    listing.write_text(json.dumps({"tools": tools[1:]}), encoding="utf-8")
    monkeypatch.setattr(check_docs_seo, "ROOT", tmp_path)
    [problem] = check_docs_seo.check_tool_count().missing
    assert f"{len(tools) - 1} tools" in problem
