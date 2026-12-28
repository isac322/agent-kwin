"""``session_connect``: where it finds the desktop, and what it says when there is none."""

from __future__ import annotations

import socket
import subprocess
import time
from typing import TYPE_CHECKING

import pytest
from session_harness import live_kwin

from driver.core import EngineError
from driver.models import Retention

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from session_harness import LiveKWin

    from driver.core import AutomationEngine

BUS, DISPLAY = "DBUS_SESSION_BUS_ADDRESS", "WAYLAND_DISPLAY"


@pytest.fixture(scope="class")
def live() -> Iterator[LiveKWin]:
    with live_kwin() as live:
        yield live


class TestConnect:
    @pytest.mark.qa("QA-SES-010")
    def test_the_environment_names_the_desktop(
        self, engine: AutomationEngine, live: LiveKWin, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(BUS, live.dbus_address)
        monkeypatch.setenv(DISPLAY, live.wayland_display)
        info = engine.session_connect()
        assert (info.kind, info.dbus_address) == ("live", live.dbus_address)
        assert info.wayland_socket == live.wayland_display
        # Relative names are looked up in the runtime directory.
        assert engine.wayland_list().globals

    @pytest.mark.qa("QA-SES-011")
    def test_an_unreachable_desktop_leaves_no_session(
        self,
        engine: AutomationEngine,
        live: LiveKWin,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def refusal(client: AutomationEngine, bus: str | None, display: object = None) -> str:
            with pytest.raises(EngineError) as refused:
                client.session_connect(bus, None if display is None else str(display))
            assert client.session_info().session is None
            assert not client.session_stop().stopped
            return str(refused.value)

        monkeypatch.delenv(BUS, raising=False)
        monkeypatch.delenv(DISPLAY, raising=False)
        missing = "Provide {} parameter or ensure ${} is set."
        assert refusal(engine, None) == (
            f"No D-Bus address available. {missing.format('dbus_address', BUS)}"
        )
        assert refusal(engine, "unix:path=/x") == (
            f"No Wayland display available. {missing.format('wayland_display', DISPLAY)}"
        )

        def without_kwin(bus: str) -> str:
            text = refusal(engine, bus, live.wayland_display)
            assert text.startswith(f"Cannot reach KWin on D-Bus ({bus}): "), text
            return text

        without_kwin(f"unix:path={tmp_path / 'missing'}")
        command = ["dbus-daemon", "--session", "--nofork", "--print-address"]
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as daemon:
            assert daemon.stdout is not None
            started = time.monotonic()
            assert "ServiceUnknown" in without_kwin(daemon.stdout.readline().strip())
            # A compositor can take its bus name shortly after its socket exists.
            assert 2 <= time.monotonic() - started < 6
            daemon.kill()

        def without_socket(display: object) -> str:
            text = refusal(engine, live.dbus_address, display)
            assert text.startswith(f"Cannot reach Wayland display ({display}): "), text
            return text

        without_socket("wayland-missing")
        (tmp_path / "file").touch()
        assert "is not a Unix socket" in without_socket(tmp_path / "file")
        with socket.socket(socket.AF_UNIX) as unbound:
            unbound.bind(str(tmp_path / "dead"))
            assert "Connection refused" in without_socket(tmp_path / "dead")

        with pytest.raises(EngineError, match=r"retention\.home is not available on session_conn"):
            engine.session_connect(
                live.dbus_address, live.wayland_display, retention=Retention(home=True)
            )
        assert live.process.poll() is None and live.socket_path.is_socket()
