//! A stand-in for KWin: its EIS service on a message bus of its own, and a Wayland socket that only
//! accepts connections.
//!
//! KWin replaces its input devices on every change of the layout or the outputs, and can close the
//! connection at any time, too fast and too orderly to test the races. Here a test decides when,
//! and reads which device each event reached.

use std::collections::HashMap;
use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::mem;
use std::os::fd::{AsFd, OwnedFd};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread;
use std::time::{Duration, Instant};

use futures_util::StreamExt;
use reis::event::DeviceCapability;
use reis::handshake::EisHandshaker;
use reis::request::{Device, EisRequest, EisRequestConverter, Seat};
use reis::{PendingRequestResult, eis};
use rustix::event::{PollFd, PollFlags, Timespec, poll};
use serde_json::{Value, json};
use tempfile::TempDir;
use tokio::runtime::{Builder, Runtime};
use zbus::{Message, MessageStream};

use crate::program::Server;

const TIMEOUT: Duration = Duration::from_secs(10);

/// Nothing on this bus is started on demand, so only the test answers.
const BUS: &str = r#"<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:dir=DIRECTORY</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/>
  </policy>
</busconfig>"#;

struct Bus(Child);

impl Bus {
    fn start(directory: &Path) -> (Self, String) {
        let config = directory.join("bus.conf");
        fs::write(&config, BUS.replace("DIRECTORY", directory.to_str().unwrap())).unwrap();
        let mut daemon = Command::new("dbus-daemon")
            .arg(format!("--config-file={}", config.display()))
            .args(["--nofork", "--print-address"])
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut address = String::new();
        BufReader::new(daemon.stdout.take().unwrap()).read_line(&mut address).unwrap();
        (Self(daemon), address.trim().to_owned())
    }
}

impl Drop for Bus {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

/// What a device got, or its start or stop.
#[derive(Clone, Debug)]
pub struct Event {
    pub name: &'static str,
    /// `pointer`, `keyboard` or `relative`, and with a number from the second one on.
    pub device: String,
    /// Of a key or button: its evdev code, and whether it went down.
    pub control: (u32, bool),
    /// When the client sent it, in microseconds of its own clock.
    pub sent: u64,
    pub received: Instant,
}

/// What the client did so far.
#[derive(Default)]
pub struct Log {
    events: Vec<Event>,
    /// The connections handed out over D-Bus, and those the client returned.
    pub cookies: Vec<i32>,
    pub returned: Vec<i32>,
    pub disconnects: u32,
    pub pongs: u32,
    /// Requests to devices that were already gone.
    pub strays: u32,
}

type Action = Box<dyn FnOnce(&mut Eis) + Send>;

/// Runs on a thread of its own, which alone talks to the client.
pub struct Eis {
    log: Arc<Mutex<Log>>,
    /// Whether the pointer takes touches, and the keymap of each new keyboard.
    pub touch: bool,
    pub keymap: Option<Vec<u8>>,
    /// Handed out instead of a connection.
    pub descriptor: Option<OwnedFd>,
    /// What the client gets when it is ready for devices; by default all three.
    pub on_bind: Option<Action>,
    connection: Option<(eis::Context, Client)>,
    seat: Option<Seat>,
    devices: Vec<Known>,
    made: HashMap<&'static str, u32>,
    hooks: HashMap<&'static str, Action>,
    timers: Vec<(Instant, Action)>,
    stopped: bool,
}

enum Client {
    New(EisHandshaker),
    Ready(EisRequestConverter),
}

struct Known {
    role: &'static str,
    label: String,
    device: Device,
    state: State,
}

/// As in libeis, only a resumed device can start, and only a started one gets events.
#[derive(PartialEq)]
enum State {
    Paused,
    Resumed,
    Started,
}

impl Eis {
    pub fn add(&mut self, role: &'static str) {
        use DeviceCapability::{Button, Keyboard, Pointer, PointerAbsolute, Scroll, Touch};
        let capabilities = match role {
            "pointer" if self.touch => PointerAbsolute | Touch | Scroll | Button,
            "pointer" => PointerAbsolute | Scroll | Button,
            "keyboard" => Keyboard.into(),
            _ => Pointer | Scroll | Button,
        };
        let describe = |device: &Device| {
            if role == "pointer" {
                device.device().region(0, 0, 1280, 800, 1.0);
            }
            if let (Some(keyboard), Some(keymap)) = (device.interface(), &self.keymap) {
                let keyboard: eis::Keyboard = keyboard;
                let mut file = tempfile::tempfile().unwrap();
                file.write_all(keymap).unwrap();
                let size = keymap.len().try_into().unwrap();
                keyboard.keymap(eis::keyboard::KeymapType::Xkb, size, file.as_fd());
            }
        };
        let kind = eis::device::DeviceType::Virtual;
        let seat = self.seat.as_ref().unwrap();
        let device = seat.add_device(Some(role), kind, capabilities, describe);
        let number = self.made.entry(role).or_default();
        *number += 1;
        let label = if *number == 1 { role.to_owned() } else { format!("{role}{number}") };
        self.devices.push(Known { role, label, device, state: State::Paused });
        self.resume(role);
    }

