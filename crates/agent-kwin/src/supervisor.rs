//! The leader of a virtual session: a private D-Bus daemon, the AT-SPI bus and KWin.
//!
//! Runs as the hidden subcommand `__supervisor` in its own process group and talks to
//! `session.rs` through stdout lines: `DBUS_SESSION_BUS_ADDRESS=...`, `X11=...` with Xwayland, any
//! number of `WARN: ...`, then `SOUND=...` and `READY`, or `FAILED`. Everything else, including the output of its
//! children, goes to stderr, which the session keeps in a file for diagnostics.

use std::collections::BTreeMap;
use std::env;
use std::fs;
use std::io::{self, Write};
use std::os::fd::{AsFd, AsRawFd, BorrowedFd};
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

use rustix::fs::{fstat, ftruncate};
use rustix::io::{FdFlags, fcntl_setfd};
use rustix::pipe::{PipeFlags, pipe_with};
use rustix::process::{Pid, Signal, kill_process};
use signal_hook::consts::{SIGCHLD, SIGHUP, SIGINT, SIGTERM};
use signal_hook::iterator::Signals;
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::net::unix::pipe::Receiver;
use tokio::sync::Notify;
use tokio::time::{sleep, timeout};
use zbus::address::transport::{Transport, Unix, UnixSocket};
use zbus::{Address, Connection, DynamicType, Message, Variant};

use crate::bus::BusError;
use crate::process::{KILL_GRACE, TERM_GRACE, close_descriptors, own_command};
use crate::session::{
    A11Y_BUS_NAME, A11Y_BUS_PATH, A11Y_STATUS_INTERFACE, ATSPI_DIRECT_START_ENV,
    ATSPI_REGISTRY_BUS_NAME,
};
use crate::sound::Sound;
use crate::xdisplay::{self, Display};

/// Begins the name of the runtime directory of the session's services, which the session creates.
/// Three characters follow. The name is that short because the paths of the sockets in it must fit
/// the 108 bytes of `sun_path`, or 99 for libdbus, even below a long `XDG_RUNTIME_DIR`.
pub const SERVICE_DIR_PREFIX: &str = "ak-";
/// The services' data directory, below their runtime directory.
pub const DATA_DIR: &str = "data";
pub const RUNTIME_DIR_VARIABLE: &str = "XDG_RUNTIME_DIR";
/// The socket of the private D-Bus daemon, below the services' runtime directory. It is removed
/// with that directory if the daemon was killed.
const BUS_SOCKET: &str = "bus";

/// How KWin ended without being asked to, below the services' runtime directory.
pub const DEATH_FILE: &str = "kwin-death";

const KWIN_BUS_NAME: &str = "org.kde.KWin";
const DBUS_NAME: &str = "org.freedesktop.DBus";
const DBUS_PATH: &str = "/org/freedesktop/DBus";

/// The devices KWin renders with from version 6.8 on.
const RENDER_NODES_VARIABLE: &str = "KWIN_RENDER_NODES";
const NO_RENDERER: &str = "KWin has no renderer: it crashes on a screen capture and on a touch \
     gesture with three or more fingers, and some windows never get a new size. Let your user \
     open /dev/udmabuf or a GPU's /dev/dri/renderD* for reading and writing";
/// A session's stderr is of no use after the start, but its processes go on writing.
const MAX_LOG: i64 = 1024 * 1024;
const LOG_CHECK_INTERVAL: Duration = Duration::from_secs(60);

const POLL_INTERVAL: Duration = Duration::from_millis(100);
/// Bound of one call that may have to start a service.
const CALL_TIMEOUT: Duration = Duration::from_secs(10);
/// Bound of one `NameHasOwner` probe.
const PROBE_TIMEOUT: Duration = Duration::from_millis(500);
/// Bound of each step of the direct AT-SPI start.
const ATSPI_STEP_TIMEOUT: Duration = Duration::from_secs(5);
const KWIN_SOCKET_TIMEOUT: Duration = Duration::from_secs(30);
/// KWin creates its socket early but owns its bus name only once its workspace exists, which
/// took over 2 s on a loaded host.
const KWIN_BUS_NAME_TIMEOUT: Duration = Duration::from_secs(30);
/// The shutdown graces add up to less than the 5 s the session gives its whole group.
const KWIN_TERM_GRACE: Duration = Duration::from_secs(4);
const BUS_TERM_GRACE: Duration = Duration::from_millis(400);
const SHUTDOWN_KILL_GRACE: Duration = Duration::from_millis(200);

