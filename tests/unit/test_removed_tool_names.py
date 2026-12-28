"""Nothing that describes the current product names a removed tool.

Scanned are the texts that the program shows (titles, descriptions, instructions, ``--help``)
and the files in ``_SCANNED``. Released CHANGELOG versions and completed ROADMAP milestones are
history. Error texts are not scanned, because the answer to a removed name names it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from tool_surface import REMOVED_TOOL_NAMES

from ._server import instructions, output, published

REPO_ROOT = Path(__file__).resolve().parents[2]


def _descriptions(schema: object, path: str) -> list[tuple[str, str]]:
    """Every ``description`` string anywhere in a schema, with its JSON path."""
    found: list[tuple[str, str]] = []
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "description" and isinstance(value, str):
                found.append((f"{path}/description", value))
            else:
                found.extend(_descriptions(value, f"{path}/{key}"))
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            found.extend(_descriptions(value, f"{path}/{index}"))
    return found


def _shipped_texts() -> list[tuple[str, str]]:
    texts: list[tuple[str, str]] = []
    for argv in ([], ["--default-live-session"]):
        label = " ".join(argv) or "default"
        texts.append((f"instructions ({label})", instructions(*argv)))
        for tool in published(*argv):
            name = tool["name"]
            texts.append((f"{name}/title", tool["title"]))
            texts.append((f"{name}/description ({label})", tool["description"]))
            texts.extend(_descriptions(tool["inputSchema"], f"{name}/inputSchema"))
            texts.extend(_descriptions(tool["outputSchema"], f"{name}/outputSchema"))
    for command in (["--help"], ["mcp", "--help"], ["repl", "--help"]):
        texts.append((" ".join(["agent-kwin", *command]), output(*command)))
    return texts


_SCANNED = (
    "README.md",
    "CONTRIBUTING.md",
    "ROADMAP.md",
    "CHANGELOG.md",
    "pyproject.toml",
    "docker/README.md",
    "crates/agent-kwin/README.md",
    "integrations",
    ".claude-plugin",
)
_EXTENSIONS = {".md", ".json", ".toml", ".yml", ".yaml", ".txt", ".ts"}
_SKIPPED_DIRS = {"node_modules", "dist", "__pycache__"}

# Names that are also ordinary words are matched only where they are used as a tool
# name: in backticks, quoted, or called.
_COMMON_WORDS = {"screenshot"}


def _stale_name_pattern() -> re.Pattern[str]:
    compound = "|".join(name for name in REMOVED_TOOL_NAMES if name not in _COMMON_WORDS)
    words = "|".join(map(re.escape, sorted(_COMMON_WORDS)))
    return re.compile(
        rf"(?<![\w-])({compound})(?![\w-])" + rf"|[`\"']({words})[`\"']|(?<![\w-])({words})\("
    )


def _scanned_files() -> list[Path]:
    files: list[Path] = []
    for entry in _SCANNED:
        path = REPO_ROOT / entry
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(
                p
                for p in sorted(path.rglob("*"))
                if p.is_file()
                and p.suffix in _EXTENSIONS
                and _SKIPPED_DIRS.isdisjoint(p.relative_to(REPO_ROOT).parts)
            )
    return files


def _is_history_heading(path: Path, line: str) -> bool | None:
    """Whether ``line`` opens a history section of ``path`` (None: not a section heading).

    CHANGELOG.md: every ``## [version]`` section except ``## [Unreleased]``.
    ROADMAP.md: a ``###`` milestone marked ✅, up to the next heading of level 1-3.
    """
    if path.name == "CHANGELOG.md" and re.match(r"#{1,2} ", line):
        return line.startswith("## [") and not line.startswith("## [Unreleased]")
    if path.name == "ROADMAP.md" and re.match(r"#{1,3} ", line):
        return line.startswith("### ") and "✅" in line
    return None


def _current_lines(path: Path) -> list[tuple[int, str]]:
    """The lines of ``path`` outside of its history sections."""
    lines: list[tuple[int, str]] = []
    history = False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        opens_history = _is_history_heading(path, line)
        if opens_history is not None:
            history = opens_history
        if not history:
            lines.append((number, line))
    return lines


@pytest.mark.qa("QA-PKG-009")
def test_no_removed_tool_names_outside_history() -> None:
    pattern = _stale_name_pattern()
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{number}: {match.group(0)}"
        for path in _scanned_files()
        for number, line in _current_lines(path)
        for match in pattern.finditer(line)
    ]
    offenders.extend(
        f"{where}: {match.group(0)}"
        for where, text in _shipped_texts()
        for match in pattern.finditer(text)
    )
    assert offenders == [], "\n".join(offenders)


def test_history_sections_are_recognized() -> None:
    """Calibration: the scan skips released CHANGELOG versions and completed milestones."""
    changelog = Path("CHANGELOG.md")
    roadmap = Path("ROADMAP.md")
    assert _is_history_heading(changelog, "## [Unreleased]") is False
    assert _is_history_heading(changelog, "## [1.0.0] - 2026-10-12") is True
    assert _is_history_heading(changelog, "### Removed") is None
    assert _is_history_heading(roadmap, "### M6: Extended Input ✅") is True
    assert _is_history_heading(roadmap, "### M14: 1.0 Tool Surface Redesign") is False
    assert _is_history_heading(roadmap, "#### detail") is None
    scanned = {path.relative_to(REPO_ROOT).as_posix() for path in _scanned_files()}
    assert {"README.md", "CHANGELOG.md", "crates/agent-kwin/README.md"} <= scanned
    code = ("crates/agent-kwin/src/", "tests/")
    assert not any(name.startswith(code) for name in scanned)


def test_stale_name_pattern_calibration() -> None:
    pattern = _stale_name_pattern()
    compound = next(name for name in REMOVED_TOOL_NAMES if "_" in name)
    assert pattern.search(f"use {compound} here")
    assert not pattern.search(f"test_{compound}.py")
    for word in sorted(_COMMON_WORDS):
        assert pattern.search(f"call `{word}`")
        assert pattern.search(f'name="{word}"')
        assert pattern.search(f"{word}(x)")
        assert not pattern.search(f"a {word} of the workspace, --{word}-images")
