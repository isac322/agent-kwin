//! Input against the stand-in for KWin, through the tools: devices that come late, go, or are
//! replaced, a connection that ends, the end of the server, and keyboard layouts.

use std::collections::HashMap;
use std::fs::{self, File};
use std::thread;
use std::time::{Duration, Instant};

use rustix::process::Signal;
use serde_json::{Value, json};

use crate::kwin::{Eis, Kwin};
use crate::program::{Server, agent_kwin};
use crate::xkb;

const CLOSED: &str = "KWin closed the EIS connection; input is unavailable";
/// The client waits 1 s for the replacement of a device. A call that fails sooner did not wait.
const NO_WAIT: Duration = Duration::from_millis(900);
const GAP: Duration = Duration::from_millis(200);

const LEFT: u32 = 0x110;
const CTRL: u32 = 29;
const SHIFT: u32 = 42;
const KEY_T: u32 = 20;
const ALT: u32 = 56;
const CAPS_LOCK: u32 = 58;
const SUPER: u32 = 125;

fn a() -> Value {
    json!({"x": 100, "y": 200})
}

fn b() -> Value {
    json!({"x": 400, "y": 200})
}

struct Tool {
    name: &'static str,
    arguments: Value,
    role: &'static str,
    /// The events that one call sends.
    events: &'static [&'static str],
}

impl Tool {
    /// What one call leaves in the log, if it reaches the device called `device`.
    fn on(&self, device: &str) -> Vec<(&'static str, String)> {
        self.events.iter().map(|event| (*event, device.to_owned())).collect()
    }
}

/// Tools that together use every kind of request.
fn tools() -> [Tool; 7] {
    let tool = |name, arguments, role, events| Tool { name, arguments, role, events };
    [
        tool("pointer_move", json!({"target": a()}), "pointer", &["motion", "motion"]),
        tool(
            "pointer_click",
            json!({"target": a()}),
            "pointer",
            &["motion", "motion", "button", "button"],
        ),
        tool(
            "pointer_scroll",
            json!({"target": a(), "delta": 1}),
            "pointer",
            &["motion", "motion", "scroll", "scroll_stop"],
        ),
        tool(
            "pointer_scroll",
            json!({"target": a(), "delta": 1, "unit": "detent"}),
            "pointer",
            &["motion", "motion", "scroll_discrete", "scroll_stop"],
        ),
        tool(
            "pointer_move_relative",
            json!({"dx": 4, "dy": -2.5}),
            "relative",
            &["relative_motion"],
        ),
        tool("keyboard_press", json!({"keys": "a"}), "keyboard", &["key", "key"]),
        tool("touch_tap", json!({"target": a()}), "pointer", &["touch_down", "touch_up"]),
    ]
}

fn press(server: &mut Server, keys: &str) {
    server.result("keyboard_press", &json!({"keys": keys}));
}