/// What the session asks of its supervisor.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Options {
    /// Absolute path of the Wayland socket KWin must create.
    pub wayland_socket: PathBuf,
    /// Absolute path of the existing runtime directory of the services.
    pub service_dir: PathBuf,
    pub width: i64,
    pub height: i64,
    pub output_count: i64,
    pub atspi_direct_start: bool,
    /// Whether services get [`DATA_DIR`] instead of the data directory of the environment.
    pub private_data: bool,
    pub xwayland: bool,
}

impl Options {
    /// The arguments [`main`] takes.
    pub fn to_args(&self) -> [String; 8] {
        [
            self.wayland_socket.to_string_lossy().into_owned(),
            self.service_dir.to_string_lossy().into_owned(),
            self.width.to_string(),
            self.height.to_string(),
            self.output_count.to_string(),
            self.atspi_direct_start.to_string(),
            self.private_data.to_string(),
            self.xwayland.to_string(),
        ]
    }

    fn parse(args: &[String]) -> Option<Self> {
        let [
            socket,
            service_dir,
            width,
            height,
            output_count,
            atspi_direct_start,
            private_data,
            xwayland,
        ] = args
        else {
            return None;
        };
        Some(Self {
            wayland_socket: socket.into(),
            service_dir: service_dir.into(),
            width: width.parse().ok()?,
            height: height.parse().ok()?,
            output_count: output_count.parse().ok()?,
            atspi_direct_start: atspi_direct_start.parse().ok()?,
            private_data: private_data.parse().ok()?,
            xwayland: xwayland.parse().ok()?,
        })
    }
}

#[derive(Default)]
struct Children {
    bus: Option<Child>,
    /// The directly started accessibility launcher and registry.
    atspi: Vec<Child>,
    kwin: Option<Child>,
    sound: Sound,
}

/// Run a session until KWin exits or TERM, INT or HUP arrives.
pub fn main(args: &[String]) -> i32 {
    let Some(options) = Options::parse(args) else { return 2 };
    match supervise(&options) {
        Ok(code) => code,
        Err(error) => {
            eprintln!("cannot start the session supervisor: {error}");
            emit("FAILED");
            1
        }
    }
}

fn supervise(options: &Options) -> io::Result<i32> {
    let stop = Arc::new(Notify::new());
    let child_exited = Arc::new(Notify::new());
    let mut signals = Signals::new([SIGTERM, SIGINT, SIGHUP, SIGCHLD])?;
    let (on_stop, on_child) = (Arc::clone(&stop), Arc::clone(&child_exited));
    thread::Builder::new().spawn(move || {
        for signal in signals.forever() {
            let wake = if signal == SIGCHLD { &on_child } else { &on_stop };
            wake.notify_one();
        }
    })?;
    let runtime = tokio::runtime::Builder::new_current_thread().enable_all().build()?;
    Ok(runtime.block_on(async {
        let mut children = Children::default();
        let code = tokio::select! {
            () = stop.notified() => 0,
            result = run(options, &mut children, &child_exited) => match result {
                Ok(()) => 0,
                Err(reason) => {
                    // Before FAILED, on which the session collects stderr.
                    eprintln!("{reason}");
                    emit("FAILED");
                    1
                }
            },
        };
        shut_down(options, &mut children).await;
        code
    }))
}

