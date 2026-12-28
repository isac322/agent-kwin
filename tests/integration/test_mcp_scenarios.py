"""Tasks an agent does, as the few calls that do them, in one session.

An oracle that the test owns confirms every end state: AT-SPI, KWin or the interaction
probe's event log. A tool's own report is never the evidence.
"""

from __future__ import annotations

import itertools
import threading
from typing import TYPE_CHECKING

import pytest
from atspi_oracle import AtspiOracle
from elements_support import only, placed, wait_for
from kwin_oracle import KWinOracle
from probe_session import (
    BUTTON_KINDS,
    KEY_KINDS,
    PROBE_APP,
    Probe,
    assert_interval,
    kinds,
    launch_probe,
    of_kind,
)
from session_harness import session_of, virtual_session
from window_zoo import APP_ID as ZOO
from windows_support import activate, main_window, zoo_in

from driver.core import EngineError
from driver.models import ElementPoint, Locator, PartialRect, RefAddr, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwin_oracle import OracleWindow
    from window_zoo import ZooProcess

    from driver.core import AutomationEngine


@pytest.fixture(scope="class")
def engine() -> Iterator[AutomationEngine]:
    with virtual_session(enable_clipboard=True, home="isolated") as engine:
        assert session_of(engine).input_backend == "eis"
        yield engine


@pytest.fixture(scope="class")
def bus(engine: AutomationEngine) -> str:
    return session_of(engine).dbus_address


@pytest.fixture(scope="class")
def running_probe(engine: AutomationEngine, tmp_path_factory: pytest.TempPathFactory) -> Probe:
    return launch_probe(engine, tmp_path_factory.mktemp("probe"))


@pytest.fixture(scope="class")
def zoo(engine: AutomationEngine) -> Iterator[ZooProcess]:
    with zoo_in(engine) as zoo:
        yield zoo


@pytest.fixture(scope="class")
def kcalc(engine: AutomationEngine, bus: str) -> OracleWindow:
    """KCalc's window, once its elements can be asked for."""
    pid = engine.app_launch("kcalc").pid
    windows = KWinOracle(bus).wait_for_windows(lambda windows: any(w.pid == pid for w in windows))
    only(wait_for(engine, Locator(app="kcalc", query="Seven", role="button")))
    return next(window for window in windows if window.pid == pid)