fn pairs(events: &[(&'static str, &str)]) -> Vec<(&'static str, String)> {
    events.iter().map(|(name, device)| (*name, (*device).to_owned())).collect()
}

/// The error of a call, and how long it took.
fn failure(server: &mut Server, tool: &str, arguments: &Value) -> (String, Duration) {
    let started = Instant::now();
    let error = server.error(tool, arguments);
    (error, started.elapsed())
}

// -- Handshake ---------------------------------------------------------------------------------

/// Each tool reaches the device of its kind, and the stop ends the connection cleanly.
#[test]
fn a_handshake_starts_the_devices_of_every_tool() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    assert_eq!(kwin.devices("start"), ["keyboard", "pointer", "relative"]);
    for tool in tools() {
        kwin.forget();
        server.result(tool.name, &tool.arguments);
        assert_eq!(kwin.reached(), tool.on(tool.role), "{} {}", tool.name, tool.arguments);
    }
    let stopped = server.result("session_stop", &json!({}));
    assert_eq!((&stopped["stopped"], &stopped["warnings"]), (&json!(true), &json!([])));
    kwin.wait_for("the end of the connection", |log| log.returned == log.cookies);
    assert_eq!(kwin.devices("stop"), ["keyboard", "pointer", "relative"]);
    let log = kwin.log();
    assert_eq!((log.cookies.len(), log.disconnects), (1, 1));
}

#[test]
fn a_keyboard_replaced_during_the_handshake_is_not_used() {
    let kwin = Kwin::start();
    kwin.run(|eis| {
        eis.on_bind = Some(Box::new(|eis| {
            eis.add_all();
            eis.replace("keyboard");
        }));
    });
    press(&mut kwin.connected(), "a");
    assert_eq!(kwin.reached(), pairs(&[("key", "keyboard2"); 2]));
}

#[test]
fn a_handshake_waits_for_the_pointer_and_the_keyboard() {
    let kwin = Kwin::start();
    kwin.run(|eis| {
        eis.on_bind = Some(Box::new(|eis| {
            // Longer than one read of the handshake waits.
            eis.later(Duration::from_millis(400), |eis| eis.add("pointer"));
            eis.later(Duration::from_millis(800), |eis| eis.add("keyboard"));
        }));
    });
    let mut server = kwin.connected();
    server.result("pointer_move", &json!({"target": a()}));
    press(&mut server, "a");
    let [motion, key] = [("motion", "pointer"), ("key", "keyboard")];
    assert_eq!(kwin.reached(), pairs(&[motion, motion, key, key]));
}

/// The session works without input, says why, and leaves no client in KWin.
#[test]
fn a_failed_handshake_leaves_a_session_without_input() {
    type Break = fn(&mut Eis);
    let ended = "(EIS server disconnected during handshake)";
    let breaks: [(&str, Break); 2] = [
        (ended, |eis| eis.on_bind = Some(Box::new(Eis::disconnect))),
        ("(", |eis| eis.descriptor = Some(File::open("/dev/null").unwrap().into())),
    ];
    for (reason, action) in breaks {
        let kwin = Kwin::start();
        kwin.run(action);
        let mut server = Server::start(&[]);
        let session = kwin.connect(&mut server);
        assert_eq!(session.get("input_backend"), Some(&Value::Null), "{session}");
        let expected = format!("No input backend available {reason}");
        let warnings: Vec<_> =
            session["warnings"].as_array().unwrap().iter().map(|w| w.as_str().unwrap()).collect();
        let input: Vec<_> = warnings.iter().filter(|w| w.starts_with("No input")).collect();
        assert!(input.len() == 1 && input[0].starts_with(&expected), "{warnings:?}");
        kwin.wait_for("the end of the connection", |log| {
            log.cookies.len() == 1 && log.returned == log.cookies
        });
        let error = server.error("pointer_move", &json!({"target": a()}));
        assert!(error.starts_with("No input backend"), "{error}");
        assert!(kwin.events(|_| true).is_empty());
    }
}

/// KWin may refuse the relative pointer; only its tool needs one.
#[test]
fn a_seat_without_a_relative_pointer_fails_only_its_tool() {
    let kwin = Kwin::start();
    kwin.run(|eis| {
        eis.on_bind = Some(Box::new(|eis| {
            eis.add("pointer");
            eis.add("keyboard");
        }));
    });
    let mut server = kwin.connected();
    let error = server.error("pointer_move_relative", &json!({"dx": 1, "dy": 1}));
    assert_eq!(error, "No relative pointer device available from EIS");
    server.result("pointer_move", &json!({"target": a()}));
    assert_eq!(kwin.reached(), pairs(&[("motion", "pointer"); 2]));
}

#[test]
fn a_relative_motion_leaves_the_held_button_and_key_down() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    server.result("pointer_hold", &json!({"phase": "press", "target": a()}));
    server.result("keyboard_hold", &json!({"phase": "press", "keys": "shift"}));
    kwin.forget();
    let moved = server.result("pointer_move_relative", &json!({"dx": 4, "dy": -2.5}));
    assert_eq!(kwin.reached(), pairs(&[("relative_motion", "relative")]));
    assert_eq!(moved["held"], json!({"buttons": ["left"], "keys": ["shift"]}));
    assert_eq!((&moved["at"], &moved["warnings"]), (&Value::Null, &json!([])));
    // The absolute move still refuses to turn into a drag.
    let error = server.error("pointer_move", &json!({"target": a()}));
    assert!(error.starts_with("pointer_move refused"), "{error}");
}

