"""Helpers of the clipboard, unicode paste and screen capture tests.

- ``wl_paste``, ``selection``, ``offered_types``, ``copy``, ``seed``: the session's selection
  through wl-clipboard, never through the program.
- ``held_selection``: a second real client that owns a selection with several formats.
- ``helpers``: the program's own helper processes; ``Compositor`` stops and resumes a KWin.
- ``entry_text``, ``wait_for_entry``: the interaction probe's text, through the AT-SPI oracle.
- ``GuiProbe``: ``gui_probe.py``, whose Animation Target button is a solid ``BUTTON_COLOR``.
- ``color_region``, ``difference``: what an image shows.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest
from atspi_oracle import AtspiOracle
from PIL import Image, ImageChops, ImageFilter
from probe_session import PROBE_APP, PROBE_ENV

from driver.models import Locator, Rect, Wait, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from probe_session import Probe
    from session_harness import LiveKWin

    from driver.core import AutomationEngine

SUPPORT: Final = Path(__file__).resolve().parent
WAIT_TIMEOUT_S: Final = 5.0
POLL_S: Final = 0.05
# The formats of a transient text, the last of which tells clipboard managers to forget it.
HINT_MIME: Final = "x-kde-passwordManagerHint"
TRANSIENT_MIMES: Final = {"text/plain;charset=utf-8", "text/plain", HINT_MIME}


def wait_until(predicate: Callable[[], bool], what: str, timeout_s: float = WAIT_TIMEOUT_S) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= deadline:
            pytest.fail(f"timed out waiting for {what}")
        time.sleep(POLL_S)


# ── selection ─────────────────────────────────────────────────────────────


def client_env(display: str) -> dict[str, str]:
    env = {**os.environ, "WAYLAND_DISPLAY": display}
    env.pop("DISPLAY", None)
    return env


def wl_paste(display: str, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["wl-paste", *args], env=client_env(display), capture_output=True, timeout=30, check=False
    )


def offered_types(display: str) -> set[str]:
    """What KWin announces; the owner of the selection is not asked."""
    result = wl_paste(display, "--list-types")
    return set(result.stdout.decode().split()) if result.returncode == 0 else set()


def selection(display: str) -> dict[str, bytes]:
    """Every offered format with its bytes."""
    return {
        mime: wl_paste(display, "--no-newline", "--type", mime).stdout
        for mime in offered_types(display)
    }


def copy(display: str, *args: str, data: bytes = b"") -> None:
    # The owner that wl-copy leaves behind inherits stdio, so nothing may be captured.
    subprocess.run(
        ["wl-copy", *args],
        input=data,
        env=client_env(display),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=WAIT_TIMEOUT_S,
        check=True,
    )


def seed(display: str, text: str) -> None:
    """Give the selection to a wl-copy that serves ``text`` until it is replaced."""
    copy(display, data=text.encode())
    wait_until(
        lambda: (
            HINT_MIME not in offered_types(display)
            and wl_paste(display, "--no-newline").stdout == text.encode()
        ),
        "the seeded selection",
    )


@contextlib.contextmanager
def held_selection(display: str, offers: dict[str, bytes]) -> Generator[subprocess.Popen[bytes]]:
    """``held_source.py`` as the owner of ``offers``; see there for its commands."""
    args = [part for mime, data in offers.items() for part in (mime, data.hex())]
    owner = subprocess.Popen(
        [sys.executable, str(SUPPORT / "held_source.py"), *args],
        env=client_env(display),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        bufsize=0,
    )
    assert owner.stdin is not None and owner.stdout is not None
    try:
        assert owner.stdout.readline() == b"OWNED\n"
        yield owner
    finally:
        owner.kill()
        owner.wait(timeout=WAIT_TIMEOUT_S)
        owner.stdin.close()
        owner.stdout.close()


# ── processes ─────────────────────────────────────────────────────────────


def helpers(display: str, name: str) -> dict[int, bytes]:
    """The program's live helpers called ``name`` on ``display``: PID -> argv and environment."""
    found = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes()
            environ = (entry / "environ").read_bytes()
        except OSError:
            continue
        # A zombie has an empty cmdline.
        target = f"WAYLAND_DISPLAY={display}".encode()
        if name.encode() in argv.split(b"\0") and target in environ.split(b"\0"):
            found[int(entry.name)] = argv + environ
    return found


