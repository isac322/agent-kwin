"""The EIS client against a scripted KWin (``input_fakes.FakeKWin``), driven through the tools.

KWin replaces its EIS keyboard on every layout change and its absolute pointer on every output
change, and can close the connection at any time. Real KWin does this too fast and too orderly to
test the races, so here a libeis server on a private bus does it on command, and records which
device every event reached. ``tests/e2e/test_distro_input.py`` covers real KWin.
"""

from __future__ import annotations

import itertools
import os
import signal
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from input_fakes import CAP_TOUCH, CAPABILITIES, FakeKWin, fake_kwin, xkb_keymap
from input_support import typed_with

from driver.core import AutomationEngine, EngineError
from driver.models import HeldInput, Point

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path
    from subprocess import Popen

    from driver.models import SessionInfo

EIS_CLOSED = "KWin closed the EIS connection; input is unavailable"
EIS_DISCONNECTED_WARNING = (
    "EIS disconnected: held input is no longer tracked; KWin may keep it pressed"
)
# A missing replacement fails the first call within the client's bounded wait of 1 s; the bound
# leaves room for a slow machine without accepting a stall. Later calls must not wait again.
FIRST_FAILURE_SECONDS = 3.0
REPEAT_FAILURE_SECONDS = 0.2
UNAFFECTED_ROLE_SECONDS = 0.5
REPLACEMENT_GAP_SECONDS = 0.2

A = Point(x=100, y=200)
B = Point(x=400, y=200)
LEFT, KEY_T, CTRL, SHIFT, CAPS_LOCK = 0x110, 20, 29, 42, 58

type Tool = Callable[[AutomationEngine], object]
# Tools that between them use every kind of EIS request, with the role they need and the events
# one call sends.
TOOLS: dict[str, tuple[Tool, str, list[str]]] = {
    "pointer_move": (lambda e: e.pointer_move(A), "pointer", ["motion"] * 2),
    "pointer_click": (lambda e: e.pointer_click(A), "pointer", ["motion"] * 2 + ["button"] * 2),
    "pointer_scroll": (
        lambda e: e.pointer_scroll(A, 1),
        "pointer",
        ["motion", "motion", "scroll", "scroll_stop"],
    ),
    "pointer_scroll_detent": (
        lambda e: e.pointer_scroll(A, 1, unit="detent"),
        "pointer",
        ["motion", "motion", "scroll_discrete", "scroll_stop"],
    ),
    "keyboard_press": (lambda e: e.keyboard_press("a"), "keyboard", ["key"] * 2),
    "touch_tap": (lambda e: e.touch_tap(A), "pointer", ["touch_down", "touch_up"]),
}


def _connect(engine: AutomationEngine, kwin: FakeKWin) -> SessionInfo:
    return engine.session_connect(
        dbus_address=kwin.dbus_address, wayland_display=kwin.wayland_display
    )


@pytest.fixture
def scripted() -> Generator[FakeKWin]:
    with fake_kwin() as kwin:
        yield kwin


@pytest.fixture
def kwin(engine: AutomationEngine, scripted: FakeKWin) -> FakeKWin:
    """A scripted KWin the engine is connected to."""
    info = _connect(engine, scripted)
    assert info.input_backend == "eis", info.render()
    return scripted


def _reached(kwin: FakeKWin) -> list[tuple[str, str]]:
    return [(event.name, event.device) for event in kwin.events()]


def _starts(kwin: FakeKWin) -> list[str]:
    return [event.device for event in kwin.events("start")]


def _controls(kwin: FakeKWin) -> list[tuple[float, ...]]:
    """The presses and releases, as (evdev code, pressed)."""
    return [event.value for event in kwin.events("key", "button")]


def _fails(tool: Callable[[], object], match: str, within_s: float) -> None:
    started = time.monotonic()
    with pytest.raises(RuntimeError, match=match):
        tool()
    elapsed = time.monotonic() - started
    assert elapsed < within_s, elapsed


# -- handshake ---------------------------------------------------------------


def test_handshake_starts_only_the_devices_it_uses(
    engine: AutomationEngine, kwin: FakeKWin
) -> None:
    """Devices are started before use; the relative pointer is left alone. Stop is clean."""
    assert sorted(_starts(kwin)) == ["keyboard", "pointer"]
    for name, (call, role, expected) in TOOLS.items():
        kwin.forget()
        call(engine)
        assert _reached(kwin) == [(event, role) for event in expected], name
    stopped = engine.session_stop()
    assert stopped.stopped and stopped.warnings == [], stopped.render()
    kwin.wait_for(lambda: kwin.dbus_disconnects == kwin.cookies, "the D-Bus disconnect")
    assert len(kwin.cookies) == 1
    assert kwin.client_disconnects == 1
    assert sorted(event.device for event in kwin.events("stop")) == ["keyboard", "pointer"]