/// Start everything, report `READY`, and return once KWin exited.
async fn run(
    options: &Options,
    children: &mut Children,
    child_exited: &Notify,
) -> Result<(), String> {
    let service_dir = &options.service_dir;
    let address = start_bus(service_dir, &mut children.bus).await?;
    emit(&format!("DBUS_SESSION_BUS_ADDRESS={address}"));
    let bus = connect(&address, CALL_TIMEOUT).await?;

    let socket_name =
        options.wayland_socket.file_name().unwrap_or_default().to_string_lossy().into_owned();

    // Services take over files that another instance of theirs has in the runtime and data
    // directories: the document portal's and gvfs' mounts, the accessibility socket, the
    // permission database. The ones of this bus get their own directories. The bus, KWin and apps
    // keep the host's, with every socket in it.
    let runtime_dir = service_dir.to_string_lossy();
    // Absolute, because the socket is not in their runtime directory. It does not exist yet, but
    // a service that needs it (portal-kde, triggered by KWin) starts only after KWin created it.
    let wayland_display = options.wayland_socket.to_string_lossy();
    let data_dir = service_dir.join(DATA_DIR);
    let data_dir = data_dir.to_string_lossy();
    let mut environment = vec![
        (RUNTIME_DIR_VARIABLE, &*runtime_dir),
        ("WAYLAND_DISPLAY", &*wayland_display),
        ("QT_QPA_PLATFORM", "wayland"),
    ];
    if options.private_data {
        environment.push(("XDG_DATA_HOME", &*data_dir));
    }
    set_activation_env(&bus, &environment).await?;
    start_accessibility(
        &bus,
        &address,
        options.atspi_direct_start,
        service_dir,
        &mut children.atspi,
    )
    .await;

    let display = match options.xwayland {
        true => Some(Display::create(&service_dir.join(xdisplay::AUTHORITY_FILE))?),
        false => None,
    };
    if let Some(display) = &display {
        emit(&format!("X11={}", display.name));
    }
    let kwin = start_kwin(options, &socket_name, &address, display.as_ref())?;
    // KWin alone listens: clients of one that ended must not wait for an answer.
    drop(display);
    let kwin = children.kwin.insert(kwin);
    let sound = &mut children.sound;
    let ((), silence) = tokio::try_join!(
        wait_for_kwin(kwin, &bus, &options.wayland_socket, &socket_name),
        async { Ok(sound.start(service_dir, &address).await) },
    )?;
    // KWin may have taken longer, and a server died since.
    let lost = sound.check(service_dir).await.map(str::to_owned);
    if let Some(warning) = lost.or(silence) {
        emit(&format!("WARN: {warning}"));
    }
    if !has_renderer(&bus).await {
        emit(&format!("WARN: {NO_RENDERER}"));
    }
    emit(&sound.available().to_line());
    emit("READY");

    let status = loop {
        if let Ok(Some(status)) = kwin.try_wait() {
            break status;
        }
        sound.check(service_dir).await;
        let _ = timeout(LOG_CHECK_INTERVAL, child_exited.notified()).await;
        trim_log(io::stderr());
    };
    // Before the rest is shut down: whoever loses KWin looks for the reason at once.
    if let Err(error) = record_death(service_dir, status) {
        eprintln!("cannot record that {}: {error}", death(status));
    }
    Ok(())
}

fn death(status: ExitStatus) -> String {
    let verb = if status.signal().is_some() { "died" } else { "exited by itself" };
    format!("KWin {verb} ({status})")
}

fn record_death(service_dir: &Path, status: ExitStatus) -> io::Result<()> {
    // Renamed, so that nobody reads half of it.
    let draft = service_dir.join(format!("{DEATH_FILE}.new"));
    fs::write(&draft, death(status))?;
    fs::rename(draft, service_dir.join(DEATH_FILE))
}

/// Empty the log when it is long. Its writers append, so they go on at its new end.
fn trim_log(log: impl AsFd) {
    if fstat(&log).is_ok_and(|stat| stat.st_size > MAX_LOG) {
        let _ = ftruncate(&log, 0);
    }
}

/// Whether KWin composites; one that does not tell counts as if it does.
async fn has_renderer(bus: &Connection) -> bool {
    let target = (KWIN_BUS_NAME, "/Compositor", "org.freedesktop.DBus.Properties");
    let property = ("org.kde.kwin.Compositing", "active");
    let reply = call(bus, target, "Get", &property, CALL_TIMEOUT).await;
    let active = reply.ok().and_then(|reply| {
        let body = reply.body();
        bool::try_from(body.deserialize::<Variant>().ok()?).ok()
    });
    active != Some(false)
}

/// Whether KWin 6.8 or later finds something to render with by itself: memory it can share as
/// dma-buf, for llvmpipe, or a GPU.
fn has_render_device(devices: &Path) -> bool {
    let opens = |path: PathBuf| fs::File::options().read(true).write(true).open(path).is_ok();
    opens(devices.join("udmabuf"))
        || fs::read_dir(devices.join("dri")).into_iter().flatten().flatten().any(|node| {
            node.file_name().to_string_lossy().starts_with("renderD") && opens(node.path())
        })
}

/// Set variables for every service the session bus activates from now on.
async fn set_activation_env(bus: &Connection, variables: &[(&str, &str)]) -> Result<(), String> {
    let variables: BTreeMap<_, _> = variables.iter().copied().collect();
    match call_daemon(bus, "UpdateActivationEnvironment", &variables, CALL_TIMEOUT).await {
        Ok(_) => Ok(()),
        // Going on would let the services loose on the host's directories.
        Err(error) => Err(format!("cannot update the D-Bus activation environment: {error}")),
    }
}

