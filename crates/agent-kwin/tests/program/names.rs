//! Nothing that describes the current program names a tool that 1.0 removed.
//!
//! The released versions of the CHANGELOG and the finished milestones of the ROADMAP are history.
//! Error texts are not checked, because the answer to a removed name repeats it.

use std::path::Path;
use std::{fs, iter};

use crate::migration;
use crate::program::{Server, name, printed, read, repository};

const DOCUMENTS: &[&str] = &[
    "README.md",
    "CONTRIBUTING.md",
    "ROADMAP.md",
    "CHANGELOG.md",
    "pyproject.toml",
    "docker/README.md",
    "crates/agent-kwin/README.md",
];
const DIRECTORIES: &[&str] = &["integrations", ".claude-plugin"];

fn in_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_' || c == '-'
}

/// The first name of `removed` in `line`. A plain word such as "screenshot" counts only as the
/// name of a tool: quoted or called.
fn stale<'a>(line: &str, removed: &'a [String]) -> Option<&'a String> {
    removed.iter().find(|name| {
        line.match_indices(&***name).any(|(at, _)| {
            let before = line[..at].chars().next_back();
            let after = line[at + name.len()..].chars().next();
            let quoted = |c: Option<char>| c.is_some_and(|c| "`\"'".contains(c));
            if name.contains('_') {
                !before.is_some_and(in_word) && !after.is_some_and(in_word)
            } else {
                (quoted(before) && quoted(after))
                    || (!before.is_some_and(in_word) && after == Some('('))
            }
        })
    })
}

/// The lines of a document outside of its history, with their numbers.
fn current_lines<'a>(document: &str, text: &'a str) -> impl Iterator<Item = (usize, &'a str)> {
    let (changelog, roadmap) = (document == "CHANGELOG.md", document == "ROADMAP.md");
    let mut history = false;
    (1..).zip(text.lines()).filter(move |(_, line)| {
        let level = line.find(|c| c != '#').filter(|_| line.contains("# ")).unwrap_or(0);
        if changelog && (1..=2).contains(&level) {
            history = line.starts_with("## [") && !line.starts_with("## [Unreleased]");
        } else if roadmap && (1..=3).contains(&level) {
            history = level == 3 && line.contains('✅');
        }
        !history
    })
}

fn documents_in(directory: &Path, found: &mut Vec<String>) {
    for entry in fs::read_dir(repository("").join(directory)).unwrap() {
        let entry = entry.unwrap();
        let path = directory.join(entry.file_name());
        let is = |names: &[&str], part: Option<&std::ffi::OsStr>| {
            part.and_then(|part| part.to_str()).is_some_and(|part| names.contains(&part))
        };
        if entry.file_type().unwrap().is_dir() {
            if !is(&["node_modules", "dist"], path.file_name()) {
                documents_in(&path, found);
            }
        } else if is(&["md", "json", "toml", "yml", "yaml", "txt", "ts"], path.extension()) {
            found.push(path.to_str().unwrap().to_owned());
        }
    }
}

#[test]
fn no_text_names_a_removed_tool() {
    let mut server = Server::start(&["--default-live-session"]);
    let tools = server.tools();
    let mut removed: Vec<_> = migration::tools().into_iter().map(|(old, _)| old).collect();
    removed.retain(|old| !tools.iter().any(|tool| name(tool) == old));

    let mut documents: Vec<_> = DOCUMENTS.iter().map(|&path| path.to_owned()).collect();
    DIRECTORIES.iter().for_each(|directory| documents_in(Path::new(directory), &mut documents));
    assert!(documents.iter().any(|path| path.ends_with("kwin-desktop-automation/SKILL.md")));

    let texts =
        iter::once(("instructions".into(), server.initialized["instructions"].to_string()))
            .chain(tools.iter().map(|tool| (name(tool).to_owned(), format!("{tool:#}"))))
            .chain([&["--help"][..], &["mcp", "--help"], &["repl", "--help"]].map(|arguments| {
                (format!("agent-kwin {}", arguments.join(" ")), printed(arguments))
            }))
            .chain(documents.into_iter().map(|path| {
                let text = read(&path);
                (path, text)
            }));
    let mut found = Vec::new();
    for (source, text) in texts {
        for (number, line) in current_lines(&source, &text) {
            found.extend(stale(line, &removed).map(|name| format!("{source}:{number}: {name}")));
        }
    }
    assert!(found.is_empty(), "{found:#?}");
}

#[test]
fn the_check_finds_names_outside_of_history() {
    let removed = ["mouse_click".to_owned(), "screenshot".to_owned()];
    for line in
        ["use mouse_click here", "call `screenshot`", "name=\"screenshot\"", "screenshot(x)"]
    {
        assert!(stale(line, &removed).is_some(), "{line}");
    }
    for line in
        ["test_mouse_click.py", "a screenshot of it", "--screenshot-images", "re-screenshot("]
    {
        assert_eq!(stale(line, &removed), None, "{line}");
    }

    let lines = |document, text| -> Vec<_> {
        current_lines(document, text).map(|(_, line)| line).filter(|line| line.len() == 1).collect()
    };
    let changelog =
        "# Changelog\na\n## [Unreleased]\n### Removed\nb\n## [1.0.0] - 2026\nc\n### Fixed\nd";
    assert_eq!(lines("CHANGELOG.md", changelog), ["a", "b"]);
    let roadmap = "# Roadmap\na\n### M6: Input ✅\nb\n#### Detail\nc\n### M14: Redesign\nd";
    assert_eq!(lines("ROADMAP.md", roadmap), ["a", "d"]);
    assert_eq!(lines("README.md", changelog), ["a", "b", "c", "d"]);
}
