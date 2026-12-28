"""What ``agent-kwin repl`` answers without a session."""

from __future__ import annotations

import json
import os
import pty
import re
import subprocess
from typing import TYPE_CHECKING

import pytest
from tool_surface import TOOL_NAMES

from driver._binary import BINARY
from driver.core import NO_SESSION_TEXT

from ._server import MINIMAL_ARGUMENTS, NO_DESKTOP_ENV

if TYPE_CHECKING:
    from pathlib import Path


def _repl(
    *lines: str, flags: tuple[str, ...] = (), env: dict[str, str] | None = None
) -> tuple[str, str]:
    """The stdout and stderr of a REPL that reads ``lines`` from a pipe."""
    done = subprocess.run(
        [BINARY, "repl", *flags],
        input="".join(f"{line}\n" for line in lines),
        capture_output=True,
        text=True,
        env=env or NO_DESKTOP_ENV,
        timeout=30,
        check=True,
    )
    return done.stdout, done.stderr


@pytest.mark.qa("QA-GATE-007")
def test_every_tool_that_needs_a_session_says_so() -> None:
    """The REPL has no gate of its own, so these answers are the engine's."""
    tools = [name for name in TOOL_NAMES if not name.startswith("session_")]
    printed, errors = _repl(
        *(f"{name} {json.dumps(MINIMAL_ARGUMENTS.get(name, {}))}" for name in tools)
    )
    assert printed == ""
    assert errors == f"Error: {NO_SESSION_TEXT}\n" * 25


@pytest.mark.qa("QA-CLI-005")
@pytest.mark.parametrize(
    ("line", "error"),
    [
        ("clipboard_write value", "Invalid argument: 'value' (expected key=value)"),
        ("clipboard_write nope=1", "clipboard_write() got an unexpected keyword argument 'nope'"),
        ("screen_capture max_edge=abc", "invalid literal for int() with base 10: 'abc'"),
        ("keyboard_type text='unterminated", "No closing quotation"),
    ],
)
def test_a_mistyped_command_prints_one_error_line_and_the_next_one_runs(
    line: str, error: str
) -> None:
    assert _repl(line, "session_info") == ("No session running.\n", f"Error: {error}\n")


@pytest.mark.qa("QA-CLI-005")
@pytest.mark.parametrize(
    ("line", "count", "field"),
    [
        ("session_start screen_width=0", 1, "screen_width"),
        ("pointer_click target='{bad json'", 1, "target"),
        ("""pointer_click target='{"x":"a","y":1}'""", 4, "target.Point.x"),
    ],
)
def test_only_the_first_line_of_a_validation_error_has_the_prefix(
    line: str, count: int, field: str
) -> None:
    printed, errors = _repl(line)
    assert printed == ""
    first, second, *rest = errors.splitlines()
    assert re.match(rf"Error: {count} validation errors? for ", first), errors
    assert second == field, errors
    assert rest and not any(line.startswith("Error:") for line in rest), errors


@pytest.mark.qa("QA-CLI-005")
def test_a_failed_operation_prints_one_error_line() -> None:
    printed, errors = _repl(
        "session_connect dbus_address=unix:path=/nonexistent wayland_display=none"
    )
    assert printed == ""
    assert errors.startswith("Error: Cannot reach KWin on D-Bus (unix:path=/nonexistent): ")
    assert errors.count("\n") == 1 and errors.endswith("\n"), errors


def test_a_mistyped_boolean_starts_nothing(tmp_path: Path) -> None:
    started = tmp_path / "started"
    for name in ("kwin_wayland", "dbus-daemon"):
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\necho {name} >> {started}\nexit 1\n")
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "XDG_RUNTIME_DIR": str(tmp_path),
    }
    assert _repl("session_start enable_clipboard=banana", env=env) == (
        "",
        "Error: Invalid boolean literal 'banana'; use true/false, 1/0, yes/no.\n",
    )
    assert not started.exists()
    # The stubs do record a start: the same command without the mistake reaches them.
    _, errors = _repl("session_start enable_clipboard=true", env=env)
    assert errors.startswith("Error: "), errors
    assert started.exists()


@pytest.mark.qa("QA-CLI-001")
@pytest.mark.parametrize("word", ["quit", "exit", "EOF"])
def test_a_quit_word_ends_the_repl(word: str) -> None:
    assert _repl(word, "nosuchcommand") == ("", "")


@pytest.mark.qa("QA-CLI-007")
def test_the_live_flag_changes_only_the_greeting_and_the_prompt() -> None:
    def greeting(*flags: str) -> str:
        main, terminal = pty.openpty()
        try:
            env = {**NO_DESKTOP_ENV, "TERM": "xterm"}
            command = [BINARY, "repl", *flags]
            os.write(main, b"quit\n")
            subprocess.run(
                command, stdin=terminal, stdout=terminal, stderr=terminal, env=env, timeout=30
            ).check_returncode()
            return os.read(main, 65536).decode()
        finally:
            os.close(main)
            os.close(terminal)

    plain, live = greeting(), greeting("--default-live-session")
    assert "agent-kwin CLI. Type 'help' for commands, 'quit' to exit." in plain
    assert "agent-kwin> " in plain
    assert "agent-kwin CLI (live session mode). Type 'help' for commands, 'quit' to exit." in live
    assert "agent-kwin[live]> " in live
    lines = ("help", "help session_start", "session_info")
    assert _repl(*lines) == _repl(*lines, flags=("--default-live-session",))
