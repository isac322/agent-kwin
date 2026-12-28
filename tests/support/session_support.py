"""What the session tests share: the process table, leftovers, clients that leave, stubs."""

from __future__ import annotations

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, Self

from _asserts import wait_until
from host_desktop import RUNTIME

from driver._binary import BINARY
from driver.core import AutomationEngine

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import pytest

    from driver.models import AppLaunchResult

SERIALIZED = "serialized session_stop path (completed on the tool thread)"
REGISTRY = "owned-process registry path (stop cancelled before it ran; owned groups terminated)"


# -- Processes and files ---------------------------------------------------------


class Process(NamedTuple):
    pid: int
    parent: int
    group: int
    argv: list[str]

    @property
    def program(self) -> str:
        return Path(self.argv[0]).name if self.argv else ""

    def environ(self) -> list[str]:
        """``NAME=value`` entries; none if the process ended or is not ours to read."""
        try:
            content = Path(f"/proc/{self.pid}/environ").read_bytes()
        except OSError:
            return []
        return content.decode(errors="replace").split("\0")


def processes() -> list[Process]:
    """Every live process. Zombies do not count: in a container nobody may reap them.

    A process whose main thread is a zombie still lives, also for its parent, until its last thread
    has ended.
    """
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError):
            fields = (entry / "stat").read_text().rpartition(")")[2].split()
            argv = (entry / "cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
            threads = int(fields[17])
            if fields[0] not in ("Z", "X") or threads > 1:
                found.append(Process(int(entry.name), int(fields[1]), int(fields[2]), argv))
    return found


def is_gone(pid: int) -> bool:
    return all(process.pid != pid for process in processes())


@contextlib.contextmanager
def stopped(pid: int) -> Generator[Callable[[], None]]:
    """Freeze a process. Yields a function that resumes it early."""

    def resume() -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGCONT)

    os.kill(pid, signal.SIGSTOP)
    try:
        yield resume
    finally:
        resume()


def group(pgid: int) -> dict[str, int]:
    """The live members of a process group by program.

    A forked child has the name of its parent until it executes its own program. The parent, which
    has the lower PID, counts.
    """
    members = sorted((p for p in processes() if p.group == pgid), key=lambda p: -p.pid)
    return {process.program: process.pid for process in members}


def tagged(tag: str) -> set[int]:
    """The processes that carry ``tag`` in their arguments, as ``exec -a`` gives them."""
    return {p.pid for p in processes() if any(tag in arg for arg in p.argv)}


def child_with(parent: int, argument: str) -> int | None:
    return next((p.pid for p in processes() if p.parent == parent and argument in p.argv), None)


def supervisor(server: int) -> int:
    """The leader of the group of the virtual session of this server or daemon."""
    wait_until(lambda: child_with(server, "__supervisor"), "no supervisor started")
    pid = child_with(server, "__supervisor")
    assert pid is not None
    return pid


_PROGRAMS = ("kwin_wayland", "dbus-daemon", "dbus-broker", "at-spi", "Xwayland")
_PROGRAMS += ("pipewire", "wireplumber", "kcalc", "xdg-")


def traces(desktop: int | None = None) -> set[str]:
    """What sessions leave visible: their processes, sockets, displays and directories.

    ``desktop`` is the process group of a compositor that runs all the while. It and its bus start
    helpers of their own at any time, which is no trace of a session. Whatever the program starts
    is in another group.
    """
    found, own = set(), set()
    for process in processes():
        if desktop is not None and process.group == desktop:
            own.add(f"kwin-xwayland-eis-socket.{process.pid}")
        # The program itself only in its hidden roles: a test's own server is no leftover.
        elif process.program.startswith(_PROGRAMS) or any(
            arg.startswith("__") for arg in process.argv[1:2]
        ):
            found.add(f"{process.pid} {process.program}")
    patterns = {
        RUNTIME: ("wayland-agent-kwin-*", "ak-*", "kwin-xwayland-eis-socket.*", "agent-kwin-a11y*"),
        Path(tempfile.gettempdir()): ("agent-kwin-*",),
        Path("/tmp"): (".X*-lock", ".X11-unix/X*"),
    }
    for directory, names in patterns.items():
        for name in names:
            paths = directory.glob(name)
            found |= {str(path) for path in paths if path.name.removesuffix(".lock") not in own}
    return found


def assert_nothing_left(before: set[str], desktop: int | None = None) -> None:
    """Compare with ``traces(desktop)`` of before. Killed processes take a moment to go."""
    deadline = time.monotonic() + 10
    while left := traces(desktop) - before:
        assert time.monotonic() < deadline, left
        time.sleep(0.05)


@contextlib.contextmanager
def neighbour() -> Generator[int]:
    """A process of somebody else, which must survive whatever happens to a session."""
    process = subprocess.Popen(["sleep", "infinity"], start_new_session=True)
    try:
        yield process.pid
        assert process.poll() is None, "an unrelated process was killed"
    finally:
        process.kill()
        process.wait()


# -- Clients ---------------------------------------------------------------------


