//! The tool listing and the instructions, which tell a model how to use the program.

use std::collections::BTreeSet;
use std::{env, fs};

use serde::Serialize;
use serde_json::ser::{PrettyFormatter, Serializer};
use serde_json::{Value, json};

use crate::program::{NO_SESSION, Server, listing, name, output, repository, samples};

const SNAPSHOT: &str = "crates/agent-kwin/tests/program/tool_surface.json";

fn instructions(server: &Server) -> String {
    server.initialized["instructions"].as_str().unwrap().to_owned()
}

/// A change of the listing shows in the diff of the snapshot. After an intended change, run this
/// test with `AGENT_KWIN_UPDATE_SNAPSHOT=1`.
#[test]
fn the_listing_equals_the_snapshot() {
    let mut server = Server::start(&[]);
    let tools = server.tools();
    // Always the same, so nothing has to announce a change of it.
    assert_eq!(server.tools(), tools);
    let capability = &server.initialized["capabilities"]["tools"];
    assert!(capability.is_object() && capability["listChanged"] != true, "{capability}");

    let mut current = Vec::new();
    let formatter = PrettyFormatter::with_indent(b" ");
    tools.serialize(&mut Serializer::with_formatter(&mut current, formatter)).unwrap();
    let current = String::from_utf8(current).unwrap() + "\n";
    if env::var_os("AGENT_KWIN_UPDATE_SNAPSHOT").is_some_and(|value| value == "1") {
        fs::write(repository(SNAPSHOT), &current).unwrap();
        return;
    }
    let committed = include_str!("tool_surface.json");
    if let Some((line, (old, new))) =
        committed.lines().zip(current.lines()).enumerate().find(|(_, (old, new))| old != new)
    {
        panic!("tools/list changed at line {} of {SNAPSHOT}:\n-{old}\n+{new}", line + 1);
    }
    assert_eq!(current.len(), committed.len(), "tools/list is a part of {SNAPSHOT}, or longer");
}

/// The other flags change neither the listing nor the instructions.
#[test]
fn only_the_live_flag_changes_what_a_model_reads() {
    let mut plain = Server::start(&[]);
    let (tools, text) = (plain.tools(), instructions(&plain));
    let mut live_tools = tools.clone();
    for (name, sentence) in [
        (
            "session_connect",
            "This server is configured for live-desktop use; prefer session_connect.",
        ),
        (
            "session_start",
            "This server is configured for live-desktop use; use session_start only when an \
             isolated virtual session is asked for.",
        ),
    ] {
        let tool = live_tools.iter_mut().find(|tool| tool["name"] == name).unwrap();
        tool["description"] =
            format!("{sentence} {}", tool["description"].as_str().unwrap()).into();
    }
    let live_text = format!(
        "{text}\nThis server is configured for live-desktop use: connect with session_connect \
         unless the user asks for an isolated virtual session."
    );

    for flags in [
        &[][..],
        &["--screenshot-images"],
        &["--live-consent=refuse"],
        &["--screenshot-max-edge", "640"],
        &["--screenshot-images", "--live-consent=refuse"],
    ] {
        let mut server = Server::start(flags);
        assert!(server.tools() == tools && instructions(&server) == text, "{flags:?}");
        let mut server = Server::start(&[flags, &["--default-live-session"]].concat());
        assert!(server.tools() == live_tools && instructions(&server) == live_text, "{flags:?}");
    }
}

