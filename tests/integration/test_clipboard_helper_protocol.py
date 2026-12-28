"""The line protocol of ``agent-kwin __clipboard-paste``, spoken by the test.

Only external state counts: the helper's event lines and exit code, its requests to KWin in the
``WAYLAND_DEBUG`` trace, and the selection. Which bytes make a malformed command is up to the
tests of ``clipboard.rs``; these check what the process does about one in each of its phases.
"""

from __future__ import annotations

import contextlib
import os
import re
import select
import signal
import subprocess
import threading
import time
from typing import TYPE_CHECKING

import pytest
from media_support import (
    WAIT_TIMEOUT_S,
    client_env,
    held_selection,
    offered_types,
    seed,
    selection,
    wl_paste,
)
from session_harness import live_kwin
from session_support import group, stopped

from driver._binary import BINARY

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from session_harness import LiveKWin

# The helper's own limits (crates/agent-kwin/src/clipboard.rs).
MAX_COPY_BYTES = 1024 * 1024
SET_ROUNDTRIP_S = 2.0
RESTORE_ROUNDTRIP_S = 3.0
SECRET = "SECRET-45-helper-한글🔑".encode()
SET_SELECTION = re.compile(
    rb"-> \w+_data_control_device_v1[#@]\d+\.set_selection\(\w+_data_control_source_v1[#@]"
)