/// Print one line of the startup handshake.
fn emit(line: &str) {
    // The session closes its end after READY; it dying earlier is no reason to panic.
    let mut stdout = io::stdout().lock();
    let _ = writeln!(stdout, "{line}").and_then(|()| stdout.flush());
}

/// A child whose output goes to our stderr: nobody reads the stdout pipe after `READY`, and a
/// child must not block on it.
pub fn child_command(mut command: Command) -> Command {
    command.stdin(Stdio::null()).stdout(io::stderr()).stderr(Stdio::inherit());
    // Variables that describe the host's bus.
    for name in [
        "DBUS_SESSION_BUS_ADDRESS",
        "DBUS_SESSION_BUS_PID",
        "DBUS_SESSION_BUS_WINDOWID",
        "DBUS_STARTER_ADDRESS",
        "DBUS_STARTER_BUS_TYPE",
    ] {
        command.env_remove(name);
    }
    close_descriptors(&mut command);
    command
}

/// Start the private session bus and return its address.
async fn start_bus(service_dir: &Path, slot: &mut Option<Child>) -> Result<String, String> {
    let failed = |error: &dyn std::fmt::Display| format!("cannot start dbus-daemon: {error}");

    let socket = service_dir.join(BUS_SOCKET);
    let listen = Address::from(Transport::Unix(Unix::new(UnixSocket::File(socket))));

    let (read, write) = pipe_with(PipeFlags::CLOEXEC).map_err(|error| failed(&error))?;
    let descriptor = write.as_raw_fd();
    let mut command = child_command(Command::new("dbus-daemon"));
    command
        .args(["--session", "--nofork"])
        .arg(format!("--address={listen}"))
        .arg(format!("--print-address={descriptor}"));
    // The daemon alone inherits the write end, so this comes after `child_command` closed it.
    // SAFETY: fcntl is async-signal-safe, and `write` is open until the daemon was spawned.
    unsafe {
        command.pre_exec(move || {
            Ok(fcntl_setfd(BorrowedFd::borrow_raw(descriptor), FdFlags::empty())?)
        });
    }
    let child = command.spawn().map_err(|error| failed(&error))?;
    *slot = Some(child);
    drop(write);

    let mut address = String::new();
    let read = Receiver::from_owned_fd(read).map_err(|error| failed(&error))?;
    // Ends without a line when the daemon exits early.
    BufReader::new(read).read_line(&mut address).await.map_err(|error| failed(&error))?;
    match address.trim() {
        "" => Err("dbus-daemon exited before printing its address".to_owned()),
        address => Ok(address.to_owned()),
    }
}

async fn connect(address: &str, limit: Duration) -> Result<Connection, String> {
    let connecting = async { zbus::connection::Builder::address(address).build().await };
    match timeout(limit, connecting).await {
        Ok(result) => result.map_err(|error| format!("cannot connect to {address}: {error}")),
        Err(_) => Err(format!("cannot connect to {address}: timed out after {limit:?}")),
    }
}

/// Call a method; the error is one line, as `dbus-send` prints it.
async fn call<B: serde::Serialize + DynamicType>(
    bus: &Connection,
    (destination, path, interface): (&str, &str, &str),
    method: &str,
    body: &B,
    limit: Duration,
) -> Result<Message, String> {
    let calling = bus.call_method(Some(destination), path, Some(interface), method, body);
    let error = match timeout(limit, calling).await {
        Ok(Ok(reply)) => return Ok(reply),
        Ok(Err(error)) => match BusError::from(error) {
            BusError::Remote { name, message } => format!("Error {name}: {message}"),
            other => other.to_string(),
        },
        Err(_) => format!(
            "Error org.freedesktop.DBus.Error.NoReply: Did not receive a reply within {limit:?}"
        ),
    };
    // Several lines would read as unrelated diagnostics in the startup handshake.
    Err(error.lines().next().filter(|line| !line.is_empty()).unwrap_or("unknown error").to_owned())
}

async fn call_daemon<B: serde::Serialize + DynamicType>(
    bus: &Connection,
    method: &str,
    body: &B,
    limit: Duration,
) -> Result<Message, String> {
    call(bus, (DBUS_NAME, DBUS_PATH, DBUS_NAME), method, body, limit).await
}

async fn has_owner(bus: &Connection, name: &str) -> bool {
    call_daemon(bus, "NameHasOwner", &name, PROBE_TIMEOUT)
        .await
        .is_ok_and(|reply| reply.body().deserialize::<bool>().unwrap_or(false))
}

