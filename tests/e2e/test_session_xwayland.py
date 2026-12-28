"""``session_start(enable_xwayland=True)``: X11 apps in a virtual session.

``xprop`` is the independent oracle: it asks the session's X server directly.
"""

from __future__ import annotations

import os
import signal
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from host_desktop import program, service_dir, wait_until
from test_exit_cleanup_virtual import _session_pgid
from test_session_processes import _group_pids

from driver.core import AutomationEngine, EngineError
from driver.models import ElementPoint, Locator, PartialRect, Wait, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from driver.models import ElementList, SessionInfo

SOCKETS = Path("/tmp/.X11-unix")
XCB = {"QT_QPA_PLATFORM": "xcb"}
KCALC = WindowSelector(app_id="kcalc")


def _displays() -> set[str]:
    locks = {path.name for path in Path("/tmp").glob(".X*-lock")}
    return locks | {path.name for path in SOCKETS.glob("X*")}


def _key(info: SessionInfo) -> Path:
    return service_dir(info.wayland_socket) / "xauthority"


def _xprop(info: SessionInfo, name: str, key: Path | None = None) -> str:
    assert info.x11_display is not None
    env = os.environ | {"DISPLAY": info.x11_display, "XAUTHORITY": str(key or _key(info))}
    result = subprocess.run(
        ["xprop", "-root", name], env=env, capture_output=True, text=True, timeout=20
    )
    return result.stdout + result.stderr


def _env_of(engine: AutomationEngine, **env: str) -> dict[str, str]:
    app = engine.app_launch("env", env=env or None)
    wait_until(lambda: not engine.session_info().apps[-1].running, "env did not end")
    lines = engine.app_log(app.pid, last_n_lines=1000).lines
    return dict(line.split("=", 1) for line in lines if "=" in line)


@pytest.fixture
def x11(engine: AutomationEngine) -> Generator[SessionInfo]:
    before = _displays()
    yield engine.session_start(enable_xwayland=True, enable_clipboard=True)
    engine.session_stop()
    assert _displays() == before


def test_window_element_and_input_tools_drive_an_x11_app(
    engine: AutomationEngine, x11: SessionInfo, wait_for_app: Callable[[str], ElementList]
) -> None:
    assert x11.warnings == []
    engine.app_launch("kcalc", env=XCB)
    wait_for_app("kcalc")
    assert "window id # 0x" in _xprop(x11, "_NET_CLIENT_LIST"), "kcalc is no X11 client"
    (window,) = engine.window_list(filter=KCALC).windows
    assert window.active and window.caption == "KCalc"

    engine.window_place(KCALC, frame=PartialRect(x=40, y=60))
    (window,) = engine.window_list(filter=KCALC).windows
    assert (window.frame.x, window.frame.y) == (40, 60)

    # Elements report where they are, also after the move, and a click there arrives.
    seven = engine.element_query(locator=Locator(app="kcalc", query="Seven", role="button"))
    (ref,) = (element.ref for element in seven.elements)
    assert ref is not None
    engine.pointer_click(ElementPoint(ref=ref))
    engine.keyboard_type("+35")
    engine.keyboard_press("Return")
    shown = engine.element_query(
        locator=Locator(app="kcalc", query="42"), wait=Wait(timeout_ms=5000)
    )
    assert shown.wait is not None and shown.wait.satisfied, "wrong result"

    engine.window_close(KCALC)
    wait_until(lambda: not engine.window_list(filter=KCALC).windows, "kcalc did not close")


def test_the_clipboard_and_unicode_text_reach_an_x11_app(
    engine: AutomationEngine,
    x11: SessionInfo,
    wait_for_app: Callable[[str], ElementList],
    tmp_path: Path,
) -> None:
    document = tmp_path / "note.txt"
    document.write_text("from X11")
    engine.app_launch(f"kwrite {document}", env=XCB)
    wait_for_app("kwrite")
    assert "window id # 0x" in _xprop(x11, "_NET_CLIENT_LIST"), "kwrite is no X11 client"
    engine.keyboard_press("ctrl+a")
    engine.keyboard_press("ctrl+c")
    wait_until(lambda: engine.clipboard_read().text == "from X11", "nothing copied from X11")

    engine.clipboard_write("to X11 ")
    engine.keyboard_press("ctrl+v")
    engine.keyboard_type("한글🔑", method="unicode")
    engine.keyboard_press("ctrl+s")
    wait_until(
        lambda: document.read_text().strip() == "to X11 한글🔑", "the text did not arrive in X11"
    )


def test_apps_get_the_display_its_key_and_no_session_manager(
    engine: AutomationEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = {"DISPLAY": ":4242", "XAUTHORITY": "/host/key", "SESSION_MANAGER": "local/host:/x"}
    for name, value in host.items():
        monkeypatch.setenv(name, value)
    info = engine.session_start(enable_xwayland=True)
    env = _env_of(engine)
    assert env["DISPLAY"] == info.x11_display != ":4242"
    assert env["XAUTHORITY"] == str(_key(info))
    assert "SESSION_MANAGER" not in env
    # A display asked for on purpose comes with the host's key.
    env = _env_of(engine, DISPLAY=":4242")
    assert (env["DISPLAY"], env["XAUTHORITY"]) == (":4242", "/host/key")
    engine.session_stop()

    info = engine.session_start()
    assert info.x11_display is None
    assert not {"DISPLAY", "SESSION_MANAGER"} & _env_of(engine).keys()


def test_the_display_needs_its_key(x11: SessionInfo) -> None:
    assert _key(x11).stat().st_mode & 0o777 == 0o600
    assert "window id" in _xprop(x11, "_NET_SUPPORTING_WM_CHECK")
    denied = _xprop(x11, "_NET_SUPPORTING_WM_CHECK", key=Path("/nonexistent"))
    assert "unable to open display" in denied


def test_two_sessions_have_separate_displays(x11: SessionInfo) -> None:
    other = AutomationEngine()
    try:
        info = other.session_start(enable_xwayland=True)
        assert info.x11_display != x11.x11_display
        assert "window id" in _xprop(info, "_NET_SUPPORTING_WM_CHECK")
        assert "unable to open" in _xprop(info, "_NET_SUPPORTING_WM_CHECK", key=_key(x11))
    finally:
        other.close()
    assert "window id" in _xprop(x11, "_NET_SUPPORTING_WM_CHECK")


@pytest.mark.parametrize("victim", ["kwin", "supervisor", "server"])
def test_nothing_is_left_after_a_kill(engine: AutomationEngine, victim: str) -> None:
    before = _displays()
    info = engine.session_start(enable_xwayland=True)
    assert "window id" in _xprop(info, "_NET_SUPPORTING_WM_CHECK")
    server = engine._server
    assert server is not None
    leader = _session_pgid(server.pid)
    assert leader is not None
    processes = _group_pids(leader)
    names = {program(pid): pid for pid in processes}
    assert "Xwayland" in names
    if victim == "server":
        # The ordinary end of a client: SIGTERM.
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=20)
        engine._server = None
    else:
        os.kill(names["kwin_wayland"] if victim == "kwin" else leader, signal.SIGKILL)
        engine.session_stop()
    wait_until(lambda: _displays() == before, "the display is still there")
    wait_until(lambda: not _group_pids(leader), "processes are left")


def test_a_missing_xwayland_is_named(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("kwin_wayland", "dbus-daemon"):
        (tmp_path / name).symlink_to("/bin/true")
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(EngineError, match=r"Xwayland not found\. Install Xwayland"):
        engine.session_start(enable_xwayland=True)