def test_devices_replaced_during_the_handshake(
    engine: AutomationEngine, scripted: FakeKWin
) -> None:
    def replace_keyboard_at_once() -> None:
        scripted.add_all()
        scripted.replace("keyboard")

    scripted.on_bind = replace_keyboard_at_once
    info = _connect(engine, scripted)
    assert info.input_backend == "eis", info.render()
    engine.keyboard_press("a")
    assert _reached(scripted) == [("key", "keyboard2")] * 2


def test_devices_arriving_one_by_one(engine: AutomationEngine, scripted: FakeKWin) -> None:
    """The handshake goes on reading until pointer and keyboard are both usable."""

    def add_slowly() -> None:
        # Longer than one read of the handshake waits.
        scripted.later(0.4, lambda: scripted.add("pointer"))
        scripted.later(0.8, lambda: scripted.add("keyboard"))

    scripted.on_bind = add_slowly
    info = _connect(engine, scripted)
    assert info.input_backend == "eis", info.render()
    engine.pointer_move(A)
    engine.keyboard_press("a")
    assert _reached(scripted) == [("motion", "pointer")] * 2 + [("key", "keyboard")] * 2


@pytest.mark.qa("QA-INP-072")
def test_failed_handshake_is_reported_and_disconnected(
    engine: AutomationEngine, scripted: FakeKWin
) -> None:
    """The session works without input, says why, and leaves no EIS client in KWin."""
    scripted.on_bind = scripted.disconnect
    info = _connect(engine, scripted)
    assert info.input_backend is None, info.render()
    reason = "No input backend available (EIS server disconnected during handshake)"
    assert [w for w in info.warnings if w.startswith("No input backend")] == [reason]
    assert len(scripted.cookies) == 1
    scripted.wait_for(lambda: scripted.dbus_disconnects == scripted.cookies, "the disconnect")
    with pytest.raises(RuntimeError, match="No input backend"):
        engine.pointer_move(A)
    assert scripted.events() == [] and _starts(scripted) == []


@pytest.mark.qa("QA-INP-072")
def test_a_descriptor_that_is_no_socket_leaves_a_session_without_input(
    engine: AutomationEngine, scripted: FakeKWin
) -> None:
    scripted.broken_fd = os.open("/dev/null", os.O_RDWR)
    info = _connect(engine, scripted)
    assert info.input_backend is None, info.render()
    assert any(w.startswith("No input backend available (") for w in info.warnings), info.warnings
    scripted.wait_for(lambda: scripted.dbus_disconnects == scripted.cookies, "the disconnect")


# -- replacement -------------------------------------------------------------


@pytest.mark.parametrize("name", ["pointer_click", "keyboard_press", "touch_tap"])
def test_split_replacement_uses_the_new_device(
    engine: AutomationEngine, kwin: FakeKWin, name: str
) -> None:
    """The removal is already delivered, the replacement comes while the tool waits for it."""
    call, role, expected = TOOLS[name]

    def split() -> None:
        kwin.remove(role)
        kwin.later(REPLACEMENT_GAP_SECONDS, lambda: kwin.add(role))

    kwin.run(split)
    call(engine)
    assert _reached(kwin) == [(event, f"{role}2") for event in expected]
    assert _starts(kwin).count(f"{role}2") == 1


@pytest.mark.parametrize(
    ("trigger", "call", "last"),
    [
        ("motion", lambda e: e.pointer_drag(A, B), "button"),
        ("key", lambda e: e.keyboard_type("aaaaaaaa"), "key"),
    ],
    ids=["button", "key"],
)
def test_replacement_in_the_middle_of_a_gesture(
    engine: AutomationEngine, kwin: FakeKWin, trigger: str, call: Tool, last: str
) -> None:
    """KWin replaces the device as soon as the gesture's first event reaches it."""
    role = "keyboard" if trigger == "key" else "pointer"
    kwin.once(trigger, lambda: kwin.replace(role))
    call(engine)
    # Events already under way when the removal went out may still name the old device.
    events = kwin.events(last)
    assert events[-1].device == f"{role}2", events
    if trigger == "motion":
        assert [event.value for event in events] == [(LEFT, 1), (LEFT, 0)]
        assert {event.device for event in events} == {"pointer2"}