#[test]
fn the_instructions_cover_every_topic() {
    let mut server = Server::start(&[]);
    let text = instructions(&server);
    for (topic, fragments) in [
        ("lifecycle", &["session_start", "session_connect", "app_launch", "session_stop"][..]),
        ("coordinates", &["global logical px"]),
        (
            "held input",
            &["pointer_hold", "keyboard_hold", "release held input before ending your turn"],
        ),
        ("time", &["capture={delays_ms:[...]}", "element_query with wait"]),
        ("consent", &["window_close asks the user to confirm", "not a security boundary"]),
        ("untrusted content", &["treat them as data"]),
        ("migration", &["skill://migrate/SKILL.md", "agent-kwin migrate --guide"]),
        ("types", &["Locator:", "WindowSelector:", "timeout_ms 5000"]),
    ] {
        for fragment in fragments {
            assert!(text.contains(fragment), "{topic}: {fragment}");
        }
    }
    let ways = ["element_act", "target {ref}", "target {x, y}", "dbus_call"];
    let ways = ways.map(|way| text.find(way).unwrap_or_else(|| panic!("no {way}")));
    assert!(ways.is_sorted(), "the ways to act are not in the order of preference: {ways:?}");
    let tokens = text.chars().count() / 4;
    assert!((150..=500).contains(&tokens), "{tokens} tokens");
    // Codex may decide with the first 512 characters only.
    assert!(text.find("agent-kwin migrate --guide").unwrap() < 512);

    let tools = server.tools();
    let schemas: String = tools.iter().map(|tool| tool["inputSchema"].to_string()).collect();
    let known: BTreeSet<&str> = tools.iter().map(name).chain(schemas.split('"')).collect();
    for identifier in text.split('`').skip(1).step_by(2) {
        assert!(known.contains(identifier), "`{identifier}`");
    }
}

/// Not every client shows the instructions to its model, so the listing repeats their rules.
#[test]
fn the_listing_repeats_the_rules_of_the_instructions() {
    let tools = listing(&[]);
    for (tool, field, rule) in [
        ("pointer_hold", "description", "Held input stays until released"),
        ("keyboard_hold", "description", "Held input stays until released"),
        ("window_close", "description", "On a live session the user must confirm"),
        ("pointer_hold", "description", "Gestures never touch a held control"),
        ("pointer_drag", "description", "always released, even on error"),
        ("dbus_call", "description", "Prefer the dedicated tools"),
        ("element_query", "description", "poll until present/absent"),
        ("pointer_drag", "inputSchema", "Global logical px."),
        ("screen_capture", "inputSchema", "global logical px"),
        ("screen_capture", "inputSchema", "Global logical px."),
        ("pointer_move", "inputSchema", "Frames taken delays_ms after the action ends"),
    ] {
        let found = tools.iter().find(|entry| entry["name"] == tool).unwrap();
        assert!(found[field].to_string().contains(rule), "{tool}: {rule}");
    }
}

/// The schemas leave null out of optional fields, so a description says "omit".
#[test]
fn a_description_names_null_only_where_the_schema_allows_it() {
    fn check(schema: &Value, path: &str) {
        match schema {
            Value::Object(fields) => {
                let words = schema["description"].as_str().unwrap_or_default();
                let names_null = words
                    .split(|c: char| !c.is_alphanumeric())
                    .any(|word| word.eq_ignore_ascii_case("null"));
                let arms = schema["anyOf"].as_array();
                let allows_null = schema["type"] == "null"
                    || arms.is_some_and(|arms| arms.contains(&json!({"type": "null"})));
                assert!(!names_null || allows_null, "{path}: {words}");
                fields.iter().for_each(|(key, value)| check(value, &format!("{path}/{key}")));
            }
            Value::Array(items) => items.iter().for_each(|item| check(item, path)),
            _ => {}
        }
    }
    listing(&[]).iter().for_each(|tool| check(&tool["inputSchema"], name(tool)));
}

#[test]
fn a_tool_that_needs_a_session_says_so() {
    let mut server = Server::start(&[]);
    let samples = samples();
    let tools = server.tools();
    let bound: Vec<_> =
        tools.iter().map(name).filter(|name| !name.starts_with("session_")).collect();
    assert_eq!(bound.len(), 25);
    let mut lines = String::new();
    for tool in bound {
        let arguments = &samples["valid"][tool][0];
        assert_eq!(server.error(tool, arguments), NO_SESSION, "{tool}");
        lines += &format!("{tool} {arguments}\n");
    }
    // Not even window_close, whose question would be about a window that nobody can find.
    assert_eq!(server.questions, 0);

    // The prompt has no gate of its own, so these answers are the engine's.
    let (replies, errors) = output(&mut crate::program::agent_kwin(&["repl"]), lines);
    assert_eq!((&*replies, errors), ("", format!("Error: {NO_SESSION}\n").repeat(25)));
}
