"""A real data-control client that owns a selection with several MIME types.

Run as a script: ``held_source.py MIME HEX [MIME HEX ...]``, with the session's
``WAYLAND_DISPLAY``. It prints OWNED once the selection is set, HELD <mime> when it holds a request
back, and CANCELLED, before it exits, when another client replaced the selection. It reads two
commands from stdin:

- COUNT: from now on hold the final request of a snapshot. That is the first request for the last
  offered MIME that arrives after every other offered MIME was served since COUNT. All other
  requests are served at once.
- RELEASE: answer the held request.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import select
import signal
import sys
from typing import TYPE_CHECKING, Any

from driver import wayland_bindings as wb

if TYPE_CHECKING:
    from collections.abc import Callable


def main(argv: list[str]) -> int:
    offers = {mime: bytes.fromhex(data) for mime, data in zip(argv[0::2], argv[1::2], strict=True)}
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    wl = wb.Wl()
    lib = wl.lib

    display = lib.wl_display_connect(None)
    if not display:
        return 1
    handlers: dict[int, Callable[[str, Any], None]] = {}
    globals_found: list[tuple[int, str]] = []
    pending: list[tuple[str, int]] = []
    state = {"cancelled": False}

    def dispatch(_data: Any, target: int | None, _op: int, msg: Any, args: Any) -> int:
        try:
            handler = handlers.get(int(target or 0))
            if handler is not None:
                handler(msg.contents.name.decode(), args)
        except Exception as exc:  # never unwind through libwayland
            sys.stderr.write(f"held-source handler error: {exc!r}\n")
        return 0

    trampoline = wb.DISPATCHER_T(dispatch)

    def listen(proxy: int, handler: Callable[[str, Any], None]) -> None:
        lib.wl_proxy_add_dispatcher(proxy, trampoline, None, None)
        handlers[int(proxy)] = handler

    def on_registry(name: str, args: Any) -> None:
        if name == "global":
            globals_found.append((args[0].u, args[1].s.decode()))

    def on_source(name: str, args: Any) -> None:
        if name == "send":
            pending.append((args[0].s.decode(), args[1].h))
        elif name == "cancelled":
            state["cancelled"] = True

    none = (wb.WlArgument * 1)()
    registry = lib.wl_proxy_marshal_array_constructor_versioned(
        display, 1, none, ctypes.byref(wl.wl_registry_interface), 1
    )
    listen(registry, on_registry)
    lib.wl_display_roundtrip(display)

    names = {iface: name for name, iface in globals_found}
    prefix = "ext" if "ext_data_control_manager_v1" in names else "zwlr"
    tables = wb.ProtocolTables(prefix, wl.wl_seat_interface)

    def bind(name: int, iface: Any) -> int:
        bind_args = (wb.WlArgument * 4)()
        bind_args[0].u = name
        bind_args[1].s = iface.name
        bind_args[2].u = 1
        return lib.wl_proxy_marshal_array_flags(registry, 0, ctypes.byref(iface), 1, 0, bind_args)

    manager = bind(names[tables.manager_global], tables.manager)
    seat = bind(names["wl_seat"], wl.wl_seat_interface)
    device_args = (wb.WlArgument * 2)()
    device_args[1].o = seat
    device = lib.wl_proxy_marshal_array_constructor_versioned(
        manager, 1, device_args, ctypes.byref(tables.device), 1
    )
    source = lib.wl_proxy_marshal_array_constructor_versioned(
        manager, 0, (wb.WlArgument * 1)(), ctypes.byref(tables.source), 1
    )
    listen(source, on_source)
    for mime in offers:
        offer_args = (wb.WlArgument * 1)()
        offer_args[0].s = mime.encode()
        lib.wl_proxy_marshal_array(source, 0, offer_args)
    select_args = (wb.WlArgument * 1)()
    select_args[0].o = source
    lib.wl_proxy_marshal_array(device, 0, select_args)
    lib.wl_display_roundtrip(display)
    print("OWNED", flush=True)

    def serve(mime: str, fd: int) -> None:
        with contextlib.suppress(OSError):
            os.set_blocking(fd, True)
            view = memoryview(offers.get(mime, b""))
            while view:
                view = view[os.write(fd, view) :]
        os.close(fd)

    counting = False
    released = False
    last_mime = list(offers)[-1]
    served_since_count: set[str] = set()
    held: list[tuple[str, int]] = []
    wl_fd = lib.wl_display_get_fd(display)
    stdin_open = True
    while not state["cancelled"]:
        if lib.wl_display_dispatch_pending(display) < 0:
            return 2
        for mime, fd in pending:
            if (
                counting
                and not released
                and not held
                and mime == last_mime
                and served_since_count >= set(offers) - {last_mime}
            ):
                held.append((mime, fd))
                print(f"HELD {mime}", flush=True)
                continue
            if counting:
                served_since_count.add(mime)
            serve(mime, fd)
        pending.clear()
        if state["cancelled"]:
            break
        lib.wl_display_flush(display)
        poller = select.poll()
        poller.register(wl_fd, select.POLLIN)
        if stdin_open:
            poller.register(0, select.POLLIN)
        for fd, _events in poller.poll():
            if fd == 0:
                line = sys.stdin.buffer.readline()
                if not line:
                    stdin_open = False
                elif line.strip() == b"COUNT":
                    counting = True
                elif line.strip() == b"RELEASE":
                    released = True
                    for mime, held_fd in held:
                        serve(mime, held_fd)
                    held.clear()
            elif lib.wl_display_dispatch(display) < 0:
                return 2
    print("CANCELLED", flush=True)
    lib.wl_display_disconnect(display)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