// -- Replacement -------------------------------------------------------------------------------

/// The removal has arrived, and the replacement comes while the tool waits for it.
#[test]
fn a_tool_waits_for_the_replacement_of_its_device() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    let mut numbers = HashMap::from([("pointer", 1), ("keyboard", 1), ("relative", 1)]);
    for tool in tools() {
        let role = tool.role;
        kwin.forget();
        kwin.run(move |eis| {
            eis.remove(role);
            eis.later(GAP, move |eis| eis.add(role));
        });
        server.result(tool.name, &tool.arguments);
        *numbers.get_mut(role).unwrap() += 1;
        let device = format!("{role}{}", numbers[role]);
        assert_eq!(kwin.reached(), tool.on(&device), "{}", tool.name);
        assert_eq!(kwin.devices("start"), [device]);
    }
}

/// KWin replaces the device as soon as the first event of the gesture arrives.
#[test]
fn a_gesture_goes_on_with_the_replacement() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    kwin.run(|eis| eis.once("motion", |eis| eis.replace("pointer")));
    server.result("pointer_drag", &json!({"from": a(), "to": b()}));
    // The new pointer gets a press again that was under way to the old one.
    let mut controls = kwin.controls();
    controls.dedup();
    assert_eq!(controls, [(LEFT, true), (LEFT, false)]);
    let buttons = kwin.events(|name| name == "button");
    assert_eq!(buttons.last().unwrap().device, "pointer2", "{buttons:?}");

    kwin.run(|eis| eis.once("key", |eis| eis.replace("keyboard")));
    server.result("keyboard_type", &json!({"text": "aaaaaaaa"}));
    // Keys under way when the removal went out may be lost with the old keyboard.
    let keys = kwin.events(|name| name == "key");
    assert_eq!(keys.last().unwrap().device, "keyboard2", "{keys:?}");
}

#[test]
fn a_lost_keyboard_leaves_the_pointer_alone() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    kwin.run(|eis| eis.remove("keyboard"));
    let started = Instant::now();
    server.result("pointer_move", &json!({"target": a()}));
    assert!(started.elapsed() < NO_WAIT, "{:?}", started.elapsed());
    kwin.run(|eis| eis.replace("pointer"));
    let lost = "KWin removed the EIS keyboard device and no usable replacement arrived within 1 s";
    let keys = json!({"keys": "a"});
    let (error, elapsed) = failure(&mut server, "keyboard_press", &keys);
    assert_eq!(error, lost);
    assert!(elapsed < Duration::from_secs(3), "{elapsed:?}");
    let (error, elapsed) = failure(&mut server, "keyboard_press", &keys);
    assert_eq!(error, lost);
    assert!(elapsed < NO_WAIT, "{elapsed:?}");
    server.result("pointer_move", &json!({"target": a()}));
    let [old, new] = [("motion", "pointer"), ("motion", "pointer2")];
    assert_eq!(kwin.reached(), pairs(&[old, old, new, new]));
    assert_eq!(kwin.log().disconnects, 0);
}

#[test]
fn repeated_replacements_end_in_a_clean_stop() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    for number in 2..5 {
        kwin.run(|eis| {
            eis.replace("pointer");
            eis.replace("keyboard");
        });
        kwin.forget();
        server.result("pointer_move", &json!({"target": a()}));
        press(&mut server, "a");
        let (pointer, keyboard) = (format!("pointer{number}"), format!("keyboard{number}"));
        let [motion, key] = [("motion", &*pointer), ("key", &*keyboard)];
        assert_eq!(kwin.reached(), pairs(&[motion, motion, key, key]));
    }
    let stopped = server.result("session_stop", &json!({}));
    assert_eq!((&stopped["stopped"], &stopped["warnings"]), (&json!(true), &json!([])));
    // Naming a removed device would be an error of the protocol.
    assert_eq!(kwin.devices("stop"), ["keyboard4", "pointer4", "relative"]);
    assert_eq!(kwin.log().strays, 0);
}

