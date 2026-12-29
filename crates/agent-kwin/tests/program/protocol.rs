//! The MCP server's answers to malformed messages, and what it says about itself.

use serde_json::{Value, json};

use crate::program::{Server, agent_kwin, name, output};

const HANDSHAKE: &str = r#"{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"tests","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
"#;
const PING: &str = r#"{"jsonrpc":"2.0","id":99,"method":"ping"}"#;
const PONG: &str = r#"{"jsonrpc":"2.0","id":99,"result":{}}"#;

/// What a server writes that reads `lines` and then the end of its input.
fn answers(lines: &[u8]) -> Vec<Value> {
    let input = [HANDSHAKE.as_bytes(), lines].concat();
    let (text, _) = output(&mut agent_kwin(&["mcp"]), input);
    let mut answers = text.lines().map(parsed);
    assert_eq!(answers.next().unwrap()["id"], 0);
    answers.collect()
}

fn parsed(line: &str) -> Value {
    serde_json::from_str(line).unwrap()
}

/// A client waits for a missing answer until its own timeout.
#[test]
fn a_malformed_request_is_refused_with_its_id() {
    let typing = |id: &str, text: &str| {
        format!(
            r#"{{"jsonrpc":"2.0","id":{id},"method":"tools/call","params":{{"name":"keyboard_type","arguments":{{"text":"{text}"}}}}}}"#
        )
    };
    let nested = format!(
        r#"{{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{}{}}}"#,
        "[".repeat(5000),
        "]".repeat(5000)
    );
    let parse_error = r#"{"code":-32700,"message":"Parse error"}"#;
    let invalid_request = r#"{"code":-32600,"message":"Invalid request"}"#;
    for (line, id, error) in [
        (&*typing("5", r"a\ud800b"), "5", parse_error),
        (&*typing(r#""q""#, r"\ud800"), r#""q""#, parse_error),
        (&*typing(r#""\ud800""#, r"\ud800"), "null", parse_error),
        (&*typing("1.5", r"\ud800"), "null", parse_error),
        (&*nested, "5", parse_error),
        (r#"{"id":5,"method":"ping"}"#, "5", invalid_request),
        (r#"{"jsonrpc":"2.0","id":5,"method":"tools/call","params":"x"}"#, "5", invalid_request),
        (r#"{"jsonrpc":"2.0","id":5,"method":7}"#, "5", invalid_request),
        (r#"{"jsonrpc":"2.0","id":null,"method":"ping"}"#, "null", invalid_request),
        (r#"{"jsonrpc":"2.0","id":1.5,"method":"ping"}"#, "null", invalid_request),
        (
            r#"{"jsonrpc":"2.0","id":18446744073709551616,"method":"ping"}"#,
            "18446744073709551616",
            invalid_request,
        ),
    ] {
        let refusal = format!(r#"{{"jsonrpc":"2.0","id":{id},"error":{error}}}"#);
        let answers = answers(format!("{line}\n{PING}\n").as_bytes());
        assert_eq!(answers, [parsed(&refusal), parsed(PONG)], "{line:.200}");
    }
}

/// Answering a response or an error could start an endless exchange.
#[test]
fn a_line_that_is_no_request_gets_no_answer() {
    for line in [
        &b"hello"[..],
        b"\xff\xfe",
        br#"{"jsonrpc":"2.0","id":5,"method":"ping""#,
        b"null",
        b"[]",
        br#"[{"jsonrpc":"2.0","id":5,"method":"ping"}]"#,
        br#"{"id":5,"result":{}}"#,
        br#"{"jsonrpc":"2.0","id":5,"error":"x"}"#,
        br#"{"jsonrpc":"2.0","id":5,"method":"ping","error":"x"}"#,
        br#"{"jsonrpc":"2.0","id":5,"error":{"code":-1,"message":"\ud800"}}"#,
        br#"{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Invalid request"}}"#,
        br#"{"method":"notifications/initialized"}"#,
        br#"{"jsonrpc":"2.0","id":null,"method":"notifications/initialized"}"#,
        br#"{"jsonrpc":"2.0","method":"notifications/x","params":{"a":"\ud800"}}"#,
    ] {
        let lines = [line, b"\n", PING.as_bytes(), b"\n"].concat();
        assert_eq!(answers(&lines), [parsed(PONG)], "{}", line.escape_ascii());
    }
}

#[test]
fn invalid_utf8_is_replaced() {
    let answers = answers(b"{\"jsonrpc\":\"2.0\",\"id\":\"\xff\",\"method\":\"ping\"}\n");
    assert_eq!(answers, [json!({"jsonrpc": "2.0", "id": "\u{fffd}", "result": {}})]);
}

#[test]
fn the_last_line_needs_no_newline() {
    for end in ["", "\r"] {
        assert_eq!(answers(format!("{PING}{end}").as_bytes()), [parsed(PONG)], "{end:?}");
    }
}

#[test]
fn an_unknown_prompt_is_an_invalid_parameter() {
    let answer = Server::start(&[]).request("prompts/get", json!({"name": "nope"}));
    assert_eq!(answer["error"], json!({"code": -32602, "message": "Unknown prompt: nope"}));
}

#[test]
fn the_server_has_a_name_a_version_and_an_icon() {
    let mut server = Server::start(&[]);
    let info = &server.initialized["serverInfo"];
    assert_eq!(info["name"], "agent-kwin");
    assert_eq!(info["version"], env!("CARGO_PKG_VERSION"));
    let [icon] = &info["icons"].as_array().unwrap()[..] else { panic!("{info}") };
    assert_eq!(icon["mimeType"], "image/svg+xml");
    assert!(icon["src"].as_str().unwrap().starts_with("data:image/svg+xml;base64,"));

    // Clients cut long results, unless the tool says how long they may be.
    let tools = server.tools();
    let sized: Vec<&str> = tools
        .iter()
        .filter(|tool| !tool["_meta"]["anthropic/maxResultSizeChars"].is_null())
        .inspect(|tool| assert!(tool["_meta"]["anthropic/maxResultSizeChars"].as_u64() > Some(0)))
        .map(name)
        .collect();
    assert_eq!(sized, ["app_log", "element_query"]);
    assert!(tools.iter().all(|tool| tool.get("icons").is_none()));
}

#[test]
fn the_resources_are_listed_without_a_session() {
    let mut server = Server::start(&[]);
    let capability = &server.initialized["capabilities"]["resources"];
    assert!(capability.is_object() && capability["listChanged"] != true, "{capability}");
    let mut uris = |method: &str, list: &str, uri: &str| -> Vec<String> {
        let answer = server.request(method, json!({}));
        let entries = answer["result"][list].as_array().unwrap();
        let mut uris: Vec<_> =
            entries.iter().map(|entry| entry[uri].as_str().unwrap().to_owned()).collect();
        uris.sort_unstable();
        uris
    };
    assert_eq!(
        uris("resources/list", "resources", "uri"),
        ["kwin://desktops", "kwin://session", "kwin://windows", "skill://migrate/SKILL.md"]
    );
    assert_eq!(
        uris("resources/templates/list", "resourceTemplates", "uriTemplate"),
        ["kwin://apps/{pid}/log", "kwin://screenshots/{name}"]
    );

    let reference = json!({"type": "ref/resource", "uri": "kwin://apps/{pid}/log"});
    let params = json!({"ref": reference, "argument": {"name": "pid", "value": ""}});
    let answer = server.request("completion/complete", params);
    assert_eq!(answer["result"]["completion"]["values"], json!([]));
}

#[test]
fn a_malformed_resource_name_is_an_invalid_parameter() {
    let mut server = Server::start(&[]);
    let mut error =
        |uri: &str| server.request("resources/read", json!({"uri": uri}))["error"].take();
    for uri in ["kwin://apps/1/log", "kwin://screenshots/x.png"] {
        let error = error(uri);
        assert_eq!(error["code"], -32603, "{uri}");
        assert!(error["message"].as_str().unwrap().contains(crate::program::NO_SESSION), "{error}");
    }
    for uri in [
        "kwin://nope",
        "kwin://apps/abc/log",
        "kwin://apps/../log",
        &format!("kwin://apps/{}/log", "1".repeat(5000)),
        "kwin://screenshots/..%2F..%2Fetc%2Fpasswd",
        "kwin://screenshots/../x.png",
        "kwin://screenshots/x.txt",
        &format!("kwin://screenshots/{}.png", "x".repeat(252)),
    ] {
        assert_eq!(error(uri)["code"], -32602, "{uri:.100}");
    }
}
