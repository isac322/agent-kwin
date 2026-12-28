"""Queries of a compositor that hangs end at their bounds."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from typing import TYPE_CHECKING

import pytest
from session_harness import live_kwin
from session_support import group, stopped

from driver.core import AutomationEngine
from driver.models import WindowSelector

if TYPE_CHECKING:
    from collections.abc import Callable

    from session_harness import LiveKWin


def _connected(live: LiveKWin, stack: ExitStack) -> AutomationEngine:
    engine = AutomationEngine()
    stack.callback(engine.close)
    engine.session_connect(dbus_address=live.dbus_address, wayland_display=live.wayland_display)
    return engine


@pytest.mark.qa("QA-WIN-009")
@pytest.mark.qa("QA-ESC-012")
@pytest.mark.slow
@pytest.mark.timeout(300)
def test_stopped_kwin_times_out_every_query() -> None:
    """window_list and wayland_list, at the same time on one stopped compositor."""

    def failure(call: Callable[[], object]) -> tuple[str, float]:
        started = time.monotonic()
        with pytest.raises(RuntimeError) as raised:
            call()
        return str(raised.value), time.monotonic() - started

    with live_kwin() as live, ExitStack() as stack, ThreadPoolExecutor() as pool:
        lister, wayland = (_connected(live, stack) for _ in range(2))
        selector = WindowSelector(app_id="kcalc")
        calls: list[Callable[[], object]] = [
            lambda: lister.window_list(selector),
            wayland.wayland_list,
        ]
        with stopped(group(live.process.pid)["kwin_wayland"]):
            listed, globals_ = pool.map(failure, calls)
        assert listed[0] == "Window list unavailable: KWin query timed out after 30s"
        assert 24 <= listed[1] < 45, listed
        assert globals_[0] == "wayland-info failed: timed out after 10 seconds"
        assert 10 <= globals_[1] < 30, globals_
        # The sessions are unaffected by the failed queries.
        assert lister.window_list(selector).windows == []
        assert wayland.wayland_list(filter="wl_compositor").globals
