"""A window whose colour is the time it was painted, so that an image tells how old it is.

``clock_window.py TITLE clock|cover``: a cover has one colour. Prints a line per click.
"""

from __future__ import annotations

import sys
import time

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

# The blue channel of a clock. Red and green are the low and high byte of the time in 0.1 s.
MARKER = 77


def main() -> None:
    title, kind = sys.argv[1:]
    window = Gtk.Window(title=title, default_width=400, default_height=300)
    area = Gtk.EventBox(name="area")
    window.add(area)
    style = Gtk.CssProvider()
    area.get_style_context().add_provider(style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    def paint() -> bool:
        ticks = int(time.time() * 10)
        clock = (ticks & 255, ticks >> 8 & 255, MARKER)
        color = clock if kind == "clock" else (0, 0, 200)
        style.load_from_data(f"#area {{ background: rgb{color}; transition: none; }}".encode())
        return True

    def click(_area: Gtk.EventBox, event: Gdk.EventButton) -> None:
        print(f"click {event.x:.0f} {event.y:.0f}", flush=True)

    area.connect("button-press-event", click)
    paint()
    GLib.timeout_add(100, paint)
    window.show_all()
    Gtk.main()


if __name__ == "__main__":
    main()
