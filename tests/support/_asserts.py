"""Waiting, and checks of a result's text and image files."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from driver.core import Json

_SCREENSHOT_LINE = re.compile(r"^Screenshot saved: (.+) \((\d+(?:\.\d+)?) KB\)$", re.MULTILINE)
_COORDINATE_LINE = re.compile(
    r"Coordinate space: logical; origin \((-?\d+), (-?\d+)\); size (\d+)x(\d+); "
    r"backend (\S+)(?: \([^)]*\))?; coverage (full|partial)"
)


def wait_until(condition: Callable[[], object], message: str, timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, f"waited {timeout_s:g} s: {message}"
        time.sleep(0.05)


@dataclass(frozen=True)
class CoordinateSpace:
    """The logical mapping a screenshot or frame line reports."""

    origin: tuple[int, int]
    size: tuple[int, int]
    backend: str
    coverage: str


def screenshot_path(output: str) -> Path:
    """Path of the PNG named by a ``screen_capture`` result text."""
    match = _SCREENSHOT_LINE.search(output)
    assert match is not None, f"unexpected screenshot output: {output[:500]}"
    return Path(match.group(1))


def coordinate_spaces(output: str) -> list[CoordinateSpace]:
    """Every logical coordinate-space line in a screenshot or frame-burst result."""
    return [
        CoordinateSpace((int(x), int(y)), (int(width), int(height)), backend, coverage)
        for x, y, width, height, backend, coverage in _COORDINATE_LINE.findall(output)
    ]


def frame_png(frame: Json) -> Path:
    """The PNG of a frame, checked to exist with the reported image size."""
    from PIL import Image

    path = Path(frame.path)
    with Image.open(path) as image:
        assert (image.format, image.size) == ("PNG", (frame.width, frame.height)), frame
    return path
