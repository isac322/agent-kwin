"""Helpers of the MCP, CLI and D-Bus call tests.

- ``WireEngine``: the driver, plus requests whose answers are read later together with
  every message the server sent before them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

from driver.core import AutomationEngine

ServerMessage = dict[str, Any]

# Programs that the README does not require: agent-kwin does their work itself.
HELPERS: Final = (
    "bash",
    "dbus-run-session",
    "dbus-send",
    "dbus-update-activation-environment",
    "python",
    "python3",
    "scrot",
    "spectacle",
    "wayland-info",
    "wl-copy",
    "wl-paste",
    "wtype",
    "xdotool",
    "xdpyinfo",
    "xwininfo",
)


def path_without(directory: Path, *names: str) -> str:
    """Fill ``directory`` with links to every program of /usr/bin except ``names``."""
    for entry in Path("/usr/bin").iterdir():
        if entry.name not in names:
            (directory / entry.name).symlink_to(entry)
    return str(directory)


class WireEngine(AutomationEngine):
    """``AutomationEngine`` whose requests can overlap."""

    def __init__(self, *flags: str) -> None:
        super().__init__()
        self._args = list(flags)

    def submit(self, method: str, params: dict[str, Any]) -> int:
        """Send a request and return its id. The first request must be an ordinary call."""
        self._id += 1
        self._send({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params})
        return self._id

    def submit_call(self, tool: str, arguments: dict[str, Any], *, token: str | None = None) -> int:
        params: dict[str, Any] = {"name": tool, "arguments": arguments}
        if token is not None:
            params["_meta"] = {"progressToken": token}
        return self.submit("tools/call", params)

    def cancel(self, request_id: int) -> None:
        self._send(
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": request_id},
            }
        )

    def messages_until(self, request_id: int) -> list[ServerMessage]:
        """Every message up to and including the answer to ``request_id``."""
        assert self._server is not None and self._server.stdout is not None
        messages: list[ServerMessage] = []
        while line := self._server.stdout.readline():
            messages.append(json.loads(line))
            if messages[-1].get("id") == request_id:
                return messages
        raise AssertionError(f"agent-kwin exited before it answered: {messages}")

    def answer(self, method: str, params: dict[str, Any] | None = None) -> ServerMessage:
        """The whole answer to one request, so an error can be asserted too."""
        return self.messages_until(self.submit(method, params or {}))[-1]

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The unmodified result of one tool call."""
        return self.messages_until(self.submit_call(tool, arguments))[-1]["result"]

    @property
    def server_pid(self) -> int:
        assert self._server is not None
        return self._server.pid
