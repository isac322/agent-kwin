"""The accessibility connection follows the session, and ends with it.

The applications are ``FakeApp`` processes, which log every press they are asked for.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time
from typing import TYPE_CHECKING

import pytest
from _asserts import wait_until
from elements_fakes import FakeApp, Node, a11y_address, button
from elements_support import only, refusal, wait_for
from session_harness import live_kwin
from session_support import Process, group, is_gone, processes, supervisor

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
    return f"Stale ref {ref} (accessibility connection restarted); re-run element_query."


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


def _session_processes(info: SessionInfo) -> list[Process]:
    """Every living process of the session.

    The accessibility services detach from the bus that starts them, so they are found by the
    Wayland socket name, which every process has in its arguments or environment.
    """
    return [
        process
        for process in processes()
        if any(info.wayland_socket in text for text in (*process.argv, *process.environ()))
    ]


def _crash(engine: AutomationEngine) -> None:
    """SIGKILL the compositor, the bus and their supervisor, without session_stop."""
    assert engine._server is not None
    leader = supervisor(engine._server.pid)
    assert "kwin_wayland" in group(leader)
    os.killpg(leader, signal.SIGKILL)
    wait_until(lambda: not group(leader), "the session to die", 15)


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

    wait_until(restarted, "the accessibility bus to restart", 15)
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
        _crash(engine)
    info = start_session()
    assert info.render().startswith("Session started")
    with FakeApp(info.dbus_address, "second", []):
        assert _apps(engine) & {"first", "second"} == {"second"}
        _crash(engine)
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
    found = _session_processes(info)
    # The launcher, its bus and the registry.
    helpers = [process.pid for process in found if "at-spi" in " ".join(process.argv)]
    assert len(helpers) >= 3, found
    # Ctrl-C goes to the process group of the caller; no process of the session is in it.
    for process in found:
        with contextlib.suppress(ProcessLookupError):
            assert process.group != os.getpgrp()
            assert os.getsid(process.pid) != os.getsid(0), process
    try:
        for pid in helpers:
            os.kill(pid, signal.SIGSTOP)
        started = time.monotonic()
        assert engine.session_stop().render() == "Session stopped."
        assert time.monotonic() - started < 10
        wait_until(lambda: all(is_gone(process.pid) for process in found), f"{found} live", 15)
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
