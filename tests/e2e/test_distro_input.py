"""KWin delivers every kind of input event to an application, on this distribution.

The oracle is the interaction probe, a GTK application that logs each raw event it receives.
"""

from __future__ import annotations

import shlex
import signal
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, NamedTuple

import pointer_lock_probe
import pytest
from _asserts import wait_until
from input_support import (
    X_KEYCODE_OFFSET,
    desktop_with_layouts,
    replace_keyboard,
    replace_pointer,
    set_layout,
    write_layouts,
)
from kwin_oracle import Rect
from probe_session import (
    BUTTON_KINDS,
    KEY_KINDS,
    POLL_S,
    STATE_TIMEOUT_S,
    Probe,
    of_kind,
    probe_session,
    spawn_probe,
)
from session_harness import session_of, virtual_session

from driver.core import AutomationEngine, ElementPoint, Point, Waypoint

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from probe_session import Event
    from session_harness import LiveKWin

CAPS_LOCK = 58


def _wait_for(probe: Probe, since: int, kind: str, count: int = 1) -> list[Event]:
    return probe.wait_events(lambda events: len(of_kind(events, kind)) >= count, since=since)


def _keys(events: list[Event]) -> list[tuple[str, str]]:
    return [(e["kind"], e["key"]) for e in of_kind(events, *KEY_KINDS)]


def _buttons(events: list[Event]) -> list[tuple[str, str, int, int, list[str]]]:
    buttons = of_kind(events, *BUTTON_KINDS)
    return [(e["kind"], e["button"], e["x"], e["y"], e["mods"]) for e in buttons]


def _contacts(probe: Probe, since: int, fingers: int) -> list[list[Event]]:
    """The events of each finger of one gesture, once all fingers are up."""
    events = _wait_for(probe, since, "touch_end", fingers)
    assert {e["kind"] for e in events} == {"touch_begin", "touch_update", "touch_end"} or (
        [e["kind"] for e in events] == ["touch_begin", "touch_end"]
    ), events
    contacts = [[e for e in events if e["touch"] == slot] for slot in range(fingers)]
    assert sum(map(len, contacts)) == len(events), events
    return contacts


@pytest.fixture(scope="class")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Generator[Probe]:
    """A session, started where the user's own keyboard layout is Russian."""
    directory = tmp_path_factory.mktemp("input")
    write_layouts(directory / "config", "ru,us", "ctrl:swapcaps")
    with pytest.MonkeyPatch.context() as patched:
        patched.setenv("XDG_CONFIG_HOME", str(directory / "config"))
        patched.setenv("XKB_DEFAULT_LAYOUT", "ru,us")
        patched.setenv("XKB_DEFAULT_OPTIONS", "ctrl:swapcaps")
        with probe_session(directory) as probe:
            yield probe


