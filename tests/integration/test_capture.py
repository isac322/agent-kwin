"""screen_capture and the ``capture`` option of the actions, against one real KWin.

The mapping, regions, sizes, the backend chain and bursts are tested in ``screenshot.rs`` and
``engine.rs`` with a scripted KWin.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _asserts import CoordinateSpace, coordinate_spaces, frame_png, screenshot_path
from kwin_oracle import KWinOracle
from kwin_oracle import Rect as OracleRect
from mcp.types import ImageContent, TextContent
from mcp_harness import ERAS, ScriptedUser, images, render_structured, running_client, text_of
from PIL import Image, ImageChops
from probe_session import Probe, launch_probe, of_kind, probe_session
from session_harness import session_of
from visual_harness import nested_visual_kwin, screenshot_provider_unavailable
from window_zoo import APP_ID, ZooProcess

from driver.core import AutomationEngine
from driver.models import Capture, ImageMapping, Point, Rect
from driver.server import published_tools

if TYPE_CHECKING:
    from collections.abc import Iterator

    from visual_harness import NestedVisualKWin

SCREEN = (1280, 800)
MAX_EDGE = 640
SCREENSHOT_NAME = re.compile(r"screenshot_\d{8}_\d{6}(_\d+)?\.png")
FRAME_NAME = re.compile(r"frame_\d{8}_\d{6}_000_200ms(_\d+)?\.png")


class TestCapture:
    @pytest.fixture(scope="class")
    def visual(self) -> Iterator[NestedVisualKWin]:
        with nested_visual_kwin() as visual:
            yield visual

    @pytest.fixture(scope="class")
    def probe(
        self, visual: NestedVisualKWin, tmp_path_factory: pytest.TempPathFactory
    ) -> Iterator[Probe]:
        engine = AutomationEngine(screenshot_max_edge=MAX_EDGE)
        with pytest.MonkeyPatch.context() as patch:
            for name, value in visual.capture_env.items():
                patch.setenv(name, value)
            engine.session_connect(
                dbus_address=visual.dbus_address, wayland_display=visual.wayland_display
            )
        yield launch_probe(engine, tmp_path_factory.mktemp("probe"))
        engine.session_stop()
        engine.close()

    @pytest.mark.qa("QA-CAP-001")
    @pytest.mark.qa("QA-CAP-003")
    def test_a_frame_describes_its_file(self, visual: NestedVisualKWin, probe: Probe) -> None:
        frame = probe.engine.screen_capture(max_edge=0)
        path = frame_png(frame)
        assert SCREENSHOT_NAME.fullmatch(path.name), path.name
        assert frame.uri == f"kwin://screenshots/{path.name}"
        assert frame.size_kb == round(path.stat().st_size / 1024, 1)
        assert (frame.width, frame.height) == SCREEN
        assert frame.mapping == ImageMapping(scale=1.0, origin=Point(x=0, y=0))
        assert (frame.coverage, frame.delay_ms) == ("full", None)
        text = frame.render()
        assert screenshot_path(text) == path
        assert coordinate_spaces(text) == [
            CoordinateSpace((0, 0), SCREEN, visual.capture_backend, "full")
        ]
        assert text.splitlines()[2] == f"Image: 1280x800 px; scale 1; resource {frame.uri}"

        # Only 100x100 of this region is on the screen.
        cut = probe.engine.screen_capture(region=Rect(x=1180, y=700, width=300, height=200))
        assert cut.path != frame.path
        assert cut.mapping == ImageMapping(scale=1.0, origin=Point(x=1180, y=700))
        with Image.open(path) as whole, Image.open(frame_png(cut)) as part:
            expected = whole.convert("RGB").crop((1180, 700, *SCREEN))
            assert ImageChops.difference(expected, part.convert("RGB")).getbbox() is None

    @pytest.mark.qa("QA-CAP-004")
    @pytest.mark.qa("QA-CAP-010")
    def test_frames_follow_the_end_of_the_action(self, probe: Probe) -> None:
        mark = probe.mark()
        clicked = probe.engine.pointer_click(
            probe.center("Click Target"), hold_ms=500, capture=Capture(delays_ms=[200])
        )
        [frame] = clicked.frames
        path = frame_png(frame)
        assert FRAME_NAME.fullmatch(path.name), path.name
        # The bound of --screenshot-max-edge.
        assert (frame.width, frame.height) == (MAX_EDGE, 400)
        events = of_kind(probe.settle(since=mark), "button_press", "button_release")
        assert [event["kind"] for event in events] == ["button_press", "button_release"]
        delay_ms = (path.stat().st_mtime_ns - events[1]["real_ns"]) / 1e6
        # Counted from the start of the call, the frame would be there before the release.
        assert delay_ms >= 0.9 * 200, delay_ms


# What differs between two equal calls: files, and the names of new windows and elements.
VOLATILE = frozenset({"path", "uri", "size_kb", "id", "window_id", "ref"})


def _comparable(value: object) -> object:
    if isinstance(value, dict):
        return {k: "" if k in VOLATILE else _comparable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_comparable(item) for item in value]
    return value


async def _capture_with_every_tool(
    visual: NestedVisualKWin, zoo: ZooProcess, era: str, *flags: str
) -> dict[str, object]:
    """Each tool's comparable result, whose text and images are checked here."""
    zoo.command("utility", "window: Zoo Utility")
    windows = {
        window.caption: window.id
        for window in KWinOracle(visual.dbus_address).wait_for_windows(
            lambda ws: {"Zoo", "Zoo Utility"} <= {w.caption for w in ws}
        )
    }
    main, utility = {"id": windows["Zoo"]}, {"id": windows["Zoo Utility"]}
    # Beside every window, where input changes nothing.
    at, to = {"x": 760, "y": 300}, {"x": 780, "y": 200}
    button = {"app": APP_ID, "query": "OK", "role": "button"}
    actions: dict[str, dict[str, Any]] = {
        "pointer_click": {"target": at},
        "pointer_move": {"target": to},
        "pointer_scroll": {"target": at, "delta": 1},
        "pointer_drag": {"from": at, "to": to},
        "pointer_hold": {"phase": "press", "target": at},
        "keyboard_press": {"keys": "shift"},
        "keyboard_type": {"text": "a"},
        "keyboard_hold": {"phase": "press", "keys": "shift"},
        "touch_tap": {"target": at},
        "touch_swipe": {"from": at, "to": to, "duration_ms": 50},
        "touch_pinch": {"center": at, "start_distance": 20, "end_distance": 40, "duration_ms": 50},
        "element_act": {"element": {"strict": button}, "action": "click"},
        "window_focus": {"window": main},
        "window_place": {"window": main, "frame": {"x": 0, "y": 0}},
        "window_close": {"window": utility},
    }
    published = {
        tool["name"]
        for tool in published_tools()
        if "capture" in tool["inputSchema"].get("properties", {})
    }
    assert published == set(actions)

    results: dict[str, object] = {}
    user = ScriptedUser("confirm")
    async with running_client(
        era, *flags, env=visual.capture_env, elicitation_callback=user
    ) as client:
        await client.call_structured(
            "session_connect",
            {"dbus_address": visual.dbus_address, "wayland_display": visual.wayland_display},
        )
        region = {"x": 0, "y": 0, "width": 64, "height": 64}
        calls = [("screen_capture", {"region": region})]
        for name, args in actions.items():
            delays_ms = [0, 1] if name == "pointer_click" else [0]
            calls.append((name, {**args, "capture": {"delays_ms": delays_ms, "region": region}}))
        for name, arguments in calls:
            result = await client.call_result(name, arguments)
            assert not result.is_error, (name, text_of(result))
            structured = result.structured_content
            assert structured is not None
            assert text_of(result) == render_structured(name, structured)
            frames = [structured] if name == "screen_capture" else structured["frames"]
            assert len(frames) == (2 if name == "pointer_click" else 1), (name, structured)
            files = [Path(frame["path"]).read_bytes() for frame in frames] if flags else []
            assert [type(part) for part in result.content] == [
                TextContent,
                *[ImageContent] * len(files),
            ], name
            assert images(result) == files, name
            results[name] = _comparable(structured)
            if name in {"pointer_hold", "keyboard_hold"}:
                await client.call_structured(name, {**actions[name], "phase": "release"})
        assert len(user.requests) == 1

        failed = await client.call_result(
            "window_focus", {"window": {"id": "none"}, "capture": {"delays_ms": [0]}}
        )
        assert failed.is_error and images(failed) == []
        await client.call_structured("session_stop")
    zoo.expect("closed: Zoo Utility")
    return results


