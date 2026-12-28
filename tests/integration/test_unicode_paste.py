"""``keyboard_type(method="unicode")``: a transient selection, the paste chord, and what is left.

The interaction probe is the app. Freezing it holds a paste back, so that the transient selection
can be looked at for as long as the test needs.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import signal
import sys
import tempfile
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from input_fakes import VirtualKeyboardCompositor, fake_kwin
from media_support import (
    HINT_MIME,
    SUPPORT,
    TRANSIENT_MIMES,
    WAIT_TIMEOUT_S,
    copy,
    entry_text,
    held,
    held_selection,
    helpers,
    offered_types,
    seed,
    selection,
    wait_for_entry,
    wait_until,
    wl_paste,
)
from probe_session import (
    KEY_KINDS,
    Probe,
    of_kind,
    spawn_probe,
    start_probe_session,
    stop_process,
)
from session_harness import live_kwin

from driver._binary import BINARY
from driver.core import AutomationEngine, EngineError
from driver.models import HeldInput

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator
    from concurrent.futures import Future

    from session_harness import LiveKWin

    from driver.models import KeyboardTypeResult

PASTER = "__clipboard-paste"
OWNER = "__clipboard-owner"
SECRET = "SECRET-45-한글🔑"
PRIOR = "PRIOR-45-유니코드"
MAX_COPY_BYTES = 1024 * 1024
SNAPSHOT_TIMEOUT_S = 3.0
TRANSFER_TIMEOUT_S = 4.0
CALL_TIMEOUT_S = 60.0


def _display(engine: AutomationEngine) -> str:
    info = engine.session_info().session
    assert info is not None
    return info.wayland_socket


@contextlib.contextmanager
def _typing(engine: AutomationEngine, text: str) -> Generator[Future[KeyboardTypeResult]]:
    with ThreadPoolExecutor(max_workers=1) as pool:
        yield pool.submit(engine.keyboard_type, text, "unicode")


def _type(engine: AutomationEngine, text: str) -> None:
    typed = engine.keyboard_type(text, method="unicode")
    assert (typed.route, typed.chars) == ("paste:ctrl+v", len(text)), typed.render()


def _wait_for_offer(display: str) -> None:
    wait_until(lambda: HINT_MIME in offered_types(display), "the transient selection")


@pytest.fixture(scope="class")
def session(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Probe]:
    """Without ``enable_clipboard``, which only the clipboard tools need."""
    engine = AutomationEngine()
    yield start_probe_session(engine, tmp_path_factory.mktemp("probe"))
    engine.session_stop()
    engine.close()


@pytest.fixture
def probe(session: Probe) -> Probe:
    """The probe with an empty, focused entry; the clipboard holds PRIOR."""
    if entry_text(session):
        session.engine.keyboard_press("ctrl+a")
        session.engine.keyboard_press("Delete")
        wait_for_entry(session, "")
    seed(_display(session.engine), PRIOR)
    return session


class TestPaste:
    @pytest.mark.qa("QA-INP-059")
    def test_repeated_pastes_leave_one_owner_and_no_trace_of_the_text(self, probe: Probe) -> None:
        display = _display(probe.engine)
        prior = selection(display)
        mark = probe.mark()
        owners: set[int] = set()
        for count in (1, 2):
            _type(probe.engine, SECRET)
            wait_for_entry(probe, SECRET * count)
            assert selection(display) == prior
            # Only the last call's helper serves the prior selection.
            wait_until(lambda: len(helpers(display, PASTER)) == 1, "one owner")
            [(owner, traces)] = helpers(display, PASTER).items()
            assert owner not in owners
            assert SECRET.encode() not in traces
            owners.add(owner)
        keys = of_kind(probe.settle(since=mark), *KEY_KINDS)
        chord = [
            ("key_press", "Control_L"),
            ("key_press", "v"),
            ("key_release", "v"),
            ("key_release", "Control_L"),
        ]
        assert [(e["kind"], e["key"]) for e in keys] == chord * 2

        seed(display, "replaced")
        wait_until(lambda: not helpers(display, PASTER), "the owner to end after a new copy")

    def test_an_empty_clipboard_stays_empty(self, probe: Probe) -> None:
        display = _display(probe.engine)
        copy(display, "--clear")
        wait_until(lambda: not offered_types(display), "an empty selection")
        _type(probe.engine, SECRET)
        wait_for_entry(probe, SECRET)
        assert offered_types(display) == set()
        wait_until(lambda: not helpers(display, PASTER), "the helper to end")

    @pytest.mark.qa("QA-INP-064")
    def test_the_text_is_offered_as_a_secret_until_the_paste(self, probe: Probe) -> None:
        display = _display(probe.engine)
        prior = selection(display)
        with _typing(probe.engine, SECRET) as call:
            with held(probe.pid):
                _wait_for_offer(display)
                # Reading the text would count as the paste.
                assert offered_types(display) == TRANSIENT_MIMES
                hint = wl_paste(display, "--no-newline", "--type", HINT_MIME)
                assert (hint.returncode, hint.stdout) == (0, b"secret")
                assert not call.done()
            assert call.result(CALL_TIMEOUT_S).route == "paste:ctrl+v"
        wait_for_entry(probe, SECRET)
        assert selection(display) == prior

    def test_a_copy_during_the_paste_is_kept(self, probe: Probe) -> None:
        display = _display(probe.engine)
        with _typing(probe.engine, SECRET) as call:
            with held(probe.pid):
                _wait_for_offer(display)
                seed(display, "the user's own")
                wait_until(lambda: not helpers(display, PASTER), "the helper to notice")
            with pytest.raises(RuntimeError) as failed:
                call.result(CALL_TIMEOUT_S)
        assert str(failed.value) == f"Failed to type unicode: {SECRET!r}"
        assert wl_paste(display, "--no-newline").stdout == b"the user's own"
        assert SECRET not in entry_text(probe)

    @pytest.mark.qa("QA-INP-062")
    def test_the_limit_counts_bytes(self, probe: Probe) -> None:
        display = _display(probe.engine)
        mark = probe.mark()
        too_long = "é" * (MAX_COPY_BYTES // 2 + 1)
        with pytest.raises(RuntimeError) as refused:
            probe.engine.keyboard_type(too_long, method="unicode")
        assert str(refused.value) == f"Failed to type unicode: <{len(too_long)} characters>"
        assert probe.settle(since=mark) == []
        assert wl_paste(display, "--no-newline").stdout == PRIOR.encode()

        _type(probe.engine, "é" * (MAX_COPY_BYTES // 2))
        wait_until(lambda: entry_text(probe).startswith("é" * 1000), "the pasted text")


class TestFailedPaste:
    def test_a_prior_owner_may_be_slow_but_not_stuck(self, probe: Probe) -> None:
        """Nothing is pasted before the prior selection is safe."""
        display = _display(probe.engine)
        with held_selection(display, {"text/plain": PRIOR.encode()}) as owner:
            with _typing(probe.engine, "stuck") as call, held(owner.pid):
                started = time.monotonic()
                with pytest.raises(RuntimeError) as failed:
                    call.result(CALL_TIMEOUT_S)
                assert time.monotonic() - started >= SNAPSHOT_TIMEOUT_S * 0.9
                # KWin answers this without the owner.
                assert offered_types(display) == {"text/plain"}
            assert str(failed.value) == "Failed to type unicode: 'stuck'"
            wait_until(lambda: not helpers(display, PASTER), "the failed helper to end")
            assert entry_text(probe) == ""

            with _typing(probe.engine, SECRET) as call, held(owner.pid):
                wait_until(lambda: bool(helpers(display, PASTER)), "the helper")
                time.sleep(SNAPSHOT_TIMEOUT_S / 2)
                assert not call.done()
        wait_for_entry(probe, SECRET)
        assert selection(display) == {"text/plain": PRIOR.encode()}

    @pytest.mark.qa("QA-INP-063")
    @pytest.mark.qa("QA-INP-065")
    def test_a_paste_that_nobody_reads_fails_and_never_arrives_late(self, probe: Probe) -> None:
        with held(probe.pid):
            started = time.monotonic()
            with pytest.raises(RuntimeError) as failed:
                probe.engine.keyboard_type(SECRET, method="unicode")
            elapsed = time.monotonic() - started
            assert wl_paste(_display(probe.engine), "--no-newline").stdout == PRIOR.encode()
        assert str(failed.value) == f"Failed to type unicode: {SECRET!r}"
        assert TRANSFER_TIMEOUT_S * 0.9 <= elapsed <= TRANSFER_TIMEOUT_S * 3, elapsed
        # The app handles the chord now and gets what was restored. The next keys are untouched.
        wait_for_entry(probe, PRIOR)
        probe.engine.keyboard_type("ok")
        wait_for_entry(probe, PRIOR + "ok")


# ── a helper that misbehaves ──────────────────────────────────────────────

# In place of the paste helper it answers every command but the one of STALL, and logs all. In
# place of the clipboard owner it waits, and then fails or becomes the real one.
_STAND_IN = """
import json, os, sys, time
config = json.load(open({config!r}))
if sys.argv[1:] == ["__clipboard-owner"]:
    time.sleep(config["delay_s"])
    if config["fails"]:
        sys.exit(2)
    os.execv({binary!r}, [{binary!r}, *sys.argv[1:]])
