//! `agent-kwin repl`: its replies, its end on a signal, and line editing on a terminal.

use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::process::Stdio;
use std::thread::sleep;
use std::time::{Duration, Instant};

use rustix::event::{PollFd, PollFlags, poll};
use rustix::fs::{Mode, OFlags, open};
use rustix::process::{Pid, Signal, kill_process};
use rustix::pty::{OpenptFlags, grantpt, openpt, ptsname, unlockpt};
use rustix::termios::tcgetattr;

use crate::program::{Process, agent_kwin, listing, name, output, start};

/// The replies and the errors of a prompt that reads `lines` from a pipe.
fn repl(lines: &[&str]) -> (String, String) {
    output(&mut agent_kwin(&["repl"]), lines.join("\n") + "\n")
}

#[test]
fn a_mistake_prints_one_error_and_the_next_command_runs() {
    let (replies, errors) = repl(&[
        "clipboard_write value",
        "session_info",
        "keyboard_type text='unterminated",
        "screen_capture max_edge=abc",
        "clipboard_write nope=1",
        "keyboard_type text=héllo€!",
        r#"pointer_click target='{"x":"a","y":1}' count=4"#,
        "session_info",
    ]);
    assert_eq!(replies, "No session running.\n".repeat(2));
    assert_eq!(
        errors,
        "Error: Invalid argument: \"value\" (expected key=value)\n\
         Error: Invalid command: a quote is not closed\n\
         Error: Invalid value for max_edge: expected an integer, got 'abc'\n\
         Error: Unknown argument \"nope\" for clipboard_write.\nValid arguments: text.\n\
         Error: keyboard_type cannot type \"é\" (U+00E9), \"€\" (U+20AC).\n\
         Retry with method=\"unicode\".\n\
         Error: Invalid arguments for pointer_click: target.x must be an integer; \
         count must be at most 3\n"
    );
}

#[test]
fn a_failed_operation_prints_one_error_line() {
    let line = "session_connect dbus_address=unix:path=/nonexistent wayland_display=none";
    let (replies, errors) = repl(&[line]);
    assert_eq!(replies, "");
    let start = "Error: Cannot reach KWin on D-Bus (unix:path=/nonexistent): ";
    assert!(errors.starts_with(start) && errors.find('\n') == Some(errors.len() - 1), "{errors}");
}

#[test]
fn a_mistyped_boolean_starts_nothing() {
    let directory = tempfile::tempdir().unwrap();
    let started = directory.path().join("started");
    for name in ["kwin_wayland", "dbus-daemon"] {
        let stub = directory.path().join(name);
        fs::write(&stub, format!("#!/bin/sh\necho {name} >> {}\nexit 1\n", started.display()))
            .unwrap();
        fs::set_permissions(stub, PermissionsExt::from_mode(0o755)).unwrap();
    }
    let start = |value: &str| {
        let path = format!("{}:/usr/bin:/bin", directory.path().display());
        let mut command = agent_kwin(&["repl"]);
        command.env("PATH", path).env("XDG_RUNTIME_DIR", directory.path());
        output(&mut command, format!("session_start enable_clipboard={value}\n")).1
    };
    let error = start("banana");
    assert_eq!(
        error,
        "Error: Invalid value for enable_clipboard: expected true/false, 1/0 or yes/no, \
         got 'banana'\n"
    );
    assert!(!started.exists());
    // The stubs do record a start: the same command without the mistake reaches them.
    assert!(start("true").starts_with("Error: "));
    assert!(started.exists());
}

#[test]
fn the_commands_are_the_tools() {
    let (text, _) = repl(&["help", "launch_app command=kcalc", "nosuchtool", "quit", "nosuchtool"]);
    let [title, commands, rest] = text.split("\n\n").collect::<Vec<_>>()[..] else {
        panic!("{text}")
    };
    assert_eq!(title, "Available commands:");
    let summaries: Vec<(&str, &str)> = commands
        .lines()
        .map(|line| line.trim_start().split_once(' ').unwrap())
        .map(|(name, summary)| (name, summary.trim_start()))
        .collect();
    let tools = listing(&[]);
    assert_eq!(summaries.len(), tools.len());
    let summaries: BTreeMap<_, _> = summaries.into_iter().collect();
    for tool in &tools {
        assert!(tool["description"].as_str().unwrap().starts_with(summaries[name(tool)]), "{tool}");
    }

    let [help, quit, removed, unknown] = rest.lines().collect::<Vec<_>>()[..] else {
        panic!("{rest}")
    };
    assert!(help.trim_start().starts_with("help <command> "), "{help}");
    assert!(quit.trim_start().starts_with("quit "), "{quit}");
    assert!(removed.contains("Removed in kwin-mcp 1.0; use app_launch("), "{removed}");
    assert_eq!(unknown, "Unknown command: nosuchtool. Type 'help' for available commands.");
}