class TestKeyboardAndPointer:
    @pytest.mark.qa("QA-INP-040")
    @pytest.mark.qa("QA-INP-051")
    @pytest.mark.qa("QA-INP-055")
    def test_keys(self, probe: Probe) -> None:
        engine = probe.engine
        text = "Hello, World! {42}"
        engine.keyboard_type(text)
        probe.wait_for_entry(text)

        mark = probe.mark()
        engine.keyboard_press("ctrl+shift+t")
        engine.keyboard_hold("press", "shift")
        engine.keyboard_press("a")
        engine.keyboard_hold("release", "shift")
        press, release = "key_press", "key_release"
        chord = [(press, "Control_L"), (press, "Shift_L"), (press, "T")]
        held = [(press, "Shift_L"), (press, "A"), (release, "A"), (release, "Shift_L")]
        assert _keys(_wait_for(probe, mark, release, 5)) == [
            *chord,
            *((release, key) for _, key in reversed(chord)),
            *held,
        ]
        probe.wait_for_entry(text + "A")

    @pytest.mark.qa("QA-INP-001")
    @pytest.mark.qa("QA-INP-002")
    @pytest.mark.qa("QA-INP-011")
    @pytest.mark.qa("QA-INP-027")
    def test_buttons(self, probe: Probe) -> None:
        engine = probe.engine
        target = probe.center("Click Target")
        at = probe.to_local(target.x, target.y)
        press, release = "button_press", "button_release"

        mark = probe.mark()
        engine.pointer_move(target)
        engine.pointer_click(target, count=2)
        engine.pointer_click(target, button="right", modifiers="ctrl+shift")
        events = _wait_for(probe, mark, release, 3)
        assert (events[0]["kind"], events[1]["kind"]) == ("motion", "motion"), events
        assert (events[1]["x"], events[1]["y"]) == at
        assert _buttons(events) == [
            (press, "left", *at, []),
            (release, "left", *at, []),
            (press, "left", *at, []),
            (release, "left", *at, []),
            (press, "right", *at, ["ctrl", "shift"]),
            (release, "right", *at, ["ctrl", "shift"]),
        ]
        assert len(of_kind(events, "gtk_double_press")) == 1, events

        mark = probe.mark()
        engine.pointer_hold("press", target)
        engine.pointer_hold("move", Point(x=target.x + 30, y=target.y))
        engine.pointer_hold("release", Point(x=target.x + 60, y=target.y))
        events = _wait_for(probe, mark, release)
        assert _buttons(events) == [
            (press, "left", *at, []),
            (release, "left", at[0] + 60, at[1], []),
        ]
        dragged = [e["x"] for e in of_kind(events, "motion") if e["held"] == ["left"]]
        assert dragged == [at[0] + 30, at[0] + 60], events

    @pytest.mark.qa("QA-INP-015")
    @pytest.mark.qa("QA-INP-026")
    def test_drag_from_element_to_element(self, probe: Probe) -> None:
        source, destination = probe.element("Click Target"), probe.element("Drag Target")
        start, end = probe.center("Click Target"), probe.center("Drag Target")
        waypoint = Point(x=start.x, y=start.y + 150)
        mark = probe.mark()
        probe.engine.pointer_drag(
            ElementPoint(ref=source.ref),
            ElementPoint(ref=destination.ref, dx=-50, dy=10),
            waypoints=[Waypoint(x=waypoint.x, y=waypoint.y)],
        )
        events = _wait_for(probe, mark, "button_release")
        assert _buttons(events) == [
            ("button_press", "left", *probe.to_local(start.x, start.y), []),
            ("button_release", "left", *probe.to_local(end.x - 50, end.y + 10), []),
        ]
        path = [(e["x"], e["y"]) for e in of_kind(events, "motion") if e["held"] == ["left"]]
        assert probe.to_local(waypoint.x, waypoint.y) in path, path

    @pytest.mark.qa("QA-INP-016")
    @pytest.mark.qa("QA-INP-017")
    @pytest.mark.qa("QA-INP-018")
    def test_scroll(self, probe: Probe) -> None:
        """GTK reports one smooth unit, 15 px, as 1.5."""
        target = probe.to_global(300, 200)
        mark = probe.mark()
        probe.engine.pointer_scroll(target, delta=-3, axis="horizontal", steps=3)
        events = _wait_for(probe, mark, "scroll", 4)
        assert [(e["direction"], e["dx"], e["dy"]) for e in of_kind(events, "scroll")[:3]] == [
            ("smooth", -1.5, 0.0)
        ] * 3
        assert events[-1]["is_stop"], events

        mark = probe.mark()
        probe.engine.pointer_scroll(target, delta=2, unit="detent", steps=2)
        events = probe.wait_events(
            lambda events: any(e["is_stop"] for e in of_kind(events, "scroll")), since=mark
        )
        clicks = [e["direction"] for e in events if e.get("direction") not in {None, "smooth"}]
        assert clicks == ["down", "down"], events
        assert sum(e["dy"] for e in of_kind(events, "scroll")) == pytest.approx(3.0), events

        # With a little more KWin's fixed-point number would turn around.
        for unit in ("smooth_step", "detent"):
            mark = probe.mark()
            probe.engine.pointer_scroll(target, delta=559_240, unit=unit)
            events = probe.wait_events(
                lambda events: any(e["is_stop"] for e in of_kind(events, "scroll")), since=mark
            )
            assert sum(e["dy"] for e in of_kind(events, "scroll")) == 838_860.0, events

    @pytest.mark.qa("QA-INP-006")
    def test_click_after_a_window_moved_under_the_pointer(self, probe: Probe) -> None:
        """KWin tells the window of its new pointer position only with the next motion (#66)."""
        engine, oracle = probe.engine, probe.oracle()
        target = probe.center("Click Target")
        engine.pointer_move(target)
        window = oracle.window(probe.window_id)
        assert window is not None and window.frame is not None, window
        frame = window.frame
        moved = Rect(frame.x - 60, frame.y + 20, frame.width, frame.height)
        assert oracle.set_frame(probe.window_id, moved)
        deadline = time.monotonic() + STATE_TIMEOUT_S
        origin = probe.origin
        while probe.refresh_origin() != (origin[0] - 60, origin[1] + 20):
            assert time.monotonic() < deadline, probe.origin
            time.sleep(POLL_S)
        assert oracle.cursor_pos() == (target.x, target.y)

        mark = probe.mark()
        engine.pointer_click(target)
        at = probe.to_local(target.x, target.y)
        assert _buttons(_wait_for(probe, mark, "button_release")) == [
            ("button_press", "left", *at, []),
            ("button_release", "left", *at, []),
        ]


