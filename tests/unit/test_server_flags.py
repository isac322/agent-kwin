"""``agent-kwin mcp`` command-line flags: usage errors and the ``--help`` text."""

from __future__ import annotations

import re
import subprocess

import pytest

from driver._binary import BINARY

from ._server import NO_DESKTOP_ENV, output


@pytest.mark.qa("QA-MCP-022")
def test_a_usage_error_ends_the_server() -> None:
    result = subprocess.run(
        [BINARY, "mcp", "--live-consent=bogus"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        env=NO_DESKTOP_ENV,
        timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("usage: agent-kwin mcp "), result.stderr
    assert "agent-kwin mcp: error: " in result.stderr


@pytest.mark.qa("QA-MCP-021")
def test_usage_lists_every_flag() -> None:
    """``--help`` documents the four flags and help itself."""
    usage = output("mcp", "--help")
    assert output("mcp", "-h") == usage
    assert usage.startswith("usage: agent-kwin mcp ")
    for flag in (
        "-h, --help",
        "--default-live-session",
        "--screenshot-images",
        "--screenshot-max-edge N",
        "--live-consent {elicit,refuse}",
    ):
        assert flag in usage, flag
    assert usage.rstrip().endswith("Documentation: https://github.com/isac322/agent-kwin#readme")
    # The usage line names every flag the parser accepts.
    usage_line = usage.split("\n\n", 1)[0]
    assert re.findall(r"--[a-z-]+", usage_line) == [
        "--default-live-session",
        "--screenshot-images",
        "--screenshot-max-edge",
        "--live-consent",
    ]


@pytest.mark.qa("QA-MCP-021")
@pytest.mark.parametrize(
    "argv",
    [
        ["--default-live-session", "--help"],
        ["--bogus", "-h"],
        ["--help", "--screenshot-max-edge", "abc"],
        ["--live-consent=bogus", "--help"],
    ],
    ids=" ".join,
)
def test_help_wins_over_every_other_argument(argv: list[str]) -> None:
    assert output("mcp", *argv) == output("mcp", "--help")
