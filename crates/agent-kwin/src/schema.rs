//! The tool surface: listing metadata, argument validation and the typed calls.
//!
//! `tools.json` is the single source of names, ranges, choices and defaults. `parse_call` walks
//! a tool's input schema once, coercing scalars and filling defaults, and only then deserializes
//! into the tool's parameter struct, so the structs carry no validation of their own.

use std::borrow::Cow;
use std::collections::BTreeMap;
use std::fmt::Display;
use std::num::{IntErrorKind, ParseIntError};
use std::sync::LazyLock;

use serde::Deserialize;
use serde_json::{Map, Value};

use crate::error::{Error, Result};
use crate::models::{
    Capture, DbusArg, ElementAddress, HomeMode, KeyboardHoldPhase, Locator, MouseButtonName,
    PartialRect, PointerHoldPhase, Rect, Retention, ScrollAxis, ScrollUnit, Target, TypeMethod,
    Wait, Waypoint, WindowSelector,
};
use crate::text::quoted;

// -- Listing -------------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ToolDef {
    pub name: String,
    pub title: String,
    pub description: String,
    pub input_schema: Value,
    pub output_schema: Value,
    pub annotations: Value,
    #[serde(rename = "_meta")]
    pub meta: Option<Value>,
}

impl ToolDef {
    fn properties(&self) -> Option<&Map<String, Value>> {
        self.input_schema["properties"].as_object()
    }
}

/// Every tool in listing order.
pub fn tools() -> &'static [ToolDef] {
    #[derive(Deserialize)]
    struct Listing {
        tools: Vec<ToolDef>,
    }
    static TOOLS: LazyLock<Vec<ToolDef>> = LazyLock::new(|| {
        serde_json::from_str::<Listing>(include_str!("tools.json"))
            .expect("the embedded tools.json is a valid tool listing")
            .tools
    });
    &TOOLS
}

pub fn tool(name: &str) -> Option<&'static ToolDef> {
    tools().iter().find(|tool| tool.name == name)
}

// -- Parameters ----------------------------------------------------------------------------

macro_rules! params {
    ($($name:ident { $($field:ident: $type:ty,)* })*) => {
        $(
            #[derive(Debug, Clone, PartialEq, Deserialize)]
            #[cfg_attr(test, derive(serde::Serialize))]
            pub struct $name {
                $(pub $field: $type,)*
            }
        )*
    };
}

params! {
    SessionStartParams {
        screen_width: i64,
        screen_height: i64,
        enable_clipboard: bool,
        home: HomeMode,
        retention: Retention,
        output_count: i64,
        enable_xwayland: bool,
    }
    SessionConnectParams {
        dbus_address: String,
        wayland_display: String,
        enable_accessibility: bool,
        retention: Retention,
    }
    SessionStopParams {}
    SessionInfoParams {}
    AppLaunchParams {
        command: String,
        env: Option<BTreeMap<String, String>>,
    }
    AppLogParams {
        pid: i64,
        last_n_lines: i64,
    }
    ScreenCaptureParams {
        window: Option<WindowSelector>,
        region: Option<Rect>,
        max_edge: Option<i64>,
        include_cursor: bool,
    }
    ElementQueryParams {
        locator: Locator,
        max_depth: Option<i64>,
        wait: Option<Wait>,
    }
    ElementActParams {
        element: ElementAddress,
        action: String,
        capture: Option<Capture>,
    }
    WindowListParams {
        filter: Option<WindowSelector>,
    }
    DesktopListParams {}
    WindowFocusParams {
        window: WindowSelector,
        capture: Option<Capture>,
    }
    WindowPlaceParams {
        window: WindowSelector,
        frame: Option<PartialRect>,
        desktop: Option<String>,
        capture: Option<Capture>,
    }
    WindowCloseParams {
        window: WindowSelector,
        capture: Option<Capture>,
    }
    PointerClickParams {
        target: Target,
        button: MouseButtonName,
        count: i64,
        modifiers: Option<String>,
        hold_ms: i64,
        capture: Option<Capture>,
    }
    PointerMoveParams {
        target: Target,
        capture: Option<Capture>,
    }
    PointerMoveRelativeParams {
        dx: f64,
        dy: f64,
        capture: Option<Capture>,
    }
    PointerScrollParams {
        target: Target,
        delta: i64,
        axis: ScrollAxis,
        unit: ScrollUnit,
        steps: i64,
        capture: Option<Capture>,
    }
    PointerDragParams {
        from: Target,
        to: Target,
        button: MouseButtonName,
        modifiers: Option<String>,
        waypoints: Option<Vec<Waypoint>>,
        dwell_ms: i64,
        capture: Option<Capture>,
    }
    PointerHoldParams {
        phase: PointerHoldPhase,
        target: Target,
        button: MouseButtonName,
        capture: Option<Capture>,
    }
    KeyboardPressParams {
        keys: String,
        capture: Option<Capture>,
    }
    KeyboardTypeParams {
        text: String,
        method: TypeMethod,
        capture: Option<Capture>,
    }
    KeyboardHoldParams {
        phase: KeyboardHoldPhase,
        keys: String,
        capture: Option<Capture>,
    }
    TouchTapParams {
        target: Target,
        hold_ms: i64,
        capture: Option<Capture>,
    }
    TouchSwipeParams {
        from: Target,
        to: Target,
        fingers: i64,
        duration_ms: i64,
        capture: Option<Capture>,
    }
    TouchPinchParams {
        center: Target,
        start_distance: i64,
        end_distance: i64,
        duration_ms: i64,
        capture: Option<Capture>,
    }
    ClipboardReadParams {}
    ClipboardWriteParams {
        text: String,
    }
    DbusCallParams {
        service: String,
        path: String,
        interface: String,
        method: String,
        args: Option<Vec<DbusArg>>,
    }
    WaylandListParams {
        filter: String,
    }
}

// -- Calls ---------------------------------------------------------------------------------

/// What must hold before a tool body runs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Gate {
    None,
    /// No session may be running.
    NoSession,
    Session,
    /// A session with an input backend.
    Input,
    /// A session with the clipboard enabled.
    Clipboard,
}

macro_rules! calls {
    ($($name:literal => $variant:ident($params:ident), $gate:ident;)*) => {
        /// One validated tool call.
        #[derive(Debug, Clone, PartialEq)]
        #[cfg_attr(test, derive(serde::Serialize), serde(untagged))]
        pub enum Call {
            $($variant($params),)*
        }

        impl Call {
            pub fn requires(&self) -> Gate {
                match self {
                    $(Self::$variant(_) => Gate::$gate,)*
                }
            }

            fn from_validated(name: &str, arguments: Value) -> serde_json::Result<Self> {
                match name {
                    $($name => serde_json::from_value(arguments).map(Self::$variant),)*
                    _ => Err(serde::de::Error::custom("the tool has no parameter struct")),
                }
            }
        }
    };
}