class TestAgentTasks:
    @pytest.fixture
    def probe(self, running_probe: Probe) -> Probe:
        """The probe in front of the windows of the other tests."""
        focused = running_probe.engine.window_focus(WindowSelector(id=running_probe.window_id))
        assert focused.window_id == running_probe.window_id, focused
        running_probe.settle()
        return running_probe

    @pytest.fixture
    def zoo_window(self, zoo: ZooProcess, bus: str) -> OracleWindow:
        """The zoo's main window, active."""
        oracle = KWinOracle(bus)
        window = main_window(oracle, zoo)
        activate(oracle, window.id)
        return window

    @pytest.mark.qa("QA-SCEN-001")
    @pytest.mark.usefixtures("kcalc")
    def test_press_a_calculator_button(self, engine: AutomationEngine, bus: str) -> None:
        seven = only(wait_for(engine, Locator(app="kcalc", query="Seven", role="button")))
        acted = engine.element_act(RefAddr(ref=seven.ref), "Press")
        assert acted.dispatch == "confirmed", acted.render()
        AtspiOracle(bus).wait_for(
            lambda nodes: any(n.role == "label" and n.name == "7" for n in nodes), app="kcalc"
        )

    @pytest.mark.qa("QA-SCEN-002")
    def test_type_korean(self, engine: AutomationEngine, bus: str, probe: Probe) -> None:
        target = Locator(app=PROBE_APP, query="Keyboard Target", states=["showing"])
        entry = only(wait_for(engine, target))
        engine.pointer_click(ElementPoint(ref=entry.ref))
        typed = engine.keyboard_type("안녕하세요", method="unicode")
        assert typed.route, typed.render()
        nodes = AtspiOracle(bus).wait_for(
            lambda nodes: any(n.text == "안녕하세요" for n in nodes), app=PROBE_APP
        )
        [target] = [n for n in nodes if n.text == "안녕하세요"]
        assert target.name == "Keyboard Target" and "focused" in target.states, target

    @pytest.mark.qa("QA-SCEN-003")
    def test_press_a_chord(self, engine: AutomationEngine, probe: Probe) -> None:
        mark = probe.mark()
        engine.keyboard_press("ctrl+shift+t")
        events = probe.wait_events(lambda ev: len(of_kind(ev, "key_release")) == 3, since=mark)
        keys = of_kind(events, *KEY_KINDS)
        assert [(e["kind"], e["key"], e["mods"]) for e in keys] == [
            ("key_press", "Control_L", []),
            ("key_press", "Shift_L", ["ctrl"]),
            ("key_press", "T", ["ctrl", "shift"]),
            ("key_release", "T", ["ctrl", "shift"]),
            ("key_release", "Shift_L", ["ctrl", "shift"]),
            ("key_release", "Control_L", ["ctrl"]),
        ]
        assert keys[-1]["held_mods"] == [], keys
        # The longest gaps that were ever measured.
        for (before, after), usual_ms in zip(
            itertools.pairwise(keys), (14.75, 14.0, 11.12, 13.0, 12.7), strict=True
        ):
            assert_interval(before, after, at_least_ms=0, usual_ms=usual_ms)

    @pytest.mark.qa("QA-SCEN-004")
    def test_drag_one_element_onto_another(self, engine: AutomationEngine, probe: Probe) -> None:
        source, target = probe.element("Drag Target"), probe.element("Click Target")
        mark = probe.mark()
        engine.pointer_drag(
            ElementPoint(ref=source.ref), ElementPoint(ref=target.ref), dwell_ms=300
        )
        events = probe.wait_events(lambda ev: bool(of_kind(ev, "button_release")), since=mark)
        press, release = of_kind(events, *BUTTON_KINDS)
        assert (press["kind"], press["button"]) == ("button_press", "left"), press
        moved = [event for event in of_kind(events, "motion") if event["held"] == ["left"]][-1]
        for event, element in ((press, source), (moved, target), (release, target)):
            rect = element.rect
            assert rect is not None, element
            left, top = probe.to_local(rect.x, rect.y)
            assert left <= event["x"] < left + rect.width, (event, element)
            assert top <= event["y"] < top + rect.height, (event, element)
        assert_interval(moved, release, at_least_ms=300)

    @pytest.mark.qa("QA-SCEN-005")
    def test_pinch(self, engine: AutomationEngine, probe: Probe) -> None:
        center = probe.to_global(300, 200)
        mark = probe.mark()
        engine.touch_pinch(center, 200, 50)
        events = probe.wait_events(lambda ev: len(of_kind(ev, "touch_end")) == 2, since=mark)
        # The fingers are on a horizontal line, at the same distance from the centre.
        for kind, distance in (("touch_begin", 200), ("touch_end", 50)):
            points = [probe.to_local(center.x + side * distance // 2, center.y) for side in (-1, 1)]
            assert sorted((e["x"], e["y"]) for e in of_kind(events, kind)) == points, events
        assert "touch_update" in kinds(events)

    @pytest.mark.qa("QA-SCEN-006")
    def test_wait_for_a_dialog_and_close_it(
        self, engine: AutomationEngine, bus: str, zoo: ZooProcess, zoo_window: OracleWindow
    ) -> None:
        opening = threading.Timer(0.3, zoo.send, ["dialog"])
        opening.start()
        try:
            dialog = placed(engine, Locator(app=ZOO, role="dialog"))
        finally:
            opening.join()
        assert dialog.window_id not in (None, zoo_window.id), dialog
        closed = engine.window_close(WindowSelector(id=dialog.window_id))
        assert closed.requested and closed.consent == "not_required", closed.render()
        remaining = KWinOracle(bus).wait_for_windows(
            lambda windows: all(w.id != dialog.window_id for w in windows)
        )
        assert any(window.id == zoo_window.id for window in remaining), remaining

    @pytest.mark.qa("QA-SCEN-007")
    def test_place_a_window_on_another_desktop(
        self, engine: AutomationEngine, bus: str, kcalc: OracleWindow
    ) -> None:
        """An open menu makes the app's name ambiguous; the error says how to narrow it."""
        oracle = KWinOracle(bus)
        oracle.run("workspace.createDesktop(1, 'Desktop 2');\nreport(true);")
        current = oracle.current_desktop()
        engine.window_focus(WindowSelector(id=kcalc.id))
        engine.keyboard_press("alt+f")
        oracle.wait_for_windows(lambda windows: any(w.kind == "popup" for w in windows))

        second = engine.desktop_list().desktops[1].id
        frame = PartialRect(x=100, y=100, width=800, height=600)
        with pytest.raises(EngineError, match=r"\(popup\)") as ambiguous:
            engine.window_place(WindowSelector(app_id="kcalc"), frame=frame, desktop=second)
        matches, _, remedy = str(ambiguous.value).partition("\n")
        assert kcalc.id in matches
        assert remedy == 'Narrow the selector: add kind:["normal"] or use id.'
        # KWin would move the open menu with its window, which window_place refuses.
        engine.keyboard_press("Escape")
        oracle.wait_for_windows(lambda windows: not any(w.kind == "popup" for w in windows))

        placed = engine.window_place(
            WindowSelector(app_id="kcalc", kind=["normal"]), frame=frame, desktop=second
        )
        assert placed.window_id == kcalc.id, placed.render()

        def is_placed(window: OracleWindow) -> bool:
            assert window.frame is not None, window
            return window.desktops == (second,) and window.frame.as_ints() == (100, 100, 800, 600)

        # KCalc may answer the new size after the tool stopped waiting for it.
        oracle.wait_for_windows(
            lambda windows: any(w.id == kcalc.id and is_placed(w) for w in windows)
        )
        assert oracle.current_desktop() == current
