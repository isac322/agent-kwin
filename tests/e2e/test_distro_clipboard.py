"""The clipboard and unicode typing with the KWin, KWrite and Konsole of the distribution."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

import pytest
from media_support import (
    copy,
    held_selection,
    offered_types,
    seed,
    selection,
    wait_until,
    wl_paste,
)

from driver.core import AutomationEngine
from driver.models import Locator, Wait, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from driver.models import SessionInfo

TEXT = "한글 é 🔑"


class TestClipboard:
    @pytest.fixture(scope="class")
    def engine(self) -> Iterator[AutomationEngine]:
        engine = AutomationEngine()
        yield engine
        engine.session_stop()
        engine.close()

    @pytest.fixture(scope="class")
    def session(self, engine: AutomationEngine) -> SessionInfo:
        info = engine.session_start(enable_clipboard=True)
        assert (info.clipboard, info.input_backend) == (True, "eis"), info
        return info

    @pytest.fixture(scope="class")
    def document(
        self,
        engine: AutomationEngine,
        session: SessionInfo,
        tmp_path_factory: pytest.TempPathFactory,
    ) -> Path:
        """The file that is open in KWrite."""
        document = tmp_path_factory.mktemp("kwrite") / "document.txt"
        self._launch(engine, f"kwrite {shlex.quote(str(document))}", "kwrite")
        return document

    @staticmethod
    def _launch(engine: AutomationEngine, command: str, app: str) -> None:
        engine.app_launch(command)
        found = engine.element_query(Locator(app=app), wait=Wait(timeout_ms=15_000))
        assert found.wait is not None and found.wait.satisfied, found.render()
        engine.window_focus(WindowSelector(app_id=f"org.kde.{app}"))

    @staticmethod
    def _wait_for_text(engine: AutomationEngine, document: Path, expected: str) -> None:
        """Have KWrite save, which ends the last line of a file."""
        engine.keyboard_press("ctrl+s")
        wait_until(
            lambda: document.exists() and document.read_text() == f"{expected}\n",
            f"{expected!r} in KWrite",
        )

    def test_the_clipboard_is_shared_with_other_clients(
        self, engine: AutomationEngine, session: SessionInfo
    ) -> None:
        display = session.wayland_socket
        engine.clipboard_write(f"{TEXT}\n")
        assert wl_paste(display, "--no-newline").stdout == f"{TEXT}\n".encode()
        copy(display, data=f"{TEXT}\r\n".encode())
        wait_until(lambda: engine.clipboard_read().text == f"{TEXT}\r\n", "the text of wl-copy")

    @pytest.mark.qa("QA-INP-066")
    def test_ctrl_v_pastes_what_was_written(self, engine: AutomationEngine, document: Path) -> None:
        engine.clipboard_write("written")
        engine.keyboard_press("ctrl+v")
        self._wait_for_text(engine, document, "written")

    @pytest.mark.qa("QA-INP-059")
    @pytest.mark.qa("QA-INP-060")
    def test_unicode_typing_puts_every_format_back(
        self, engine: AutomationEngine, session: SessionInfo, document: Path
    ) -> None:
        display = session.wayland_socket
        prior = {
            "text/plain;charset=utf-8": "vorher é".encode(),
            "text/html": b"<b>vorher</b>",
            "image/png": bytes(range(256)) * 200,
        }
        with held_selection(display, prior):
            typed = engine.keyboard_type(TEXT, method="unicode")
            assert (typed.route, typed.chars) == ("paste:ctrl+v", len(TEXT)), typed.render()
            self._wait_for_text(engine, document, f"written{TEXT}")
        # The first owner is gone.
        assert offered_types(display) == set(prior)
        assert selection(display) == prior

    # The last one of the class, because it takes the focus from KWrite.
    @pytest.mark.qa("QA-INP-061")
    def test_a_terminal_gets_its_own_paste_chord(
        self, engine: AutomationEngine, session: SessionInfo, tmp_path: Path
    ) -> None:
        """Konsole passes Ctrl+V on as ^V, which would quote the Return that follows."""
        received = tmp_path / "received"
        script = tmp_path / "cat.sh"
        script.write_text(f"#!/bin/sh\nexec cat > {shlex.quote(str(received))}\n")
        script.chmod(0o755)
        self._launch(engine, f"konsole --separate -e {shlex.quote(str(script))}", "konsole")
        engine.keyboard_type("ready\n")
        wait_until(lambda: received.exists() and received.read_bytes() == b"ready\n", "cat", 15)
        seed(session.wayland_socket, "prior")

        typed = engine.keyboard_type(TEXT, method="unicode")
        assert typed.route == "paste:ctrl+shift+v", typed.render()
        engine.keyboard_type("\nnext\n")
        expected = f"ready\n{TEXT}\nnext\n".encode()
        wait_until(lambda: received.read_bytes().endswith(b"next\n"), "the next line")
        assert received.read_bytes() == expected
        assert wl_paste(session.wayland_socket, "--no-newline").stdout == b"prior"