class TestImagesFlag:
    @pytest.fixture(scope="class")
    def visual(self) -> Iterator[NestedVisualKWin]:
        """Small, because the time of a capture grows with the screen."""
        with nested_visual_kwin(screen_size=(800, 600)) as visual:
            yield visual

    @pytest.fixture(scope="class")
    def zoo(self, visual: NestedVisualKWin) -> Iterator[ZooProcess]:
        with ZooProcess(
            wayland_display=visual.wayland_display, dbus_address=visual.dbus_address
        ) as zoo:
            zoo.expect("window: Zoo")
            # Where window_place puts it, so that every run finds the same layout.
            oracle = KWinOracle(visual.dbus_address)
            [main] = oracle.wait_for_windows(lambda ws: any(w.caption == "Zoo" for w in ws))
            assert main.frame is not None
            corner = OracleRect(0, 0, main.frame.width, main.frame.height)
            assert oracle.set_frame(main.id, corner)
            oracle.wait_for_windows(lambda ws: ws[0].frame == corner)
            yield zoo

    @pytest.mark.qa("QA-CAP-015")
    @pytest.mark.qa("QA-CAP-018")
    @pytest.mark.qa("QA-MCP-005")
    @pytest.mark.anyio
    @pytest.mark.parametrize("anyio_backend", ["asyncio"])
    @pytest.mark.parametrize("era", ERAS)
    async def test_the_flag_only_adds_the_frames_of_every_capture(
        self, visual: NestedVisualKWin, zoo: ZooProcess, era: str
    ) -> None:
        plain = await _capture_with_every_tool(visual, zoo, era)
        flagged = await _capture_with_every_tool(visual, zoo, era, "--screenshot-images")
        assert flagged == plain


