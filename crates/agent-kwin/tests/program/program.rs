//! What the tests share: running the program, an MCP client, and the files of the repository.

use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Output, Stdio};

use serde_json::{Value, json};

/// The answer to a call that needs a session.
pub const NO_SESSION: &str =
    "No session running.\nCall session_start (virtual) or session_connect (live desktop).";

/// `program` in an environment where it finds no desktop and nothing to start one with.
pub fn without_desktop(program: impl AsRef<Path>, arguments: &[&str]) -> Command {
    let mut command = Command::new(program.as_ref());
    command.args(arguments).env_clear();
    for name in ["PATH", "HOME", "XDG_RUNTIME_DIR"] {
        command.env(name, "/nonexistent");
    }
    command
}

pub fn agent_kwin(arguments: &[&str]) -> Command {
    without_desktop(env!("CARGO_BIN_EXE_agent-kwin"), arguments)
}

/// Run `command` to its end with `input` on its standard input.
pub fn run(command: &mut Command, input: impl AsRef<[u8]>) -> Output {
    let mut process = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    process.stdin.take().unwrap().write_all(input.as_ref()).unwrap();
    process.wait_with_output().unwrap()
}

/// The standard output and the standard error of a `command` that succeeds.
pub fn output(command: &mut Command, input: impl AsRef<[u8]>) -> (String, String) {
    let done = run(command, input);
    assert!(done.status.success(), "{done:?}");
    (String::from_utf8(done.stdout).unwrap(), String::from_utf8(done.stderr).unwrap())
}

/// The standard output of an `agent-kwin` that succeeds.
pub fn printed(arguments: &[&str]) -> String {
    output(&mut agent_kwin(arguments), "").0
}

/// A client of one `agent-kwin mcp`. It can ask the user, and the user cancels every question.
pub struct Server {
    process: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<ChildStdout>,
    last_id: u64,
    pub initialized: Value,
    pub questions: usize,
}

impl Server {
    pub fn start(flags: &[&str]) -> Self {
        Self::of(agent_kwin(&["mcp"]).args(flags))
    }

    pub fn of(command: &mut Command) -> Self {
        let command = command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
        let mut process = command.spawn().unwrap();
        let stdin = process.stdin.take();
        let stdout = BufReader::new(process.stdout.take().unwrap());
        let initialized = Value::Null;
        let mut server = Self { process, stdin, stdout, last_id: 0, initialized, questions: 0 };
        let hello = json!({
            "protocolVersion": "2025-11-25",
            "capabilities": {"elicitation": {"form": {}}},
            "clientInfo": {"name": "tests", "version": "1"},
        });
        server.initialized = server.request("initialize", hello)["result"].take();
        server.send(json!({"jsonrpc": "2.0", "method": "notifications/initialized"}));
        server
    }

    fn send(&mut self, message: Value) {
        writeln!(self.stdin.as_ref().unwrap(), "{message}").unwrap();
    }

    /// The whole response, so that a test can check a protocol error too.
    pub fn request(&mut self, method: &str, params: Value) -> Value {
        self.last_id += 1;
        let id = self.last_id;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        loop {
            let mut line = String::new();
            assert_ne!(self.stdout.read_line(&mut line).unwrap(), 0, "the server ended: {method}");
            let message: Value = serde_json::from_str(&line).unwrap();
            if message.get("method").is_none() {
                assert_eq!(message["id"], id, "{message}");
                return message;
            }
            if let Some(id) = message.get("id") {
                self.questions += 1;
                let answer = json!({"jsonrpc": "2.0", "id": id, "result": {"action": "cancel"}});
                self.send(answer);
            }
        }
    }

    pub fn tools(&mut self) -> Vec<Value> {
        let mut answer = self.request("tools/list", json!({}));
        let Value::Array(tools) = answer["result"]["tools"].take() else { panic!("{answer}") };
        tools
    }

    /// Whether the call failed, and its text.
    pub fn call(&mut self, tool: &str, arguments: &Value) -> (bool, String) {
        let answer = self.request("tools/call", json!({"name": tool, "arguments": arguments}));
        let result = &answer["result"];
        let [block] = &result["content"].as_array().unwrap()[..] else { panic!("{answer}") };
        (result["isError"] == true, block["text"].as_str().unwrap().to_owned())
    }

    pub fn error(&mut self, tool: &str, arguments: &Value) -> String {
        let (failed, text) = self.call(tool, arguments);
        assert!(failed, "{tool} {arguments}: {text}");
        text
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        // The end of its input ends the server.
        self.stdin = None;
        self.process.wait().unwrap();
    }
}

pub fn listing(flags: &[&str]) -> Vec<Value> {
    Server::start(flags).tools()
}

pub fn name(tool: &Value) -> &str {
    tool["name"].as_str().unwrap()
}

/// Hand-written valid and invalid arguments of every tool. The first valid ones of a tool have
/// little more than what it requires.
pub fn samples() -> Value {
    serde_json::from_str(include_str!("schema_samples.json")).unwrap()
}

pub fn repository(path: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../..").join(path)
}

pub fn read(path: &str) -> String {
    fs::read_to_string(repository(path)).unwrap_or_else(|error| panic!("{path}: {error}"))
}
