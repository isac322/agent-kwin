"""The end of the server, however it comes, ends the session as ``session_stop`` would.

The stop runs on the engine's thread. If a call still holds that thread, the server ends the
processes it registered itself, and says so on stderr. ``process.rs`` tests that registry.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shlex
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _asserts import wait_until
from host_desktop import mount_type
from kwin_oracle import KWinOracle
from probe_session import PROBE_COMMAND, of_kind, probe_env, read_events
from session_harness import live_kwin
from session_support import (
    REGISTRY,
    SERIALIZED,
    Server,
    accessibility_switch,
    assert_nothing_left,
    group,
    install_program,
    neighbour,
    processes,
    supervisor,
    switch_off_after,
    tagged,
    traces,
)

from driver._binary import BINARY
from driver.models import Point, Retention

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from session_harness import LiveKWin

# Takes a while to end when it is asked to.
SLOW_APP = "bash -c 'trap \"sleep 0.7; exit\" TERM; sleep infinity & wait'"


@pytest.fixture
def before() -> set[str]:
    return traces()


@pytest.mark.qa("QA-SES-023")
@pytest.mark.parametrize("ending", [None, signal.SIGHUP, signal.SIGINT, signal.SIGTERM])
def test_the_exit_code_tells_how_the_server_ended(
    ending: signal.Signals | None, before: set[str]
) -> None:
    with Server() as server:
        server.session_start()
        server.app_launch(SLOW_APP)
        if ending == signal.SIGTERM:
            # The other ones come while the first one's stop runs.
            for _ in range(5):
                server.process.send_signal(ending)
                time.sleep(0.05)
        assert SERIALIZED in server.leave(ending)
        assert_nothing_left(before)


@pytest.mark.qa("QA-SES-020")
def test_the_exit_releases_held_input_and_keeps_what_it_should(
    tmp_path: Path, before: set[str]
) -> None:
    log = tmp_path / "events.jsonl"
    with Server() as server:
        info = server.session_start(home="isolated", retention=Retention(artifacts=True))
        assert info.home_dir is not None
        # It ignores SIGTERM, so it lives to see the releases that come just before.
        command = f"sh -c {shlex.quote(f"trap '' TERM; exec {PROBE_COMMAND}")}"
        app = server.app_launch(command, env=probe_env(log))
        windows = KWinOracle(info.dbus_address).wait_for_windows(
            lambda found: any(w.pid == app.pid and w.client and w.active for w in found)
        )
        client = next(w.client for w in windows if w.pid == app.pid)
        assert client is not None
        x, y, _, _ = client.as_ints()
        server.pointer_hold("press", Point(x=x + 40, y=y + 40))
        server.keyboard_hold("press", "shift")
        presses = ("button_press", "key_press")
        wait_until(lambda: len(of_kind(read_events(log), *presses)) == 2, "no presses arrived")
        assert SERIALIZED in server.leave(signal.SIGTERM)
        assert len(of_kind(read_events(log), "button_release", "key_release")) == 2
        assert not Path(info.home_dir).exists()
        assert Path(app.log_path).is_file()
        shutil.rmtree(info.artifacts_dir)
        assert_nothing_left(before)


@pytest.mark.qa("QA-SES-021")
def test_a_busy_server_ends_the_session_as_well(before: set[str]) -> None:
    with neighbour(), Server() as server:
        info = server.session_start(home="isolated", retention=Retention(artifacts=True))
        assert info.home_dir is not None
        # As Go does with its module cache.
        script = 'mkdir -p "$HOME/locked/inner"; chmod 0 "$HOME/locked"; echo done; exec sleep 600'
        app = server.app_launch(f"sh -c {shlex.quote(script)}")
        wait_until(lambda: server.app_log(app.pid).lines == ["done"], "the app did not start")
        server.send_long_call()
        assert REGISTRY in server.leave()
        assert Path(app.log_path).read_text() == "done\n"
        shutil.rmtree(info.artifacts_dir)
        assert_nothing_left(before)


def test_a_client_that_is_gone_does_not_delay_a_busy_exit(before: set[str]) -> None:
    """A crashed client leaves pipes that nobody reads any more."""
    with Server() as server:
        server.session_start()
        server.app_launch("sleep 600")
        server.send_long_call()
        assert server.process.stderr is not None and server.process.stdout is not None
        server.process.stderr.close()
        server.process.stdout.close()
        server.process.send_signal(signal.SIGTERM)
        assert server.process.wait(15) == 128 + signal.SIGTERM
        assert_nothing_left(before)


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_client_that_stopped_reading_does_not_hold_the_exit(stream: str) -> None:
    with Server() as server:
        pipe = getattr(server.process, stream)
        # An open file description of its own: the server's writes must still block.
        filler = os.open(f"/proc/self/fd/{pipe.fileno()}", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.fcntl(filler, fcntl.F_SETPIPE_SZ, 4096)
        with contextlib.suppress(BlockingIOError):
            while True:
                os.write(filler, b"x")
        os.close(filler)
        server.send_call("session_info")
        server.process.send_signal(signal.SIGTERM)
        assert server.process.wait(15) == 128 + signal.SIGTERM


def test_a_signal_amid_calls_decides_the_exit_code() -> None:
    for delay_ms in (0, 1, 2, 4, 8):
        with Server() as server:
            for _ in range(200):
                server.send_call("session_stop")
            time.sleep(delay_ms / 1000)
            server.leave(signal.SIGTERM)


def test_an_exit_during_a_start_stops_it(before: set[str]) -> None:
    with Server() as server:
        server.send_call("session_start")
        supervisor(server.process.pid)
        server.leave()
        assert_nothing_left(before)


def _stubborn_kwin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``kwin_wayland`` that never gets ready and leaves a child that ignores SIGTERM."""
    child = "(trap '' TERM; exec -a stubborn-child sleep infinity) &"
    install_program(tmp_path, monkeypatch, "kwin_wayland", f"{child}\nsleep 600\n")


