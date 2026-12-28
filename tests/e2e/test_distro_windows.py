"""Window tools against the distribution's KWin: its scripting API, window types and outputs."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from session_harness import session_of, virtual_session
from windows_support import (
    activate,
    assert_readback_is_consistent,
    assert_same,
    frame_of,
    main_window,
    of,
    open_window,
    oracle_of,
    settled_windows,
    wait_window,
    zoo_in,
)

from driver.models import PartialRect, ScreenSize, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwin_oracle import KWinOracle
    from window_zoo import ZooProcess

    from driver.core import AutomationEngine


@pytest.fixture(scope="class")
def session() -> Iterator[AutomationEngine]:
    with virtual_session(screen_width=900, screen_height=700, output_count=2) as engine:
        yield engine


@pytest.fixture(scope="class")
def oracle(session: AutomationEngine) -> KWinOracle:
    return oracle_of(session)


@pytest.fixture(scope="class")
def zoo(session: AutomationEngine) -> Iterator[ZooProcess]:
    with zoo_in(session) as zoo:
        yield zoo


class TestWindows:
    """Every test uses one session with two outputs and one window zoo."""

    def test_two_outputs_make_one_workspace(
        self, session: AutomationEngine, oracle: KWinOracle
    ) -> None:
        screens = oracle.run("report(workspace.screens.map(s => rect(s.geometry)));")
        assert screens == [
            {"x": 0, "y": 0, "width": 900, "height": 700},
            {"x": 900, "y": 0, "width": 900, "height": 700},
        ]
        assert session_of(session).screen == ScreenSize(width=1800, height=700)

    @pytest.mark.qa("QA-WIN-013")
    @pytest.mark.qa("QA-WIN-031")
    def test_one_of_two_twins_is_focused_and_closed(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        main = main_window(oracle, zoo)
        twin = open_window(oracle, zoo, "same-caption", "Zoo")
        activate(oracle, twin.id)
        for target in (main, twin):
            focused = session.window_focus(WindowSelector(id=target.id))
            assert focused.window_id == target.id
            assert [w.id for w in oracle.windows() if w.active] == [target.id]
            assert_same(focused.window, oracle.window(target.id))

        closed = session.window_close(WindowSelector(id=twin.id))
        assert (closed.window_id, closed.requested, closed.consent) == (
            twin.id,
            True,
            "not_required",
        )
        zoo.expect("closed: Zoo")
        left = oracle.wait_for_windows(lambda ws: all(w.id != twin.id for w in ws))
        assert [w.id for w in of(left, zoo)] == [main.id]

    @pytest.mark.qa("QA-WIN-020")
    @pytest.mark.qa("QA-WIN-021")
    def test_a_window_is_moved_and_resized(
        self, session: AutomationEngine, oracle: KWinOracle
    ) -> None:
        # A Qt application: without a render device, GTK 3 windows keep their size on KWin 6.8.
        launched = session.app_launch("kcalc")
        oracle.wait_for_windows(lambda ws: any(w.pid == launched.pid for w in ws))
        (before,) = (w for w in settled_windows(oracle) if w.pid == launched.pid)
        requested = {"x": 950, "y": 60, "width": 700}
        placed = session.window_place(
            WindowSelector(app_id="kcalc"), frame=PartialRect.model_validate(requested)
        )
        assert placed.window_id == before.id
        old = placed.before.frame
        assert (old.x, old.y, old.width, old.height) == frame_of(before)
        assert_readback_is_consistent(placed, requested)
        height = frame_of(before)[3]
        wait_window(oracle, before.id, lambda w: frame_of(w) == (950, 60, 700, height))

    @pytest.mark.qa("QA-WIN-011")
    @pytest.mark.qa("QA-WIN-023")
    @pytest.mark.qa("QA-WIN-027")
    def test_a_window_moves_to_another_desktop_without_its_relatives(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        oracle.run("workspace.createDesktop(1, 'Two');\nreport(true);")
        first, second = oracle.desktops()
        listed = session.desktop_list()
        assert [(d.id, d.name, d.current) for d in listed.desktops] == [
            (first.id, first.name, True),
            (second.id, "Two", False),
        ]
        assert listed.current_desktop_id == oracle.current_desktop().id == first.id

        parent = main_window(oracle, zoo)
        child = open_window(oracle, zoo, "utility", "Zoo Utility")
        assert child.transient_for == parent.id, child
        activate(oracle, parent.id)

        def desktops() -> dict[str, tuple[str, ...]]:
            return {window.id: window.desktops for window in of(oracle.windows(), zoo)}

        # KWin would move the child along.
        with pytest.raises(RuntimeError, match="Refused: KWin would also move 1 related") as error:
            session.window_place(WindowSelector(id=parent.id), desktop=second.id)
        assert child.id in str(error.value)
        assert desktops() == {parent.id: (first.id,), child.id: (first.id,)}

        placed = session.window_place(WindowSelector(id=child.id), desktop=second.id)
        assert placed.applied.desktop is True, placed
        assert desktops() == {parent.id: (first.id,), child.id: (second.id,)}
        assert_same(placed.window, oracle.window(child.id))
        assert oracle.current_desktop().id == first.id
        active = oracle.active_window()
        assert active is not None and active.id == parent.id

    @pytest.mark.qa("QA-WIN-001")
    def test_window_list_equals_kwin(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        open_window(oracle, zoo, "panel", "Zoo Panel")
        for scope in ("dialog", "utility"):
            open_window(oracle, zoo, f"panel {scope}", f"Zoo Panel {scope}")
        open_window(oracle, zoo, "popup", "Zoo Popup")
        expected = settled_windows(oracle)
        listed = session.window_list().windows
        assert oracle.windows() == expected
        for window, theirs in zip(listed, expected, strict=True):
            assert_same(window, theirs)
        # What makes the comparison worth something: every kind, and both values of the flags.
        assert {w.kind for w in listed} == {"normal", "dialog", "utility", "popup", "shell"}
        for flag in ("active", "moveable", "resizeable", "on_all_desktops"):
            assert {getattr(w, flag) for w in listed} == {True, False}, (flag, listed)