def test_a_lost_keyboard_leaves_the_pointer_alone(engine: AutomationEngine, kwin: FakeKWin) -> None:
    kwin.run(lambda: kwin.remove("keyboard"))
    started = time.monotonic()
    engine.pointer_move(A)
    elapsed = time.monotonic() - started
    assert elapsed < UNAFFECTED_ROLE_SECONDS, elapsed
    kwin.run(lambda: kwin.replace("pointer"))
    lost = "KWin removed the EIS keyboard device and no usable replacement arrived within 1 s"
    _fails(lambda: engine.keyboard_press("a"), lost, FIRST_FAILURE_SECONDS)
    _fails(lambda: engine.keyboard_press("a"), lost, REPEAT_FAILURE_SECONDS)
    engine.pointer_move(A)
    assert _reached(kwin) == [("motion", "pointer")] * 2 + [("motion", "pointer2")] * 2
    assert kwin.client_disconnects == 0


def test_repeated_replacements_end_in_a_clean_stop(
    engine: AutomationEngine, kwin: FakeKWin
) -> None:
    for number in range(2, 5):
        kwin.run(lambda: [kwin.replace(role) for role in ("pointer", "keyboard")])
        kwin.forget()
        engine.pointer_move(A)
        engine.keyboard_press("a")
        assert _reached(kwin) == (
            [("motion", f"pointer{number}")] * 2 + [("key", f"keyboard{number}")] * 2
        )
    stopped = engine.session_stop()
    assert stopped.stopped and stopped.warnings == [], stopped.render()
    # Only devices that still exist are stopped; naming a removed one is a protocol error.
    assert sorted(e.device for e in kwin.events("stop")) == ["keyboard4", "pointer4"]
    assert not any(device.startswith("relative") for device in _starts(kwin))


def test_touch_on_a_removed_device_is_abandoned(engine: AutomationEngine, kwin: FakeKWin) -> None:
    kwin.once("touch_down", lambda: kwin.replace("pointer"))
    with pytest.raises(RuntimeError, match="KWin removed the EIS touch device while touch 0 was"):
        engine.touch_tap(A, hold_ms=300)
    assert _reached(kwin) == [("touch_down", "pointer")]
    kwin.forget()
    engine.touch_tap(B)
    assert _reached(kwin) == [("touch_down", "pointer2"), ("touch_up", "pointer2")]
    assert kwin.client_disconnects == 0


def test_paused_device_is_started_again_before_use(
    engine: AutomationEngine, kwin: FakeKWin
) -> None:
    """The start sent for the first resume crosses the pause, so libeis does not count it.

    Keys then only arrive when the client noticed the pause and starts again after the resume.
    """

    def replace_paused() -> None:
        kwin.replace("keyboard")
        kwin.pause("keyboard")
        kwin.later(REPLACEMENT_GAP_SECONDS, lambda: kwin.resume("keyboard"))

    kwin.run(replace_paused)
    started = time.monotonic()
    engine.keyboard_press("a")
    assert time.monotonic() - started >= REPLACEMENT_GAP_SECONDS * 0.5
    assert _starts(kwin).count("keyboard2") == 1
    assert _reached(kwin) == [("key", "keyboard2")] * 2


def test_unrelated_events_are_ignored(engine: AutomationEngine, kwin: FakeKWin) -> None:
    def chatter() -> None:
        kwin.send_modifiers()
        kwin.ping()
        kwin.remove("relative")

    kwin.run(chatter)
    engine.keyboard_press("a")
    assert _reached(kwin) == [("key", "keyboard")] * 2
    kwin.wait_for(lambda: kwin.pongs == 1, "the answer to the ping")
    assert engine.session_info().warnings == []


# -- disconnect --------------------------------------------------------------


@pytest.mark.qa("QA-INP-045")
def test_disconnect_fails_every_tool_fast_and_stop_is_quiet(
    engine: AutomationEngine, kwin: FakeKWin
) -> None:
    engine.keyboard_hold("press", "shift")
    kwin.run(kwin.disconnect)
    info = engine.session_info()
    assert info.warnings == [EIS_DISCONNECTED_WARNING], info.render()
    assert info.held == HeldInput()
    assert info.session is not None and info.session.input_backend is None
    kwin.forget()
    for call, _, _ in TOOLS.values():
        _fails(lambda call=call: call(engine), EIS_CLOSED, REPEAT_FAILURE_SECONDS)
    stopped = engine.session_stop()
    assert stopped.stopped and stopped.released == HeldInput(), stopped.render()
    assert kwin.events() == []


