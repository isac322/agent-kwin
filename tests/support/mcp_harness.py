"""The server as an MCP client of the SDK sees it, over stdio."""

from __future__ import annotations

import base64
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client import Client
from mcp.client.stdio import stdio_client
from mcp.types import ElicitResult, ImageContent, TextContent

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Mapping
    from typing import TextIO

    from mcp.client import ClientRequestContext
    from mcp.client.session import ElicitationFnT
    from mcp.types import CallToolResult, ElicitRequestParams, ErrorData

# The handshake era: initialize, then server-to-client requests on the stream.
LEGACY_PROTOCOL_VERSION = "2025-11-25"
# No initialize handshake, and server-to-client requests such as elicitation travel as
# input-required results.
MODERN_PROTOCOL_VERSION = "2026-07-28"
ERAS = (LEGACY_PROTOCOL_VERSION, MODERN_PROTOCOL_VERSION)

McpClient = ClientSession | Client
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


def images(result: CallToolResult) -> list[bytes]:
    """The decoded bytes of every ``ImageContent`` of a result, in order."""
    return [
        base64.b64decode(content.data, validate=True)
        for content in result.content
        if isinstance(content, ImageContent)
    ]


async def call_structured(
    client: McpClient,
    name: str,
    arguments: dict[str, Any] | None = None,
    progress_callback: ProgressLog | None = None,
) -> tuple[dict[str, Any], str]:
    """Call a tool that must succeed; return its structured content and its only text.

    The SDK raises if the content does not match the tool's published ``outputSchema``.
    """
    result = await client.call_tool(name, arguments, progress_callback=progress_callback)
    assert not result.is_error, f"MCP tool {name!r} failed: {result.content}"
    assert result.structured_content is not None, result
    first, *others = result.content
    assert isinstance(first, TextContent), result.content
    assert not any(isinstance(content, TextContent) for content in others), result.content
    return result.structured_content, first.text


@asynccontextmanager
async def running_client(
    era: str,
    *extra_args: str,
    env: Mapping[str, str] | None = None,
    elicitation_callback: ElicitationFnT | None = None,
) -> AsyncGenerator[McpClient]:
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
                        yield session
                else:
                    # The mode is forced, so a server that fell back to the handshake would
                    # fail to connect.
                    async with Client(
                        stdio, mode=era, elicitation_callback=elicitation_callback
                    ) as client:
                        assert client.protocol_version == era, client.protocol_version
                        yield client
        except BaseException as error:
            error.add_note(f"server stderr:\n{stderr_path.read_text(errors='replace')[-8000:]}")
            raise
