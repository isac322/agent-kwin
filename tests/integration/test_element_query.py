"""``element_query`` over a whole desktop, against an independent walk of its tree."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import pytest
from elements_fakes import FakeApp
from elements_support import (
    only,
    oracle_shape,
    shape,
    virtual_session,
    wait_for,
)
from window_zoo import APP_ID, DEEP_BUTTON, DEEP_LABELS, MAIN_CAPTION, ZooProcess

from driver.models import Locator, Wait, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from elements_support import Session


class TestDesktop:
    @pytest.fixture(scope="class")
    @classmethod
    def session(cls) -> Iterator[Session]:
        """KWin, the window zoo and an application without a name or a window."""
        with virtual_session() as session:
            info = session.info
            with (
                ZooProcess(
                    wayland_display=info.wayland_socket, dbus_address=info.dbus_address
                ) as zoo,
                FakeApp(info.dbus_address, "", []),
            ):
                zoo.expect(f"window: {MAIN_CAPTION}")
                wait_for(session.engine, Locator(app=APP_ID, query=DEEP_BUTTON))
                yield session

    @pytest.mark.qa("QA-ELEM-001")
    @pytest.mark.qa("QA-ELEM-010")
    def test_empty_locator_is_the_whole_tree(self, session: Session) -> None:
        tree = session.engine.element_query()
        nodes = session.atspi.walk(max_depth=15)
        assert shape(tree.elements) == oracle_shape(nodes)
        assert [e.child_count for e in tree.elements] == [n.child_count for n in nodes]
        assert [e.actions for e in tree.elements] == [list(n.actions) for n in nodes]
        assert f"# Accessibility Tree ({len(nodes)} elements)" in tree.render().splitlines()

        (nameless,) = [e for e in tree.elements if (e.depth, e.name) == (0, "")]
        assert nameless.child_count == 0
        assert '- [application] "(unnamed)"' in tree.render()

        active = session.kwin.active_window()
        assert active is not None
        windows = [e for e in tree.elements if e.depth == 1 and e.window_id is not None]
        assert [e.window_id for e in windows if "active" in e.states] == [active.id]

    @pytest.mark.qa("QA-ELEM-002")
    def test_depth(self, session: Session) -> None:
        engine = session.engine
        depth_of = {node.name: node.depth for node in session.atspi.walk(APP_ID) if node.name}
        apps = [node.name for node in session.atspi.applications()]
        for max_depth in (0, -3):
            roots = engine.element_query(max_depth=max_depth).elements
            assert [(e.depth, e.role, e.name) for e in roots] == [
                (0, "application", name) for name in apps
            ]

        # A search goes as deep as an action does; a listing stops and says so.
        button = Locator(app=APP_ID, query=DEEP_BUTTON)
        assert only(engine.element_query(button)).depth == depth_of[DEEP_BUTTON] == 40
        shallow, deep = DEEP_LABELS.values()
        assert (depth_of[shallow], depth_of[deep]) == (14, 16)
        for cut in (
            engine.element_query(Locator(app=APP_ID)),
            engine.element_query(Locator(app=APP_ID, query="Deep Label"), max_depth=15),
        ):
            labels = [e.name for e in cut.elements if e.name in (shallow, deep)]
            assert labels == [shallow], cut.render()[:2000]
            assert cut.depth_limit is not None
            assert (cut.depth_limit.max_depth, cut.depth_limit.unsearched_subtrees) == (15, 1)

        # An absence is only as good as the search for it.
        absent = Wait(until="absent", timeout_ms=0)
        still = engine.element_query(button, wait=absent)
        assert still.wait is not None and not still.wait.satisfied, still.render()

    @pytest.mark.qa("QA-ELEM-025")
    def test_huge_locator(self, session: Session) -> None:
        engine = session.engine
        before = sorted(window.id for window in session.kwin.windows())
        hostile = "\"'\\</script>`workspace.windowList().forEach(w=>w.closeWindow())`${1}"
        megabyte = (hostile * (1_000_000 // len(hostile) + 1))[:1_000_000]
        for query in (megabyte, hostile):
            started = time.monotonic()
            assert engine.element_query(Locator(query=query)).elements == []
            assert engine.window_list(WindowSelector(caption=query)).windows == []
            assert time.monotonic() - started < 10
        assert sorted(window.id for window in session.kwin.windows()) == before
