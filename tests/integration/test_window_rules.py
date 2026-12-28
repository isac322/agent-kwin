"""Window tools on windows that KWin's window rules restrict."""

from __future__ import annotations

from pathlib import Path

import pytest
from host_desktop import connect, interface
from session_harness import session_of, virtual_session
from window_zoo import APP_ID, MAIN_CAPTION
from windows_support import (
    assert_nothing_closed,
    assert_readback_is_consistent,
    assert_same,
    frame_of,
    of,
    open_window,
    oracle_of,
    zoo_in,
)

from driver.models import PartialRect, WindowSelector

# Force (2) a position, one size and no close button, on an exact (1) class and title.
RULE = f"""\
[General]
count=1
rules=1

[1]
Description=fixed and not closeable
wmclass={APP_ID}
wmclassmatch=1
wmclasscomplete=false
title=Zoo Undeletable
titlematch=1
closeable=false
closeablerule=2
position=60,70
positionrule=2
size=400,260
sizerule=2
minsize=400,260
minsizerule=2
maxsize=400,260
maxsizerule=2
"""


@pytest.mark.qa("QA-WIN-001")
@pytest.mark.qa("QA-WIN-020")
@pytest.mark.qa("QA-WIN-033")
def test_restrictions_are_reported_and_respected() -> None:
    with virtual_session(home="isolated") as engine, zoo_in(engine) as zoo:
        oracle, session = oracle_of(engine), session_of(engine)
        assert session.home_dir is not None
        open_window(oracle, zoo, "same-caption", MAIN_CAPTION)
        open_window(oracle, zoo, "undeletable", "Zoo Undeletable")
        config = Path(session.home_dir) / ".config"
        config.mkdir(exist_ok=True)
        (config / "kwinrulesrc").write_text(RULE)
        interface(connect(session.dbus_address), ("org.kde.KWin", "/KWin")).reconfigure(
            dbus_interface="org.kde.KWin"
        )
        windows = oracle.wait_for_windows(
            lambda ws: any(
                not (w.closeable or w.moveable or w.resizeable)
                and frame_of(w) == (60, 70, 400, 260)
                for w in of(ws, zoo)
            )
        )
        (fixed,) = (w for w in windows if w.caption == "Zoo Undeletable")
        listed = engine.window_list(WindowSelector(app_id=APP_ID)).windows
        for window, expected in zip(listed, of(windows, zoo), strict=True):
            assert_same(window, expected)
        assert sorted(w.closeable for w in listed) == [False, True, True], listed

        # Whether a scripted frame overrides the rule is KWin's decision.
        requested = {"x": 100, "width": 450}
        placed = engine.window_place(
            WindowSelector(id=fixed.id), frame=PartialRect.model_validate(requested)
        )
        assert (placed.before.moveable, placed.before.resizeable) == (False, False), placed
        assert_readback_is_consistent(placed, requested)

        closed = engine.window_close(WindowSelector(id=fixed.id))
        assert (closed.requested, closed.refusal) == (False, "not_closeable"), closed
        assert_nothing_closed(oracle, zoo)
