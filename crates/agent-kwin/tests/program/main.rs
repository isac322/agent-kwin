//! The program from outside, as its users run it: MCP over stdio, the prompt, the flags and the
//! texts, and input and D-Bus calls against a stand-in for KWin. No test needs a desktop, and none
//! uses the library of this package.

mod arguments;
mod dbus;
mod input;
mod kwin;
#[cfg(feature = "kwin-mcp-package")]
mod launchers;
mod listing;
mod migration;
mod names;
mod program;
mod prompt;
mod protocol;
mod schemas;
mod usage;
mod virtual_keyboard;
mod xkb;