class TestTouchAndReplacedDevices:
    @pytest.mark.qa("QA-INP-067")
    @pytest.mark.qa("QA-INP-068")
    @pytest.mark.qa("QA-INP-071")
    @pytest.mark.qa("QA-SCEN-005")
    def test_touch(self, probe: Probe) -> None:
        engine = probe.engine
        cursor = probe.oracle().cursor_pos()
        zoom, drag = probe.center("Zoom Target"), probe.center("Drag Target")
        x, y = probe.to_local(zoom.x, zoom.y)

        mark = probe.mark()
        engine.touch_tap(zoom)
        ((begin, end),) = _contacts(probe, mark, 1)
        assert (begin["x"], begin["y"], end["kind"]) == (x, y, "touch_end")

        mark = probe.mark()
        engine.touch_pinch(zoom, 200, 60)
        for contact, side in zip(_contacts(probe, mark, 2), (-1, 1), strict=True):
            path, last = [(e["x"], e["y"]) for e in contact], (x + side * 30, y)
            # The last movement, and where the finger leaves.
            assert (path[0], *path[-2:]) == ((x + side * 100, y), last, last), contact

        mark = probe.mark()
        engine.touch_swipe(
            Point(x=drag.x - 80, y=drag.y), Point(x=drag.x + 80, y=drag.y), fingers=2
        )
        x, y = probe.to_local(drag.x, drag.y)
        for contact, side in zip(_contacts(probe, mark, 2), (-1, 1), strict=True):
            path = [(e["x"], e["y"]) for e in contact if e["kind"] != "touch_end"]
            offset = side * 10
            assert (path[0], path[-1]) == ((x - 80, y + offset), (x + 80, y + offset)), contact

        assert probe.oracle().cursor_pos() == cursor, "touch moved the pointer"

    @pytest.mark.qa("QA-INP-069")
    def test_swipe_that_kwin_takes_as_a_global_gesture(self, probe: Probe) -> None:
        """From the third finger on, KWin cancels the contacts that the application has (#201)."""
        # The 16 contacts are 300 px high together, and all begin in the window.
        start, end = probe.to_global(400, 350), probe.to_global(560, 350)

        def finished(events: list[Event]) -> bool:
            begun, ended = (
                len(of_kind(events, *kinds))
                for kinds in (("touch_begin",), ("touch_end", "touch_cancel"))
            )
            return 0 < begun == ended

        for fingers in (3, 16):
            mark = probe.mark()
            probe.engine.touch_swipe(start, end, fingers=fingers)
            events = probe.wait_events(finished, since=mark)
            if fingers == 3:
                assert len(of_kind(events, "touch_begin")) < fingers, events
                assert of_kind(events, "touch_cancel"), events

            mark = probe.mark()
            probe.engine.touch_tap(start)
            _contacts(probe, mark, 1)

    @pytest.mark.qa("QA-INP-046")
    def test_input_after_kwin_replaced_its_devices(self, probe: Probe) -> None:
        """What was held goes up in the application, and nothing sticks to the input after it."""
        engine = probe.engine
        text = probe.entry_text()
        mark = probe.mark()
        engine.keyboard_hold("press", "shift")
        _wait_for(probe, mark, "key_press")
        replace_keyboard(probe)
        assert engine.keyboard_hold("release", "shift").held == {"buttons": [], "keys": []}
        engine.keyboard_type("after")
        events = _wait_for(probe, mark, "key_release", 6)
        assert _keys(events)[:2] == [("key_press", "Shift_L"), ("key_release", "Shift_L")]
        probe.wait_for_entry(text + "after")

        mark = probe.mark()
        engine.pointer_hold("press", probe.center("Drag Target"))
        _wait_for(probe, mark, "button_press")
        replace_pointer(session_of(engine), 1.25)
        engine.pointer_hold("release", probe.center("Drag Target"))
        events = _wait_for(probe, mark, "button_release")
        assert [(e["kind"], e["button"]) for e in of_kind(events, *BUTTON_KINDS)] == [
            ("button_press", "left"),
            ("button_release", "left"),
        ]

        probe.refresh_origin()
        target = probe.center("Click Target")
        at = probe.to_local(target.x, target.y)
        mark = probe.mark()
        engine.touch_tap(target)
        engine.pointer_click(target)
        events = _wait_for(probe, mark, "button_release")
        (tap,) = of_kind(events, "touch_begin")
        (press, _) = of_kind(events, *BUTTON_KINDS)
        assert (tap["x"], tap["y"]) == (press["x"], press["y"]) == at
        assert (press["mods"], press["held"]) == ([], [])

    @pytest.mark.qa("QA-INP-046")
    def test_drag_while_kwin_replaces_the_pointer(self, probe: Probe) -> None:
        session = session_of(probe.engine)
        start, end = probe.center("Click Target"), probe.center("Drag Target")
        mark = probe.mark()
        with ThreadPoolExecutor(max_workers=1) as pool:
            drag = pool.submit(probe.engine.pointer_drag, start, end, dwell_ms=2500)
            _wait_for(probe, mark, "button_press")
            replace_pointer(session, 1.5)
            assert not drag.done(), "KWin replaced the pointer only after the drag"
            drag.result(timeout=30)
        events = of_kind(_wait_for(probe, mark, "button_release"), *BUTTON_KINDS)
        assert [e["kind"] for e in events] == ["button_press", "button_release"], events