calls! {
    "session_start" => SessionStart(SessionStartParams), NoSession;
    "session_connect" => SessionConnect(SessionConnectParams), NoSession;
    "session_stop" => SessionStop(SessionStopParams), None;
    "session_info" => SessionInfo(SessionInfoParams), None;
    "app_launch" => AppLaunch(AppLaunchParams), Session;
    "app_log" => AppLog(AppLogParams), Session;
    "screen_capture" => ScreenCapture(ScreenCaptureParams), Session;
    "element_query" => ElementQuery(ElementQueryParams), Session;
    "element_act" => ElementAct(ElementActParams), Session;
    "window_list" => WindowList(WindowListParams), Session;
    "desktop_list" => DesktopList(DesktopListParams), Session;
    "window_focus" => WindowFocus(WindowFocusParams), Session;
    "window_place" => WindowPlace(WindowPlaceParams), Session;
    "window_close" => WindowClose(WindowCloseParams), Session;
    "pointer_click" => PointerClick(PointerClickParams), Input;
    "pointer_move" => PointerMove(PointerMoveParams), Input;
    "pointer_move_relative" => PointerMoveRelative(PointerMoveRelativeParams), Input;
    "pointer_scroll" => PointerScroll(PointerScrollParams), Input;
    "pointer_drag" => PointerDrag(PointerDragParams), Input;
    "pointer_hold" => PointerHold(PointerHoldParams), Input;
    "keyboard_press" => KeyboardPress(KeyboardPressParams), Input;
    "keyboard_type" => KeyboardType(KeyboardTypeParams), Input;
    "keyboard_hold" => KeyboardHold(KeyboardHoldParams), Input;
    "touch_tap" => TouchTap(TouchTapParams), Input;
    "touch_swipe" => TouchSwipe(TouchSwipeParams), Input;
    "touch_pinch" => TouchPinch(TouchPinchParams), Input;
    "clipboard_read" => ClipboardRead(ClipboardReadParams), Clipboard;
    "clipboard_write" => ClipboardWrite(ClipboardWriteParams), Clipboard;
    "dbus_call" => DbusCall(DbusCallParams), Session;
    "wayland_list" => WaylandList(WaylandListParams), Session;
}

/// Validate the `arguments` a client sent for the tool `name`. The error is the complete text it
/// sees.
pub fn parse_call(name: &str, arguments: &Map<String, Value>) -> Result<Call> {
    let schema = tool(name).map_or(&Value::Null, |tool| &tool.input_schema);
    parse_decoded_call(name, &decode_json_strings(schema, arguments))
}

/// [`parse_call`] for arguments in which text is only text, never the JSON of another type.
pub fn parse_decoded_call(name: &str, arguments: &Map<String, Value>) -> Result<Call> {
    if let Some(text) = removed_tool_text(name) {
        return Err(Error::Invalid(text));
    }
    let Some(tool) = tool(name) else {
        return Err(Error::Invalid(format!("Unknown tool: {name}")));
    };
    let invalid =
        |why: &dyn Display| Error::Invalid(format!("Invalid arguments for {name}: {why}"));
    // Unknown keys are answered before validation: the remedy matters more than whatever else
    // is wrong with a call written for the previous tool surface.
    let known = |key: &str| tool.properties().is_some_and(|all| all.contains_key(key));
    if let Some(key) = arguments.keys().find(|key| !known(key)) {
        return Err(Error::Invalid(unknown_argument_text(name, key)));
    }

    let mut validator = Validator { root: &tool.input_schema, errors: Vec::new() };
    let validated = validator.object(&tool.input_schema, arguments, "");
    let errors = validator.errors;
    if !errors.is_empty() {
        return Err(invalid(&errors.join("; ")));
    }
    Call::from_validated(name, validated).map_err(|error| invalid(&error))
}

/// Some clients send objects and arrays as JSON text; decode those. Text that decodes to a
/// scalar stays text, so `"5"` typed into a string field is not turned into a number.
fn decode_json_strings<'a>(
    schema: &Value,
    arguments: &'a Map<String, Value>,
) -> Cow<'a, Map<String, Value>> {
    let mut decoded = Cow::Borrowed(arguments);
    for (key, value) in arguments {
        let Value::String(text) = value else { continue };
        let property = &schema["properties"][key];
        let plain_string = property["type"] == "string"
            && property.get("enum").is_none()
            && !is_nullable(schema, key, property);
        if plain_string {
            continue;
        }
        if let Ok(value @ (Value::Null | Value::Array(_) | Value::Object(_))) =
            serde_json::from_str(text)
        {
            decoded.to_mut().insert(key.clone(), value);
        }
    }
    decoded
}

// -- Validation ----------------------------------------------------------------------------

/// The part of the input schema `root` that `schema` stands for.
pub fn resolve<'a>(root: &'a Value, schema: &'a Value) -> &'a Value {
    let pointer = schema["$ref"].as_str().and_then(|target| target.strip_prefix('#'));
    pointer.and_then(|pointer| root.pointer(pointer)).unwrap_or(schema)
}

/// Whether null means the same as leaving the argument out: the listing publishes neither the
/// null nor a default.
fn is_nullable(object: &Value, key: &str, property: &Value) -> bool {
    property.get("default").is_none() && !is_required(object, key)
}

fn is_required(object: &Value, key: &str) -> bool {
    object["required"].as_array().is_some_and(|required| required.iter().any(|name| name == key))
}

const NOT_AN_INTEGER: &str = "must be an integer";
const TOO_LARGE: &str = "must fit into 64 bits";
const NOT_A_BOOLEAN: &str = "must be true or false";
const NOT_A_NUMBER: &str = "must be a number";

/// Collects every error of a call. The checks return the coerced value; after an error the
/// returned value is meaningless and is dropped with the call.
struct Validator<'a> {
    root: &'a Value,
    errors: Vec<String>,
}

impl<'a> Validator<'a> {
    /// The text never shows the refused value: typed text can be a password.
    fn fail(&mut self, loc: &str, message: impl Display) -> Value {
        self.errors.push(format!("{loc} {message}"));
        Value::Null
    }

