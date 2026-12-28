"""``agent-kwin repl`` as a process: its text, its gates, its errors and its end.

The commands take the tools' parameters and print the server's text for the same call.
``Repl`` writes a command and an unknown one, so everything before the answer to the
unknown one belongs to the command.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Self

import pytest
from kwin_oracle import KWinOracle
from probe_session import PROBE_APP, Probe, of_kind, start_probe_session

from driver._binary import BINARY
from driver.core import (
    NO_CLIPBOARD_TEXT,
    NO_INPUT_TEXT,
    SESSION_RUNNING_TEXT,
    AutomationEngine,
)
from driver.models import Locator, Point, TypedArg, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

EXIT_TIMEOUT_S = 20
_REF = re.compile(r"\be\d+\.\d+\b")


class Repl:
    """One ``agent-kwin repl`` that reads its commands from a pipe."""

    def __init__(self) -> None:
        self._stderr = tempfile.TemporaryFile("w+")  # noqa: SIM115 - closed in __exit__
        self.process = subprocess.Popen(
            [BINARY, "repl"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            text=True,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.process.kill()
        self.process.communicate()
        self._stderr.close()

    def send(self, *lines: str) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write("".join(f"{line}\n" for line in lines))
        self.process.stdin.flush()

    def line(self) -> str:
        assert self.process.stdout is not None
        return self.process.stdout.readline().removesuffix("\n")

    def run(self, command: str) -> tuple[str, str]:
        """What ``command`` printed on stdout and on stderr."""
        errors = self._stderr.seek(0, os.SEEK_END)
        self.send(command, "end_of_answer")
        lines = []
        while not (line := self.line()).startswith("Unknown command: end_of_answer."):
            assert line or self.process.poll() is None, (command, lines)
            lines.append(line)
        self._stderr.seek(errors)
        return "\n".join(lines), self._stderr.read()

    def ok(self, command: str) -> str:
        text, errors = self.run(command)
        assert errors == "", command
        return text

    def end(self) -> str:
        """Close stdin; the rest of stdout."""
        rest, _ = self.process.communicate(timeout=EXIT_TIMEOUT_S)
        assert self.process.returncode == 0
        return rest


def _alive(pid: int) -> bool:
    """Running, and no zombie: the container may have no reaper."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def _kwin_pids() -> set[int]:
    pids = set()
    for comm in Path("/proc").glob("[0-9]*/comm"):
        try:
            if comm.read_text().strip() == "kwin_wayland" and _alive(int(comm.parent.name)):
                pids.add(int(comm.parent.name))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return pids


def _wait_dead(pids: set[int]) -> None:
    deadline = time.monotonic() + 15
    while alive := {pid for pid in pids if _alive(pid)}:
        assert time.monotonic() < deadline, alive
        time.sleep(0.05)


@pytest.fixture(scope="class")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Probe]:
    engine = AutomationEngine()
    try:
        yield start_probe_session(engine, tmp_path_factory.mktemp("probe"))
    finally:
        engine.session_stop()


@pytest.fixture(scope="class")
def repl(probe: Probe) -> Iterator[Repl]:
    info = probe.engine.session_info().session
    assert info is not None
    with Repl() as repl:
        text = repl.ok(
            f"session_connect dbus_address={info.dbus_address} "
            f"wayland_display={info.wayland_socket}"
        )
        assert text.startswith("Connected to live KWin session."), text
        yield repl
        assert "Disconnected from live session." in repl.end()


class TestConnectedRepl:
    """A REPL connected to the session of the driver, whose answers it must repeat."""

    @pytest.mark.qa("QA-CLI-004")
    def test_commands_print_the_text_of_the_server(self, probe: Probe, repl: Repl) -> None:
        engine = probe.engine
        owner = ("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")
        name = json.dumps([{"type": "string", "value": "org.kde.KWin"}])
        expected = {
            "desktop_list": engine.desktop_list(),
            """window_list filter='{"kind": ["normal"]}'""": engine.window_list(
                WindowSelector(kind=["normal"])
            ),
            "wayland_list filter=wl_seat": engine.wayland_list(filter="wl_seat"),
            f"dbus_call service={owner[0]} path={owner[1]} interface={owner[2]} "
            f"method=GetNameOwner args='{name}'": engine.dbus_call(
                *owner, "GetNameOwner", [TypedArg(type="string", value="org.kde.KWin")]
            ),
            f"""element_query locator='{{"app": "{PROBE_APP}"}}'""": engine.element_query(
                Locator(app=PROBE_APP)
            ),
        }
        for command, result in expected.items():
            printed, text = (_REF.sub("e<ref>", t) for t in (repl.ok(command), result.render()))
            assert printed == text, command

    @pytest.mark.qa("QA-CLI-002")
    @pytest.mark.qa("QA-CLI-003")
    def test_objects_and_keywords_reach_the_application(self, probe: Probe, repl: Repl) -> None:
        locator = json.dumps({"app": PROBE_APP, "query": "Click Target"})
        ref = re.search(r"ref=(e\d+\.\d+)", repl.ok(f"element_query locator='{locator}'"))
        assert ref is not None
        center = probe.center("Click Target")
        mark = probe.mark()
        repl.ok(f"""pointer_click target='{{"ref": "{ref[1]}", "dx": 3}}'""")
        drag = probe.center("Drag Target")
        start, end = Point(x=drag.x - 20, y=drag.y), Point(x=drag.x + 20, y=drag.y)
        repl.ok(f"pointer_drag from='{start.model_dump_json()}' to='{end.model_dump_json()}'")
        events = probe.wait_events(lambda ev: len(of_kind(ev, "button_release")) == 2, since=mark)
        clicked = probe.to_local(center.x + 3, center.y)
        assert [(e["x"], e["y"]) for e in of_kind(events, "button_press", "button_release")] == [
            clicked,
            clicked,
            probe.to_local(start.x, start.y),
            probe.to_local(end.x, end.y),
        ]

    @pytest.mark.qa("QA-CLI-008")
    def test_nobody_can_confirm_a_close_on_the_live_desktop(self, probe: Probe, repl: Repl) -> None:
        text = repl.ok(f"""window_close window='{{"id": "{probe.window_id}"}}'""")
        assert text == (
            "window_close is disabled in live sessions: it could discard unsaved work "
            "on the real desktop. Close the window through the app's own UI instead."
        )
        assert KWinOracle(probe.dbus_address).window(probe.window_id) is not None


