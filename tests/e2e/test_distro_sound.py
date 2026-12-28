"""The sound server of a session, on the PipeWire, PulseAudio and ALSA of the distribution."""

from __future__ import annotations

import cmath
import contextlib
import math
import os
import resource
import shlex
import subprocess
import sys
import time
import wave
from array import array
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import screencast_probe
from _suite_policy import SCREENCAST_SKIP_PREFIX, require_or_skip
from host_desktop import RUNTIME, HostSound, pactl, service_dir, wait_until
from session_support import exit_code, group, supervisor

from driver.core import AutomationEngine

if TYPE_CHECKING:
    from collections.abc import Iterator

RATE = 48000
# A tone of its own for every player, so that a recording tells them apart.
PLAYERS = {"pw-play": 440, "paplay": 620, "aplay": 850}
# The default device of a desktop whose ALSA does not lead to a sound server.
HOST_ALSA = 'pcm.default { type file slave.pcm { type null } file "%s" format raw }\n'


def _write_tone(path: Path, frequency: int) -> None:
    samples = (int(6000 * math.sin(math.tau * frequency * n / RATE)) for n in range(2 * RATE))
    with wave.open(str(path), "wb") as file:
        file.setparams((1, 2, RATE, 0, "NONE", ""))
        file.writeframes(array("h", samples).tobytes())


def _loudness(samples: array[int], frequency: int) -> float:
    """The amplitude of one frequency."""
    step = -2j * math.pi * frequency / RATE
    return 2 * abs(sum(s * cmath.exp(step * n) for n, s in enumerate(samples))) / len(samples)


class TestSound:
    @pytest.fixture(scope="class")
    def host(self, tmp_path_factory: pytest.TempPathFactory) -> Iterator[HostSound]:
        """The user's sound server, to which every variable of the environment leads."""
        directory = tmp_path_factory.mktemp("host")
        (directory / "asound.conf").write_text(HOST_ALSA % (directory / "played"))
        (directory / "probe.portal").write_text(screencast_probe.PORTAL_FILE)
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("PULSE_SERVER", f"unix:{RUNTIME}/pulse/native")
            patch.setenv("PULSE_SINK", "speakers")
            patch.setenv("PIPEWIRE_REMOTE", str(RUNTIME / "pipewire-0"))
            patch.setenv("ALSA_CONFIG_PATH", str(directory / "asound.conf"))
            patch.setenv("ALSA_CARD", "0")
            patch.setenv("XDG_DESKTOP_PORTAL_DIR", str(directory))
            sound = HostSound(directory / "state")
            try:
                yield sound
            finally:
                sound.close()

    @pytest.fixture(scope="class")
    def session(self, host: HostSound) -> Iterator[AutomationEngine]:
        engine = AutomationEngine()
        try:
            assert engine.session_start().warnings == []
            yield engine
        finally:
            engine.session_stop()
            engine.close()

    def test_apps_play_in_the_session_only(
        self, host: HostSound, session: AutomationEngine, tmp_path: Path
    ) -> None:
        info = session.session_info().session
        assert info is not None
        server = f"unix:{service_dir(info.wayland_socket)}/pulse/native"
        apps = []
        for player, frequency in PLAYERS.items():
            _write_tone(tmp_path / f"{player}.wav", frequency)
        for player in PLAYERS:
            apps.append(session.app_launch(f"{player} {tmp_path / player}.wav"))

        def streams() -> int:
            return len(pactl(server, "list", "short", "sink-inputs").splitlines())

        wait_until(lambda: host.streams() or streams() == len(PLAYERS), "not all apps play")
        assert host.streams() == "", "an app plays on the host"
        recorder = ["parec", f"--server={server}", "-d", "agent-kwin.monitor", "--format=s16le"]
        recorder += [f"--rate={RATE}", "--channels=1", "--latency-msec=50"]
        with subprocess.Popen(recorder, stdout=subprocess.PIPE) as recording:
            assert recording.stdout is not None
            samples = array("h", recording.stdout.read(RATE))
            recording.kill()
        for player, frequency in PLAYERS.items():
            assert _loudness(samples, frequency) > 300, f"{player} is not heard"
        assert [exit_code(session, app) for app in apps] == [0, 0, 0]
        assert not (host.state.parent / "played").exists(), "aplay plays on the host"

    def test_alsa_knows_no_sound_card(self, session: AutomationEngine, tmp_path: Path) -> None:
        """No test machine has a card, so the name must be unknown, not only the card missing."""
        for command, message in (
            (f"arecord -d 1 -D plughw:0 {tmp_path / 'recorded.wav'}", "Unknown PCM plughw:0"),
            ("amixer -D hw:0", "Invalid CTL hw:0"),
        ):
            app = session.app_launch(command)
            assert exit_code(session, app) != 0, command
            log = "\n".join(session.app_log(app.pid).lines)
            assert message in log and "card" not in log, log

    def test_an_app_gets_a_screencast(self, session: AutomationEngine) -> None:
        """KWin streams, the portal connects, the app receives: all on the same server."""
        script = [sys.executable, screencast_probe.__file__]
        backend = session.app_launch(shlex.join([*script, "backend"]))
        ready = "backend ready"
        wait_until(lambda: ready in session.app_log(backend.pid).lines, "no portal backend")
        client = session.app_launch(shlex.join([*script, "client"]))
        code = exit_code(session, client)
        logs = [*session.app_log(client.pid).lines, *session.app_log(backend.pid).lines]
        if code and any(text in line for text in screencast_probe.NO_OPENGL for line in logs):
            require_or_skip("screencast", SCREENCAST_SKIP_PREFIX, os.environ)
        assert code == 0, "\n".join(logs)
        assert "frame received" in logs

    def test_the_kernel_may_not_kill_kwin_for_realtime_use(self, session: AutomationEngine) -> None:
        """Without rtkit, PipeWire 1.4 in KWin sets a limit of 0, with which a busy host kills it.

        PipeWire asks the portal first, so the limit comes a moment after the start.
        """
        assert session._server is not None
        leader = supervisor(session._server.pid)
        kwin = group(leader)["kwin_wayland"]
        born = int(Path(f"/proc/{kwin}/stat").read_text().rpartition(")")[2].split()[19])
        settled = born / os.sysconf("SC_CLK_TCK") + 3
        wait_until(lambda: time.clock_gettime(time.CLOCK_BOOTTIME) > settled, "time stands still")
        members = group(leader)
        assert members["kwin_wayland"] == kwin, "KWin ended"
        for program, pid in members.items():
            with contextlib.suppress(ProcessLookupError):
                assert resource.prlimit(pid, resource.RLIMIT_RTTIME)[1] != 0, program
        assert "libpipewire-module-protocol-native" in Path(f"/proc/{kwin}/maps").read_text()
