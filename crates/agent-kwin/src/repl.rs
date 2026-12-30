//! `agent-kwin repl`: the tools as commands, from a prompt or a pipe, in one process.
//!
//! ```text
//! agent-kwin> session_start
//! agent-kwin> app_launch command=kcalc
//! agent-kwin> element_query locator='{"app":"kcalc"}' max_depth=3
//! agent-kwin> pointer_click target='{"x":100,"y":200}'
//! agent-kwin> session_stop
//! agent-kwin> quit
//! ```

use std::env;
use std::io::{self, BufRead, IsTerminal, Write};
use std::sync::mpsc;
use std::thread;
use std::time::Duration;

use rustix::termios::{OptionalActions, tcgetattr, tcsetattr};
use rustyline::completion::Completer;
use rustyline::error::ReadlineError;
use rustyline::highlight::Highlighter;
use rustyline::hint::Hinter;
use rustyline::history::DefaultHistory;
use rustyline::validate::Validator;
use rustyline::{CompletionType, Config, Context, Editor, Helper};
use serde_json::{Map, Value};
use signal_hook::consts::{SIGHUP, SIGINT, SIGTERM};
use signal_hook::iterator::Signals;
use tokio::sync::mpsc::{Receiver, UnboundedReceiver, channel, unbounded_channel};
use tokio::time::timeout;

use crate::cli::{self, Shape};
use crate::input::abort_waits;
use crate::mcp::EngineThread;
use crate::models::CloseConsent;
use crate::schema::{self, Call, ToolDef};
use crate::text::{quoted, split_words};

/// How long an interrupted command may take to let go of the engine.
const INTERRUPT_TIMEOUT: Duration = Duration::from_secs(2);

/// Run the REPL until `quit`, end of input or a signal; returns the exit code.
pub fn run(live: bool) -> i32 {
    serve(live).map_or_else(
        |error| {
            eprintln!("Error: {error}");
            1
        },
        |()| 0,
    )
}

fn serve(live: bool) -> io::Result<()> {
    let interactive = io::stdin().is_terminal();
    // Without a terminal on both sides there is nothing to edit on, and without its type nothing
    // says that it understands escape codes.
    let known = env::var_os("TERM").is_some_and(|name| !name.is_empty());
    // The editor sets a handler for SIGINT, so it comes before the handlers of this program.
    let editor = if interactive && known && io::stdout().is_terminal() { editor() } else { None };
    let cooked = editor.is_some().then(|| tcgetattr(io::stdin()).ok()).flatten();

    let (signal_sender, signals) = unbounded_channel();
    let interrupt = signal_sender.clone();
    let runtime = tokio::runtime::Builder::new_current_thread().enable_time().build();
    let runtime = runtime?;
    let mut received = Signals::new([SIGTERM, SIGHUP, SIGINT])?;
    thread::Builder::new().spawn(move || {
        for _ in received.forever() {
            if signal_sender.send(()).is_err() {
                break;
            }
        }
    })?;

    let prompt = if live { "agent-kwin[live]> " } else { "agent-kwin> " };

    // Reading blocks, and a signal must end the program even then: a thread of its own reads,
    // one line ahead at most. An editor prints the prompt itself, so it waits for its turn.
    let (line_sender, lines) = channel(1);
    let (turn, turns) = mpsc::channel::<()>();
    let turn = editor.is_some().then_some(turn);
    thread::Builder::new().spawn(move || match editor {
        Some(mut editor) => {
            while turns.recv().is_ok() {
                match editor.readline(prompt) {
                    Ok(line) => {
                        let _ = editor.add_history_entry(line.as_str());
                        if line_sender.blocking_send(line).is_err() {
                            break;
                        }
                    }
                    // The editor reads Ctrl-C as a key. The sender stays, so that the closed
                    // channel does not read as the end of input.
                    Err(ReadlineError::Interrupted | ReadlineError::Signal(_)) => {
                        let _ = interrupt.send(());
                    }
                    Err(_) => break,
                }
            }
        }
        None => {
            let mut stdin = io::stdin().lock();
            let mut line = Vec::new();
            while stdin.read_until(b'\n', &mut line).is_ok_and(|length| length > 0) {
                if line_sender.blocking_send(String::from_utf8_lossy(&line).into_owned()).is_err() {
                    break;
                }
                line.clear();
            }
        }
    })?;

    let engine = EngineThread::spawn(0)?;
    let mut shell =
        Shell { engine: &engine, lines, signals, turn, cooked, prompt, last: String::new() };
    runtime.block_on(shell.run(live, interactive));
    // Also terminates what the session does not know about, such as an application whose
    // launch was interrupted.
    for warning in engine.shutdown().leftovers {
        let _ = writeln!(io::stderr(), "Warning: {warning}");
    }
    Ok(())
}

