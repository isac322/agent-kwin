"""The server as an MCP client of the SDK sees it, over stdio."""

from __future__ import annotations

import base64
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import anyio
from jsonschema import validators
from mcp import ClientSession, StdioServerParameters
from mcp.client import Client
from mcp.client.stdio import stdio_client
from mcp.types import ElicitResult, ImageContent, TextContent
from tool_surface import TOOL_NAMES

from driver import models

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from typing import TextIO

    from mcp.client import ClientRequestContext
    from mcp.client.session import ElicitationFnT
    from mcp.types import CallToolResult, ElicitRequestParams, ErrorData, ReadResourceResult
    from pydantic import BaseModel

# The handshake era: initialize, then server-to-client requests on the stream.
LEGACY_PROTOCOL_VERSION = "2025-11-25"
# No initialize handshake, and server-to-client requests such as elicitation travel as
# input-required results.
MODERN_PROTOCOL_VERSION = "2026-07-28"
ERAS = (LEGACY_PROTOCOL_VERSION, MODERN_PROTOCOL_VERSION)

MODELS: dict[str, type[BaseModel]] = {
    "session_start": models.SessionInfo,
    "session_connect": models.SessionInfo,
    "session_stop": models.SessionStopResult,
    "session_info": models.SessionInfoResult,
    "app_launch": models.AppLaunchResult,
    "app_log": models.AppLogResult,
    "screen_capture": models.ScreenCaptureResult,
    "element_query": models.ElementList,
    "element_act": models.ElementActResult,
    "window_list": models.WindowList,
    "desktop_list": models.DesktopList,
    "window_focus": models.WindowFocusResult,
    "window_place": models.WindowPlaceResult,
    "window_close": models.WindowCloseResult,
    "pointer_click": models.PointerClickResult,
    "pointer_move": models.PointerMoveResult,
    "pointer_scroll": models.PointerScrollResult,
    "pointer_drag": models.PointerDragResult,
    "pointer_hold": models.PointerHoldResult,
    "keyboard_press": models.KeyboardPressResult,
    "keyboard_type": models.KeyboardTypeResult,
    "keyboard_hold": models.KeyboardHoldResult,
    "touch_tap": models.TouchTapResult,
    "touch_swipe": models.TouchSwipeResult,
    "touch_pinch": models.TouchPinchResult,
    "clipboard_read": models.ClipboardText,
    "clipboard_write": models.ClipboardWriteResult,
    "dbus_call": models.DbusReply,
    "wayland_list": models.WaylandGlobals,
}
assert tuple(MODELS) == TOOL_NAMES, set(MODELS) ^ set(TOOL_NAMES)

Answer = Literal["confirm", "unconfirmed", "decline", "cancel"]
ELICIT_ANSWERS: dict[Answer, ElicitResult] = {
    "confirm": ElicitResult(action="accept", content={"confirm": True}),
    "unconfirmed": ElicitResult(action="accept", content={"confirm": False}),
    "decline": ElicitResult(action="decline"),
    "cancel": ElicitResult(action="cancel"),
}


class ScriptedUser:
    """Elicitation callback that records every request and gives one scripted answer.

    With no answer scripted it declines, so an unexpected prompt can never close
    a window; the recorded request count still exposes it.
    """

    def __init__(self, answer: Answer | None = None) -> None:
        self.requests: list[ElicitRequestParams] = []
        self.answer: Answer | None = answer

    async def __call__(
        self, context: ClientRequestContext, params: ElicitRequestParams
    ) -> ElicitResult | ErrorData:
        self.requests.append(params)
        answer, self.answer = self.answer, None
        return ELICIT_ANSWERS[answer or "decline"]


class ProgressLog:
    """Progress callback that records every ``notifications/progress`` of one call."""

    def __init__(self) -> None:
        self.events: list[tuple[float, float | None, str | None]] = []

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        self.events.append((progress, total, message))

    async def settle(self) -> None:
        """Let callbacks the client spawned for already-received notifications run.

        The client dispatches each progress notification to its own task, so the
        last callbacks can still be pending when ``call_tool`` returns.
        """
        await anyio.sleep(0.2)


def text_of(result: CallToolResult) -> str:
    """Every ``TextContent`` of a result, joined with newlines."""
    return "\n".join(content.text for content in result.content if isinstance(content, TextContent))