class Desktop(NamedTuple):
    live: LiveKWin
    config: Path
    probe: Probe

    def configure(self, layouts: str) -> None:
        """Change the user's keyboard settings while the desktop runs."""
        write_layouts(self.config, layouts)
        replace_keyboard(self.probe)

    def connect(self, engine: AutomationEngine) -> None:
        info = engine.session_connect(
            dbus_address=self.live.dbus_address, wayland_display=self.live.wayland_display
        )
        assert info.input_backend == "eis", info


@pytest.fixture(scope="class")
def desktop(tmp_path_factory: pytest.TempPathFactory) -> Generator[Desktop]:
    """A desktop with an application that no session of the program started."""
    directory = tmp_path_factory.mktemp("desktop")
    config, log = directory / "config", directory / "events.jsonl"
    engine = AutomationEngine()
    with desktop_with_layouts(config, "us,de", "ctrl:swapcaps") as live:
        bus, display = live.dbus_address, live.wayland_display
        try:
            engine.session_connect(dbus_address=bus, wayland_display=display)
            with spawn_probe(dbus_address=bus, wayland_display=display, log_path=log) as app:
                probe = Probe.attach(engine, pid=app.pid, log_path=log, dbus_address=bus)
                yield Desktop(live, config, probe)
        finally:
            engine.session_stop()
            engine.close()