struct Shell<'a> {
    engine: &'a EngineThread,
    lines: Receiver<String>,
    signals: UnboundedReceiver<()>,
    /// Asks the editor for the next line; `None` without an editor.
    turn: Option<mpsc::Sender<()>>,
    /// The terminal's mode from before the editor, which a signal can interrupt in raw mode.
    cooked: Option<rustix::termios::Termios>,
    prompt: &'static str,
    /// The previous command; an empty line repeats it.
    last: String,
}

impl Shell<'_> {
    async fn run(&mut self, live: bool, interactive: bool) {
        if interactive {
            let mode = if live { " (live session mode)" } else { "" };
            say(&format!("agent-kwin CLI{mode}. Type 'help' for commands, 'quit' to exit."));
        }
        loop {
            if let Some(turn) = &self.turn {
                let _ = turn.send(());
            } else if interactive {
                let mut stdout = io::stdout();
                let _ = write!(stdout, "{}", self.prompt).and_then(|()| stdout.flush());
            }
            let line = tokio::select! {
                biased;
                _ = self.signals.recv() => return self.interrupted(Some(INTERRUPT_TIMEOUT)).await,
                line = self.lines.recv() => line,
            };
            let Some(line) = line else { return clean_up(self.engine, None).await };
            match parse_line(&line, &mut self.last) {
                Input::Nothing => {}
                Input::Quit => return clean_up(self.engine, None).await,
                Input::Help(topic) => say(&help(&topic)),
                Input::Tool { name, arguments } => {
                    let stops = name == "session_stop";
                    let finished = tokio::select! {
                        biased;
                        _ = self.signals.recv() => false,
                        () = run_tool(self.engine, &name, &arguments) => true,
                    };
                    if !finished {
                        // A stop has bounds of its own, and cutting it short would leave
                        // applications behind.
                        let limit = (!stops).then_some(INTERRUPT_TIMEOUT);
                        return self.interrupted(limit).await;
                    }
                }
            }
            if interactive {
                say("");
            }
        }
    }

    async fn interrupted(&self, limit: Option<Duration>) {
        // A gesture in flight ends now and releases what it pressed.
        abort_waits();
        if let Some(cooked) = &self.cooked {
            let _ = tcsetattr(io::stdin(), OptionalActions::Now, cooked);
        }
        say("\nInterrupted.");
        clean_up(self.engine, limit).await;
    }
}

fn editor() -> Option<Editor<Commands, DefaultHistory>> {
    let config = Config::builder().completion_type(CompletionType::List).build();
    let mut editor = Editor::with_config(config).ok()?;
    editor.set_helper(Some(Commands));
    Some(editor)
}

/// Completes the command names, also as the topic of `help`.
struct Commands;

impl Completer for Commands {
    type Candidate = String;