    fn check(&mut self, schema: &'a Value, value: &Value, loc: &str) -> Value {
        let schema = resolve(self.root, schema);
        if let Some(arms) = schema["anyOf"].as_array() {
            return self.any_of(arms, value, loc);
        }
        if let Some(choices) = schema["enum"].as_array() {
            if choices.contains(value) {
                return value.clone();
            }
            return self.fail(loc, format_args!("must be {}", either(choices)));
        }
        match schema["type"].as_str() {
            Some("integer") => self.integer(schema, value, loc),
            Some("number") => self.number(schema, value, loc),
            Some("boolean") => match lax_bool(value) {
                Ok(flag) => Value::Bool(flag),
                Err(message) => self.fail(loc, message),
            },
            Some("string") if value.is_string() => value.clone(),
            Some("string") => self.fail(loc, "must be a string"),
            Some("array") => self.array(schema, value, loc),
            Some("object") => self.map_or_model(schema, value, loc),
            // A schema without a type takes any JSON value.
            _ => value.clone(),
        }
    }

    /// The arms exclude each other, so the first that fits is the only one. When none does, the
    /// errors are those of the arm that `value` shares a field with, if there is just one.
    fn any_of(&mut self, arms: &'a [Value], value: &Value, loc: &str) -> Value {
        let start = self.errors.len();
        for arm in arms {
            let checked = self.check(arm, value, loc);
            if self.errors.len() == start {
                return checked;
            }
            self.errors.truncate(start);
        }
        let root = self.root;
        let arms = || arms.iter().map(|arm| resolve(root, arm));
        let has_field_of = |arm: &&Value| {
            let given = value.as_object().into_iter().flat_map(Map::keys);
            given.into_iter().any(|key| arm["properties"].get(key).is_some())
        };
        let mut meant = arms().filter(has_field_of);
        if let (Some(arm), None) = (meant.next(), meant.next()) {
            return self.check(arm, value, loc);
        }
        let forms: Vec<String> = arms().map(form).collect();
        self.fail(loc, format_args!("must be {}", forms.join(", or ")))
    }

    fn integer(&mut self, schema: &Value, value: &Value, loc: &str) -> Value {
        // The only strict integer of the surface: no numeric strings, no integral floats.
        let parsed = if loc == "output_count" { strict_int(value) } else { lax_int(value) };
        let number = match parsed {
            Ok(number) => number,
            Err(message) => return self.fail(loc, message),
        };
        let bound = |keyword: &str| schema[keyword].as_i64();
        let violated = if let Some(limit) = bound("exclusiveMinimum").filter(|l| number <= *l) {
            Some(("greater than", limit))
        } else if let Some(limit) = bound("minimum").filter(|l| number < *l) {
            Some(("at least", limit))
        } else {
            bound("maximum").filter(|l| number > *l).map(|limit| ("at most", limit))
        };
        match violated {
            Some((relation, limit)) => self.fail(loc, format_args!("must be {relation} {limit}")),
            None => number.into(),
        }
    }

    fn number(&mut self, schema: &Value, value: &Value, loc: &str) -> Value {
        let number = match lax_float(value) {
            Ok(number) => number,
            Err(message) => return self.fail(loc, message),
        };
        let bound = |keyword: &str| schema[keyword].as_f64();
        let violated = if let Some(limit) = bound("minimum").filter(|l| number < *l) {
            Some(("at least", limit))
        } else {
            bound("maximum").filter(|l| number > *l).map(|limit| ("at most", limit))
        };
        match violated {
            Some((relation, limit)) => self.fail(loc, format_args!("must be {relation} {limit}")),
            None => number.into(),
        }
    }

    fn array(&mut self, schema: &'a Value, value: &Value, loc: &str) -> Value {
        let Value::Array(items) = value else {
            return self.fail(loc, "must be a list");
        };
        // The only published length bound is minItems 1.
        if items.is_empty() && schema["minItems"] == 1 {
            return self.fail(loc, "must not be empty");
        }
        let checked = items
            .iter()
            .enumerate()
            .map(|(index, item)| self.check(&schema["items"], item, &format!("{loc}.{index}")));
        Value::Array(checked.collect())
    }

    fn map_or_model(&mut self, schema: &'a Value, value: &Value, loc: &str) -> Value {
        let Value::Object(entries) = value else {
            return self.fail(loc, "must be an object");
        };
        if schema.get("properties").is_none() {
            let item = &schema["additionalProperties"];
            let checked = entries
                .iter()
                .map(|(key, value)| (key.clone(), self.check(item, value, &join(loc, key))));
            return Value::Object(checked.collect());
        }
        let before = self.errors.len();
        let checked = self.object(schema, entries, loc);
        // Rules across fields only make sense once every field is valid.
        if self.errors.len() == before
            && let Some(message) = broken_rule(schema, &checked)
        {
            self.errors.push(format!("{loc}: {message}"));
        }
        checked
    }

    /// Check the fields in schema order, then refuse the keys the schema does not have.
    fn object(&mut self, schema: &'a Value, entries: &Map<String, Value>, loc: &str) -> Value {
        let Some(properties) = schema["properties"].as_object() else {
            return Value::Null;
        };
        let mut checked = Map::with_capacity(properties.len());
        for (key, property) in properties {
            let at = join(loc, key);
            let value = match (entries.get(key), property.get("default")) {
                (None | Some(Value::Null), None) if !is_required(schema, key) => Value::Null,
                (Some(value), _) => self.check(property, value, &at),
                // Checking the default fills in the fields the listing leaves out of it.
                (None, Some(default)) => self.check(property, default, &at),
                (None, None) => self.fail(&at, "is required"),
            };
            checked.insert(key.clone(), value);
        }
        for key in entries.keys().filter(|key| !properties.contains_key(*key)) {
            self.fail(&join(loc, key), "is not a known field");
        }
        Value::Object(checked)
    }
}

/// The error of a rule JSON schema cannot express, from the type that owns the rule. The listing
/// does not name the types, so a property that only they have tells them.
fn broken_rule(schema: &Value, checked: &Value) -> Option<String> {
    let has = |property| schema["properties"].get(property).is_some();
    let outcome = if has("match") {
        Locator::deserialize(checked).map(|locator| locator.validate())
    } else if has("width") && !is_required(schema, "width") {
        PartialRect::deserialize(checked).map(|frame| frame.validate())
    } else {
        return None;
    };
    match outcome {
        Ok(result) => result.err().map(|error| error.to_string()),
        Err(error) => Some(error.to_string()),
    }
}

type Coerced<T> = Result<T, &'static str>;

fn strict_int(value: &Value) -> Coerced<i64> {
    match value {
        Value::Number(number) if number.is_f64() => Err(NOT_AN_INTEGER),
        Value::Number(number) => number.as_i64().ok_or(TOO_LARGE),
        _ => Err(NOT_AN_INTEGER),
    }
}