    pub fn add_all(&mut self) {
        for role in ["pointer", "keyboard", "relative"] {
            self.add(role);
        }
    }

    pub fn remove(&mut self, role: &'static str) {
        let index = self.devices.iter().position(|known| known.role == role).unwrap();
        self.devices.remove(index).device.remove();
    }

    pub fn replace(&mut self, role: &'static str) {
        self.remove(role);
        self.add(role);
    }

    pub fn pause(&mut self, role: &'static str) {
        let known = self.known(role);
        known.device.paused();
        known.state = State::Paused;
    }

    pub fn resume(&mut self, role: &'static str) {
        let known = self.known(role);
        known.device.resumed();
        known.state = State::Resumed;
    }

    fn known(&mut self, role: &'static str) -> &mut Known {
        self.devices.iter_mut().find(|known| known.role == role).unwrap()
    }

    fn client(&self) -> &reis::request::Connection {
        let Some((_, Client::Ready(converter))) = &self.connection else { panic!("no client") };
        converter.handle()
    }

    pub fn disconnect(&mut self) {
        self.client().disconnected(eis::connection::DisconnectReason::Disconnected, None);
        self.connection = None;
    }

    /// What KWin may send at any time and what concerns no tool.
    pub fn chatter(&mut self) {
        let connection = self.client();
        connection.connection().ping(1);
        let keyboard = self.devices.iter().find(|known| known.role == "keyboard").unwrap();
        let keyboard: eis::Keyboard = keyboard.device.interface().unwrap();
        connection.with_next_serial(|serial| keyboard.modifiers(serial, 1, 0, 2, 0));
        self.remove("relative");
    }

    /// Run `action` when the next event of this name arrives.
    pub fn once(&mut self, event: &'static str, action: impl FnOnce(&mut Self) + Send + 'static) {
        self.hooks.insert(event, Box::new(action));
    }

    pub fn later(&mut self, after: Duration, action: impl FnOnce(&mut Self) + Send + 'static) {
        self.timers.push((Instant::now() + after, Box::new(action)));
    }

    fn log(&self) -> MutexGuard<'_, Log> {
        self.log.lock().unwrap()
    }

    fn accept(&mut self, socket: UnixStream) {
        let context = eis::Context::new(socket).unwrap();
        let handshaker = EisHandshaker::new(&context, 1);
        context.flush().unwrap();
        self.connection = Some((context, Client::New(handshaker)));
    }

    /// Wait shortly for requests, and handle those that came.
    fn read(&mut self) {
        let Some((context, _)) = &self.connection else {
            thread::sleep(Duration::from_millis(1));
            return;
        };
        let context = context.clone();
        let pause = Timespec { tv_sec: 0, tv_nsec: 1_000_000 };
        let _ = poll(&mut [PollFd::new(&context, PollFlags::IN)], Some(&pause));
        let ended = context.read().is_err();
        while let Some(result) = context.pending_request() {
            match result {
                PendingRequestResult::Request(request) => self.handle(&context, request),
                PendingRequestResult::InvalidObject(_) => self.log().strays += 1,
                PendingRequestResult::ParseError(error) => panic!("{error}"),
            }
        }
        if ended {
            self.connection = None;
        }
    }

