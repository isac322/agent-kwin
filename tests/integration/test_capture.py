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
from mcp.types import ImageContent, TextContent
from mcp_harness import ScriptedUser, images, render_structured, running_mcp_server, text_of
from media_support import entry_text, wait_for_entry
from PIL import Image, ImageChops
from probe_session import Probe, launch_probe, of_kind, start_probe_session
from visual_harness import nested_visual_kwin, screenshot_provider_unavailable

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

    # The last one of the class, because window_close closes the probe.
    @pytest.mark.qa("QA-CAP-015")
    @pytest.mark.qa("QA-CAP-018")
    @pytest.mark.qa("QA-MCP-005")
    @pytest.mark.anyio
    @pytest.mark.parametrize("anyio_backend", ["asyncio"])
    async def test_every_action_returns_its_frames_as_images(
        self, visual: NestedVisualKWin, probe: Probe
    ) -> None:
        click, entry = probe.center("Click Target"), probe.center("Keyboard Target")
        window = {"id": probe.window_id}
        at, away = click.model_dump(), entry.model_dump()
        button = {"app": "interaction_probe.py", "query": "Click Target", "role": "button"}
        actions: dict[str, dict[str, Any]] = {
            "pointer_click": {"target": at},
            "pointer_move": {"target": away},
            "pointer_scroll": {"target": at, "delta": 1},
            "pointer_drag": {"from": at, "to": away},
            "pointer_hold": {"phase": "press", "target": at},
            "keyboard_press": {"keys": "shift"},
            "keyboard_type": {"text": "a"},
            "keyboard_hold": {"phase": "press", "keys": "shift"},
            "touch_tap": {"target": at},
            "touch_swipe": {"from": at, "to": away},
            "touch_pinch": {"center": at, "start_distance": 40, "end_distance": 80},
            "element_act": {"element": {"strict": button}, "action": "click"},
            "window_focus": {"window": window},
            "window_place": {"window": window, "frame": {"x": 20, "y": 20}},
            "window_close": {"window": window},
        }
        published = {
            tool["name"]
            for tool in published_tools()
            if "capture" in tool["inputSchema"].get("properties", {})
        }
        assert published == set(actions)

        user = ScriptedUser("confirm")
        async with running_mcp_server(
            "--screenshot-images", env=visual.capture_env, elicitation_callback=user
        ) as client:
            await client.call_structured(
                "session_connect",
                {"dbus_address": visual.dbus_address, "wayland_display": visual.wayland_display},
            )
            calls = [("screen_capture", {})]
            calls += [
                (name, {**args, "capture": {"delays_ms": [0, 1]}}) for name, args in actions.items()
            ]
            for name, arguments in calls:
                result = await client.call_result(name, arguments)
                assert not result.is_error, (name, text_of(result))
                structured = result.structured_content
                assert structured is not None
                frames = [structured] if name == "screen_capture" else structured["frames"]
                assert len(frames) == (1 if name == "screen_capture" else 2), (name, structured)
                assert [type(part) for part in result.content] == [
                    TextContent,
                    *[ImageContent] * len(frames),
                ]
                assert text_of(result) == render_structured(name, structured)
                files = [Path(frame["path"]).read_bytes() for frame in frames]
                assert images(result) == files, name
                if name in {"pointer_hold", "keyboard_hold"}:
                    await client.call_structured(
                        name, {**arguments, "phase": "release", "capture": None}
                    )
            assert len(user.requests) == 1

            failed = await client.call_result(
                "window_focus", {"window": {"id": "none"}, "capture": {"delays_ms": [0]}}
            )
            assert failed.is_error and images(failed) == []
            await client.call_structured("session_stop")


def _resources(process: int) -> tuple[int, int]:
    root = Path(f"/proc/{process}")
    return len(os.listdir(root / "task")), len(os.listdir(root / "fd"))


@pytest.mark.qa("QA-CAP-005")
@pytest.mark.qa("QA-CAP-014")
def test_a_failed_capture_names_each_attempt_and_keeps_the_action(
    engine: AutomationEngine, tmp_path: Path
) -> None:
    probe = start_probe_session(engine, tmp_path)
    session = engine.session_info().session
    assert session is not None and engine._server is not None
    with screenshot_provider_unavailable(probe.dbus_address):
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
            wait_for_entry(probe, "a" * attempt)
            if attempt == 1:
                threads, files = _resources(engine._server.pid)
        after = _resources(engine._server.pid)
    # The press was sent once each time, although its frames failed.
    assert entry_text(probe) == "aa"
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
