"""Sessions with the interaction probe, and its log of the events it got.

Coordinates are global logical pixels unless they are called local (to the probe's window).
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from atspi_oracle import AtspiOracle
from kwin_oracle import KWinOracle
from session_harness import session_of, virtual_session

from driver.models import Locator, Point, Wait

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

    from driver.core import AutomationEngine
    from driver.models import UIElement

PROBE_SCRIPT: Final = Path(__file__).with_name("interaction_probe.py")
PROBE_COMMAND: Final = f"python3 {PROBE_SCRIPT}"
PROBE_APP: Final = PROBE_SCRIPT.name

STATE_TIMEOUT_S: Final = 5.0
POLL_S: Final = 0.1
# Longer than GTK's double-click time, so separate gestures never merge.
GESTURE_GAP_S: Final = 1.2

BUTTON_KINDS: Final = frozenset({"button_press", "button_release"})
KEY_KINDS: Final = frozenset({"key_press", "key_release"})

# GTK dispatch jitter in a loaded container.
_JITTER_FLOOR_MS: Final = 10.0
# An event can reach KWin and the probe later than the next one did, relative to when they were
# sent. Leaving out a deliberate wait still fails by far.
_DELIVERY_LAG_MS: Final = 30.0
_NEW_WINDOW_SETTLE_S: Final = 0.3

Event = dict[str, Any]


# ── events ────────────────────────────────────────────────


def probe_env(log_path: Path) -> dict[str, str]:
    """The ``app_launch`` env for the probe, logging raw events to ``log_path``."""
    return {
        "GDK_BACKEND": "wayland",
        "GTK_MODULES": "gail:atk-bridge",
        "NO_AT_BRIDGE": "0",
        "XDG_SESSION_TYPE": "wayland",
        "AGENT_KWIN_PROBE_EVENT_LOG": str(log_path),
    }


def read_events(path: Path) -> list[Event]:
    if not path.exists():
        return []
    events: list[Event] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            break  # A torn last line is still being written.
    return events


def kinds(events: Iterable[Event]) -> list[str]:
    return [e["kind"] for e in events]


def of_kind(events: Iterable[Event], *wanted: str) -> list[Event]:
    return [e for e in events if e["kind"] in wanted]


def assert_interval(
    start: Event, end: Event, *, at_least_ms: float, usual_ms: float | None = None
) -> None:
    """The time between two events: at least what was asked for, and at most 3 times ``usual_ms``.

    Each bound holds on the probe's dispatch clock or on the compositor's clock (in whole ms),
    because GTK can compress or stretch a gap.
    """
    actual_ms = (end["mono_ns"] - start["mono_ns"]) / 1e6
    compositor_ms = end["event_time"] - start["event_time"]
    longest = 3 * max(usual_ms or at_least_ms, _JITTER_FLOOR_MS)
    context = (actual_ms, compositor_ms, at_least_ms, longest)
    floor = at_least_ms * 0.9 - _DELIVERY_LAG_MS
    assert actual_ms >= floor or compositor_ms >= floor - 1, context
    assert actual_ms <= longest or compositor_ms <= longest + 1, context


# ── probe ─────────────────────────────────────────────────


def center_of(element: UIElement) -> Point:
    rect = element.rect
    assert rect is not None and rect.width > 0 and rect.height > 0, element
    return Point(x=rect.x + rect.width // 2, y=rect.y + rect.height // 2)


@dataclass
class Probe:
    """One running interaction probe and the engine session that drives it."""

    engine: AutomationEngine
    pid: int
    log_path: Path
    dbus_address: str
    window_id: str = ""
    # KWin centres a window of an odd size on half a pixel.
    origin: tuple[float, float] = (0, 0)

    @classmethod
    def attach(
        cls, engine: AutomationEngine, *, pid: int, log_path: Path, dbus_address: str
    ) -> Probe:
        """Wait for the probe's window and AT-SPI tree; record its client origin."""
        probe = cls(engine=engine, pid=pid, log_path=log_path, dbus_address=dbus_address)
        windows = probe.oracle().wait_for_windows(
            lambda ws: any(w.pid == pid and w.client is not None and w.active for w in ws),
            timeout_s=20.0,
        )
        probe.window_id = next(w.id for w in windows if w.pid == pid)
        probe.refresh_origin()
        found = engine.element_query(
            Locator(app=PROBE_APP, query="Keyboard Target"), wait=Wait(timeout_ms=15_000)
        )
        assert found.wait is not None and found.wait.satisfied, found.render()
        # KWin is still busy with the new window and would deliver the first events together.
        time.sleep(_NEW_WINDOW_SETTLE_S)
        return probe

    def oracle(self) -> KWinOracle:
        return KWinOracle(self.dbus_address)

    def refresh_origin(self) -> tuple[float, float]:
        window = self.oracle().window(self.window_id)
        assert window is not None and window.client is not None, window
        self.origin = (window.client.x, window.client.y)
        return self.origin

    def to_global(self, lx: int, ly: int) -> Point:
        """The point that the probe logs as ``(lx, ly)``: it cuts off fractions."""
        return Point(x=math.ceil(self.origin[0] + lx), y=math.ceil(self.origin[1] + ly))

    def to_local(self, x: int, y: int) -> tuple[int, int]:
        return math.floor(x - self.origin[0]), math.floor(y - self.origin[1])

    def events(self) -> list[Event]:
        return read_events(self.log_path)

    def mark(self) -> int:
        return len(self.events())

    def wait_events(
        self, predicate: Callable[[list[Event]], bool], *, since: int = 0
    ) -> list[Event]:
        deadline = time.monotonic() + STATE_TIMEOUT_S
        while not predicate(current := self.events()[since:]):
            assert time.monotonic() < deadline, f"not the expected events: {current[-40:]}"
            time.sleep(POLL_S)
        return current

    def settle(self, *, since: int = 0) -> list[Event]:
        """The events after ``since`` once the log stopped growing."""
        current = self.events()
        stable_since = time.monotonic()
        deadline = stable_since + STATE_TIMEOUT_S * 2
        while time.monotonic() - stable_since < 0.4:
            assert time.monotonic() < deadline, "probe log never settled"
            time.sleep(POLL_S / 2)
            latest = self.events()
            if len(latest) != len(current):
                current, stable_since = latest, time.monotonic()
        return current[since:]

    def park(self) -> int:
        """Move the pointer to an empty part of the window, idle past a multi-click, mark()."""
        self.engine.pointer_move(self.to_global(40, 40))
        time.sleep(GESTURE_GAP_S)
        self.settle()
        return self.mark()

    def element(self, name: str) -> UIElement:
        found = self.engine.element_query(Locator(app=PROBE_APP, query=name, match="exact"))
        assert len(found.elements) == 1, found.render()[:2000]
        return found.elements[0]

    def center(self, name: str) -> Point:
        return center_of(self.element(name))

    def entry_text(self) -> str:
        """What AT-SPI says is in the Keyboard Target."""
        (entry,) = AtspiOracle(self.dbus_address).find(app=PROBE_APP, name="Keyboard Target")
        return entry.text or ""

    def wait_for_entry(self, expected: str) -> None:
        deadline = time.monotonic() + STATE_TIMEOUT_S
        while (actual := self.entry_text()) != expected:
            assert time.monotonic() < deadline, (actual, expected)
            time.sleep(POLL_S)