    fn handle(&mut self, context: &eis::Context, request: eis::Request) {
        if matches!(request, eis::Request::Pingpong(..)) {
            self.log().pongs += 1;
        }
        let mut requests = Vec::new();
        match &mut self.connection {
            Some((_, Client::New(handshaker))) => {
                let Some(response) = handshaker.handle_request(request).unwrap() else { return };
                use DeviceCapability::{Button, Keyboard, Pointer, PointerAbsolute, Scroll, Touch};
                let all = Pointer | PointerAbsolute | Keyboard | Touch | Scroll | Button;
                let converter = EisRequestConverter::new(context, response, 1);
                self.seat = Some(converter.handle().add_seat(Some("seat"), all));
                self.connection = Some((context.clone(), Client::Ready(converter)));
            }
            Some((_, Client::Ready(converter))) => {
                // An error is a violation of the protocol, for which libeis ends the connection.
                converter.handle_request(request).unwrap();
                requests.extend(std::iter::from_fn(|| converter.next_request()));
            }
            // An action disconnected the client while its requests were read.
            None => {}
        }
        for request in requests {
            self.receive(request);
        }
    }

    fn receive(&mut self, request: EisRequest) {
        use eis::{button::ButtonState, keyboard::KeyState};
        let (name, device, control, sent) = match request {
            // An empty bind is the client letting go of the seat while it disconnects.
            EisRequest::Bind(_) if !self.made.is_empty() => return,
            EisRequest::Bind(_) => {
                let action = self.on_bind.take();
                return action.unwrap_or_else(|| Box::new(Self::add_all))(self);
            }
            EisRequest::Disconnect => return self.log().disconnects += 1,
            EisRequest::DeviceStartEmulating(r) => ("start", r.device, (0, false), 0),
            EisRequest::DeviceStopEmulating(r) => ("stop", r.device, (0, false), 0),
            EisRequest::PointerMotionAbsolute(r) => ("motion", r.device, (0, false), r.time),
            EisRequest::PointerMotion(r) => ("relative_motion", r.device, (0, false), r.time),
            EisRequest::Button(r) => {
                ("button", r.device, (r.button, r.state == ButtonState::Press), r.time)
            }
            EisRequest::ScrollDelta(r) => ("scroll", r.device, (0, false), r.time),
            EisRequest::ScrollDiscrete(r) => ("scroll_discrete", r.device, (0, false), r.time),
            EisRequest::ScrollStop(r) => ("scroll_stop", r.device, (0, false), r.time),
            EisRequest::KeyboardKey(r) => {
                ("key", r.device, (r.key, r.state == KeyState::Press), r.time)
            }
            EisRequest::TouchDown(r) => ("touch_down", r.device, (0, false), r.time),
            EisRequest::TouchMotion(r) => ("touch_motion", r.device, (0, false), r.time),
            EisRequest::TouchUp(r) => ("touch_up", r.device, (0, false), r.time),
            EisRequest::Ready(_) | EisRequest::DeviceClosed(_) | EisRequest::Frame(_) => return,
            other => panic!("unexpected: {other:?}"),
        };
        let Some(known) = self.devices.iter_mut().find(|known| known.device == device) else {
            return;
        };
        if name == "start" && known.state == State::Resumed {
            known.state = State::Started;
        } else if name == "start" || known.state != State::Started {
            return;
        }
        let device = known.label.clone();
        self.log().events.push(Event { name, device, control, sent, received: Instant::now() });
        if let Some(action) = self.hooks.remove(name) {
            action(self);
        }
    }

