"""``window_close`` asks the user of a live desktop, over real stdio and with a real KWin.

Every answer, client capability and way around the question is a unit test in
``crates/agent-kwin/src/mcp.rs``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, ClassVar

import anyio
import pytest
from _asserts import wait_until
from mcp_harness import ERAS, ScriptedUser, call_structured, running_client
from session_harness import live_kwin
from session_support import is_gone
from windows_support import assert_nothing_closed, main_window, running_zoo

from driver.core import AutomationEngine

if TYPE_CHECKING:
    from collections.abc import Iterator

    from session_harness import LiveKWin
    from window_zoo import ZooProcess

# The exit drains running calls for 2 s, reports for 1 s and gives an app 3 s after SIGTERM and
# 2 s after SIGKILL.
EXIT_BOUND_SECONDS = 2.0 + 1.0 + 3.0 + 2.0


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _connection(live: LiveKWin) -> dict[str, str]:
    return {"dbus_address": live.dbus_address, "wayland_display": live.wayland_display}


class _AskedEngine(AutomationEngine):
    capabilities: ClassVar = {"elicitation": {"form": {}}}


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
    @pytest.mark.anyio
    async def test_the_answer_of_the_user_decides(
        self, live: LiveKWin, zoo: ZooProcess, era: str
    ) -> None:
        oracle, user = live.oracle(), ScriptedUser()
        window = {"window": {"id": main_window(oracle, zoo).id}}
        async with running_client(era, elicitation_callback=user) as client:
            await call_structured(client, "session_connect", _connection(live))
            user.answer = "decline"
            result, _ = await call_structured(client, "window_close", window)
            assert (result["requested"], result["consent"]) == (False, "declined"), result
            await anyio.to_thread.run_sync(assert_nothing_closed, oracle, zoo)

            user.answer = "confirm"
            result, _ = await call_structured(client, "window_close", window)
            assert (result["requested"], result["consent"]) == (True, "accepted"), result
            await anyio.to_thread.run_sync(zoo.expect, "closed: Zoo")
            assert len(user.requests) == 2

    @pytest.mark.qa("QA-WIN-044")
    def test_a_client_that_leaves_with_a_question_open(
        self, live: LiveKWin, zoo: ZooProcess
    ) -> None:
        """The server exits soon, stops the apps it launched and closes nothing."""
        oracle = live.oracle()
        client = _AskedEngine()
        client.session_connect(dbus_address=live.dbus_address, wayland_display=live.wayland_display)
        pid = client.app_launch("sleep 600").pid
        client.submit_call("window_close", {"window": {"id": main_window(oracle, zoo).id}})
        server = client.process
        assert server.stdin is not None and server.stdout is not None
        question = json.loads(server.stdout.readline())
        assert question["method"] == "elicitation/create", question
        assert not is_gone(pid)

        server.stdin.close()
        wait_until(
            lambda: is_gone(server.pid) and is_gone(pid), "still running", EXIT_BOUND_SECONDS
        )
        assert live.process.poll() is None
        assert_nothing_closed(oracle, zoo)
        client.close()


@pytest.mark.anyio
@pytest.mark.qa("QA-WIN-043")
async def test_a_virtual_session_never_asks_even_if_live_closes_are_refused() -> None:
    user = ScriptedUser("confirm")
    async with running_client(
        ERAS[0], "--live-consent=refuse", elicitation_callback=user
    ) as client:
        size = {"screen_width": 1280, "screen_height": 800}
        info, _ = await call_structured(client, "session_start", size)
        with running_zoo(info["dbus_address"], info["wayland_socket"]) as zoo:
            result, _ = await call_structured(client, "window_close", {"window": {"active": True}})
            assert (result["requested"], result["consent"]) == (True, "not_required"), result
            await anyio.to_thread.run_sync(zoo.expect, "closed: Zoo")
        assert user.requests == []
        await call_structured(client, "session_stop")