#[test]
fn a_touch_on_a_removed_device_is_abandoned() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    kwin.run(|eis| eis.once("touch_down", |eis| eis.replace("pointer")));
    let error = server.error("touch_tap", &json!({"target": a(), "hold_ms": 300}));
    assert!(error.starts_with("KWin removed the EIS touch device while touch 0 was"), "{error}");
    assert_eq!(kwin.reached(), pairs(&[("touch_down", "pointer")]));
    kwin.forget();
    server.result("touch_tap", &json!({"target": b()}));
    assert_eq!(kwin.reached(), pairs(&[("touch_down", "pointer2"), ("touch_up", "pointer2")]));
    assert_eq!(kwin.log().disconnects, 0);
}

/// The start for the first resume crosses the pause and does not count. The keys only arrive if the
/// client notices the pause and starts the keyboard again after the second resume.
#[test]
fn a_paused_device_is_started_again_before_use() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    kwin.run(|eis| {
        eis.replace("keyboard");
        eis.pause("keyboard");
        eis.later(GAP, |eis| eis.resume("keyboard"));
    });
    press(&mut server, "a");
    assert_eq!(kwin.reached(), pairs(&[("key", "keyboard2"); 2]));
    assert_eq!(kwin.devices("start"), ["keyboard", "keyboard2", "pointer", "relative"]);
}

#[test]
fn events_that_concern_no_tool_are_ignored() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    kwin.run(Eis::chatter);
    press(&mut server, "a");
    assert_eq!(kwin.reached(), pairs(&[("key", "keyboard"); 2]));
    kwin.wait_for("the answer to the ping", |log| log.pongs == 1);
    assert_eq!(server.result("session_info", &json!({}))["warnings"], json!([]));
}

// -- Disconnect --------------------------------------------------------------------------------

#[test]
fn after_a_disconnect_every_tool_fails_at_once_and_the_stop_is_quiet() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    server.result("keyboard_hold", &json!({"phase": "press", "keys": "shift"}));
    kwin.run(Eis::disconnect);
    let info = server.result("session_info", &json!({}));
    let warning = "EIS disconnected: held input is no longer tracked; KWin may keep it pressed";
    assert_eq!(info["warnings"], json!([warning]));
    let nothing = json!({"buttons": [], "keys": []});
    assert_eq!(info["held"], nothing);
    assert_eq!(info["session"].get("input_backend"), Some(&Value::Null), "{info}");
    kwin.forget();
    for tool in tools() {
        let (error, elapsed) = failure(&mut server, tool.name, &tool.arguments);
        assert!(error.starts_with(CLOSED), "{}: {error}", tool.name);
        assert!(elapsed < NO_WAIT, "{}: {elapsed:?}", tool.name);
    }
    let stopped = server.result("session_stop", &json!({}));
    assert_eq!((&stopped["stopped"], &stopped["released"]), (&json!(true), &nothing));
    assert!(kwin.reached().is_empty());
}

#[test]
fn a_disconnect_ends_a_gesture() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    kwin.run(|eis| eis.once("button", Eis::disconnect));
    let drag = json!({"from": a(), "to": b(), "dwell_ms": 60_000});
    assert!(server.error("pointer_drag", &drag).starts_with(CLOSED));
    kwin.forget();
    let (error, elapsed) = failure(&mut server, "pointer_move", &json!({"target": a()}));
    assert!(error.starts_with(CLOSED) && elapsed < NO_WAIT, "{error} {elapsed:?}");
    assert!(kwin.reached().is_empty());
}

// -- The end of the server ---------------------------------------------------------------------

#[test]
fn the_end_of_the_server_releases_everything() {
    for signal in [None, Some(Signal::TERM)] {
        let kwin = Kwin::start();
        let mut server = kwin.connected();
        server.result("keyboard_hold", &json!({"phase": "press", "keys": "ctrl"}));
        let held = server.result("pointer_hold", &json!({"phase": "press", "target": a()}));
        assert_eq!(held["held"], json!({"buttons": ["left"], "keys": ["ctrl"]}));
        let status = server.end(signal);
        assert_eq!(status.code(), Some(signal.map_or(0, |signal| 128 + signal.as_raw())));
        let expected = [(CTRL, true), (LEFT, true), (CTRL, false), (LEFT, false)];
        assert_eq!(kwin.controls(), expected, "{signal:?}");
    }
}