#[test]
fn the_help_of_a_tool_types_every_argument() {
    for tool in listing(&[]) {
        let (text, _) = repl(&[&format!("help {}", name(&tool))]);
        let schema = &tool["inputSchema"];
        let required = schema["required"].as_array().cloned().unwrap_or_default();
        let mut arguments =
            text.lines().filter_map(|line| line.strip_prefix("  ")).filter_map(|line| {
                let (argument, r#type) = line.split_once(": ")?;
                let is_name = argument.chars().all(|c| c.is_alphanumeric() || c == '_');
                is_name.then_some((argument, r#type))
            });
        for argument in schema["properties"].as_object().unwrap().keys() {
            let (documented, r#type) = arguments.next().unwrap_or_else(|| panic!("{text}"));
            assert_eq!(documented, argument, "{text}");
            assert!(!r#type.starts_with(' '), "{argument} has no type: {text}");
            let must = required.contains(&argument.as_str().into());
            assert_eq!(r#type.ends_with(" (required)"), must, "{argument}: {text}");
            assert!(must || r#type.ends_with(" (optional)") || r#type.contains(" = "), "{text}");
        }
        assert_eq!(arguments.next(), None, "{text}");
    }
}

/// The exit code of a process that ends by itself.
fn exit_code(process: &mut Process) -> Option<i32> {
    let start = Instant::now();
    loop {
        if let Some(status) = process.child.try_wait().unwrap() {
            return status.code();
        }
        assert!(start.elapsed() < Duration::from_secs(10), "it still runs");
        sleep(Duration::from_millis(10));
    }
}

#[test]
fn a_shutdown_signal_ends_the_prompt() {
    for signal in [Signal::TERM, Signal::HUP, Signal::INT] {
        let mut command = agent_kwin(&["repl"]);
        let mut process = start(command.stdin(Stdio::piped()).stdout(Stdio::piped()));
        let mut stdin = process.child.stdin.take().unwrap();
        let mut stdout = BufReader::new(process.child.stdout.take().unwrap());
        stdin.write_all(b"session_info\n").unwrap();
        // The answer proves that the signal handlers are installed.
        let mut text = String::new();
        stdout.read_line(&mut text).unwrap();
        assert_eq!(text, "No session running.\n");
        kill_process(Pid::from_child(&process.child), signal).unwrap();
        assert_eq!(exit_code(&mut process), Some(0), "{signal:?}");
        stdout.read_to_string(&mut text).unwrap();
        assert!(text.contains("Interrupted."), "{signal:?}: {text}");
    }
}

/// `agent-kwin repl` on a terminal of its own.
struct Terminal {
    process: Process,
    keyboard: File,
    line: File,
    /// The settings of the terminal before the start.
    mode: String,
    unread: Vec<u8>,
    greeting: String,
}

impl Terminal {
    fn start(term: Option<&str>, flags: &[&str]) -> Self {
        let main = openpt(OpenptFlags::RDWR | OpenptFlags::NOCTTY).unwrap();
        grantpt(&main).unwrap();
        unlockpt(&main).unwrap();
        let path = ptsname(&main, Vec::new()).unwrap();
        let line: File = open(path, OFlags::RDWR | OFlags::NOCTTY, Mode::empty()).unwrap().into();
        let mode = mode(&line);
        let mut command = agent_kwin(&["repl"]);
        command.args(flags).envs(term.map(|term| ("TERM", term)));
        let end = || Stdio::from(line.try_clone().unwrap());
        let process = start(command.stdin(end()).stdout(end()).stderr(end()));
        let (unread, greeting) = (Vec::new(), String::new());
        let mut terminal = Self { process, keyboard: main.into(), line, mode, unread, greeting };
        terminal.greeting = terminal.read_until("> ");
        terminal
    }

    fn type_keys(&mut self, keys: &str) {
        self.keyboard.write_all(keys.as_bytes()).unwrap();
    }

    /// The output up to and including `text`. What follows stays for the next call.
    fn read_until(&mut self, text: &str) -> String {
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let found = self.unread.windows(text.len()).position(|part| part == text.as_bytes());
            if let Some(at) = found {
                let shown = self.unread.drain(..at + text.len()).collect();
                return String::from_utf8(shown).unwrap();
            }
            let left = deadline.saturating_duration_since(Instant::now()).try_into().unwrap();
            let ready = poll(&mut [PollFd::new(&self.keyboard, PollFlags::IN)], Some(&left));
            assert_ne!(ready, Ok(0), "no {text:?} in {:?}", String::from_utf8_lossy(&self.unread));
            let mut buffer = [0; 4096];
            let read = self.keyboard.read(&mut buffer).unwrap();
            self.unread.extend(&buffer[..read]);
        }
    }
}

impl Drop for Terminal {
    fn drop(&mut self) {
        self.process.child.kill().unwrap();
        self.process.child.wait().unwrap();
    }
}

fn mode(terminal: &File) -> String {
    format!("{:?}", tcgetattr(terminal).unwrap())
}

#[test]
fn the_prompt_edits_completes_and_recalls_lines() {
    for keys in [
        // Tab completes the name.
        "session_i\t\r",
        // Home moves the cursor.
        "ession_info\x1b[Hs\r",
        // Up recalls the last line; Ctrl-A and Ctrl-K delete it.
        "nope\r\x1b[A\x01\x0bsession_info\r",
    ] {
        let mut terminal = Terminal::start(Some("xterm"), &[]);
        terminal.type_keys(keys);
        terminal.read_until("No session running.");
        terminal.read_until("agent-kwin> ");
        terminal.type_keys("\x1b[A\r");
        terminal.read_until("No session running.");
    }
    let mut terminal = Terminal::start(Some("xterm"), &[]);
    terminal.type_keys("help touch_p\t\r");
    terminal.read_until("start_distance");
}

#[test]
fn a_terminal_of_unknown_type_gets_no_escape_codes() {
    for term in [None, Some("")] {
        let mut terminal = Terminal::start(term, &[]);
        terminal.type_keys("session_info\r");
        let shown = terminal.greeting.clone()
            + &terminal.read_until("No session running.")
            + &terminal.read_until("agent-kwin> ");
        assert!(!shown.contains('\x1b'), "{shown:?}");
    }
}

#[test]
fn the_editor_leaves_the_terminal_as_it_was() {
    for (name, keys, signal) in [
        ("Ctrl-C", "\x03", None),
        ("Ctrl-D", "\x04", None),
        ("SIGTERM", "", Some(Signal::TERM)),
        ("SIGINT", "", Some(Signal::INT)),
    ] {
        let mut terminal = Terminal::start(Some("xterm"), &[]);
        assert_ne!(mode(&terminal.line), terminal.mode, "the editor changes nothing");
        terminal.type_keys(keys);
        if let Some(signal) = signal {
            kill_process(Pid::from_child(&terminal.process.child), signal).unwrap();
        }
        assert_eq!(exit_code(&mut terminal.process), Some(0), "{name}");
        assert_eq!(mode(&terminal.line), terminal.mode, "{name}");
    }
}

#[test]
fn the_live_flag_changes_only_the_greeting_and_the_prompt() {
    for (flags, greeting, prompt) in [
        (&[][..], "agent-kwin CLI. Type 'help' for commands, 'quit' to exit.", "agent-kwin> "),
        (
            &["--default-live-session"],
            "agent-kwin CLI (live session mode). Type 'help' for commands, 'quit' to exit.",
            "agent-kwin[live]> ",
        ),
    ] {
        let mut terminal = Terminal::start(Some("xterm"), flags);
        assert!(terminal.greeting.contains(greeting), "{}", terminal.greeting);
        assert!(terminal.greeting.ends_with(prompt), "{}", terminal.greeting);
        terminal.type_keys("exit\r");
        assert_eq!(exit_code(&mut terminal.process), Some(0));
    }
    let lines = "help\nhelp session_start\nsession_info\n";
    let live = output(&mut agent_kwin(&["repl", "--default-live-session"]), lines);
    assert_eq!(live, output(&mut agent_kwin(&["repl"]), lines));
}
