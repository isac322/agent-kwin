"""Shared steps of the element tests: a session with its oracles, and comparisons."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import pytest
from _asserts import wait_until
from atspi_oracle import AtspiOracle
from kwin_oracle import KWinOracle
from session_harness import session_of, virtual_session

from driver.models import Locator, RefAddr, Wait

if TYPE_CHECKING:
    from collections.abc import Generator

    from atspi_oracle import AtspiNode

    from driver.core import AutomationEngine
    from driver.models import ElementList, SessionInfo, StrictAddr, UIElement


@dataclass(frozen=True)
class Session:
    """A virtual session, and the oracles that read it without the program."""

    engine: AutomationEngine
    info: SessionInfo
    atspi: AtspiOracle
    kwin: KWinOracle

    def client_origin(self, element: UIElement) -> tuple[int, int]:
        """The position of the content of the element's window, as KWin has it."""
        window = self.kwin.window(element.window_id or "")
        assert window is not None and window.client is not None, window
        x, y, _, _ = window.client.as_ints()
        return x, y


@contextlib.contextmanager
def observed_session() -> Generator[Session]:
    with virtual_session() as engine:
        info = session_of(engine)
        bus = info.dbus_address
        yield Session(engine, info, AtspiOracle(bus), KWinOracle(bus))


def wait_for(
    engine: AutomationEngine, locator: Locator, until: Literal["present", "absent"] = "present"
) -> ElementList:
    found = engine.element_query(locator, wait=Wait(until=until, timeout_ms=15000))
    assert found.wait is not None and found.wait.satisfied, found.render()[:2000]
    return found


def only(found: ElementList) -> UIElement:
    assert len(found.elements) == 1, found.render()[:2000]
    return found.elements[0]


def placed(engine: AutomationEngine, locator: Locator) -> UIElement:
    """The only match, once KWin has its window. The app lists its elements before that."""
    wait_until(lambda: only(wait_for(engine, locator)).rect, f"no position: {locator}")
    return only(engine.element_query(locator))


def refusal(
    engine: AutomationEngine, address: StrictAddr | RefAddr | str, action: str = "Press"
) -> str:
    """The error text of an action that must be refused; a string is a ref."""
    target = RefAddr(ref=address) if isinstance(address, str) else address
    with pytest.raises(RuntimeError) as failure:
        engine.element_act(target, action)
    return str(failure.value)


def shape(elements: list[UIElement]) -> list[tuple[int, str, str, str]]:
    return [(e.depth, e.app, e.role, e.name) for e in elements]


def oracle_shape(nodes: list[AtspiNode]) -> list[tuple[int, str, str, str]]:
    return [(n.depth, n.app, n.role or "", n.name or "") for n in nodes if n.error is None]


def assert_same(element: UIElement, node: AtspiNode, origin: tuple[int, int]) -> None:
    """``element`` is what AT-SPI says, placed in a window with its content at ``origin``."""
    assert (element.role, element.name) == (node.role, node.name or "")
    assert set(element.states) == node.states, element
    assert (tuple(element.actions), element.child_count) == (node.actions, node.child_count)
    rect = element.rect
    assert rect is not None and node.window is not None, (element, node)
    x, y = origin
    left, top, width, height = node.window
    assert (rect.x, rect.y, rect.width, rect.height) == (x + left, y + top, width, height)
