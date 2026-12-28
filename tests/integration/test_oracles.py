"""Self-tests of the test harness: only what no test of a tool shows when it breaks."""

from __future__ import annotations

import types

import atspi_oracle
import pytest
from atspi_oracle import AtspiNode, AtspiOracle
from session_harness import live_kwin
from window_zoo import APP_ID, DEEP_BUTTON, DEEP_LABELS
from windows_support import main_window, open_window, running_zoo

PROBE_APP_ID = "interaction_probe.py"


@pytest.mark.parametrize(
    ("timeout_s", "walk_duration_s", "ready_at_s", "expected_starts", "expected_sleeps"),
    [
        (15.0, 16.0, 14.0, [0.0, 16.0], []),
        (15.0, 16.0, None, [0.0, 16.0], []),
        (0.0, 16.0, None, [0.0], []),
        (15.0, 16.0, 0.0, [0.0], []),
        (15.0, 14.9, 14.95, [0.0, 15.0], [0.1]),
    ],
)
def test_atspi_wait_for_uses_a_deadline_observation(
    monkeypatch: pytest.MonkeyPatch,
    timeout_s: float,
    walk_duration_s: float,
    ready_at_s: float | None,
    expected_starts: list[float],
    expected_sleeps: list[float],
) -> None:
    """A slow stale walk cannot establish failure without a deadline observation."""
    clock = [0.0]
    starts: list[float] = []
    sleeps: list[float] = []
    observed_texts: list[str | None] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    def walk(self: AtspiOracle, app: str = "", max_depth: int = 64) -> list[AtspiNode]:
        assert app == PROBE_APP_ID
        assert max_depth == 3
        starts.append(clock[0])
        # Capture the independently scheduled entry state before the tree walk
        # completes; its result can already be stale when delivered to the poller.
        text = "ready" if ready_at_s is not None and clock[0] >= ready_at_s else "ready pending"
        clock[0] += walk_duration_s
        return [
            AtspiNode(
                app=app,
                pid=1,
                path=(0, 0),
                depth=1,
                role="text",
                name="Keyboard Target",
                description=None,
                states=frozenset(),
                screen=None,
                window=None,
                text=text,
                value=None,
                value_max=None,
                actions=(),
                child_count=0,
                error=None,
            )
        ]

    def has_ready_text(nodes: list[AtspiNode]) -> bool:
        observed_texts.extend(node.text for node in nodes)
        return any(node.name == "Keyboard Target" and node.text == "ready" for node in nodes)

    monkeypatch.setattr(
        atspi_oracle, "time", types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep)
    )
    monkeypatch.setattr(AtspiOracle, "walk", walk)
    oracle = AtspiOracle("unix:path=/nonexistent-atspi-oracle-test-bus")
    if ready_at_s is None:
        with pytest.raises(AssertionError, match="AT-SPI tree never satisfied the predicate"):
            oracle.wait_for(has_ready_text, app=PROBE_APP_ID, max_depth=3, timeout_s=timeout_s)
        assert observed_texts == ["ready pending"] * len(expected_starts)
    else:
        nodes = oracle.wait_for(has_ready_text, app=PROBE_APP_ID, max_depth=3, timeout_s=timeout_s)
        assert [node.text for node in nodes] == ["ready"]
        assert observed_texts == ["ready pending"] * (len(expected_starts) - 1) + ["ready"]
    assert starts == pytest.approx(expected_starts)
    assert sleeps == pytest.approx(expected_sleeps)


def test_the_window_zoo_is_as_its_docstring_says() -> None:
    with live_kwin() as live, running_zoo(live.dbus_address, live.wayland_display) as zoo:
        oracle = live.oracle()
        main = main_window(oracle, zoo)
        # Wayland toplevels have no window type, and a hint does not keep KWin from closing one.
        for name in ("dialog", "utility", "undeletable"):
            window = open_window(oracle, zoo, name, f"Zoo {name.title()}")
            assert (window.kind, window.modal, window.closeable) == ("normal", False, True), window
            assert window.transient_for == (None if name == "undeletable" else main.id), window

        nodes = AtspiOracle(live.dbus_address).wait_for(
            lambda ns: any(node.name == DEEP_BUTTON for node in ns), app=APP_ID
        )
        depths = {node.name: node.depth for node in nodes}
        assert depths[DEEP_BUTTON] == 40
        assert {name: depths[name] for name in DEEP_LABELS.values()} == {
            "Deep Label 14": 14,
            "Deep Label 16": 16,
        }
