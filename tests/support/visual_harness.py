"""A KWin to connect to whose screen can be captured, and what the capture tests do to it."""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import dbus
import dbus.bus
import pytest
from _asserts import wait_until
from _suite_policy import CAPTURE_SKIP_PREFIX, NESTED_X11_SKIP_PREFIX, required_capabilities
from host_desktop import connect
from session_harness import live_kwin

if TYPE_CHECKING:
    from collections.abc import Generator

    from driver.core import AutomationEngine

_SCREENSHOT2 = "org.kde.KWin.ScreenShot2"
_PROVIDER_READY_TIMEOUT_S = 10.0
_READY_BUS_NAMES = {"org.a11y.Bus", "org.kde.KWin"}


@functools.cache
def requires_native_capture() -> bool:
    """Whether this KWin, 6.8 or later, captures only its own outputs and no X11 window."""
    result = subprocess.run(
        ["kwin_wayland", "--version"],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    version = re.search(r"\bkwin(?:_wayland)?\s+(\d+)\.(\d+)", result.stdout + result.stderr)
    assert version is not None, result
    return (int(version[1]), int(version[2])) >= (6, 8)


@functools.cache
def captures_virtual_outputs() -> bool:
    """Whether this KWin can capture a virtual session here.

    KWin before 6.8 never answers ScreenShot2 without a GPU. Later ones do with ``/dev/udmabuf``.
    """
    if not requires_native_capture():
        return False
    if os.access("/dev/udmabuf", os.R_OK | os.W_OK):
        return True
    if "udmabuf" in required_capabilities(os.environ):
        pytest.fail("required capability 'udmabuf' is unavailable: /dev/udmabuf is not writable")
    return False


def _provides_screenshots(bus: dbus.bus.BusConnection) -> bool:
    provider = bus.get_object("org.kde.KWin", "/org/kde/KWin/ScreenShot2", introspect=False)
    try:
        xml = provider.Introspect(dbus_interface="org.freedesktop.DBus.Introspectable", timeout=2)
    except dbus.DBusException as error:
        if error.get_dbus_name() in {
            "org.freedesktop.DBus.Error.UnknownObject",
            "org.freedesktop.DBus.Error.UnknownInterface",
        }:
            return False
        raise
    return f'"{_SCREENSHOT2}"' in str(xml)


def _wait_for_provider(bus: dbus.bus.BusConnection) -> None:
    wait_until(
        lambda: _provides_screenshots(bus) and bus.name_has_owner(_SCREENSHOT2),
        "no ScreenShot2",
        _PROVIDER_READY_TIMEOUT_S,
    )


@contextmanager
def screenshot_provider_unavailable(dbus_address: str) -> Generator[None]:
    """Unload KWin's screenshot plugin. A KWin that has none stays as it is."""
    bus = connect(dbus_address)
    if not _provides_screenshots(bus):
        yield
        return
    plugins = dbus.Interface(
        bus.get_object("org.kde.KWin", "/Plugins", introspect=False), "org.kde.KWin.Plugins"
    )
    plugins.UnloadPlugin("screenshot", timeout=5)
    try:
        wait_until(
            lambda: not _provides_screenshots(bus),
            "ScreenShot2 is still there",
            _PROVIDER_READY_TIMEOUT_S,
        )
        yield
    finally:
        assert plugins.LoadPlugin("screenshot", timeout=5)
        _wait_for_provider(bus)


def _client_env(dbus_address: str, wayland_display: str) -> dict[str, str]:
    env = {
        **os.environ,
        "DBUS_SESSION_BUS_ADDRESS": dbus_address,
        "WAYLAND_DISPLAY": wayland_display,
        "QT_QPA_PLATFORM": "wayland",
        "XDG_CURRENT_DESKTOP": "KDE",
        "XDG_SESSION_TYPE": "wayland",
    }
    env.pop("DISPLAY", None)
    return env


def _home_env(home: str) -> dict[str, str]:
    return {
        "HOME": home,
        "XDG_CONFIG_HOME": f"{home}/.config",
        "XDG_DATA_HOME": f"{home}/.local/share",
        "XDG_STATE_HOME": f"{home}/.local/state",
    }


def spectacle_oracle(dbus_address: str, wayland_display: str, output: Path) -> None:
    """Have Spectacle write a PNG of the whole screen, with settings nobody changed."""
    from PIL import Image

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home:
        subprocess.run(
            ["/usr/bin/spectacle", "-b", "-n", "-f", "-o", str(output)],
            env=_client_env(dbus_address, wayland_display) | _home_env(home),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )
    with Image.open(output) as image:
        image.load()


def set_output_scale(dbus_address: str, wayland_display: str, scale: float) -> None:
    """Scale every output through KScreen and wait until KWin applied it."""
    env = _client_env(dbus_address, wayland_display)

    def kscreen_doctor(*args: str) -> str:
        return subprocess.run(
            ["kscreen-doctor", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout

    def outputs() -> list[dict[str, Any]]:
        listed = json.loads(kscreen_doctor("--json"))["outputs"]
        return [output for output in listed if output.get("enabled", True)]

    arguments = [f"output.{output['name']}.scale.{scale:g}" for output in outputs()]
    assert arguments, "no enabled outputs"
    kscreen_doctor(*arguments)
    wait_until(
        lambda: all(abs(output["scale"] - scale) < 1e-3 for output in outputs()),
        f"the scale is not {scale:g}",
        15,
    )


@contextmanager
def _xvfb(width: int, height: int) -> Generator[str]:
    """An X server for KWin's output window; yields its display."""
    screen = ["-screen", "0", f"{width}x{height}x24"]
    process = subprocess.Popen(
        ["Xvfb", "-displayfd", "1", *screen, "-nolisten", "tcp", "-noreset"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert process.stdout is not None
    try:
        # Written once the server accepts connections.
        number = process.stdout.readline().decode().strip()
        assert number.isdigit(), "Xvfb did not start"
        yield f":{number}"
    finally:
        process.terminate()
        process.wait(timeout=10)
        process.stdout.close()


@dataclass(frozen=True)
class NestedVisualKWin:
    dbus_address: str
    wayland_display: str
    capture_backend: str
    capture_env: dict[str, str]


@contextmanager
def nested_visual_kwin(
    *,
    scale: float = 1.0,
    screen_size: tuple[int, int] = (1280, 800),
    backend: Literal["x11-scrot", "screenshot2"] | None = None,
) -> Generator[NestedVisualKWin]:
    """A KWin to connect to, with a screen that ``backend`` can capture.

    ``x11-scrot`` is a KWin window on an Xvfb, ``screenshot2`` a virtual output; the default is
    the one this KWin can do. The test is skipped where it cannot do ``backend``. ``screen_size``
    is in device pixels, so the logical size is ``screen_size / scale``.
    """
    native = requires_native_capture() if backend is None else backend == "screenshot2"
    if native and not captures_virtual_outputs():
        pytest.skip(CAPTURE_SKIP_PREFIX)
    if not native and requires_native_capture():
        pytest.skip(NESTED_X11_SKIP_PREFIX)
    # KWin saves the scale of its outputs and restores it in the next session.
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as home,
        nullcontext("") if native else _xvfb(*screen_size) as x_display,
        live_kwin(
            screen_size=screen_size,
            x_display=x_display,
            env={**_home_env(home), "LIBGL_ALWAYS_SOFTWARE": "1"},
        ) as live,
    ):
        bus = connect(live.dbus_address)
        wait_until(lambda: set(bus.list_names()) >= _READY_BUS_NAMES, "KWin is not on the bus")
        if scale != 1.0:
            set_output_scale(live.dbus_address, live.wayland_display, scale)
        if native:
            _wait_for_provider(bus)
            spectacle_oracle(live.dbus_address, live.wayland_display, Path(home) / "ready.png")
        # KWin answers on D-Bus before it has drawn its first frame.
        time.sleep(0.5)
        yield NestedVisualKWin(
            dbus_address=live.dbus_address,
            wayland_display=live.wayland_display,
            capture_backend="screenshot2" if native else "x11-scrot",
            capture_env={
                "DISPLAY": x_display,
                "AGENT_KWIN_X11_SCREENSHOT": "0" if native else "1",
            },
        )


def connect_to(engine: AutomationEngine, visual: NestedVisualKWin) -> None:
    """Connect ``engine`` to ``visual``, with the capture backend that works there."""
    with pytest.MonkeyPatch.context() as patch:
        for name, value in visual.capture_env.items():
            patch.setenv(name, value)
        info = engine.session_connect(
            dbus_address=visual.dbus_address, wayland_display=visual.wayland_display
        )
    assert info.input_backend == "eis", info
