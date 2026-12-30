"""Every tool once through the MCP SDK: structured content, text, progress and consent.

The SDK checks each answer against the published ``outputSchema``. The virtual tour speaks the
handshake protocol on a machine without helper programs, the live tour the 2026-07-28 protocol.
"""

from __future__ import annotations

import base64
import itertools
import json
import shutil
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import pytest
from atspi_oracle import AtspiOracle
from kwin_oracle import KWinOracle
from mcp.types import BlobResourceContents, TextResourceContents
from mcp_harness import (
    LEGACY_PROTOCOL_VERSION,
    MODERN_PROTOCOL_VERSION,
    ProgressLog,
    ScriptedUser,
    call_structured,
    running_client,
)
from visual_harness import nested_visual_kwin
from window_zoo import (
    APP_ID,
    INJECTION_TEXT,
    MAIN_CAPTION,
    UNICODE_BUTTON,
    UNICODE_CAPTION,
    UNICODE_LABEL,
    ZooProcess,
)

if TYPE_CHECKING:
    from mcp_harness import McpClient

pytestmark = pytest.mark.anyio

SCREEN = {"screen_width": 1280, "screen_height": 800}
APP_WAIT = {"timeout_ms": 15_000}
# Tools that only the live tour calls; KWin < 6.8 cannot capture a virtual session.
LIVE_TOOLS = {"session_connect", "screen_capture"}