    fn serve(mut self, actions: &Receiver<Action>) {
        while !self.stopped {
            // Taken before reading, so that an action sees all the client sent before it.
            let asked: Vec<Action> = actions.try_iter().collect();
            self.read();
            let now = Instant::now();
            let timers = mem::take(&mut self.timers);
            let (due, waiting) = timers.into_iter().partition::<Vec<_>, _>(|(at, _)| *at <= now);
            self.timers = waiting;
            for action in due.into_iter().map(|(_, action)| action).chain(asked) {
                action(&mut self);
            }
            if let Some((context, _)) = &self.connection {
                let _ = context.flush();
            }
        }
    }
}

/// `org.kde.KWin.EIS.RemoteDesktop`, which hands out connections. KWin's other interfaces are
/// missing.
fn remote_desktop(
    call: &Message,
    log: &Mutex<Log>,
    actions: &Sender<Action>,
) -> zbus::Result<Message> {
    let header = call.header();
    let reply = || Message::method_return(&header);
    let path = "/org/kde/KWin/EIS/RemoteDesktop";
    match method_of(call, path, "org.kde.KWin.EIS.RemoteDesktop").as_deref() {
        Some("connectToEIS") => {
            let _capabilities: i32 = call.body().deserialize()?;
            let (ours, theirs) = UnixStream::pair()?;
            let (sender, descriptor) = channel();
            let accept = move |eis: &mut Eis| {
                let instead = eis.descriptor.take();
                if instead.is_none() {
                    eis.accept(ours);
                }
                sender.send(instead).unwrap();
            };
            actions.send(Box::new(accept)).unwrap();
            let instead = descriptor.recv_timeout(TIMEOUT).unwrap();
            let mut log = log.lock().unwrap();
            let cookie = 41 + i32::try_from(log.cookies.len()).unwrap();
            log.cookies.push(cookie);
            let descriptor = instead.unwrap_or_else(|| theirs.into());
            reply().build(&(zbus::OwnedFd::from(descriptor), cookie))
        }
        Some("disconnect") => {
            log.lock().unwrap().returned.push(call.body().deserialize()?);
            reply().build(&())
        }
        _ => unknown_method(call),
    }
}

/// The method, if the call is for this object and interface.
pub fn method_of(call: &Message, path: &str, interface: &str) -> Option<String> {
    let header = call.header();
    let here = header.path().is_some_and(|other| other.as_str() == path)
        && header.interface().is_some_and(|other| other.as_str() == interface);
    header.member().filter(|_| here).map(|member| member.to_string())
}

pub fn unknown_method(call: &Message) -> zbus::Result<Message> {
    Message::error(&call.header(), "org.freedesktop.DBus.Error.UnknownMethod").build(&"unknown")
}

pub struct Kwin {
    pub address: String,
    /// The path of the Wayland socket.
    pub display: String,
    log: Arc<Mutex<Log>>,
    actions: Sender<Action>,
    runtime: Runtime,
    _listener: Option<UnixListener>,
    _bus: Bus,
    _directory: TempDir,
}

impl Kwin {
    pub fn start() -> Self {
        let directory = tempfile::tempdir().unwrap();
        let display = directory.path().join("wayland");
        let listener = UnixListener::bind(&display).unwrap();
        Self::with(display.to_str().unwrap(), Some(listener), directory)
    }

    /// The stand-in next to a Wayland socket that something else serves.
    pub fn beside(display: &str) -> Self {
        Self::with(display, None, tempfile::tempdir().unwrap())
    }

    fn with(display: &str, listener: Option<UnixListener>, directory: TempDir) -> Self {
        let (bus, address) = Bus::start(directory.path());
        let log = Arc::new(Mutex::new(Log::default()));
        let (actions, asked) = channel();
        let eis = Eis {
            log: Arc::clone(&log),
            touch: true,
            keymap: Some(crate::xkb::keymap("us", "", "")),
            descriptor: None,
            on_bind: None,
            connection: None,
            seat: None,
            devices: Vec::new(),
            made: HashMap::new(),
            hooks: HashMap::new(),
            timers: Vec::new(),
            stopped: false,
        };
        thread::spawn(move || eis.serve(&asked));
        let runtime = Builder::new_multi_thread().worker_threads(1).enable_all().build().unwrap();
        let kwin = Self {
            address,
            display: display.to_owned(),
            log: Arc::clone(&log),
            actions: actions.clone(),
            runtime,
            _listener: listener,
            _bus: bus,
            _directory: directory,
        };
        kwin.serve("org.kde.KWin", move |call| remote_desktop(call, &log, &actions));
        kwin
    }

