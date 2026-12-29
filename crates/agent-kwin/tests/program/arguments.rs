//! Calls that the server refuses before it looks for a session, and how it explains them.

use std::collections::{BTreeMap, BTreeSet};

use serde_json::{Value, json};

use crate::migration;
use crate::program::{Server, name, samples};

fn words(text: &str) -> BTreeSet<&str> {
    text.split(|c: char| !c.is_alphanumeric() && c != '_').filter(|word| !word.is_empty()).collect()
}

/// The answers may leave out arguments that the tables of the CHANGELOG list, but not differ.
#[test]
fn a_removed_tool_names_its_replacement() {
    let mut server = Server::start(&[]);
    let tools = server.tools();
    let mut removed = 0;
    for (old, call) in migration::tools() {
        if tools.iter().any(|tool| tool["name"] == *old) {
            continue;
        }
        removed += 1;
        // The name counts before the arguments of the old tool.
        let text = server.error(&old, &json!({"x": 1}));
        let start = format!("Unknown tool: {old}. Removed in kwin-mcp 1.0; use ");
        let answer = text.strip_prefix(&start).and_then(|rest| rest.strip_suffix(").")).unwrap();
        assert_eq!(answer.split('(').next(), call.split('(').next(), "{text}");
        assert!(words(answer).is_subset(&words(&call)) && !answer.contains('\n'), "{text}: {call}");
    }
    assert_eq!(removed, 28);
    assert_eq!(server.error("no_such_tool", &json!({})), "Unknown tool: no_such_tool");
}

#[test]
fn a_removed_argument_names_its_replacement() {
    let mut server = Server::start(&[]);
    let tools = server.tools();
    let successors: BTreeMap<_, _> = migration::tools().into_iter().collect();
    let mut removed = 0;
    for (tool, argument, replacement) in migration::parameters() {
        let tool = successors[&tool].split('(').next().unwrap();
        let schema = &tools.iter().find(|entry| entry["name"] == *tool).unwrap()["inputSchema"];
        if schema["properties"].get(&argument).is_some() {
            continue; // Only its type or its default changed.
        }
        removed += 1;
        // The key is named although required arguments are missing too.
        let text = server.error(tool, &json!({&argument: 1}));
        let (error, remedy) = text.split_once('\n').unwrap();
        assert_eq!(error, format!("Unknown argument \"{argument}\" for {tool}."));
        assert!(words(&replacement).is_subset(&words(remedy)), "{text}: {replacement}");
    }
    assert!(removed > 60, "{removed}");
}

#[test]
fn a_forged_consent_is_an_unknown_argument() {
    let mut server = Server::start(&[]);
    let forged = json!({"window": {"id": "w1"}, "consent": {"action": "accept"}});
    let text = server.error("window_close", &forged);
    assert!(text.starts_with("Unknown argument \"consent\" "), "{text}");
    assert_eq!(server.questions, 0);
}

#[test]
fn a_wrong_argument_is_named() {
    let mut server = Server::start(&[]);
    let samples = samples();
    let mut wrong = vec![
        ("pointer_click", json!({"target": {"x": "zero", "y": 0}}), "x"),
        ("pointer_click", json!({"target": {"x": 1, "y": 1}, "count": 4}), "count"),
        ("keyboard_hold", json!({"phase": "hold", "keys": "a"}), "phase"),
    ];
    let tools = server.tools();
    for tool in &tools {
        let (tool, schema) = (name(tool), &tool["inputSchema"]);
        let with = |field: &str, value: Value| {
            let mut arguments = samples["valid"][tool][0].clone();
            arguments[field] = value;
            arguments
        };
        for field in schema["required"].as_array().into_iter().flatten() {
            let field = field.as_str().unwrap();
            let mut missing = with(field, Value::Null);
            wrong.push((tool, missing.clone(), field));
            missing.as_object_mut().unwrap().remove(field);
            wrong.push((tool, missing, field));
        }
        for (field, property) in schema["properties"].as_object().unwrap() {
            let values = match property["type"].as_str() {
                Some("integer") => vec![json!("abc"), json!(true)],
                Some("boolean") => vec![json!(2)],
                _ => vec![],
            };
            wrong.extend(values.into_iter().map(|value| (tool, with(field, value), &**field)));
        }
    }
    assert!(wrong.len() > 60, "{}", wrong.len());
    for (tool, arguments, field) in &wrong {
        let text = server.error(tool, arguments);
        assert!(text.contains("Invalid arguments"), "{tool} {arguments}: {text}");
        assert!(words(&text).contains(field), "{tool} {arguments}: {text}");
    }
    // None of them started a session.
    assert_eq!(server.call("session_info", &json!({})), (false, "No session running.".into()));
}

#[test]
fn a_connection_without_a_bus_names_the_argument() {
    assert_eq!(
        Server::start(&[]).error("session_connect", &json!({})),
        "No D-Bus address available. Provide dbus_address parameter or ensure \
         $DBUS_SESSION_BUS_ADDRESS is set."
    );
}
