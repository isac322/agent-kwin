//! Reads a D-Bus service file's `Exec=` command the way dbus-daemon does.
//!
//! dbus-daemon reads the key with its desktop-file parser (`bus/desktop-file.c`), which
//! unescapes `\s`, `\t`, `\n`, `\r` and `\\`, then splits the value with
//! `_dbus_shell_parse_argv` (`dbus/dbus-shell.c`): shell-like quotes and backslash escapes, `#`
//! comments, and no expansion of any kind. A file or command dbus-daemon rejects is `None` here.

use std::collections::HashMap;
use std::env;
use std::ffi::{CString, OsStr};
use std::fs::{self, File};
use std::io::{self, Read};
use std::path::Path;
use std::ptr;

use rustix::fs::{Mode, OFlags};
use rustix::io::Errno;

use crate::session::{A11Y_BUS_NAME, ATSPI_REGISTRY_BUS_NAME};

/// dbus-daemon ignores a service file larger than this.
const MAX_SERVICE_FILE_BYTES: usize = 128 * 1024;
const SERVICE_SECTION: &str = "D-BUS Service";
const DEFAULT_DATA_DIRS: &str = "/usr/local/share:/usr/share";

/// Resolve and exec the supervisor's fixed `launcher` or `registry` role.
///
/// Returns an exit code only when the program could not be started.
pub fn main(args: &[String]) -> i32 {
    let [role] = args else { return 2 };
    let data_dirs = env::var_os("XDG_DATA_DIRS")
        .filter(|dirs| !dirs.is_empty())
        .unwrap_or_else(|| DEFAULT_DATA_DIRS.into());
    let registry = || service_argv("accessibility-services", ATSPI_REGISTRY_BUS_NAME, &data_dirs);
    let argv = match role.as_str() {
        // A launcher without a registry is useless, so both must resolve before it starts.
        "launcher" => registry().and_then(|_| service_argv("services", A11Y_BUS_NAME, &data_dirs)),
        "registry" => registry(),
        _ => return 2,
    };
    let Some(argv) = argv else { return 1 };
    eprintln!("AT-SPI direct start failed: {}", exec(&argv));
    1
}

/// Replace this process with `argv`, returning only the error.
///
/// `Command::exec` is no option: it goes through `execvp`, which hands a program without a
/// `#!` line to a shell. dbus-daemon refuses such a program, and so does this.
fn exec(argv: &[String]) -> io::Error {
    // Joined to ".", so that a bare name is a path like any other.
    let program = Path::new(".").join(&argv[0]).into_os_string().into_encoded_bytes();
    let (Ok(program), Ok(argv)) = (
        CString::new(program),
        argv.iter().map(|arg| CString::new(arg.as_str())).collect::<Result<Vec<_>, _>>(),
    ) else {
        return io::ErrorKind::InvalidInput.into();
    };
    let argv: Vec<_> = argv.iter().map(|arg| arg.as_ptr()).chain([ptr::null()]).collect();
    // SAFETY: both pointers are valid NUL-terminated strings and arrays that outlive the call.
    // Rust ignores SIGPIPE at startup and an ignored signal stays ignored across exec.
    unsafe {
        libc::signal(libc::SIGPIPE, libc::SIG_DFL);
        libc::execv(program.as_ptr(), argv.as_ptr());
    }
    io::Error::last_os_error()
}

/// The argv of the first matching service file under the XDG data roots, with a non-empty
/// program.
fn service_argv(subdir: &str, name: &str, data_dirs: &OsStr) -> Option<Vec<String>> {
    for data_dir in env::split_paths(data_dirs).filter(|dir| !dir.as_os_str().is_empty()) {
        let path = data_dir.join("dbus-1").join(subdir).join(format!("{name}.service"));
        match read_service_file(&path) {
            Ok(Some(data)) => {
                return service_file_argv(&data, name).filter(|argv| !argv[0].is_empty());
            }
            Ok(None) => {}
            // Only a missing or invalid path moves on to the next root; any other failure
            // closes the direct start.
            Err(error) => match error.raw_os_error().map(Errno::from_raw_os_error) {
                Some(Errno::NOENT | Errno::NOTDIR | Errno::BADF | Errno::LOOP) => {}
                _ => return None,
            },
        }
    }
    None
}

