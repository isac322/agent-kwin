"""Window tools on the windows and desktops of one KWin.

Expected states come from ``kwin_oracle``, never from the tool under test.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from session_harness import virtual_session
from window_zoo import APP_ID
from windows_support import (
    activate,
    assert_nothing_closed,
    assert_readback_is_consistent,
    assert_same,
    frame_of,
    main_window,
    open_window,
    oracle_of,
    settled_windows,
    wait_window,
    zoo_in,
)

from driver.core import EngineError
from driver.models import Locator, PartialRect, Wait, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwin_oracle import KWinOracle
    from window_zoo import ZooProcess

    from driver.core import AutomationEngine

# Each closes windows, or moves one, if it is pasted into a KWin script instead of passed as data.
CLOSE_ALL = "workspace.windowList().forEach(w => w.closeWindow());"
INJECTIONS = [f'"; {CLOSE_ALL} var z = "', f"'; {CLOSE_ALL} var z = '", f"`; {CLOSE_ALL} `"]


@pytest.fixture(scope="class")
def session() -> Iterator[AutomationEngine]:
    with virtual_session() as engine:
        yield engine


@pytest.fixture(scope="class")
def oracle(session: AutomationEngine) -> KWinOracle:
    return oracle_of(session)


@pytest.fixture
def zoo(session: AutomationEngine) -> Iterator[ZooProcess]:
    with zoo_in(session) as zoo:
        yield zoo


class TestWindows:
    @pytest.mark.qa("QA-WIN-014")
    @pytest.mark.qa("QA-WIN-030")
    @pytest.mark.qa("QA-WIN-051")
    def test_windows_of_every_kind_are_reachable_by_id(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        main = main_window(oracle, zoo)
        dialog = open_window(oracle, zoo, "panel dialog", "Zoo Panel dialog")
        panel = open_window(oracle, zoo, "panel", "Zoo Panel")
        popup = open_window(oracle, zoo, "popup", "Zoo Popup")
        assert (dialog.kind, panel.kind, popup.kind) == ("dialog", "shell", "popup")
        # KWin decides which of them becomes active; the result says what it did.
        for target in (popup, panel, dialog):
            focused = session.window_focus(WindowSelector(id=target.id))
            assert focused.window_id == target.id
            assert_same(focused.window, oracle.window(target.id))
        active = oracle.active_window()
        assert active is not None and active.id == dialog.id, active
        activate(oracle, main.id)

        placed = session.window_place(WindowSelector(id=panel.id), frame=PartialRect(x=50))
        assert placed.before.moveable is panel.moveable is False, placed
        assert_readback_is_consistent(placed, {"x": 50})
        closed = session.window_close(WindowSelector(id=panel.id))
        assert closed.requested is panel.closeable, closed
        assert closed.refusal == (None if panel.closeable else "not_closeable"), closed

    @pytest.mark.qa("QA-WIN-032")
    def test_the_active_dialog_closes(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        dialog = open_window(oracle, zoo, "dialog", "Zoo Dialog")
        activate(oracle, dialog.id)
        closed = session.window_close(WindowSelector(active=True))
        assert (closed.window_id, closed.requested) == (dialog.id, True), closed
        zoo.expect("closed: Zoo Dialog")
        main_window(oracle, zoo)

    @pytest.mark.qa("QA-WIN-034")
    def test_an_app_may_refuse_to_close(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        refuser = open_window(oracle, zoo, "refuser", "Zoo Refuser")
        closed = session.window_close(WindowSelector(id=refuser.id))
        assert (closed.requested, closed.refusal) == (True, None), closed
        zoo.expect("refused-close: Zoo Refuser")
        assert oracle.window(refuser.id) is not None

    @pytest.mark.qa("QA-WIN-046")
    def test_the_window_id_of_an_element_closes_its_window(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        dialog = open_window(oracle, zoo, "dialog", "Zoo Dialog")
        found = session.element_query(
            Locator(app=APP_ID, role="dialog"), max_depth=1, wait=Wait(timeout_ms=10_000)
        )
        (element,) = (element for element in found.elements if element.depth == 1)
        assert element.window_id == dialog.id, element
        assert session.window_close(WindowSelector(id=element.window_id)).requested
        zoo.expect("closed: Zoo Dialog")

    @pytest.mark.qa("QA-WIN-047")
    def test_text_of_the_caller_never_runs_as_a_script(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        main = main_window(oracle, zoo)
        for text in INJECTIONS:
            closed = session.window_close(WindowSelector(id=text))
            assert (closed.requested, closed.refusal) == (False, "no_window"), closed
            assert session.window_list(WindowSelector(id=text, caption=text)).windows == []
            with pytest.raises(RuntimeError, match="unknown desktop id"):
                session.window_place(WindowSelector(id=main.id), desktop=text)
        assert_nothing_closed(oracle, zoo)

    @pytest.mark.qa("QA-WIN-022")
    def test_a_frame_beyond_the_workspace_assigns_nothing(
        self, session: AutomationEngine, oracle: KWinOracle, zoo: ZooProcess
    ) -> None:
        main = main_window(oracle, zoo)
        before = settled_windows(oracle)
        for field, limit in (("width", 1280), ("height", 800)):
            frame = PartialRect.model_validate({"x": 0, field: limit + 1})
            expected = rf"frame\.{field} must be at most {limit} .*got {limit + 1}\.$"
            with pytest.raises(EngineError, match=expected):
                session.window_place(WindowSelector(id=main.id), frame=frame)
        # The whole workspace is allowed; KWin works requests off in order.
        session.window_place(WindowSelector(id=main.id), frame=PartialRect(width=1280))
        after = wait_window(oracle, main.id, lambda w: frame_of(w)[2] == 1280)
        (old,) = (window for window in before if window.id == main.id)
        assert frame_of(after) == (*frame_of(old)[:2], 1280, frame_of(old)[3])


@pytest.fixture(scope="class")
def desktops(oracle: KWinOracle) -> tuple[str, str]:
    oracle.run("workspace.createDesktop(1, 'Two');\nreport(true);")
    first, second = oracle.desktops()
    return first.id, second.id


class TestDesktops:
    @pytest.mark.qa("QA-WIN-026")
    def test_only_an_id_names_a_desktop(
        self,
        session: AutomationEngine,
        oracle: KWinOracle,
        zoo: ZooProcess,
        desktops: tuple[str, str],
    ) -> None:
        first, second = desktops
        main = main_window(oracle, zoo)
        for desktop in ("2", "", "Two", second[:-1]):
            with pytest.raises(RuntimeError) as error:
                session.window_place(WindowSelector(id=main.id), desktop=desktop)
            assert str(error.value) == (
                f"No virtual desktop with id {desktop!r} (unknown desktop id); "
                f"nothing was changed.\nUse an id from desktop_list: '{first}', '{second}'."
            )
        after = oracle.window(main.id)
        assert after is not None and after.desktops == (first,)

    @pytest.mark.qa("QA-WIN-024")
    @pytest.mark.qa("QA-WIN-025")
    def test_frame_and_desktop_are_set_together(
        self,
        session: AutomationEngine,
        oracle: KWinOracle,
        zoo: ZooProcess,
        desktops: tuple[str, str],
    ) -> None:
        first, second = desktops
        main = main_window(oracle, zoo)
        oracle.run(f"findWindow({json.dumps(main.id)}).onAllDesktops = true;\nreport(true);")
        assert wait_window(oracle, main.id, lambda w: w.on_all_desktops).desktops == ()

        placed = session.window_place(
            WindowSelector(id=main.id), frame=PartialRect(x=10, y=20), desktop=second
        )
        assert (placed.before.desktops, placed.before.on_all_desktops) == ([], True), placed
        assert (placed.applied.frame, placed.applied.desktop) == (True, True), placed
        assert placed.current_desktop_before == placed.current_desktop_after == first, placed
        after = oracle.window(main.id)
        assert after is not None
        assert (after.desktops, after.on_all_desktops) == ((second,), False)
        assert frame_of(after)[:2] == (10, 20)
        assert oracle.current_desktop().id == first

    @pytest.mark.qa("QA-WIN-019")
    def test_a_focus_shows_what_kwin_made_of_a_hidden_window(
        self,
        session: AutomationEngine,
        oracle: KWinOracle,
        zoo: ZooProcess,
        desktops: tuple[str, str],
    ) -> None:
        first, second = desktops
        main = main_window(oracle, zoo)
        session.window_place(WindowSelector(id=main.id), desktop=second)
        assert oracle.current_desktop().id == first
        focused = session.window_focus(WindowSelector(id=main.id))
        after = oracle.window(main.id)
        assert after is not None and after.active, after
        assert_same(focused.window, after)
        assert oracle.current_desktop().id == second

        oracle.run(f"findWindow({json.dumps(main.id)}).minimized = true;\nreport(true);")
        wait_window(oracle, main.id, lambda w: "minimized" in w.flags)
        focused = session.window_focus(WindowSelector(id=main.id))
        assert_same(focused.window, oracle.window(main.id))
