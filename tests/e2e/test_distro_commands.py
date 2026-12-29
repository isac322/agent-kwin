"""Every tool against the distribution's KWin, as a person runs it: one command per call."""

from __future__ import annotations

import json
import re
import subprocess
from typing import TYPE_CHECKING, Any

import pytest
from kwin_oracle import KWinOracle
from tool_surface import TOOL_NAMES
from visual_harness import captures_virtual_outputs, requires_native_capture

from driver._binary import BINARY

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

# wayland-info numbers the image descriptions of each client.
_CLIENT_IMAGE_DESCRIPTION_ID = re.compile(r"(image description id: )\d+$")
_GLOBAL = re.compile(r"interface: '([^']+)',\s+version:\s+(\d+),\s+name:\s+(\d+)$")
# Interfaces whose details wayland-info prints only since wayland-utils 1.3.0.
_NEW_DETAILS = {"wp_color_manager_v1", "wp_color_representation_manager_v1"}


class Commands:
    """Runs ``agent-kwin`` commands and records which tools they were."""

    def __init__(self) -> None:
        self.tools: set[str] = set()

    def run(self, *arguments: str, session: str = "e2e") -> subprocess.CompletedProcess[str]:
        self.tools.add("_".join(arguments[:2]))
        command = [BINARY, "--session", session, "--json", *arguments]
        return subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)

    def __call__(self, *arguments: str, session: str = "e2e") -> dict[str, Any]:
        done = self.run(*arguments, session=session)
        assert done.returncode == 0, (arguments, done)
        return json.loads(done.stdout)


@pytest.fixture(scope="class")
def commands() -> Commands:
    return Commands()


@pytest.fixture(scope="class")
def session(commands: Commands) -> Iterator[dict[str, Any]]:
    try:
        yield commands("session", "start", "--enable-clipboard")
    finally:
        commands("session", "stop")


def _sections(lines: list[str]) -> list[list[str]]:
    """The line of each global with the detail lines below it."""
    sections: list[list[str]] = []
    for line in lines:
        if line.startswith("interface: "):
            sections.append([])
        sections[-1].append(_CLIENT_IMAGE_DESCRIPTION_ID.sub(r"\1N", line))
    return sections


class TestCommands:
    def test_every_tool_runs_as_a_command(
        self, commands: Commands, session: dict[str, Any]
    ) -> None:
        """``session connect`` attaches a second session to the first one."""
        pid = commands("app", "launch", "kcalc")["pid"]
        # The app lists its elements before KWin has its window.
        oracle = KWinOracle(session["dbus_address"])
        oracle.wait_for_windows(lambda windows: any(w.pid == pid for w in windows))
        locator = ("--locator", "app=kcalc,query=Seven")
        found = commands("element", "query", *locator, "--wait", '{"timeout_ms": 15000}')
        ref = next(e["ref"] for e in found["elements"] if e["name"] == "Seven" and e["rect"])
        [window] = commands("window", "list")["windows"]
        selector = f"id={window['id']}"

        commands("session", "info")
        commands("app", "log", str(pid))
        commands("element", "act", ref, "Press")
        commands("desktop", "list")
        commands("window", "focus", selector)
        frame = {"x": 10, "y": 10, "width": window["frame"]["width"] + 60}
        placed = commands("window", "place", selector, "--frame", json.dumps(frame))
        assert placed["applied"]["frame"] is True, placed
        assert frame.items() <= placed["window"]["frame"].items(), placed

        self._capture(commands)

        commands("pointer", "move", ref)
        commands("pointer", "click", f"{ref}+2,-2", "--count", "2")
        commands("pointer", "scroll", "900,700", "3")
        commands("pointer", "drag", "900,700", "950,720")
        commands("pointer", "hold", "press", "900,700")
        commands("pointer", "hold", "release", "900,700")
        commands("keyboard", "press", "Escape")
        commands("keyboard", "type", "12")
        commands("keyboard", "hold", "press", "shift")
        commands("keyboard", "hold", "release", "shift")
        commands("touch", "tap", "900,700")
        commands("touch", "swipe", "900,700", "950,700")
        commands("touch", "pinch", "900,600", "100", "40")
        commands("clipboard", "write", "héllo")
        assert commands("clipboard", "read")["text"] == "héllo"
        commands("wayland", "list")
        commands("dbus", "call", "org.kde.KWin", "/KWin", "org.kde.KWin", "currentDesktop")

        address = ("--dbus-address", session["dbus_address"])
        display = ("--wayland-display", session["wayland_socket"])
        connected = commands("session", "connect", *address, *display, session="live")
        assert (connected["kind"], connected["input_backend"]) == ("live", "eis"), connected
        assert commands("session", "stop", session="live")["stopped"] is True

        commands("window", "close", selector)
        oracle.wait_for_windows(lambda windows: all(w.id != window["id"] for w in windows))
        assert commands.tools | {"screen_capture"} == set(TOOL_NAMES)

    @staticmethod
    def _capture(commands: Commands) -> None:
        region = ("--region", "0,0,200,100")
        if captures_virtual_outputs():
            image = commands("screen", "capture", *region)
            assert (image["width"], image["height"]) == (200, 100), image
        # KWin 6.8 and later do not survive the question without /dev/udmabuf.
        elif not requires_native_capture():
            refused = commands.run("screen", "capture", *region)
            assert refused.returncode == 1 and "ScreenShot2" in refused.stderr, refused

    @pytest.mark.qa("QA-ESC-010")
    def test_wayland_list_equals_wayland_info(
        self, commands: Commands, session: dict[str, Any]
    ) -> None:
        listed = commands("wayland", "list")
        oracle = subprocess.run(
            ["env", f"WAYLAND_DISPLAY={session['wayland_socket']}", "wayland-info"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            check=True,
        ).stdout.splitlines()
        ours, theirs = _sections(listed["lines"]), _sections(oracle)
        for our, their in zip(ours, theirs, strict=True):
            match = _GLOBAL.match(their[0])
            assert match is not None, their
            if match[1] in _NEW_DETAILS and len(their) == 1:
                assert our[0] == their[0]
            else:
                assert our == their
        globals_ = [match.groups() for line in oracle if (match := _GLOBAL.match(line))]
        assert [
            (g["interface"], str(g["version"]), str(g["name"])) for g in listed["globals"]
        ] == globals_
        names = {name for name, _, _ in globals_}
        assert {"wl_compositor", "wl_seat", "wl_output", "zxdg_output_manager_v1"} <= names

    @pytest.mark.qa("QA-ESC-008")
    def test_dbus_call_finds_the_methods_kwin_declares(
        self, commands: Commands, session: dict[str, Any], tmp_path: Path
    ) -> None:
        def call(*arguments: str) -> dict[str, Any]:
            return commands("dbus", "call", *arguments)

        current = call("org.kde.KWin", "/KWin", "org.kde.KWin", "currentDesktop")
        desktop = KWinOracle(session["dbus_address"]).current_desktop()
        assert current == {"reply": desktop.x11_number, "signature": "i"}

        # KWin declares loadScript twice: with a path, and with a path and a name.
        script = tmp_path / "script.js"
        script.write_text("")
        load = ("org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting", "loadScript")
        for name in ((), ("--args", "string:e2e-script")):
            loaded = call(*load, "--args", f"string:{script}", *name)
            assert loaded["signature"] == "i" and loaded["reply"] >= 0, loaded
        refused = commands.run("dbus", "call", *load, "--args", "int32:1")
        assert refused.returncode == 1, refused
        assert re.search(r'takes ("s"/"ss"|"ss"/"s"), got signature "i"', refused.stderr), refused
