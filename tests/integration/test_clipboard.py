"""clipboard_read and clipboard_write, checked with wl-copy, wl-paste and ``/proc``."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest
from _asserts import wait_until
from media_support import copy, helpers, offered_types, seed, selection, wl_paste
from session_harness import live_kwin
from session_support import group, stopped

from driver.core import NO_CLIPBOARD_TEXT, AutomationEngine
from driver.models import ClipboardText, ClipboardWriteResult

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from session_harness import LiveKWin

    from driver.models import SessionInfo

OWNER = "__clipboard-owner"
WRITE_TIMEOUT_S = 5.0


class TestLiveDesktop:
    @pytest.fixture(scope="class")
    def live(self) -> Iterator[LiveKWin]:
        with live_kwin() as live:
            yield live

    @pytest.fixture(scope="class")
    def clipboard(
        self, live: LiveKWin, tmp_path_factory: pytest.TempPathFactory
    ) -> Iterator[AutomationEngine]:
        """Connected without any program on PATH: the clipboard needs none."""
        engine = AutomationEngine()
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("PATH", str(tmp_path_factory.mktemp("empty")))
            info = engine.session_connect(
                dbus_address=live.dbus_address, wayland_display=live.wayland_display
            )
        assert info.clipboard is True, info
        yield engine
        engine.session_stop()
        engine.close()

    @pytest.mark.qa("QA-CLIP-002")
    def test_an_empty_clipboard_is_the_error_of_wl_paste(
        self, live: LiveKWin, clipboard: AutomationEngine
    ) -> None:
        copy(live.wayland_display, "--clear")
        wait_until(lambda: not offered_types(live.wayland_display), "an empty selection", 5)
        reference = wl_paste(live.wayland_display, "--no-newline")
        assert reference.returncode != 0
        with pytest.raises(RuntimeError) as failed:
            clipboard.clipboard_read()
        assert str(failed.value) == f"Failed to read clipboard: {reference.stderr.decode()}"

    @pytest.mark.qa("QA-CLIP-001")
    @pytest.mark.qa("QA-CLIP-006")
    def test_read_keeps_the_text_as_it_is(
        self, live: LiveKWin, clipboard: AutomationEngine
    ) -> None:
        seed(live.wayland_display, "héllo\n")
        assert clipboard.clipboard_read() == ClipboardText(text="héllo\n")

    @pytest.mark.qa("QA-CLIP-003")
    def test_write_takes_any_text(self, live: LiveKWin, clipboard: AutomationEngine) -> None:
        # Neither an embedded NUL nor 8 MiB fits into an argument of a program.
        large = "éz🔑" * (8 * 1024 * 1024 // 7)
        for text, echo in (
            ("a\x00b\r\n", repr("a\x00b\r\n")),
            (large, f"<{len(large)} characters>"),
        ):
            written = clipboard.clipboard_write(text)
            assert written == ClipboardWriteResult(length=len(text), echo=echo)
            assert wl_paste(live.wayland_display, "--no-newline").stdout == text.encode()
            assert clipboard.clipboard_read().text == text

    @pytest.mark.qa("QA-CLIP-004")
    def test_an_unconfirmed_write_times_out_and_kills_its_owner(
        self, live: LiveKWin, clipboard: AutomationEngine
    ) -> None:
        display = live.wayland_display
        seed(display, "prior")
        kwin = group(live.process.pid)["kwin_wayland"]
        with stopped(kwin), ThreadPoolExecutor(max_workers=1) as pool:
            started = time.monotonic()
            call = pool.submit(clipboard.clipboard_write, "x")
            wait_until(lambda: helpers(display, OWNER), "the owner", 5)
            with pytest.raises(RuntimeError) as failed:
                call.result(timeout=60)
            elapsed = time.monotonic() - started
            assert helpers(display, OWNER) == {}
        assert str(failed.value) == (
            "Failed to set clipboard: wl-copy did not confirm the selection within 5s"
        )
        assert WRITE_TIMEOUT_S * 0.9 <= elapsed <= WRITE_TIMEOUT_S * 3, elapsed
        assert b"prior" in selection(display).values()


@pytest.mark.qa("QA-GATE-005")
@pytest.mark.qa("QA-CLIP-005")
def test_a_virtual_session_has_a_clipboard_on_request_until_it_ends(
    engine: AutomationEngine, start_session: Callable[..., SessionInfo]
) -> None:
    info = start_session()
    assert info.clipboard is False, info
    for call in (engine.clipboard_read, lambda: engine.clipboard_write("x")):
        with pytest.raises(RuntimeError) as refused:
            call()
        assert str(refused.value) == NO_CLIPBOARD_TEXT
    assert helpers(info.wayland_socket, OWNER) == {}
    engine.session_stop()

    info = start_session(enable_clipboard=True)
    assert info.clipboard is True, info
    engine.clipboard_write("a")
    assert wl_paste(info.wayland_socket, "--no-newline").stdout == b"a"
    assert len(helpers(info.wayland_socket, OWNER)) == 1
    engine.session_stop()
    wait_until(lambda: not helpers(info.wayland_socket, OWNER), "the owner to end", 5)
