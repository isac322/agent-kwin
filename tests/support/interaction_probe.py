"""GTK 3 application that logs every pointer, key, scroll and touch event it gets.

Each event is appended to the file named by ``AGENT_KWIN_PROBE_EVENT_LOG`` before GTK dispatches
it, as one JSON line:

- ``kind``: ``motion``, ``button_press``, ``button_release``, ``gtk_double_press``,
  ``gtk_triple_press``, ``key_press``, ``key_release``, ``scroll`` or ``touch_*``;
- ``button`` or ``key`` and ``keycode``, ``x``/``y`` (rounded, in the window), ``mods`` and
  ``held`` (modifiers and buttons that were down before the event), ``held_mods`` (modifiers that
  are down after a key event), ``direction``/``dx``/``dy``/``is_stop`` of a scroll, ``touch``
  (which finger);
- ``mono_ns`` and ``real_ns`` (CLOCK_MONOTONIC and CLOCK_REALTIME at dispatch) and ``event_time``
  (the compositor's, in ms).

The window has a ``Click Target`` in one solid colour, a ``Drag Target``, a ``Zoom Target``, a
``Keyboard Target`` entry with the focus, and a ``Hidden Target`` that is never shown.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Final

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

APP_NAME: Final = "Interaction Probe"
# The top of the window stays empty, for a pointer that must touch nothing.
TOP_MARGIN: Final = 60

_BUTTON_NAMES: Final = {1: "left", 2: "middle", 3: "right"}
_MODIFIERS: Final = {
    "alt": Gdk.ModifierType.MOD1_MASK,
    "ctrl": Gdk.ModifierType.CONTROL_MASK,
    "meta": Gdk.ModifierType.META_MASK,
    "shift": Gdk.ModifierType.SHIFT_MASK,
    "super": Gdk.ModifierType.SUPER_MASK,
}
_BUTTON_MASKS: Final = {
    "left": Gdk.ModifierType.BUTTON1_MASK,
    "middle": Gdk.ModifierType.BUTTON2_MASK,
    "right": Gdk.ModifierType.BUTTON3_MASK,
}
# Keys that change a modifier only after their own event.
_MODIFIER_KEYS: Final = {
    f"{key}_{side}": name
    for key, name in {
        "Alt": "alt",
        "Control": "ctrl",
        "Meta": "meta",
        "Shift": "shift",
        "Super": "super",
    }.items()
    for side in "LR"
}
_KINDS: Final = {
    Gdk.EventType.MOTION_NOTIFY: "motion",
    Gdk.EventType.BUTTON_PRESS: "button_press",
    Gdk.EventType.DOUBLE_BUTTON_PRESS: "gtk_double_press",
    Gdk.EventType.TRIPLE_BUTTON_PRESS: "gtk_triple_press",
    Gdk.EventType.BUTTON_RELEASE: "button_release",
    Gdk.EventType.KEY_PRESS: "key_press",
    Gdk.EventType.KEY_RELEASE: "key_release",
    Gdk.EventType.SCROLL: "scroll",
    Gdk.EventType.TOUCH_BEGIN: "touch_begin",
    Gdk.EventType.TOUCH_UPDATE: "touch_update",
    Gdk.EventType.TOUCH_END: "touch_end",
    Gdk.EventType.TOUCH_CANCEL: "touch_cancel",
}

_CSS: Final = b"""
button#click-target {
    background: #285aa6;
    border: 3px solid #15376d;
    border-radius: 7px;
    color: #ffffff;
}
"""


def _names(masks: dict[str, Gdk.ModifierType], state: Gdk.ModifierType) -> list[str]:
    return [name for name, mask in masks.items() if state & mask]


def _position(event: Gdk.Event) -> dict[str, int]:
    """Where the event is in the probe's window, if it has a place."""
    has_coords, x, y = event.get_coords()
    window = event.get_window()
    if not has_coords or window is None:
        return {}
    while window.get_window_type() == Gdk.WindowType.CHILD:
        parent = window.get_effective_parent()
        if parent is None:
            break
        x, y = window.coords_to_parent(x, y)
        window = parent
    return {"x": round(x), "y": round(y)}