def test_an_exit_during_a_start_kills_what_ignores_sigterm(
    before: set[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stubborn_kwin(tmp_path, monkeypatch)
    with neighbour(), Server() as server:
        server.send_call("session_start")
        wait_until(lambda: tagged("stubborn-child"), "the stub did not start")
        assert REGISTRY in server.leave(signal.SIGTERM)
        assert_nothing_left(before)
        assert not tagged("stubborn-child")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("element_query", {"locator": {"query": "absent"}, "wait": {"timeout_ms": 60000}}),
        ("pointer_drag", {"from": {"x": 1, "y": 1}, "to": {"x": 9, "y": 9}, "dwell_ms": 60000}),
    ],
)
def test_an_exit_interrupts_a_call_that_waits(
    tool: str, arguments: dict[str, object], before: set[str]
) -> None:
    with Server() as server:
        server.session_start()
        server.send_call(tool, **arguments)
        time.sleep(0.5)
        started = time.monotonic()
        assert SERIALIZED in server.leave(signal.SIGTERM)
        assert time.monotonic() - started < 5
        assert_nothing_left(before)


def test_an_exit_does_not_wait_for_a_kwin_that_hangs(before: set[str]) -> None:
    with Server() as server:
        server.session_start()
        kwin = group(supervisor(server.process.pid))["kwin_wayland"]
        wait = {"timeout_ms": 60000}
        server.send_call("element_query", locator={"query": "absent"}, wait=wait)
        time.sleep(0.5)
        os.kill(kwin, signal.SIGSTOP)
        server.leave()
        assert_nothing_left(before)


def test_no_app_of_a_burst_outlives_the_server(before: set[str]) -> None:
    """Every app is either never started or stopped, wherever in the burst the exit falls."""
    with Server() as server:
        server.session_start()
        for _ in range(100):
            server.send_call("app_launch", command="bash -c 'exec -a burst-app sleep 600'")
        wait_until(lambda: tagged("burst-app"), "no app started")
        server.leave()
        wait_until(lambda: not tagged("burst-app"), "an app is left")
        assert_nothing_left(before)


# Every app takes most of the 3 s that all of them get together after SIGTERM.
SLOW_APPS = 4
VERY_SLOW_APP = "bash -c 'trap \"sleep 2.3; exit\" TERM; sleep infinity & wait'"


@pytest.fixture
def live() -> Iterator[LiveKWin]:
    with live_kwin() as live, switch_off_after(live.dbus_address):
        yield live


@pytest.mark.parametrize("busy", [False, True], ids=["free", "busy"])
def test_an_exit_leaves_the_desktop_as_it_was(busy: bool, live: LiveKWin) -> None:
    before = traces(live.process.pid)
    with Server() as server:
        info = server.session_connect(
            live.dbus_address, live.wayland_display, enable_accessibility=True
        )
        assert info.accessibility == "switched_on"
        apps = [server.app_launch(VERY_SLOW_APP).pid for _ in range(SLOW_APPS)]
        if busy:
            server.send_long_call()
        else:
            # Its helper process has to end as well.
            wait = {"timeout_ms": 60000}
            server.send_call("element_query", locator={"query": "absent"}, wait=wait)
            time.sleep(0.5)
        assert (REGISTRY if busy else SERIALIZED) in server.leave()
        assert not [pid for pid in apps if group(pid)]
        assert not accessibility_switch(live.dbus_address)
        assert_nothing_left(before, live.process.pid)
    assert live.process.poll() is None and live.socket_path.is_socket()


