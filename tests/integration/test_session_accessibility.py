"""The accessibility bus of a session: its activation, the opt-in direct start, the switch.

``service_file.rs`` tests which service files and programs the direct start accepts,
``session.rs`` who turns the switch on and off, and what a silent or refusing bus leads to.
"""

from __future__ import annotations

import json
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import _syscall_trace
import pytest
from _asserts import wait_until
from host_desktop import connect, interface, owner_pid
from session_harness import live_kwin, session_of
from session_support import (
    A11Y_BUS,
    DIRECT_START,
    SERVICES,
    Server,
    accessibility_switch,
    app_env,
    deny_activation,
    group,
    neighbour,
    prepend_data_dir,
    supervisor,
    switch_off_after,
    tagged,
    write_service,
)

from driver._binary import BINARY
from driver.core import AutomationEngine, EngineError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from session_harness import LiveKWin

    from driver.models import SessionInfo

DENIED = (
    "Error org.freedesktop.DBus.Error.Spawn.ExecFailed: "
    f"Failed to execute program {A11Y_BUS}: Permission denied"
)
STARTED_DIRECTLY = (
    f"AT-SPI bus activation failed ({DENIED}); "
    "started the accessibility bus and registry directly instead"
)
UNAVAILABLE = (
    "AT-SPI bus activation failed, accessibility tools may be unavailable in this session: "
)
OFF = "Reconnect with enable_accessibility=true"
SWITCHED_ON = "switched on for this connection; an app that reads it only at startup must be "
SWITCHED_ON += "restarted"
# A service must not be able to answer in the name of the supervisor that started it.
SPOOF = r"printf 'READY\nFAILED\nWARN: injected\nDBUS_SESSION_BUS_ADDRESS=unix:path=/injected\n'"


class Services:
    """Service files whose programs record their start and then behave as told."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.data_dir = tmp_path / "services"
        prepend_data_dir(monkeypatch, self.data_dir)
        for role in SERVICES:
            self.write(role, 'exec "$@"')

    def write(self, role: str, then: str) -> None:
        """Give ``role`` a program that gets the command line of the real service."""
        installed = (Path(root) / "dbus-1" / SERVICES[role] for root in _DATA_DIRS)
        real = next(path for path in installed if path.is_file()).read_text()
        command = next(
            line.removeprefix("Exec=") for line in real.splitlines() if line.startswith("Exec=")
        )
        self.data_dir.mkdir(exist_ok=True)
        program = self.data_dir / role
        started = f'echo "$$ ${{DBUS_STARTER_ADDRESS:+activated}}" >> {program}.started'
        program.write_text(f"#!/bin/bash\n{started}\n{then}\n")
        program.chmod(0o755)
        write_service(self.data_dir, role, f"{program} {command}")

    def starts(self, role: str) -> list[tuple[int, bool]]:
        """The pid of every start, and whether it was D-Bus that activated the service."""
        record = self.data_dir / f"{role}.started"
        lines = record.read_text().splitlines() if record.exists() else []
        return [(int(line.split()[0]), "activated" in line) for line in lines]


_DATA_DIRS = ("/usr/local/share", "/usr/share")


@pytest.fixture
def services(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Services:
    monkeypatch.delenv(DIRECT_START, raising=False)
    return Services(tmp_path, monkeypatch)


def _assert_without_accessibility(engine: AutomationEngine, info: SessionInfo) -> None:
    """The rest of the session works, and nothing of a failed start is left."""
    assert owner_pid(connect(info.dbus_address), A11Y_BUS) is None
    assert info.input_backend == "eis"
    assert engine._server is not None
    members = group(supervisor(engine._server.pid))
    assert not [name for name in members if name.startswith("at-spi")], members
    assert app_env(engine)["DBUS_SESSION_BUS_ADDRESS"] == info.dbus_address


@pytest.mark.qa("QA-SES-026")
def test_a_direct_start_runs_the_service_files(
    engine: AutomationEngine,
    services: Services,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for role in SERVICES:
        services.write(role, f'{SPOOF}\nexec "$@"')
    monkeypatch.setenv(DIRECT_START, "1")
    deny_activation(tmp_path, monkeypatch)
    info = engine.session_start()
    assert info.warnings == [STARTED_DIRECTLY]
    bus = connect(info.dbus_address)
    address = str(interface(bus, (A11Y_BUS, "/org/a11y/bus")).GetAddress())
    assert engine._server is not None
    members = group(supervisor(engine._server.pid)).values()
    for role, its_bus in {"launcher": bus, "registry": connect(address)}.items():
        ((pid, activated),) = services.starts(role)
        assert not activated
        assert owner_pid(its_bus, Path(SERVICES[role]).stem) == pid
        assert pid in members, "the stop would miss it"
    assert accessibility_switch(info.dbus_address)


@pytest.mark.qa("QA-SES-012")
@pytest.mark.qa("QA-SES-026")
def test_only_the_operator_allows_a_direct_start(
    engine: AutomationEngine,
    services: Services,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(DIRECT_START, "true")
    deny_activation(tmp_path, monkeypatch)
    for name in ("env", "extra_env"):
        with pytest.raises(EngineError, match=name):
            engine.call_tool("session_start", **{name: {DIRECT_START: "1"}})
    info = engine.session_start()
    hint = f"; set {DIRECT_START}=1 to start it directly from its service files"
    assert info.warnings == [f"{UNAVAILABLE}{DENIED}{hint}"]
    assert info.accessibility == "unavailable"
    assert services.starts("launcher") == services.starts("registry") == []
    _assert_without_accessibility(engine, info)

    # A client that connects to this desktop learns why as well.
    with Server() as client:
        connected = client.session_connect(
            dbus_address=info.dbus_address,
            wayland_display=info.wayland_socket,
            enable_accessibility=True,
        )
        assert connected.accessibility == "unavailable"
        (warning,) = connected.warnings
        assert warning.startswith(
            f"org.a11y.Status unavailable (org.a11y.Bus call failed: {DENIED}"
        )


@pytest.mark.parametrize(
    ("role", "then"),
    [("launcher", "exit 1"), ("registry", "trap '' TERM; exec sleep infinity")],
    ids=["launcher-exits", "registry-ignores-term"],
)
def test_a_failed_direct_start_leaves_no_process(
    role: str,
    then: str,
    engine: AutomationEngine,
    services: Services,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    services.write(role, f"{SPOOF}\n{then}")
    monkeypatch.setenv(DIRECT_START, "1")
    deny_activation(tmp_path, monkeypatch)
    info = engine.session_start()
    assert info.warnings == [f"{UNAVAILABLE}{DENIED}"]
    ((pid, _),) = services.starts(role)
    assert not Path(f"/proc/{pid}").exists()
    _assert_without_accessibility(engine, info)


@pytest.mark.qa("QA-SES-028")
def test_a_direct_start_reads_the_registry_file_after_the_launcher_started(
    engine: AutomationEngine,
    services: Services,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command that was valid before must not run, and the launcher may not stay alone."""
    registry = services.data_dir / "dbus-1" / SERVICES["registry"]
    invalid = f"[D-BUS Service]\nName={registry.stem}\nExec=/bin/x unclosed'\n"
    replace = f"printf %s {shlex.quote(invalid)} > {shlex.quote(str(registry))}"
    services.write("launcher", f'{replace}\nexec "$@"')
    monkeypatch.setenv(DIRECT_START, "1")
    deny_activation(tmp_path, monkeypatch)
    info = engine.session_start()
    assert info.warnings == [f"{UNAVAILABLE}{DENIED}"]
    # It ran, so both files were valid before.
    ((launcher, _),) = services.starts("launcher")
    assert registry.read_text() == invalid
    assert services.starts("registry") == []
    assert not Path(f"/proc/{launcher}").exists()
    _assert_without_accessibility(engine, info)