def launch_probe(engine: AutomationEngine, log_dir: Path) -> Probe:
    """Launch the probe through app_launch in the engine's session."""
    log_path = log_dir / "probe-events.jsonl"
    launched = engine.app_launch(PROBE_COMMAND, env=probe_env(log_path))
    bus = session_of(engine).dbus_address
    return Probe.attach(engine, pid=launched.pid, log_path=log_path, dbus_address=bus)


@contextmanager
def probe_session(
    log_dir: Path, engine: AutomationEngine | None = None, **options: Any
) -> Generator[Probe]:
    """The probe in a virtual session of its own, with EIS input."""
    with virtual_session(engine, **options) as running:
        info = session_of(running)
        assert info.kind == "virtual" and info.input_backend == "eis", info.render()
        yield launch_probe(running, log_dir)


@contextmanager
def spawn_probe(
    *, dbus_address: str, wayland_display: str, log_path: Path
) -> Generator[subprocess.Popen[bytes]]:
    """The probe started by the test itself: ``session_stop`` and a server's exit leave it."""
    env = {
        **os.environ,
        **probe_env(log_path),
        "WAYLAND_DISPLAY": wayland_display,
        "DBUS_SESSION_BUS_ADDRESS": dbus_address,
    }
    for name in ("DISPLAY", "AT_SPI_BUS_ADDRESS", "LD_PRELOAD"):
        env.pop(name, None)
    process = subprocess.Popen(
        [sys.executable, str(PROBE_SCRIPT)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        yield process
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
