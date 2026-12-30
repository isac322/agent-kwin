"""An application that locks the pointer, as games and 3D viewports do.

A fullscreen window takes a persistent lock (zwp_pointer_constraints_v1) and prints what reaches
it: the lock, the relative motions (zwp_relative_pointer_v1), the absolute motions and the buttons.
It needs the standard library only, so it speaks the Wayland wire protocol itself.
"""

from __future__ import annotations

import os
import socket
import struct
from pathlib import Path

TITLE = "Pointer lock probe"

# The ids of the objects, in the order in which they are created: the compositor accepts no gaps.
DISPLAY, REGISTRY, SYNC, COMPOSITOR, SHM, SEAT, WM_BASE, CONSTRAINTS, MANAGER = range(1, 10)
POINTER, RELATIVE, SURFACE, XDG_SURFACE, TOPLEVEL, POOL, BUFFER, LOCK = range(10, 18)

GLOBALS = {
    "wl_compositor": COMPOSITOR,
    "wl_shm": SHM,
    "wl_seat": SEAT,
    "xdg_wm_base": WM_BASE,
    "zwp_pointer_constraints_v1": CONSTRAINTS,
    "zwp_relative_pointer_manager_v1": MANAGER,
}
XRGB8888 = 1
PERSISTENT = 2


def string(text: str) -> bytes:
    data = text.encode() + b"\0"
    return struct.pack("=I", len(data)) + data + b"\0" * (-len(data) % 4)


class Probe:
    def __init__(self) -> None:
        self._socket = socket.socket(socket.AF_UNIX)
        runtime = Path(os.environ["XDG_RUNTIME_DIR"])
        self._socket.connect(str(runtime / os.environ["WAYLAND_DISPLAY"]))
        self.size = (0, 0)
        self.buttons: set[int] = set()
        self.mapped = False
        self.lock_requested = False

    def send(self, target: int, opcode: int, body: bytes = b"", fds: tuple[int, ...] = ()) -> None:
        message = struct.pack("=IHH", target, opcode, len(body) + 8) + body
        if fds:
            socket.send_fds(self._socket, [message], fds)
        else:
            self._socket.sendall(message)

    def event(self) -> tuple[int, int, bytes]:
        head = self._socket.recv(8, socket.MSG_WAITALL)
        if len(head) < 8:
            raise SystemExit("the compositor closed the connection")
        target, opcode, size = struct.unpack("=IHH", head)
        return target, opcode, self._socket.recv(size - 8, socket.MSG_WAITALL) if size > 8 else b""

    def setup(self) -> None:
        self.send(DISPLAY, 1, struct.pack("=I", REGISTRY))  # get_registry
        self.send(DISPLAY, 0, struct.pack("=I", SYNC))
        names: dict[str, int] = {}
        while (event := self.event())[0] != SYNC:
            if event[:2] == (REGISTRY, 0):
                name, length = struct.unpack_from("=II", event[2])
                names[event[2][8 : 8 + length - 1].decode()] = name
        for interface, new_id in GLOBALS.items():
            tail = struct.pack("=II", 1, new_id)  # version 1 has all that is used here
            self.send(REGISTRY, 0, struct.pack("=I", names[interface]) + string(interface) + tail)
        self.send(SEAT, 0, struct.pack("=I", POINTER))  # get_pointer
        self.send(MANAGER, 1, struct.pack("=II", RELATIVE, POINTER))  # get_relative_pointer
        self.send(COMPOSITOR, 0, struct.pack("=I", SURFACE))  # create_surface
        self.send(WM_BASE, 2, struct.pack("=II", XDG_SURFACE, SURFACE))  # get_xdg_surface
        self.send(XDG_SURFACE, 1, struct.pack("=I", TOPLEVEL))  # get_toplevel
        self.send(TOPLEVEL, 2, string(TITLE))
        self.send(TOPLEVEL, 11, struct.pack("=I", 0))  # set_fullscreen
        self.send(SURFACE, 6)  # commit

    def show(self) -> None:
        """Attach a black buffer of the configured size, which maps the window."""
        width, height = self.size
        stride, size = width * 4, width * height * 4
        fd = os.memfd_create("pointer-lock-probe")
        os.ftruncate(fd, size)
        self.send(SHM, 0, struct.pack("=Ii", POOL, size), (fd,))  # create_pool
        os.close(fd)
        buffer = struct.pack("=IiiiiI", BUFFER, 0, width, height, stride, XRGB8888)
        self.send(POOL, 0, buffer)  # create_buffer
        self.send(SURFACE, 1, struct.pack("=Iii", BUFFER, 0, 0))  # attach
        self.send(SURFACE, 2, struct.pack("=iiii", 0, 0, width, height))  # damage
        self.send(SURFACE, 6)  # commit
        self.mapped = True
        print(f"mapped {width}x{height}", flush=True)

    def handle(self, target: int, opcode: int, body: bytes) -> None:
        match target, opcode:
            case 1, 0:
                raise SystemExit(f"protocol error: {body!r}")
            case t, 0 if t == WM_BASE:
                self.send(WM_BASE, 3, body)  # pong
            case t, 0 if t == TOPLEVEL:
                self.size = struct.unpack_from("=ii", body)
            case t, 0 if t == XDG_SURFACE:
                self.send(XDG_SURFACE, 4, body)  # ack_configure
                if not self.mapped:
                    self.show()
            case t, 0 if t == POINTER and not self.lock_requested:  # enter
                # Only a surface with the pointer on it gets the lock.
                lock = struct.pack("=IIIII", LOCK, SURFACE, POINTER, 0, PERSISTENT)
                self.send(CONSTRAINTS, 1, lock)  # lock_pointer
                self.lock_requested = True
            case t, 0 if t == LOCK:
                print("locked", flush=True)
            case t, 1 if t == LOCK:
                print("unlocked", flush=True)
            case t, 2 if t == POINTER:  # motion, in 24.8 fixed point
                _, x, y = struct.unpack("=Iii", body)
                print(f"absolute x={x / 256:g} y={y / 256:g}", flush=True)
            case t, 3 if t == POINTER:  # button
                _, _, button, pressed = struct.unpack("=IIII", body)
                (self.buttons.add if pressed else self.buttons.discard)(button)
                print(f"button={button} {'down' if pressed else 'up'}", flush=True)
            case t, 0 if t == RELATIVE:
                _, _, dx, dy = struct.unpack_from("=IIii", body)
                held = ",".join(map(str, sorted(self.buttons))) or "none"
                print(f"relative dx={dx / 256:g} dy={dy / 256:g} held={held}", flush=True)

    def run(self) -> None:
        self.setup()
        while True:
            self.handle(*self.event())


if __name__ == "__main__":
    Probe().run()
