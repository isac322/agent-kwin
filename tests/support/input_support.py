"""Shared parts of the input tests: a desktop with keyboard layouts, KWin's device changes, and
the text that a keymap makes of key events.
"""

from __future__ import annotations

import ctypes
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final

import dbus
import dbus.bus
import pytest
from dbus.lowlevel import SignalMessage
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from probe_session import POLL_S, STATE_TIMEOUT_S, Probe
from session_harness import live_kwin
from visual_harness import _apply_output_scale

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable
    from pathlib import Path

    from input_fakes import Event
    from session_harness import LiveKWin

    from driver.core import AutomationEngine

# An X keycode, as GDK logs it, is the evdev keycode plus this.
X_KEYCODE_OFFSET: Final = 8
_LAYOUT_SIGNAL_TIMEOUT_S: Final = 5.0


def wait_for_entry_text(probe: Probe, expected: str) -> None:
    deadline = time.monotonic() + STATE_TIMEOUT_S
    while (actual := probe.entry_text()) != expected:
        assert time.monotonic() < deadline, f"Keyboard Target is {actual!r}, not {expected!r}"
        time.sleep(POLL_S)


# -- keyboard layouts --------------------------------------------------------


def write_layouts(config: Path, layouts: str, options: str = "") -> None:
    """Make ``config`` an ``XDG_CONFIG_HOME`` whose Plasma keyboard settings are these."""
    config.mkdir()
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


def replace_pointer(engine: AutomationEngine, log_dir: Path) -> None:
    """Rescale the output through KScreen: KWin replaces the absolute pointer and touch device."""
    session = engine.session_info().session
    assert session is not None
    _apply_output_scale(
        dbus_address=session.dbus_address,
        wayland_display=session.wayland_socket,
        scale=1.25,
        log_path=log_dir / "kscreen-doctor.log",
        isolated_home={},
    )


# -- key events to text ------------------------------------------------------

_MODIFIER_KEYSYMS: Final = frozenset(
    {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Super_L", "ISO_Level3_Shift"}
)
_EFFECTIVE_MODIFIERS: Final = 1 << 3


def _load_xkbcommon() -> ctypes.CDLL:
    lib = ctypes.CDLL("libxkbcommon.so.0")
    ptr, u32 = ctypes.c_void_p, ctypes.c_uint32
    signatures: dict[str, tuple[Any, list[Any]]] = {
        "xkb_context_new": (ptr, [ctypes.c_int]),
        "xkb_context_unref": (None, [ptr]),
        "xkb_keymap_new_from_string": (ptr, [ptr, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]),
        "xkb_keymap_unref": (None, [ptr]),
        "xkb_state_new": (ptr, [ptr]),
        "xkb_state_unref": (None, [ptr]),
        "xkb_state_update_key": (ctypes.c_int, [ptr, u32, ctypes.c_int]),
        "xkb_state_key_get_one_sym": (u32, [ptr, u32]),
        "xkb_state_mod_name_is_active": (ctypes.c_int, [ptr, ctypes.c_char_p, ctypes.c_int]),
        "xkb_keysym_get_name": (ctypes.c_int, [u32, ctypes.c_char_p, ctypes.c_size_t]),
        "xkb_keysym_to_utf8": (ctypes.c_int, [u32, ctypes.c_char_p, ctypes.c_size_t]),
    }
    for name, (result, arguments) in signatures.items():
        function = getattr(lib, name)
        function.restype, function.argtypes = result, arguments
    return lib


def typed_with(keymap: bytes, events: Iterable[Event]) -> list[str]:
    """What an application gets from key events: ``a``, ``Control+a``, or a dead key's name."""
    lib = _load_xkbcommon()
    context = lib.xkb_context_new(0)
    compiled = lib.xkb_keymap_new_from_string(context, keymap, 1, 0)
    assert compiled, "the keymap does not compile"
    state = lib.xkb_state_new(compiled)
    typed = []
    try:
        for event in events:
            code, pressed = (int(value) for value in event.value)
            keysym = lib.xkb_state_key_get_one_sym(state, code + X_KEYCODE_OFFSET)
            text = ctypes.create_string_buffer(64)
            lib.xkb_keysym_get_name(keysym, text, len(text))
            if pressed and (name := text.value.decode()) not in _MODIFIER_KEYSYMS:
                if lib.xkb_keysym_to_utf8(keysym, text, len(text)) > 0:
                    name = text.value.decode()
                control = lib.xkb_state_mod_name_is_active(state, b"Control", _EFFECTIVE_MODIFIERS)
                typed.append(f"Control+{name}" if control == 1 else name)
            lib.xkb_state_update_key(state, code + X_KEYCODE_OFFSET, pressed)
    finally:
        lib.xkb_state_unref(state)
        lib.xkb_keymap_unref(compiled)
        lib.xkb_context_unref(context)
    return typed