class EventLog:
    def __init__(self, path: str) -> None:
        self._file = open(path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        self._fingers: dict[object, int] = {}

    def handle(self, event: Gdk.Event, *_data: object) -> None:
        """The callback of ``Gdk.event_handler_set``."""
        try:
            kind = _KINDS.get(event.get_event_type())
            if kind is not None:
                self._write(event, kind)
        finally:
            Gtk.main_do_event(event)

    def _write(self, event: Gdk.Event, kind: str) -> None:
        _, state = event.get_state()
        mods = _names(_MODIFIERS, state)
        record: dict[str, object] = {"kind": kind, **_position(event)}
        if kind.startswith("touch"):
            record["touch"] = self._finger(event, kind)
        else:
            record["mods"] = mods
        if kind.startswith("key"):
            _, keyval = event.get_keyval()
            _, keycode = event.get_keycode()
            key = Gdk.keyval_name(keyval) or f"keyval-{keyval}"
            changed = {_MODIFIER_KEYS[key]} if key in _MODIFIER_KEYS else set()
            held = {*mods} | changed if kind == "key_press" else {*mods} - changed
            record |= {"key": key, "keycode": keycode, "held_mods": sorted(held)}
        elif kind == "scroll":
            # get_scroll_direction() reports nothing for smooth events; the field does.
            record |= {
                "direction": event.direction.value_nick,
                "dx": float(event.delta_x),
                "dy": float(event.delta_y),
                "is_stop": bool(event.is_stop),
            }
        elif kind == "motion" or "press" in kind or "release" in kind:
            record["held"] = _names(_BUTTON_MASKS, state)
            if kind != "motion":
                _, button = event.get_button()
                record["button"] = _BUTTON_NAMES.get(button, f"button-{button}")
        record |= {
            "mono_ns": time.monotonic_ns(),
            "real_ns": time.time_ns(),
            "event_time": event.get_time(),
        }
        self._file.write(json.dumps(record) + "\n")

    def _finger(self, event: Gdk.Event, kind: str) -> int:
        """The number of the finger; every gesture starts at 0."""
        sequence = event.get_event_sequence()
        if kind == "touch_begin":
            used = self._fingers.values()
            self._fingers[sequence] = min(i for i in range(len(used) + 1) if i not in used)
        finger = self._fingers.get(sequence, -1)
        if kind in {"touch_end", "touch_cancel"}:
            self._fingers.pop(sequence, None)
        return finger


def _button(name: str, height: int) -> Gtk.Button:
    button = Gtk.Button(label=name)
    button.set_name(name.lower().replace(" ", "-"))
    button.set_size_request(420, height)
    button.set_can_focus(False)
    button.add_events(Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.TOUCH_MASK)
    return button


class ProbeWindow(Gtk.ApplicationWindow):
    def __init__(self, application: Gtk.Application) -> None:
        super().__init__(application=application, title=APP_NAME)
        self.set_resizable(False)
        # The window takes every event that no widget selects.
        self.add_events(
            Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.BUTTON_RELEASE_MASK
            | Gdk.EventMask.SCROLL_MASK
            | Gdk.EventMask.SMOOTH_SCROLL_MASK
            | Gdk.EventMask.KEY_PRESS_MASK
            | Gdk.EventMask.KEY_RELEASE_MASK
            | Gdk.EventMask.TOUCH_MASK
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=40)
        root.set_size_request(920, 700)
        root.set_border_width(14)
        row = Gtk.Box(spacing=16, homogeneous=True)
        row.set_margin_top(TOP_MARGIN)
        row.pack_start(_button("Click Target", 90), True, True, 0)
        row.pack_start(_button("Drag Target", 90), True, True, 0)
        self.entry = Gtk.Entry()
        self.entry.get_accessible().set_name("Keyboard Target")
        hidden = _button("Hidden Target", 90)
        hidden.set_no_show_all(True)
        for widget in (row, self.entry, _button("Zoom Target", 96), hidden):
            root.pack_start(widget, False, False, 0)
        self.add(root)

    def disable_event_compression(self) -> None:
        """Keep GDK from merging motions, which loses steps that KWin did send.

        During a press GDK delivers motion to a child window of the grabbing widget. Child
        windows exist only after ``show_all`` realizes the widgets.
        """
        pending = [self.get_window()]
        while pending:
            window = pending.pop()
            if window is not None:
                window.set_event_compression(False)
                pending.extend(window.get_children())


class ProbeApplication(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="io.github.agentkwin.InteractionProbe")

    def do_activate(self) -> None:
        window = ProbeWindow(self)
        window.show_all()
        window.disable_event_compression()
        window.present()
        window.entry.grab_focus()


def main() -> int:
    GLib.set_application_name(APP_NAME)
    Gdk.event_handler_set(EventLog(os.environ["AGENT_KWIN_PROBE_EVENT_LOG"]).handle)
    style = Gtk.CssProvider()
    style.load_from_data(_CSS)
    screen = Gdk.Screen.get_default()
    Gtk.StyleContext.add_provider_for_screen(screen, style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    # Two captures of the idle window are equal.
    Gtk.Settings.get_default().set_property("gtk-cursor-blink", False)
    return ProbeApplication().run(sys.argv)


if __name__ == "__main__":
    raise SystemExit(main())