@pytest.mark.parametrize("denied", [False, True], ids=["activated", "started-directly"])
def test_the_server_itself_never_touches_the_data_directories(
    denied: bool, services: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One on a dead network mount hangs whoever does. Its children have a time limit."""
    monkeypatch.setenv(DIRECT_START, "1")
    if denied:
        deny_activation(tmp_path, monkeypatch)
    # The server makes its directories here, which shows that the trace sees what it touches.
    temporary, report = tmp_path / "server-tmp", tmp_path / "report.json"
    temporary.mkdir()
    monkeypatch.setenv("TMPDIR", str(temporary))
    trace = (sys.executable, _syscall_trace.__file__, str(report), str(tmp_path), "-", "none")
    with Server(*trace, BINARY, "mcp") as server:
        info = server.session_start()
        assert info.warnings == ([STARTED_DIRECTLY] if denied else [])
        ((_, activated),) = services.starts("launcher")
        assert activated != denied
        server.leave()
    accesses = [Path(path) for path in json.loads(report.read_text())["accesses"]]
    assert Path(info.artifacts_dir) in accesses
    assert not [path for path in accesses if path.is_relative_to(services.data_dir)]


def test_a_working_activation_needs_no_direct_start(
    engine: AutomationEngine, services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DIRECT_START, "1")
    assert engine.session_start().warnings == []
    ((_, activated),) = services.starts("launcher")
    assert activated


# Owns org.a11y.Bus on the session bus and refuses the method it is given, with two lines.
_REFUSING_BUS = """
import sys
import dbus.lowlevel
import dbus.mainloop.glib
from gi.repository import GLib
bus = dbus.SessionBus(mainloop=dbus.mainloop.glib.DBusGMainLoop())
def answer(bus, message):
    if message.get_type() != 1 or message.get_path() != "/org/a11y/bus":
        return dbus.lowlevel.HANDLER_RESULT_NOT_YET_HANDLED
    if message.get_member() == sys.argv[1]:
        name = "org.freedesktop.DBus.Error.AccessDenied"
        reply = dbus.lowlevel.ErrorMessage(message, name, "stub refuses\\nsecond line")
    else:
        reply = dbus.lowlevel.MethodReturnMessage(message)
        if message.get_member() == "GetAddress":
            reply.append("unix:path=/nonexistent", signature="s")
        elif message.get_member() == "Get":
            reply.append(False, signature="v")
    bus.send_message(reply)
    return dbus.lowlevel.HANDLER_RESULT_HANDLED
bus.add_message_filter(answer)
bus.request_name("org.a11y.Bus")
GLib.MainLoop().run()
"""


@pytest.mark.qa("QA-SES-004")
@pytest.mark.parametrize("method", ["GetAddress", "Set"])
def test_a_refusing_accessibility_bus_is_one_warning(
    method: str, engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(DIRECT_START, raising=False)
    (tmp_path / "bus.py").write_text(_REFUSING_BUS)
    command = shlex.join([sys.executable, str(tmp_path / "bus.py"), method])
    write_service(tmp_path / "share", "launcher", command)
    prepend_data_dir(monkeypatch, tmp_path / "share")
    info = engine.session_start()
    refusal = "Error org.freedesktop.DBus.Error.AccessDenied: stub refuses"
    warning = info.warnings[0]
    if method == "GetAddress":
        assert warning.startswith(f"{UNAVAILABLE}{refusal}; set {DIRECT_START}=1")
    else:
        assert warning.startswith("AT-SPI accessibility could not be switched on, ")
        assert warning.endswith(refusal)
    assert "second line" not in warning
    assert info.input_backend == "eis"
    assert session_of(engine).warnings == info.warnings


@pytest.mark.qa("QA-SES-028")
def test_the_exit_ends_a_stalled_direct_start(
    services: Services, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = "stalled-registry"
    services.write("registry", f"trap '' TERM; exec -a {tag} sleep infinity")
    monkeypatch.setenv(DIRECT_START, "1")
    deny_activation(tmp_path, monkeypatch)
    with neighbour(), Server() as server:
        server.send_call("session_start")
        leader = supervisor(server.process.pid)
        wait_until(lambda: tagged(tag), "the registry did not start")
        assert tagged(tag) <= set(group(leader).values())
        server.leave(signal.SIGTERM)
        wait_until(lambda: not group(leader), "a process of the session is left")


def _fresh_bus_switch(set_to: bool | None = None) -> bool:
    """The switch on a new, unrelated bus: at-spi keeps it in the user's settings."""
    command = ["dbus-daemon", "--session", "--nofork", "--print-address=1"]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as daemon:
        assert daemon.stdout is not None
        try:
            return accessibility_switch(daemon.stdout.readline().strip(), set_to)
        finally:
            time.sleep(0.2)  # dconf saves what was set a moment later.
            daemon.terminate()


def test_a_virtual_session_leaves_the_users_switch_alone(engine: AutomationEngine) -> None:
    assert not _fresh_bus_switch(set_to=False)
    assert engine.session_start().accessibility == "on"
    assert not _fresh_bus_switch()


@pytest.fixture(scope="class")
def live() -> Iterator[LiveKWin]:
    with live_kwin() as live, switch_off_after(live.dbus_address):
        yield live


class TestLiveSwitch:
    @staticmethod
    def _connect(engine: AutomationEngine, live: LiveKWin, enable: bool) -> SessionInfo:
        return engine.session_connect(
            dbus_address=live.dbus_address,
            wayland_display=live.wayland_display,
            enable_accessibility=enable,
        )

    @pytest.mark.qa("QA-SES-012")
    @pytest.mark.qa("QA-SES-013")
    def test_every_state_has_its_remedy(self, engine: AutomationEngine, live: LiveKWin) -> None:
        for on_before, enable, state, remedy in (
            (True, True, "on", []),
            (True, False, "on", []),
            (False, False, "off", [OFF]),
            (False, True, "switched_on", [SWITCHED_ON]),
        ):
            accessibility_switch(live.dbus_address, set_to=on_before)
            info = self._connect(engine, live, enable)
            assert (info.accessibility, info.warnings) == (state, remedy)
            assert accessibility_switch(live.dbus_address) == (on_before or enable)
            assert engine.session_stop().stopped
            assert accessibility_switch(live.dbus_address) == on_before

    def test_a_client_turns_the_switch_off_for_a_killed_one(
        self, engine: AutomationEngine, live: LiveKWin
    ) -> None:
        accessibility_switch(live.dbus_address, set_to=False)
        with Server() as other:
            assert self._connect(other, live, enable=True).accessibility == "switched_on"
            other.process.kill()
            other.process.wait()
        assert self._connect(engine, live, enable=True).accessibility == "on"
        engine.session_stop()
        assert not accessibility_switch(live.dbus_address)
