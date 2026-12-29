//! `keyboard_type(method="unicode")` where the compositor, unlike KWin, has a virtual keyboard.

use std::fs::File;
use std::mem;
use std::os::unix::fs::FileExt;
use std::sync::Arc;
use std::sync::mpsc::{TryRecvError, channel};
use std::thread;
use std::time::Duration;

use serde_json::json;
use wayland_protocols_misc::zwp_virtual_keyboard_v1::server::{
    zwp_virtual_keyboard_manager_v1::{self, ZwpVirtualKeyboardManagerV1},
    zwp_virtual_keyboard_v1::{self, ZwpVirtualKeyboardV1},
};
use wayland_server::protocol::wl_seat::{self, WlSeat};
use wayland_server::{
    Client, DataInit, Dispatch, Display, DisplayHandle, GlobalDispatch, ListeningSocket, New,
};

use crate::kwin::Kwin;
use crate::xkb;

/// What was typed, read with the keymap that was in use at the time.
#[derive(Default)]
struct Compositor {
    keymap: Vec<u8>,
    keys: Vec<(u32, bool)>,
    typed: String,
}

impl Compositor {
    fn read_keys(&mut self) {
        let keys = mem::take(&mut self.keys);
        // Each key goes up before the next goes down, and before the keymap changes.
        let whole = |pair: &[_]| matches!(pair, [(down, true), (up, false)] if down == up);
        assert!(keys.chunks(2).all(whole), "{keys:?}");
        if !keys.is_empty() {
            self.typed.push_str(&xkb::typed(&self.keymap, &keys).concat());
        }
    }
}

macro_rules! global {
    ($interface:ident) => {
        impl GlobalDispatch<$interface, ()> for Compositor {
            fn bind(
                _: &mut Self,
                _: &DisplayHandle,
                _: &Client,
                new: New<$interface>,
                _: &(),
                init: &mut DataInit<'_, Self>,
            ) {
                init.init(new, ());
            }
        }
    };
}
global!(WlSeat);
global!(ZwpVirtualKeyboardManagerV1);

impl Dispatch<WlSeat, ()> for Compositor {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &WlSeat,
        request: wl_seat::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        assert!(matches!(request, wl_seat::Request::Release), "{request:?}");
    }
}

impl Dispatch<ZwpVirtualKeyboardManagerV1, ()> for Compositor {
    fn request(
        _: &mut Self,
        _: &Client,
        _: &ZwpVirtualKeyboardManagerV1,
        request: zwp_virtual_keyboard_manager_v1::Request,
        _: &(),
        _: &DisplayHandle,
        init: &mut DataInit<'_, Self>,
    ) {
        use zwp_virtual_keyboard_manager_v1::Request::CreateVirtualKeyboard;
        let CreateVirtualKeyboard { id, .. } = request else { panic!("{request:?}") };
        init.init(id, ());
    }
}

impl Dispatch<ZwpVirtualKeyboardV1, ()> for Compositor {
    fn request(
        state: &mut Self,
        _: &Client,
        _: &ZwpVirtualKeyboardV1,
        request: zwp_virtual_keyboard_v1::Request,
        _: &(),
        _: &DisplayHandle,
        _: &mut DataInit<'_, Self>,
    ) {
        use zwp_virtual_keyboard_v1::Request;
        match request {
            Request::Keymap { fd, size, .. } => {
                state.read_keys();
                state.keymap = vec![0; size as usize];
                File::from(fd).read_exact_at(&mut state.keymap, 0).unwrap();
                assert_eq!(state.keymap.pop(), Some(0));
            }
            Request::Key { key, state: pressed, .. } => state.keys.push((key, pressed == 1)),
            Request::Destroy => {}
            other => panic!("{other:?}"),
        }
    }
}

/// The text goes there alone: the route presses none of the session's keys, so a held ctrl neither
/// matters nor changes.
#[test]
fn unicode_goes_to_a_virtual_keyboard() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("wayland");
    let socket = ListeningSocket::bind_absolute(path.clone()).unwrap();
    let (stop, stopped) = channel::<()>();
    let compositor = thread::spawn(move || {
        let mut display: Display<Compositor> = Display::new().unwrap();
        display.handle().create_global::<Compositor, WlSeat, ()>(1, ());
        display.handle().create_global::<Compositor, ZwpVirtualKeyboardManagerV1, ()>(1, ());
        let mut state = Compositor::default();
        while stopped.try_recv() == Err(TryRecvError::Empty) {
            while let Some(stream) = socket.accept().unwrap() {
                display.handle().insert_client(stream, Arc::new(())).unwrap();
            }
            display.dispatch_clients(&mut state).unwrap();
            display.flush_clients().unwrap();
            thread::sleep(Duration::from_millis(1));
        }
        state.read_keys();
        state.typed
    });

    // More distinct characters than one keymap holds, so that it is replaced once.
    let hiragana: String = ('\u{3041}'..'\u{307d}').collect();
    let text = format!("한글 é\tA\n{hiragana}é");
    let kwin = Kwin::beside(path.to_str().unwrap());
    let mut server = kwin.connected();
    server.result("keyboard_hold", &json!({"phase": "press", "keys": "ctrl"}));
    kwin.forget();
    let typed = server.result("keyboard_type", &json!({"text": text, "method": "unicode"}));
    assert_eq!((&typed["route"], &typed["chars"]), (&json!("wtype"), &json!(text.chars().count())));
    assert_eq!(typed["held"], json!({"buttons": [], "keys": ["ctrl"]}));
    assert!(kwin.reached().is_empty());
    stop.send(()).unwrap();
    // Return types a carriage return.
    assert_eq!(compositor.join().unwrap().replace('\r', "\n"), text);
}
