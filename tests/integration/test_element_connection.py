"""The accessibility connection follows the session, and ends with it.

The applications are ``FakeApp`` processes, which log every press they are asked for.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from elements_fakes import FakeApp, Node, a11y_address, button, wait_until
from elements_support import only, refusal, wait_for
from session_harness import live_kwin

from driver.models import Locator, RefAddr, Wait

if TYPE_CHECKING:
    from collections.abc import Callable

    from driver.core import AutomationEngine
    from driver.models import SessionInfo

REQUEST_TIMEOUT_S = 30.0
RETRY_PAUSE_S = 0.5
SLOW_S = 0.1
SEVEN = Locator(app="kcalc", query="Seven")


def _stale(ref: str) -> str:
    return f"Stale ref {ref} (AT-SPI worker restarted); re-run element_query."


def _kcalc(info: SessionInfo) -> FakeApp:
    return FakeApp(info.dbus_address, "kcalc", [button("Seven")])


def _apps(engine: AutomationEngine) -> set[str]:
    return {element.name for element in engine.element_query(max_depth=0).elements}


def _kill_accessibility_bus() -> None:
    """Kill the AT-SPI services, so that the next GetAddress starts them with a new guid."""
    # A process name has at most 15 characters.
    subprocess.run(["pkill", "-KILL", "-x", "at-spi2-registr"], check=False)
    subprocess.run(["pkill", "-KILL", "-x", "at-spi-bus-laun"], check=False)
    subprocess.run(["pkill", "-KILL", "-f", "dbus-daemon.*at-spi2"], check=False)


def _stat(pid: int) -> list[str] | None:
    """State, parent, process group and session of a process that has not exited."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    return None if fields[0] in "ZX" else fields


def _session_processes(info: SessionInfo) -> dict[int, str]:
    """The command line of every living process of the session.

    The accessibility services detach from the bus that starts them, so they are found by the
    Wayland socket name, which every process has in its arguments or environment.
    """
    commands: dict[int, str] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or _stat(int(entry.name)) is None:
            continue
        with contextlib.suppress(OSError):
            command = (entry / "cmdline").read_bytes()
            if info.wayland_socket.encode() in command + (entry / "environ").read_bytes():
                commands[int(entry.name)] = command.replace(b"\0", b" ").decode().strip()
    return commands


def _crash(info: SessionInfo) -> None:
    """SIGKILL the compositor, the bus and their supervisor, without session_stop."""
    processes = _session_processes(info)
    (supervisor,) = [pid for pid, command in processes.items() if "__supervisor" in command]
    group = [pid for pid in processes if (stat := _stat(pid)) and int(stat[2]) == supervisor]
    assert any("kwin_wayland" in processes[pid] for pid in group), processes
    os.killpg(supervisor, signal.SIGKILL)
    wait_until(lambda: not any(_stat(pid) for pid in group), "the session to die")


@pytest.mark.qa("QA-ELEM-022")
def test_restarted_accessibility_bus_is_followed(
    engine: AutomationEngine, start_session: Callable[..., SessionInfo]
) -> None:
    info = start_session()
    with _kcalc(info):
        old_ref = only(engine.element_query(SEVEN)).ref
        old_address = a11y_address(info.dbus_address)
        _kill_accessibility_bus()

    def restarted() -> bool:
        with contextlib.suppress(Exception):
            return a11y_address(info.dbus_address) != old_address
        return False

    wait_until(restarted, "the accessibility bus to restart")
    with _kcalc(info) as app:
        new_ref = only(wait_for(engine, SEVEN)).ref
        assert refusal(engine, old_ref) == _stale(old_ref)
        assert app.presses == []
        assert engine.element_act(RefAddr(ref=new_ref), "Press").dispatch == "confirmed"
        assert app.presses == ["Seven"]


@pytest.mark.qa("QA-ELEM-034")
def test_refs_end_with_their_session(
    engine: AutomationEngine, start_session: Callable[..., SessionInfo]
) -> None:
    with _kcalc(start_session()):
        old_ref = only(engine.element_query(SEVEN)).ref
    assert engine.session_stop().stopped
    with _kcalc(start_session()) as app:
        new_ref = only(engine.element_query(SEVEN)).ref
        assert refusal(engine, old_ref) == _stale(old_ref)
        assert app.presses == []
        assert engine.element_act(RefAddr(ref=new_ref), "Press").dispatch == "confirmed"
        assert app.presses == ["Seven"]