@pytest.mark.qa("QA-SES-022")
def test_a_killed_server_leaves_its_session_to_the_user(before: set[str]) -> None:
    """The documented limit: nothing cleans up, and a later session touches none of it."""
    groups: list[int] = []
    try:
        with Server() as server:
            artifacts = Path(server.session_start().artifacts_dir)
            leader = supervisor(server.process.pid)
            app = server.app_launch("sleep 600")
            groups += [leader, app.pid]
            server.process.kill()
            server.process.wait()
        left = traces(leader) - before
        with Server() as server:
            assert Path(server.session_start().artifacts_dir) != artifacts
            server.leave()
        assert traces(leader) - before == left
        assert "kwin_wayland" in group(leader) and group(app.pid)
        assert Path(app.log_path).is_file()
    finally:
        for pgid in groups:
            os.killpg(pgid, signal.SIGKILL)
        wait_until(lambda: not any(map(group, groups)), "a killed process is left")
        for path in map(Path, traces() - before):
            if path.is_dir():
                if mount_type(path / "doc"):
                    subprocess.run(["fusermount3", "-u", "-z", path / "doc"], check=False)
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)


def test_children_do_not_hold_a_pipe_of_the_client(tmp_path: Path) -> None:
    """A client that waits for the end of a pipe it left open must not wait for the children."""
    pipe = tmp_path / "left-open"
    os.mkfifo(pipe)

    def holders() -> set[int]:
        found = set()
        for process in processes():
            with contextlib.suppress(OSError):
                descriptors = Path(f"/proc/{process.pid}/fd").iterdir()
                if any(os.readlink(descriptor) == str(pipe) for descriptor in descriptors):
                    found.add(process.pid)
        return found

    script = f"exec 9<>{shlex.quote(str(pipe))}; exec {BINARY} mcp"
    with Server("bash", "-c", script) as server:
        server.session_start(enable_clipboard=True)
        server.app_launch("sleep 600")
        server.clipboard_write("kept")
        assert holders() == {server.process.pid}


# -- The interactive prompt ------------------------------------------------------------------


@contextlib.contextmanager
def _repl() -> Generator[subprocess.Popen[str]]:
    pipe = subprocess.PIPE
    repl = subprocess.Popen([BINARY, "repl"], stdin=pipe, stdout=pipe, stderr=pipe, text=True)
    try:
        yield repl
    finally:
        repl.terminate()
        repl.communicate(timeout=20)


def _type(repl: subprocess.Popen[str], *lines: str) -> None:
    assert repl.stdin is not None
    repl.stdin.write("".join(f"{line}\n" for line in lines))
    repl.stdin.flush()


@pytest.mark.parametrize("ready", [True, False], ids=["session", "start"])
def test_a_signal_ends_the_prompt_and_its_session(
    ready: bool, before: set[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not ready:
        _stubborn_kwin(tmp_path, monkeypatch)
    with _repl() as repl:
        _type(repl, "session_start", "app_launch command='bash -c \"exec -a repl-app sleep 600\"'")
        tag = "repl-app" if ready else "stubborn-child"
        wait_until(lambda: tagged(tag), "nothing started")
        repl.send_signal(signal.SIGTERM)
        assert repl.wait(20) == 0
        assert not tagged(tag)
        assert_nothing_left(before)


@pytest.mark.qa("QA-CLI-005")
def test_a_signal_during_a_stop_cannot_skip_an_app(live: LiveKWin) -> None:
    before = traces(live.process.pid)
    with _repl() as repl:
        _type(
            repl,
            f"session_connect dbus_address={shlex.quote(live.dbus_address)} "
            f"wayland_display={live.wayland_display}",
            f"app_launch command={shlex.quote(SLOW_APP)}",
            *["app_launch command='bash -c \"exec -a repl-app sleep 600\"'"] * 3,
            "session_stop",
        )
        # The apps that end at once are gone, so the stop waits for the slow one.
        wait_until(lambda: len(tagged("repl-app")) == 3, "the apps did not start")
        wait_until(lambda: not tagged("repl-app"), "the stop did not begin")
        for _ in range(20):
            with contextlib.suppress(ProcessLookupError):
                repl.send_signal(signal.SIGTERM)
            time.sleep(0.02)
        assert repl.wait(20) == 0
        assert_nothing_left(before, live.process.pid)
        assert not [p for p in processes() if "sleep 0.7" in " ".join(p.argv)]
    assert live.process.poll() is None