class TestLiveDesktop:
    @pytest.mark.qa("QA-INP-073")
    @pytest.mark.qa("QA-INP-074")
    def test_two_layouts_and_a_moved_modifier(self, desktop: Desktop) -> None:
        """The keys follow the layout the user switched to, with Ctrl on the Caps Lock key."""
        probe, engine = desktop.probe, desktop.probe.engine
        engine.keyboard_type("zy/?")
        probe.wait_for_entry("zy/?")
        set_layout(desktop.live, 1)
        engine.keyboard_type("zy/?@Z")
        probe.wait_for_entry("zy/?zy/?@Z")

        mark = probe.mark()
        engine.keyboard_press("ctrl+a")
        events = of_kind(_wait_for(probe, mark, "key_release", 2), "key_press")
        ctrl, _ = events
        assert [e["key"] for e in events] == ["Control_L", "a"]
        assert ctrl["keycode"] == CAPS_LOCK + X_KEYCODE_OFFSET
        engine.keyboard_type("all")
        probe.wait_for_entry("all")

    @pytest.mark.qa("QA-INP-075")
    def test_shortcuts_on_a_layout_without_latin_letters(self, desktop: Desktop) -> None:
        """The letter comes from another layout. Without one, Shift+Insert pastes (#165)."""
        probe, engine = desktop.probe, desktop.probe.engine
        desktop.configure("us,ru")
        set_layout(desktop.live, 0)
        engine.keyboard_type("before")
        set_layout(desktop.live, 1)
        engine.keyboard_press("ctrl+a")
        assert engine.keyboard_type("é", method="unicode").route == "paste:ctrl+v"
        probe.wait_for_entry("é")

        desktop.configure("ru")
        mark = probe.mark()
        assert engine.keyboard_type("ü", method="unicode").route == "paste:shift+insert"
        events = of_kind(_wait_for(probe, mark, "key_release", 2), "key_press")
        assert [e["key"] for e in events] == ["Shift_L", "Insert"]
        probe.wait_for_entry("éü")

    @pytest.mark.qa("QA-INP-044")
    @pytest.mark.parametrize("end", ["eof", "sigterm"])
    def test_server_exit_releases_what_it_held(self, desktop: Desktop, end: str) -> None:
        probe = desktop.probe
        target = probe.center("Click Target")
        engine = AutomationEngine()
        try:
            desktop.connect(engine)
            mark = probe.mark()
            engine.keyboard_hold("press", "ctrl")
            engine.pointer_hold("press", target)
            _wait_for(probe, mark, "button_press")
            server = engine.process
            assert server.stdin is not None
            if end == "eof":
                server.stdin.close()
                assert server.wait(timeout=30) == 0
            else:
                server.terminate()
                assert server.wait(timeout=30) == 128 + signal.SIGTERM
        finally:
            engine.close()

        # The click after it shows what stayed.
        probe.engine.pointer_click(target)
        events = of_kind(_wait_for(probe, mark, "button_release", 2), *KEY_KINDS, *BUTTON_KINDS)
        assert [(e["kind"], e.get("key") or e["button"], e["mods"]) for e in events] == [
            ("key_press", "Control_L", []),
            ("button_press", "left", ["ctrl"]),
            ("key_release", "Control_L", ["ctrl"]),
            ("button_release", "left", []),
            ("button_press", "left", []),
            ("button_release", "left", []),
        ]


@pytest.mark.qa("QA-INP-076")
def test_a_locked_pointer_gets_relative_motion() -> None:
    """The application gets each delta as it was sent, also while a button is held."""
    with virtual_session(screen_width=800, screen_height=600) as engine:
        command = [sys.executable, pointer_lock_probe.__file__]
        app = engine.app_launch(shlex.join(command))

        def lines() -> list[str]:
            return engine.app_log(app.pid, last_n_lines=0).lines

        def wait_for(line: str) -> None:
            wait_until(lambda: line in lines(), f"no {line!r} from the probe")

        wait_for("mapped 800x600")
        # Onto the window, away from where the pointer started.
        engine.pointer_move(Point(x=200, y=150))
        wait_for("locked")

        # The lock keeps an absolute motion from the application.
        mark = len(lines())
        engine.pointer_move(Point(x=700, y=500))
        engine.pointer_move_relative(-20, 10)
        wait_for("relative dx=-20 dy=10 held=none")
        assert [line for line in lines()[mark:] if line.startswith("absolute")] == []

        point = Point(x=400, y=300)
        engine.pointer_hold("press", point)
        wait_for("button=272 down")
        moved = engine.pointer_move_relative(32.5, -16)
        assert (moved.dx, moved.dy, moved.at) == (32.5, -16, None)
        assert moved.held == {"buttons": ["left"], "keys": []}
        wait_for("relative dx=32.5 dy=-16 held=272")
        engine.pointer_hold("release", point)
        wait_for("button=272 up")