class Compositor:
    """Stops and resumes the kwin_wayland of a ``live_kwin``."""

    def __init__(self, session: LiveKWin) -> None:
        group = session.process.pid
        for stat in Path("/proc").glob("[0-9]*/stat"):
            try:
                head, _, tail = stat.read_text().rpartition(")")
            except OSError:
                continue
            if head.endswith("(kwin_wayland") and int(tail.split()[2]) == group:
                self._pid = int(stat.parent.name)
                return
        raise AssertionError("the test's own kwin_wayland is not running")

    @contextlib.contextmanager
    def stopped(self) -> Generator[Callable[[], None]]:
        """Yields a function that resumes KWin early."""

        def resume() -> None:
            os.kill(self._pid, signal.SIGCONT)

        os.kill(self._pid, signal.SIGSTOP)
        try:
            yield resume
        finally:
            resume()


@contextlib.contextmanager
def held(pid: int) -> Generator[None]:
    """Freeze a process, so that what it was sent waits for the test."""
    os.kill(pid, signal.SIGSTOP)
    try:
        yield
    finally:
        os.kill(pid, signal.SIGCONT)


# ── interaction probe ─────────────────────────────────────────────────────


def entry_text(probe: Probe) -> str:
    nodes = AtspiOracle(probe.dbus_address).find(app=PROBE_APP, name="Keyboard Target")
    assert len(nodes) == 1, nodes
    return nodes[0].text or ""


def wait_for_entry(probe: Probe, expected: str) -> None:
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    while (actual := entry_text(probe)) != expected and time.monotonic() < deadline:
        time.sleep(POLL_S)
    assert actual == expected


# ── gui probe and pixels ──────────────────────────────────────────────────

# gui_probe.py paints its Animation Target button in this colour.
BUTTON_COLOR: Final = (0x1F, 0x5F, 0x9F)
_COLOR_TOLERANCE = 12


@dataclass
class GuiProbe:
    engine: AutomationEngine
    app: str = "gui_probe.py"

    @classmethod
    def launch(cls, engine: AutomationEngine) -> GuiProbe:
        probe = cls(engine)
        engine.app_launch(f"python3 {SUPPORT / probe.app}", env=dict(PROBE_ENV))
        found = engine.element_query(
            Locator(app=probe.app, query="Animation Target"), wait=Wait(timeout_ms=15_000)
        )
        assert found.wait is not None and found.wait.satisfied, found.render()
        return probe

    def window(self) -> WindowSelector:
        return WindowSelector(app_id=self.app)

    def button(self) -> Rect:
        found = self.engine.element_query(Locator(app=self.app, query="Animation Target"))
        [rect] = [e.rect for e in found.elements if e.name == "Animation Target"]
        assert rect is not None, found.render()
        return rect

    def clicked(self) -> bool:
        """Whether the button's animation, which a click starts, has begun."""
        found = self.engine.element_query(Locator(app=self.app, query="animation_status:"))
        [status] = [e.name for e in found.elements if e.name.startswith("animation_status:")]
        return status != "animation_status: 0"


def color_region(path: str | Path, color: tuple[int, int, int]) -> Rect | None:
    """Bounding box of the solid area of ``color``."""
    with Image.open(path) as image:
        bands = image.convert("RGB").split()
    masks = [
        band.point(lambda v, t=target: 255 if abs(v - t) <= _COLOR_TOLERANCE else 0)
        for band, target in zip(bands, color, strict=True)
    ]
    mask = ImageChops.multiply(ImageChops.multiply(masks[0], masks[1]), masks[2])
    # Takes one pixel off every edge, and with that all of the matches in glyphs and window edges.
    box = mask.filter(ImageFilter.MinFilter(3)).getbbox()
    if box is None:
        return None
    x0, y0, x1, y1 = box
    return Rect(x=x0 - 1, y=y0 - 1, width=x1 - x0 + 2, height=y1 - y0 + 2)


def difference(first: str | Path, second: str | Path) -> Image.Image:
    """The largest channel difference of each pixel, as a greyscale image."""
    with Image.open(first) as a, Image.open(second) as b:
        assert a.size == b.size, (a.size, b.size)
        red, green, blue = ImageChops.difference(a.convert("RGB"), b.convert("RGB")).split()
    return ImageChops.lighter(ImageChops.lighter(red, green), blue)
