//! Keymaps, and what an application reads from the keys pressed with one. Independent of the
//! program's own use of libxkbcommon.

use std::ffi::{CStr, CString, c_char};

use xkbcommon_dl::{
    keysyms, xkb_context_flags, xkb_key_direction, xkb_keymap, xkb_keymap_compile_flags,
    xkb_keymap_format, xkb_rule_names, xkb_state_component, xkbcommon_handle,
};

const FORMAT: xkb_keymap_format = xkb_keymap_format::XKB_KEYMAP_FORMAT_TEXT_V1;
const NO_FLAGS: xkb_keymap_compile_flags = xkb_keymap_compile_flags::XKB_KEYMAP_COMPILE_NO_FLAGS;
/// XKB keycodes are evdev keycodes plus 8.
const OFFSET: u32 = 8;
const MODIFIERS: [u32; 7] = [
    keysyms::Shift_L,
    keysyms::Shift_R,
    keysyms::Control_L,
    keysyms::Control_R,
    keysyms::Alt_L,
    keysyms::Super_L,
    keysyms::ISO_Level3_Shift,
];

/// The keymap of a list of XKB layouts, as KWin serializes it.
pub fn keymap(layouts: &str, variants: &str, options: &str) -> Vec<u8> {
    let xkb = xkbcommon_handle();
    let [rules, model, layout, variant, options] =
        ["evdev", "pc105", layouts, variants, options].map(|name| CString::new(name).unwrap());
    let names = xkb_rule_names {
        rules: rules.as_ptr(),
        model: model.as_ptr(),
        layout: layout.as_ptr(),
        variant: variant.as_ptr(),
        options: options.as_ptr(),
    };
    // SAFETY: the names outlive the call, each object is freed once, and the text is copied.
    unsafe {
        let context = (xkb.xkb_context_new)(xkb_context_flags::XKB_CONTEXT_NO_FLAGS);
        let keymap = (xkb.xkb_keymap_new_from_names)(context, &raw const names, NO_FLAGS);
        assert!(!keymap.is_null(), "no keymap for {layouts}");
        let text = (xkb.xkb_keymap_get_as_string)(keymap, FORMAT);
        let copy = CStr::from_ptr(text).to_bytes().to_vec();
        libc::free(text.cast_mut().cast());
        (xkb.xkb_keymap_unref)(keymap);
        (xkb.xkb_context_unref)(context);
        copy
    }
}

/// What an application gets from `keys`: `a`, `Control+a`, or the name of a dead key.
pub fn typed(keymap: &[u8], keys: &[(u32, bool)]) -> Vec<String> {
    let xkb = xkbcommon_handle();
    let text = CString::new(keymap).unwrap();
    let mut typed = Vec::new();
    // SAFETY: the text ends with NUL, each object is freed once, and libxkbcommon ends what it
    // writes into the buffer with NUL.
    unsafe {
        let context = (xkb.xkb_context_new)(xkb_context_flags::XKB_CONTEXT_NO_FLAGS);
        let keymap: *mut xkb_keymap =
            (xkb.xkb_keymap_new_from_string)(context, text.as_ptr(), FORMAT, NO_FLAGS);
        assert!(!keymap.is_null(), "the keymap does not compile");
        let state = (xkb.xkb_state_new)(keymap);
        for &(code, pressed) in keys {
            let keysym = (xkb.xkb_state_key_get_one_sym)(state, code + OFFSET);
            if pressed && !MODIFIERS.contains(&keysym) {
                let mut buffer = [0 as c_char; 64];
                if (xkb.xkb_keysym_to_utf8)(keysym, buffer.as_mut_ptr(), buffer.len()) <= 0 {
                    (xkb.xkb_keysym_get_name)(keysym, buffer.as_mut_ptr(), buffer.len());
                }
                let name = CStr::from_ptr(buffer.as_ptr()).to_str().unwrap();
                let effective = xkb_state_component::XKB_STATE_MODS_EFFECTIVE;
                let control = c"Control".as_ptr();
                let control = (xkb.xkb_state_mod_name_is_active)(state, control, effective) == 1;
                typed.push(if control { format!("Control+{name}") } else { name.to_owned() });
            }
            let direction = match pressed {
                true => xkb_key_direction::XKB_KEY_DOWN,
                false => xkb_key_direction::XKB_KEY_UP,
            };
            (xkb.xkb_state_update_key)(state, code + OFFSET, direction);
        }
        (xkb.xkb_state_unref)(state);
        (xkb.xkb_keymap_unref)(keymap);
        (xkb.xkb_context_unref)(context);
    }
    typed
}
