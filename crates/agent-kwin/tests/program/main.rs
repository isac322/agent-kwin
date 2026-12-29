//! The program from outside, as its users run it: MCP over stdio, the prompt, the flags and the
//! texts. No test needs a desktop, and none uses the library of this package.

mod arguments;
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
