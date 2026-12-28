"""The CHANGELOG is up to date with the version of the package."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPARE = "https://github.com/isac322/agent-kwin/compare/"


def test_newest_entry_is_the_package_version() -> None:
    text = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    unreleased, newest = re.findall(r"^## (.+)$", text, re.MULTILINE)[:2]
    assert unreleased == "[Unreleased]"
    assert re.fullmatch(rf"\[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}", newest), newest

    links = dict(re.findall(rf"^\[(.+)\]: {re.escape(COMPARE)}(.+)$", text, re.MULTILINE))
    assert links["Unreleased"] == f"v{version}...HEAD"
    assert links[version].endswith(f"...v{version}")