    fn complete(
        &self,
        line: &str,
        pos: usize,
        _: &Context<'_>,
    ) -> rustyline::Result<(usize, Vec<String>)> {
        let typed = &line[..pos];
        let start = typed.rfind(|c: char| c.is_whitespace() || c == '?').map_or(0, |at| at + 1);
        let names = match typed[..start].trim() {
            "" | "help" | "?" => {
                let tools = schema::tools().iter().map(|tool| tool.name.as_str());
                let mut names: Vec<String> = tools
                    .chain(["help", "quit", "exit"])
                    .filter(|name| name.starts_with(&typed[start..]))
                    .map(str::to_owned)
                    .collect();
                names.sort();
                names
            }
            _ => Vec::new(),
        };
        Ok((start, names))
    }
}

impl Highlighter for Commands {}
impl Hinter for Commands {
    type Hint = String;
}
impl Validator for Commands {}
impl Helper for Commands {}

/// Stop a running session. The caller no longer listens to signals, so none cuts this short.
/// `limit` bounds the wait for a command that still holds the engine; past it the session is
/// left to [`EngineThread::shutdown`].
async fn clean_up(engine: &EngineThread, limit: Option<Duration>) {
    let running = engine.run(|engine| engine.has_session());
    let running = match limit {
        Some(limit) => matches!(timeout(limit, running).await, Ok(Ok(true))),
        None => matches!(running.await, Ok(true)),
    };
    if running {
        say("Stopping session...");
        if let Ok(text) = engine.run(|engine| engine.session_stop().render()).await {
            say(&text);
        }
    }
}

async fn run_tool(engine: &EngineThread, name: &str, arguments: &str) {
    let Some(tool) = schema::tool(name) else {
        say(&schema::removed_tool_text(name).unwrap_or_else(|| {
            format!("Unknown command: {name}. Type 'help' for available commands.")
        }));
        return;
    };
    let result = match parse_call(tool, arguments) {
        // There is no consent step here, so a live session refuses window_close.
        Ok(call) => engine
            .run(move |engine| engine.execute(call, CloseConsent::NotRequired))
            .await
            .unwrap_or_else(|_| Err(crate::error::Error::runtime("The engine has stopped.")))
            .map(|result| result.render())
            .map_err(|error| error.to_string()),
        Err(error) => Err(error),
    };
    match result {
        Ok(text) => say(&text),
        Err(error) => {
            let _ = writeln!(io::stderr(), "Error: {error}");
        }
    }
}

/// Print a line. A closed stdout must not keep the session from being stopped.
fn say(text: &str) {
    let _ = writeln!(io::stdout(), "{text}");
}

// -- Grammar -------------------------------------------------------------------------------

#[derive(Debug, PartialEq)]
enum Input {
    Nothing,
    Help(String),
    Quit,
    Tool { name: String, arguments: String },
}

fn parse_line(line: &str, last: &mut String) -> Input {
    let mut line = line.trim().to_owned();
    if line.is_empty() {
        if last.is_empty() {
            return Input::Nothing;
        }
        line.clone_from(last);
    }
    if let Some(topic) = line.strip_prefix('?') {
        line = format!("help {topic}");
    }
    last.clone_from(&line);

    let word = line.find(|c: char| !c.is_ascii_alphanumeric() && c != '_').unwrap_or(line.len());
    match &line[..word] {
        "help" => Input::Help(line[word..].trim().to_owned()),
        "quit" | "exit" => Input::Quit,
        _ => {
            let (name, arguments) =
                line.split_once(char::is_whitespace).unwrap_or((line.as_str(), ""));
            Input::Tool { name: name.to_owned(), arguments: arguments.trim().to_owned() }
        }
    }
}