class Helper:
    """The helper process, with its stdout as lines and a continuously drained stderr."""

    def __init__(self, display: str) -> None:
        self.popen = subprocess.Popen(
            [BINARY, "__clipboard-paste"],
            env=client_env(display) | {"WAYLAND_DEBUG": "1"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        assert self.popen.stdin and self.popen.stdout and self.popen.stderr
        self.stdin, self._stdout, self._stderr = (
            self.popen.stdin,
            self.popen.stdout,
            self.popen.stderr,
        )
        self._pending = b""
        self.trace = b""
        self._traced = threading.Condition()
        self._drainer = threading.Thread(target=self._drain, daemon=True)
        self._drainer.start()

    def _drain(self) -> None:
        while chunk := os.read(self._stderr.fileno(), 65536):
            with self._traced:
                self.trace += chunk
                self._traced.notify_all()

    def wait_for_selections(self, count: int, timeout_s: float) -> None:
        """Until the helper has asked KWin ``count`` times to set a selection of its own."""
        with self._traced:
            found = self._traced.wait_for(
                lambda: len(SET_SELECTION.findall(self.trace)) >= count, timeout_s
            )
        assert found, self.trace[-2000:].decode(errors="replace")

    def send(self, data: bytes) -> None:
        self.stdin.write(data)
        self.stdin.flush()

    def copy(self) -> None:
        self.send(b"COPY %d\n" % len(SECRET) + SECRET)

    def line(self, timeout_s: float = WAIT_TIMEOUT_S) -> str | None:
        """The next event, or ``None`` at the end of the output or after ``timeout_s``."""
        deadline = time.monotonic() + timeout_s
        while b"\n" not in self._pending:
            remaining = max(deadline - time.monotonic(), 0.0)
            if not select.select([self._stdout], [], [], remaining)[0]:
                return None
            chunk = os.read(self._stdout.fileno(), 4096)
            if not chunk:
                return None
            self._pending += chunk
        line, self._pending = self._pending.split(b"\n", 1)
        return line.decode()

    def lines(self) -> list[str]:
        return list(iter(self.line, None))

    def exit_code(self) -> int:
        return self.popen.wait(WAIT_TIMEOUT_S)

    def close(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.popen.pid, signal.SIGKILL)
        self.popen.wait(WAIT_TIMEOUT_S)
        self._drainer.join(WAIT_TIMEOUT_S)
        with contextlib.suppress(BrokenPipeError):
            self.stdin.close()
        self._stdout.close()
        self._stderr.close()


class TestPasteHelper:
    @pytest.fixture(scope="class")
    def live(self) -> Iterator[LiveKWin]:
        with live_kwin() as live:
            yield live

    @pytest.fixture
    def start(self, live: LiveKWin) -> Iterator[Callable[[], Helper]]:
        started: list[Helper] = []

        def start() -> Helper:
            started.append(Helper(live.wayland_display))
            return started[-1]

        yield start
        for helper in started:
            helper.close()

    def test_a_ready_timeout_restores_the_prior_selection_and_keeps_serving(
        self, live: LiveKWin, start: Callable[[], Helper]
    ) -> None:
        """KWin stops between the snapshot of the prior selection and the answer to COPY.

        The prior owner holds back the last request of the snapshot. KWin has routed that request
        by then, so the snapshot still ends once KWin is stopped, but the roundtrip after the
        helper's first set_selection does not. The second one is the restore.
        """
        display = live.wayland_display
        prior = {
            "text/plain;charset=utf-8": "PRIOR-유니코드".encode(),
            "application/x-held": bytes(range(256)) * 16,
        }
        with held_selection(display, prior) as source:
            assert source.stdin is not None and source.stdout is not None
            helper = start()
            source.stdin.write(b"COUNT\n")
            helper.copy()
            assert source.stdout.readline() == b"HELD application/x-held\n"
            # Once KWin answers another client, it has closed its own end of the held pipe. A stopped
            # KWin that still has it would keep the snapshot from ending.
            assert offered_types(display) == set(prior)
            with stopped(group(live.process.pid)["kwin_wayland"]):
                started = time.monotonic()
                source.stdin.write(b"RELEASE\n")
                helper.wait_for_selections(2, SET_ROUNDTRIP_S + WAIT_TIMEOUT_S)
                assert time.monotonic() - started >= SET_ROUNDTRIP_S
                assert helper.line(timeout_s=0) is None  # No READY.
            first = helper.line(RESTORE_ROUNDTRIP_S + WAIT_TIMEOUT_S)
            assert first is not None and first.startswith("ERR "), first
            assert source.stdout.read() == b"CANCELLED\n"
        assert offered_types(display) == set(prior)
        assert selection(display) == prior

        # The restored owner outlives its parent's end of the pipe, until the next copy.
        helper.stdin.close()
        assert selection(display) == prior
        assert helper.popen.poll() is None
        seed(display, "later")
        assert helper.lines() == ["CANCELLED"]
        assert helper.exit_code() == 2
        assert SECRET not in helper.trace

    def test_a_bad_header_is_rejected_while_connecting(
        self, live: LiveKWin, start: Callable[[], Helper]
    ) -> None:
        """At once, and a parent that is still writing gets EPIPE instead of a full pipe."""
        seed(live.wayland_display, "kept")
        # What follows the header looks like commands and is more than the helper ever buffers.
        frame = b"COPY %d\n" % (MAX_COPY_BYTES + 1) + b"ARM\nRESTORE\nQUIT\n" * 131072
        with stopped(group(live.process.pid)["kwin_wayland"]):
            helper = start()
            accepted = 0
            with pytest.raises(BrokenPipeError):
                while accepted < len(frame):
                    accepted += os.write(helper.stdin.fileno(), frame[accepted:])
            assert helper.lines() == ["ERR protocol copy length out of bounds"]
            assert helper.exit_code() == 2
        # At most a read chunk and what the pipe holds.
        assert accepted < MAX_COPY_BYTES, accepted
        assert wl_paste(live.wayland_display, "--no-newline").stdout == b"kept"

    def test_a_bad_header_after_connecting_is_one_error(
        self, live: LiveKWin, start: Callable[[], Helper]
    ) -> None:
        seed(live.wayland_display, "kept")
        helper = start()
        # The answer shows that the helper is connected and in its main loop.
        helper.send(b"ARM\n")
        assert helper.line() == "ERR cannot arm now"
        helper.send(b"hunter2\nARM\n")
        assert helper.lines() == ["ERR protocol unknown command"]
        assert helper.exit_code() == 2
        assert wl_paste(live.wayland_display, "--no-newline").stdout == b"kept"

    def test_a_bad_header_during_the_restore_of_quit_stays_a_failure(
        self, live: LiveKWin, start: Callable[[], Helper]
    ) -> None:
        seed(live.wayland_display, "prior")
        helper = start()
        helper.copy()
        assert helper.line() == "READY"
        with stopped(group(live.process.pid)["kwin_wayland"]):
            helper.send(b"QUIT\n")
            # The restore was sent, and KWin does not answer.
            helper.wait_for_selections(2, WAIT_TIMEOUT_S)
            helper.send(b"BOGUS\n")
            assert helper.lines() == ["ERR protocol unknown command"]
            assert helper.exit_code() == 2

    def test_a_bad_header_while_owning_restores_and_keeps_serving(
        self, live: LiveKWin, start: Callable[[], Helper]
    ) -> None:
        display = live.wayland_display
        seed(display, "prior")
        helper = start()
        helper.copy()
        assert helper.line() == "READY"
        assert wl_paste(display, "--no-newline").stdout == SECRET
        helper.send(b"BOGUS\nARM\n")
        assert [helper.line(), helper.line()] == ["ERR protocol unknown command", "RESTORED"]
        assert wl_paste(display, "--no-newline").stdout == b"prior"
        seed(display, "later")
        assert helper.lines() == ["CANCELLED"]
        assert helper.exit_code() == 2
