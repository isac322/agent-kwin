"""Sessions on the KWin, AT-SPI, portals, D-Bus services and Xwayland of the distribution."""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _asserts import wait_until
from _suite_policy import HOST_FUSE_SKIP_PREFIX, require_or_skip
from elements_support import wait_for
from host_desktop import (
    DOCUMENTS,
    PERMISSIONS,
    RUNTIME,
    HostDesktop,
    connect,
    export_document,
    interface,
    mount_type,
    owner_pid,
    service_dir,
)
from kwin_oracle import KWinOracle
from session_harness import live_kwin
from session_support import (
    A11Y_BUS,
    DIRECT_START,
    accessibility_switch,
    assert_nothing_left,
    deny_activation,
    exit_code,
    group,
    is_gone,
    prepend_data_dir,
    switch_off_after,
    traces,
)

from driver.models import ElementPoint, Locator, PartialRect, ScreenSize, WindowSelector

if TYPE_CHECKING:
    from collections.abc import Iterator

    from driver.core import AutomationEngine
    from driver.models import SessionInfo

KWRITE = WindowSelector(app_id="kwrite")


def _stop(engine: AutomationEngine) -> None:
    assert engine.session_stop().warnings == []


@pytest.mark.qa("QA-SES-001")
def test_a_session_starts_whole_and_leaves_nothing(engine: AutomationEngine) -> None:
    before = traces()
    info = engine.session_start(screen_width=1280, screen_height=800)
    # Neither the accessibility bus nor a sound server is missing.
    assert info.warnings == []
    assert (info.accessibility, info.input_backend) == ("on", "eis")
    assert info.screen == ScreenSize(width=1280, height=800)
    screen = "var g = workspace.screens[0].geometry; report([g.width, g.height]);"
    assert KWinOracle(info.dbus_address).run(screen) == [1280, 800]
    assert (RUNTIME / info.wayland_socket).is_socket()
    # Qt apps join the accessibility bus only if it is there when they start.
    assert owner_pid(connect(info.dbus_address), A11Y_BUS) is not None
    kcalc = engine.app_launch("kcalc")
    wait_for(engine, Locator(app="kcalc"))

    _stop(engine)
    assert group(kcalc.pid) == {}
    assert_nothing_left(before)


@pytest.mark.qa("QA-SES-009")
@pytest.mark.qa("QA-SES-018")
def test_connecting_to_a_desktop_changes_nothing_for_good(engine: AutomationEngine) -> None:
    with live_kwin() as live, switch_off_after(live.dbus_address):
        info = engine.session_connect(
            dbus_address=live.dbus_address,
            wayland_display=live.wayland_display,
            enable_accessibility=True,
        )
        assert (info.kind, info.input_backend, info.clipboard) == ("live", "eis", True)
        assert info.accessibility == "switched_on"
        assert accessibility_switch(live.dbus_address)
        kcalc = engine.app_launch("kcalc")
        windows = live.wait_for_windows(lambda found: any(w.pid == kcalc.pid for w in found))
        assert {w.id for w in engine.window_list().windows} == {w.id for w in windows}

        _stop(engine)
        assert group(kcalc.pid) == {}
        assert not accessibility_switch(live.dbus_address)
        assert live.process.poll() is None and live.socket_path.is_socket()


