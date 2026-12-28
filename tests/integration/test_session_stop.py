"""``session_stop`` ends what the session started, and nothing else, whatever state it is in."""

from __future__ import annotations

import os
import signal
import time
from typing import TYPE_CHECKING

import pytest
from host_desktop import wait_until
from probe_session import (
    BUTTON_KINDS,
    KEY_KINDS,
    Probe,
    of_kind,
    read_events,
    spawn_probe,
    stop_process,
)
from session_harness import live_kwin
from session_support import (
    assert_nothing_left,
    group,
    neighbour,
    processes,
    supervisor,
    tagged,
    traces,
)

from driver.core import EngineError
from driver.models import HeldInput

if TYPE_CHECKING:
    from pathlib import Path

    from driver.core import AutomationEngine

# Between SIGTERM and SIGKILL for all launched apps together.
APP_GRACE_S = 3


@pytest.mark.qa("QA-SES-016")
def test_a_stop_ends_every_process_of_the_session(engine: AutomationEngine) -> None:
    before = traces()
    with neighbour():
        engine.session_start(enable_xwayland=True)
        willing = engine.app_launch("sleep infinity")
        # The leader ends at once; a member of its group ignores SIGTERM.
        engine.app_launch("bash -c '(trap \"\" TERM; exec -a stubborn-app sleep infinity) &'")
        wait_until(lambda: tagged("stubborn-app"), "the app did not start")
        started = time.monotonic()
        stopped = engine.session_stop()
        elapsed = time.monotonic() - started
    assert (stopped.stopped, stopped.kind, stopped.warnings) == (True, "virtual", [])
    assert APP_GRACE_S <= elapsed < 2 * APP_GRACE_S
    assert group(willing.pid) == {} and not tagged("stubborn-app")
    assert_nothing_left(before)
    assert not engine.session_stop().stopped


@pytest.mark.parametrize("victim", ["supervisor", "kwin_wayland"])
def test_nothing_of_a_killed_session_is_left(victim: str, engine: AutomationEngine) -> None:
    before = traces()
    engine.session_start(enable_xwayland=True)
    # Starts Xwayland, which KWin does only for the first client.
    engine.app_launch("xprop -root -spy")
    assert engine._server is not None
    leader = supervisor(engine._server.pid)
    wait_until(lambda: "Xwayland" in group(leader), "no Xwayland")
    os.kill(leader if victim == "supervisor" else group(leader)[victim], signal.SIGKILL)

    # The crashed session is still there to be stopped after a connect that fails.
    with pytest.raises(EngineError, match="Cannot reach KWin on D-Bus"):
        wait_until(lambda: not _running(leader), "the supervisor lives")
        engine.session_connect(dbus_address="unix:path=/nonexistent", wayland_display="wayland-x")
    assert engine.session_stop().stopped
    assert_nothing_left(before)


def _running(pid: int) -> bool:
    return any(process.pid == pid for process in processes())


@pytest.mark.qa("QA-SES-018")
@pytest.mark.qa("QA-SES-019")
def test_a_live_stop_releases_input_and_ends_only_its_own_apps(
    engine: AutomationEngine, tmp_path: Path
) -> None:
    log = tmp_path / "events.jsonl"

    def steps(since: int) -> list[tuple[str, str]]:
        events = of_kind(read_events(log)[since:], *BUTTON_KINDS, *KEY_KINDS)
        return [(str(e["kind"]), str(e.get("button", e.get("key")))) for e in events]

    with live_kwin() as live:
        address, display = live.dbus_address, live.wayland_display
        app = spawn_probe(dbus_address=address, wayland_display=display, log_path=log)
        try:
            engine.session_connect(dbus_address=address, wayland_display=display)
            probe = Probe.attach(engine, pid=app.pid, log_path=log, dbus_address=address)
            launched = engine.app_launch("sleep infinity")
            mark = probe.park()
            engine.pointer_hold("press", probe.center("Click Target"), "left")
            held = HeldInput(buttons=["left"], keys=["shift"])
            assert engine.keyboard_hold("press", "shift").held == held
            presses = [("button_press", "left"), ("key_press", "Shift_L")]
            wait_until(lambda: steps(mark) == presses, "the presses did not arrive")

            stopped = engine.session_stop()
            assert (stopped.kind, stopped.released) == ("live", held)
            releases = [("key_release", "Shift_L"), ("button_release", "left")]
            wait_until(lambda: steps(mark)[2:] == releases, "the releases did not arrive")
            assert group(launched.pid) == {}
            assert app.poll() is None, "an app of the user was stopped"
            assert live.process.poll() is None and live.socket_path.is_socket()
        finally:
            stop_process(app)
