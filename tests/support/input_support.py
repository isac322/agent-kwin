"""Shared parts of the input tests: a desktop with keyboard layouts, and KWin's device changes."""

from __future__ import annotations

import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Final

import dbus
import dbus.bus
import pytest
from dbus.lowlevel import SignalMessage
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from probe_session import POLL_S
from session_harness import live_kwin
from visual_harness import set_output_scale

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from probe_session import Probe
    from session_harness import LiveKWin

    from driver.models import SessionInfo

# An X keycode, as GDK logs it, is the evdev keycode plus this.
X_KEYCODE_OFFSET: Final = 8
_LAYOUT_SIGNAL_TIMEOUT_S: Final = 5.0


# -- keyboard layouts --------------------------------------------------------


def write_layouts(config: Path, layouts: str, options: str = "") -> None:
    """Make ``config`` an ``XDG_CONFIG_HOME`` whose Plasma keyboard settings are these."""
    config.mkdir(exist_ok=True)
    (config / "kxkbrc").write_text(
        f"[Layout]\nLayoutList={layouts}\nUse=true\nOptions={options}\nResetOldOptions=true\n"
    )
    # A key that repeats while it is held would add events at any time.
    (config / "kcminputrc").write_text("[Keyboard]\nKeyRepeat=nothing\n")


@contextmanager
def desktop_with_layouts(config: Path, layouts: str, options: str = "") -> Generator[LiveKWin]:
    write_layouts(config, layouts, options)
    with pytest.MonkeyPatch.context() as patched:
        patched.setenv("XDG_CONFIG_HOME", str(config))
        with live_kwin() as live:
            yield live


def set_layout(live: LiveKWin, index: int) -> None:
    """Switch the active layout like the user's switcher; the keymap stays the same."""
    bus = dbus.bus.BusConnection(live.dbus_address)
    try:
        layouts = dbus.Interface(
            bus.get_object("org.kde.KWin", "/Layouts"), "org.kde.KeyboardLayouts"
        )
        layouts.setLayout(dbus.UInt32(index))
        assert int(layouts.getLayout()) == index
    finally:
        bus.close()


# -- device changes ----------------------------------------------------------


class KeyboardLayoutTrigger:
    """Make KWin reconfigure its keyboard layouts, as a layout settings change does.

    KWin 6.4+ watches kxkbrc through KConfigWatcher and KWin 6.3 listens for
    org.kde.keyboard reloadConfig, so both signals are sent. A synchronous call
    to KWin on the same connection follows them: messages on one connection
    arrive in order, so its reply means KWin has handled the signals and queued
    the EIS keyboard replacement. KWin announces every reconfigure with the
    public org.kde.KeyboardLayouts.layoutListChanged signal, which proves the
    trigger took effect on this KWin version.
    """

    def __init__(self, dbus_address: str) -> None:
        self._bus = dbus.bus.BusConnection(dbus_address, mainloop=DBusGMainLoop())
        self._announced = 0
        self._bus.add_signal_receiver(
            self._on_layout_list_changed,
            signal_name="layoutListChanged",
            dbus_interface="org.kde.KeyboardLayouts",
            path="/Layouts",
        )
        # The match rule must be in place before the first trigger.
        self._barrier()

    def close(self) -> None:
        self._bus.close()

    def reconfigure(self) -> None:
        expected = self._announced + 1
        notify = SignalMessage("/kxkbrc", "org.kde.kconfig.notify", "ConfigChanged")
        changed_keys = dbus.Array([dbus.ByteArray(b"LayoutList")], signature="ay")
        notify.append(dbus.Dictionary({dbus.String("Layout"): changed_keys}, signature="saay"))
        self._bus.send_message(notify)
        self._bus.send_message(SignalMessage("/Layouts", "org.kde.keyboard", "reloadConfig"))
        self._barrier()
        context = GLib.MainContext.default()
        deadline = time.monotonic() + _LAYOUT_SIGNAL_TIMEOUT_S
        while self._announced < expected and time.monotonic() < deadline:
            if not context.iteration(False):
                time.sleep(POLL_S)
        assert self._announced >= expected, "KWin did not reconfigure its keyboard layouts"

    def _barrier(self) -> None:
        kwin = self._bus.get_object("org.kde.KWin", "/org/kde/KWin")
        dbus.Interface(kwin, "org.freedesktop.DBus.Introspectable").Introspect(timeout=5)

    def _on_layout_list_changed(self, *_args: object) -> None:
        self._announced += 1


def replace_keyboard(probe: Probe) -> None:
    trigger = KeyboardLayoutTrigger(probe.dbus_address)
    try:
        trigger.reconfigure()
    finally:
        trigger.close()


def replace_pointer(session: SessionInfo, scale: float) -> None:
    """Rescale the output through KScreen: KWin replaces the absolute pointer and touch device."""
    set_output_scale(session.dbus_address, session.wayland_socket, scale)