/// The content of a regular file, cut just past the size limit; `None` for any other file type.
fn read_service_file(path: &Path) -> io::Result<Option<Vec<u8>>> {
    // Checked before opening too, because opening a device can have side effects.
    if !fs::metadata(path)?.is_file() {
        return Ok(None);
    }
    let flags = OFlags::RDONLY | OFlags::NONBLOCK | OFlags::CLOEXEC | OFlags::NOCTTY;
    let file = File::from(rustix::fs::open(path, flags, Mode::empty())?);
    if !file.metadata()?.is_file() {
        return Ok(None);
    }
    let mut data = Vec::new();
    file.take(MAX_SERVICE_FILE_BYTES as u64 + 1).read_to_end(&mut data)?;
    Ok(Some(data))
}

/// The argv (never empty) dbus-daemon would execute to activate bus name `name` from this file.
fn service_file_argv(data: &[u8], name: &str) -> Option<Vec<String>> {
    if data.len() > MAX_SERVICE_FILE_BYTES || data.contains(&0) {
        return None;
    }
    let group = service_group(std::str::from_utf8(data).ok()?)?;
    if group.get("Name")? != name {
        return None;
    }
    parse_exec(group.get("Exec")?)
}

/// The unescaped keys of the first `[D-BUS Service]` group; the first occurrence of a key wins.
fn service_group(text: &str) -> Option<HashMap<&str, String>> {
    let mut in_group = false;
    let mut seen_service_section = false;
    let mut in_first_service_section = false;
    let mut group = HashMap::new();
    // dbus-daemon ends a line at \n, \r\n or \r. Splitting \r\n in two only adds a blank line.
    for line in text.split(['\n', '\r']) {
        if let Some(header) = line.strip_prefix('[') {
            let section = header.strip_suffix(']')?;
            let valid = |char| matches!(char, ' '..='~') && char != '[' && char != ']';
            if section.is_empty() || !section.chars().all(valid) {
                return None;
            }
            in_group = true;
            in_first_service_section = section == SERVICE_SECTION && !seen_service_section;
            seen_service_section |= section == SERVICE_SECTION;
            continue;
        }
        if line.trim_matches([' ', '\t', '\x0c']).is_empty() || line.starts_with('#') {
            continue;
        }
        if !in_group {
            return None;
        }
        let key_end = line
            .find(|char: char| !char.is_ascii_alphanumeric() && char != '-')
            .unwrap_or(line.len());
        let (key, rest) = line.split_at(key_end);
        if key.is_empty() {
            return None;
        }
        // A localized key, which dbus-daemon ignores.
        if rest.starts_with('[') {
            continue;
        }
        let value = rest.trim_start_matches(' ').strip_prefix('=')?;
        let value = unescape_value(value.trim_start_matches(' '))?;
        if in_first_service_section {
            group.entry(key).or_insert(value);
        }
    }
    Some(group)
}

fn unescape_value(value: &str) -> Option<String> {
    let mut out = String::with_capacity(value.len());
    let mut chars = value.chars();
    while let Some(char) = chars.next() {
        out.push(match char {
            '\\' => match chars.next()? {
                's' => ' ',
                't' => '\t',
                'n' => '\n',
                'r' => '\r',
                '\\' => '\\',
                _ => return None,
            },
            other => other,
        });
    }
    Some(out)
}

/// Split an `Exec=` value into the argv dbus-daemon would execute.
fn parse_exec(command: &str) -> Option<Vec<String>> {
    tokenize(command)?.iter().map(|token| unquote(token)).collect()
}

/// What the tokenizer is inside of.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Inside {
    Nothing,
    Escape,
    /// Right after the `#`: dbus-daemon rejects a command that ends here.
    CommentStart,
    Comment,
    Quote(char),
}