/// Parse `key=value` pairs, or one JSON object with every argument. Objects, lists and maps
/// are JSON; everything is validated before the engine sees it.
fn parse_call(tool: &ToolDef, text: &str) -> Result<Call, String> {
    let properties = cli::properties(tool);
    let mut arguments = Map::new();
    if text.starts_with('{') {
        arguments = serde_json::from_str(text).map_err(|error| format!("Invalid JSON: {error}"))?;
        if takes_list(tool, "action")
            && let Some(action) = arguments.get_mut("action")
            && let Value::Array(names) = &*action
            && let Some(names) = names.iter().map(Value::as_str).collect::<Option<Vec<_>>>()
        {
            *action = names.join("|").into();
        }
    } else {
        for token in split_words(text).map_err(|why| format!("Invalid command: {why}"))? {
            let Some((key, value)) = token.split_once('=') else {
                return Err(format!("Invalid argument: {} (expected key=value)", quoted(&token)));
            };
            let value = match properties.get(key) {
                Some(property) => parse_value(tool, property, value)
                    .map_err(|why| format!("Invalid value for {key}: {why}"))?,
                None => Value::from(value),
            };
            arguments.insert(key.to_owned(), value);
        }
    }
    schema::parse_decoded_call(&tool.name, &arguments).map_err(|error| error.to_string())
}

/// Whether a JSON object may give the `|`-separated names of this argument as a list.
fn takes_list(tool: &ToolDef, key: &str) -> bool {
    tool.name == "element_act" && key == "action"
}

fn parse_value(tool: &ToolDef, property: &Value, text: &str) -> Result<Value, String> {
    match cli::shape(&tool.input_schema, property) {
        Shape::Bool => cli::parse_bool(text).map(Value::Bool),
        Shape::Int => cli::parse_int(text).map(Value::from),
        Shape::Number => cli::parse_number(text).map(Value::from),
        Shape::Text => Ok(Value::from(text)),
        _ => serde_json::from_str(text).map_err(|error| format!("invalid JSON: {error}")),
    }
}

// -- Help ----------------------------------------------------------------------------------

fn help(topic: &str) -> String {
    if topic.is_empty() {
        let mut tools: Vec<&ToolDef> = schema::tools().iter().collect();
        tools.sort_by(|a, b| a.name.cmp(&b.name));
        let mut text = String::from("Available commands:\n\n");
        for tool in tools {
            text.push_str(&format!("  {:30} {}\n", tool.name, cli::summary(tool)));
        }
        text.push_str(&format!("\n  {:30} Show detailed help for a command\n", "help <command>"));
        text.push_str(&format!("  {:30} Exit the CLI", "quit"));
        return text;
    }
    let Some(tool) = schema::tool(topic) else {
        return format!("Unknown command: {topic}");
    };
    let mut text = format!("\n{topic}\n");
    let properties = cli::properties(tool);
    if !properties.is_empty() {
        text.push_str("Parameters:\n");
    }
    for (name, property) in properties {
        let mut label = type_label(&tool.input_schema, property);
        if takes_list(tool, name) {
            label.push_str(" | list of string");
        }
        if cli::is_required(tool, name) {
            text.push_str(&format!("  {name}: {label} (required)\n"));
        } else if let Some(default) = property.get("default") {
            text.push_str(&format!("  {name}: {label} = {default}\n"));
        } else {
            text.push_str(&format!("  {name}: {label} (optional)\n"));
        }
        if let Some(description) = property["description"].as_str() {
            text.push_str(&format!("      {description}\n"));
        }
    }
    text.push_str(&format!("\n{}", tool.description));
    text
}

