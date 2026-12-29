"""The names of the tools, written out so that tests can compare the program with them."""

from __future__ import annotations

from typing import Final

# In the order of the listing.
TOOL_NAMES: Final[tuple[str, ...]] = (
    "session_start",
    "session_connect",
    "session_stop",
    "session_info",
    "app_launch",
    "app_log",
    "screen_capture",
    "element_query",
    "element_act",
    "window_list",
    "desktop_list",
    "window_focus",
    "window_place",
    "window_close",
    "pointer_click",
    "pointer_move",
    "pointer_scroll",
    "pointer_drag",
    "pointer_hold",
    "keyboard_press",
    "keyboard_type",
    "keyboard_hold",
    "touch_tap",
    "touch_swipe",
    "touch_pinch",
    "clipboard_read",
    "clipboard_write",
    "dbus_call",
    "wayland_list",
)
