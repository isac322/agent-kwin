"""Screen capture with the KWin, Xvfb and Spectacle of the distribution.

KWin before 6.8 captures only as X11 windows (``AGENT_KWIN_X11_SCREENSHOT=1``), later ones only
natively, and need /dev/udmabuf for it. What a distribution cannot do is a skipped case.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _asserts import CoordinateSpace, coordinate_spaces, frame_png, wait_until
from _suite_policy import CAPTURE_SKIP_PREFIX
from kwin_oracle import KWinOracle
from media_support import BUTTON_COLOR, color_region, difference
from probe_session import Probe, launch_probe, of_kind
from visual_harness import (
    captures_virtual_outputs,
    nested_visual_kwin,
    requires_native_capture,
    spectacle_oracle,
)

from driver.core import AutomationEngine
from driver.models import ImageMapping, Point, Rect

if TYPE_CHECKING:
    from collections.abc import Iterator

    from visual_harness import NestedVisualKWin

    from driver.models import Frame

SCREEN = (1280, 800)
# 1.45 makes no edge of a window a whole number of device pixels.
SCALE = 1.45
SCALED_SCREEN = (1920, 1200)
SLACK_PX = 3


def _connect(engine: AutomationEngine, visual: NestedVisualKWin) -> None:
    with pytest.MonkeyPatch.context() as patch:
        for name, value in visual.capture_env.items():
            patch.setenv(name, value)
        info = engine.session_connect(
            dbus_address=visual.dbus_address, wayland_display=visual.wayland_display
        )
    assert info.input_backend == "eis", info


def _outputs(dbus_address: str) -> list[tuple[str, float, Rect]]:
    """Name, scale and logical geometry of KWin's outputs, from left to right."""
    raw = KWinOracle(dbus_address).run(
        "var out = [];"
        "for (var i = 0; i < workspace.screens.length; i++) {"
        "  var s = workspace.screens[i], g = s.geometry;"
        "  out.push([s.name, s.devicePixelRatio, g.x, g.y, g.width, g.height]);"
        "}"
        "report(out);"
    )
    assert isinstance(raw, list), raw
    outputs = [
        (name, scale, Rect(x=round(x), y=round(y), width=round(width), height=round(height)))
        for name, scale, x, y, width, height in raw
    ]
    return sorted(outputs, key=lambda output: output[2].x)


def _button_in(frame: Frame) -> Rect | None:
    """Where the image shows the probe's button, in global logical pixels."""
    assert frame.mapping is not None and frame.mapping.scale == 1.0, frame
    found = color_region(frame_png(frame), BUTTON_COLOR)
    if found is None:
        return None
    origin = frame.mapping.origin
    return Rect(x=found.x + origin.x, y=found.y + origin.y, width=found.width, height=found.height)


def _wait_for_button(engine: AutomationEngine) -> tuple[Frame, Rect]:
    """The first capture that shows the button, whose window fades in."""
    deadline = time.monotonic() + 10
    while True:
        frame = engine.screen_capture(max_edge=0)
        if (button := _button_in(frame)) is not None:
            return frame, button
        assert time.monotonic() < deadline, frame
        time.sleep(0.1)


def _clicked(probe: Probe) -> bool:
    return bool(of_kind(probe.events(), "button_press"))


def _button(probe: Probe) -> Rect:
    rect = probe.element("Click Target").rect
    assert rect is not None
    return rect


