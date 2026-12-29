"""Sessions for tests: virtual ones of the program, and a KWin of the test's own to connect to."""

from __future__ import annotations

import contextlib
import os
import select
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from kwin_oracle import KWinOracle

from driver.core import AutomationEngine

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

    from kwin_oracle import OracleWindow

    from driver.models import SessionInfo


@contextlib.contextmanager
def virtual_session(
    engine: AutomationEngine | None = None,
    *,
    screen_width: int = 1280,
    screen_height: int = 800,
    **options: Any,
) -> Generator[AutomationEngine]:
    """An engine, by default a new one, with a virtual session."""
    engine = engine or AutomationEngine()
    try:
        engine.session_start(screen_width=screen_width, screen_height=screen_height, **options)
        yield engine
    finally:
        engine.session_stop()
        engine.close()


def session_of(engine: AutomationEngine) -> SessionInfo:
    session = engine.session_info().session
    assert session is not None
    return session


@dataclass(frozen=True)
class LiveKWin:
    """A compositor that ``live_kwin`` started. ``process`` leads the group of all its programs."""

    dbus_address: str
    wayland_display: str
    socket_path: Path
    process: subprocess.Popen[bytes]

    def oracle(self) -> KWinOracle:
        return KWinOracle(self.dbus_address)

    def wait_for_windows(
        self, predicate: Callable[[list[OracleWindow]], bool], *, timeout_s: float = 15.0
    ) -> list[OracleWindow]:
        """Poll KWin's window list until ``predicate`` holds, then return it."""
        return self.oracle().wait_for_windows(predicate, timeout_s=timeout_s)


# Arguments: the socket's name, then KWin's options.
_SCRIPT = """\
set -eu
socket=$1
shift
printf 'DBUS_SESSION_BUS_ADDRESS=%s\\n' "$DBUS_SESSION_BUS_ADDRESS"
cleanup() {
    kill "$KWIN_PID" 2>/dev/null || true
    wait "$KWIN_PID" 2>/dev/null || true
}
trap cleanup EXIT TERM INT HUP
# Asking for its address starts the bus itself, from the path of this distribution.
dbus-send --session --print-reply --dest=org.a11y.Bus /org/a11y/bus \\
    org.a11y.Bus.GetAddress >/dev/null
dbus-update-activation-environment \\
    WAYLAND_DISPLAY="$socket" QT_QPA_PLATFORM=wayland ${DISPLAY:+DISPLAY="$DISPLAY"}
env -u QT_QPA_PLATFORM -u KDE_FULL_SESSION -u KDE_SESSION_VERSION \\
    kwin_wayland --no-lockscreen --socket "$socket" "$@" &
KWIN_PID=$!
# KWin takes its name on the bus after it has made the socket (#242). Calls to its other objects,
# such as EIS, then wait until it has all of them.
is_ready() {
    [ -S "$XDG_RUNTIME_DIR/$socket" ] &&
        dbus-send --session --print-reply --dest=org.freedesktop.DBus /org/freedesktop/DBus \\
            org.freedesktop.DBus.NameHasOwner string:org.kde.KWin | grep -q 'boolean true'
}
until is_ready; do
    kill -0 "$KWIN_PID" 2>/dev/null || exit 1
    sleep 0.1
done
echo READY
wait "$KWIN_PID"
"""


def opens_udmabuf() -> bool:
    return os.access("/dev/udmabuf", os.R_OK | os.W_OK)


def _renderer_env() -> dict[str, str]:
    """What the program does for its own KWin: 6.8 and later need something to render with."""
    return {} if opens_udmabuf() else {"KWIN_RENDER_NODES": "/dev/null"}


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)


@contextlib.contextmanager
def live_kwin(
    *,
    screen_size: tuple[int, int] = (1280, 800),
    x_display: str = "",
    env: Mapping[str, str] | None = None,
) -> Generator[LiveKWin]:
    """A KWin and an accessibility bus on a session bus of their own.

    KWin has one virtual output or, with ``x_display``, a window there. It is itself an
    accessible application. ``env`` is for all of the session. The process group ends with the
    block.
    """
    wayland_display = f"wayland-live-test-{os.getpid()}-{uuid4().hex}"
    socket_path = Path(os.environ["XDG_RUNTIME_DIR"]) / wayland_display
    environment = {
        **os.environ,
        **_renderer_env(),
        **(env or {}),
        "ATSPI_DBUS_IMPLEMENTATION": "dbus-daemon",
        "KWIN_WAYLAND_NO_PERMISSION_CHECKS": "1",
        "KWIN_SCREENSHOT_NO_PERMISSION_CHECKS": "1",
        "QT_LINUX_ACCESSIBILITY_ALWAYS_ON": "1",
        "QT_ACCESSIBILITY": "1",
        "XDG_CURRENT_DESKTOP": "KDE",
        "XDG_SESSION_TYPE": "wayland",
    }
    environment.pop("WAYLAND_DISPLAY", None)
    environment.pop("DISPLAY", None)
    if x_display:
        environment["DISPLAY"] = x_display
    width, height = screen_size
    options = ["--x11-display", x_display] if x_display else ["--virtual"]
    options += ["--width", str(width), "--height", str(height)]
    with tempfile.TemporaryFile() as stderr_file:
        process = subprocess.Popen(
            ["dbus-run-session", "bash", "-c", _SCRIPT, "live-kwin", wayland_display, *options],
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            env=environment,
            start_new_session=True,
        )
        assert process.stdout is not None
        try:
            output = b""
            deadline = time.monotonic() + 15
            while b"READY\n" not in output:
                ready, _, _ = select.select(
                    [process.stdout], [], [], max(deadline - time.monotonic(), 0)
                )
                chunk = os.read(process.stdout.fileno(), 4096) if ready else b""
                if not chunk:
                    stderr_file.seek(0)
                    error = stderr_file.read(500).decode(errors="replace")
                    raise RuntimeError(f"test-owned KWin failed to start: {output!r} {error}")
                output += chunk
            address = output.decode().partition("DBUS_SESSION_BUS_ADDRESS=")[2].split("\n")[0]
            yield LiveKWin(address, wayland_display, socket_path, process)
        finally:
            _terminate_process_group(process)
            process.stdout.close()
            socket_path.unlink(missing_ok=True)
            socket_path.with_name(f"{socket_path.name}.lock").unlink(missing_ok=True)