/// Split into tokens that keep their quotes and escapes for [`unquote`].
fn tokenize(command: &str) -> Option<Vec<String>> {
    let mut tokens = Vec::new();
    let mut token = String::new();
    let mut inside = Inside::Nothing;
    // True while the run of backslashes ending at the current character has an odd length,
    // which marks an escaped double quote inside double quotes.
    let mut escaped = false;
    for char in command.chars() {
        match inside {
            Inside::Escape => {
                // A backslash-newline becomes nothing.
                if char != '\n' {
                    token.extend(['\\', char]);
                }
                inside = Inside::Nothing;
            }
            // The newline that ends a comment is swallowed with it.
            Inside::CommentStart | Inside::Comment => {
                inside = if char == '\n' { Inside::Nothing } else { Inside::Comment };
            }
            Inside::Quote(quote) => {
                if char == quote && !(quote == '"' && escaped) {
                    inside = Inside::Nothing;
                }
                token.push(char);
            }
            Inside::Nothing => match char {
                '\n' => tokens.push(std::mem::take(&mut token)),
                ' ' | '\t' => {
                    if !token.is_empty() {
                        tokens.push(std::mem::take(&mut token));
                    }
                }
                '\'' | '"' => {
                    token.push(char);
                    inside = Inside::Quote(char);
                }
                '#' => inside = Inside::CommentStart,
                '\\' => inside = Inside::Escape,
                other => token.push(other),
            },
        }
        escaped = char == '\\' && !escaped;
    }
    // dbus-daemon delimits the last token unconditionally, so trailing blanks yield a final
    // empty argument.
    tokens.push(token);
    matches!(inside, Inside::Nothing | Inside::Comment).then_some(tokens)
}

fn unquote(token: &str) -> Option<String> {
    let mut out = String::with_capacity(token.len());
    let mut chars = token.chars();
    while let Some(char) = chars.next() {
        match char {
            '\\' => out.extend(chars.next().filter(|char| *char != '\n')),
            '\'' => loop {
                match chars.next()? {
                    '\'' => break,
                    other => out.push(other),
                }
            },
            '"' => loop {
                match chars.next()? {
                    '"' => break,
                    '\\' => {
                        let next = chars.next()?;
                        if !matches!(next, '"' | '\\' | '`' | '$' | '\n') {
                            out.push('\\');
                        }
                        out.push(next);
                    }
                    other => out.push(other),
                }
            },
            other => out.push(other),
        }
    }
    Some(out)
}

/// Every expected value was observed from dbus-daemon 1.16 activating a service file with that
/// `Exec=` line on a private bus.
#[cfg(test)]
mod tests {
    use std::fs::Permissions;
    use std::os::unix::fs::{PermissionsExt, symlink};
    use std::process::{Command, Output};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::{Arc, mpsc};
    use std::thread;
    use std::time::{Duration, Instant};

    use rustix::fs::{CWD, FileType, RenameFlags, mknodat, renameat_with};
    use tempfile::TempDir;

    use super::*;

    const NAME: &str = "org.example.Test";

    fn argv(text: &str) -> Option<Vec<String>> {
        service_file_argv(text.as_bytes(), NAME)
    }

    fn service(exec: &str) -> String {
        format!("[D-BUS Service]\nName={NAME}\nExec={exec}\n")
    }

