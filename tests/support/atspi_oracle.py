"""Independent AT-SPI oracle: the accessibility tree as the test process reads it.

``element_query`` must never be checked against itself. This module walks the
session's accessibility bus with ``gi.repository.Atspi`` in a child process of
its own (libatspi binds its bus connections once per process), sharing no code
with the program under test. Depth 0 is the application node, as in the
1.0 ``element_query`` tree.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

_WALKER = r"""
import json
import sys

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib

request = json.loads(sys.argv[1])
app_filter = request["app"].lower()
max_depth = request["max_depth"]
role = request["role"]
out = []


def extents(accessible):
    try:
        r = Atspi.Component.get_extents(accessible, Atspi.CoordType.WINDOW)
    except GLib.Error:
        return None
    if r.width <= 0 and r.height <= 0:
        return None
    return [r.x, r.y, r.width, r.height]


def node(accessible, app_name, depth):
    entry = {
        "app": app_name, "depth": depth, "role": None, "name": None, "states": [],
        "window": None, "text": None, "value": None, "value_max": None, "actions": [],
        "child_count": 0, "error": None,
    }
    try:
        entry["role"] = accessible.get_role_name()
        entry["name"] = accessible.get_name()
        entry["states"] = sorted(s.value_nick for s in accessible.get_state_set().get_states())
        entry["child_count"] = accessible.get_child_count()
    except GLib.Error as exc:
        entry["error"] = str(exc)
        return entry
    # PyGObject resolves iface.get_text()/get_action_name() on an Accessible to the
    # deprecated Accessible methods of the same name, so call each interface's
    # function explicitly, and only for interfaces the object implements.
    try:
        interfaces = set(accessible.get_interfaces())
    except GLib.Error as exc:
        entry["error"] = str(exc)
        return entry
    if depth > 0 and "Component" in interfaces:
        entry["window"] = extents(accessible)
    try:
        if "Text" in interfaces:
            count = Atspi.Text.get_character_count(accessible)
            entry["text"] = Atspi.Text.get_text(accessible, 0, count)
        if "Value" in interfaces:
            entry["value"] = Atspi.Value.get_current_value(accessible)
            entry["value_max"] = Atspi.Value.get_maximum_value(accessible)
        if "Action" in interfaces:
            entry["actions"] = [
                Atspi.Action.get_action_name(accessible, i)
                for i in range(Atspi.Action.get_n_actions(accessible))
            ]
    except GLib.Error as exc:
        entry["error"] = str(exc)
    return entry


def walk(accessible, app_name, depth):
    if role:
        # Most of a walk is reading details, so read only those that were asked for.
        try:
            found, child_count = accessible.get_role_name() == role, accessible.get_child_count()
        except GLib.Error:
            return
        entry = {"error": None, "child_count": child_count}
        if found:
            out.append(node(accessible, app_name, depth))
    else:
        entry = node(accessible, app_name, depth)
        out.append(entry)
    if entry["error"] is not None or depth >= max_depth:
        return
    for index in range(entry["child_count"]):
        try:
            child = accessible.get_child_at_index(index)
        except GLib.Error as exc:
            if role:
                continue
            out.append({**entry, "depth": depth + 1, "error": str(exc)})
            continue
        if child is not None:
            walk(child, app_name, depth + 1)


desktop = Atspi.get_desktop(0)
for index in range(desktop.get_child_count()):
    app = desktop.get_child_at_index(index)
    if app is None:
        continue
    try:
        name = app.get_name() or ""
    except GLib.Error:
        continue
    if app_filter and app_filter not in name.lower():
        continue
    walk(app, name, 0)

sys.stdout.write(json.dumps(out))
"""


class AtspiOracleError(RuntimeError):
    """The AT-SPI walk could not run."""


@dataclass(frozen=True)
class AtspiNode:
    """One accessible object.

    ``window`` is its raw extents in window coordinates, ``None`` if they are empty or
    unreadable; ``kwin_oracle`` has the position of the window. ``error`` is set when the object
    could not be read; its children are then not walked.
    """

    app: str
    depth: int
    role: str | None
    name: str | None
    states: frozenset[str] = frozenset()
    window: tuple[int, int, int, int] | None = None
    text: str | None = None
    value: float | None = None
    value_max: float | None = None
    actions: tuple[str, ...] = ()
    child_count: int = 0
    error: str | None = None


def _node(raw: dict[str, Any]) -> AtspiNode:
    raw["states"] = frozenset(raw["states"])
    raw["actions"] = tuple(raw["actions"])
    raw["window"] = raw["window"] and tuple(raw["window"])
    return AtspiNode(**raw)


class AtspiOracle:
    """Walks the AT-SPI tree of the session whose D-Bus session bus is ``dbus_address``."""

    def __init__(self, dbus_address: str) -> None:
        self._dbus_address = dbus_address

    def walk(self, app: str = "", max_depth: int = 64, role: str | None = None) -> list[AtspiNode]:
        """Pre-order walk of every application whose name contains ``app`` (case-insensitive).

        With ``role``, only the readable nodes of that role, which is much faster.
        """
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": self._dbus_address}
        # The a11y bus must be the one this session bus announces, not one
        # inherited from the test runner's own environment.
        env.pop("AT_SPI_BUS_ADDRESS", None)
        request = json.dumps({"app": app, "max_depth": max_depth, "role": role})
        try:
            result = subprocess.run(
                [sys.executable, "-c", _WALKER, request],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            msg = f"AT-SPI oracle walk exceeded {exc.timeout:.0f} s"
            raise AtspiOracleError(msg) from exc
        if result.returncode != 0:
            msg = f"AT-SPI oracle walk failed ({result.returncode}): {result.stderr.strip()}"
            raise AtspiOracleError(msg)
        return [_node(entry) for entry in json.loads(result.stdout)]

    def find(
        self, *, app: str, name: str | None = None, role: str | None = None
    ) -> list[AtspiNode]:
        """The nodes with exactly this ``name`` and ``role``."""
        return [node for node in self.walk(app, role=role) if name is None or node.name == name]

    def wait_for(
        self,
        predicate: Callable[[list[AtspiNode]], bool],
        *,
        app: str = "",
        max_depth: int = 64,
        timeout_s: float = 15.0,
    ) -> list[AtspiNode]:
        """Poll until satisfied, ending with an observation begun at/after the deadline.

        ``timeout_s`` sets the polling horizon, not a hard wall-clock bound:
        each walk retains its own subprocess timeout.
        """
        deadline = time.monotonic() + timeout_s
        while True:
            walk_started = time.monotonic()
            nodes = self.walk(app, max_depth)
            if predicate(nodes):
                return nodes
            # A walk can return a stale snapshot after consuming the remaining
            # time. Only a walk begun at/after the deadline can establish timeout.
            if walk_started >= deadline:
                names = [(n.role, n.name) for n in nodes[:40]]
                msg = f"AT-SPI tree never satisfied the predicate (first nodes: {names})"
                raise AssertionError(msg)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(0.2, remaining))