fn lax_int(value: &Value) -> Coerced<i64> {
    match value {
        Value::Number(number) if number.is_f64() => {
            let float = number.as_f64().unwrap_or_default();
            if float.fract() != 0.0 {
                Err(NOT_AN_INTEGER)
            } else if fits_i64(float) {
                Ok(float as i64)
            } else {
                Err(TOO_LARGE)
            }
        }
        Value::Number(number) => number.as_i64().ok_or(TOO_LARGE),
        Value::String(text) => {
            text.trim().parse().map_err(|error: ParseIntError| match error.kind() {
                IntErrorKind::PosOverflow | IntErrorKind::NegOverflow => TOO_LARGE,
                _ => NOT_AN_INTEGER,
            })
        }
        _ => Err(NOT_AN_INTEGER),
    }
}

fn fits_i64(float: f64) -> bool {
    // i64::MAX itself is not a float; the first one past it is 2^63.
    (i64::MIN as f64..-(i64::MIN as f64)).contains(&float)
}

/// A finite number; `"inf"` and `"NaN"` would pass every bound.
fn lax_float(value: &Value) -> Coerced<f64> {
    let number = match value {
        Value::Number(number) => number.as_f64(),
        Value::String(text) => text.trim().parse().ok(),
        _ => None,
    };
    number.filter(|number: &f64| number.is_finite()).ok_or(NOT_A_NUMBER)
}

fn lax_bool(value: &Value) -> Coerced<bool> {
    const TRUE: [&str; 6] = ["1", "on", "t", "true", "y", "yes"];
    const FALSE: [&str; 6] = ["0", "off", "f", "false", "n", "no"];
    match value {
        Value::Bool(flag) => Ok(*flag),
        Value::Number(number) => match number.as_f64() {
            Some(0.0) => Ok(false),
            Some(1.0) => Ok(true),
            _ => Err(NOT_A_BOOLEAN),
        },
        Value::String(text) => {
            let is_one_of = |words: [&str; 6]| words.iter().any(|w| text.eq_ignore_ascii_case(w));
            if is_one_of(TRUE) {
                Ok(true)
            } else if is_one_of(FALSE) {
                Ok(false)
            } else {
                Err(NOT_A_BOOLEAN)
            }
        }
        _ => Err(NOT_A_BOOLEAN),
    }
}

// -- Error text ----------------------------------------------------------------------------

fn join(loc: &str, key: &str) -> String {
    if loc.is_empty() { key.to_owned() } else { format!("{loc}.{key}") }
}

/// What an argument of the type `schema` is, for one that takes several types.
fn form(schema: &Value) -> String {
    match schema["required"].as_array() {
        Some(names) => {
            let names: Vec<&str> = names.iter().filter_map(Value::as_str).collect();
            format!("an object with {}", names.join(" and "))
        }
        None => "a string".to_owned(),
    }
}

/// `"a", "b" or "c"`.
fn either(choices: &[Value]) -> String {
    let mut text = String::new();
    for (index, choice) in choices.iter().enumerate() {
        if index > 0 {
            text.push_str(if index + 1 == choices.len() { " or " } else { ", " });
        }
        text.push_str(&quoted(choice.as_str().unwrap_or_default()));
    }
    text
}

// -- Removed tools and unknown arguments ---------------------------------------------------

/// The tool names 1.0 removed, each with the call that replaces it.
pub const REMOVED_TOOLS: &[(&str, &str)] = &[
    ("screenshot", "screen_capture(region, max_edge, include_cursor)"),
    ("accessibility_tree", "element_query(locator={app, role}, max_depth)"),
    ("find_ui_elements", "element_query(locator={query, app, states})"),
    (
        "wait_for_element",
        "element_query(locator={query, app, states}, wait={timeout_ms, poll_interval_ms})",
    ),
    ("list_windows", "element_query(max_depth=1)"),
    ("invoke_ui_action", "element_act(element={strict:{query, app}}, action)"),
    ("mouse_click", "pointer_click(target={x,y}, ...)"),
    ("mouse_move", "pointer_move(target={x,y})"),
    ("mouse_scroll", "pointer_scroll(target={x,y}, delta, axis, unit, steps)"),
    ("mouse_drag", "pointer_drag(from={x,y}, to={x,y}, ...)"),
    ("mouse_button_down", "pointer_hold(phase='press', button, target={x,y})"),
    ("mouse_button_up", "pointer_hold(phase='release', button, target={x,y})"),
    ("keyboard_type_unicode", "keyboard_type(text, method='unicode')"),
    ("keyboard_key", "keyboard_press(keys)"),
    ("keyboard_key_down", "keyboard_hold(phase='press', keys)"),
    ("keyboard_key_up", "keyboard_hold(phase='release', keys)"),
    ("touch_multi_swipe", "touch_swipe(from={x,y}, to={x,y}, fingers=3)"),
    ("clipboard_get", "clipboard_read()"),
    ("clipboard_set", "clipboard_write(text)"),
    ("launch_app", "app_launch(command, env)"),
    ("read_app_log", "app_log(pid, last_n_lines)"),
    ("focus_window", "window_focus(window={id} or {app_id, caption})"),
    ("window_geometry", "window_list(filter={app_id} or {id})"),
    ("active_window", "window_list(filter={active:true})"),
    ("window_set_geometry", "window_place(window={id}, frame={x, y, width, height})"),
    ("window_set_desktop", "window_place(window={id}, desktop)"),
    ("virtual_desktops", "desktop_list()"),
    ("wayland_info", "wayland_list(filter)"),
];

/// The error text for a tool name 1.0 removed, or `None` for any other name.
pub fn removed_tool_text(name: &str) -> Option<String> {
    let (_, replacement) = REMOVED_TOOLS.iter().find(|(removed, _)| *removed == name)?;
    Some(format!("Unknown tool: {name}. Removed in kwin-mcp 1.0; use {replacement}."))
}

const CAPTURING: &[&str] = &[
    "element_act",
    "window_focus",
    "window_place",
    "window_close",
    "pointer_click",
    "pointer_move",
    "pointer_move_relative",
    "pointer_scroll",
    "pointer_drag",
    "pointer_hold",
    "keyboard_press",
    "keyboard_type",
    "keyboard_hold",
    "touch_tap",
    "touch_swipe",
    "touch_pinch",
];
const POINTING: &[&str] =
    &["pointer_click", "pointer_move", "pointer_scroll", "pointer_hold", "touch_tap"];
const WINDOW: &[&str] = &["window_focus", "window_place", "window_close"];
const FROM_TO: &[&str] = &["pointer_drag", "touch_swipe"];

