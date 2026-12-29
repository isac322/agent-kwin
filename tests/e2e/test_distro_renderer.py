"""KWin 6.8 and later render with /dev/udmabuf, a GPU, or else with what the program gives them.

Without a renderer they crash on a capture and on a touch gesture, and GTK windows keep their
size (#240).
"""

from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _asserts import frame_png, wait_until
from _suite_policy import CAPTURE_SKIP_PREFIX, require_or_skip, required_capabilities
from media_support import BUTTON_COLOR, color_region
from probe_session import PROBE_APP, PROBE_COMMAND, probe_env
from session_harness import opens_udmabuf
from session_support import Server, app_env, group, supervisor
from visual_harness import captures_virtual_outputs

from driver._binary import BINARY
from driver.models import Locator, PartialRect, Point, Rect, Wait, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from driver.core import AutomationEngine

NAMESPACE = ("unshare", "--user", "--map-root-user", "--mount")
# Nobody can open a socket, not even root.
HIDE = 'mount --bind "$0" /dev/udmabuf && exec "$@"'


def _render_nodes(server: AutomationEngine) -> str | None:
    """The devices that the program chose for its KWin."""
    assert server._server is not None
    kwin = group(supervisor(server._server.pid))["kwin_wayland"]
    environ = Path(f"/proc/{kwin}/environ").read_bytes().split(b"\0")
    values = [v for v in environ if v.startswith(b"KWIN_RENDER_NODES=")]
    return values[0].partition(b"=")[2].decode() if values else None


def test_kwin_keeps_a_device_that_works(engine: AutomationEngine) -> None:
    if not opens_udmabuf():
        assert "udmabuf" not in required_capabilities(os.environ), "cannot open /dev/udmabuf"
    assert engine.session_start().warnings == []
    assert _render_nodes(engine) == (None if opens_udmabuf() else "/dev/null")


class TestWithoutDevice:
    """Every test uses one session with the probe, in which nobody can open /dev/udmabuf."""

    @pytest.fixture(scope="class")
    def server(self, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
        directory = tmp_path_factory.mktemp("renderer")
        command: tuple[str, ...] = (BINARY, "mcp")
        if Path("/dev/udmabuf").exists():
            hidden = str(directory / "socket")
            with socket.socket(socket.AF_UNIX) as unopenable:
                unopenable.bind(hidden)
            hide = (*NAMESPACE, "sh", "-c", HIDE, hidden)
            probe = subprocess.run([*hide, "true"], capture_output=True, text=True, check=False)
            if probe.returncode:
                reason = f"container limit: no mount namespace ({probe.stderr.strip()})"
                require_or_skip("mount-namespace", reason, os.environ)
            command = (*hide, *command)
        with Server(*command) as server:
            assert server.session_start(screen_width=1280, screen_height=800).warnings == []
            server.app_launch(PROBE_COMMAND, env=probe_env(directory / "events.jsonl"))
            button = Locator(app=PROBE_APP, query="Click Target")
            found = server.element_query(button, wait=Wait(timeout_ms=20_000))
            assert found.wait is not None and found.wait.satisfied, found.render()
            yield server

    def test_only_kwin_gets_the_substitute(self, server: Server) -> None:
        assert _render_nodes(server) == "/dev/null"
        assert "KWIN_RENDER_NODES" not in app_env(server)

    # Before what crashed KWin.
    def test_a_gtk_window_gets_its_new_size(self, server: Server) -> None:
        zoo = Path(__file__).parents[1] / "support/window_zoo.py"
        server.app_launch(f"python3 {zoo}", env={"GDK_BACKEND": "wayland"})
        selector = WindowSelector(caption="Zoo")

        def frame() -> Rect | None:
            windows = server.window_list(selector).windows
            return windows[0].frame if windows else None

        wait_until(frame, "the window did not open")
        requested = Rect(x=100, y=100, width=900, height=500)
        server.window_place(selector, frame=PartialRect(**requested.model_dump()))
        wait_until(lambda: frame() == requested, "the window keeps its size")
        server.window_close(selector)
        wait_until(lambda: frame() is None, "the window did not close")

    @pytest.mark.qa("QA-SES-030")
    def test_a_capture_shows_the_application(self, server: Server) -> None:
        if not captures_virtual_outputs():
            pytest.skip(CAPTURE_SKIP_PREFIX)
        wait_until(
            lambda: color_region(frame_png(server.screen_capture(max_edge=0)), BUTTON_COLOR),
            "no image of the probe's button",
        )

    def test_a_gesture_leaves_the_session_alive(self, server: Server) -> None:
        for _ in range(2):
            server.touch_swipe(Point(x=500, y=400), Point(x=700, y=400), fingers=3)
        assert server.session_info().ended is None
