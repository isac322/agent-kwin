//! The flags of `agent-kwin mcp` and `agent-kwin repl`, their usage errors and `--help`.

use std::os::unix::fs::symlink;

use crate::program::{agent_kwin, printed, read, run};

#[test]
fn a_usage_error_ends_the_server() {
    let done = run(&mut agent_kwin(&["mcp", "--live-consent=bogus"]), "");
    let error = String::from_utf8(done.stderr).unwrap();
    assert_eq!((done.status.code(), &*done.stdout), (Some(2), &b""[..]), "{error}");
    assert!(error.starts_with("error: "), "{error}");
    assert!(error.contains("\n\nusage: agent-kwin mcp "), "{error}");
}

#[test]
fn the_usage_lists_every_flag() {
    let usage = printed(&["mcp", "--help"]);
    assert!(usage.starts_with("usage: agent-kwin mcp "), "{usage}");
    assert!(
        usage.trim_end().ends_with("Documentation: https://github.com/isac322/agent-kwin#readme")
    );
    let (first, rest) = usage.split_once("\n\n").unwrap();
    let flags = [
        "--default-live-session",
        "--screenshot-images",
        "--screenshot-max-edge N",
        "--live-consent {elicit,refuse}",
    ];
    let words = first.split(|c: char| !c.is_ascii_lowercase() && c != '-');
    let names = flags.iter().map(|flag| flag.split(' ').next().unwrap());
    assert!(words.filter(|word| word.starts_with("--")).eq(names), "{first}");
    for flag in flags {
        assert!(rest.contains(&format!("  {flag}")), "{flag}");
    }
    assert!(rest.contains("-h, --help"), "{rest}");
}

#[test]
fn help_wins_over_every_other_argument() {
    let usage = printed(&["mcp", "--help"]);
    for arguments in [
        &["-h"][..],
        &["--default-live-session", "--help"],
        &["--bogus", "-h"],
        &["--help", "--screenshot-max-edge", "abc"],
        &["--live-consent=bogus", "--help"],
    ] {
        assert_eq!(printed(&[&["mcp"], arguments].concat()), usage, "{arguments:?}");
    }
}

#[test]
fn the_prompt_refuses_the_options_of_the_commands() {
    for option in [&["--session", "x"][..], &["--json"]] {
        for arguments in [[&["repl"], option].concat(), [option, &["repl"]].concat()] {
            let done = run(&mut agent_kwin(&arguments), "");
            let error = String::from_utf8(done.stderr).unwrap();
            assert_eq!(done.status.code(), Some(2), "{arguments:?}: {error}");
            let unexpected = format!("unexpected argument '{}'", option[0]);
            assert!(error.contains(&unexpected), "{arguments:?}: {error}");
        }
        assert!(!printed(&["repl", "--help"]).contains(option[0]), "{option:?}");
    }
}

#[test]
fn a_missing_program_is_named() {
    let root = tempfile::tempdir().unwrap();
    let programs = root.path();
    for (name, options) in
        [("kwin_wayland", &[][..]), ("dbus-daemon", &[]), ("Xwayland", &["--enable-xwayland"])]
    {
        let mut command = agent_kwin(&[&["session", "start"], options].concat());
        let done = run(command.env("PATH", programs).env("XDG_RUNTIME_DIR", programs), "");
        let error = String::from_utf8(done.stderr).unwrap();
        assert_eq!(done.status.code(), Some(1), "{error}");
        let hint = format!("{name} not found. Install {name} (e.g. 'sudo pacman -S ");
        assert!(error.contains(&hint), "{error}");
        symlink("/bin/true", programs.join(name)).unwrap();
    }
}

#[test]
fn the_program_and_the_packages_have_one_version() {
    let version = env!("CARGO_PKG_VERSION");
    assert_eq!(printed(&["--version"]), format!("agent-kwin {version}\n"));
    // scripts/sync_plugin_version.py takes the version of everything else from this file.
    assert!(read("pyproject.toml").contains(&format!("\nversion = \"{version}\"\n")));
}