/// Arguments the previous tool surface accepted: the tools that have the replacement, the old
/// names, and the remedy.
pub const REMOVED_ARGUMENTS: &[(&[&str], &[&str], &str)] = &[
    (&["session_start"], &["app_command"], "Call app_launch(command) after session_start instead."),
    (&["session_start"], &["env"], "Pass env to app_launch(command, env) instead."),
    (
        &["session_start", "session_connect"],
        &["keep_screenshots"],
        "Use retention={artifacts:true} instead.",
    ),
    (&["session_start"], &["isolate_home"], "Use home='isolated' instead."),
    (&["session_start"], &["keep_home"], "Use home='isolated' with retention={home:true} instead."),
    (CAPTURING, &["screenshot_after_ms"], "Use capture={delays_ms:[...]} instead."),
    (POINTING, &["x", "y"], "Use target={x,y} instead."),
    (FROM_TO, &["from_x", "from_y"], "Use from={x,y} instead."),
    (FROM_TO, &["to_x", "to_y"], "Use to={x,y} instead."),
    (&["touch_pinch"], &["center_x", "center_y"], "Use center={x,y} instead."),
    (&["pointer_click"], &["double", "triple"], "Use count=2 or count=3 instead."),
    (&["pointer_scroll"], &["horizontal"], "Use axis='horizontal' instead."),
    (&["pointer_scroll"], &["discrete"], "Use unit='detent' instead."),
    (&["keyboard_press", "keyboard_hold"], &["key"], "Use keys instead."),
    (WINDOW, &["app_name"], "Use window={app_id} instead."),
    (WINDOW, &["window_id"], "Use window={id} instead."),
    (&["window_list"], &["app_name"], "Use filter={app_id} instead."),
    (&["window_list"], &["window_id"], "Use filter={id} instead."),
    (&["window_place"], &["x", "y", "width", "height"], "Use frame={x, y, width, height} instead."),
    (&["window_place"], &["desktop_id"], "Use desktop=<id from desktop_list> instead."),
    (&["element_query"], &["app_name"], "Use locator={app} instead."),
    (
        &["element_query"],
        &["query", "expected_states", "states", "role"],
        "Use locator={query, role, states} instead.",
    ),
    (&["element_query"], &["exact_name"], "Use locator={query, match:'exact'} instead."),
    (&["element_query"], &["spoken_name"], "Use locator={query, match:'spoken'} instead."),
    (
        &["element_query"],
        &["timeout_ms", "poll_interval_ms"],
        "Use wait={timeout_ms, poll_interval_ms} instead.",
    ),
    (&["element_act"], &["app_name"], "Use element={strict:{app}} instead."),
    (
        &["element_act"],
        &["query", "action_name"],
        "Use element={strict:{query}} and action instead.",
    ),
    (&["element_act"], &["exact_name"], "Use element={strict:{query, match:'exact'}} instead."),
    (&["element_act"], &["spoken_name"], "Use element={strict:{query, match:'spoken'}} instead."),
    (
        &["element_act"],
        &["fallback_action_names"],
        "Use '|'-separated fallbacks in action='Press|click' instead.",
    ),
    (&["wayland_list"], &["filter_protocol"], "Use filter instead."),
];

pub fn removed_argument_remedy(tool: &str, key: &str) -> Option<&'static str> {
    REMOVED_ARGUMENTS
        .iter()
        .find(|(tools, keys, _)| tools.contains(&tool) && keys.contains(&key))
        .map(|(_, _, remedy)| *remedy)
}

/// The two-line error for an argument key `tool` does not have.
///
/// The remedy names the replacement of a removed argument, else the closest property name, else
/// every valid argument.
pub fn unknown_argument_text(tool: &str, key: &str) -> String {
    let properties: Vec<&str> = self::tool(tool)
        .and_then(ToolDef::properties)
        .map(|properties| properties.keys().map(String::as_str).collect())
        .unwrap_or_default();
    let remedy = if let Some(remedy) = removed_argument_remedy(tool, key) {
        Cow::Borrowed(remedy)
    } else if let Some(close) = close_match(key, &properties) {
        Cow::Owned(format!("Did you mean \"{close}\"?"))
    } else if properties.is_empty() {
        Cow::Owned(format!("{tool} takes no arguments."))
    } else {
        Cow::Owned(format!("Valid arguments: {}.", properties.join(", ")))
    };
    format!("Unknown argument {} for {tool}.\n{remedy}", quoted(key))
}

/// The candidate most like `word`, if at least 0.6 of their characters are in common blocks (the
/// similarity of Ratcliff and Obershelp).
pub fn close_match<'a>(word: &str, candidates: &[&'a str]) -> Option<&'a str> {
    const CUTOFF: f64 = 0.6;
    let word: Vec<char> = word.chars().collect();
    let ratio = |matches: usize, total: usize| 2.0 * matches as f64 / total as f64;
    candidates
        .iter()
        .filter_map(|candidate| {
            let chars: Vec<char> = candidate.chars().collect();
            let total = chars.len() + word.len();
            // The lengths alone bound the ratio, which keeps a huge key cheap.
            if ratio(chars.len().min(word.len()), total) < CUTOFF {
                return None;
            }
            let score = ratio(matching_chars(&chars, &word), total);
            (score >= CUTOFF).then_some((score, *candidate))
        })
        .max_by(|a, b| a.0.total_cmp(&b.0).then_with(|| a.1.cmp(b.1)))
        .map(|(_, candidate)| candidate)
}