/// Wait for `name` to get an owner, giving up as soon as `child`, which should take it, exits.
async fn wait_for_name(bus: &Connection, name: &str, child: &mut Child, limit: Duration) -> bool {
    let deadline = Instant::now() + limit;
    while running(child) {
        if has_owner(bus, name).await {
            return true;
        }
        if Instant::now() >= deadline {
            break;
        }
        sleep(POLL_INTERVAL).await;
    }
    false
}

async fn a11y_bus_address(bus: &Connection, limit: Duration) -> Result<String, String> {
    let target = (A11Y_BUS_NAME, A11Y_BUS_PATH, A11Y_BUS_NAME);
    let reply = call(bus, target, "GetAddress", &(), limit).await?;
    reply.body().deserialize().map_err(|error| error.to_string())
}

/// Bring up the AT-SPI bus and switch accessibility on; failures are warnings.
///
/// Calling `GetAddress` makes dbus-daemon start the launcher from whatever path the
/// distribution's service file names. `ATSPI_DBUS_IMPLEMENTATION=dbus-daemon`, set by the
/// session, keeps dbus-broker from sharing the host's accessibility bus. The registry comes up
/// on its own when apps first touch the bus.
async fn start_accessibility(
    bus: &Connection,
    address: &str,
    direct_start: bool,
    runtime_dir: &Path,
    children: &mut Vec<Child>,
) {
    if let Err(error) = a11y_bus_address(bus, CALL_TIMEOUT).await {
        // Some SELinux policies deny activation from a private bus. The operator can opt in to
        // running the launcher and registry in the server's own domain instead.
        if direct_start && start_atspi_directly(bus, address, runtime_dir, children).await {
            emit(&format!(
                "WARN: AT-SPI bus activation failed ({error}); \
                 started the accessibility bus and registry directly instead"
            ));
        } else {
            let hint = if direct_start {
                String::new()
            } else {
                format!(
                    "; set {ATSPI_DIRECT_START_ENV}=1 to start it directly from its service files"
                )
            };
            emit(&format!(
                "WARN: AT-SPI bus activation failed, accessibility tools may be unavailable \
                 in this session: {error}{hint}"
            ));
            return;
        }
    }
    // Before any app runs, for apps that read the switch only at startup. The accessibility bus
    // belongs to this private session bus, so the host desktop's setting is untouched.
    let target = (A11Y_BUS_NAME, A11Y_BUS_PATH, "org.freedesktop.DBus.Properties");
    let body = (A11Y_STATUS_INTERFACE, "IsEnabled", Variant::from(true));
    if let Err(error) = call(bus, target, "Set", &body, CALL_TIMEOUT).await {
        emit(&format!(
            "WARN: AT-SPI accessibility could not be switched on, apps that check it \
             (such as Firefox) may expose no accessibility tree: {error}"
        ));
    }
}

/// Start the launcher and the registry as our own children from their service files.
async fn start_atspi_directly(
    bus: &Connection,
    address: &str,
    runtime_dir: &Path,
    children: &mut Vec<Child>,
) -> bool {
    if try_start_atspi(bus, address, runtime_dir, children).await.is_some() {
        return true;
    }
    // Leave no half-started accessibility bus behind. A child that survives even SIGKILL stays
    // listed, and in the process group, for the shutdown.
    terminate(children.iter_mut(), TERM_GRACE, KILL_GRACE).await;
    children.retain_mut(running);
    false
}

async fn try_start_atspi(
    bus: &Connection,
    address: &str,
    runtime_dir: &Path,
    children: &mut Vec<Child>,
) -> Option<()> {
    let launcher = start_service("launcher", address, runtime_dir, children)?;
    if !wait_for_name(bus, A11Y_BUS_NAME, launcher, ATSPI_STEP_TIMEOUT).await {
        return None;
    }
    let a11y_address = a11y_bus_address(bus, ATSPI_STEP_TIMEOUT).await.ok()?;
    let registry = start_service("registry", address, runtime_dir, children)?;
    let a11y_bus = connect(&a11y_address, ATSPI_STEP_TIMEOUT).await.ok()?;
    wait_for_name(&a11y_bus, ATSPI_REGISTRY_BUS_NAME, registry, ATSPI_STEP_TIMEOUT)
        .await
        .then_some(())
}

fn start_service<'a>(
    role: &str,
    address: &str,
    runtime_dir: &Path,
    children: &'a mut Vec<Child>,
) -> Option<&'a mut Child> {
    let child = child_command(own_command("__service-exec"))
        .arg(role)
        .env("DBUS_SESSION_BUS_ADDRESS", address)
        .env(RUNTIME_DIR_VARIABLE, runtime_dir)
        .spawn()
        .ok()?;
    children.push(child);
    children.last_mut()
}