/// The name of an argument's type, as the documentation uses it.
fn type_label(root: &Value, schema: &Value) -> String {
    if let Some(choices) = schema["enum"].as_array() {
        let choices: Vec<String> = choices.iter().map(Value::to_string).collect();
        return choices.join(" | ");
    }
    match cli::shape(root, schema) {
        Shape::Bool => "boolean".into(),
        Shape::Int => "integer".into(),
        Shape::Number => "number".into(),
        Shape::Text => "string".into(),
        Shape::DbusArg => "(string | TypedArg)".into(),
        Shape::Target => "Target".into(),
        Shape::Element(_) => "ElementAddress".into(),
        Shape::Map => "map of string".into(),
        Shape::List(items) => format!("list of {}", type_label(root, items)),
        Shape::Rect(_) if schema.get("required").is_some() => "Rect".into(),
        Shape::Rect(_) => "PartialRect".into(),
        Shape::Point if schema["properties"].get("dwell_ms").is_some() => "Waypoint".into(),
        Shape::Point => "Point".into(),
        Shape::Object(keys) => {
            let names = [
                ("role", "Locator"),
                ("caption", "WindowSelector"),
                ("timeout_ms", "Wait"),
                ("delays_ms", "Capture"),
                ("artifacts", "Retention"),
            ];
            let name = names.iter().find(|(key, _)| keys.contains_key(*key));
            name.map_or("object", |(_, name)| name).into()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(tool: &str, text: &str) -> Result<Call, String> {
        parse_call(schema::tool(tool).unwrap(), text)
    }

    #[test]
    fn pairs_and_json_objects_give_the_same_call() {
        let cases = [
            (
                "pointer_click",
                r#"target='{"x":10,"y":20}' button=right count=2 modifiers=ctrl hold_ms=30"#,
                r#"{"target":{"x":10,"y":20},"button":"right","count":2,"modifiers":"ctrl","hold_ms":30}"#,
            ),
            (
                "element_act",
                r#"element='{"strict":{"query":"OK","app":"kcalc"}}' action=Press"#,
                r#"{"element":{"strict":{"query":"OK","app":"kcalc"}},"action":"Press"}"#,
            ),
            (
                "pointer_click",
                r#"target='{"ref":"e1.3","dx":0,"dy":0}'"#,
                r#"{"target":{"ref":"e1.3","dx":0,"dy":0}}"#,
            ),
            (
                "element_act",
                r#"element='{"ref":"e2.7"}' action=Press"#,
                r#"{"element":{"ref":"e2.7"},"action":"Press"}"#,
            ),
            ("window_list", r#"filter='{"kind":["normal"]}'"#, r#"{"filter":{"kind":["normal"]}}"#),
            (
                "window_place",
                r#"window='{"id":"{k1}"}' frame='{"x":5}' desktop=d2"#,
                r#"{"window":{"id":"{k1}"},"frame":{"x":5},"desktop":"d2"}"#,
            ),
            (
                "touch_swipe",
                r#"from='{"x":1,"y":2}' to='{"x":3,"y":4}' fingers=2"#,
                r#"{"from":{"x":1,"y":2},"to":{"x":3,"y":4},"fingers":2}"#,
            ),
            (
                "element_query",
                r#"locator='{"app":"kcalc","states":["focused"]}' max_depth=3 wait='{"until":"absent","timeout_ms":100}'"#,
                r#"{"locator":{"app":"kcalc","states":["focused"]},"max_depth":3,"wait":{"until":"absent","timeout_ms":100}}"#,
            ),
            (
                "dbus_call",
                r#"service=org.kde.KWin path=/KWin interface=org.kde.KWin method=reconfigure args='["string:a", {"type": "int32", "value": 5}]'"#,
                r#"{"service":"org.kde.KWin","path":"/KWin","interface":"org.kde.KWin","method":"reconfigure","args":["string:a",{"type":"int32","value":5}]}"#,
            ),
            (
                "app_launch",
                r#"command="sh -c 'exit 1'" env='{"A":"1"}'"#,
                r#"{"command":"sh -c 'exit 1'","env":{"A":"1"}}"#,
            ),
            (
                "screen_capture",
                r#"region='{"x":0,"y":0,"width":10,"height":10}' max_edge=0 include_cursor=YES"#,
                r#"{"region":{"x":0,"y":0,"width":10,"height":10},"max_edge":0,"include_cursor":true}"#,
            ),
            (
                "pointer_drag",
                r#"from='{"x":1,"y":2}' to='{"ref":"e1.4"}'"#,
                r#"{"from":{"x":1,"y":2},"to":{"ref":"e1.4"}}"#,
            ),
            ("session_start", "output_count=2", r#"{"output_count": 2}"#),
        ];
        for (tool, pairs, object) in cases {
            let pairs = parse(tool, pairs).unwrap_or_else(|error| panic!("{tool}: {error}"));
            let object = parse(tool, object).unwrap_or_else(|error| panic!("{tool}: {error}"));
            assert_eq!(pairs, object);
        }
    }

    #[test]
    fn boolean_words_are_case_insensitive() {
        for (words, value) in [
            (["true", "True", "TRUE", "tRuE", "yes", "YES", "Yes", "1"], true),
            (["false", "False", "FALSE", "fAlSe", "no", "NO", "No", "0"], false),
        ] {
            for word in words {
                let Ok(Call::SessionStart(start)) =
                    parse("session_start", &format!("enable_clipboard={word}"))
                else {
                    panic!("refused: {word}");
                };
                assert_eq!(start.enable_clipboard, value, "{word}");
            }
        }
        for word in ["", "tue", "banana", "2", "-1", "on", "off", " true "] {
            let error = parse("session_start", &format!("enable_clipboard='{word}'")).unwrap_err();
            assert!(error.contains("expected true/false, 1/0 or yes/no"), "{word}: {error}");
        }
    }

    #[test]
    fn a_json_object_may_list_the_actions() {
        let object = r#"{"element": {"ref": "e1.1"}, "action": ["Press", "click"]}"#;
        let pairs = r#"element='{"ref": "e1.1"}' action="Press|click""#;
        assert_eq!(parse("element_act", object), parse("element_act", pairs));
        assert!(parse("element_act", object).is_ok());
        assert!(help("element_act").contains("  action: string | list of string (required)\n"));

        let error = parse("element_act", r#"{"element": {"ref": "e1.1"}, "action": ["a", 1]}"#);
        assert_eq!(error, Err("Invalid arguments for element_act: action must be a string".into()));
    }

    #[test]
    fn null_is_no_value_only_where_the_argument_is_json() {
        for arguments in [
            r#"target='{"x":1,"y":2}' modifiers=null"#,
            r#"{"target":{"x":1,"y":2},"modifiers":"null"}"#,
        ] {
            let Ok(Call::PointerClick(click)) = parse("pointer_click", arguments) else {
                panic!("refused: {arguments}");
            };
            assert_eq!(click.modifiers.as_deref(), Some("null"), "{arguments}");
        }
        let click =
            |rest: &str| parse("pointer_click", &format!(r#"target='{{"x":1,"y":2}}' {rest}"#));
        assert_eq!(click("capture=null"), click(""));
        let error = "Invalid value for count: expected an integer, got 'null'";
        assert_eq!(click("count=null"), Err(error.into()));
        let error =
            "Invalid value for enable_clipboard: expected true/false, 1/0 or yes/no, got 'null'";
        assert_eq!(parse("session_start", "enable_clipboard=null"), Err(error.into()));
    }

    #[test]
    fn mistakes_are_refused_before_the_engine_runs() {
        let dbus = |args: &str| format!("service=a.b path=/ interface=a.b method=C args='{args}'");
        let count = "output_count must be an integer";
        let point = "target must be an object with x and y, or an object with ref";
        let cases = [
            (
                "session_start",
                "output_count=true",
                "Invalid value for output_count: expected an integer, got 'true'",
            ),
            ("session_start", "output_count=1.5", "expected an integer"),
            (
                "session_start",
                "output_count=1000000000000000000000000000000",
                "expected an integer",
            ),
            (
                "session_start",
                r#"{"output_count": 1000000000000000000000000000000}"#,
                "output_count must fit into 64 bits",
            ),
            ("session_start", r#"{"output_count": true}"#, count),
            ("session_start", r#"{"output_count": 1.5}"#, count),
            ("session_start", r#"{"output_count": 2.0}"#, count),
            ("session_start", r#"{"output_count": "2"}"#, count),
            ("session_start", r#"{"output_count": null}"#, count),
            ("pointer_click", r#"target='{"x": 1}'"#, "target.y is required"),
            ("pointer_click", r#"target='{"x": 1, "y": 2, "ref": "e1.1"}'"#, point),
            ("pointer_click", "target={}", point),
            ("pointer_click", "target='{bad json'", "Invalid value for target: invalid JSON: "),
            ("pointer_click", "{bad json", "Invalid JSON: "),
            (
                "dbus_call",
                &dbus("[42]"),
                "args.0 must be a string, or an object with type and value",
            ),
            ("dbus_call", &dbus(r#"[["string:hello"]]"#), "args.0 must be a string"),
            ("dbus_call", &dbus(r#"[{"value":"hello"}]"#), "args.0.type is required"),
            ("pointer_click", "target", "Invalid argument: \"target\" (expected key=value)"),
            (
                "pointer_click",
                "nosuchparam=1",
                "Unknown argument \"nosuchparam\" for pointer_click",
            ),
            (
                "pointer_click",
                "x=1 y=2",
                "argument \"x\" for pointer_click.\nUse target={x,y} instead.",
            ),
            ("pointer_drag", "from_=1", "Did you mean \"from\"?"),
            (
                "pointer_drag",
                "",
                "Invalid arguments for pointer_drag: from is required; to is required",
            ),
            (
                "pointer_hold",
                r#"phase=movee target='{"x":1,"y":1}'"#,
                r#"phase must be "press", "move" or "release""#,
            ),
            (
                "pointer_scroll",
                r#"target='{"x":1,"y":2}' delta=1 axis=diagonal"#,
                r#"axis must be "vertical" or "horizontal""#,
            ),
            ("keyboard_type", "text='unterminated", "Invalid command: a quote is not closed"),
        ];
        for (tool, text, expected) in cases {
            let error = parse(tool, text).err().unwrap_or_else(|| panic!("accepted: {text}"));
            assert!(error.contains(expected), "{tool} {text}: {error}");
        }
    }

    #[test]
    fn lines_are_help_quit_or_tools() {
        let tool = |name: &str, arguments: &str| Input::Tool {
            name: name.into(),
            arguments: arguments.into(),
        };
        let mut last = String::new();
        assert_eq!(parse_line("\n", &mut last), Input::Nothing);
        assert_eq!(parse_line(" app_log  pid=1 \n", &mut last), tool("app_log", "pid=1"));
        assert_eq!(parse_line("\n", &mut last), tool("app_log", "pid=1"));
        assert_eq!(parse_line("!ls", &mut last), tool("!ls", ""));
        assert_eq!(parse_line("\n", &mut last), tool("!ls", ""));
        assert_eq!(
            parse_line("help pointer_click", &mut last),
            Input::Help("pointer_click".into())
        );
        assert_eq!(parse_line("?", &mut last), Input::Help(String::new()));
        assert_eq!(parse_line("helpme", &mut last), tool("helpme", ""));
        for line in ["quit", "exit"] {
            assert_eq!(parse_line(line, &mut last), Input::Quit);
        }
    }

    #[test]
    fn help_shows_types_and_defaults() {
        let text = help("pointer_click");
        for line in [
            "  target: Target (required)",
            r#"  button: "left" | "right" | "middle" = "left""#,
            "  count: integer = 1",
            "  modifiers: string (optional)",
            "  capture: Capture (optional)",
        ] {
            assert!(text.lines().any(|found| found == line), "{line}: {text}");
        }
        assert!(help("window_place").contains("  frame: PartialRect (optional)\n"));
        assert!(help("element_query").contains(r#"  locator: Locator = {"match":"substring"}"#));
        // Every object type has a name.
        for tool in schema::tools() {
            assert!(!help(&tool.name).contains(": object"), "{}", tool.name);
        }
        assert_eq!(help("nope"), "Unknown command: nope");
    }
}
