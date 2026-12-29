//! The help for users of 0.12: the tables of the CHANGELOG, the skill and `agent-kwin migrate`.

use std::collections::BTreeSet;
use std::fs;
use std::path::Path;
use std::process::Command;

use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use crate::program::{Server, agent_kwin, printed, read, run};

/// The migration tables that release 1.0.0 published.
fn tables() -> (String, String) {
    let changelog = read("CHANGELOG.md");
    let release = changelog.split("\n## [1.0.0]").nth(1).unwrap().split("\n## [").next().unwrap();
    let tables = release.split("#### Tool migration table").nth(1).unwrap();
    let (tools, parameters) = tables.split_once("#### Parameter migration table").unwrap();
    (tools.to_owned(), parameters.to_owned())
}

/// The cells of every row, without the code marks of the first one, which is a name.
fn rows(table: &str) -> Vec<Vec<&str>> {
    let lines = table.lines().filter_map(|line| line.strip_prefix("| ")?.strip_suffix(" |"));
    lines.filter(|line| line.starts_with('`')).map(|line| line.split(" | ").collect()).collect()
}

/// The texts between backticks.
fn code(cell: &str) -> impl Iterator<Item = &str> {
    cell.split('`').skip(1).step_by(2)
}

/// Every tool of 0.12 with the tool of 1.0 that does the same.
pub fn tools() -> Vec<(String, String)> {
    let (tools, _) = tables();
    let rows = rows(&tools).into_iter().map(|cells| {
        let call = code(cells[1]).next().unwrap();
        (code(cells[0]).next().unwrap().to_owned(), call.split('(').next().unwrap().to_owned())
    });
    rows.collect()
}

/// Every parameter that 1.0 replaced: the tool of 0.12, the parameter, and the first word of the
/// replacement.
pub fn parameters() -> Vec<(String, String, String)> {
    let (_, parameters) = tables();
    let mut all = Vec::new();
    for cells in rows(&parameters) {
        let tool = code(cells[0]).next().unwrap();
        let replacement = code(cells[2]).next().unwrap();
        let word = replacement.split(['=', '(']).next().unwrap();
        all.extend(code(cells[1]).map(|old| (tool.to_owned(), old.to_owned(), word.to_owned())));
    }
    all
}

#[test]
fn the_skill_is_listed_and_its_file_matches_the_digest() {
    let mut server = Server::start(&[]);
    let extensions = &server.initialized["capabilities"]["extensions"];
    assert_eq!(*extensions, json!({"io.modelcontextprotocol/skills": {}}));

    let uri = "skill://migrate/SKILL.md";
    let skills = server.request("skills/list", json!({}))["result"]["skills"].take();
    let skill = server.request("skills/get", json!({"uri": uri}))["result"]["skill"].take();
    assert_eq!(skills, json!([skill]));
    let unknown = server.request("skills/get", json!({"uri": "skill://nope/SKILL.md"}));
    assert_eq!(unknown["error"]["code"], -32602);

    let file =
        server.request("resources/read", json!({"uri": uri}))["result"]["contents"][0].take();
    let text = file["text"].as_str().unwrap();
    let digest: String = Sha256::digest(text).iter().map(|byte| format!("{byte:02x}")).collect();
    assert_eq!(
        skill["resources"],
        json!([{"uri": uri, "digest": format!("sha256:{digest}"), "size": text.len()}])
    );
}

#[test]
fn the_guide_has_the_tables_of_the_changelog() {
    let rows = |text: &str| -> BTreeSet<String> {
        text.lines().filter(|line| line.starts_with("| `")).map(str::to_owned).collect()
    };
    let (tools, parameters) = tables();
    assert_eq!(rows(&printed(&["migrate", "--guide"])), rows(&(tools + &parameters)));
}

fn migrate(home: &Path, project: &Path) -> Command {
    let mut command = agent_kwin(&["migrate"]);
    command.env("HOME", home).current_dir(project);
    command
}

#[test]
fn migrate_searches_the_files_of_each_client() {
    let root = tempfile::tempdir().unwrap();
    let (home, project) = (root.path().join("home"), root.path().join("project"));
    let old = "Use the kwin-mcp tool `mouse_click`.\n";
    let expected: BTreeSet<_> = [
        home.join(".claude/skills/kde/SKILL.md"),
        home.join(".codex/AGENTS.md"),
        home.join(".gemini/config/skills/kde/SKILL.md"),
        home.join(".config/opencode/skills/kde/SKILL.md"),
        home.join(".agents/skills/kde/SKILL.md"),
        project.join("CLAUDE.md"),
        project.join(".opencode/commands/kde.md"),
    ]
    .into();
    let ignored =
        [home.join(".claude/plugins/kwin/SKILL.md"), home.join(".claude/projects/kwin.jsonl")];
    for path in expected.iter().chain(&ignored) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, old).unwrap();
    }

    let done = run(migrate(&home, &project).arg("--json"), "");
    assert!(done.status.success(), "{done:?}");
    let report: Value = serde_json::from_slice(&done.stdout).unwrap();
    let mut found = BTreeSet::new();
    for finding in report["findings"].as_array().unwrap() {
        assert_eq!((&finding["line"], &finding["name"]), (&json!(1), &json!("mouse_click")));
        found.insert(finding["path"].as_str().unwrap().into());
    }
    assert_eq!(found, expected);
    // It only reports.
    assert!(expected.iter().all(|path| fs::read_to_string(path).unwrap() == old));
}

#[test]
fn migrate_reports_given_paths_nothing_found_and_errors() {
    let root = tempfile::tempdir().unwrap();
    let root = root.path();
    fs::write(root.join("notes.md"), "one\nlaunch_app('kcalc')\n").unwrap();
    for (arguments, code, stdout, stderr) in [
        (&["notes.md"][..], 0, " 2: launch_app -> app_launch(command, env)", ""),
        (&[], 0, "No names of kwin-mcp 0.12 found", ""),
        (&["nope.md"], 1, "", "nope.md"),
        (&["--session", "x"], 2, "", "--session"),
    ] {
        let done = run(migrate(root, root).args(arguments), "");
        assert_eq!(done.status.code(), Some(code), "{arguments:?}");
        let (out, error) =
            (String::from_utf8_lossy(&done.stdout), String::from_utf8_lossy(&done.stderr));
        assert!(out.contains(stdout) && error.contains(stderr), "{arguments:?}: {out}{error}");
        assert_eq!(out.is_empty(), stdout.is_empty(), "{arguments:?}: {out}");
    }
}