/// Characters in the longest common block and, recursively, in the blocks on both sides of it;
/// the earliest block in `a`, then in `b`, wins a tie.
fn matching_chars(a: &[char], b: &[char]) -> usize {
    let (mut start_a, mut start_b, mut size) = (0, 0, 0);
    for i in 0..a.len() {
        for j in 0..b.len() {
            let common = a[i..].iter().zip(&b[j..]).take_while(|(x, y)| x == y).count();
            if common > size {
                (start_a, start_b, size) = (i, j, common);
            }
        }
    }
    if size == 0 {
        return 0;
    }
    size + matching_chars(&a[..start_a], &b[..start_b])
        + matching_chars(&a[start_a + size..], &b[start_b + size..])
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::models::{ElementPoint, Point, RefAddr, StrictAddr, TypedArg, WindowKind};

    fn parse(tool: &str, arguments: Value) -> Result<Call> {
        parse_call(tool, arguments.as_object().expect("arguments are an object"))
    }

    fn parsed(tool: &str, arguments: Value) -> Call {
        parse(tool, arguments.clone()).unwrap_or_else(|error| panic!("{tool} {arguments}: {error}"))
    }

    fn error(tool: &str, arguments: Value) -> String {
        match parse(tool, arguments.clone()) {
            Ok(call) => panic!("{tool} {arguments} was accepted: {call:?}"),
            Err(error) => error.to_string(),
        }
    }

    /// What is wrong with the arguments, without the name of the tool.
    fn details(tool: &str, arguments: Value) -> String {
        let text = error(tool, arguments);
        let prefix = format!("Invalid arguments for {tool}: ");
        text.strip_prefix(&prefix).unwrap_or_else(|| panic!("{text}")).to_owned()
    }

    fn minimal(tool: &str) -> Value {
        let point = json!({"x": 1, "y": 2});
        match tool {
            "app_launch" => json!({"command": "true"}),
            "app_log" => json!({"pid": 1}),
            "element_act" => json!({"element": {"ref": "e1.1"}, "action": "Press"}),
            "window_focus" | "window_place" | "window_close" => json!({"window": {"id": "w"}}),
            "pointer_click" | "pointer_move" | "touch_tap" => json!({"target": point}),
            "pointer_move_relative" => json!({"dx": 1.5, "dy": -2.0}),
            "pointer_scroll" => json!({"target": point, "delta": 1}),
            "pointer_drag" | "touch_swipe" => json!({"from": point, "to": point}),
            "pointer_hold" => json!({"phase": "press", "target": point}),
            "keyboard_press" => json!({"keys": "a"}),
            "keyboard_type" | "clipboard_write" => json!({"text": "a"}),
            "keyboard_hold" => json!({"phase": "press", "keys": "a"}),
            "touch_pinch" => json!({"center": point, "start_distance": 1, "end_distance": 2}),
            "dbus_call" => json!({"service": "s", "path": "/", "interface": "i", "method": "m"}),
            _ => json!({}),
        }
    }

    #[test]
    fn params_fields_equal_schema_properties() {
        assert_eq!(tools().len(), 30);
        for tool in tools() {
            let call = parsed(&tool.name, minimal(&tool.name));
            let fields = serde_json::to_value(&call).expect("params serialize");
            let fields: Vec<_> = fields.as_object().expect("params are an object").keys().collect();
            let properties: Vec<_> = tool.properties().expect("properties").keys().collect();
            assert_eq!(fields, properties, "{}", tool.name);
        }
    }

    /// Whether `value` has everything `default` states; it may name more null fields.
    fn covers(value: &Value, default: &Value) -> bool {
        match default.as_object() {
            Some(fields) => fields.iter().all(|(key, field)| covers(&value[key], field)),
            None => value == default,
        }
    }

    #[test]
    fn omitted_arguments_take_the_published_defaults() {
        for tool in tools() {
            let arguments = minimal(&tool.name);
            let call = parsed(&tool.name, arguments.clone());
            let fields = serde_json::to_value(&call).expect("params serialize");
            for (key, property) in tool.properties().expect("properties") {
                if arguments.get(key).is_none() {
                    let default = property.get("default").unwrap_or(&Value::Null);
                    assert!(covers(&fields[key], default), "{} {key}: {fields}", tool.name);
                }
            }
        }
    }

    #[test]
    fn unknown_arguments_name_the_remedy() {
        for (tool, key, remedy) in [
            (
                "session_start",
                "app_command",
                "Call app_launch(command) after session_start instead.",
            ),
            ("session_start", "env", "Pass env to app_launch(command, env) instead."),
            ("session_start", "keep_screenshots", "Use retention={artifacts:true} instead."),
            (
                "session_start",
                "keep_home",
                "Use home='isolated' with retention={home:true} instead.",
            ),
            ("window_focus", "screenshot_after_ms", "Use capture={delays_ms:[...]} instead."),
            (
                "screen_capture",
                "screenshot_after_ms",
                "Valid arguments: window, region, max_edge, include_cursor.",
            ),
            ("pointer_click", "x", "Use target={x,y} instead."),
            ("touch_tap", "y", "Use target={x,y} instead."),
            ("window_place", "x", "Use frame={x, y, width, height} instead."),
            ("pointer_drag", "from_x", "Use from={x,y} instead."),
            ("touch_pinch", "center_y", "Use center={x,y} instead."),
            ("element_act", "window_id", "Valid arguments: element, action, capture."),
            ("element_act", "app_name", "Use element={strict:{app}} instead."),
            ("window_list", "app_name", "Use filter={app_id} instead."),
            ("window_list", "window_id", "Use filter={id} instead."),
            ("window_close", "app_name", "Use window={app_id} instead."),
            ("element_query", "states", "Use locator={query, role, states} instead."),
            ("element_query", "timeout_ms", "Use wait={timeout_ms, poll_interval_ms} instead."),
            ("element_query", "exact_name", "Use locator={query, match:'exact'} instead."),
            ("element_act", "exact_name", "Use element={strict:{query, match:'exact'}} instead."),
            ("pointer_scroll", "discrete", "Use unit='detent' instead."),
            ("keyboard_hold", "key", "Use keys instead."),
            ("keyboard_type", "unicode", "Valid arguments: text, method, capture."),
            ("pointer_click", "modifers", "Did you mean \"modifiers\"?"),
            ("session_stop", "force", "session_stop takes no arguments."),
        ] {
            // The key is refused although the required arguments are missing too.
            let expected = format!("Unknown argument \"{key}\" for {tool}.\n{remedy}");
            assert_eq!(error(tool, json!({ key: true })), expected);
        }
    }

    /// Split at the separators that are outside every bracket.
    fn split_outside<'t>(text: &'t str, separator: &str) -> Vec<&'t str> {
        let (mut parts, mut start, mut depth) = (Vec::new(), 0, 0);
        for (at, c) in text.char_indices() {
            match c {
                '{' | '[' | '<' => depth += 1,
                '}' | ']' | '>' => depth -= 1,
                _ if depth == 0 && at >= start && text[at..].starts_with(separator) => {
                    parts.push(&text[start..at]);
                    start = at + separator.len();
                }
                _ => {}
            }
        }
        parts.push(&text[start..]);
        parts
    }

    /// Whether `schema`, or one of the types it allows, has the field `text` names, with the
    /// fields and the choice that its value names: `match:'exact'`, `strict={query, app}`.
    fn accepts(root: &Value, schema: &Value, text: &str) -> bool {
        if let Some(path) = schema["$ref"].as_str() {
            return accepts(root, root.pointer(&path[1..]).expect("a definition"), text);
        }
        if let Some(arms) = schema["anyOf"].as_array() {
            return arms.iter().any(|arm| accepts(root, arm, text));
        }
        let (name, value) = text.split_once(['=', ':']).unwrap_or((text, ""));
        let Some(field) = schema["properties"].get(name.trim()) else { return false };
        if let Some(fields) = value.strip_prefix('{').and_then(|value| value.strip_suffix('}')) {
            return split_outside(fields, ",").iter().all(|text| accepts(root, field, text));
        }
        match (field["enum"].as_array(), value.trim_matches('\'')) {
            (Some(choices), choice) if !value.is_empty() => choices.iter().any(|c| c == choice),
            _ => true,
        }
    }

    #[test]
    fn every_remedy_names_arguments_of_a_tool_that_has_them() {
        let schema = |name: &str| &tool(name).expect("a tool").input_schema;
        for (tools, keys, remedy) in REMOVED_ARGUMENTS {
            for tool in *tools {
                for key in *keys {
                    assert!(!accepts(schema(tool), schema(tool), key), "{tool} has {key}");
                }
                let hint = remedy.strip_suffix(" instead.").expect(remedy);
                // Either another tool to call, or arguments of this one.
                let (tool, arguments) = if let Some(call) = hint.split_once("app_launch(") {
                    let (arguments, _) = call.1.split_once(')').expect(remedy);
                    ("app_launch", split_outside(arguments, ","))
                } else {
                    let hint = hint.strip_prefix("Use ").expect(remedy);
                    let hint = hint.strip_prefix("'|'-separated fallbacks in ").unwrap_or(hint);
                    let parts =
                        [" and ", " or ", " with "].iter().fold(vec![hint], |parts, word| {
                            parts.into_iter().flat_map(|part| split_outside(part, word)).collect()
                        });
                    (*tool, parts)
                };
                for argument in arguments {
                    assert!(
                        accepts(schema(tool), schema(tool), argument),
                        "{tool} has no {argument}: {remedy}"
                    );
                }
            }
        }
    }

    #[test]
    fn close_matches_share_most_characters() {
        assert_eq!(close_match("abcd", &["bcde", "xyz"]), Some("bcde"));
        // 2 * 3 / 10 is exactly the cutoff.
        assert_eq!(close_match("abcxx", &["abcyy"]), Some("abcyy"));
        assert_eq!(close_match("abxx", &["abyyy"]), None);
        // Equal scores: the greater name wins.
        assert_eq!(close_match("ab", &["abx", "aby"]), Some("aby"));
        assert_eq!(close_match("", &["a"]), None);
    }

    #[test]
    fn removed_and_unknown_tools() {
        assert_eq!(
            error("mouse_click", json!({"x": 1})),
            "Unknown tool: mouse_click. Removed in kwin-mcp 1.0; \
             use pointer_click(target={x,y}, ...)."
        );
        assert_eq!(error("no_such_tool", json!({})), "Unknown tool: no_such_tool");
        assert_eq!(removed_tool_text("pointer_click"), None);
    }

    #[test]
    fn explicit_null_equals_omission() {
        for (tool, nulls) in [
            ("pointer_move", json!({"capture": null})),
            ("element_query", json!({"wait": null})),
            ("window_list", json!({"filter": null})),
            ("app_launch", json!({"env": null})),
            ("screen_capture", json!({"region": null, "max_edge": null})),
            ("pointer_click", json!({"modifiers": null, "capture": null})),
            // Clients that send JSON text send null that way as well.
            ("pointer_click", json!({"modifiers": "null", "capture": "null"})),
        ] {
            let mut arguments = minimal(tool);
            let explicit = arguments.as_object_mut().expect("an object");
            explicit.extend(nulls.as_object().expect("an object").clone());
            assert_eq!(parsed(tool, arguments), parsed(tool, minimal(tool)), "{tool}");
        }
    }

    #[test]
    fn objects_and_unions_become_models() {
        let Call::PointerClick(click) = parsed(
            "pointer_click",
            json!({"target": {"x": 10, "y": 20}, "button": "right", "count": "2", "hold_ms": 30.0}),
        ) else {
            panic!("not a click");
        };
        assert_eq!(click.target, Target::Point(Point { x: 10, y: 20 }));
        assert_eq!(click.button, MouseButtonName::Right);
        assert_eq!((click.count, click.hold_ms, click.modifiers), (2, 30, None));

        // An object sent as JSON text, with a defaulted field.
        let Call::PointerMove(moved) =
            parsed("pointer_move", json!({"target": r#"{"ref": "e1.3", "dx": 4}"#}))
        else {
            panic!("not a move");
        };
        let element = ElementPoint { r#ref: "e1.3".into(), dx: 4, dy: 0 };
        assert_eq!(moved.target, Target::Element(element));

        let locator =
            Locator { query: Some("OK".into()), app: Some("kcalc".into()), ..Locator::default() };
        for (address, expected) in [
            (
                json!({"strict": {"query": "OK", "app": "kcalc"}}),
                ElementAddress::Strict(StrictAddr { strict: locator }),
            ),
            (json!({"ref": "e2.7"}), ElementAddress::Ref(RefAddr { r#ref: "e2.7".into() })),
        ] {
            let arguments = json!({"element": address, "action": "Press"});
            let Call::ElementAct(act) = parsed("element_act", arguments) else {
                panic!("not an element_act");
            };
            assert_eq!(act.element, expected);
        }

        let Call::WindowList(list) =
            parsed("window_list", json!({"filter": {"kind": ["normal"], "active": "yes"}}))
        else {
            panic!("not a window_list");
        };
        let filter = list.filter.expect("a filter");
        assert_eq!(filter.kind, Some(vec![WindowKind::Normal]));
        assert_eq!(filter.active, Some(true));

        let mut arguments = minimal("dbus_call");
        arguments["args"] = json!(["string:a", {"type": "int32", "value": 5}]);
        let Call::DbusCall(call) = parsed("dbus_call", arguments) else {
            panic!("not a dbus_call");
        };
        let typed = TypedArg {
            r#type: "int32".into(),
            value: json!(5),
            element_type: None,
            key_type: None,
            value_type: None,
        };
        let expected = vec![DbusArg::Text("string:a".into()), DbusArg::Typed(typed)];
        assert_eq!(call.args, Some(expected));
    }

    #[test]
    fn json_text_stays_text_in_string_fields() {
        for text in ["null", "[1]", "{}", "5"] {
            let Call::KeyboardType(call) = parsed("keyboard_type", json!({"text": text})) else {
                panic!("not a keyboard_type");
            };
            assert_eq!(call.text, text);
        }
    }

    #[test]
    fn integers_are_lax_but_never_booleans() {
        for (value, expected) in [
            (json!(" 7 "), 7),
            (json!("+07"), 7),
            (json!("-9223372036854775808"), i64::MIN),
            (json!(3.0), 3),
        ] {
            assert_eq!(lax_int(&value), Ok(expected), "{value}");
        }
        for value in ["", "abc", "7.", "7.0", "7.5", "1e3", "1_0", "+-1", "- 1"].map(Value::from) {
            assert_eq!(lax_int(&value), Err(NOT_AN_INTEGER), "{value}");
        }
        assert_eq!(lax_int(&json!(1.5)), Err(NOT_AN_INTEGER));
        assert_eq!(lax_int(&json!(1e30)), Err(TOO_LARGE));
        assert_eq!(lax_int(&json!("9223372036854775808")), Err(TOO_LARGE));
        assert_eq!(details("app_log", json!({"pid": true})), "pid must be an integer");
    }

    #[test]
    fn numbers_are_lax_but_finite_and_bounded() {
        for (value, expected) in
            [(json!(-3), -3.0), (json!(2.5), 2.5), (json!(" 1e2 "), 100.0), (json!("-0.5"), -0.5)]
        {
            assert_eq!(lax_float(&value), Ok(expected), "{value}");
        }
        for value in ["", "1,5", "inf", "-inf", "NaN"].map(Value::from) {
            assert_eq!(lax_float(&value), Err(NOT_A_NUMBER), "{value}");
        }
        for value in [json!(true), json!(null), json!([1])] {
            assert_eq!(lax_float(&value), Err(NOT_A_NUMBER), "{value}");
        }
        for (arguments, expected) in [
            (json!({"dx": true}), "dx must be a number; dy is required"),
            (json!({"dx": 1e39, "dy": 0}), "dx must be at most 1000000"),
            (json!({"dx": 0, "dy": "-2e6"}), "dy must be at least -1000000"),
        ] {
            assert_eq!(details("pointer_move_relative", arguments), expected);
        }
    }

    #[test]
    fn output_count_is_a_strict_positive_integer() {
        let Call::SessionStart(start) = parsed("session_start", json!({"output_count": 2})) else {
            panic!("not a session_start");
        };
        assert_eq!(start.output_count, 2);
        for value in
            [json!(0), json!(-1), json!(true), json!(1.5), json!(2.0), json!("2"), json!(null)]
        {
            let text = details("session_start", json!({"output_count": value}));
            assert!(text.starts_with("output_count must be "), "{text}");
        }
    }

    #[test]
    fn boolean_literals() {
        for text in ["true", "tRuE", "YES", "1", "on", "t", "y"] {
            assert_eq!(lax_bool(&json!(text)), Ok(true), "{text}");
        }
        for text in ["false", "fAlSe", "No", "0", "OFF", "f", "n"] {
            assert_eq!(lax_bool(&json!(text)), Ok(false), "{text}");
        }
        for value in [json!(""), json!("tue"), json!("2"), json!(" true "), json!(2), json!(-1)] {
            assert_eq!(lax_bool(&value), Err(NOT_A_BOOLEAN), "{value}");
        }
        for value in [json!(null), json!([]), json!(0.5)] {
            assert_eq!(lax_bool(&value), Err(NOT_A_BOOLEAN), "{value}");
        }
    }

    #[test]
    fn a_union_error_explains_the_form_that_was_meant() {
        // Published in place, and as $ref.
        for (tool, argument) in [("pointer_click", "target"), ("pointer_drag", "from")] {
            for (value, expected) in [
                (json!({"x": 1}), "{}.y is required"),
                (json!({"ref": "e1.1", "dx": "a"}), "{}.dx must be an integer"),
                // A field of each form, of neither, and no object at all.
                (json!({"x": 1, "y": 2, "ref": "e1.1"}), "{} must be FORMS"),
                (json!({"left": 1}), "{} must be FORMS"),
                (json!("not json"), "{} must be FORMS"),
            ] {
                let mut arguments = minimal(tool);
                arguments[argument] = value;
                let forms = "an object with x and y, or an object with ref";
                let expected = expected.replace("{}", argument).replace("FORMS", forms);
                assert_eq!(details(tool, arguments), expected);
            }
        }
        assert_eq!(
            details("element_act", json!({"element": {}, "action": "Press"})),
            "element must be an object with ref, or an object with strict"
        );
    }

    #[test]
    fn every_error_of_a_call_is_reported() {
        let arguments = json!({"target": {"x": 1}, "count": 4, "button": "lefty"});
        assert_eq!(
            details("pointer_click", arguments),
            "target.y is required; button must be \"left\", \"right\" or \"middle\"; \
             count must be at most 3"
        );
    }

    #[test]
    fn validation_texts() {
        let window = json!({"id": "w"});
        for (tool, arguments, expected) in [
            ("touch_swipe", json!({"fingers": 0}), "fingers must be at least 1"),
            ("pointer_click", json!({"count": 4}), "count must be at most 3"),
            (
                "screen_capture",
                json!({"region": {"x": 0, "y": 0, "width": 0, "height": 1}}),
                "region.width must be greater than 0",
            ),
            (
                "screen_capture",
                json!({"region": {"x": 0, "y": 0, "width": 1}}),
                "region.height is required",
            ),
            (
                "window_place",
                json!({"window": window, "frame": {}}),
                "frame: needs at least one of x, y, width or height",
            ),
            (
                "window_place",
                json!({"window": window, "frame": {"x": true}}),
                "frame.x must be an integer",
            ),
            (
                "window_place",
                json!({"window": window, "frame": {"x": 1.5}}),
                "frame.x must be an integer",
            ),
            ("window_list", json!({"filter": {"kind": []}}), "filter.kind must not be empty"),
            (
                "window_list",
                json!({"filter": {"kind": ["toolbar"]}}),
                r#"filter.kind.0 must be "normal", "dialog", "utility", "popup", "shell" or "other""#,
            ),
            (
                "element_query",
                json!({"locator": {"match": "exact"}}),
                "locator: match requires query",
            ),
            ("element_query", json!({"wait": {"bogus": 1}}), "wait.bogus is not a known field"),
            ("session_start", json!({"retention": null}), "retention must be an object"),
            ("keyboard_hold", json!({"phase": "relase"}), r#"phase must be "press" or "release""#),
            ("app_launch", json!({"env": {"A": 1}}), "env.A must be a string"),
            // Refused text is not repeated: it can be a password.
            ("keyboard_type", json!({"text": ["hunter2"]}), "text must be a string"),
        ] {
            let mut complete = minimal(tool);
            let entries = complete.as_object_mut().expect("an object");
            entries.extend(arguments.as_object().expect("an object").clone());
            assert_eq!(details(tool, complete), expected);
        }
    }

    #[test]
    fn gates() {
        for (tool, gate) in [
            ("session_start", Gate::NoSession),
            ("session_stop", Gate::None),
            ("wayland_list", Gate::Session),
            ("touch_tap", Gate::Input),
            ("clipboard_read", Gate::Clipboard),
        ] {
            assert_eq!(parsed(tool, minimal(tool)).requires(), gate, "{tool}");
        }
    }
}