fn start_kwin(
    options: &Options,
    socket_name: &str,
    address: &str,
    display: Option<&Display>,
) -> Result<Child, String> {
    let mut command = child_command(Command::new("kwin_wayland"));
    // Without WAYLAND_DISPLAY, or KWin tries to nest in another compositor. The KDE session
    // variables make it take the full Plasma startup path (ksmserver, kded), which is absent in
    // minimal environments and crashes it there; apps of the session still see them.
    for name in ["WAYLAND_DISPLAY", "QT_QPA_PLATFORM", "KDE_FULL_SESSION", "KDE_SESSION_VERSION"] {
        command.env_remove(name);
    }
    command
        .env("DBUS_SESSION_BUS_ADDRESS", address)
        .env("KWIN_WAYLAND_NO_PERMISSION_CHECKS", "1")
        .env("KWIN_SCREENSHOT_NO_PERMISSION_CHECKS", "1")
        .args(["--virtual", "--no-lockscreen"])
        .args(["--width", &options.width.to_string()])
        .args(["--height", &options.height.to_string()])
        .args(["--output-count", &options.output_count.to_string()])
        .args(["--socket", socket_name]);
    // Without a device, KWin 6.8 and later run without compositing. They then crash on a capture
    // or a touch gesture, and send no frame callbacks, for which GTK waits before it resizes a
    // window. As a render node, /dev/null makes Mesa fall back to llvmpipe. KWin gets no buffers
    // for its outputs from it, but needs none: captures are rendered into textures.
    let chosen = |name| env::var_os(name).is_some();
    if !chosen(RENDER_NODES_VARIABLE)
        && !chosen("KWIN_DRM_DEVICES")
        && !has_render_device(Path::new("/dev"))
    {
        command.env(RENDER_NODES_VARIABLE, "/dev/null");
    }
    if let Some(display) = display {
        let descriptors = display.sockets.each_ref().map(AsRawFd::as_raw_fd);
        command.args(["--xwayland", "--xwayland-display", &display.name]);
        for descriptor in descriptors {
            command.args(["--xwayland-fd", &descriptor.to_string()]);
        }
        command.arg("--xwayland-xauthority");
        command.arg(options.service_dir.join(xdisplay::AUTHORITY_FILE));
        // After `child_command` closed them, as in `start_bus`.
        // SAFETY: fcntl is async-signal-safe, and `display` is open until KWin was spawned.
        unsafe {
            command.pre_exec(move || {
                for descriptor in descriptors {
                    fcntl_setfd(BorrowedFd::borrow_raw(descriptor), FdFlags::empty())?;
                }
                Ok(())
            });
        }
    }
    command.spawn().map_err(|error| format!("cannot start kwin_wayland: {error}"))
}

/// Wait until KWin accepts Wayland clients and owns its bus name, which every D-Bus consumer
/// (input, screenshots, scripting) needs. Never outlives KWin.
async fn wait_for_kwin(
    kwin: &mut Child,
    bus: &Connection,
    socket: &Path,
    socket_name: &str,
) -> Result<(), String> {
    let deadline = Instant::now() + KWIN_SOCKET_TIMEOUT;
    while !socket.exists() {
        if !running(kwin) || Instant::now() >= deadline {
            return Err(format!("kwin_wayland exited before creating socket {socket_name}"));
        }
        sleep(POLL_INTERVAL).await;
    }
    if wait_for_name(bus, KWIN_BUS_NAME, kwin, KWIN_BUS_NAME_TIMEOUT).await {
        return Ok(());
    }
    Err(if running(kwin) {
        format!(
            "kwin_wayland did not register {KWIN_BUS_NAME} on the session bus \
             within {}s of creating its socket",
            KWIN_BUS_NAME_TIMEOUT.as_secs()
        )
    } else {
        format!("kwin_wayland exited before registering {KWIN_BUS_NAME} on the session bus")
    })
}

/// Stop KWin first and the bus it uses last. Services the bus activated exit with it, or with
/// the process group the session signals as a whole.
async fn shut_down(options: &Options, children: &mut Children) {
    let clients =
        children.kwin.iter_mut().chain(&mut children.atspi).chain(children.sound.children());
    terminate(clients, KWIN_TERM_GRACE, SHUTDOWN_KILL_GRACE).await;
    if let Some(kwin) = &children.kwin {
        // A KWin that crashed or was killed leaves the input socket of its Xwayland. One that was
        // killed just now may need longer than the grace to release its memory.
        let socket = format!("kwin-xwayland-eis-socket.{}", kwin.id());
        for name in [format!("{socket}.lock"), socket] {
            let _ = fs::remove_file(options.wayland_socket.with_file_name(name));
        }
        if options.xwayland {
            xdisplay::remove_displays(kwin.id());
        }
    }
    if options.xwayland {
        xdisplay::remove_displays(std::process::id());
    }
    terminate(children.bus.iter_mut(), BUS_TERM_GRACE, SHUTDOWN_KILL_GRACE).await;
}