@pytest.mark.qa("QA-SES-026")
def test_the_accessibility_bus_starts_without_dbus_activation(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From the service files of the distribution, wherever they say the programs are."""
    deny_activation(tmp_path, monkeypatch)
    monkeypatch.setenv(DIRECT_START, "1")
    before = traces()
    (warning,) = engine.session_start().warnings
    assert warning.startswith("AT-SPI bus activation failed (")
    assert warning.endswith("started the accessibility bus and registry directly instead")
    engine.app_launch("kcalc")
    wait_for(engine, Locator(app="kcalc"))
    _stop(engine)
    assert_nothing_left(before)


def _xprop(info: SessionInfo, name: str, key: Path) -> str:
    assert info.x11_display is not None
    env = os.environ | {"DISPLAY": info.x11_display, "XAUTHORITY": str(key)}
    command = ["xprop", "-root", name]
    done = subprocess.run(command, env=env, capture_output=True, text=True, timeout=20)
    return done.stdout + done.stderr


def test_an_x11_app_works_like_any_other(engine: AutomationEngine, tmp_path: Path) -> None:
    before = traces()
    document = tmp_path / "note.txt"
    document.write_text("from X11")
    info = engine.session_start(enable_xwayland=True, enable_clipboard=True)
    assert info.warnings == []
    engine.app_launch(f"kwrite {document}", env={"QT_QPA_PLATFORM": "xcb"})
    wait_for(engine, Locator(app="kwrite"))
    key = service_dir(info.wayland_socket) / "xauthority"
    assert "window id # 0x" in _xprop(info, "_NET_CLIENT_LIST", key), "kwrite is no X11 client"
    assert "unable to open display" in _xprop(info, "_NET_CLIENT_LIST", Path("/nonexistent"))
    (window,) = engine.window_list(filter=KWRITE).windows
    assert window.active and window.caption.startswith("note.txt")
    engine.window_place(KWRITE, frame=PartialRect(x=40, y=60))

    engine.keyboard_press("ctrl+a")
    engine.keyboard_press("ctrl+c")
    wait_until(lambda: engine.clipboard_read().text == "from X11", "nothing copied from X11")
    engine.clipboard_write("to X11 ")
    engine.keyboard_press("ctrl+v")
    engine.keyboard_type("한글", method="unicode")
    # Elements report where they are, also after the move, and a click there arrives.
    save = Locator(app="kwrite", query="Save", role="button")
    button = next(e for e in engine.element_query(locator=save).elements if e.name == "Save")
    assert button.ref is not None
    engine.pointer_click(ElementPoint(ref=button.ref))
    # As bytes: kwrite may be in the middle of writing them.
    text = "to X11 한글".encode()
    wait_until(lambda: document.read_bytes().strip() == text, "the text did not arrive")

    engine.window_close(KWRITE)
    wait_until(lambda: not engine.window_list(filter=KWRITE).windows, "kwrite did not close")
    _stop(engine)
    assert_nothing_left(before)


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[HostDesktop]:
    """The user's desktop with a document portal that runs."""
    if not os.access("/dev/fuse", os.R_OK | os.W_OK):
        require_or_skip("fuse", f"{HOST_FUSE_SKIP_PREFIX}: no /dev/fuse", os.environ)
    data_home = tmp_path / "share"
    data_home.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    desktop = HostDesktop(data_home)
    try:
        interface(desktop.bus, DOCUMENTS).GetMountPoint()
        assert mount_type(RUNTIME / "doc") == "fuse.portal"
        yield desktop
    finally:
        desktop.close()


def test_the_portals_run_next_to_the_hosts(
    host: HostDesktop, engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours, theirs = tmp_path / "session.txt", tmp_path / "host.txt"
    ours.write_text("session document")
    theirs.write_text("host document")
    exported = RUNTIME / "doc" / export_document(host.bus, theirs) / theirs.name
    host_portal = host.portal_pid()

    def grant(store, entry: str) -> None:
        store.SetPermission("tests", True, entry, "app.x", ["yes"], signature="sbssas")

    grant(interface(host.bus, PERMISSIONS), "host-1")
    database = host.data_home / "flatpak/db/tests"
    wait_until(database.exists, "the host's store did not save")
    # The images have no portal backend of KDE. The portal exports what a backend claims to have.
    portals = tmp_path / "data/xdg-desktop-portal"
    (portals / "portals").mkdir(parents=True)
    names = ("Access", "Account", "Background", "Email")
    claims = "".join(f"org.freedesktop.impl.portal.{name};" for name in names)
    backend = f"[portal]\nDBusName=org.example.NoSuch\nInterfaces={claims}\nUseIn=KDE\n"
    (portals / "portals/tests.portal").write_text(backend)
    preferred = "[preferred]\ndefault=tests\norg.freedesktop.impl.portal.Account=none\n"
    (portals / "kde-portals.conf").write_text(preferred)
    prepend_data_dir(monkeypatch, tmp_path / "data")

    info = engine.session_start()
    bus, services = connect(info.dbus_address), service_dir(info.wayland_socket)
    portal = interface(bus, DOCUMENTS)
    mount = Path(bytes(portal.GetMountPoint()).rstrip(b"\0").decode())
    assert mount == services / "doc" and mount_type(mount) == "fuse.portal"
    document = export_document(bus, ours)
    assert (mount / document / ours.name).read_text() == "session document"

    store = interface(bus, PERMISSIONS)
    grant(store, "session-1")
    assert list(store.List("tests")) == ["session-1"]

    # Flatpak registers a running app here, as the portals see it.
    instance = RUNTIME / ".flatpak/agent-kwin-tests"
    instance.mkdir(parents=True)
    try:
        assert (services / ".flatpak" / instance.name).is_dir()
        desktop = ("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
        introspectable = "org.freedesktop.DBus.Introspectable"
        interfaces = str(
            bus.get_object(*desktop, introspect=False).Introspect(dbus_interface=introspectable)
        )
        assert "org.freedesktop.portal.Email" in interfaces
        # The desktop's own preferences still apply.
        assert "org.freedesktop.portal.Account" not in interfaces
        # It kills Flatpak apps without a window in its compositor, such as those of the host.
        assert "org.freedesktop.portal.Background" not in interfaces

        # Its fusermount3, the child of one of its threads, would unmount when the portal dies.
        pid = owner_pid(bus, DOCUMENTS[0])
        assert pid is not None
        tasks = Path(f"/proc/{pid}/task").iterdir()
        children = [int(c) for task in tasks for c in (task / "children").read_text().split()]
        assert children
        for victim in (*children, pid):
            os.kill(victim, signal.SIGKILL)
        wait_until(lambda: is_gone(pid), "the portal survived")
        assert mount_type(mount) == "fuse.portal", "nothing is left to unmount"

        _stop(engine)
        assert mount_type(mount) == "" and not services.exists()
        assert instance.is_dir(), "the stop deleted what a Flatpak app of the host registered"
    finally:
        instance.rmdir()
    assert host.portal_pid() == host_portal and mount_type(RUNTIME / "doc") == "fuse.portal"
    assert exported.read_text() == "host document"
    assert ours.read_text() == "session document", "the stop deleted a document of the user"
    saved = database.read_bytes()
    assert b"host-1" in saved and b"session-1" not in saved


# No main loop runs, so a change signal cannot help: only dconf's flag shows the new value.
_READER = """
import sys
from gi.repository import Gio
settings = Gio.Settings.new("org.gtk.Settings.FileChooser")
assert "DConf" in type(settings.props.backend).__name__
print(settings.get_boolean("show-hidden"), flush=True)
open(sys.argv[1]).readline()
print(settings.get_boolean("show-hidden"), flush=True)
"""
_WRITER = """
from gi.repository import Gio
Gio.Settings.new("org.gtk.Settings.FileChooser").set_boolean("show-hidden", True)
Gio.Settings.sync()
"""


@pytest.mark.qa("QA-SES-002")
def test_apps_in_an_isolated_home_share_its_settings(
    engine: AutomationEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_config = tmp_path / "host-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(host_config))
    fifo = tmp_path / "go"
    os.mkfifo(fifo)
    info = engine.session_start(home="isolated")
    assert info.home_dir is not None and info.warnings == []

    def python(script: str, *args: str) -> str:
        return shlex.join([sys.executable, "-c", script, *args])

    reader = engine.app_launch(python(_READER, str(fifo)))
    wait_until(lambda: engine.app_log(reader.pid).lines == ["False"], "the reader did not start")
    assert exit_code(engine, engine.app_launch(python(_WRITER))) == 0
    fifo.write_text("\n")
    assert exit_code(engine, reader) == 0
    assert engine.app_log(reader.pid).lines == ["False", "True"]

    home = Path(info.home_dir)
    assert (home / ".config/dconf/user").is_file()
    assert not host_config.exists()
    _stop(engine)
    assert not home.exists()
