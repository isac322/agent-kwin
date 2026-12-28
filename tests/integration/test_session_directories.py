"""The directories of a session: which of them are kept, and what cannot be deleted.

``session.rs`` tests every combination of ``home`` and ``retention``, ``remove.rs`` the removal.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _suite_policy import require_or_skip
from host_desktop import wait_until
from session_harness import live_kwin
from session_support import Server, app_env, assert_nothing_left, traces

from driver._binary import BINARY
from driver.models import Locator, Retention, Wait

if TYPE_CHECKING:
    from collections.abc import Iterator

    from driver.core import AutomationEngine

not_as_root = pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")


@pytest.mark.qa("QA-SES-002")
@pytest.mark.qa("QA-SES-017")
def test_a_session_keeps_the_directories_it_is_told_to(engine: AutomationEngine) -> None:
    before = traces()
    kept = Retention(artifacts=True, home=True)
    info = engine.session_start(home="isolated", retention=kept)
    assert info.home_dir is not None and info.retention == kept
    home, artifacts = Path(info.home_dir), Path(info.artifacts_dir)
    try:
        env = app_env(engine)
        directories = {
            "HOME": home,
            "XDG_CONFIG_HOME": home / ".config",
            "XDG_DATA_HOME": home / ".local/share",
            "XDG_STATE_HOME": home / ".local/state",
            "XDG_CACHE_HOME": home / ".cache",
        }
        assert {name: Path(env[name]) for name in directories} == directories
        assert all(path.is_dir() for path in directories.values())
        assert "Enabled=false" in (home / ".config/kwalletrc").read_text()

        stopped = engine.session_stop()
        assert (stopped.kept.home_dir, stopped.kept.artifacts_dir) == (str(home), str(artifacts))
        assert home.is_dir()
        assert list(artifacts.glob("app_env_*.log")), "the app logs are gone"
    finally:
        shutil.rmtree(home)
        shutil.rmtree(artifacts, ignore_errors=True)

    info = engine.session_start(home="isolated")
    engine.app_launch("true")
    assert engine.session_stop().kept.model_dump() == {"artifacts_dir": None, "home_dir": None}
    assert_nothing_left(before)


@pytest.mark.qa("QA-SES-015")
def test_a_connection_keeps_its_artifacts_if_told_to(engine: AutomationEngine) -> None:
    with live_kwin() as live:
        info = engine.session_connect(
            dbus_address=live.dbus_address,
            wayland_display=live.wayland_display,
            retention=Retention(artifacts=True),
        )
        log = Path(engine.app_launch("true").log_path)
        assert engine.session_stop().kept.artifacts_dir == info.artifacts_dir
        assert log.is_file() and log.parent == Path(info.artifacts_dir)
        shutil.rmtree(log.parent)


@not_as_root
def test_what_cannot_be_deleted_is_named_and_tried_again(tmp_path: Path) -> None:
    before = traces()
    try:
        with Server(env={**os.environ, "TMPDIR": str(tmp_path)}) as server:
            info = server.session_start(home="isolated")
            assert info.home_dir is not None
            # As Go does with its module cache. This alone keeps nothing.
            script = 'mkdir -p "$HOME/locked/inner"; chmod 0 "$HOME/locked"; exec sleep 600'
            server.app_launch(f"sh -c {shlex.quote(script)}")
            locked = Path(info.home_dir) / "locked"
            wait_until(lambda: locked.is_dir() and not os.access(locked, os.R_OK), "not locked")
            # Nothing can be deleted from a read-only directory, which is not the session's.
            tmp_path.chmod(0o555)
            warnings = server.session_stop().warnings
            for path, warning in zip((info.home_dir, info.artifacts_dir), warnings, strict=True):
                assert warning.startswith(f"Cannot remove all of {path}: ")
                assert list(Path(path).iterdir()) == []
            assert_nothing_left(before)
            tmp_path.chmod(0o755)
            assert "Cannot remove" not in server.leave()
            assert list(tmp_path.iterdir()) == []
    finally:
        tmp_path.chmod(0o755)


# -- Mounts ------------------------------------------------------------------------------

AS_ROOT_OF_A_NAMESPACE = ("unshare", "--user", "--map-root-user", "--mount")


@pytest.fixture
def mounts() -> None:
    """The server can run where its applications may mount."""
    probe = [*AS_ROOT_OF_A_NAMESPACE, "mount", "-t", "tmpfs", "none", "/mnt"]
    done = subprocess.run(probe, capture_output=True, text=True, check=False)
    if done.returncode:
        reason = f"container limit: no mount namespace ({done.stderr.strip()})"
        require_or_skip("mount-namespace", reason, os.environ)


@pytest.fixture
def outside(tmp_path: Path) -> Iterator[Path]:
    """A directory of the user that no session owns."""
    path = tmp_path / "outside dir"
    path.mkdir()
    (path / "file").write_text("keep")
    yield path
    assert (path / "file").read_text() == "keep"


@pytest.mark.usefixtures("mounts")
def test_nothing_behind_a_mount_is_deleted(outside: Path) -> None:
    home = Path()
    try:
        with Server(*AS_ROOT_OF_A_NAMESPACE, BINARY, "mcp") as server:
            info = server.session_start(home="isolated")
            assert info.home_dir is not None
            home = Path(info.home_dir)
            # /tmp is one filesystem, so the device number does not give the mount away.
            assert home.stat().st_dev == outside.stat().st_dev
            # The blank in the name is escaped in the mount table.
            target = '"$HOME/a mount"'
            script = f"mkdir {target} && mount --bind {shlex.quote(str(outside))} {target} "
            script += '&& touch "$HOME/ready"; exec sleep 600'
            server.app_launch(f"sh -c {shlex.quote(script)}")
            wait_until((home / "ready").exists, "the app could not mount")

            (warning,) = server.session_stop().warnings
            assert str(home) in warning and f"'{home}/a mount' is a mount point" in warning
            assert not Path(info.artifacts_dir).exists()
            stderr = server.leave()
            assert f"agent-kwin: Cannot remove {home}: '{home}/a mount' is a mount" in stderr
    finally:
        # The mount went with the namespace.
        shutil.rmtree(home, ignore_errors=True)


@pytest.mark.usefixtures("mounts")
def test_a_session_outlives_a_full_temporary_directory(tmp_path: Path) -> None:
    quoted = shlex.quote(str(tmp_path))
    script = f"mount -t tmpfs -o size=4m none {quoted} && TMPDIR={quoted} exec {BINARY} mcp"
    with Server(*AS_ROOT_OF_A_NAMESPACE, "sh", "-c", script) as server:
        server.session_start()
        server.app_launch("sh -c 'cat /dev/zero > \"$TMPDIR/fill\"; echo full'")
        wait_until(lambda: not server.session_info().apps[0].running, "the directory is not full")
        assert server.window_list().windows == []
        assert server.desktop_list().desktops


@pytest.mark.usefixtures("mounts")
def test_a_session_needs_no_configured_runtime_directory() -> None:
    script = "mount -t tmpfs none /run && mkdir -p -m 700 /run/user/0 && exec "
    command = (*AS_ROOT_OF_A_NAMESPACE, "env", "--unset=XDG_RUNTIME_DIR")
    with Server(*command, "sh", "-c", f"{script}{BINARY} mcp") as server:
        server.session_start()
        server.app_launch("kcalc")
        wait = Wait(timeout_ms=15000)
        found = server.element_query(locator=Locator(app="kcalc"), wait=wait).wait
        assert found is not None and found.satisfied
        assert server.wayland_list().globals
        assert server.session_stop().warnings == []