def images(result: CallToolResult) -> list[bytes]:
    """The decoded bytes of every ``ImageContent`` of a result, in order."""
    return [
        base64.b64decode(content.data, validate=True)
        for content in result.content
        if isinstance(content, ImageContent)
    ]


def render_structured(name: str, structured: dict[str, Any]) -> str:
    """The text the server must send with ``structured``."""
    return cast("Any", MODELS[name].model_validate(structured)).render()


class McpTestClient:
    """A client of either protocol era, which checks every structured result."""

    def __init__(self, client: ClientSession | Client) -> None:
        self._client = client
        self._schemas: dict[str, dict[str, Any] | None] = {}

    async def call_result(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: ProgressLog | None = None,
    ) -> CallToolResult:
        """Call a tool and return the unmodified MCP result.

        With ``progress_callback`` the client sends a progressToken.
        """
        return await self._client.call_tool(name, arguments, progress_callback=progress_callback)

    async def read_resource(self, uri: str) -> ReadResourceResult:
        return await self._client.read_resource(uri)

    async def call_structured(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        progress_callback: ProgressLog | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Call a tool that must succeed; return its structured content and its text.

        The content must match the tool's published ``outputSchema``, and the text, the first
        and only one, must be the rendering of the content.
        """
        result = await self.call_result(name, arguments, progress_callback=progress_callback)
        text = text_of(result)
        assert not result.is_error, f"MCP tool {name!r} failed: {text or result.content}"
        texts = [content for content in result.content if isinstance(content, TextContent)]
        assert len(texts) == 1 and result.content[0] is texts[0], result.content

        structured = result.structured_content
        assert structured is not None, f"{name} returned no structuredContent: {text}"
        if not self._schemas:
            listing = await self._client.list_tools()
            assert listing.next_cursor is None, listing.next_cursor
            for tool in listing.tools:
                for schema in (tool.input_schema, tool.output_schema):
                    validators.validator_for(schema).check_schema(schema)
            self._schemas = {tool.name: tool.output_schema for tool in listing.tools}
        schema = self._schemas[name]
        assert schema is not None, f"{name} publishes no outputSchema"
        validator = validators.validator_for(schema)(schema)
        errors = sorted(validator.iter_errors(structured), key=str)
        assert not errors, f"{name} structuredContent violates outputSchema: {errors[0]}"
        rendered = render_structured(name, structured)
        assert text == rendered, f"{name} text differs from render():\n{text}\n---\n{rendered}"
        return structured, text


@asynccontextmanager
async def running_client(
    era: str,
    *extra_args: str,
    env: Mapping[str, str] | None = None,
    elicitation_callback: ElicitationFnT | None = None,
) -> AsyncGenerator[McpTestClient]:
    """Start the server with ``env`` added to its environment, and connect in ``era``.

    The client declares the elicitation capability only when ``elicitation_callback`` is set.
    An error raised inside the block gets the server's stderr as a note.
    """
    parameters = StdioServerParameters(
        command="kwin-mcp", args=list(extra_args), env={**os.environ, **(env or {})}
    )
    with tempfile.TemporaryDirectory(prefix="mcp-client-") as directory:
        stderr_path = Path(directory) / "stderr"
        try:
            with stderr_path.open("w") as file:
                stdio = stdio_client(parameters, errlog=cast("TextIO", file))
                if era == LEGACY_PROTOCOL_VERSION:
                    async with (
                        stdio as (read_stream, write_stream),
                        ClientSession(
                            read_stream, write_stream, elicitation_callback=elicitation_callback
                        ) as session,
                    ):
                        negotiated = (await session.initialize()).protocol_version
                        assert negotiated == era, negotiated
                        yield McpTestClient(session)
                else:
                    # The mode is forced, so a server that fell back to the handshake would
                    # fail to connect.
                    async with Client(
                        stdio, mode=era, elicitation_callback=elicitation_callback
                    ) as client:
                        assert client.protocol_version == era, client.protocol_version
                        yield McpTestClient(client)
        except BaseException as error:
            error.add_note(f"server stderr:\n{stderr_path.read_text(errors='replace')[-8000:]}")
            raise
