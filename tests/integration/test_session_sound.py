"""A virtual session has a sound server of its own, or none, but never the host's.

``tests/e2e/test_distro_sound.py`` plays through every sound system.
"""

from __future__ import annotations

import os
import shlex
import shutil
import wave
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from host_desktop import RUNTIME, HostSound, pactl, service_dir, wait_until
from session_support import exit_code, group, install_program, supervisor

if TYPE_CHECKING:
    from collections.abc import Iterator

    from driver.core import AutomationEngine
    from driver.models import SessionInfo

SERVERS = {"pipewire", "wireplumber", "pipewire-pulse"}
CORE_LOST = "sound and screencasts are no longer available in this session: "
PULSE_LOST = "sound is no longer available to PulseAudio apps in this session: "


@pytest.fixture
def host(tmp_path: Path) -> Iterator[HostSound]:
    sound = HostSound(tmp_path / "host-state")
    try:
        yield sound
    finally:
        sound.close()


@pytest.fixture
def silence(tmp_path: Path) -> Path:
    """Half a second of it."""
    path = tmp_path / "silence.wav"
    with wave.open(str(path), "wb") as file:
        file.setparams((1, 2, 48000, 0, "NONE", ""))
        file.writeframes(bytes(48000))
    return path


def _servers(engine: AutomationEngine) -> set[str]:
    assert engine._server is not None
    return SERVERS & group(supervisor(engine._server.pid)).keys()


def _pulse(info: SessionInfo) -> str:
    return f"unix:{service_dir(info.wayland_socket)}/pulse/native"


def _plays(engine: AutomationEngine, player: str, sound: Path) -> bool:
    return exit_code(engine, engine.app_launch(f"{player} {sound}")) == 0


def test_a_volume_change_stays_in_the_session(host: HostSound, engine: AutomationEngine) -> None:
    before = host.pactl("get-sink-volume", "speakers")
    info = engine.session_start()
    # PipeWire 1.4 ignores the volume of a sink that never played.
    playing = engine.app_launch("paplay --raw /dev/zero")
    streams = ("list", "short", "sink-inputs")
    wait_until(lambda: pactl(_pulse(info), *streams), "the app does not play")
    change = engine.app_launch("pactl set-sink-volume @DEFAULT_SINK@ 33%")
    assert exit_code(engine, change) == 0
    volume = ("get-sink-volume", "agent-kwin")
    wait_until(lambda: "33%" in pactl(_pulse(info), *volume), "the volume did not change")
    # No hardware, no microphone: the monitor of the only sink is the only source.
    for kind in ("sinks", "sources"):
        assert len(pactl(_pulse(info), "list", "short", kind).splitlines()) == 1
    # Only a caller that says so reaches the host.
    engine.app_launch(
        "paplay --raw /dev/zero", env={"PULSE_SERVER": f"unix:{RUNTIME}/pulse/native"}
    )
    wait_until(host.streams, "the environment of app_launch was ignored")
    assert next(a for a in engine.session_info().apps if a.pid == playing.pid).running
    engine.session_stop()
    assert host.pactl("get-sink-volume", "speakers") == before


def test_without_pipewire_apps_fail_instead_of_playing_on_the_host(
    host: HostSound,
    engine: AutomationEngine,
    silence: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    programs = tmp_path / "programs"
    programs.mkdir()
    for directory in os.environ["PATH"].split(":"):
        for program in Path(directory).glob("*"):
            if program.name != "pipewire" and not (programs / program.name).is_symlink():
                (programs / program.name).symlink_to(program)
    monkeypatch.setenv("PATH", str(programs))
    (warning,) = engine.session_start().warnings
    unavailable = "sound and screencasts are unavailable in this session: pipewire not found; "
    assert warning.startswith(unavailable)
    assert _servers(engine) == set()
    for player in ("pw-play", "paplay", "aplay"):
        assert not _plays(engine, player, silence), player
    assert host.saved() == "", "an app played on the host"


def test_without_pipewire_pulse_the_rest_works(
    engine: AutomationEngine, silence: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_program(tmp_path, monkeypatch, "pipewire-pulse", "exit 1\n")
    (warning,) = engine.session_start().warnings
    unavailable = "sound is unavailable to PulseAudio apps in this session: "
    assert warning == f"{unavailable}pipewire-pulse exited during startup"
    assert not _plays(engine, "paplay", silence)
    assert _plays(engine, "pw-play", silence)


@pytest.mark.slow
def test_a_server_that_hangs_does_not_hold_the_start(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waits for the 10 s that all servers get."""
    install_program(tmp_path, monkeypatch, "wireplumber", "exec sleep infinity\n")
    warning = "sound and screencasts are unavailable in this session: timed out"
    assert engine.session_start().warnings == [warning]
    assert _servers(engine) == set()


@pytest.mark.parametrize(
    ("victim", "lost", "left"),
    [("pipewire-pulse", PULSE_LOST, SERVERS - {"pipewire-pulse"}), ("pipewire", CORE_LOST, set())],
    ids=["pipewire-pulse", "pipewire"],
)
def test_a_server_that_dies_later_is_reported(
    victim: str, lost: str, left: set[str], engine: AutomationEngine, silence: Path
) -> None:
    assert engine.session_start().warnings == []
    assert _servers(engine) == SERVERS
    assert engine._server is not None
    os.kill(group(supervisor(engine._server.pid))[victim], 9)

    def warnings() -> list[str]:
        session = engine.session_info().session
        assert session is not None, "the session ended with its sound"
        return session.warnings

    wait_until(warnings, "the loss was not reported")
    (warning,) = warnings()
    assert warning.startswith(lost)
    wait_until(lambda: _servers(engine) == left, "a server that is of no use still runs")
    assert not _plays(engine, "paplay", silence)


def test_a_server_that_dies_before_kwin_is_ready_is_reported(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the last server's socket appeared, WirePlumber dies, and only then KWin starts."""
    died = shlex.quote(str(tmp_path / "died"))
    ready = 'while [ ! -e "$XDG_RUNTIME_DIR/pulse/native" ]; do sleep 0.05; done'
    victim = (
        f'{shutil.which("wireplumber")} "$@" &\n{ready}\nsleep 0.3; kill $!; wait $!\ntouch {died}'
    )
    kwin = f'while [ ! -e {died} ]; do sleep 0.05; done\nexec {shutil.which("kwin_wayland")} "$@"'
    install_program(tmp_path, monkeypatch, "wireplumber", f"{victim}\n")
    install_program(tmp_path, monkeypatch, "kwin_wayland", f"{kwin}\n")
    (warning,) = engine.session_start().warnings
    assert warning.startswith(CORE_LOST)
    assert _servers(engine) == set()
    session = engine.session_info().session
    assert session is not None and session.warnings == [warning], "one loss is reported once"


def test_everything_works_below_a_long_runtime_directory(
    engine: AutomationEngine, silence: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The path of every socket must fit in 107 bytes, and in 99 for a D-Bus daemon."""
    runtime = RUNTIME / ("r" * (78 - len(f"{RUNTIME}/")))
    runtime.mkdir(mode=0o700)
    try:
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
        assert engine.session_start().warnings == []
        assert _plays(engine, "paplay", silence)
        assert engine.element_query(max_depth=1).elements
        engine.session_stop()
        # These belong to the host, as below /run/user.
        assert {path.name for path in runtime.iterdir()} <= {"dbus-1", "dconf", ".flatpak", "app"}
    finally:
        shutil.rmtree(runtime)
