"""Helpers of the clipboard, unicode paste and screen capture tests.

- ``wl_paste``, ``selection``, ``offered_types``, ``copy``, ``seed``: the session's selection
  through wl-clipboard, never through the program.
- ``held_selection``: a second real client that owns a selection with several formats.
- ``helpers``: the program's own helper processes.
- ``konsole_with_cat``: a terminal that writes what it gets to a file.
- ``color_region``, ``difference``: what an image shows.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

from _asserts import wait_until
from elements_support import wait_for
from PIL import Image, ImageChops, ImageFilter
from session_support import processes

from driver.models import Locator, Rect, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Generator

    from driver.core import AutomationEngine

WAIT_TIMEOUT_S: Final = 5.0
# The formats of a transient text, the last of which tells clipboard managers to forget it.
HINT_MIME: Final = "x-kde-passwordManagerHint"
TRANSIENT_MIMES: Final = {"text/plain;charset=utf-8", "text/plain", HINT_MIME}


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
        WAIT_TIMEOUT_S,
    )


@contextlib.contextmanager
def held_selection(display: str, offers: dict[str, bytes]) -> Generator[subprocess.Popen[bytes]]:
    """``held_source.py`` as the owner of ``offers``; see there for its commands."""
    args = [part for mime, data in offers.items() for part in (mime, data.hex())]
    owner = subprocess.Popen(
        [sys.executable, str(Path(__file__).with_name("held_source.py")), *args],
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
    display_variable = f"WAYLAND_DISPLAY={display}"
    return {
        process.pid: "\0".join([*process.argv, *process.environ()]).encode()
        for process in processes()
        if name in process.argv and display_variable in process.environ()
    }


# ── pixels ────────────────────────────────────────────────────────────────

# The interaction probe's Click Target.
BUTTON_COLOR: Final = (0x28, 0x5A, 0xA6)
_COLOR_TOLERANCE = 12


def konsole_with_cat(engine: AutomationEngine, directory: Path) -> tuple[int, Path]:
    """A focused Konsole and the file with every byte that its terminal passes on.

    The file holds ``ready`` and a newline at first, typed as keys.
    """
    received = directory / "received"
    script = directory / "cat.sh"
    script.write_text(f"#!/bin/sh\nexec cat > {shlex.quote(str(received))}\n")
    script.chmod(0o755)
    konsole = engine.app_launch(f"konsole --separate -e {shlex.quote(str(script))}")
    wait_for(engine, Locator(app="konsole"))
    engine.window_focus(WindowSelector(app_id="org.kde.konsole"))
    engine.keyboard_type("ready\n")
    wait_until(lambda: received.exists() and received.read_bytes() == b"ready\n", "cat", 15)
    return konsole.pid, received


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