class Server(AutomationEngine):
    """An MCP client that reads the server's stderr and chooses how to leave."""

    def __init__(self, *command: str, env: dict[str, str] | None = None) -> None:
        super().__init__()
        pipe = subprocess.PIPE
        self.process = subprocess.Popen(
            command or (BINARY, "mcp"), stdin=pipe, stdout=pipe, stderr=pipe, env=env
        )
        self._server = self.process
        client = {"name": "session-tests", "version": "1"}
        hello = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": client}
        self._request("initialize", hello)
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        # SIGTERM first: a killed server cannot stop what it started.
        self.process.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(20)
        self.process.kill()
        self.close()

    def send_call(self, tool: str, **arguments: object) -> None:
        """Call a tool without waiting for its answer."""
        self._id += 1
        params = {"name": tool, "arguments": arguments}
        self._send({"jsonrpc": "2.0", "id": self._id, "method": "tools/call", "params": params})

    def send_long_call(self) -> None:
        """Keep the server busy with a call that no exit interrupts."""
        self.send_call("pointer_move", target={"x": 9, "y": 9}, capture={"delays_ms": [40000]})
        # Nothing outside shows that the call runs; one that waits in the queue is dropped.
        time.sleep(0.3)

    def leave(self, signum: int | None = None, timeout: float = 15) -> str:
        """Hang up, or send a signal with stdin left open; return the server's stderr."""
        assert self.process.stdin is not None and self.process.stderr is not None
        if signum is None:
            self.process.stdin.close()
        else:
            self.process.send_signal(signum)
        code = self.process.wait(timeout)
        # Ends only once every process that inherited the pipe is gone.
        stderr = self.process.stderr.read().decode()
        assert code == (0 if signum is None else 128 + signum), stderr
        assert stderr.count("agent-kwin: exit cleanup: ") == 1, stderr
        return stderr


def run_cli(
    *args: str, env: dict[str, str] | None = None, timeout: float = 60
) -> subprocess.CompletedProcess[str]:
    variables = {**os.environ, **(env or {})}
    return subprocess.run(
        [BINARY, *args], capture_output=True, text=True, timeout=timeout, env=variables, check=False
    )


def exit_code(engine: AutomationEngine, app: AppLaunchResult) -> int | None:
    """The exit code of a launched app, once it ended."""

    def entry():
        return next(entry for entry in engine.session_info().apps if entry.pid == app.pid)

    wait_until(lambda: not entry().running, f"{app.command} did not end")
    return entry().exit_code


def app_output(
    engine: AutomationEngine, command: str, env: dict[str, str] | None = None
) -> list[str]:
    """Everything that ``command`` printed in the session."""
    app = engine.app_launch(command, env=env)
    exit_code(engine, app)
    return engine.app_log(app.pid, last_n_lines=0).lines


def app_env(engine: AutomationEngine, env: dict[str, str] | None = None) -> dict[str, str]:
    """The environment of an app of the session."""
    # NUL as the end: a value may have several lines.
    lines = "\n".join(app_output(engine, "env -0", env))
    return dict(entry.split("=", 1) for entry in lines.split("\0") if "=" in entry)


# -- Stand-ins for programs --------------------------------------------------------


def install_program(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, script: str
) -> None:
    """Put a shell script first on ``PATH``."""
    directory = tmp_path / "bin"
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(f"#!/bin/bash\n{script}")
    (directory / name).chmod(0o755)
    if not os.environ["PATH"].startswith(f"{directory}:"):
        monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")


# -- The accessibility bus -----------------------------------------------------------

DIRECT_START = "AGENT_KWIN_ATSPI_DIRECT_START"
A11Y_BUS = "org.a11y.Bus"
SERVICES = {
    "launcher": f"services/{A11Y_BUS}.service",
    "registry": "accessibility-services/org.a11y.atspi.Registry.service",
}


def write_service(data_dir: Path, role: str, command: str) -> None:
    path = data_dir / "dbus-1" / SERVICES[role]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[D-BUS Service]\nName={path.stem}\nExec={command}\n")


def prepend_data_dir(monkeypatch: pytest.MonkeyPatch, data_dir: Path) -> None:
    data_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    monkeypatch.setenv("XDG_DATA_DIRS", f"{data_dir}:{data_dirs}")


def deny_activation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Have D-Bus activation of the launcher fail the way SELinux makes it fail on Fedora.

    Only the session's ``dbus-daemon`` gets the service file that cannot be executed.
    """
    program, data_dir = tmp_path / "denied-launcher", tmp_path / "denied-share"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o644)
    write_service(data_dir, "launcher", str(program))
    real = shutil.which("dbus-daemon")
    data_dirs = shlex.quote(f"{data_dir}:/usr/local/share:/usr/share")
    script = f'XDG_DATA_DIRS={data_dirs} exec {real} "$@"\n'
    install_program(tmp_path, monkeypatch, "dbus-daemon", script)


def accessibility_switch(address: str, set_to: bool | None = None) -> bool:
    """``org.a11y.Status.IsEnabled`` on a bus, after setting it if asked to."""

    def call(method: str, *args: str) -> str:
        command = ["dbus-send", f"--bus={address}", "--print-reply=literal", f"--dest={A11Y_BUS}"]
        command += ["/org/a11y/bus", f"org.freedesktop.DBus.Properties.{method}"]
        command += ["string:org.a11y.Status", "string:IsEnabled", *args]
        done = subprocess.run(command, capture_output=True, text=True, timeout=30, check=True)
        return done.stdout

    if set_to is not None:
        call("Set", f"variant:boolean:{str(set_to).lower()}")
    return call("Get").split()[-1] == "true"


@contextlib.contextmanager
def switch_off_after(address: str) -> Generator[None]:
    """The switch is kept in the user's settings, where later buses would find it on."""
    try:
        accessibility_switch(address, set_to=False)
        yield
    finally:
        with contextlib.suppress(subprocess.CalledProcessError):
            accessibility_switch(address, set_to=False)
