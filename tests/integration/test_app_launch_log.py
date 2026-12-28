"""``app_launch`` and ``app_log`` in one session.

``session.rs`` tests logs and the environment in detail, ``engine.rs`` how a command is split.
"""

from __future__ import annotations

import errno
import os
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from host_desktop import wait_until
from session_harness import live_kwin
from session_support import app_env, app_output, exit_code, processes

from driver.core import AutomationEngine, EngineError

if TYPE_CHECKING:
    from collections.abc import Iterator

ROLLBACK = "The session is still running; call session_stop to roll back."


@pytest.fixture(scope="class")
def session() -> Iterator[AutomationEngine]:
    engine = AutomationEngine()
    try:
        # A host X server must stay out of a virtual session: apps would open on the user's desktop.
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("DISPLAY", ":4242")
            engine.session_start()
        yield engine
    finally:
        engine.session_stop()
        engine.close()


class TestApps:
    @pytest.mark.qa("QA-APP-001")
    @pytest.mark.qa("QA-APP-004")
    def test_an_app_has_a_log_a_group_and_no_input(self, session: AutomationEngine) -> None:
        script = "read x; echo rc=$?; echo err >&2; exec sleep 600"
        command = f"sh -c {shlex.quote(script)}"
        app = session.app_launch(command)
        assert app.command == command and app.pid > 0
        assert app.log_uri == f"kwin://apps/{app.pid}/log"
        log = Path(app.log_path)
        wait_until(lambda: "err" in log.read_text(), "the app did not run")
        assert log.read_text() == "rc=1\nerr\n"
        assert session.app_log(app.pid).lines == ["rc=1", "err"]
        info = session.session_info()
        assert info.session is not None and log.parent == Path(info.session.artifacts_dir)
        assert [a.running for a in info.apps if a.pid == app.pid] == [True]
        assert next(p.group for p in processes() if p.pid == app.pid) == app.pid
        assert os.readlink(f"/proc/{app.pid}/fd/0") == "/dev/null"

    @pytest.mark.qa("QA-APP-003")
    def test_env_reaches_only_one_app(self, session: AutomationEngine) -> None:
        info = session.session_info().session
        assert info is not None
        env = {
            "DISPLAY": ":9",
            "WAYLAND_DISPLAY": "wayland-other",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/other",
            "FOO": "bar",
        }
        first, second = app_env(session, env), app_env(session)
        # The session bus is not negotiable.
        assert first.items() >= (env | {"DBUS_SESSION_BUS_ADDRESS": info.dbus_address}).items()
        assert "FOO" not in second and "DISPLAY" not in second
        assert second["WAYLAND_DISPLAY"] == info.wayland_socket

    @pytest.mark.qa("QA-APP-002")
    @pytest.mark.qa("QA-APP-006")
    def test_no_shell_reads_a_command(self, session: AutomationEngine, tmp_path: Path) -> None:
        marker = tmp_path / "marker"
        command = f"printf '%s\\n' 'a b' ';' touch {marker} '*' $HOME"
        expected = ["a b", ";", "touch", str(marker), "*", "$HOME"]
        assert app_output(session, command) == expected
        with pytest.raises(EngineError, match=r"No such file or directory: '\$\(touch'"):
            session.app_launch(f"$(touch {marker})")
        assert not marker.exists()

    @pytest.mark.qa("QA-APP-007")
    @pytest.mark.qa("QA-APP-008")
    def test_a_failed_launch_keeps_the_session(self, session: AutomationEngine) -> None:
        before = session.session_info()
        for command, code in (("/nonexistent/app", errno.ENOENT), ("a" * 300_000, errno.E2BIG)):
            with pytest.raises(EngineError) as failed:
                session.app_launch(f"echo {command}" if code == errno.E2BIG else command)
            text = str(failed.value)
            assert text.startswith("Failed to launch ") and f"[Errno {code}]" in text, text[-300:]
            assert text.splitlines()[-1] == ROLLBACK
        assert session.session_info().session == before.session
        assert len(session.session_info().apps) == len(before.apps)
        assert app_output(session, "echo ok") == ["ok"]


@pytest.mark.qa("QA-APP-005")
def test_an_app_on_a_desktop_keeps_its_display(
    engine: AutomationEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISPLAY", ":4242")
    with live_kwin() as live:
        engine.session_connect(live.dbus_address, live.wayland_display)
        app = engine.app_launch("printenv DISPLAY WAYLAND_DISPLAY")
        assert exit_code(engine, app) == 0
        assert engine.app_log(app.pid).lines == [":4242", live.wayland_display]
