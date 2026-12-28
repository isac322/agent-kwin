"""``FakeApp``: an accessible application whose reads and actions fail on request."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Self

if TYPE_CHECKING:
    from collections.abc import Callable

ROOT_PATH = "/org/a11y/atspi/accessible/root"
# AtspiRole and AtspiStateType values.
ROLES = {"panel": 39, "button": 43, "application": 75}
EXTENDED_ROLE = 70
ENABLED_VISIBLE = (1 << 8) | (1 << 30)
# The method or property whose reply each fault replaces with a D-Bus error.
FAULTS = {
    "name": "Name",
    "role": "GetRole",
    "description": "Description",
    "action_iface": "GetInterfaces",
    "action_count": "NActions",
    "action_name": "GetName",
    "child_count": "ChildCount",
    "child": "GetChildAtIndex",
}


@dataclass
class Node:
    """One element. ``fault`` is a key of ``FAULTS``; ``do_action`` is true, false or error.

    ``role`` is a role name of the application's own; ``error`` is the text of either failure.
    """

    name: str
    children: list[Node] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    fault: str = ""
    do_action: str = "true"
    role: str = ""
    error: str = ""

    def to_json(self) -> dict[str, Any]:
        return {**vars(self), "children": [child.to_json() for child in self.children]}


def button(name: str, *, fault: str = "", do_action: str = "true") -> Node:
    return Node(name, actions=["Press"], fault=fault, do_action=do_action)


def wait_until(predicate: Callable[[], bool], what: str, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def a11y_address(session_bus: str) -> str:
    """The address of the accessibility bus, which changes when that bus restarts."""
    import dbus.bus

    bus = dbus.bus.BusConnection(session_bus)
    try:
        return str(
            bus.call_blocking(
                "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", "", (), timeout=10
            )
        )
    finally:
        bus.close()


class FakeApp:
    """An application on the accessibility bus of the session at ``session_bus``."""

    def __init__(self, session_bus: str, name: str, children: list[Node], fault: str = "") -> None:
        root = Node(name, children, fault=fault)
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": session_bus}
        env.pop("AT_SPI_BUS_ADDRESS", None)
        self._process = subprocess.Popen(
            [sys.executable, __file__, json.dumps(root.to_json())],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self._delay = 0.0
        self.lines: list[str] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self) -> None:
        assert self._process.stdout is not None
        self.lines.extend(iter(self._process.stdout.readline, ""))

    @property
    def presses(self) -> list[str]:
        """The names of the elements whose action was requested until now, in order."""
        self.set_delay(self._delay)  # its confirmation follows every request already printed
        return [line.removeprefix("act ").strip() for line in self.lines if line[:4] == "act "]

    def set_delay(self, seconds: float) -> None:
        """Take this long for every later answer: slow, but never silent."""
        self._delay = seconds
        assert self._process.stdin is not None
        self._process.stdin.write(f"{seconds}\n")
        self._process.stdin.flush()
        wait_until(lambda: f"delay {seconds}\n" in self.lines, "the new delay")
        self.lines.remove(f"delay {seconds}\n")

    def __enter__(self) -> Self:
        try:
            wait_until(lambda: "ready\n" in self.lines, "the fake application")
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_: object) -> None:
        self._process.kill()
        self._process.wait(timeout=10)
        self._reader.join(timeout=10)
        assert self._process.stdin is not None and self._process.stdout is not None
        self._process.stdin.close()
        self._process.stdout.close()


def _serve(root: dict[str, Any]) -> None:
    """The process of a ``FakeApp``."""
    import dbus
    import dbus.bus
    import dbus.lowlevel
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    DBusGMainLoop(set_as_default=True)
    bus = dbus.bus.BusConnection(a11y_address(os.environ["DBUS_SESSION_BUS_ADDRESS"]))
    unique_name = bus.get_unique_name()
    delay = 0.0

    def read_delays() -> None:
        nonlocal delay
        for line in sys.stdin:
            delay = float(line)
            print(f"delay {delay}", flush=True)

    threading.Thread(target=read_delays, daemon=True).start()
    nodes: dict[str, dict[str, Any]] = {}

    def register(node: dict[str, Any], path: str, parent: str) -> None:
        nodes[path] = node | {"path": path, "parent": parent}
        for child in node["children"]:
            child["path"] = f"/org/a11y/atspi/accessible/{len(nodes)}"
            register(child, child["path"], path)

    register(root, ROOT_PATH, "/org/a11y/atspi/null")

    def reference(path: str) -> tuple[str, dbus.ObjectPath]:
        return unique_name, dbus.ObjectPath(path)

    def role(node: dict[str, Any]) -> str:
        if node["path"] == ROOT_PATH:
            return "application"
        return node["role"] or ("button" if node["actions"] else "panel")

    def properties(node: dict[str, Any]) -> dict[str, object]:
        return {
            "Name": dbus.String(node["name"]),
            "Description": dbus.String(""),
            "ChildCount": dbus.Int32(len(node["children"])),
            "Parent": dbus.Struct(reference(node["parent"]), signature="so"),
            "NActions": dbus.Int32(len(node["actions"])),
            "Id": dbus.Int32(0),
        }

    def answer(node: dict[str, Any], member: str, arguments: list[Any]) -> tuple[str, object]:
        match member:
            case "Get":
                return "v", properties(node)[arguments[1]]
            case "Set":
                return "", None
            case "GetRole":
                return "u", ROLES.get(role(node), EXTENDED_ROLE)
            case "GetRoleName":
                return "s", role(node)
            case "GetState":
                return "au", [ENABLED_VISIBLE, 0]
            case "GetInterfaces":
                names = ["Accessible", *(["Action"] if node["actions"] else [])]
                return "as", [f"org.a11y.atspi.{name}" for name in names]
            case "GetChildAtIndex":
                return "(so)", reference(node["children"][arguments[0]]["path"])
            case "GetName":
                return "s", node["actions"][arguments[0]]
            case "DoAction":
                print(f"act {node['name']}", flush=True)
                if node["do_action"] == "error":
                    raise RuntimeError(node["error"] or "injected action failure")
                return "b", node["do_action"] == "true"
        raise KeyError(member)

    def on_message(connection: Any, message: Any) -> int:
        node = nodes.get(message.get_path())
        if message.get_type() != dbus.lowlevel.MESSAGE_TYPE_METHOD_CALL or node is None:
            return dbus.lowlevel.HANDLER_RESULT_NOT_YET_HANDLED
        time.sleep(delay)
        member, arguments = message.get_member(), message.get_args_list()
        try:
            wanted = arguments[1] if member == "Get" else member
            if node["fault"] and FAULTS[node["fault"]] == wanted:
                raise RuntimeError(node["error"] or f"injected {node['fault']} read failure")
            signature, value = answer(node, member, arguments)
            reply = dbus.lowlevel.MethodReturnMessage(message)
            if signature:
                reply.append(value, signature=signature)
        except (KeyError, RuntimeError) as error:
            text = str(error)
            reply = dbus.lowlevel.ErrorMessage(message, "org.agentkwin.Fake.Failed", text)
        connection.send_message(reply)
        return dbus.lowlevel.HANDLER_RESULT_HANDLED

    bus.add_message_filter(on_message)
    registry = "org.a11y.atspi.Registry"
    bus.call_blocking(
        registry, ROOT_PATH, "org.a11y.atspi.Socket", "Embed", "(so)", (reference(ROOT_PATH),)
    )
    print("ready", flush=True)
    GLib.MainLoop().run()


if __name__ == "__main__":
    _serve(json.loads(sys.argv[1]))
