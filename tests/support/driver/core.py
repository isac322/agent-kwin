"""``AutomationEngine`` as an MCP stdio client of the agent-kwin binary."""

from __future__ import annotations

import contextlib
import functools
import json
import os
import shutil
import subprocess
import threading
import weakref
from typing import TYPE_CHECKING, Any, ClassVar

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

BINARY = shutil.which("agent-kwin") or "agent-kwin"

SESSION_RUNNING_TEXT = "Session already running.\nCall session_stop first."
NO_SESSION_TEXT = (
    "No session running.\nCall session_start (virtual) or session_connect (live desktop)."
)
NO_INPUT_TEXT = (
    "No input backend (KWin EIS unavailable); install kwin-common or reconnect.\n"
    "Call session_stop, then session_start or session_connect again."
)
NO_CLIPBOARD_TEXT = (
    "Clipboard not enabled.\n"
    "Pass enable_clipboard=true to session_start, or use session_connect "
    "(clipboard is always enabled for live sessions)."
)


class EngineError(RuntimeError):
    """The text of a tool error, or of a protocol error."""


class Json(dict[str, Any]):
    """A JSON object whose fields are attributes too. A field that it lacks is an error."""

    #: What the tool said, next to this result.
    tool_text: str

    def __getattribute__(self, name: str) -> Any:
        # The fields come first, because ``keys`` is one of them.
        return self[name] if name in self else super().__getattribute__(name)


# Arguments of the tools. The server refuses a field that the schema does not have.
Point = ElementPoint = Waypoint = Rect = PartialRect = Json
Locator = RefAddr = StrictAddr = WindowSelector = Json
Capture = Retention = Wait = Json


class AutomationEngine:
    """Every tool is a method, whose positional arguments have the order of the input schema."""

    #: Every engine that may still have a server process.
    instances: ClassVar[weakref.WeakSet[AutomationEngine]] = weakref.WeakSet()

    #: What the client declares in its ``initialize`` request.
    capabilities: ClassVar[dict[str, Any]] = {}

    def __init__(self, *flags: str) -> None:
        self.instances.add(self)
        self._flags = flags
        self._server: subprocess.Popen[bytes] | None = None
        self._id = 0
        # Tests stop a session from a second thread; replies must reach their own caller.
        self._turn = threading.RLock()

    @property
    def process(self) -> subprocess.Popen[bytes]:
        # Started on first use, so a test's monkeypatched environment reaches the server.
        return self._server or self._start([BINARY, "mcp", *self._flags])

    def _start(
        self, command: Sequence[str], stderr: int | None = None, env: dict[str, str] | None = None
    ) -> subprocess.Popen[bytes]:
        pipe = subprocess.PIPE
        # By default, C libraries would add what they set themselves, such as readline's COLUMNS.
        env = env or dict(os.environ)
        server = subprocess.Popen(command, stdin=pipe, stdout=pipe, stderr=stderr, env=env)
        self._server = server
        hello = {
            "protocolVersion": "2025-11-25",
            "capabilities": self.capabilities,
            "clientInfo": {"name": "agent-kwin-tests", "version": "1"},
        }
        assert "result" in self.answer("initialize", hello)
        self.send({"method": "notifications/initialized"})
        return server

    # -- Messages ------------------------------------------------------------------

    def send(self, message: dict[str, Any]) -> None:
        stdin = self.process.stdin
        assert stdin is not None
        stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        stdin.flush()

    def submit(self, method: str, params: dict[str, Any]) -> int:
        """Send a request, which may overlap others, and return its id."""
        assert self.process  # Its handshake takes an id of its own.
        self._id += 1
        self.send({"id": self._id, "method": method, "params": params})
        return self._id

    def submit_call(
        self, tool: str, arguments: dict[str, Any] | None = None, *, token: str | None = None
    ) -> int:
        params: dict[str, Any] = {"name": tool, "arguments": arguments or {}}
        if token is not None:
            params["_meta"] = {"progressToken": token}
        return self.submit("tools/call", params)

    def messages_until(self, request_id: int) -> list[Json]:
        """Every message up to and including the answer to ``request_id``."""
        stdout = self.process.stdout
        assert stdout is not None
        messages: list[Json] = []
        while line := stdout.readline():
            messages.append(json.loads(line, object_hook=Json))
            if messages[-1].get("id") == request_id and "method" not in messages[-1]:
                return messages
        raise EngineError(f"agent-kwin exited with {self.process.wait()} after {messages}")

    def answer(self, method: str, params: dict[str, Any] | None = None) -> Json:
        """The whole answer to one request, so an error can be asserted too."""
        with self._turn:
            return self.messages_until(self.submit(method, params or {}))[-1]

    # -- Tools ---------------------------------------------------------------------

    def listing(self) -> list[Json]:
        return self.answer("tools/list").result.tools

    def call(self, tool: str, arguments: dict[str, Any]) -> Json:
        """Call ``tool``; return its structured result, or raise the text of its error."""
        answer = self.answer("tools/call", {"name": tool, "arguments": arguments})
        if "error" in answer:
            raise EngineError(answer.error.message)
        text = "\n".join(c.text for c in answer.result.content if c.type == "text")
        if answer.result.isError:
            raise EngineError(text)
        reply = answer.result.structuredContent
        reply.tool_text = text
        return reply

    def __getattr__(self, tool: str) -> Callable[..., Json]:
        """The tool as a method. ``from_`` is ``from``; an argument of ``None`` is left out."""
        if tool not in (names := _parameters()):
            raise AttributeError(f"no tool {tool!r}")

        def call(*args: object, **named: object) -> Json:
            named |= zip(names[tool][: len(args)], args, strict=True)
            return self.call(tool, {k.rstrip("_"): v for k, v in named.items() if v is not None})

        return call

    def close(self) -> None:
        if self._server is not None:
            with contextlib.suppress(OSError):
                assert self._server.stdin is not None and self._server.stdout is not None
                self._server.stdin.close()
                self._server.stdout.close()
            self._server.wait(timeout=60)
            self._server = None

    def __del__(self) -> None:
        self.close()


@functools.cache
def _parameters() -> dict[str, list[str]]:
    """The parameters of every tool, in the order of its input schema."""
    engine = AutomationEngine()
    return {tool.name: list(tool.inputSchema.get("properties", {})) for tool in engine.listing()}