    /// Own `name` on the bus and answer every call to it.
    pub fn serve(
        &self,
        name: &'static str,
        mut answer: impl FnMut(&Message) -> zbus::Result<Message> + Send + 'static,
    ) {
        self.runtime.block_on(async {
            let builder = zbus::connection::Builder::address(&*self.address);
            let connection = builder.build().await.unwrap();
            let mut messages = MessageStream::from(&connection);
            connection.request_name(name).await.unwrap();
            self.runtime.spawn(async move {
                while let Some(Ok(message)) = messages.next().await {
                    if message.message_type() == zbus::message::Type::MethodCall {
                        connection.send(&answer(&message).unwrap()).await.unwrap();
                    }
                }
            });
        });
    }

    /// `session_connect` to this stand-in, and what it answers.
    pub fn connect(&self, server: &mut Server) -> Value {
        let desktop = json!({"dbus_address": self.address, "wayland_display": self.display});
        server.result("session_connect", &desktop)
    }

    /// A server with a session on this stand-in, whose input works.
    pub fn connected(&self) -> Server {
        let mut server = Server::start(&[]);
        let session = self.connect(&mut server);
        assert_eq!(session["input_backend"], "eis", "{session}");
        server
    }

    /// Run `action` after all that the client sent until now, and send what it causes.
    pub fn run(&self, action: impl FnOnce(&mut Eis) + Send + 'static) {
        let (sender, done) = channel();
        let acting = move |eis: &mut Eis| {
            action(eis);
            if let Some((context, _)) = &eis.connection {
                let _ = context.flush();
            }
            sender.send(()).unwrap();
        };
        self.actions.send(Box::new(acting)).unwrap();
        done.recv_timeout(TIMEOUT).expect("the stand-in for KWin works");
    }

    pub fn log(&self) -> MutexGuard<'_, Log> {
        self.run(|_| {});
        self.log.lock().unwrap()
    }

    pub fn forget(&self) {
        self.log().events.clear();
    }

    /// The events so far that `wanted` accepts by name.
    pub fn events(&self, wanted: impl Fn(&str) -> bool) -> Vec<Event> {
        self.log().events.iter().filter(|event| wanted(event.name)).cloned().collect()
    }

    /// The name and device of every event but starts and stops.
    pub fn reached(&self) -> Vec<(&'static str, String)> {
        let events = self.events(|name| !matches!(name, "start" | "stop"));
        events.into_iter().map(|event| (event.name, event.device)).collect()
    }

    /// The devices of the events called `name`, in alphabetical order.
    pub fn devices(&self, name: &str) -> Vec<String> {
        let mut devices: Vec<_> =
            self.events(|event| event == name).into_iter().map(|event| event.device).collect();
        devices.sort();
        devices
    }

    /// The presses and releases of keys and buttons.
    pub fn controls(&self) -> Vec<(u32, bool)> {
        let events = self.events(|name| matches!(name, "key" | "button"));
        events.into_iter().map(|event| event.control).collect()
    }

    pub fn wait_for(&self, what: &str, condition: impl Fn(&Log) -> bool) {
        let deadline = Instant::now() + TIMEOUT;
        while !condition(&self.log()) {
            assert!(Instant::now() < deadline, "waited in vain for {what}");
            thread::sleep(Duration::from_millis(5));
        }
    }
}

impl Drop for Kwin {
    fn drop(&mut self) {
        let _ = self.actions.send(Box::new(|eis| eis.stopped = true));
    }
}

impl Log {
    pub fn count(&self, name: &str) -> usize {
        self.events.iter().filter(|event| event.name == name).count()
    }
}
