//! The X display of a virtual session: its number, sockets and access key.
//!
//! KWin can set these up itself, but then its Xwayland asks for no key, so that every user of the
//! computer can reach it, and a killed KWin leaves its files. So this does what Plasma's
//! `kwin_wayland_wrapper` does: it hands KWin sockets that already listen. KWin starts Xwayland
//! when the first client connects.

use std::fs::{self, DirBuilder, File, Permissions};
use std::io::{self, Read, Write};
use std::os::fd::OwnedFd;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::net::{SocketAddr, UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process;

use rustix::io::Errno;
use rustix::process::{Pid, test_kill_process};

/// The key's file, below the runtime directory of the session's services.
pub const AUTHORITY_FILE: &str = "xauthority";
const TEMP_DIR: &str = "/tmp";
const MAX_DISPLAYS: u32 = 1000;

/// A free display that this process has locked.
pub struct Display {
    pub name: String,
    pub sockets: [OwnedFd; 2],
}

impl Display {
    /// Take the first free display and write its key to `authority`.
    pub fn create(authority: &Path) -> Result<Self, String> {
        write_authority(authority)
            .map_err(|error| format!("cannot write {}: {error}", authority.display()))?;
        Self::create_in(Path::new(TEMP_DIR))
    }

    fn create_in(dir: &Path) -> Result<Self, String> {
        let failed = |error| format!("cannot create an X display in {}: {error}", dir.display());
        let socket_dir = dir.join(".X11-unix");
        match DirBuilder::new().mode(0o700).create(&socket_dir) {
            // Shared by all users, like the directory above it. The umask limits `mode`.
            Ok(()) => {
                fs::set_permissions(&socket_dir, Permissions::from_mode(0o1777)).map_err(failed)?
            }
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(failed(error)),
        }
        for number in 0..MAX_DISPLAYS {
            if !lock(dir, number).map_err(failed)? {
                continue;
            }
            match listen(&socket_path(dir, number)) {
                Ok(sockets) => return Ok(Self { name: format!(":{number}"), sockets }),
                Err(error) => {
                    let _ = fs::remove_file(lock_path(dir, number));
                    if error.kind() != io::ErrorKind::AddrInUse {
                        return Err(failed(error));
                    }
                }
            }
        }
        Err(format!("no X display below :{MAX_DISPLAYS} is free"))
    }
}

/// Remove the displays that the process `pid`, which has ended or is this one, has locked.
pub fn remove_displays(pid: u32) {
    remove_displays_in(Path::new(TEMP_DIR), pid);
}

fn remove_displays_in(dir: &Path, pid: u32) {
    for entry in fs::read_dir(dir).into_iter().flatten().flatten() {
        let name = entry.file_name();
        let number = name.to_str().and_then(|name| name.strip_prefix(".X")?.strip_suffix("-lock"));
        let Some(number) = number.and_then(|number| number.parse().ok()) else { continue };
        if lock_owner(&entry.path()) == Some(pid) {
            // The lock goes last: without it the display is free.
            let _ = fs::remove_file(socket_path(dir, number));
            let _ = fs::remove_file(entry.path());
        }
    }
}

fn lock_path(dir: &Path, number: u32) -> PathBuf {
    dir.join(format!(".X{number}-lock"))
}

fn socket_path(dir: &Path, number: u32) -> PathBuf {
    dir.join(format!(".X11-unix/X{number}"))
}

/// Lock a display the way X servers do. False if another one has it.
fn lock(dir: &Path, number: u32) -> io::Result<bool> {
    let path = lock_path(dir, number);
    if is_stale(&path) {
        let _ = fs::remove_file(&path);
    }
    // Complete before it has its name: another X server may take a lock without a pid for stale.
    let mut file = tempfile::Builder::new()
        .prefix(".agent-kwin-x-")
        .permissions(Permissions::from_mode(0o444))
        .tempfile_in(dir)?;
    writeln!(file, "{:>10}", process::id())?;
    match file.persist_noclobber(&path) {
        Ok(_) => Ok(true),
        Err(error) if error.error.kind() == io::ErrorKind::AlreadyExists => Ok(false),
        Err(error) => Err(error.error),
    }
}

fn lock_owner(path: &Path) -> Option<u32> {
    // Others can create files here: do not follow links, wait for a FIFO or read without end.
    let flags = (rustix::fs::OFlags::NOFOLLOW | rustix::fs::OFlags::NONBLOCK).bits();
    let file = File::options().read(true).custom_flags(flags.cast_signed()).open(path).ok()?;
    let mut text = String::new();
    file.take(32).read_to_string(&mut text).ok()?;
    text.trim().parse().ok()
}

fn is_stale(path: &Path) -> bool {
    let pid = lock_owner(path).and_then(|pid| Pid::from_raw(pid.cast_signed()));
    pid.is_some_and(|pid| test_kill_process(pid) == Err(Errno::SRCH))
}

/// Clients try the abstract socket, the file, or both. Both must be ours: an abstract one can
/// belong to an X server with another `/tmp`, and a file to one in another network namespace.
fn listen(path: &Path) -> io::Result<[OwnedFd; 2]> {
    let refused = |error: io::Error| error.kind() == io::ErrorKind::ConnectionRefused;
    if UnixStream::connect(path).is_err_and(refused) {
        fs::remove_file(path)?;
    }
    let name = SocketAddr::from_abstract_name(path.as_os_str().as_encoded_bytes())?;
    let abstract_socket = UnixListener::bind_addr(&name)?;
    Ok([UnixListener::bind(path)?.into(), abstract_socket.into()])
}

/// Write an Xauthority file with a new key, which is valid for every display. KWin 6.8 creates
/// a second one for its own clients, with a number that is not known here.
fn write_authority(path: &Path) -> io::Result<()> {
    const FAMILY_WILD: u16 = 0xffff;
    let mut key = [0; 16];
    File::open("/dev/urandom")?.read_exact(&mut key)?;
    let mut entry = FAMILY_WILD.to_be_bytes().to_vec();
    // The address and the display number, both empty.
    for field in [b"".as_slice(), b"", b"MIT-MAGIC-COOKIE-1", &key] {
        entry.extend((field.len() as u16).to_be_bytes());
        entry.extend(field);
    }
    File::options().write(true).create_new(true).mode(0o600).open(path)?.write_all(&entry)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_display_is_taken_once_and_given_back() {
        let dir = tempfile::tempdir().unwrap();
        let dir = dir.path();
        let first = Display::create_in(dir).unwrap();
        let second = Display::create_in(dir).unwrap();
        assert_eq!([&*first.name, &*second.name], [":0", ":1"]);
        assert_eq!(dir.join(".X11-unix").metadata().unwrap().permissions().mode() & 0o7777, 0o1777);
        let lock = fs::read_to_string(dir.join(".X0-lock")).unwrap();
        assert_eq!(lock, format!("{:>10}\n", process::id()));
        UnixStream::connect(dir.join(".X11-unix/X1")).unwrap();

        // Of a process that cannot exist.
        fs::write(dir.join(".X7-lock"), format!("{:>10}\n", i32::MAX)).unwrap();
        remove_displays_in(dir, process::id());
        assert_eq!(fs::read_dir(dir.join(".X11-unix")).unwrap().count(), 0);
        assert!(!dir.join(".X0-lock").exists() && !dir.join(".X1-lock").exists());
        assert!(dir.join(".X7-lock").exists());
    }

    #[test]
    fn what_a_dead_x_server_left_is_replaced_and_a_live_one_respected() {
        let dir = tempfile::tempdir().unwrap();
        let dir = dir.path();
        let sockets = dir.join(".X11-unix");
        fs::create_dir(&sockets).unwrap();
        // :0 lives but has no lock here, as in a container that mounts only the sockets.
        let live = UnixListener::bind(sockets.join("X0")).unwrap();
        // The owner of :1 is dead.
        fs::write(dir.join(".X1-lock"), format!("{:>10}\n", i32::MAX)).unwrap();
        drop(UnixListener::bind(sockets.join("X1")).unwrap());

        let display = Display::create_in(dir).unwrap();
        assert_eq!(display.name, ":1");
        assert!(!dir.join(".X0-lock").exists());
        UnixStream::connect(sockets.join("X0")).unwrap();
        drop(live);
    }

    #[test]
    fn the_key_is_private_and_new_every_time() {
        let dir = tempfile::tempdir().unwrap();
        let [a, b] = ["a", "b"].map(|name| dir.path().join(name));
        write_authority(&a).unwrap();
        write_authority(&b).unwrap();
        assert_eq!(a.metadata().unwrap().permissions().mode() & 0o777, 0o600);
        let [a, b] = [a, b].map(|path| fs::read(path).unwrap());
        assert!(a.starts_with(b"\xff\xff\0\0\0\0\0\x12MIT-MAGIC-COOKIE-1\0\x10"));
        assert_eq!(a.len(), 44);
        assert_ne!(a, b);
    }
}
