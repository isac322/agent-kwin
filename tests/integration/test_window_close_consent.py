"""``window_close`` asks the user of a live desktop, over real stdio and with a real KWin.

Every answer, client capability and way around the question is a unit test in
``crates/agent-kwin/src/mcp.rs``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
import pytest
from mcp_harness import ERAS, MAX_LINE_BYTES, ScriptedUser, raw_mcp_client, running_client
from session_harness import live_kwin
from windows_support import assert_nothing_closed, main_window, running_zoo

if TYPE_CHECKING:
    from collections.abc import Iterator

    from session_harness import LiveKWin
    from window_zoo import ZooProcess

# The exit drains running calls for 2 s, reports for 1 s and gives an app 3 s after SIGTERM and
# 2 s after SIGKILL.
EXIT_BOUND_SECONDS = 2.0 + 1.0 + 3.0 + 2.0

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _connection(live: LiveKWin) -> dict[str, str]:
    return {"dbus_address": live.dbus_address, "wayland_display": live.wayland_display}


def _is_gone(pid: int) -> bool:
    """No such process, or only a zombie."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        return True
    return stat.rpartition(")")[2].split()[0] in {"Z", "X"}


@pytest.fixture(scope="class")
def live() -> Iterator[LiveKWin]:
    with live_kwin() as live:
        yield live


@pytest.fixture
def zoo(live: LiveKWin) -> Iterator[ZooProcess]:
    with running_zoo(live.dbus_address, live.wayland_display) as zoo:
        yield zoo


class TestLiveDesktop:
    @pytest.mark.qa("QA-WIN-035")
    @pytest.mark.qa("QA-WIN-037")
    @pytest.mark.parametrize("era", ERAS)
    async def test_the_answer_of_the_user_decides(
        self, live: LiveKWin, zoo: ZooProcess, era: str
    ) -> None:
        oracle, user = live.oracle(), ScriptedUser()
        window = {"window": {"id": main_window(oracle, zoo).id}}
        async with running_client(era, elicitation_callback=user) as client:
            await client.call_structured("session_connect", _connection(live))
            user.answer = "decline"
            result, _ = await client.call_structured("window_close", window)
            assert (result["requested"], result["consent"]) == (False, "declined"), result
            await anyio.to_thread.run_sync(assert_nothing_closed, oracle, zoo)

            user.answer = "confirm"
            result, _ = await client.call_structured("window_close", window)
            assert (result["requested"], result["consent"]) == (True, "accepted"), result
            await anyio.to_thread.run_sync(zoo.expect, "closed: Zoo")
            assert len(user.requests) == 2

    @pytest.mark.qa("QA-WIN-044")
    async def test_a_client_that_leaves_with_a_question_open(
        self, live: LiveKWin, zoo: ZooProcess
    ) -> None:
        """The server exits soon, stops the apps it launched and closes nothing."""
        oracle = live.oracle()
        async with raw_mcp_client({"elicitation": {"form": {}}}) as raw:
            await raw.call_text("session_connect", _connection(live))
            launched = await raw.call_tool("app_launch", {"command": "sleep 600"})
            pid = launched["structuredContent"]["pid"]
            close = {"window": {"id": main_window(oracle, zoo).id}}
            await raw._send(
                {
                    "jsonrpc": "2.0",
                    "id": 1000,
                    "method": "tools/call",
                    "params": {"name": "window_close", "arguments": close},
                }
            )
            question = json.loads(await raw._stdout.receive_until(b"\n", MAX_LINE_BYTES))
            assert question["method"] == "elicitation/create", question
            assert not _is_gone(pid)

            left = time.monotonic()
            await raw._stdin.aclose()
            with (
                anyio.fail_after(EXIT_BOUND_SECONDS),
                pytest.raises((anyio.EndOfStream, anyio.IncompleteRead)),
            ):
                while True:
                    await raw._stdout.receive_until(b"\n", MAX_LINE_BYTES)
            while not _is_gone(pid):
                assert time.monotonic() - left <= EXIT_BOUND_SECONDS
                await anyio.sleep(0.05)
        assert live.process.poll() is None
        await anyio.to_thread.run_sync(assert_nothing_closed, oracle, zoo)


@pytest.mark.qa("QA-WIN-043")
async def test_a_virtual_session_never_asks_even_if_live_closes_are_refused() -> None:
    user = ScriptedUser("confirm")
    async with running_client(
        ERAS[0], "--live-consent=refuse", elicitation_callback=user
    ) as client:
        size = {"screen_width": 1280, "screen_height": 800}
        info, _ = await client.call_structured("session_start", size)
        with running_zoo(info["dbus_address"], info["wayland_socket"]) as zoo:
            result, _ = await client.call_structured("window_close", {"window": {"active": True}})
            assert (result["requested"], result["consent"]) == (True, "not_required"), result
            await anyio.to_thread.run_sync(zoo.expect, "closed: Zoo")
        assert user.requests == []
        await client.call_structured("session_stop")