assert sys.argv[1:] == ["__clipboard-paste"]
log = open(config["log"], "a", buffering=1)
stdin = sys.stdin.buffer
answers = {{"COPY": ["READY"], "ARM": ["ARMED", "TRANSFERRED"], "RESTORE": ["RESTORED"]}}
while line := stdin.readline():
    command, *length = line.decode().split()
    log.write(command + "\\n")
    if length:
        stdin.read(int(length[0]))
    if command != config["stall"]:
        for event in answers[command]:
            print(event, flush=True)
"""


class TestStandInHelper:
    """The program runs itself as its helpers; a tracer swaps those for a script."""

    @pytest.fixture(scope="class")
    def config(self, tmp_path_factory: pytest.TempPathFactory) -> Path:
        return tmp_path_factory.mktemp("stand-in") / "config.json"

    @pytest.fixture(scope="class")
    def probe(self, config: Path) -> Iterator[Probe]:
        # The name must be short, see _exec_redirect.py.
        descriptor, name = tempfile.mkstemp(prefix="", dir="/tmp")
        os.close(descriptor)
        stand_in = Path(name)
        stand_in.unlink()
        program = config.with_name("server")
        tracer = SUPPORT / "_exec_redirect.py"
        command = shlex.join([sys.executable, str(tracer), name, BINARY])
        program.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
        program.chmod(0o755)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr("driver.core.BINARY", str(program))
            engine = AutomationEngine()
            probe = start_probe_session(engine, config.parent, enable_clipboard=True)
            # Only now, because the supervisor of the session is a helper as well.
            script = textwrap.dedent(_STAND_IN).format(config=str(config), binary=BINARY)
            stand_in.write_text(f"#!{sys.executable}\n{script}", encoding="utf-8")
            stand_in.chmod(0o755)
            yield probe
            engine.session_stop()
            engine.close()
        stand_in.unlink()

    @pytest.mark.qa("QA-INP-065")
    @pytest.mark.parametrize(
        ("stall", "bound_s", "sent", "keys"),
        [
            pytest.param("COPY", 10.0, ["COPY"], [], marks=pytest.mark.slow),
            ("ARM", 2.0, ["COPY", "ARM", "RESTORE"], []),
            ("RESTORE", 5.0, ["COPY", "ARM", "RESTORE"], ["Control_L", "v"]),
        ],
    )
    def test_a_stalled_phase_fails_the_paste_after_its_bound(
        self,
        config: Path,
        probe: Probe,
        tmp_path: Path,
        stall: str,
        bound_s: float,
        sent: list[str],
        keys: list[str],
    ) -> None:
        """Whatever stalls once the helper owns the text, it is still told to restore."""
        log = tmp_path / "helper.log"
        config.write_text(json.dumps({"stall": stall, "log": str(log)}))
        mark = probe.mark()
        started = time.monotonic()
        with pytest.raises(RuntimeError) as failed:
            probe.engine.keyboard_type("é", method="unicode")
        elapsed = time.monotonic() - started
        assert str(failed.value) == "Failed to type unicode: 'é'"
        assert bound_s * 0.9 <= elapsed <= bound_s * 3, elapsed
        assert log.read_text().split() == sent
        assert [e["key"] for e in of_kind(probe.settle(since=mark), "key_press")] == keys

    @pytest.mark.qa("QA-CLIP-004")
    def test_a_write_reports_what_becomes_of_a_slow_owner(self, config: Path, probe: Probe) -> None:
        display = _display(probe.engine)
        seed(display, PRIOR)
        config.write_text(json.dumps({"delay_s": 0.5, "fails": True}))
        with pytest.raises(RuntimeError) as failed:
            probe.engine.clipboard_write("slow")
        assert str(failed.value) == "Failed to set clipboard: wl-copy exited with status 2"
        assert wl_paste(display, "--no-newline").stdout == PRIOR.encode()

        config.write_text(json.dumps({"delay_s": 0.5, "fails": False}))
        started = time.monotonic()
        probe.engine.clipboard_write("slow")
        assert time.monotonic() - started >= 0.5
        assert wl_paste(display, "--no-newline").stdout == b"slow"


# ── several clients on one desktop ────────────────────────────────────────


def _locks() -> list[str]:
    names = os.listdir(os.environ["XDG_RUNTIME_DIR"])
    return [name for name in names if name.startswith("agent-kwin-paste")]


class TestSharedDesktop:
    @pytest.fixture(scope="class")
    def live(self) -> Iterator[LiveKWin]:
        with live_kwin() as live:
            yield live

    @pytest.fixture
    def probe(self, live: LiveKWin, engine: AutomationEngine, tmp_path: Path) -> Iterator[Probe]:
        engine.session_connect(dbus_address=live.dbus_address, wayland_display=live.wayland_display)
        log = tmp_path / "events.jsonl"
        app = spawn_probe(
            dbus_address=live.dbus_address, wayland_display=live.wayland_display, log_path=log
        )
        try:
            probe = Probe.attach(engine, pid=app.pid, log_path=log, dbus_address=live.dbus_address)
            seed(live.wayland_display, PRIOR)
            yield probe
        finally:
            stop_process(app)

    @pytest.fixture
    def other(self, live: LiveKWin) -> Iterator[AutomationEngine]:
        other = AutomationEngine()
        other.session_connect(dbus_address=live.dbus_address, wayland_display=live.wayland_display)
        yield other
        other.close()

    def test_pastes_at_once_lose_nothing(
        self, live: LiveKWin, probe: Probe, other: AutomationEngine
    ) -> None:
        rounds = 4
        prior = selection(live.wayland_display)

        def paste_all(client: AutomationEngine, letter: str) -> list[str]:
            texts = [f"{letter}{index};" for index in range(rounds)]
            for text in texts:
                _type(client, text)
            return texts

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(paste_all, (probe.engine, other), ("é", "ü"))
        typed = [f"{text};" for text in entry_text(probe).split(";")[:-1]]
        assert [text for text in typed if text[0] == "é"] == first, typed
        assert [text for text in typed if text[0] == "ü"] == second, typed
        assert len(typed) == 2 * rounds, typed
        # They take turns: neither waits until the other has typed everything.
        assert {text[0] for text in typed[:rounds]} == {"é", "ü"}, typed
        assert selection(live.wayland_display) == prior
        assert _locks() == []

    def test_a_waiting_paste_ends_with_its_request_or_its_server(
        self, live: LiveKWin, probe: Probe, other: AutomationEngine
    ) -> None:
        assert probe.engine._server is not None and other._server is not None
        first, second = probe.engine._server.pid, other._server

        def waiting() -> bool:
            return any("-next" in name for name in _locks())

        with _typing(probe.engine, SECRET) as call:
            with held(probe.pid):
                _wait_for_offer(live.wayland_display)
                os.kill(first, signal.SIGSTOP)
            try:
                # Sent by hand: a cancelled request gets no reply.
                params = {
                    "name": "keyboard_type",
                    "arguments": {"text": "cancelled-é", "method": "unicode"},
                }
                other._send(
                    {"jsonrpc": "2.0", "id": "gone", "method": "tools/call", "params": params}
                )
                wait_until(waiting, "the second client to wait")
                other._send(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": "gone"},
                    }
                )
                asked = time.monotonic()
                assert other.session_info().session is not None
                assert time.monotonic() - asked < WAIT_TIMEOUT_S
                assert not waiting()

                with _typing(other, "exited-é") as unanswered:
                    wait_until(waiting, "the second client to wait again")
                    second.send_signal(signal.SIGTERM)
                    second.wait(timeout=WAIT_TIMEOUT_S)
                    with pytest.raises(EngineError):
                        unanswered.result(timeout=WAIT_TIMEOUT_S)
            finally:
                os.kill(first, signal.SIGCONT)
            assert call.result(CALL_TIMEOUT_S).route == "paste:ctrl+v"
        wait_for_entry(probe, SECRET)
        assert _locks() == []

    def test_the_restored_selection_outlives_the_connection(
        self, live: LiveKWin, probe: Probe
    ) -> None:
        display = live.wayland_display
        prior = selection(display)
        _type(probe.engine, SECRET)
        wait_for_entry(probe, SECRET)
        probe.engine.session_stop()
        probe.engine.close()
        assert live.process.poll() is None
        assert selection(display) == prior
        assert len(helpers(display, PASTER)) == 1
        seed(display, "replaced")
        wait_until(lambda: not helpers(display, PASTER), "the owner to end after a new copy")


# ── other routes and a replaced program ───────────────────────────────────


@pytest.mark.qa("QA-INP-039")
@pytest.mark.qa("QA-INP-059")
def test_unicode_through_a_virtual_keyboard(engine: AutomationEngine, tmp_path: Path) -> None:
    """Where a compositor, unlike KWin, has a virtual keyboard, text is typed on that alone.

    The route presses none of the session's keys, so a held ctrl neither matters nor changes.
    """
    # More distinct characters than one keymap page holds, so the keymap is replaced once.
    text = "한글 é\tA\n" + "".join(chr(code) for code in range(0x3041, 0x3041 + 60)) + "é"
    compositor = VirtualKeyboardCompositor(tmp_path / "wayland")
    try:
        with fake_kwin(compositor.display) as kwin:
            engine.session_connect(
                dbus_address=kwin.dbus_address, wayland_display=compositor.display
            )
            engine.keyboard_hold("press", "ctrl")
            kwin.forget()
            typed = engine.keyboard_type(text, method="unicode")
            assert (typed.route, typed.chars) == ("wtype", len(text))
            assert typed.held == HeldInput(keys=["ctrl"])
            assert compositor.typed == text
            assert kwin.events() == []
            engine.keyboard_hold("release", "ctrl")
            engine.session_stop()
    finally:
        compositor.close()


def _deny_accessibility_activation(directory: Path, patch: pytest.MonkeyPatch) -> None:
    """The session bus cannot start the accessibility bus, so the program has to."""
    services = directory / "share/dbus-1/services"
    services.mkdir(parents=True)
    launcher = directory / "denied"
    launcher.write_text("#!/bin/sh\n")
    (services / "org.a11y.Bus.service").write_text(
        f"[D-BUS Service]\nName=org.a11y.Bus\nExec={launcher}\n"
    )
    daemon = shutil.which("dbus-daemon")
    data = f"{directory / 'share'}:/usr/local/share:/usr/share"
    wrapper = directory / "bin/dbus-daemon"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nXDG_DATA_DIRS={data} exec {daemon} "$@"\n')
    wrapper.chmod(0o755)
    patch.setenv("PATH", f"{wrapper.parent}:{os.environ['PATH']}")
    patch.setenv("AGENT_KWIN_ATSPI_DIRECT_START", "1")


def test_a_running_server_survives_an_upgrade_of_its_file(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every helper is the version that runs: supervisor, service lookup, clipboard and paste."""
    program = tmp_path / "agent-kwin"
    shutil.copy2(BINARY, program)
    monkeypatch.setattr("driver.core.BINARY", str(program))
    _deny_accessibility_activation(tmp_path, monkeypatch)
    assert engine.session_info().session is None  # The server runs now.
    program.unlink()
    program.write_text("#!/bin/sh\nexit 9\n")
    program.chmod(0o755)

    probe = start_probe_session(engine, tmp_path, enable_clipboard=True)
    session = engine.session_info().session
    assert session is not None
    [warning] = session.warnings
    assert warning.endswith("started the accessibility bus and registry directly instead")
    engine.clipboard_write("kept")
    [owner] = helpers(session.wayland_socket, OWNER)
    # As a program started by its path, for ps, pkill and the like.
    assert Path(f"/proc/{owner}/comm").read_text() == "agent-kwin\n"
    assert Path(f"/proc/{owner}/cmdline").read_bytes().split(b"\0")[0] == b"agent-kwin"
    _type(engine, SECRET)
    wait_for_entry(probe, SECRET)
    assert engine.clipboard_read().text == "kept"