def _center(rect: Rect) -> Point:
    return Point(x=rect.x + rect.width // 2, y=rect.y + rect.height // 2)


def _assert_same_place(shown: Rect, element: Rect) -> None:
    """The button's border has another colour, so what is seen is a little smaller."""
    a, b = _center(shown), _center(element)
    assert abs(a.x - b.x) <= SLACK_PX and abs(a.y - b.y) <= SLACK_PX, (shown, element)
    border = (element.width - shown.width, element.height - shown.height)
    assert all(0 <= size <= 12 for size in border), (shown, element)


class TestLiveDesktop:
    @pytest.fixture(scope="class", params=["x11-scrot", "screenshot2"])
    def visual(self, request: pytest.FixtureRequest) -> Iterator[NestedVisualKWin]:
        with nested_visual_kwin(
            backend=request.param, scale=SCALE, screen_size=SCALED_SCREEN
        ) as visual:
            yield visual

    @pytest.fixture(scope="class")
    def probe(
        self, visual: NestedVisualKWin, tmp_path_factory: pytest.TempPathFactory
    ) -> Iterator[Probe]:
        engine = AutomationEngine()
        _connect(engine, visual)
        yield launch_probe(engine, tmp_path_factory.mktemp("probe"))
        engine.session_stop()
        engine.close()

    @pytest.mark.qa("QA-CAP-006")
    @pytest.mark.qa("QA-INP-010")
    def test_what_an_image_shows_is_a_click_target(
        self, visual: NestedVisualKWin, probe: Probe
    ) -> None:
        frame, button = _wait_for_button(probe.engine)
        [(_, scale, output)] = _outputs(visual.dbus_address)
        assert scale == pytest.approx(SCALE)
        assert (frame.width, frame.height) == (output.width, output.height)
        assert frame.mapping == ImageMapping(scale=1.0, origin=Point(x=0, y=0))
        assert coordinate_spaces(frame.render()) == [
            CoordinateSpace((0, 0), (output.width, output.height), visual.capture_backend, "full")
        ]
        _assert_same_place(button, _button(probe))
        assert not _clicked(probe)
        probe.engine.pointer_click(_center(button))
        wait_until(lambda: _clicked(probe), "the click", 5)

    @pytest.mark.qa("QA-CAP-002")
    @pytest.mark.qa("QA-INP-014")
    def test_include_cursor_draws_the_pointer_where_it_is(self, probe: Probe) -> None:
        output = _wait_for_button(probe.engine)[0]
        # The empty right edge of the screen.
        at = Point(x=output.width - 60, y=output.height // 2)
        probe.engine.pointer_move(at)
        without = probe.engine.screen_capture(max_edge=0)
        drawn = probe.engine.screen_capture(max_edge=0, include_cursor=True)
        around = (at.x - 40, at.y - 40, at.x + 40, at.y + 40)
        changed = difference(without.path, drawn.path).crop(around)
        assert sum(changed.histogram()[11:]) >= 20
        again = probe.engine.screen_capture(max_edge=0)
        assert difference(without.path, again.path).crop(around).getbbox() is None


def test_a_virtual_session_is_captured_exactly_or_not_at_all(
    engine: AutomationEngine, tmp_path: Path
) -> None:
    captures = captures_virtual_outputs()
    if requires_native_capture() and not captures:
        pytest.skip(f"{CAPTURE_SKIP_PREFIX}: without udmabuf KWin 6.8 crashes when asked for one")
    info = engine.session_start(screen_width=SCREEN[0], screen_height=SCREEN[1])
    probe = launch_probe(engine, tmp_path)
    if not captures:
        with pytest.raises(RuntimeError) as failed:
            engine.screen_capture()
        assert str(failed.value).startswith("Screenshot capture failed: ScreenShot2 ("), failed
        assert "; Spectacle (" in str(failed.value)
        assert list(Path(info.artifacts_dir).rglob("*.png")) == []
        # The session goes on.
        engine.pointer_click(_center(_button(probe)))
        wait_until(lambda: _clicked(probe), "the click", 5)
        return

    _, button = _wait_for_button(engine)
    _assert_same_place(button, _button(probe))

    def differing() -> int:
        frame = engine.screen_capture(max_edge=0)
        assert (frame.width, frame.height) == SCREEN
        assert coordinate_spaces(frame.render()) == [
            CoordinateSpace((0, 0), SCREEN, "screenshot2", "full")
        ]
        oracle = tmp_path / f"{Path(frame.path).stem}-oracle.png"
        spectacle_oracle(info.dbus_address, info.wayland_socket, oracle)
        return sum(difference(frame.path, oracle).histogram()[1:])

    # Both are of one still screen, once the window has faded in.
    wait_until(lambda: differing() == 0, "an image equal to Spectacle's", 20)