/// The drag stops waiting and releases the button, then the modifier.
#[test]
fn the_end_of_the_server_ends_a_drag() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    let drag = json!({"from": a(), "to": b(), "modifiers": "ctrl", "dwell_ms": 60_000});
    server.begin("pointer_drag", &drag);
    kwin.wait_for("the press of the drag", |log| log.count("button") == 1);
    let status = server.end(Some(Signal::TERM));
    assert_eq!(status.code(), Some(128 + Signal::TERM.as_raw()));
    let expected = [(CTRL, true), (LEFT, true), (LEFT, false), (CTRL, false)];
    assert_eq!(kwin.controls(), expected);
    let rest = server.rest();
    assert!(!rest.contains("structuredContent"), "{rest}");
}

// -- Capabilities and timing -------------------------------------------------------------------

/// Without a touch device a tap goes to the absolute pointer, which cannot take it.
#[test]
fn a_pointer_without_touch_refuses_a_tap() {
    let kwin = Kwin::start();
    kwin.run(|eis| eis.touch = false);
    let mut server = kwin.connected();
    server.error("touch_tap", &json!({"target": a()}));
    server.result("pointer_move", &json!({"target": a()}));
    assert_eq!(kwin.reached(), pairs(&[("motion", "pointer"); 2]));
}

/// Like libeis, `reis` takes 16 contacts at once. It refuses one more, and an ID that is in use.
#[test]
fn a_swipe_may_use_every_contact() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    let swipe = |fingers| json!({"from": a(), "to": b(), "fingers": fingers, "duration_ms": 0});
    server.result("touch_swipe", &swipe(16));
    let count = || {
        let log = kwin.log();
        (log.count("touch_down"), log.count("touch_up"))
    };
    assert_eq!(count(), (16, 16));
    let error = server.error("touch_swipe", &swipe(17));
    assert!(error.contains("fingers must be at most 16, got 17"), "{error}");
    server.result("touch_tap", &json!({"target": a()}));
    assert_eq!(count(), (17, 17));
}

/// Each key is sent on its own, 10 ms after the one before it.
#[test]
fn the_keys_of_a_chord_are_spaced() {
    let kwin = Kwin::start();
    let mut server = kwin.connected();
    let median = |mut gaps: Vec<Duration>| {
        gaps.sort();
        gaps[gaps.len() / 2]
    };
    let medians = [(); 3].map(|()| {
        kwin.forget();
        press(&mut server, "ctrl+shift+t");
        let down = [CTRL, SHIFT, KEY_T].map(|code| (code, true));
        let up = [KEY_T, SHIFT, CTRL].map(|code| (code, false));
        assert_eq!(kwin.controls(), [down, up].concat());
        let keys = kwin.events(|name| name == "key");
        let pairs = || keys.windows(2).map(|pair| (&pair[0], &pair[1]));
        let sent = pairs().map(|(a, b)| Duration::from_micros(b.sent - a.sent)).collect::<Vec<_>>();
        assert!(sent.iter().all(|gap| *gap >= Duration::from_millis(9)), "{sent:?}");
        (median(sent), median(pairs().map(|(a, b)| b.received - a.received).collect()))
    });
    // A busy computer may send late or read several keys at once, but not every time.
    let [most, least] = [30, 7].map(Duration::from_millis);
    assert!(medians.iter().any(|(sent, _)| *sent <= most), "{medians:?}");
    assert!(medians.iter().any(|(_, received)| *received >= least), "{medians:?}");
}

// -- Keyboard layouts --------------------------------------------------------------------------

/// The keymap of the desktop's keyboards.
fn with_layout(layouts: &str, variant: &str, options: &str) -> (Kwin, Vec<u8>) {
    let kwin = Kwin::start();
    let keymap = xkb::keymap(layouts, variant, options);
    let copy = keymap.clone();
    kwin.run(move |eis| eis.keymap = Some(copy));
    (kwin, keymap)
}

