"""``session_start``: its environment, what makes it fail, and two sessions at once.

``session.rs`` tests the environment and the handshake in detail, ``supervisor.rs`` how the
supervisor waits for KWin.
"""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import tempfile
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _asserts import wait_until
from host_desktop import pactl, service_dir
from session_harness import live_kwin
from session_support import (
    Process,
    Server,
    app_env,
    assert_nothing_left,
    child_with,
    exit_code,
    group,
    install_program,
    neighbour,
    run_cli,
    supervisor,
    tagged,
    traces,
)

from driver.core import SESSION_RUNNING_TEXT, AutomationEngine, EngineError
from driver.models import ScreenSize

if TYPE_CHECKING:
    from collections.abc import Iterator

    from driver.models import SessionInfo

KWALLETRC = "[Wallet]\nEnabled=false\nFirst Use=false\nLaunch Manager=false\n"
# Of the binary: for the whole handshake, and for KWin's bus name after its socket.
HANDSHAKE_DEADLINE_S = 60
BUS_NAME_DEADLINE_S = 30


@pytest.mark.qa("QA-SES-001")
@pytest.mark.qa("QA-SES-003")
@pytest.mark.qa("QA-SES-007")
def test_a_session_ignores_the_environment_of_the_desktop(
    engine: AutomationEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    desktop = {
        "DISPLAY": ":4242",
        "WAYLAND_DISPLAY": "host-wayland-0",
        "KDE_FULL_SESSION": "host-value",
        "KDE_SESSION_VERSION": "5",
        "XKB_DEFAULT_VARIANT": "dvorak",
        "QT_ACCESSIBILITY": "0",
        "QT_QPA_PLATFORM": "xcb",
    }
    for name, value in desktop.items():
        monkeypatch.setenv(name, value)
    host = dict(os.environ)
    info = engine.session_start()
    assert info.screen == ScreenSize(width=1920, height=1080)
    assert info.home_dir is None and not info.clipboard

    assert engine._server is not None
    pid = group(supervisor(engine._server.pid))["kwin_wayland"]
    entries = Process(pid, 0, 0, []).environ()
    kwin = dict(entry.split("=", 1) for entry in entries if entry)
    config = Path(kwin.pop("XDG_CONFIG_HOME"))
    assert config.parent == Path(tempfile.gettempdir())
    assert (config / "kwalletrc").read_text() == KWALLETRC
    expected = {
        "XDG_SESSION_TYPE": "wayland",
        "XDG_CURRENT_DESKTOP": "KDE",
        "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
        "QT_ACCESSIBILITY": "1",
        "ATSPI_DBUS_IMPLEMENTATION": "dbus-daemon",
        "KWIN_SCREENSHOT_NO_PERMISSION_CHECKS": "1",
        "KWIN_WAYLAND_NO_PERMISSION_CHECKS": "1",
        "KWIN_XKB_DEFAULT_KEYMAP": "1",
        "XKB_DEFAULT_LAYOUT": "us",
        "DBUS_SESSION_BUS_ADDRESS": info.dbus_address,
        "HOME": host["HOME"],
    }
    assert kwin.items() >= expected.items()
    removed = desktop.keys() - {"QT_ACCESSIBILITY"}
    assert not removed & kwin.keys()

    services = service_dir(info.wayland_socket)
    expected = host | {
        "WAYLAND_DISPLAY": info.wayland_socket,
        "DBUS_SESSION_BUS_ADDRESS": info.dbus_address,
        "QT_QPA_PLATFORM": "wayland",
        "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
        "QT_ACCESSIBILITY": "1",
        "ALSA_CONFIG_PATH": f"{services}/sound/config/asound.conf",
        "PIPEWIRE_REMOTE": f"{services}/pipewire-0",
        "PULSE_SERVER": f"unix:{services}/pulse/native",
    }
    del expected["DISPLAY"]
    assert app_env(engine) == expected
    engine.session_stop()
    assert not config.exists()


@pytest.mark.qa("QA-GATE-003")
def test_a_running_session_refuses_another(engine: AutomationEngine) -> None:
    info = engine.session_start()
    with pytest.raises(EngineError) as refused:
        engine.session_start(screen_width=640, screen_height=480)
    assert str(refused.value) == SESSION_RUNNING_TEXT
    with pytest.raises(EngineError) as refused:
        engine.session_connect(dbus_address=info.dbus_address, wayland_display=info.wayland_socket)
    assert str(refused.value) == SESSION_RUNNING_TEXT
    assert engine.session_info().session == info
    assert engine.window_list().windows == []

    with Server() as client:
        address, display = info.dbus_address, info.wayland_socket
        connected = client.session_connect(dbus_address=address, wayland_display=display)
        with pytest.raises(EngineError) as refused:
            client.session_start()
        assert str(refused.value) == SESSION_RUNNING_TEXT
        assert client.session_info().session == connected


def test_two_sessions_share_nothing(engine: AutomationEngine) -> None:
    with Server() as other:
        first = engine.session_start(enable_xwayland=True)
        second = other.session_start(enable_xwayland=True)
        assert first.warnings == second.warnings == []
        assert first.x11_display != second.x11_display
        engine.app_launch("paplay --raw /dev/zero")

        def streams(info: SessionInfo) -> str:
            server = f"unix:{service_dir(info.wayland_socket)}/pulse/native"
            return pactl(server, "list", "short", "sink-inputs")

        wait_until(lambda: streams(first), "the app does not play")
        assert streams(second) == ""

        def opens(display: SessionInfo, key: SessionInfo) -> bool:
            assert display.x11_display is not None
            authority = service_dir(key.wayland_socket) / "xauthority"
            env = {"DISPLAY": display.x11_display, "XAUTHORITY": str(authority)}
            return exit_code(engine, engine.app_launch("xprop -root", env=env)) == 0

        assert opens(first, key=first) and opens(second, key=second)
        assert not opens(second, key=first)
        other.session_stop()
        assert opens(first, key=first) and streams(first)


def test_a_missing_program_is_named(tmp_path: Path) -> None:
    for name, options in (
        ("kwin_wayland", ()),
        ("dbus-daemon", ()),
        ("Xwayland", ("--enable-xwayland",)),
    ):
        failed = run_cli("session", "start", *options, env={"PATH": str(tmp_path)})
        assert failed.returncode == 1
        assert f"{name} not found. Install {name} (e.g. 'sudo pacman -S " in failed.stderr
        (tmp_path / name).symlink_to("/bin/true")


# -- A KWin that fails -------------------------------------------------------------------

# Creates the file of the socket that it was asked for.
EARLY_SOCKET = 'while [ "$1" != --socket ]; do shift; done; : > "$XDG_RUNTIME_DIR/$2"\n'


class Start:
    """A ``session_start`` in the background that has to fail and to leave nothing."""

    def __init__(self, engine: AutomationEngine, desktop: int | None = None) -> None:
        self._engine = engine
        self._desktop = desktop
        self._before = traces(desktop)
        self._error: EngineError | None = None
        self._elapsed = 0.0
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        started = time.monotonic()
        try:
            self._engine.session_start()
        except EngineError as error:
            self._error = error
        self._elapsed = time.monotonic() - started

    def begin(self) -> int:
        """Return the pid of the supervisor."""
        self._thread.start()
        wait_until(lambda: self._engine._server, "no server")
        assert self._engine._server is not None
        return supervisor(self._engine._server.pid)

    def failure(self) -> tuple[str, float]:
        self._thread.join(HANDSHAKE_DEADLINE_S + 30)
        # Looked at before a stop or an exit can clean up.
        assert_nothing_left(self._before, self._desktop)
        assert not tagged("kwin-stub")
        assert self._error is not None, "the start succeeded or still runs"
        assert self._engine.session_info().session is None
        return str(self._error), self._elapsed


@pytest.fixture
def start(engine: AutomationEngine) -> Iterator[Start]:
    with neighbour():
        yield Start(engine)


@pytest.mark.qa("QA-SES-008")
def test_a_kwin_that_exits_fails_the_start_with_its_words(
    start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when a child of it keeps its output open, and without words of sound probes."""
    probed = tmp_path / "probed"
    sound = f"touch {probed}\necho probe-out\necho probe-err >&2\nexit 1\n"
    install_program(tmp_path, monkeypatch, "wpctl", sound)
    words = "yes 'kwin noise' | head -n 100000 >&2\necho 'the end' >&2\nexit 4\n"
    holder = "(trap '' TERM; exec -a kwin-stub sleep infinity) &\n"
    wait = f"while [ ! -e {probed} ]; do sleep 0.05; done\n"
    install_program(tmp_path, monkeypatch, "kwin_wayland", holder + wait + words)
    start.begin()
    text, elapsed = start.failure()
    assert text.startswith("KWin failed to start. stderr: [...]")
    # The sound servers write to the same output, also after KWin's last words.
    assert "\nthe end\n" in text and "\nkwin_wayland exited before creating socket" in text
    assert "probe-" not in text
    assert len(text) < 5000 and elapsed < BUS_NAME_DEADLINE_S


def test_a_kwin_that_dies_before_it_has_its_bus_name_fails_the_start(
    start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The socket alone is not a running KWin."""
    stub = f"{EARLY_SOCKET}exec -a kwin-stub sleep infinity\n"
    install_program(tmp_path, monkeypatch, "kwin_wayland", stub)
    start.begin()
    wait_until(lambda: tagged("kwin-stub"), "the stub did not start")
    for pid in tagged("kwin-stub"):
        os.kill(pid, signal.SIGKILL)
    text, elapsed = start.failure()
    assert "exited before registering org.kde.KWin on the session bus" in text
    assert elapsed < BUS_NAME_DEADLINE_S


def test_a_killed_supervisor_fails_the_start(
    start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_program(tmp_path, monkeypatch, "kwin_wayland", "exec -a kwin-stub sleep infinity\n")
    leader = start.begin()
    wait_until(lambda: tagged("kwin-stub"), "the stub did not start")
    os.kill(leader, signal.SIGKILL)
    text, elapsed = start.failure()
    assert text.startswith("KWin failed to start") and elapsed < BUS_NAME_DEADLINE_S


@pytest.mark.slow
def test_a_kwin_that_never_gets_its_bus_name_fails_the_start(
    start: Start, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waits for the 30 s that KWin gets, on a bus that stopped answering."""
    stub = f"{EARLY_SOCKET}exec -a kwin-stub sleep infinity\n"
    install_program(tmp_path, monkeypatch, "kwin_wayland", stub)
    leader = start.begin()
    wait_until(lambda: tagged("kwin-stub"), "the stub did not start")
    daemon = child_with(leader, "--session")
    assert daemon is not None
    os.kill(daemon, signal.SIGSTOP)
    text, elapsed = start.failure()
    assert "did not receive READY signal" in text and "org.kde.KWin" in text
    assert BUS_NAME_DEADLINE_S - 1 < elapsed < HANDSHAKE_DEADLINE_S


@pytest.mark.slow
@pytest.mark.timeout(180)
def test_a_supervisor_that_hangs_fails_the_start(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waits for the 60 s of the handshake. A stopped process acts on SIGKILL only."""
    with live_kwin() as live:
        start = Start(engine, live.process.pid)
        install_program(tmp_path, monkeypatch, "kwin_wayland", "exec -a kwin-stub sleep infinity\n")
        leader = start.begin()
        wait_until(lambda: tagged("kwin-stub"), "the stub did not start")
        os.kill(leader, signal.SIGSTOP)
        text, elapsed = start.failure()
        assert text.startswith("KWin failed to start") and elapsed >= HANDSHAKE_DEADLINE_S
        assert live.process.poll() is None and live.socket_path.is_socket()


def test_the_start_waits_for_the_bus_name_of_kwin(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The input interface lives under that name, which comes after the socket."""
    go, waiting = tmp_path / "go", tmp_path / "waiting"
    real = shlex.quote(shutil.which("kwin_wayland") or "")
    stub = f'args=("$@")\n{EARLY_SOCKET}touch {waiting}\n'
    stub += f'while [ ! -e {go} ]; do sleep 0.05; done\nrm "$XDG_RUNTIME_DIR/$2"\n'
    install_program(tmp_path, monkeypatch, "kwin_wayland", f'{stub}exec {real} "${{args[@]}}"\n')
    started = []
    worker = threading.Thread(target=lambda: started.append(engine.session_start()))
    worker.start()
    try:
        wait_until(waiting.exists, "the stub did not start")
        worker.join(1.5)
        assert worker.is_alive(), "session_start did not wait"
    finally:
        go.touch()
        worker.join()
    assert started[0].input_backend == "eis"
