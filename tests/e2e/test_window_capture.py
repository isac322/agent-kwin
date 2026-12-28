"""``screen_capture(window=...)``: one window's pixels, current even when it is covered.

The clock window paints the time into its colour, so an image tells how old its pixels are.
"""

from __future__ import annotations

import sys
import time
from typing import TYPE_CHECKING

import pytest
from _asserts import frame_png
from _suite_policy import VIRTUAL_SCREENSHOT_SKIP_PREFIX
from PIL import Image
from visual_harness import nested_visual_kwin, requires_native_capture

from driver.core import EngineError
from driver.models import PartialRect, Point, Rect, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from driver.core import AutomationEngine
    from driver.models import ScreenCaptureResult, Window

MARKER = 77  # blue channel of the clock window
CLOCK = WindowSelector(caption="Clock window")
COVER = WindowSelector(caption="Cover window")

# argv: title, "clock" or "cover". The clock prints a line per click, with its position.
CLIENT = f"""
import sys, time, gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk
title, kind = sys.argv[1:]
window = Gtk.Window(title=title, default_width=400, default_height=300)
area = Gtk.DrawingArea()
area.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
window.add(area)
def draw(_area, context):
    tick = int(time.time() * 10) & 0xFFFF
    if kind == "clock":
        context.set_source_rgb((tick & 255) / 255, (tick >> 8) / 255, {MARKER} / 255)
    else:
        context.set_source_rgb(0, 0, 200 / 255)
    context.paint()
area.connect("draw", draw)
def click(_area, event):
    print(f"click {{event.x:.0f}} {{event.y:.0f}}", flush=True)
area.connect("button-press-event", click)
GLib.timeout_add(100, lambda: (area.queue_draw(), True)[1])
window.show_all()
Gtk.main()
"""

pytestmark = pytest.mark.visual


@pytest.fixture(params=[1.0, 1.5], ids=["scale1", "scale1.5"])
def desktop(
    engine: AutomationEngine, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[AutomationEngine]:
    if not requires_native_capture():
        pytest.skip(f"{VIRTUAL_SCREENSHOT_SKIP_PREFIX}: no ScreenShot2 before KWin 6.8")
    with nested_visual_kwin(scale=request.param) as visual:
        for key, value in visual.capture_env.items():
            monkeypatch.setenv(key, value)
        engine.session_connect(
            dbus_address=visual.dbus_address, wayland_display=visual.wayland_display
        )
        try:
            yield engine
        finally:
            engine.session_stop()


def open_window(engine: AutomationEngine, tmp_path: Path, title: str, kind: str) -> tuple[int, str]:
    script = tmp_path / "client.py"
    script.write_text(CLIENT, encoding="utf-8")
    app = engine.app_launch(f"{sys.executable} {script} '{title}' {kind}")
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        for window in engine.window_list(WindowSelector(caption=title)).windows:
            return app.pid, window.id
        time.sleep(0.1)
    raise AssertionError(f"{title} did not open: {engine.app_log(app.pid).render()}")


def the_window(engine: AutomationEngine, selector: WindowSelector) -> Window:
    (window,) = engine.window_list(selector).windows
    return window


def age_seconds(engine: AutomationEngine) -> tuple[float, ScreenCaptureResult]:
    """How long ago the clock window painted what its image shows."""
    before = time.time()
    frame = engine.screen_capture(window=CLOCK)
    window = the_window(engine, CLOCK)
    assert frame.window_id == window.id
    assert (frame.width, frame.height) == (window.frame.width, window.frame.height)
    assert frame.mapping is not None and frame.mapping.scale == 1.0
    assert frame.mapping.origin == Point(x=window.frame.x, y=window.frame.y)
    at = (
        window.client.x - window.frame.x + window.client.width // 2,
        window.client.y - window.frame.y + window.client.height // 2,
    )
    with Image.open(frame_png(frame)) as image:
        pixel = image.convert("RGBA").getpixel(at)
    assert isinstance(pixel, tuple)
    red, green, blue, alpha = pixel
    assert (blue, alpha) == (MARKER, 255), f"not the clock window: {pixel}"
    return ((int(before * 10) - (red | green << 8)) & 0xFFFF) / 10, frame


def test_a_covered_window_is_captured_as_it_is_now(
    desktop: AutomationEngine, tmp_path: Path
) -> None:
    clock_pid, _ = open_window(desktop, tmp_path, "Clock window", "clock")
    open_window(desktop, tmp_path, "Cover window", "cover")
    clock = the_window(desktop, CLOCK).frame
    cover = PartialRect(
        x=clock.x - 20, y=clock.y - 20, width=clock.width + 40, height=clock.height + 40
    )
    desktop.window_place(COVER, frame=cover)
    desktop.window_focus(COVER)
    time.sleep(2)

    for _ in range(3):
        age, frame = age_seconds(desktop)
        # 6553 s and more is a paint after `before` was read.
        assert age <= 1 or age > 6000, f"the image is {age} s old"
        assert frame.warnings == []
        time.sleep(0.5)
    assert the_window(desktop, COVER).active, "the capture must not change the focus"

    # The mapping leads from an image pixel to the same place in the window.
    desktop.window_focus(CLOCK)
    client = the_window(desktop, CLOCK).client
    assert frame.mapping is not None
    pixel = (client.x - frame.mapping.origin.x + 30, client.y - frame.mapping.origin.y + 40)
    desktop.pointer_click(
        Point(x=frame.mapping.origin.x + pixel[0], y=frame.mapping.origin.y + pixel[1])
    )
    deadline = time.monotonic() + 5
    while "click 30 40" not in (log := desktop.app_log(clock_pid).render()):
        assert time.monotonic() < deadline, log
        time.sleep(0.1)


def test_a_window_that_stopped_drawing_is_captured_with_a_warning(
    desktop: AutomationEngine, tmp_path: Path
) -> None:
    open_window(desktop, tmp_path, "Clock window", "clock")
    window = the_window(desktop, CLOCK)
    desktop.dbus_call(
        service="org.kde.KWin",
        path="/VirtualDesktopManager",
        interface="org.kde.KWin.VirtualDesktopManager",
        method="createDesktop",
        args=["uint32:1", "string:Second"],
    )
    second = next(d for d in desktop.desktop_list().desktops if not d.current)
    desktop.window_place(WindowSelector(id=window.id), desktop=second.id)
    time.sleep(2)

    age, frame = age_seconds(desktop)
    assert frame.warnings == [
        "The window is on another virtual desktop. "
        "Most apps stop drawing there, so the image may show an old state."
    ]
    assert 1 <= age < 60, "the warning is needed only while such windows do stop drawing"
    assert not next(d for d in desktop.desktop_list().desktops if d.id == second.id).current


def test_requests_that_name_no_single_window_are_refused(
    desktop: AutomationEngine, tmp_path: Path
) -> None:
    open_window(desktop, tmp_path, "Clock window", "clock")
    open_window(desktop, tmp_path, "Cover window", "cover")
    for selector, message in (
        (WindowSelector(caption=" window"), "2 windows match"),
        (WindowSelector(caption="nothing"), "No window matches"),
        (WindowSelector(), "at least one non-empty field"),
    ):
        with pytest.raises(EngineError, match=message):
            desktop.screen_capture(window=selector)
    with pytest.raises(EngineError, match="Pass either window or region, not both"):
        desktop.screen_capture(window=CLOCK, region=Rect(x=0, y=0, width=10, height=10))

    small = desktop.screen_capture(window=CLOCK, max_edge=100)
    assert max(small.width, small.height) == 100
    assert small.mapping is not None and small.mapping.scale < 1
