"""The services of a virtual session leave the host's portals and files alone.

A document portal mounts a FUSE filesystem at ``$XDG_RUNTIME_DIR/doc``. A second instance next
to the host's takes the mount over or fails. ``tests/e2e/test_distro_session.py`` runs both.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import service_probe
from _asserts import wait_until
from _suite_policy import HOST_FUSE_SKIP_PREFIX, require_or_skip
from host_desktop import (
    DOCUMENTS,
    RUNTIME,
    HostDesktop,
    connect,
    interface,
    mount_type,
    service_dir,
)
from session_support import Server, app_env, group, prepend_data_dir, supervisor

if TYPE_CHECKING:
    from collections.abc import Iterator

    from driver.core import AutomationEngine
    from driver.models import SessionInfo


@pytest.fixture
def host(tmp_path: Path) -> Iterator[HostDesktop]:
    """The user's desktop with a document portal that runs."""
    if not os.access("/dev/fuse", os.R_OK | os.W_OK):
        require_or_skip("fuse", f"{HOST_FUSE_SKIP_PREFIX}: no /dev/fuse", os.environ)
    desktop = HostDesktop(tmp_path)
    try:
        interface(desktop.bus, DOCUMENTS).GetMountPoint()
        portal = desktop.portal_pid()
        yield desktop
        assert desktop.portal_pid() == portal and mount_type(RUNTIME / "doc") == "fuse.portal"
    finally:
        desktop.close()


def _session_mount(info: SessionInfo) -> Path:
    """What an app of the session gets from the document portal, which this starts."""
    portal = interface(connect(info.dbus_address), DOCUMENTS)
    mount = Path(bytes(portal.GetMountPoint()).rstrip(b"\0").decode())
    assert mount == service_dir(info.wayland_socket) / "doc"
    assert mount_type(mount) == "fuse.portal"
    return mount


@pytest.mark.usefixtures("host")
def test_the_exit_unmounts_what_a_killed_session_left() -> None:
    with Server() as server, Server() as other:
        first, second = server.session_start(), other.session_start()
        mounts = [_session_mount(first), _session_mount(second)]
        os.kill(supervisor(server.process.pid), signal.SIGKILL)
        server.leave(signal.SIGTERM)
        assert [mount_type(mount) for mount in mounts] == ["", "fuse.portal"]
        assert not service_dir(first.wayland_socket).exists()


@pytest.mark.usefixtures("host")
def test_a_stop_does_not_follow_a_replaced_service_directory(
    engine: AutomationEngine, tmp_path: Path
) -> None:
    services = service_dir(engine.session_start().wayland_socket)
    assert engine._server is not None
    leader = supervisor(engine._server.pid)
    # Killed, because the session's own portal would unmount through the symlink as it exits.
    os.killpg(leader, signal.SIGKILL)
    wait_until(lambda: not group(leader), "the session survived")
    # Its mount can go by itself at any moment now.
    subprocess.run(["fusermount3", "-u", "-z", services / "doc"], check=False)
    assert not mount_type(services / "doc")
    services.rename(tmp_path / "moved")
    services.symlink_to(RUNTIME)
    engine.session_stop()
    assert not services.is_symlink()


def test_a_portal_config_that_hangs_its_reader_does_not_hold_the_start(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As on a dead network mount. The Background portal must be off all the same."""
    config = tmp_path / "xdg-desktop-portal/kde-portals.conf"
    config.parent.mkdir()
    os.mkfifo(config)
    prepend_data_dir(monkeypatch, tmp_path)
    info = engine.session_start(home="isolated")
    assert info.home_dir is not None
    written = Path(info.home_dir) / ".config/xdg-desktop-portal/portals.conf"
    assert written.read_text() == "[preferred]\norg.freedesktop.impl.portal.Background=none\n"


def test_only_activated_services_get_private_directories(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, activatable = tmp_path / "service.json", tmp_path / "dbus-1/services"
    activatable.mkdir(parents=True)
    command = shlex.join([sys.executable, service_probe.__file__, str(out)])
    service = f"[D-BUS Service]\nName={service_probe.NAME}\nExec={command}\n"
    (activatable / f"{service_probe.NAME}.service").write_text(service)
    prepend_data_dir(monkeypatch, tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    info = engine.session_start()
    connect(info.dbus_address).start_service_by_name(service_probe.NAME)
    wait_until(out.exists, "the activated service did not report")
    report = json.loads(out.read_text())
    assert report["wayland"] == 0, "an activated service cannot reach the compositor"

    private, env, app = service_dir(info.wayland_socket), report["env"], app_env(engine)
    assert private.stat().st_mode & 0o777 == 0o700
    assert env["WAYLAND_DISPLAY"] == str(RUNTIME / info.wayland_socket)
    assert (env["XDG_RUNTIME_DIR"], app["XDG_RUNTIME_DIR"]) == (str(private), str(RUNTIME))
    directories = (env["XDG_DATA_HOME"], app["XDG_DATA_HOME"])
    assert directories == (str(private / "data"), str(tmp_path / "home"))
    # One sound server for all of them.
    for name in ("PIPEWIRE_REMOTE", "PULSE_SERVER"):
        assert env[name] == app[name] and str(private) in env[name]
