"""Helpers of the window tests: the window zoo in a session, comparisons with ``kwin_oracle``."""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from _suite_policy import require_or_skip
from kwin_oracle import KWinOracle
from window_zoo import MAIN_CAPTION, ZooProcess

from driver.core import AutomationEngine

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from kwin_oracle import OracleWindow

    from driver.models import SessionInfo, Window, WindowPlaceResult

STATE_TIMEOUT_S = 15.0
POLL_S = 0.1


@contextmanager
def virtual_session(**options: Any) -> Generator[AutomationEngine]:
    engine = AutomationEngine()
    try:
        engine.session_start(**options)
        yield engine
    finally:
        engine.session_stop()
        engine.close()


def session_of(engine: AutomationEngine) -> SessionInfo:
    session = engine.session_info().session
    assert session is not None
    return session


def oracle_of(engine: AutomationEngine) -> KWinOracle:
    return KWinOracle(session_of(engine).dbus_address)


@contextmanager
def running_zoo(dbus_address: str, wayland_display: str) -> Generator[ZooProcess]:
    """The window zoo with only its main window, which KWin already lists."""
    with ZooProcess(wayland_display=wayland_display, dbus_address=dbus_address) as zoo:
        zoo.expect(f"window: {MAIN_CAPTION}")
        KWinOracle(dbus_address).wait_for_windows(lambda ws: len(of(ws, zoo)) == 1)
        yield zoo


@contextmanager
def zoo_in(engine: AutomationEngine) -> Generator[ZooProcess]:
    session = session_of(engine)
    with running_zoo(session.dbus_address, session.wayland_socket) as zoo:
        yield zoo


def of(windows: list[OracleWindow], zoo: ZooProcess) -> list[OracleWindow]:
    return [window for window in windows if window.pid == zoo.pid]


def main_window(oracle: KWinOracle, zoo: ZooProcess) -> OracleWindow:
    return next(w for w in of(oracle.windows(), zoo) if w.caption == MAIN_CAPTION)


def open_window(oracle: KWinOracle, zoo: ZooProcess, command: str, title: str) -> OracleWindow:
    """Run a zoo command and return the one window that KWin added for it."""
    if command.startswith("panel"):
        status = zoo.layer_shell()
        if status != "layer-shell: available":
            why = status.removeprefix("layer-shell: unavailable: ")
            reason = f"known KWin limit: layer-shell surface unavailable: {why}"
            require_or_skip("layer-shell", reason, os.environ)
    before = {window.id for window in of(oracle.windows(), zoo)}
    zoo.command(command, f"window: {title}")
    windows = oracle.wait_for_windows(lambda ws: any(w.id not in before for w in of(ws, zoo)))
    (added,) = (window for window in of(windows, zoo) if window.id not in before)
    return added


def wait_window(
    oracle: KWinOracle, window_id: str, predicate: Callable[[OracleWindow], bool]
) -> OracleWindow:
    windows = oracle.wait_for_windows(
        lambda ws: any(w.id == window_id and predicate(w) for w in ws), interval_s=POLL_S
    )
    return next(window for window in windows if window.id == window_id)


def activate(oracle: KWinOracle, window_id: str) -> None:
    assert oracle.activate(window_id)
    wait_window(oracle, window_id, lambda window: window.active)


def settled_windows(oracle: KWinOracle) -> list[OracleWindow]:
    """KWin's windows once two readings in a row agree."""
    deadline = time.monotonic() + STATE_TIMEOUT_S
    previous = oracle.windows()
    while (current := oracle.windows()) != previous:
        assert time.monotonic() < deadline, (previous, current)
        time.sleep(POLL_S)
        previous = current
    return current


def frame_of(window: OracleWindow | None) -> tuple[int, int, int, int]:
    assert window is not None and window.frame is not None, window
    return window.frame.as_ints()


def assert_same(window: Window | None, expected: OracleWindow | None) -> None:
    """Every field of a reported window is what KWin's scripting API says."""
    assert window is not None and expected is not None, (window, expected)
    assert expected.frame is not None and expected.client is not None, expected

    def clamped(rect: tuple[int, int, int, int]) -> dict[str, int]:
        x, y, width, height = rect
        return {"x": x, "y": y, "width": max(1, width), "height": max(1, height)}

    assert window.model_dump() == {
        "id": expected.id,
        "app_id": expected.resource_class,
        "caption": expected.caption,
        "kind": expected.kind,
        "active": expected.active,
        "frame": clamped(expected.frame.as_ints()),
        "client": clamped(expected.client.as_ints()),
        "moveable": expected.moveable,
        "resizeable": expected.resizeable,
        "closeable": expected.closeable,
        "desktops": list(expected.desktops),
        "on_all_desktops": expected.on_all_desktops,
    }


def assert_readback_is_consistent(result: WindowPlaceResult, requested: dict[str, int]) -> None:
    """``applied`` and ``pending`` follow from the frame that was read back."""
    assert result.window is not None and result.observation_error is None, result
    pending = [
        field for field, value in requested.items() if getattr(result.window.frame, field) != value
    ]
    assert result.pending == pending, result
    assert result.applied.frame is (not pending), result


def assert_nothing_closed(oracle: KWinOracle, zoo: ZooProcess) -> None:
    """No window of the zoo closed, nor will one for a request that was already sent.

    A new window needs answers from KWin, and Wayland keeps the order of its events: the zoo has
    seen every earlier close request once it is there.
    """
    open_window(oracle, zoo, "utility", "Zoo Utility")
    assert [line for line in zoo.lines if "close" in line] == []