#[test]
fn text_and_shortcuts_follow_the_layout() {
    // Each character is on another key, or on a dead key, in one of the layouts.
    let text = "zyqam/?@[#{~'_\\";
    let layouts = [("es", ""), ("de", ""), ("fr", ""), ("us", "dvorak"), ("us", "intl")];
    thread::scope(|scope| {
        for (layout, variant) in layouts {
            scope.spawn(move || {
                let (kwin, keymap) = with_layout(layout, variant, "");
                let mut server = kwin.connected();
                server.result("keyboard_type", &json!({"text": text}));
                for chord in ["ctrl+a", "ctrl+w", "plus", "shift+/"] {
                    press(&mut server, chord);
                }
                let mut expected: Vec<String> = text.chars().map(String::from).collect();
                expected.extend(["Control+a", "Control+w", "+", "?"].map(str::to_owned));
                assert_eq!(xkb::typed(&keymap, &kwin.controls()), expected, "{layout} {variant}");
            });
        }
    });
}

/// Ctrl is on Caps Lock, and Alt and Super have changed places (#202).
#[test]
fn modifiers_follow_the_keyboard_options() {
    let (kwin, keymap) = with_layout("us", "", "ctrl:swapcaps,altwin:swap_alt_win");
    let mut server = kwin.connected();
    press(&mut server, "ctrl+a");
    let keys = kwin.controls();
    assert_eq!(xkb::typed(&keymap, &keys), ["Control+a"]);
    assert_eq!(keys[0], (CAPS_LOCK, true));
    kwin.forget();
    server.result("pointer_click", &json!({"target": a(), "modifiers": "alt+super"}));
    assert_eq!(kwin.controls()[..3], [(SUPER, true), (ALT, true), (LEFT, true)]);
}

#[test]
fn characters_are_refused_when_the_layout_is_unknown() {
    let none = "Cannot read the desktop's keyboard layout: KWin sent no keymap";
    // The stand-in does not tell which of several layouts is active.
    let unclear = "Cannot tell which of the desktop's 2 keyboard layouts is active: ";
    for (layouts, reason) in [(None, none), (Some("us,ru"), unclear)] {
        let kwin = Kwin::start();
        let keymap = layouts.map(|layouts| xkb::keymap(layouts, "", ""));
        kwin.run(|eis| eis.keymap = keymap);
        let mut server = kwin.connected();
        for (tool, arguments) in [
            ("keyboard_type", json!({"text": "a"})),
            ("keyboard_press", json!({"keys": "ctrl+c"})),
            ("keyboard_hold", json!({"phase": "press", "keys": "/"})),
        ] {
            let error = server.error(tool, &arguments);
            assert!(error.starts_with(reason), "{tool}: {error}");
        }
        assert!(kwin.controls().is_empty());
        assert_keys_of_every_layout(&kwin, &mut server);
    }
}

fn assert_keys_of_every_layout(kwin: &Kwin, server: &mut Server) {
    press(server, "ctrl+Return");
    server.result("keyboard_type", &json!({"text": " \n"}));
    let codes: Vec<_> = kwin.controls().into_iter().map(|(code, _)| code).collect();
    assert_eq!(codes, [CTRL, 28, 28, CTRL, 57, 57, 28, 28]);
}

/// A container without KWin may lack the library that reads the keymap.
#[test]
fn without_libxkbcommon_only_characters_are_refused() {
    let kwin = Kwin::start();
    // The loader stops at the first library of this name, and this one is unusable.
    let libraries = tempfile::tempdir().unwrap();
    for name in ["libxkbcommon.so.0", "libxkbcommon.so"] {
        fs::write(libraries.path().join(name), "not a library").unwrap();
    }
    let mut server = Server::of(agent_kwin(&["mcp"]).env("LD_LIBRARY_PATH", libraries.path()));
    kwin.connect(&mut server);
    let missing = "Cannot read the desktop's keyboard layout: libxkbcommon not found. Install \
                   libxkbcommon (e.g. 'sudo pacman -S libxkbcommon' or 'sudo apt install \
                   libxkbcommon0').";
    assert_eq!(server.error("keyboard_press", &json!({"keys": "ctrl+a"})), missing);
    let text = server.error("keyboard_type", &json!({"text": "a"}));
    assert_eq!(text, format!("{missing}\nRetry with method=\"unicode\"."));
    assert!(kwin.controls().is_empty());
    assert_keys_of_every_layout(&kwin, &mut server);
}
