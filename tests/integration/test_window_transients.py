"""A desktop move through ``window_place`` never takes related windows along.

KWin moves the transients of a window, and the main window of a modal one, with it.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from windows_support import activate, main_window, oracle_of, virtual_session, zoo_in

from driver.models import WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from kwin_oracle import KWinOracle, OracleWindow

    from driver.core import AutomationEngine

TRANSIENT_PROBE = Path(__file__).resolve().parents[1] / "support" / "transient_probe.py"

type State = dict[str, tuple[tuple[str, ...], bool]]


def _state(oracle: KWinOracle) -> State:
    """The desktops of every window, and whether it is active."""
    return {window.id: (window.desktops, window.active) for window in oracle.windows()}


def _assign(oracle: KWinOracle, desktops: dict[str, str]) -> None:
    """Put windows on desktops, main windows first: KWin takes their transients along."""
    oracle.run(
        f"const desktops = {json.dumps(desktops)};\n"
        "for (const id in desktops) {\n"
        "    findWindow(id).desktops = workspace.desktops.filter(d => d.id === desktops[id]);\n"
        "}\n"
        "report(true);"
    )
    state = _state(oracle)
    assert {w: state[w][0] for w in desktops} == {w: (d,) for w, d in desktops.items()}


def _assert_refused(
    engine: AutomationEngine, oracle: KWinOracle, window: str, desktop: str, related: list[str]
) -> None:
    before = _state(oracle)
    with pytest.raises(RuntimeError) as error:
        engine.window_place(WindowSelector(id=window), desktop=desktop)
    message = str(error.value)
    start = f"Refused: KWin would also move {len(related)} related window(s) of {window!r}"
    assert message.startswith(start), message
    assert message.endswith("nothing was changed."), message
    assert all(other in message for other in related), message
    assert _state(oracle) == before


def _assert_moves_alone(
    engine: AutomationEngine, oracle: KWinOracle, window: str, desktop: str
) -> None:
    before = _state(oracle)
    placed = engine.window_place(WindowSelector(id=window), desktop=desktop)
    assert placed.applied.desktop is True, placed
    assert placed.before.desktops == list(before[window][0]), placed
    assert _state(oracle) == before | {window: ((desktop,), before[window][1])}


@pytest.fixture(scope="class")
def session() -> Iterator[AutomationEngine]:
    with virtual_session(screen_width=1280, screen_height=800) as engine:
        yield engine


@pytest.fixture(scope="class")
def oracle(session: AutomationEngine) -> KWinOracle:
    return oracle_of(session)


@pytest.fixture(scope="class")
def desktops(oracle: KWinOracle) -> list[str]:
    oracle.run(
        "workspace.createDesktop(1, 'Two');\nworkspace.createDesktop(2, 'Three');\nreport(true);"
    )
    return [desktop.id for desktop in oracle.desktops()]


@pytest.fixture(scope="class")
def chain(session: AutomationEngine, oracle: KWinOracle) -> Iterator[list[str]]:
    """A window, its transient and the transient of that one; another window is active."""
    session.app_launch(shlex.join([sys.executable, str(TRANSIENT_PROBE), "--nested"]))
    titles = [f"Transient Probe {part}" for part in ("Parent", "Dialog", "Grandchild")]
    windows = oracle.wait_for_windows(lambda ws: set(titles) <= {w.caption for w in ws})
    parent, child, grandchild = (next(w for w in windows if w.caption == title) for title in titles)
    assert (child.transient_for, grandchild.transient_for) == (parent.id, child.id)
    assert not (child.modal or grandchild.modal)
    with zoo_in(session) as zoo:
        activate(oracle, main_window(oracle, zoo).id)
        yield [parent.id, child.id, grandchild.id]


class TestTransients:
    @pytest.mark.qa("QA-WIN-027")
    def test_a_window_moves_only_if_no_transient_would_follow(
        self,
        session: AutomationEngine,
        oracle: KWinOracle,
        desktops: list[str],
        chain: list[str],
    ) -> None:
        one, two, three = desktops
        parent, child, grandchild = chain

        _assign(oracle, {parent: one, child: one, grandchild: three})
        _assert_refused(session, oracle, parent, two, [child, grandchild])
        _assert_refused(session, oracle, child, two, [grandchild])
        _assert_moves_alone(session, oracle, grandchild, two)
        # What already is on the target does not move, so it is no obstacle.
        _assert_moves_alone(session, oracle, child, two)
        _assert_moves_alone(session, oracle, parent, two)

        # KWin's move of the parent stops at the child that is on the target already.
        _assign(oracle, {parent: one, child: two, grandchild: one})
        _assert_moves_alone(session, oracle, parent, two)
        # No move at all, so nothing can follow.
        _assign(oracle, {parent: one, child: two, grandchild: three})
        _assert_moves_alone(session, oracle, parent, one)

    @pytest.mark.qa("QA-WIN-027")
    def test_a_modal_dialog_would_take_its_main_window_along(
        self, session: AutomationEngine, oracle: KWinOracle, desktops: list[str]
    ) -> None:
        def kwrite(windows: list[OracleWindow]) -> list[OracleWindow]:
            return [window for window in windows if "kwrite" in window.resource_class]

        session.app_launch("kwrite")
        (main,) = kwrite(oracle.wait_for_windows(lambda ws: bool(kwrite(ws))))
        activate(oracle, main.id)
        session.keyboard_press("ctrl+o")
        windows = oracle.wait_for_windows(lambda ws: any(w.modal for w in kwrite(ws)))
        (dialog,) = (window for window in kwrite(windows) if window.modal)
        assert dialog.transient_for == main.id, dialog
        _assert_refused(session, oracle, dialog.id, desktops[1], [main.id])
