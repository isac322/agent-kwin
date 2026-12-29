"""A session whose KWin ends by itself says so, whatever is asked of it next.

``session_harness.py`` and ``session_support.py`` have the processes, ``test_session_daemon.py``
the one-shot commands.
"""

from __future__ import annotations

import os
import shutil
import signal
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from _asserts import wait_until
from kwin_oracle import KWinOracle
from session_harness import live_kwin
from session_support import (
    assert_nothing_left,
    group,
    install_program,
    is_gone,
    supervisor,
    traces,
)

from driver.core import EngineError
from driver.models import Capture, Point

if TYPE_CHECKING:
    from pathlib import Path

    from driver.core import AutomationEngine

NEXT_STEP = "Call session_start to begin a new one."


def _leader(engine: AutomationEngine) -> int:
    assert engine._server is not None
    return supervisor(engine._server.pid)


def _refusal(engine: AutomationEngine) -> str:
    with pytest.raises(EngineError) as refused:
        engine.clipboard_read()
    return str(refused.value)


@pytest.mark.qa("QA-SES-029")
@pytest.mark.parametrize("signum", [signal.SIGSEGV, signal.SIGABRT, signal.SIGKILL])
def test_every_tool_tells_how_kwin_died(engine: AutomationEngine, signum: signal.Signals) -> None:
    before = traces()
    engine.session_start()
    os.kill(group(_leader(engine))["kwin_wayland"], signum)
    death = f"KWin died (signal: {signum.value} ({signum.name})"

    # At once, while the supervisor still ends the rest.
    with pytest.raises(EngineError) as failed:
        engine.window_list()
    assert f"The session ended: {death}" in str(failed.value)
    assert str(failed.value).count(NEXT_STEP) == 1
    # A clipboard that is off is no longer what matters.
    with pytest.raises(EngineError, match=r"^The session ended: KWin died"):
        engine.clipboard_read()
    info, text = engine.call_tool("session_info")
    assert info["session"] is None
    assert info["ended"].startswith(death)
    assert text.startswith(f"The session ended: {death}")

    stopped = engine.session_stop()
    assert stopped.stopped
    (warning,) = stopped.warnings
    assert death in warning
    assert_nothing_left(before)
    assert engine.session_info().ended is None
    assert engine.session_start().warnings == []


def test_info_alone_notices_the_death(engine: AutomationEngine) -> None:
    engine.session_start()
    os.kill(group(_leader(engine))["kwin_wayland"], signal.SIGKILL)
    death = "KWin died (signal: 9 (SIGKILL))"
    wait_until(lambda: engine.session_info().ended == death, "info does not tell")


@pytest.mark.qa("QA-SES-029")
def test_a_kwin_that_exits_by_itself(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = tmp_path / "exit"
    real = shutil.which("kwin_wayland")
    script = f'{real} "$@" & while [ ! -e {flag} ]; do sleep 0.05; done; kill $!; wait; exit 0\n'
    install_program(tmp_path, monkeypatch, "kwin_wayland", script)
    engine.session_start()
    flag.touch()
    exited = "KWin exited by itself (exit status: 0)"
    wait_until(lambda: engine.session_info().ended == exited, "KWin did not exit")


def test_a_call_during_which_kwin_dies(engine: AutomationEngine) -> None:
    """The input was sent, so the call succeeds, and its warning tells why there is no image."""
    oracle = KWinOracle(engine.session_start().dbus_address)
    kwin = group(_leader(engine))["kwin_wayland"]

    def kill_after_the_move() -> None:
        wait_until(lambda: oracle.cursor_pos() == (9, 9), "the pointer did not move")
        os.kill(kwin, signal.SIGKILL)

    with ThreadPoolExecutor(1) as pool:
        killed = pool.submit(kill_after_the_move)
        moved, _ = engine.call_tool(
            "pointer_move", target=Point(x=9, y=9), capture=Capture(delays_ms=[5000])
        )
        killed.result()
    (warning,) = [w for w in moved["warnings"] if "frame capture failed" in w]
    assert "The session ended: KWin died (signal: 9 (SIGKILL))." in warning


def test_a_supervisor_that_dies_or_hangs(engine: AutomationEngine) -> None:
    engine.session_start()
    leader = _leader(engine)
    os.kill(leader, signal.SIGKILL)
    wait_until(lambda: is_gone(leader), "the supervisor lives")
    with pytest.raises(EngineError, match=r"^The session ended: its supervisor exited"):
        engine.window_list()

    engine.session_start()
    leader = _leader(engine)
    os.kill(leader, signal.SIGSTOP)
    try:
        os.kill(group(leader)["kwin_wayland"], signal.SIGKILL)
        # What asks first cannot say that the clipboard is off either.
        wait_until(lambda: "KWin is gone" in _refusal(engine), "the death goes unnoticed")
        assert engine.session_info().ended == "KWin is gone"
        with pytest.raises(EngineError, match=r"^The session ended: KWin is gone"):
            engine.window_list()
    finally:
        os.kill(leader, signal.SIGCONT)
    assert engine.session_start().warnings == []


def test_the_kwin_of_a_connected_desktop_dies(engine: AutomationEngine) -> None:
    with live_kwin() as live:
        engine.session_connect(dbus_address=live.dbus_address, wayland_display=live.wayland_display)
        os.kill(group(live.process.pid)["kwin_wayland"], signal.SIGKILL)
        with pytest.raises(EngineError, match="KWin of the connected desktop is gone"):
            engine.window_list()
        info = engine.session_info()
        assert info.session is not None
        assert info.session.kind == "live"
        assert any("KWin of the connected desktop is gone" in w for w in info.warnings)
        assert engine.session_stop().stopped
