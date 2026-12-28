"""The tool calls of one MCP server and one real session: order, progress, errors, resources.

Calls overlap here, so the tests read the server's messages themselves. The interaction
probe's event log shows what really reached an application.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from mcp_support import ServerMessage, WireEngine
from probe_session import (
    BUTTON_KINDS,
    PROBE_APP,
    Probe,
    kinds,
    of_kind,
    start_probe_session,
)

from driver.core import NO_CLIPBOARD_TEXT, NO_SESSION_TEXT, SESSION_RUNNING_TEXT
from driver.server import published_tools

if TYPE_CHECKING:
    from collections.abc import Iterator

INVALID_PARAMS = -32602
PROGRESS = "notifications/progress"
TOKEN = "progress-token"
NEVER = {"query": "No Such Element Anywhere"}
UNKNOWN_WINDOW_ID = "{00000000-0000-0000-0000-000000000000}"
KWIN_HEARTBEAT = re.compile(r"^Waiting for KWin \(\d+s\)$")

Event = tuple[float, float | None, str | None]


def _progress(messages: list[ServerMessage]) -> list[Event]:
    events: list[Event] = []
    for message in messages:
        if message.get("method") == PROGRESS:
            params = message["params"]
            assert params["progressToken"] == TOKEN, message
            events.append((params["progress"], params.get("total"), params.get("message")))
    return events


def _pipes(pid: int | str) -> set[str]:
    """The ``pipe:[N]`` inodes open in ``pid``."""
    targets = set()
    try:
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                targets.add(os.readlink(fd))
            except OSError:
                continue
    except OSError:
        return set()
    return {target for target in targets if target.startswith("pipe:")}


@pytest.fixture(scope="class")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Probe]:
    engine = WireEngine()
    try:
        yield start_probe_session(engine, tmp_path_factory.mktemp("probe"))
    finally:
        engine.session_stop()
        engine.close()


@pytest.fixture(scope="class")
def wire(probe: Probe) -> WireEngine:
    assert isinstance(probe.engine, WireEngine)
    return probe.engine


class TestOneSession:
    """Tests that leave the session as they found it."""

    @pytest.mark.qa("QA-MCP-024")
    def test_overlapping_calls_run_one_after_another(self, probe: Probe, wire: WireEngine) -> None:
        center = probe.center("Keyboard Target")
        click = {"target": {"x": center.x, "y": center.y}, "hold_ms": 300}
        mark = probe.mark()
        calls = [
            wire.submit_call("pointer_click", click),
            wire.submit_call("pointer_click", click),
            wire.submit_call("keyboard_type", {"text": "aaaa"}),
            wire.submit_call("keyboard_type", {"text": "bbbb"}),
        ]
        messages = wire.messages_until(calls[-1])
        assert [message["id"] for message in messages] == calls
        assert not any(message["result"]["isError"] for message in messages), messages

        events = probe.wait_events(
            lambda events: len(of_kind(events, "key_release")) == 8, since=mark
        )
        assert kinds(of_kind(events, *BUTTON_KINDS)) == ["button_press", "button_release"] * 2
        assert probe.entry_text() == "aaaabbbb"

    @pytest.mark.qa("QA-MCP-027")
    def test_a_cancelled_call_releases_the_server(self, wire: WireEngine) -> None:
        started = time.monotonic()
        wait = wire.submit_call(
            "element_query", {"locator": NEVER, "wait": {"timeout_ms": 60_000}}, token=TOKEN
        )
        time.sleep(0.4)
        wire.cancel(wait)
        info = wire.messages_until(wire.submit_call("session_info", {}))
        assert time.monotonic() - started < 10
        assert info[-1]["result"]["structuredContent"]["session"] is not None, info
        # A cancelled call sends nothing more, whether an error answered it or nothing did.
        later = wire.messages_until(wire.submit("ping", {}))
        assert len(later) == 1, later
        assert all("error" in message for message in info if message.get("id") == wait), info

    @pytest.mark.qa("QA-ELEM-020")
    @pytest.mark.qa("QA-INP-005")
    @pytest.mark.qa("QA-INP-025")
    @pytest.mark.qa("QA-INP-070")
    @pytest.mark.qa("QA-MCP-006")
    @pytest.mark.qa("QA-MCP-007")
    def test_progress_reaches_only_a_client_that_asked(
        self, probe: Probe, wire: WireEngine
    ) -> None:
        start, corner, end = (
            {"x": point.x, "y": point.y}
            for point in (probe.to_global(20, 20), probe.to_global(60, 20), probe.to_global(60, 60))
        )
        wait = ("element_query", {"locator": NEVER, "wait": {"timeout_ms": 700}})
        drag = ("pointer_drag", {"from": start, "to": end, "waypoints": [corner]})
        ten_steps = [(float(step), 10.0) for step in range(1, 11)]

        def reported(
            tool: str, arguments: dict[str, Any], token: str | None = TOKEN
        ) -> list[Event]:
            messages = wire.messages_until(wire.submit_call(tool, arguments, token=token))
            assert not messages[-1]["result"]["isError"], messages[-1]
            return _progress(messages)

        assert reported(*wait, token=None) == []
        assert reported(*drag, token=None) == []
        assert reported("element_query", {}) == []

        assert reported(*drag) == [(1, 2, "Drag segment 1/2"), (2, 2, "Drag segment 2/2")]
        swipe = {"from": start, "to": end, "duration_ms": 100}
        assert reported("touch_swipe", swipe) == [(*step, "Swiping") for step in ten_steps]
        assert reported("touch_swipe", {**swipe, "fingers": 3}) == [
            (*step, "3-finger swipe") for step in ten_steps
        ]
        pinch = {"center": end, "start_distance": 40, "end_distance": 20, "duration_ms": 100}
        assert reported("touch_pinch", pinch) == [(*step, "Pinching") for step in ten_steps]

        # (events, their message, the total, the time between two of them)
        for events, message, total, interval in (
            (reported(*wait), f"Waiting for query='{NEVER['query']}'", 700, 250),
            (
                reported("pointer_click", {"target": start, "hold_ms": 1100}),
                "Holding left button",
                1.1,
                0.5,
            ),
            (reported("touch_tap", {"target": start, "hold_ms": 600}), "Holding touch", 0.6, 0.5),
        ):
            assert {(event[1], event[2]) for event in events} == {(total, message)}, events
            values = [event[0] for event in events]
            assert len(values) >= 2 and values[-1] <= total, events
            for earlier, later in itertools.pairwise([0.0, *values[:-1]]):
                assert interval * 0.9 <= later - earlier <= interval * 3, events

        # Nothing follows an answer.
        assert len(wire.messages_until(wire.submit("ping", {}))) == 1

    @pytest.mark.qa("QA-MCP-013")
    @pytest.mark.qa("QA-MCP-015")
    @pytest.mark.qa("QA-MCP-016")
    def test_every_error_class_is_a_tool_error_and_the_server_survives(
        self, probe: Probe, wire: WireEngine
    ) -> None:
        point = {"x": 10, "y": 10}
        failures: list[tuple[str, dict[str, Any], str]] = [
            ("session_start", {}, SESSION_RUNNING_TEXT),
            ("clipboard_read", {}, NO_CLIPBOARD_TEXT),
            (
                "element_act",
                {"element": {"ref": "e999.1"}, "action": "Press"},
                "Stale ref e999.1 (AT-SPI worker restarted); re-run element_query.",
            ),
            (
                "keyboard_type",
                {"text": "é"},
                "keyboard_type cannot type 'é'.\nRetry with method=\"unicode\".",
            ),
            ("keyboard_press", {"keys": "nosuchkey"}, "Unknown key: nosuchkey"),
            (
                "pointer_click",
                {"target": point, "modifers": "ctrl"},
                "Unknown argument 'modifers' for pointer_click.\nDid you mean 'modifiers'?",
            ),
            (
                "app_launch",
                {"command": "/nonexistent-app"},
                "Failed to launch '/nonexistent-app': [Errno 2] No such file or directory: "
                "'/nonexistent-app'\nThe session is still running; call session_stop to roll back.",
            ),
            (
                "pointer_move",
                {"target": point},
                "pointer_move refused: left is held by pointer_hold.\n"
                "To continue: use pointer_hold(phase='move', button, target) to move a held "
                "button.",
            ),
            (
                "pointer_click",
                {"target": point},
                "pointer_click refused: left is held by pointer_hold; release it first.\n"
                "Release with pointer_hold(phase='release', button='left', target={x, y}), "
                "then retry.",
            ),
        ]
        events = len(probe.settle())
        hold = {"target": point, "button": "left"}
        wire.call("pointer_hold", {**hold, "phase": "press"})
        try:
            for tool, arguments, text in failures:
                result = wire.call(tool, arguments)
                assert result["isError"] is True, (tool, result)
                assert "structuredContent" not in result, (tool, result)
                assert result["content"] == [
                    {"type": "text", "text": f"Error executing tool {tool}: {text}"}
                ]
        finally:
            released = wire.call("pointer_hold", {**hold, "phase": "release"})
        assert released["structuredContent"]["held"] == {"buttons": [], "keys": []}, released
        # The refused calls sent no input, and the session goes on.
        assert len(probe.settle()) == events
        info = wire.session_info()
        assert info.session is not None, info
        assert len(wire.answer("tools/list")["result"]["tools"]) == 29

    @pytest.mark.qa("QA-MCP-014")
    @pytest.mark.qa("QA-SURF-007")
    def test_absence_and_values_below_zero_are_no_errors(
        self, probe: Probe, wire: WireEngine
    ) -> None:
        def structured(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
            result = wire.call(tool, arguments)
            assert result["isError"] is False, (tool, result)
            return result["structuredContent"]

        assert structured("element_query", {"locator": {"app": "no-such-app"}})["elements"] == []
        assert structured("window_list", {"filter": {"app_id": "no-such-app"}})["windows"] == []
        waited = structured("element_query", {"locator": NEVER, "wait": {"timeout_ms": 0}})
        assert waited["wait"]["satisfied"] is False, waited
        missing = structured("window_close", {"window": {"id": UNKNOWN_WINDOW_ID}})
        assert (missing["requested"], missing["refusal"]) == (False, "no_window"), missing

        start, end = probe.to_global(20, 20), probe.to_global(40, 20)
        target = {"x": start.x, "y": start.y}
        clicked = structured(
            "pointer_click", {"target": target, "hold_ms": -5, "capture": {"delays_ms": []}}
        )
        assert clicked["frames"] == [], clicked
        structured("pointer_drag", {"from": target, "to": {"x": end.x, "y": end.y}, "dwell_ms": -1})
        structured("element_query", {"locator": {"app": PROBE_APP}, "max_depth": -1})

    @pytest.mark.qa("QA-MCP-010")
    @pytest.mark.qa("QA-MCP-011")
    def test_app_logs_are_resources_with_completed_pids(self, wire: WireEngine) -> None:
        launched = [wire.app_launch("sh -c 'echo first; echo second'") for _ in range(2)]
        for app in launched:
            deadline = time.monotonic() + 10
            while wire.app_log(app.pid).lines != ["first", "second"]:
                assert time.monotonic() < deadline, wire.app_log(app.pid)
                time.sleep(0.05)
            read = wire.answer("resources/read", {"uri": app.log_uri})["result"]
            [content] = read["contents"]
            assert content["mimeType"] == "text/plain", content
            assert content["text"] == "first\nsecond", content

        def completed(prefix: str) -> list[str]:
            ref = {"type": "ref/resource", "uri": "kwin://apps/{pid}/log"}
            argument = {"name": "pid", "value": prefix}
            answer = wire.answer("completion/complete", {"ref": ref, "argument": argument})
            return answer["result"]["completion"]["values"]

        pids = [str(app.pid) for app in wire.session_info().apps]
        assert len(pids) >= 2, pids
        assert completed("") == pids
        assert completed(pids[-1]) == [pids[-1]]
        prefix = pids[-1][0]
        assert completed(prefix) == [pid for pid in pids if pid.startswith(prefix)]

        for uri in (
            "kwin://screenshots/..%2F..%2Fetc%2Fpasswd",
            "kwin://screenshots/../x.png",
            "kwin://screenshots/missing.png",
            "kwin://apps/abc/log",
            "kwin://apps/999999/log",
            "kwin://nope",
        ):
            refused = wire.answer("resources/read", {"uri": uri})
            assert refused["error"]["code"] == INVALID_PARAMS, (uri, refused)
            assert "root:" not in refused["error"]["message"], (uri, refused)

    @pytest.mark.qa("QA-ESC-011")
    def test_the_wayland_filter_is_a_case_sensitive_substring(self, wire: WireEngine) -> None:
        every_line = wire.wayland_list().lines
        seat = wire.wayland_list(filter="wl_seat")
        assert seat.lines == [line for line in every_line if "wl_seat" in line]
        assert {item.interface for item in seat.globals} == {"wl_seat"}, seat
        for literal in ("WL_SEAT", ".*"):
            nothing = wire.wayland_list(filter=literal)
            assert (nothing.lines, nothing.globals) == ([], []), literal
            assert nothing.render() == f"No protocols matching '{literal}' found."

    def test_no_process_of_the_session_holds_the_protocol_pipes(
        self, wire: WireEngine, tmp_path: Path
    ) -> None:
        """A program that reads the server's stdin would swallow requests."""
        stolen = tmp_path / "stolen"
        reader = wire.app_launch(f"sh -c {shlex.quote(f'cat > {shlex.quote(str(stolen))}')}")
        own, server = str(os.getpid()), str(wire.server_pid)
        transport = _pipes(server) & _pipes(own)
        assert transport
        holding = {
            process.name: (process / "comm").read_text()
            for process in Path("/proc").iterdir()
            if process.name.isdigit()
            and process.name not in {own, server}
            and _pipes(process.name) & transport
        }
        assert holding == {}
        assert wire.app_log(reader.pid).lines == []
        assert stolen.read_bytes() == b""


