"""The accessibility of each distribution's KWin, Qt, KDE and GTK applications.

``atspi_oracle`` and ``kwin_oracle`` read the same session without the program.
"""

from __future__ import annotations

import os
import shlex
import signal
from typing import TYPE_CHECKING

import pytest
from elements_fakes import wait_until
from elements_support import (
    assert_same,
    only,
    oracle_shape,
    refusal,
    shape,
    virtual_session,
    wait_for,
)
from kwin_oracle import Rect
from window_zoo import APP_ID, MAIN_CAPTION, ZooProcess

from driver.models import ElementPoint, Locator, RefAddr, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from atspi_oracle import AtspiNode, AtspiOracle
    from elements_support import Session

DOCUMENT_LINES = 200
TEXT_LIMIT = 200


def _scroll_bars(atspi: AtspiOracle) -> list[AtspiNode]:
    return atspi.find(app="kwrite", role="scroll bar")


def _scrolls_down(bar: AtspiNode) -> bool:
    if "showing" not in bar.states or bar.window is None:
        return False
    _, _, width, height = bar.window
    return height > width and (bar.value_max or 0) > 0


class TestElements:
    @pytest.fixture(scope="class")
    @classmethod
    def session(cls) -> Iterator[Session]:
        with virtual_session() as session:
            yield session

    @pytest.fixture(scope="class")
    @classmethod
    def zoo(cls, session: Session) -> Iterator[ZooProcess]:
        """GTK 3."""
        info = session.info
        with ZooProcess(wayland_display=info.wayland_socket, dbus_address=info.dbus_address) as zoo:
            zoo.expect(f"window: {MAIN_CAPTION}")
            wait_for(session.engine, Locator(app=APP_ID, query="Deep Button"))
            yield zoo

    @pytest.mark.qa("QA-ELEM-009")
    @pytest.mark.qa("QA-ELEM-013")
    @pytest.mark.qa("QA-ELEM-016")
    @pytest.mark.qa("QA-ELEM-026")
    def test_qt_application(self, session: Session) -> None:
        engine, atspi, kwin = session.engine, session.atspi, session.kwin
        pid = engine.app_launch("kcalc").pid
        kcalc = Locator(app="kcalc", query="Seven", role="button")
        seven = only(wait_for(engine, kcalc))
        (node,) = atspi.find(app="kcalc", name="Seven", role="button")
        assert_same(seven, node, session.client_origin(seven))
        assert {"enabled", "showing", "visible"} <= set(seven.states), seven

        assert engine.element_act(RefAddr(ref=seven.ref), "Press").dispatch == "confirmed"
        wait_until(lambda: bool(atspi.find(app="kcalc", name="7", role="label")), "the display")

        help_menu = only(engine.element_query(Locator(app="kcalc", query="Help", match="exact")))
        # "ShowMenu" or "Show Menu".
        (show_menu,) = [a for a in help_menu.actions if a.lower().replace(" ", "") == "showmenu"]
        engine.element_act(RefAddr(ref=help_menu.ref), show_menu)
        about = Locator(app="kcalc", query="About KCalc", role="menu item", match="exact")
        opened = only(wait_for(engine, about.model_copy(update={"states": ["showing"]})))
        assert opened.rect is not None, opened
        engine.keyboard_press("escape")
        wait_for(engine, about.model_copy(update={"states": ["showing"]}), until="absent")
        closed = only(engine.element_query(about))
        assert (closed.rect, closed.unavailable) == (None, "not-showing"), closed
        engine.element_act(RefAddr(ref=closed.ref), "Press")
        kwin.wait_for_windows(lambda ws: [w.pid for w in ws].count(pid) == 2)

        os.kill(pid, signal.SIGTERM)
        wait_for(engine, Locator(app="kcalc"), until="absent")

    @pytest.mark.qa("QA-ELEM-007")
    def test_gtk_application(self, session: Session, zoo: ZooProcess) -> None:
        engine, kwin = session.engine, session.kwin
        ok = only(engine.element_query(Locator(app=APP_ID, query="OK", role="button")))
        window = kwin.window(ok.window_id or "")
        assert window is not None and window.frame is not None, ok
        _, _, width, height = window.frame.as_ints()
        assert kwin.set_frame(window.id, Rect(300, 100, width, height))
        kwin.wait_for_windows(
            lambda ws: any(w.frame and w.frame.as_ints()[:2] == (300, 100) for w in ws)
        )

        found = engine.element_query(Locator(app=APP_ID), max_depth=64).elements
        nodes = session.atspi.walk(APP_ID)
        assert shape(found) == oracle_shape(nodes)
        origin = session.client_origin(ok)
        for element, node in zip(found[1:], nodes[1:], strict=True):
            assert element.window_id == window.id
            assert_same(element, node, origin)
        assert any("focused" in element.states for element in found)

        engine.element_act(RefAddr(ref=ok.ref), "click")
        zoo.expect("pressed: OK")

    @pytest.mark.qa("QA-ELEM-036")
    def test_destroyed_element(self, session: Session, zoo: ZooProcess) -> None:
        """GTK 3 keeps answering for a destroyed widget; its announcement counts."""
        engine = session.engine
        locator = Locator(app=APP_ID, query="Close Me", role="button")
        ref = only(engine.element_query(locator)).ref
        engine.element_act(RefAddr(ref=ref), "click")
        zoo.expect("pressed: Close Me")
        wait_for(engine, locator, until="absent")
        assert (
            refusal(engine, ref, "click")
            == f"Stale ref {ref} (element no longer exists); re-run element_query."
        )
        cursor = session.kwin.cursor_pos()
        with pytest.raises(RuntimeError, match="element no longer exists"):
            engine.pointer_click(ElementPoint(ref=ref))
        assert session.kwin.cursor_pos() == cursor

    @pytest.mark.qa("QA-ELEM-007")
    def test_window_on_another_desktop(self, session: Session, zoo: ZooProcess) -> None:
        engine, kwin = session.engine, session.kwin
        play = Locator(app=APP_ID, query="Play", role="button")
        before = only(engine.element_query(play))
        assert before.rect is not None and before.window_id is not None, before
        current = kwin.current_desktop().id
        kwin.run("workspace.createDesktop(1, 'Other'); report(true);")
        (other,) = [desktop.id for desktop in kwin.desktops() if desktop.id != current]
        engine.window_place(WindowSelector(id=before.window_id), desktop=other)
        parked = kwin.window(before.window_id)
        assert parked is not None and parked.desktops == (other,), parked

        hidden = only(engine.element_query(play))
        assert (hidden.rect, hidden.unavailable) == (None, "inactive-desktop"), hidden
        assert hidden.window_id == before.window_id
        engine.element_act(RefAddr(ref=before.ref), "click")
        zoo.expect("pressed: Play")
        assert kwin.current_desktop().id == current

    @pytest.mark.qa("QA-ELEM-008")
    def test_kde_text_editor(self, session: Session, tmp_path: Path) -> None:
        """The accessible name of KWrite's window is not always the caption KWin has."""
        engine, atspi = session.engine, session.atspi
        lines = "\n".join(f"line {number:03d}" for number in range(DOCUMENT_LINES))
        document = tmp_path / "document.txt"
        document.write_text(lines, encoding="utf-8")
        engine.app_launch(f"kwrite {shlex.quote(str(document))}")
        wait_for(engine, Locator(app="kwrite", role="scroll bar"))
        # The range is known once the editor has laid the document out.
        wait_until(lambda: any(map(_scrolls_down, _scroll_bars(atspi))), "the scroll range")
        bars = _scroll_bars(atspi)
        elements = engine.element_query(Locator(app="kwrite", role="scroll bar")).elements
        ((element, bar),) = [
            pair for pair in zip(elements, bars, strict=True) if _scrolls_down(pair[1])
        ]
        assert (element.value, element.value_max) == (bar.value, bar.value_max)
        origin = session.client_origin(element)
        assert_same(element, bar, origin)

        texts = engine.element_query(Locator(app="kwrite", role="text")).elements
        (editor,) = [e for e in texts if e.text.startswith("line 000")]
        assert editor.text == lines[:TEXT_LIMIT] + "…"
        nodes = atspi.find(app="kwrite", role="text")
        (text_node,) = [n for n in nodes if (n.text or "").startswith("line 000")]
        assert_same(editor, text_node, origin)
