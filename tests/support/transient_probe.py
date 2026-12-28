"""GTK 3 application with a window, a transient of it and a transient of that one."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk  # noqa: E402

TITLES = ("Transient Probe Parent", "Transient Probe Dialog", "Transient Probe Grandchild")


def main() -> None:
    parent = None
    for title, size in zip(TITLES, ((480, 320), (240, 120), (200, 100)), strict=True):
        window = Gtk.Window(title=title)
        window.set_default_size(*size)
        window.set_transient_for(parent)
        window.show_all()
        parent = window
    Gtk.main()


if __name__ == "__main__":
    main()