    #[test]
    fn argv_matches_dbus_activation() {
        let cases: &[(&str, &[&str])] = &[
            ("/bin/x a b", &["/bin/x", "a", "b"]),
            (
                r#""/opt/dir with space/x" --label="two words""#,
                &["/opt/dir with space/x", "--label=two words"],
            ),
            (r#"/bin/x 'x y' "z\\"w" back\\ slash"#, &["/bin/x", "x y", "z\"w", "back slash"]),
            (r#"/bin/x "a\\$b\\`c\\\\d\\qe" 'n\\o'"#, &["/bin/x", r"a$b`c\d\qe", r"n\o"]),
            (r"/bin/x a\sb c", &["/bin/x", "a", "b", "c"]),
            (r"/bin/x a\\\nb c\nd", &["/bin/x", "ab", "c", "d"]),
            (r#"/bin/x "x\\\ny" 'p\nq'"#, &["/bin/x", "x\ny", "p\nq"]),
            (r#"/bin/x "\\\\" "\\\\\\"""#, &["/bin/x", r"\", r#"\""#]),
            ("/bin/x\ta\t\tb", &["/bin/x", "a", "b"]),
            (r#"/bin/x "a"b'c'd"#, &["/bin/x", "abcd"]),
            (r#"/bin/x "it's" 'say "hi"'"#, &["/bin/x", "it's", "say \"hi\""]),
            (r#"/bin/x \\'a\\' \\"b"#, &["/bin/x", "'a'", "\"b"]),
            (r#"/bin/x '' """#, &["/bin/x", "", ""]),
            // A comment runs to the next newline, which it swallows; a # inside a word starts
            // one too, unless quoted or escaped.
            ("/bin/x a#b c", &["/bin/x", "a"]),
            (r"/bin/x #\nnext line", &["/bin/x", "next", "line"]),
            (r##"/bin/x a\\#b "#" '#'"##, &["/bin/x", "a#b", "#", "#"]),
            // The last token is always delimited, so trailing blanks and a trailing comment
            // leave a final empty argument.
            ("/bin/x trailing ", &["/bin/x", "trailing", ""]),
            ("/bin/x x #comment here", &["/bin/x", "x", ""]),
            // Nothing is expanded.
            (
                "/bin/x $HOME ~ *.txt `id` $(id)",
                &["/bin/x", "$HOME", "~", "*.txt", "`id`", "$(id)"],
            ),
        ];
        for (exec, expected) in cases {
            assert_eq!(argv(&service(exec)).as_deref(), Some(&to_strings(expected)[..]), "{exec}");
        }
    }

    fn to_strings(items: &[&str]) -> Vec<String> {
        items.iter().map(ToString::to_string).collect()
    }

    #[test]
    fn commands_dbus_rejects_are_rejected() {
        for exec in [
            r#"/bin/x unclosed""#,
            "/bin/x end#",
            r"/bin/x \\",
            // Escapes the desktop-file layer rejects.
            r#"/bin/x \""#,
            r"/bin/x \$",
            r"/bin/x \",
        ] {
            assert_eq!(argv(&service(exec)), None, "{exec}");
        }
    }

    #[test]
    fn only_the_first_exec_of_the_first_service_group_counts() {
        let text = "# comment\n\n\
            [Other]\nExec=/bin/other\n\
            [D-BUS Service]\nName=org.example.Test\nExec[fr]=/bin/localized\n\
            Exec = /bin/first\nExec=/bin/second\n\
            [D-BUS Service]\nExec=/bin/third\n";
        assert_eq!(argv(text), Some(to_strings(&["/bin/first"])));
    }

    #[test]
    fn malformed_service_files_are_rejected() {
        for text in [
            "Name=org.example.Test\nExec=/bin/x\n",
            "[D-BUS Service]\nName=org.example.Test\n  Exec=/bin/x\n",
            "[D-BUS Service\nName=org.example.Test\nExec=/bin/x\n",
            "[]\n[D-BUS Service]\nName=org.example.Test\nExec=/bin/x\n",
            "[D-BUS Service]\nName=org.example.Test\nExec /bin/x\n",
            "[D-BUS Service]\nName=org.example.Test\nComment=bad\\escape\nExec=/bin/x\n",
            // A file activates only the name it declares, in its first service group.
            "[D-BUS Service]\nExec=/bin/x\n",
            "[D-BUS Service]\nName=org.example.Other\nExec=/bin/x\n",
            "[D-BUS Service]\nExec=/bin/x\n[D-BUS Service]\nName=org.example.Test\n",
            "[D-BUS Service]\nName=org.example.Test\n[D-BUS Service]\nExec=/bin/x\n",
            "[D-BUS Service]\nName=org.example.Test\nExec=/bin/x\n# executed\0\n",
            "[D-BUS Service]\nName=org.example.Test\nExec=/bin/x\nDescription[en]=executed\0\n",
        ] {
            assert_eq!(argv(text), None, "{text:?}");
        }
    }

    #[test]
    fn files_dbus_ignores_are_rejected() {
        let valid = service("/bin/x").into_bytes();
        let not_utf8 = [&b"# \xff\n"[..], &valid].concat();
        assert_eq!(service_file_argv(&not_utf8, NAME), None);

        let mut largest = vec![b'#'; MAX_SERVICE_FILE_BYTES - valid.len() - 1];
        largest.push(b'\n');
        largest.extend(&valid);
        assert_eq!(service_file_argv(&largest, NAME), Some(to_strings(&["/bin/x"])));
        largest.insert(0, b'#');
        assert_eq!(service_file_argv(&largest, NAME), None);
    }

    #[test]
    fn line_endings_follow_dbus() {
        let text = b"[D-BUS Service]\r\nExec=/bin/x a\rName=n\r\n";
        assert_eq!(service_file_argv(text, "n"), Some(to_strings(&["/bin/x", "a"])));
    }

    #[test]
    fn the_first_data_root_with_the_file_decides() {
        let root = tempfile::tempdir().unwrap();
        let write = |data_dir: &str, content: &str| {
            let dir = root.path().join(data_dir).join("dbus-1/services");
            fs::create_dir_all(&dir).unwrap();
            fs::write(dir.join(format!("{NAME}.service")), content).unwrap();
        };
        let lookup = |dirs: &[&str]| {
            let dirs = env::join_paths(dirs.iter().map(|dir| root.path().join(dir))).unwrap();
            service_argv("services", NAME, &dirs)
        };
        write("good", &service("/bin/x"));
        write("broken", "Exec");

        assert_eq!(lookup(&["missing", "good"]), Some(to_strings(&["/bin/x"])));
        assert_eq!(lookup(&["broken", "good"]), None);
        assert_eq!(lookup(&["missing"]), None);
    }

    fn make_fifo(path: &Path) {
        mknodat(CWD, path, FileType::Fifo, Mode::RWXU, 0).unwrap();
    }

    /// The argv found with the service file in the second data root and `prepare`d in the first.
    fn lookup_past(prepare: impl Fn(&Path)) -> Option<Vec<String>> {
        let root = tempfile::tempdir().unwrap();
        let dirs = ["first", "second"].map(|dir| root.path().join(dir));
        let [first, second] =
            dirs.each_ref().map(|dir| dir.join(format!("dbus-1/services/{NAME}.service")));
        fs::create_dir_all(first.parent().unwrap()).unwrap();
        fs::create_dir_all(second.parent().unwrap()).unwrap();
        fs::write(&second, service("/bin/second")).unwrap();
        prepare(&first);
        service_argv("services", NAME, &env::join_paths(&dirs).unwrap())
    }

    #[test]
    fn only_what_is_no_service_file_is_passed_over() {
        let passed_over: [fn(&Path); 6] = [
            |_| (),
            |path| {
                fs::remove_dir(path.parent().unwrap()).unwrap();
                fs::write(path.parent().unwrap(), "no directory").unwrap();
            },
            |path| symlink("missing", path).unwrap(),
            |path| symlink(path, path).unwrap(),
            |path| fs::create_dir(path).unwrap(),
            make_fifo,
        ];
        for (index, prepare) in passed_over.into_iter().enumerate() {
            assert_eq!(lookup_past(prepare), Some(to_strings(&["/bin/second"])), "{index}");
        }

        let linked = lookup_past(|path| {
            let target = path.with_file_name("target");
            fs::write(&target, service("/bin/first")).unwrap();
            symlink(target, path).unwrap();
        });
        assert_eq!(linked, Some(to_strings(&["/bin/first"])));

        if rustix::process::geteuid().is_root() {
            return;
        }
        let deny = |path: &Path| fs::set_permissions(path, Permissions::from_mode(0o0)).unwrap();
        let unreadable = lookup_past(|path| {
            fs::write(path, service("/bin/first")).unwrap();
            deny(path);
        });
        assert_eq!(unreadable, None);
        let unsearchable = lookup_past(|path| {
            fs::write(path, service("/bin/first")).unwrap();
            deny(path.parent().unwrap());
        });
        assert_eq!(unsearchable, None);
    }

    #[test]
    fn a_huge_file_is_read_to_just_past_the_limit() {
        let file = tempfile::NamedTempFile::new().unwrap();
        file.as_file().set_len(1 << 40).unwrap();
        let data = read_service_file(file.path()).unwrap().unwrap();
        assert_eq!(data.len(), MAX_SERVICE_FILE_BYTES + 1);
    }

    /// Between the look at the path and the opening of it, the file can become a FIFO.
    #[test]
    fn a_fifo_that_replaces_the_file_does_not_block() {
        let root = tempfile::tempdir().unwrap();
        let [path, fifo] = ["service", "fifo"].map(|name| root.path().join(name));
        fs::write(&path, "text").unwrap();
        make_fifo(&fifo);

        let (sender, finished) = mpsc::channel();
        let swapped = Arc::new(AtomicBool::new(false));
        let (read_path, done) = (path.clone(), Arc::clone(&swapped));
        // Never joined: a reader that is stuck stays so.
        thread::spawn(move || {
            while !done.load(Ordering::Relaxed) {
                let read = read_service_file(&read_path).unwrap();
                assert!(read.is_none_or(|data| data == b"text"));
            }
            sender.send(()).unwrap();
        });
        // Long enough for many swaps at the one moment that matters.
        let started = Instant::now();
        while started.elapsed() < Duration::from_millis(500) {
            renameat_with(CWD, &path, CWD, &fifo, RenameFlags::EXCHANGE).unwrap();
        }
        swapped.store(true, Ordering::Relaxed);
        finished.recv_timeout(Duration::from_secs(10)).expect("the reader is stuck or failed");
    }

    const ROLES: [(&str, &str, &str); 2] = [
        ("launcher", "services", A11Y_BUS_NAME),
        ("registry", "accessibility-services", ATSPI_REGISTRY_BUS_NAME),
    ];

    /// The service files of both roles, and programs that record how they were executed.
    struct Services {
        root: TempDir,
    }

    impl Services {
        fn new() -> Self {
            let services = Self { root: tempfile::tempdir().unwrap() };
            fs::create_dir_all(services.path("elsewhere")).unwrap();
            for (role, subdir, _) in ROLES {
                fs::create_dir_all(services.path(&format!("dbus-1/{subdir}"))).unwrap();
                services.write_exec(role, &services.path(role).display().to_string());
                services.write_program(role, "#!/bin/sh\n");
            }
            services
        }

        fn path(&self, name: &str) -> std::path::PathBuf {
            self.root.path().join(name)
        }

        fn service_file(&self, role: &str) -> std::path::PathBuf {
            let (_, subdir, name) = ROLES.into_iter().find(|entry| entry.0 == role).unwrap();
            self.path(&format!("dbus-1/{subdir}/{name}.service"))
        }

        fn write_exec(&self, role: &str, command: &str) {
            let (_, _, name) = ROLES.into_iter().find(|entry| entry.0 == role).unwrap();
            let text = format!("[D-BUS Service]\nName={name}\nExec={command}\n");
            fs::write(self.service_file(role), text).unwrap();
        }

        /// A program that writes its arguments and descriptors to `<name>.record`.
        fn write_program(&self, name: &str, first_line: &str) {
            let record = self.path(&format!("{name}.record")).display().to_string();
            let text = format!(
                "{first_line}printf '%s\\n' \"$@\" > '{record}'\n\
                 for fd in /proc/$$/fd/*; do readlink $fd; done > '{record}.fds'\nexit 23\n"
            );
            // The shell writes the file: one that this process has open for writing may be
            // inherited by the child of another test, and could not be executed then.
            let script = r#"printf %s "$2" > "$1" && chmod 755 "$1""#;
            let path = self.path(name);
            let status = Command::new("sh").args(["-c", script, "sh"]).arg(path).arg(text).status();
            assert!(status.unwrap().success());
        }

        /// The arguments that the program `name` was executed with since the last question.
        fn executed(&self, name: &str) -> Option<String> {
            let record = self.path(&format!("{name}.record"));
            let text = fs::read_to_string(&record).ok()?;
            fs::remove_file(record).unwrap();
            Some(text)
        }

        /// Run [`main`] in a process of its own, which the service replaces.
        fn run(&self, role: &str) -> Output {
            Command::new(env::current_exe().unwrap())
                .args(["--nocapture", "--exact"])
                .arg("service_file::tests::a_role_executes_its_own_service")
                .env(ROLE, role)
                .env("XDG_DATA_DIRS", self.root.path())
                .env("PATH", format!("{}:/usr/bin:/bin", self.path("elsewhere").display()))
                .current_dir(self.root.path())
                .output()
                .unwrap()
        }
    }

    const ROLE: &str = "AGENT_KWIN_TEST_ROLE";

    #[test]
    fn a_role_executes_its_own_service() {
        if let Some(role) = env::var_os(ROLE) {
            std::process::exit(main(&[role.into_string().unwrap()]));
        }
        let services = Services::new();
        for (role, other) in [("launcher", "registry"), ("registry", "launcher")] {
            let program = services.path(role).display().to_string();
            services.write_exec(role, &format!("{program} 'two words' $HOME ; *"));
            let output = services.run(role);
            // The exit code is the one of the service.
            assert_eq!(output.status.code(), Some(23), "{role}: {output:?}");
            assert_eq!(services.executed(role).as_deref(), Some("two words\n$HOME\n;\n*\n"));
            assert_eq!(services.executed(other), None);
            let descriptors = fs::read_to_string(services.path(&format!("{role}.record.fds")));
            let descriptors = descriptors.unwrap();
            assert!(!descriptors.is_empty() && !descriptors.contains("dbus-1"), "{descriptors}");
        }
    }

    #[test]
    fn a_launcher_needs_both_services() {
        for (role, broken) in
            [("launcher", "launcher"), ("launcher", "registry"), ("registry", "registry")]
        {
            let services = Services::new();
            services.write_exec(broken, "'unterminated");
            assert_eq!(services.run(role).status.code(), Some(1), "{role} {broken}");
            fs::remove_file(services.service_file(broken)).unwrap();
            assert_eq!(services.run(role).status.code(), Some(1), "{role} {broken}");
            assert_eq!([services.executed(role), services.executed(broken)], [None, None]);
        }
        for args in [&[][..], &[""], &["unknown"], &["--help"], &["launcher", "registry"]] {
            assert_eq!(main(&to_strings(args)), 2, "{args:?}");
        }
    }

    /// No builtin, no `PATH` lookup, and no shell for a file without `#!`.
    #[test]
    fn a_service_is_executed_without_a_shell() {
        let services = Services::new();
        services.write_program("elsewhere/helper", "#!/bin/sh\n");
        services.write_program("plain", "");
        let program = services.path("elsewhere/helper").display().to_string();
        for (command, error) in [
            ("helper".to_owned(), "No such file"),
            (format!("eval {program}"), "No such file"),
            (services.path("plain").display().to_string(), "Exec format error"),
        ] {
            services.write_exec("registry", &command);
            let output = services.run("registry");
            assert_eq!(output.status.code(), Some(1), "{command}: {output:?}");
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert!(stderr.contains("AT-SPI direct start failed: "), "{stderr}");
            assert!(stderr.contains(error), "{stderr}");
        }
        assert_eq!(
            [services.executed("elsewhere/helper"), services.executed("plain")],
            [None, None]
        );

        // Like dbus-daemon, relative to the working directory.
        services.write_program("eval", "#!/bin/sh\n");
        for command in ["./eval a", "eval a"] {
            services.write_exec("registry", command);
            assert_eq!(services.run("registry").status.code(), Some(23), "{command}");
            assert_eq!(services.executed("eval").as_deref(), Some("a\n"), "{command}");
        }
    }
}
