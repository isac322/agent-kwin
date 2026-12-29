"""The background processes that keep the sessions of one-shot commands.

``daemon.rs`` tests the protocol, the session names and when an unused session expires.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from typing import TYPE_CHECKING, Any

import pytest
from _asserts import wait_until
from host_desktop import RUNTIME
from session_support import (
    assert_nothing_left,
    child_with,
    group,
    processes,
    run_cli,
    supervisor,
    traces,
)

from driver._binary import BINARY

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def nothing_left() -> Iterator[None]:
    before = traces()
    yield
    run_cli("session", "stop", "--all")
    assert_nothing_left(before)


def _ok(*args: str, env: dict[str, str] | None = None) -> str:
    done = run_cli(*args, env=env)
    assert done.returncode == 0, (args, done.stdout, done.stderr)
    return done.stdout


def _json(*args: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    return json.loads(_ok("--json", *args, env=env))


def _listed() -> dict[str, dict[str, Any]]:
    return {session.pop("name"): session for session in _json("session", "list")["sessions"]}


def _daemon(name: str = "default") -> int:
    return next(p.pid for p in processes() if p.argv[1:] == ["__daemon", name])


def test_sessions_are_kept_apart_listed_and_stopped_together() -> None:
    assert _ok("session", "list").strip() == "No sessions running."
    assert _ok("session", "stop", "--all").strip() == "No sessions running."
    _ok("session", "start", "--idle-timeout", "30m")
    _ok("--session", "b", "session", "start", "--screen-width", "900")
    _ok("--session", "b", "app", "launch", "kcalc")
    find = ("element", "query", "--locator", "app=kcalc", "--wait", "{}")
    assert "Wait satisfied" in _ok("--session", "b", *find)
    assert "KCalc" not in _ok("window", "list")
    assert _json("--session", "b", "session", "info")["session"]["screen"]["width"] == 900

    sessions = _listed()
    assert sessions.keys() == {"default", "b"}
    assert all(s["responding"] and s["kind"] == "virtual" for s in sessions.values())
    assert [sessions[name]["idle_timeout_s"] for name in ("default", "b")] == [1800, None]

    # A long call neither blocks the list nor counts as idle.
    absent = ("--locator", "query=absent", "--wait", '{"timeout_ms": 2500}')
    command = [BINARY, "--session", "b", "element", "query", *absent]
    waiting = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(1.5)
    started = time.monotonic()
    assert _listed()["b"]["idle_s"] == 0
    assert waiting.poll() is None and time.monotonic() - started < 1
    waiting.wait()

    refused = run_cli("--session", "b", "session", "stop", "--all")
    assert refused.returncode == 2 and _listed().keys() == {"default", "b"}

    # A daemon that hangs is reported, and the others still stop.
    hung = _daemon("b")
    os.kill(hung, signal.SIGSTOP)
    try:
        assert _listed()["b"] == {"responding": False}
        stopped = run_cli("session", "stop", "--all")
        assert stopped.returncode == 1 and "default: " in stopped.stdout
        assert "b: The session daemon does not respond" in stopped.stderr
    finally:
        os.kill(hung, signal.SIGCONT)
    assert _listed().keys() == {"b"}
    assert _ok("session", "stop", "--all").startswith("b: ")
    assert _listed() == {}


def test_a_variable_selects_the_session() -> None:
    mine = {"AGENT_KWIN_SESSION": "mine"}
    _ok("session", "start", env=mine)
    assert _listed().keys() == {"mine"}
    assert "No session running" in _ok("session", "info", env={"AGENT_KWIN_SESSION": ""})
    assert "No session running" in _ok("--session", "other", "session", "info", env=mine)
    assert "virtual" in _ok("session", "info", env=mine)
    assert run_cli("session", "info", env={"AGENT_KWIN_SESSION": "../x"}).returncode == 2


def test_of_two_starts_at_once_one_is_refused() -> None:
    command = [BINARY, "session", "start"]
    pipe = subprocess.PIPE
    starts = [subprocess.Popen(command, stdout=pipe, stderr=pipe, text=True) for _ in "ab"]
    errors = sorted((start.communicate(timeout=60)[1], start.returncode) for start in starts)
    assert [code for _, code in errors] == [0, 1]
    assert "Session already running" in errors[1][0]


def test_a_daemon_ends_with_its_session() -> None:
    before = traces()
    _ok("session", "start")
    _ok("app", "launch", "sleep 600")
    os.kill(_daemon(), signal.SIGTERM)
    assert_nothing_left(before)

    _ok("session", "start")
    os.kill(group(supervisor(_daemon()))["kwin_wayland"], signal.SIGKILL)
    assert_nothing_left(before)
    # Nobody has asked since, and the daemon is gone.
    assert _json("session", "info")["ended"] == "KWin died (signal: 9 (SIGKILL))"

    # A list is no use of a session.
    _ok("session", "start", "--idle-timeout", "2s")
    wait_until(lambda: not _listed(), "the unused session did not end")
    assert_nothing_left(before)


def _crash(name: str = "default") -> str:
    """Start a session, kill its KWin and wait for the end of its daemon; return the reason."""
    _ok("--session", name, "session", "start")
    daemon = _daemon(name)
    os.kill(group(supervisor(daemon))["kwin_wayland"], signal.SIGSEGV)
    wait_until(lambda: daemon not in {p.pid for p in processes()}, "the daemon lives")
    return "The session ended: KWin died (signal: 11 (SIGSEGV)"


@pytest.mark.qa("QA-SES-029")
def test_every_command_tells_that_kwin_crashed_until_a_stop() -> None:
    reason = _crash()
    for _ in range(2):
        assert _ok("session", "info").startswith(reason)
        refused = run_cli("--json", "window", "list")
        assert (refused.returncode, refused.stdout) == (1, "")
        assert reason in refused.stderr
        assert "Call session_start" in refused.stderr
    assert "No session running." in _ok("--session", "other", "session", "info")
    assert _listed() == {}

    stopped = _json("session", "stop")
    assert stopped["stopped"] is False
    assert "KWin died (signal: 11 (SIGSEGV)" in stopped["warnings"][0]
    for command in ("info", "stop"):
        assert _ok("session", command) == "No session running.\n"


def test_a_start_forgets_the_crash() -> None:
    _crash()
    assert _json("session", "start")["warnings"] == []
    assert _json("session", "info")["ended"] is None
    _ok("session", "stop")
    assert _ok("session", "info") == "No session running.\n"


def test_a_deliberate_end_is_no_crash() -> None:
    _ok("session", "start")
    daemon = _daemon()
    os.kill(daemon, signal.SIGTERM)
    wait_until(lambda: daemon not in {p.pid for p in processes()}, "the daemon lives")
    assert _ok("session", "info") == "No session running.\n"
    _ok("session", "start", "--idle-timeout", "2s")
    wait_until(lambda: not _listed(), "the unused session did not end")
    assert _ok("session", "info") == "No session running.\n"


def test_a_start_replaces_a_session_whose_compositor_crashed() -> None:
    first = _json("session", "start", env={"CALLER": "first"})
    daemon = _daemon()
    leader = supervisor(daemon)
    # Stopped, the supervisor cannot end: the state right after a crash, for as long as needed.
    os.kill(leader, signal.SIGSTOP)
    try:
        os.kill(group(leader)["kwin_wayland"], signal.SIGKILL)
        second = _json("session", "start", env={"CALLER": "second"})
        assert second["wayland_socket"] != first["wayland_socket"]
        app = _json("app", "launch", "printenv CALLER")["pid"]
        wait_until(lambda: "\nsecond" in _ok("app", "log", str(app)), "another caller's variables")
        # The end of the first daemon does not take the second one's socket along.
        os.kill(leader, signal.SIGCONT)
        wait_until(lambda: daemon not in {p.pid for p in processes()}, "the first daemon lives")
        info = _json("session", "info")["session"]
        assert info["wayland_socket"] == second["wayland_socket"]
    finally:
        if child_with(daemon, "__supervisor") is not None:
            os.kill(leader, signal.SIGCONT)


def test_a_daemon_leaves_the_socket_of_its_successor() -> None:
    """Without the first daemon's directory a second one of the same name can start."""
    _ok("session", "start")
    first = _daemon()
    shutil.rmtree(RUNTIME / "agent-kwin")
    _ok("session", "start")
    os.kill(first, signal.SIGTERM)
    wait_until(lambda: first not in {p.pid for p in processes()}, "the first daemon lives")
    assert "virtual" in _ok("session", "info")


def test_a_connection_closes_no_window_without_consent() -> None:
    host = _json("session", "start")
    _ok("app", "launch", "kcalc")
    _ok("element", "query", "--locator", "app=kcalc", "--wait", "{}")
    address = ("--dbus-address", host["dbus_address"])
    connect = ("session", "connect", *address, "--wayland-display", host["wayland_socket"])
    assert "Input backend: KWin EIS" in _ok("--session", "live", *connect)
    refused = _json("--session", "live", "window", "close", "app_id=kcalc")
    assert (refused["requested"], refused["refusal"]) == (False, "no_consent")
    _ok("--session", "live", "session", "stop")
    assert "KCalc" in _ok("window", "list")