/// SIGTERM all children, share one grace period, then SIGKILL the survivors.
pub async fn terminate<'a>(
    children: impl Iterator<Item = &'a mut Child>,
    term_grace: Duration,
    kill_grace: Duration,
) {
    let mut alive: Vec<&mut Child> = children.collect();
    for (signal, grace) in [(Signal::TERM, term_grace), (Signal::KILL, kill_grace)] {
        alive.retain_mut(|child| running(child));
        for child in &alive {
            // Unreaped, so the pid is still this child's.
            let _ = kill_process(Pid::from_child(child), signal);
        }
        let deadline = Instant::now() + grace;
        loop {
            alive.retain_mut(|child| running(child));
            if alive.is_empty() {
                return;
            }
            if Instant::now() >= deadline {
                break;
            }
            sleep(Duration::from_millis(20)).await;
        }
    }
}

pub fn running(child: &mut Child) -> bool {
    matches!(child.try_wait(), Ok(None))
}

#[cfg(test)]
mod tests {
    use std::io::{Read, Seek, SeekFrom};

    use futures_util::StreamExt;
    use zbus::MessageStream;

    use super::*;
    use crate::bus::test_bus::PrivateBus;
    use crate::session::fake::{Behaviour, FakeAccessibility};

    #[test]
    fn options_survive_the_command_line() {
        let options = Options {
            wayland_socket: "/run/user/1000/wayland agent".into(),
            service_dir: "/run/user/1000/ak-1 a".into(),
            width: 1920,
            height: 1080,
            output_count: 2,
            atspi_direct_start: true,
            private_data: true,
            xwayland: true,
        };
        assert_eq!(Options::parse(&options.to_args()), Some(options));
    }

    fn spawn(script: &str) -> Child {
        let mut command = child_command(Command::new("sh"));
        command.args(["-c", script]).spawn().unwrap()
    }

    #[tokio::test]
    async fn a_name_is_awaited_while_its_owner_to_be_lives() {
        let bus = PrivateBus::start();
        let connection = connect(&bus.address, CALL_TIMEOUT).await.unwrap();
        let short = Duration::from_millis(300);
        let mut living = spawn("exec sleep 60");

        let started = Instant::now();
        assert!(!wait_for_name(&connection, KWIN_BUS_NAME, &mut living, short).await);
        assert!(started.elapsed() >= short);

        let owner = connect(&bus.address, CALL_TIMEOUT).await.unwrap();
        let (found, ()) = tokio::join!(
            wait_for_name(&connection, KWIN_BUS_NAME, &mut living, CALL_TIMEOUT),
            async {
                sleep(short).await;
                owner.request_name(KWIN_BUS_NAME).await.unwrap();
            }
        );
        assert!(found);

        // A bus that stops answering does not hold the wait either.
        let pid = call_daemon(&connection, "GetConnectionUnixProcessID", &DBUS_NAME, CALL_TIMEOUT);
        let pid: u32 = pid.await.unwrap().body().deserialize().unwrap();
        let daemon = Pid::from_raw(pid.cast_signed()).unwrap();
        kill_process(daemon, Signal::STOP).unwrap();
        let started = Instant::now();
        assert!(!wait_for_name(&connection, "org.example.Name", &mut living, short).await);
        assert!(started.elapsed() < CALL_TIMEOUT / 2);
        kill_process(daemon, Signal::CONT).unwrap();

        let started = Instant::now();
        let mut ending = spawn("exit 3");
        assert!(!wait_for_name(&connection, "org.example.Name", &mut ending, CALL_TIMEOUT).await);
        assert!(started.elapsed() < CALL_TIMEOUT);
        terminate([&mut living].into_iter(), KILL_GRACE, KILL_GRACE).await;
    }

