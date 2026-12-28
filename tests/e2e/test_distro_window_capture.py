"""``screen_capture(window=...)`` with the KWin of the distribution, which can do it from 6.8 on."""

from __future__ import annotations

import shlex
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _asserts import frame_png, wait_until
from kwin_oracle import KWinOracle
from PIL import Image
from visual_harness import connect_to, nested_visual_kwin

from driver.core import AutomationEngine
from driver.models import PartialRect, Point, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from visual_harness import NestedVisualKWin

    from driver.models import ScreenCaptureResult, Window

PROGRAM = Path(__file__).parents[1] / "support/clock_window.py"
MARKER = 77  # see PROGRAM
CLOCK = WindowSelector(caption="Clock window")
COVER = WindowSelector(caption="Cover window")
# Longer than what counts as current, so that an old image cannot pass for a new one.
OLD_S = 2.0


def _open(engine: AutomationEngine, title: str, kind: str) -> int:
    """The PID of the program, once KWin lists its window."""
    app = engine.app_launch(shlex.join([sys.executable, str(PROGRAM), title, kind]))
    selector = WindowSelector(caption=title)
    wait_until(lambda: engine.window_list(selector).windows, f"{title} did not open", 15)
    return app.pid


def _window(engine: AutomationEngine, selector: WindowSelector) -> Window:
    (window,) = engine.window_list(selector).windows
    return window


def _capture_clock(engine: AutomationEngine) -> tuple[float, ScreenCaptureResult]:
    """An image of the clock window, and how old the painting was when it was asked for."""
    asked = int(time.time() * 10)
    captured = engine.screen_capture(window=CLOCK)
    window = _window(engine, CLOCK)
    frame, client = window.frame, window.client
    assert captured.window_id == window.id
    assert (captured.width, captured.height) == (frame.width, frame.height)
    assert captured.mapping is not None and captured.mapping.scale == 1.0
    assert captured.mapping.origin == Point(x=frame.x, y=frame.y)
    middle = (client.x - frame.x + client.width // 2, client.y - frame.y + client.height // 2)
    with Image.open(frame_png(captured)) as image:
        pixel = image.convert("RGBA").getpixel(middle)
    assert isinstance(pixel, tuple)
    low, high, blue, alpha = pixel
    assert (blue, alpha) == (MARKER, 255), f"not the clock window: {pixel}"
    age = (asked - (low | high << 8)) & 0xFFFF
    # A painting after the question is below zero.
    return (age - 0x10000 if age > 0x7FFF else age) / 10, captured


class TestOneWindow:
    @pytest.fixture(scope="class")
    def visual(self) -> Iterator[NestedVisualKWin]:
        with nested_visual_kwin(backend="screenshot2", scale=1.5) as visual:
            yield visual

    @pytest.fixture(scope="class")
    def engine(self, visual: NestedVisualKWin) -> Iterator[AutomationEngine]:
        engine = AutomationEngine()
        connect_to(engine, visual)
        yield engine
        engine.session_stop()
        engine.close()

    @pytest.fixture(scope="class")
    def clock(self, engine: AutomationEngine) -> int:
        return _open(engine, "Clock window", "clock")

    def test_a_covered_window_is_captured_as_it_is_now(
        self, engine: AutomationEngine, clock: int
    ) -> None:
        _open(engine, "Cover window", "cover")
        frame = _window(engine, CLOCK).frame
        around = PartialRect(
            x=frame.x - 20, y=frame.y - 20, width=frame.width + 40, height=frame.height + 40
        )
        engine.window_place(COVER, frame=around)
        engine.window_focus(COVER)
        time.sleep(OLD_S)
        age, captured = _capture_clock(engine)
        assert age <= 1, f"the image is {age} s old"
        assert captured.warnings == []
        assert _window(engine, COVER).active, "the capture changed the focus"

        # The mapping leads from a pixel to the same place in the window.
        engine.window_focus(CLOCK)
        client = _window(engine, CLOCK).client
        assert captured.mapping is not None
        origin = captured.mapping.origin
        pixel = (client.x - origin.x + 30, client.y - origin.y + 40)
        engine.pointer_click(Point(x=origin.x + pixel[0], y=origin.y + pixel[1]))
        wait_until(lambda: "click 30 40" in engine.app_log(clock).lines, "the click", 5)

    @pytest.mark.usefixtures("clock")
    def test_a_window_that_stopped_painting_is_captured_with_a_warning(
        self, engine: AutomationEngine, visual: NestedVisualKWin
    ) -> None:
        engine.dbus_call(
            service="org.kde.KWin",
            path="/VirtualDesktopManager",
            interface="org.kde.KWin.VirtualDesktopManager",
            method="createDesktop",
            args=["uint32:1", "string:Second"],
        )
        first, second = KWinOracle(visual.dbus_address).desktops()
        engine.window_place(CLOCK, desktop=second.id)
        time.sleep(OLD_S)
        age, captured = _capture_clock(engine)
        assert captured.warnings == [
            "The window is on another virtual desktop. "
            "Most apps stop drawing there, so the image may show an old state."
        ]
        assert 1 <= age < 60, "the warning is needed only while such windows do stop painting"
        assert engine.desktop_list().current_desktop_id == first.id
