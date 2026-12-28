"""``{ref, dx, dy}`` targets read the element's live rectangle when they act.

The interaction probe's raw event log says where the click arrived.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from kwin_oracle import Rect
from probe_session import PROBE_APP, Probe, center_of, of_kind, start_probe_session

from driver.core import AutomationEngine
from driver.models import ElementPoint, Locator, Point

if TYPE_CHECKING:
    from collections.abc import Iterator

WINDOW_SHIFT_PX = 200


def _press_at(probe: Probe, mark: int) -> tuple[int, int]:
    """Probe-local position of the single button press logged after ``mark``."""
    probe.wait_events(lambda events: bool(of_kind(events, "button_release")), since=mark)
    (press,) = of_kind(probe.settle(since=mark), "button_press")
    return int(press["x"]), int(press["y"])


class TestPointerTargets:
    @pytest.fixture(scope="class")
    @classmethod
    def probe(cls, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Probe]:
        engine = AutomationEngine()
        try:
            yield start_probe_session(engine, tmp_path_factory.mktemp("probe"))
        finally:
            engine.session_stop()
            engine.close()

    @pytest.mark.qa("QA-INP-007")
    def test_offsets_count_from_the_live_centre(self, probe: Probe) -> None:
        engine = probe.engine
        ref = probe.element("Click Target").ref

        # The ref must follow a window that something else moved.
        oracle = probe.oracle()
        window = oracle.window(probe.window_id)
        assert window is not None and window.frame is not None, window
        x, y = probe.origin
        frame = window.frame
        moved = Rect(frame.x + WINDOW_SHIFT_PX, frame.y, frame.width, frame.height)
        assert oracle.set_frame(probe.window_id, moved)
        oracle.wait_for_windows(
            lambda ws: any(w.id == probe.window_id and w.frame == moved for w in ws)
        )
        assert probe.refresh_origin() == (x + WINDOW_SHIFT_PX, y)

        target = probe.element("Click Target")
        neighbour = probe.element("Drag Target")
        centre, beside = center_of(target), center_of(neighbour)
        # The last offset is as wide as the gap to the next button.
        for dx, dy in [(5, -3), (beside.x - centre.x, beside.y - centre.y)]:
            mark = probe.park()
            clicked = engine.pointer_click(ElementPoint(ref=ref, dx=dx, dy=dy))
            assert clicked.at == Point(x=centre.x + dx, y=centre.y + dy), clicked.render()
            assert clicked.element is not None
            assert (clicked.element.ref, clicked.element.rect) == (ref, target.rect)
            assert _press_at(probe, mark) == probe.to_local(centre.x + dx, centre.y + dy)

    @pytest.mark.qa("QA-INP-008")
    def test_element_without_a_position_gets_no_input(self, probe: Probe) -> None:
        found = probe.engine.element_query(Locator(app=PROBE_APP))
        element = next(e for e in reversed(found.elements) if e.rect is None)
        mark = probe.park()
        cursor = probe.oracle().cursor_pos()
        with pytest.raises(RuntimeError) as failure:
            probe.engine.pointer_click(ElementPoint(ref=element.ref))
        assert str(failure.value) == (
            f"Element {element.ref} has no screen position (unavailable: {element.unavailable}).\n"
            "Use element_act(element={ref}, action) or pick another element."
        )
        assert probe.settle(since=mark) == []
        assert probe.oracle().cursor_pos() == cursor