    #[test]
    fn a_device_counts_only_if_it_can_be_opened() {
        let dir = tempfile::tempdir().unwrap();
        let dev = dir.path();
        assert!(!has_render_device(dev));
        // A directory stands for a node that cannot be opened for writing, whoever runs this.
        fs::create_dir_all(dev.join("dri/renderD128")).unwrap();
        fs::create_dir(dev.join("udmabuf")).unwrap();
        fs::write(dev.join("dri/card0"), "").unwrap();
        assert!(!has_render_device(dev));
        fs::write(dev.join("dri/renderD129"), "").unwrap();
        assert!(has_render_device(dev));
        fs::remove_dir_all(dev.join("dri")).unwrap();
        fs::remove_dir(dev.join("udmabuf")).unwrap();
        fs::write(dev.join("udmabuf"), "").unwrap();
        assert!(has_render_device(dev));
    }

    #[tokio::test]
    async fn only_a_kwin_that_says_so_has_no_renderer() {
        let bus = PrivateBus::start();
        let connection = connect(&bus.address, CALL_TIMEOUT).await.unwrap();
        assert!(has_renderer(&connection).await, "no KWin");

        let kwin = connect(&bus.address, CALL_TIMEOUT).await.unwrap();
        kwin.request_name(KWIN_BUS_NAME).await.unwrap();
        let mut calls = MessageStream::from(&kwin);
        let answers = async {
            for active in [None, Some(true), Some(false)] {
                let call = loop {
                    let message = calls.next().await.unwrap().unwrap();
                    if message.header().member().is_some_and(|member| member == "Get") {
                        break message;
                    }
                };
                let asked: (String, String) = call.body().deserialize().unwrap();
                assert_eq!(asked, ("org.kde.kwin.Compositing".into(), "active".into()));
                let header = call.header();
                match active {
                    Some(active) => kwin.reply(&header, &Variant::from(active)).await.unwrap(),
                    None => {
                        let name = "org.freedesktop.DBus.Error.UnknownObject";
                        kwin.reply_error(&header, name, &"no such object").await.unwrap();
                    }
                }
            }
        };
        let results = async {
            [
                has_renderer(&connection).await,
                has_renderer(&connection).await,
                has_renderer(&connection).await,
            ]
        };
        assert_eq!(tokio::join!(results, answers).0, [true, true, false]);
    }

    #[test]
    fn a_long_log_starts_over() {
        let mut log = tempfile::Builder::new().append(true).tempfile().unwrap().into_file();
        let mut writer = log.try_clone().unwrap();
        writer.write_all(b"short").unwrap();
        trim_log(&log);
        writer.write_all(&vec![b'x'; MAX_LOG as usize]).unwrap();
        trim_log(&log);
        writer.write_all(b"new").unwrap();
        let mut text = String::new();
        log.seek(SeekFrom::Start(0)).unwrap();
        log.read_to_string(&mut text).unwrap();
        assert_eq!(text, "new");
        trim_log(&log);
        assert_eq!(log.metadata().unwrap().len(), 3);
    }

    #[tokio::test]
    async fn an_error_of_a_call_is_one_line() {
        let bus = FakeAccessibility::start(|_| Behaviour::Refuse);
        let connection = connect(bus.address(), CALL_TIMEOUT).await.unwrap();
        let target = (A11Y_BUS_NAME, A11Y_BUS_PATH, "org.freedesktop.DBus.Properties");
        let body = (A11Y_STATUS_INTERFACE, "IsEnabled", Variant::from(true));
        let error = call(&connection, target, "Set", &body, CALL_TIMEOUT).await.unwrap_err();
        assert_eq!(error, "Error org.freedesktop.DBus.Error.AccessDenied: stub refuses");
    }

    #[tokio::test]
    async fn children_share_one_grace_and_then_are_killed() {
        let mut stubborn = [(); 3].map(|()| spawn("trap '' TERM; echo >&2; exec sleep 60"));
        let mut willing = spawn("exec sleep 60");
        // Until each shell has set its trap.
        for child in &stubborn {
            let status = format!("/proc/{}/comm", child.id());
            while fs::read_to_string(&status).unwrap().trim() != "sleep" {
                sleep(Duration::from_millis(5)).await;
            }
        }
        let grace = Duration::from_millis(500);
        let started = Instant::now();
        terminate(stubborn.iter_mut().chain([&mut willing]), grace, KILL_GRACE).await;
        assert!((grace..3 * grace).contains(&started.elapsed()));
        assert!(!stubborn.iter_mut().any(running) && !running(&mut willing));
        // The one that honours SIGTERM alone uses no grace up.
        let mut willing = spawn("exec sleep 60");
        let started = Instant::now();
        terminate([&mut willing].into_iter(), KILL_GRACE, KILL_GRACE).await;
        assert!(started.elapsed() < KILL_GRACE);
    }
}
