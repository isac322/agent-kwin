//! `kwin-mcp` and `kwin-mcp-cli`, which the package under the former name installs beside
//! `agent-kwin`.

use std::fs;
use std::io::Read;
use std::os::unix::fs::symlink;
use std::path::Path;
use std::process::Stdio;
use std::thread::sleep;
use std::time::{Duration, Instant};

use crate::program::{Server, listing, output, without_desktop};

const KWIN_MCP: &str = env!("CARGO_BIN_EXE_kwin-mcp");

/// `uv tool` and `pipx` put links to the launchers on the PATH, where `agent-kwin` is not.
#[test]
fn a_linked_launcher_finds_agent_kwin() {
    let directory = tempfile::tempdir().unwrap();
    let link = |program: &str| {
        let link = directory.path().join(Path::new(program).file_name().unwrap());
        symlink(program, &link).unwrap();
        link
    };
    assert_eq!(Server::of(&mut without_desktop(link(KWIN_MCP), &[])).tools(), listing(&[]));
    let cli = link(env!("CARGO_BIN_EXE_kwin-mcp-cli"));
    let (reply, _) = output(&mut without_desktop(&cli, &[]), "session_info\n");
    assert_eq!(reply, "No session running.\n");
    assert!(output(&mut without_desktop(&cli, &["--help"]), "").0.contains("--default-live-session"));
}

#[test]
fn the_former_environment_names_still_work() {
    for (former, current, expected) in [
        (Some("1"), None, Some("1")),
        (Some("1"), Some("0"), Some("0")),
        (Some("1"), Some(""), Some("")),
        (None, None, None),
    ] {
        for name in ["ATSPI_DIRECT_START", "X11_SCREENSHOT"] {
            let new = format!("AGENT_KWIN_{name}");
            let mut command = without_desktop(KWIN_MCP, &[]);
            command.envs(former.map(|value| (format!("KWIN_MCP_{name}"), value)));
            command.envs(current.map(|value| (&new, value)));
            let mut process =
                command.stdin(Stdio::piped()).stdout(Stdio::null()).spawn().unwrap();

            // The launcher replaces itself, so the process keeps its id. For a moment during that,
            // the new program is there and its environment is not.
            let start = Instant::now();
            let directory = format!("/proc/{}", process.id());
            let program = fs::canonicalize(env!("CARGO_BIN_EXE_agent-kwin")).unwrap();
            let mut environment = String::new();
            while fs::read_link(format!("{directory}/exe")).unwrap() != program
                || environment.is_empty()
            {
                assert!(start.elapsed() < Duration::from_secs(10), "it did not start agent-kwin");
                sleep(Duration::from_millis(5));
                environment.clear();
                let mut file = fs::File::open(format!("{directory}/environ")).unwrap();
                file.read_to_string(&mut environment).unwrap();
            }
            drop(process.stdin.take());
            assert!(process.wait().unwrap().success());

            let mut entries = environment.split('\0').filter_map(|entry| entry.split_once('='));
            let received = entries.find(|(name, _)| *name == new).map(|(_, value)| value);
            assert_eq!(received, expected, "{former:?} {current:?}");
        }
    }
}