@pytest.mark.qa("QA-ELEM-024")
def test_accessibility_follows_the_next_session_after_a_crash(
    engine: AutomationEngine, start_session: Callable[..., SessionInfo]
) -> None:
    info = start_session()
    with FakeApp(info.dbus_address, "first", []):
        assert "first" in _apps(engine)
        _crash(info)
    info = start_session()
    assert info.render().startswith("Session started")
    with FakeApp(info.dbus_address, "second", []):
        assert _apps(engine) & {"first", "second"} == {"second"}
        _crash(info)
    with live_kwin() as live:
        info = engine.session_connect(
            dbus_address=live.dbus_address, wayland_display=live.wayland_display
        )
        assert info.kind == "live"
        with _kcalc(info) as app:
            assert _apps(engine) & {"second", "kcalc"} == {"kcalc"}
            ref = only(engine.element_query(SEVEN)).ref
            engine.element_act(RefAddr(ref=ref), "Press")
            assert app.presses == ["Seven"]
        engine.session_stop()


def test_session_stop_ends_even_stopped_accessibility_processes(
    engine: AutomationEngine, start_session: Callable[..., SessionInfo]
) -> None:
    info = start_session()
    engine.element_query()
    processes = _session_processes(info)
    # The launcher, its bus and the registry.
    helpers = [pid for pid, command in processes.items() if "at-spi" in command]
    assert len(helpers) >= 3, processes
    # Ctrl-C goes to the process group of the caller; no process of the session is in it.
    for pid, command in processes.items():
        if (stat := _stat(pid)) is not None:
            assert int(stat[2]) != os.getpgrp() and int(stat[3]) != os.getsid(0), command
    try:
        for pid in helpers:
            os.kill(pid, signal.SIGSTOP)
        started = time.monotonic()
        assert engine.session_stop().render() == "Session stopped."
        assert time.monotonic() - started < 10
        wait_until(lambda: not any(_stat(pid) for pid in processes), f"{processes} to exit")
    finally:
        for pid in helpers:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGCONT)


# ── the published time limit of a request ───────────────────


@pytest.mark.slow
@pytest.mark.timeout(300)
def test_wait_may_last_longer_than_a_request(
    engine: AutomationEngine, start_session: Callable[..., SessionInfo]
) -> None:
    with _kcalc(start_session()):
        ref = only(engine.element_query(SEVEN)).ref
        timeout_ms = round(REQUEST_TIMEOUT_S * 1000) + 1500
        wait = Wait(timeout_ms=timeout_ms, poll_interval_ms=1000)
        result = engine.element_query(Locator(query="zzz"), wait=wait)
        assert result.wait is not None and not result.wait.satisfied
        assert timeout_ms <= result.wait.elapsed_ms < timeout_ms + 10_000, result.wait
        # The connection was not given up.
        assert engine.element_act(RefAddr(ref=ref), "Press").dispatch == "confirmed"


@pytest.mark.qa("QA-ELEM-019")
@pytest.mark.slow
@pytest.mark.timeout(300)
def test_query_that_never_ends_fails_at_its_deadline(
    engine: AutomationEngine, start_session: Callable[..., SessionInfo]
) -> None:
    info = start_session()
    # With SLOW_S per answer, reading the crowd takes longer than one request may.
    children = [button("Seven"), *map(Node, ["crowd"] * 200)]
    with FakeApp(info.dbus_address, "kcalc", children) as app:
        old_ref = only(engine.element_query(SEVEN)).ref
        app.set_delay(SLOW_S)
        # Long enough for the retry to outlast the answers to the calls of the first attempt.
        timeout_s = 8.0
        started = time.monotonic()
        with pytest.raises(RuntimeError) as failure:
            engine.element_query(
                Locator(app="kcalc"), wait=Wait(timeout_ms=round(timeout_s * 1000))
            )
        elapsed = time.monotonic() - started
        assert str(failure.value) == (
            "AT-SPI2 query timed out after 38s (op=wait). "
            "Retried once but still failed — the AT-SPI2 bus may be unstable."
        )
        both = 2 * (timeout_s + REQUEST_TIMEOUT_S) + RETRY_PAUSE_S
        assert both <= elapsed < both + 15
        app.set_delay(0.0)
        assert only(engine.element_query(SEVEN)).name == "Seven"
        assert refusal(engine, old_ref) == _stale(old_ref)