@pytest.mark.qa("QA-MCP-020")
@pytest.mark.qa("QA-MCP-025")
@pytest.mark.qa("QA-SES-005")
@pytest.mark.qa("QA-SES-006")
@pytest.mark.qa("QA-SURF-021")
def test_a_slow_start_and_a_stop_between_queued_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One session's life on a server for live desktops, whose KWin starts late."""
    late_kwin = tmp_path / "kwin_wayland"
    late_kwin.write_text(f'#!/bin/sh\nsleep 1.2\nexec {shutil.which("kwin_wayland")} "$@"\n')
    late_kwin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    flags = ("--default-live-session",)
    listing = published_tools(flags)
    engine = WireEngine(*flags)
    try:
        assert engine.session_info().session is None
        start = engine.submit_call(
            "session_start", {"screen_width": 1280, "screen_height": 800}, token=TOKEN
        )
        messages = engine.messages_until(start)
        assert messages[-1]["result"]["structuredContent"]["kind"] == "virtual", messages[-1]
        events = _progress(messages)
        heartbeats = [event for event in events if KWIN_HEARTBEAT.match(event[2] or "")]
        assert [event for event in events if event not in heartbeats] == [
            (1, 4, "Starting KWin"),
            (2, 4, "KWin ready"),
            (3, 4, "Wayland socket ready"),
            (4, 4, "Input backend ready"),
        ]
        assert len(heartbeats) >= 2, events
        assert [event[0] for event in events] == sorted({event[0] for event in events}), events

        calls = [
            engine.submit_call("element_query", {"locator": NEVER, "wait": {"timeout_ms": 500}}),
            engine.submit_call("session_stop", {}),
            engine.submit_call("keyboard_press", {"keys": "a"}),
            engine.submit("tools/list", {}),
        ]
        # The listing needs no turn on the tool thread, so its answer may come first.
        answers: dict[int, ServerMessage] = {}
        while set(answers) != set(calls):
            pending = next(call for call in calls if call not in answers)
            for message in engine.messages_until(pending):
                messages.append(message)
                answers[message["id"]] = message
        waited, stopped, refused, listed = (answers[call]["result"] for call in calls)
        assert waited["structuredContent"]["wait"]["satisfied"] is False, waited
        assert stopped["structuredContent"]["stopped"] is True, stopped
        assert refused["isError"] is True, refused
        [content] = refused["content"]
        assert content["text"] == f"Error executing tool keyboard_press: {NO_SESSION_TEXT}"
        assert json.dumps(listed["tools"]) == json.dumps(listing)
        assert {message.get("method") for message in messages} == {None, PROGRESS}
    finally:
        engine.session_stop()
        engine.close()