@pytest.mark.qa("QA-CLI-005")
@pytest.mark.qa("QA-GATE-007")
def test_errors_keep_the_session_and_the_end_of_input_stops_it() -> None:
    before = _kwin_pids()
    with Repl() as repl:
        started = repl.ok("session_start screen_width=1280 screen_height=800")
        assert started.startswith("Session started. Wayland socket: "), started
        for command, error in (
            ("session_start", SESSION_RUNNING_TEXT),
            ("clipboard_read", NO_CLIPBOARD_TEXT),
            (
                "app_launch command=/nonexistent-app",
                "Failed to launch '/nonexistent-app': [Errno 2] No such file or directory: "
                "'/nonexistent-app'\nThe session is still running; call session_stop to roll back.",
            ),
            ("app_log pid=1", "No app with PID 1. Available PIDs: []"),
        ):
            assert repl.run(command) == ("", f"Error: {error}\n")
        launched = re.search(r"\(PID=(\d+)\)", repl.ok("app_launch command='sleep 300'"))
        assert launched is not None
        session = {int(launched[1]), *(_kwin_pids() - before)}
        assert len(session) >= 2, session

        # A signal during the teardown does not cut it short.
        assert repl.process.stdin is not None
        repl.process.stdin.close()
        repl.process.stdin = None
        assert repl.line() == "Stopping session..."
        repl.process.send_signal(signal.SIGINT)
        repl.process.send_signal(signal.SIGTERM)
        assert repl.end().splitlines()[-1:] == ["Session stopped."]
        _wait_dead(session)


@pytest.mark.qa("QA-CLI-005")
def test_a_signal_ends_a_wait_and_stops_the_session() -> None:
    with Repl() as repl:
        repl.ok("session_start screen_width=1280 screen_height=800")
        repl.send(
            """element_query locator='{"query": "No Such Element"}' wait='{"timeout_ms": 60000}'"""
        )
        time.sleep(0.5)
        repl.process.send_signal(signal.SIGINT)
        rest = [repl.line() for _ in range(4)]
        assert rest == ["", "Interrupted.", "Stopping session...", "Session stopped."]


@pytest.mark.qa("QA-GATE-002")
@pytest.mark.qa("QA-INP-072")
def test_a_session_without_eis_names_the_remedy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KWin with its EIS plugin switched off: the session works, and input tools say why not."""
    (tmp_path / "kwinrc").write_text("[Plugins]\neisEnabled=false\n")
    wrapper = tmp_path / "bin" / "kwin_wayland"
    wrapper.parent.mkdir()
    wrapper.write_text(
        f'#!/bin/sh\nXDG_CONFIG_HOME={tmp_path} exec {shutil.which("kwin_wayland")} "$@"\n'
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrapper.parent}{os.pathsep}{os.environ['PATH']}")
    before = _kwin_pids()
    engine = AutomationEngine()
    with ExitStack() as stack:
        stack.callback(engine.close)
        info = engine.session_start(screen_width=1280, screen_height=800)
        kwin = _kwin_pids() - before
        assert info.input_backend is None, info
        [warning] = [w for w in info.warnings if w.startswith("No input backend available (")]
        assert "KWin EIS interface unavailable" in warning
        status = engine.session_info()
        assert "Input backend: none" in status.render().splitlines()
        errors = []
        for call in (
            lambda: engine.pointer_click(target=Point(x=10, y=10)),
            lambda: engine.keyboard_hold("press", "a"),
            lambda: engine.touch_tap(target=Point(x=10, y=10)),
        ):
            with pytest.raises(RuntimeError) as error:
                call()
            errors.append(str(error.value))
        assert errors == [NO_INPUT_TEXT] * 3
        stopped = engine.session_stop()
        assert stopped.stopped, stopped
        texts = [info.render(), status.render(), stopped.render(), *errors]
        assert not [text for text in texts if "ydotool" in text.lower()]
        _wait_dead(kwin)