def test_disconnect_in_the_middle_of_a_gesture(engine: AutomationEngine, kwin: FakeKWin) -> None:
    kwin.once("button", kwin.disconnect)
    _fails(lambda: engine.pointer_drag(A, B), EIS_CLOSED, 1.0)
    kwin.forget()
    _fails(lambda: engine.pointer_move(A), EIS_CLOSED, REPEAT_FAILURE_SECONDS)
    assert kwin.events() == []


# -- the end of the server ---------------------------------------------------


@pytest.fixture
def exiting(scripted: FakeKWin) -> Generator[tuple[AutomationEngine, Popen[bytes]]]:
    """An engine whose server the test ends, and that server."""
    engine = AutomationEngine()
    try:
        _connect(engine, scripted)
        assert engine._server is not None
        yield engine, engine._server
    finally:
        engine.close()


@pytest.mark.qa("QA-INP-044")
@pytest.mark.qa("QA-SES-020")
@pytest.mark.parametrize("end", ["eof", "sigterm"])
def test_server_exit_releases_everything(
    scripted: FakeKWin, exiting: tuple[AutomationEngine, Popen[bytes]], end: str
) -> None:
    engine, server = exiting
    engine.keyboard_hold("press", "ctrl")
    assert engine.pointer_hold("press", A).held == HeldInput(buttons=["left"], keys=["ctrl"])
    if end == "eof":
        assert server.stdin is not None
        server.stdin.close()
        assert server.wait(timeout=30) == 0
    else:
        server.terminate()
        assert server.wait(timeout=30) == 128 + signal.SIGTERM
    assert _controls(scripted) == [(CTRL, 1), (LEFT, 1), (CTRL, 0), (LEFT, 0)]


@pytest.mark.qa("QA-INP-024")
@pytest.mark.qa("QA-INP-049")
def test_server_exit_ends_a_drag(
    scripted: FakeKWin, exiting: tuple[AutomationEngine, Popen[bytes]]
) -> None:
    """The drag stops waiting and releases the button, then the modifier."""
    engine, server = exiting
    with ThreadPoolExecutor(max_workers=1) as pool:
        call = pool.submit(engine.pointer_drag, A, B, modifiers="ctrl", dwell_ms=30_000)
        scripted.wait_for(lambda: len(_controls(scripted)) == 2, "the press of the drag")
        server.terminate()
        with pytest.raises(RuntimeError):
            call.result(timeout=20)
    assert _controls(scripted) == [(CTRL, 1), (LEFT, 1), (LEFT, 0), (CTRL, 0)]


# -- capabilities and timing -------------------------------------------------


@pytest.mark.qa("QA-INP-072")
def test_no_touch_capability(engine: AutomationEngine, scripted: FakeKWin) -> None:
    """Without a touch device a tap goes to the absolute pointer, which cannot take it."""
    scripted.capabilities["pointer"] = tuple(c for c in CAPABILITIES["pointer"] if c != CAP_TOUCH)
    assert _connect(engine, scripted).input_backend == "eis"
    with pytest.raises(RuntimeError):
        engine.touch_tap(A)
    assert scripted.events("touch_down") == []
    engine.pointer_move(A)
    assert _reached(scripted) == [("motion", "pointer")] * 2


@pytest.mark.qa("QA-INP-069")
def test_libeis_takes_the_most_fingers_a_swipe_can_have(
    engine: AutomationEngine, kwin: FakeKWin
) -> None:
    """With one contact more libeis closes the connection (#201)."""
    engine.touch_swipe(A, B, fingers=16, duration_ms=0)
    assert len(kwin.events("touch_down")) == len(kwin.events("touch_up")) == 16
    with pytest.raises(EngineError, match="fingers must be at most 16, got 17"):
        engine.touch_swipe(A, B, fingers=17)
    engine.touch_tap(A)
    assert len(kwin.events("touch_up")) == 17