# Programs that the README does not require: agent-kwin does their work itself.
HELPERS = (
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


@pytest.fixture
def anyio_backend() -> str:
    """The MCP stdio client is exercised on asyncio."""
    return "asyncio"


class Tour:
    """Successful tool calls; every identifier of a result must be in its text."""

    def __init__(self, client: McpClient) -> None:
        self._client = client
        self.tools: set[str] = set()
        self.tokens: set[str] = set()

    async def __call__(
        self, tool: str, arguments: dict[str, Any] | None = None, *, log: ProgressLog | None = None
    ) -> dict[str, Any]:
        structured, text = await call_structured(self._client, tool, arguments, log)
        tokens = _tokens(structured)
        assert [token for token in tokens if token[1] not in text] == [], text
        self.tools.add(tool)
        self.tokens |= {key for key, _ in tokens}
        return structured


def _tokens(value: object, key: str = "") -> list[tuple[str, str]]:
    """(key, text) of every id, ref, path, URI, coordinate and size in ``value``."""
    if isinstance(value, dict):
        return [token for name, item in value.items() for token in _tokens(item, name)]
    if isinstance(value, list):
        return [token for item in value for token in _tokens(item, key)]
    # An app_id is a name; the refusals of window_close show only the window's id.
    if isinstance(value, str) and value and key != "app_id":
        if key in {"id", "ref", "path", "uri"} or key.endswith(("_id", "_path", "_uri")):
            return [(key, value)]
    elif key in {"x", "y", "width", "height"} and isinstance(value, int):
        return [(key, str(value))]
    elif key == "size_kb" and isinstance(value, int | float):
        return [(key, f"{value:.1f}")]
    return []


async def _until_gone(tour: Tour, window_id: str) -> None:
    with anyio.fail_after(10):
        while (await tour("window_list", {"filter": {"id": window_id}}))["windows"]:
            await anyio.sleep(0.05)


@pytest.mark.qa("QA-MCP-001")
@pytest.mark.qa("QA-MCP-002")
async def test_every_tool_of_a_virtual_session_without_helper_programs(tmp_path: Path) -> None:
    path = path_without(tmp_path, *HELPERS)
    assert [name for name in HELPERS if shutil.which(name, path=path)] == []
    server = shutil.which("kwin-mcp")
    assert server is not None
    (tmp_path / "kwin-mcp").symlink_to(server)

    async with running_client(LEGACY_PROTOCOL_VERSION, env={"PATH": path}) as client:
        tour = Tour(client)
        assert (await tour("session_info"))["session"] is None
        assert (await tour("session_stop"))["stopped"] is False
        started = await tour("session_start", {**SCREEN, "enable_clipboard": True})
        assert (started["kind"], started["input_backend"]) == ("virtual", "eis"), started
        assert (await tour("session_info"))["session"]["screen"] == started["screen"]

        app = await tour("app_launch", {"command": "kcalc"})
        # The app lists its elements before KWin has its window.
        KWinOracle(started["dbus_address"]).wait_for_windows(
            lambda windows: any(w.pid == app["pid"] for w in windows)
        )
        locator = {"app": "kcalc", "query": "Seven"}
        found = await tour("element_query", {"locator": locator, "wait": APP_WAIT})
        assert found["wait"]["satisfied"] is True, found
        ref = next(e["ref"] for e in found["elements"] if e["name"] == "Seven")
        await tour("element_query", {"locator": {"app": "kcalc"}, "max_depth": 3})
        absent = {"locator": {"query": "No Such Element"}, "wait": {"timeout_ms": 0}}
        assert (await tour("element_query", absent))["wait"]["satisfied"] is False
        await tour("app_log", {"pid": app["pid"]})
        await tour("element_act", {"element": {"ref": ref}, "action": "Press"})
        [window] = (await tour("window_list"))["windows"]
        selector = {"id": window["id"]}
        await tour("desktop_list")
        await tour("window_focus", {"window": selector})
        await tour("window_place", {"window": selector, "frame": {"x": 40, "y": 40}})

        start, end = {"x": 900, "y": 700}, {"x": 950, "y": 720}
        await tour("pointer_move", {"target": start})
        await tour("pointer_move_relative", {"dx": 2.5, "dy": -3})
        await tour("pointer_click", {"target": {"ref": ref}})
        await tour("pointer_scroll", {"target": start, "delta": 1})
        waypoint = {"x": 920, "y": 710, "dwell_ms": 10}
        await tour("pointer_drag", {"from": start, "to": end, "waypoints": [waypoint]})
        pressed = await tour("pointer_hold", {"phase": "press", "target": start})
        assert pressed["held"]["buttons"] == ["left"], pressed
        await tour("pointer_hold", {"phase": "move", "target": end})
        await tour("pointer_hold", {"phase": "release", "target": end})
        await tour("keyboard_press", {"keys": "Escape"})
        await tour("keyboard_type", {"text": "12"})
        held = await tour("keyboard_hold", {"phase": "press", "keys": "shift"})
        assert held["held"]["keys"] == ["shift"], held
        up = await tour("keyboard_hold", {"phase": "release", "keys": "shift"})
        assert up["held"] == {"buttons": [], "keys": []}, up
        await tour("touch_tap", {"target": start})
        await tour("touch_swipe", {"from": start, "to": end, "duration_ms": 50})
        pinch = {"center": start, "start_distance": 60, "end_distance": 40, "duration_ms": 50}
        await tour("touch_pinch", pinch)

        await tour("clipboard_write", {"text": "héllo"})
        assert (await tour("clipboard_read"))["text"] == "héllo"
        typed = await tour("keyboard_type", {"text": "7", "method": "unicode"})
        assert typed["route"], typed
        bus = {
            "service": "org.freedesktop.DBus",
            "path": "/",
            "interface": "org.freedesktop.DBus",
            "method": "ListNames",
        }
        assert "org.kde.KWin" in (await tour("dbus_call", bus))["reply"]
        assert (await tour("wayland_list", {"filter": "wl_seat"}))["globals"]
        closed = await tour("window_close", {"window": selector})
        assert (closed["requested"], closed["consent"]) == (True, "not_required"), closed
        await _until_gone(tour, window["id"])
        assert (await tour("session_stop"))["stopped"] is True
        every = {tool.name for tool in (await client.list_tools()).tools}

    assert tour.tools == every - LIVE_TOOLS
    assert {"id", "ref", "x", "y", "width", "height"} <= tour.tokens


async def _check_hostile_names(tour: Tour, client: McpClient, dbus_address: str) -> None:
    """Unicode and instruction-like names are data: exact in both forms, escaped in the text."""
    names = (UNICODE_BUTTON, UNICODE_LABEL, INJECTION_TEXT)
    oracle = AtspiOracle(dbus_address).wait_for(
        lambda nodes: set(names) <= {node.name for node in nodes}, app=APP_ID
    )
    query = {"locator": {"app": APP_ID}}
    elements, text = await call_structured(client, "element_query", query)
    assert Counter((e["role"], e["name"]) for e in elements["elements"] if e["name"] in names) == (
        Counter((node.role, node.name) for node in oracle if node.name in names)
    )
    escaped = INJECTION_TEXT.replace('"', '\\"').replace("\x1b", "\\u001b")
    for name in (UNICODE_BUTTON, UNICODE_LABEL, escaped):
        assert f'"{name}"' in text, text

    listed, text = await call_structured(client, "window_list")
    captions = {window["caption"] for window in listed["windows"]}
    assert {UNICODE_CAPTION, INJECTION_TEXT} <= captions, captions
    # Only a character that would reorder the line is escaped.
    for caption in (UNICODE_CAPTION.replace("\u202e", "\\u202e"), escaped):
        assert text.count(f'"{caption}"') == 1, text
    assert "\u202e" not in text and "\\U0001f" not in text, text
    assert (await tour("window_list")) == listed


async def _check_resources(tour: Tour, client: McpClient) -> None:
    """The kwin:// resources return the data of their tools."""
    for uri, tool in (
        ("kwin://session", "session_info"),
        ("kwin://windows", "window_list"),
        ("kwin://desktops", "desktop_list"),
    ):
        [body] = (await client.read_resource(uri)).contents
        assert isinstance(body, TextResourceContents)
        assert body.mime_type == "application/json"
        assert json.loads(body.text) == await tour(tool)
    frame = await tour("screen_capture")
    assert frame["uri"] == f"kwin://screenshots/{Path(frame['path']).name}"
    [blob] = (await client.read_resource(frame["uri"])).contents
    assert isinstance(blob, BlobResourceContents)
    assert blob.mime_type == "image/png"
    assert base64.b64decode(blob.blob, validate=True) == Path(frame["path"]).read_bytes()


@pytest.mark.qa("QA-ELEM-043")
@pytest.mark.qa("QA-MCP-001")
@pytest.mark.qa("QA-MCP-002")
@pytest.mark.qa("QA-MCP-006")
@pytest.mark.qa("QA-MCP-008")
@pytest.mark.qa("QA-MCP-028")
@pytest.mark.qa("QA-SCEN-008")
@pytest.mark.qa("QA-SES-014")
async def test_a_live_session_with_captures_resources_and_consent() -> None:
    user = ScriptedUser()
    with (
        nested_visual_kwin() as visual,
        ZooProcess(
            wayland_display=visual.wayland_display,
            dbus_address=visual.dbus_address,
            open_commands=("unicode", "injection"),
        ) as zoo,
    ):
        zoo.expect(f"window: {INJECTION_TEXT}")
        async with running_client(
            MODERN_PROTOCOL_VERSION, env=visual.capture_env, elicitation_callback=user
        ) as client:
            tour = Tour(client)
            progress = ProgressLog()
            connected = await tour(
                "session_connect",
                {"dbus_address": visual.dbus_address, "wayland_display": visual.wayland_display},
                log=progress,
            )
            assert connected["kind"] == "live", connected
            await progress.settle()
            assert progress.events == [
                (1, 3, "KWin reachable on D-Bus"),
                (2, 3, "Wayland display reachable"),
                (3, 3, "Input backend ready"),
            ]

            await _check_hostile_names(tour, client, visual.dbus_address)
            await _check_resources(tour, client)

            # The gesture and the frames each count from 1; what the client gets increases.
            progress = ProgressLog()
            swipe = {
                "from": {"x": 200, "y": 600},
                "to": {"x": 300, "y": 600},
                "duration_ms": 100,
                "capture": {"delays_ms": [0, 50]},
            }
            swiped = await tour("touch_swipe", swipe, log=progress)
            assert [frame["delay_ms"] for frame in swiped["frames"]] == [0, 50], swiped
            await progress.settle()
            events = progress.events
            assert all(a[0] < b[0] for a, b in itertools.pairwise(events)), events
            assert [event[2] for event in events[-2:]] == [
                "Frame 1/2 at 0ms",
                "Frame 2/2 at 50ms",
            ]
            assert events[-1][0] == events[-1][1], events

            target = {"window": {"app_id": APP_ID, "caption": MAIN_CAPTION}}
            oracle = KWinOracle(visual.dbus_address)
            for answer, consent in (
                ("unconfirmed", "not_confirmed"),
                ("decline", "declined"),
                ("cancel", "cancelled"),
            ):
                user.answer = answer
                refused = await tour("window_close", target)
                assert (refused["requested"], refused["consent"]) == (False, consent), refused
                assert refused["refusal"] == "no_consent", refused
            assert oracle.window(refused["window_id"]) is not None
            user.answer = "confirm"
            closed = await tour("window_close", target)
            assert (closed["requested"], closed["consent"]) == (True, "accepted"), closed
            assert len(user.requests) == 4, user.requests
            zoo.expect(f"closed: {MAIN_CAPTION}")
            await _until_gone(tour, closed["window_id"])
            await tour("session_stop")

    assert tour.tools >= LIVE_TOOLS
    assert {"path", "uri", "size_kb"} <= tour.tokens