def _resources(process: int) -> tuple[int, int]:
    root = Path(f"/proc/{process}")
    return len(os.listdir(root / "task")), len(os.listdir(root / "fd"))


@pytest.mark.qa("QA-CAP-005")
@pytest.mark.qa("QA-CAP-014")
def test_a_failed_capture_names_each_attempt_and_keeps_the_action(
    engine: AutomationEngine, tmp_path: Path
) -> None:
    with (
        probe_session(tmp_path, engine) as probe,
        screenshot_provider_unavailable(probe.dbus_address),
    ):
        session = session_of(engine)
        assert engine._server is not None
        for attempt in (1, 2):
            with pytest.raises(RuntimeError) as failed:
                engine.screen_capture()
            assert re.match(
                r"Screenshot capture failed: ScreenShot2 \(.+\); Spectacle \(spectacle ",
                str(failed.value),
            ), failed.value

            pressed = engine.keyboard_press("a", capture=Capture(delays_ms=[0, 1]))
            assert pressed.frames == []
            [warning] = pressed.warnings
            assert warning.startswith(
                "frame capture failed after the action: Frame burst capture failed: ScreenShot2 ("
            )
            assert f"\nWarning: {warning}" in pressed.render()
            probe.wait_for_entry("a" * attempt)
            if attempt == 1:
                threads, files = _resources(engine._server.pid)
        after = _resources(engine._server.pid)
        # The press was sent once each time, although its frames failed.
        assert probe.entry_text() == "aa"
        assert after[0] <= threads and after[1] <= files, (threads, files, after)
        assert list(Path(session.artifacts_dir).rglob("*.png")) == []


@pytest.mark.slow
@pytest.mark.qa("QA-CAP-005")
def test_a_stuck_spectacle_is_killed_at_the_deadline_of_the_layout(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spectacle = tmp_path / "spectacle"
    spectacle.write_text(f"#!/bin/sh\necho $$ >> {tmp_path / 'pids'}\nexec sleep 3600\n")
    spectacle.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    info = engine.session_start(screen_width=SCREEN[0], screen_height=SCREEN[1])
    with screenshot_provider_unavailable(info.dbus_address):
        started = time.monotonic()
        with pytest.raises(RuntimeError) as failed:
            engine.screen_capture()
        elapsed = time.monotonic() - started
    found = re.search(r"Spectacle \(spectacle timed out after ([\d.]+)s", str(failed.value))
    assert found is not None, failed.value
    # A healthy capture under emulation took 11.3 s.
    assert 12 < float(found[1]) <= elapsed <= float(found[1]) + 10, elapsed
    [pid] = (tmp_path / "pids").read_text().split()
    assert not Path(f"/proc/{pid}").exists()