def test_steps_are_spaced(engine: AutomationEngine, kwin: FakeKWin) -> None:
    """Each key is stamped and delivered on its own, 10 ms after the one before it."""
    for _ in range(3):
        kwin.forget()
        engine.keyboard_press("ctrl+shift+t")
        keys = kwin.events("key")
        assert [e.value for e in keys] == [
            (CTRL, 1),
            (SHIFT, 1),
            (KEY_T, 1),
            (KEY_T, 0),
            (SHIFT, 0),
            (CTRL, 0),
        ]
        sent = [(b.sent_us - a.sent_us) / 1000 for a, b in itertools.pairwise(keys)]
        assert all(gap >= 9 for gap in sent), sent
        # Medians, since one descheduled sleep on a busy machine proves nothing.
        assert sorted(sent)[len(sent) // 2] <= 30, sent
        received = [(b.received_us - a.received_us) / 1000 for a, b in itertools.pairwise(keys)]
        assert sorted(received)[len(received) // 2] >= 7, received


# -- keyboard layout ---------------------------------------------------------

# Every character is on another key, or on a dead key, in one of the layouts.
TEXT = "zyqam/?@[#{~'_\\"


@pytest.mark.qa("QA-INP-073")
@pytest.mark.parametrize(
    ("layout", "variant"),
    [("es", ""), ("de", ""), ("fr", ""), ("us", "dvorak"), ("us", "intl")],
    ids=["es", "de", "fr", "us-dvorak", "us-intl"],
)
def test_text_and_shortcuts_follow_the_layout(
    engine: AutomationEngine, scripted: FakeKWin, layout: str, variant: str
) -> None:
    scripted.keymap = xkb_keymap(layout, variant)
    _connect(engine, scripted)
    engine.keyboard_type(TEXT)
    for chord in ("ctrl+a", "ctrl+w", "plus", "shift+/"):
        engine.keyboard_press(chord)
    typed = typed_with(scripted.keymap, scripted.events("key"))
    assert typed == [*TEXT, "Control+a", "Control+w", "+", "?"]


@pytest.mark.qa("QA-INP-073")
def test_modifiers_follow_the_keyboard_options(
    engine: AutomationEngine, scripted: FakeKWin
) -> None:
    """Ctrl is on Caps Lock, and Alt and Super have changed places (#202)."""
    scripted.keymap = xkb_keymap("us", options="ctrl:swapcaps,altwin:swap_alt_win")
    _connect(engine, scripted)
    engine.keyboard_press("ctrl+a")
    keys = scripted.events("key")
    assert typed_with(scripted.keymap, keys) == ["Control+a"]
    assert keys[0].value == (CAPS_LOCK, 1)
    scripted.forget()
    engine.pointer_click(A, modifiers="alt+super")
    left_alt, left_super = 56, 125
    assert _controls(scripted)[:3] == [(left_super, 1), (left_alt, 1), (LEFT, 1)]


@pytest.mark.qa("QA-INP-075")
@pytest.mark.parametrize(
    ("layouts", "reason"),
    [
        (None, "Cannot read the desktop's keyboard layout: KWin sent no keymap"),
        # The scripted KWin does not answer which of several layouts is active.
        ("us,ru", "Cannot tell which of the desktop's 2 keyboard layouts is active: "),
    ],
    ids=["no-keymap", "unknown-group"],
)
def test_characters_are_refused_when_the_layout_is_unknown(
    engine: AutomationEngine, scripted: FakeKWin, layouts: str | None, reason: str
) -> None:
    scripted.keymap = None if layouts is None else xkb_keymap(layouts)
    _connect(engine, scripted)
    refused: list[Tool] = [
        lambda e: e.keyboard_type("a"),
        lambda e: e.keyboard_press("ctrl+c"),
        lambda e: e.keyboard_hold("press", "/"),
    ]
    for tool in refused:
        with pytest.raises(RuntimeError) as excinfo:
            tool(engine)
        assert str(excinfo.value).startswith(reason), excinfo.value
    assert scripted.events("key") == []
    # The same keys on every layout.
    engine.keyboard_press("ctrl+Return")
    engine.keyboard_type(" \n")
    assert [event.value[0] for event in scripted.events("key")] == [29, 28, 28, 29, 57, 57, 28, 28]


@pytest.mark.qa("QA-INP-075")
def test_missing_libxkbcommon_refuses_characters_only(
    engine: AutomationEngine,
    scripted: FakeKWin,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A client container without KWin may lack the library that reads the keymap."""
    # The loader stops at the first library of this name, and this one is unusable.
    for name in ("libxkbcommon.so.0", "libxkbcommon.so"):
        (tmp_path / name).write_bytes(b"not a library")
    monkeypatch.setenv("LD_LIBRARY_PATH", str(tmp_path))
    _connect(engine, scripted)
    missing = (
        "Cannot read the desktop's keyboard layout: libxkbcommon not found. Install "
        "libxkbcommon (e.g. 'sudo pacman -S libxkbcommon' or 'sudo apt install libxkbcommon0')."
    )
    with pytest.raises(RuntimeError) as press:
        engine.keyboard_press("ctrl+a")
    assert str(press.value) == missing
    with pytest.raises(RuntimeError) as text:
        engine.keyboard_type("a")
    assert str(text.value) == f'{missing}\nRetry with method="unicode".'
    assert scripted.events("key") == []
    engine.keyboard_press("ctrl+Return")
    assert len(scripted.events("key")) == 4
