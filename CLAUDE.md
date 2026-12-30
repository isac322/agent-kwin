# Claude Code Working Guidelines

## Project Overview

agent-kwin is an MCP (Model Context Protocol) server and CLI for Linux desktop GUI automation on KDE Plasma 6 Wayland, written in Rust. The PyPI package `agent-kwin` installs it. The package under the former name, `kwin-mcp`, also has the commands `kwin-mcp` (`agent-kwin mcp`) and `kwin-mcp-cli` (`agent-kwin repl`); `pyproject.toml` builds it, and `packaging/agent-kwin/pyproject.toml` is generated from that file.
**Purpose**: Enable AI agents (Claude Code and other MCP clients) to launch, interact with, and observe any Wayland application — either in a fully isolated virtual KWin session for reproducible GUI testing, or by connecting to a live KDE Plasma desktop (real session or container) for collaborative live desktop automation workflows.

## Toolchain

- **Program**: Rust 1.89 or later, in `crates/agent-kwin`: `cargo fmt`, `cargo clippy`, `cargo test`
- **Package**: maturin builds the binary into a platform wheel. Config in `pyproject.toml` under `[tool.maturin]`
- **Tests and scripts**: Python 3.13+, managed with `uv` (Astral); never pip or poetry. Lint and format with `ruff`, type-check with `ty`. Config in `pyproject.toml`

### Common Commands

```bash
# In crates/agent-kwin
cargo test --locked --all-features
cargo clippy --locked --all-targets --all-features -- -D warnings
cargo fmt

# In the repository root
uv sync                       # Build the program and install the test dependencies
uv run agent-kwin --help      # Run the program
uv run ruff check .           # Lint the Python test code
uv run ruff format .          # Format it
uv run ty check tests         # Type-check it
uv run pytest tests/unit      # Check the documents and the scripts
scripts/run_docker_tests.py   # tests/e2e on Debian, in Docker; --distro and paths select others
uv build                      # Build the sdist and the wheel
```

## Code Style

- Rust: `rustfmt` and `clippy` without warnings
- Python: ruff rules E, F, W, I, N, UP, B, A, SIM, TCH, RUF
- Python: line length 100, double quotes, type hints required
- All documents (.md files), code comments, and docstrings must be written in English

## Architecture

Key files in `crates/agent-kwin/src/`:

- `tools.json`: Names, schemas, defaults and descriptions of all 30 tools; the MCP listing, the CLI and the argument validation come from it
- `schema.rs`: Argument validation and the typed calls
- `models.rs`: Shared argument types and result models; one text rendering per result
- `engine.rs`: The automation engine, one method per tool, independent of MCP and the CLI
- `mcp.rs`: MCP server over stdio: flags, consent, resources, exit cleanup
- `cli.rs`, `daemon.rs`: One-shot commands and the background process that keeps their session
- `repl.rs`: Interactive prompt and pipe mode
- `session.rs`, `supervisor.rs`: Virtual sessions (`dbus-daemon` + `kwin_wayland --virtual`) and live session attachment (`session_connect` to real desktop or container)
- `xdisplay.rs`: X display of a virtual session with Xwayland
- `process.rs`: Process groups and temporary paths the program owns
- `screenshot.rs`, `topology.rs`: KWin ScreenShot2, Spectacle and X11 capture, mapped to logical pixels
- `a11y.rs`, `spoken_name.rs`: AT-SPI2 queries, element refs, actions and name matching
- `kwin.rs`: Windows, virtual desktops, activation, and output topology via KWin scripting
- `input.rs`, `eis.rs`, `keymap.rs`, `layout.rs`: KWin EIS input injection, held-input tracking and keyboard layouts
- `clipboard.rs`: Wayland clipboard, Unicode paste helper and virtual keyboard
- `dbus_call.rs`, `dbus_args.rs`: The `dbus_call` tool and its argument parser
- `service_file.rs`: D-Bus service-file parser for the direct AT-SPI start

Other directories:

- `crates/agent-kwin/tests/program`: The binary without a desktop: tool listing, arguments, flags, prompt, and input and D-Bus calls against a stand-in for KWin (`kwin.rs`)
- `tests/unit`: The documents, the scripts and the test tools; no test runs the program
- `tests/integration`: The binary against the KWin of one distribution and scripted peers; pull requests run it once
- `tests/e2e`: Only what depends on the distribution; pull requests run it on seven images, so keep it small
- `tests/support`: Oracles, probe applications, fakes and `driver`, the tests' client of the binary. Tests use the binary only from outside
- Check a behavior at the lowest level that can show it; CONTRIBUTING.md has the rules

## Verification & Sync Checks

1. After changing Rust code, run `cargo fmt --check`, `cargo clippy --locked --all-targets --all-features -- -D warnings` and `cargo test --locked --all-features` in `crates/agent-kwin`. After changing Python code, run `uv run ruff check .`, `uv run ruff format --check .`, `uv run ty check tests` and `uv run pytest tests/unit`.
2. **Verify with a fresh build, not a running server**: An MCP server or session daemon that is already running still has the old code. Build with `cargo build --release` and use `target/release/agent-kwin` from the crate directory, after `agent-kwin session stop --all`. Pass `--retention artifacts=true` to `session start` to keep `/tmp/agent-kwin-screenshots-*` after `session stop`, and remove it manually when done.
3. **Plugin and documentation sync**: After changing `pyproject.toml`, `crates/agent-kwin/src/tools.json`, or `integrations/claude-code/skills/kwin-desktop-automation/SKILL.md` (the source of truth — never edit the OpenCode mirror directly), run `python3 scripts/sync_plugin_version.py` and `python3 scripts/check_docs_seo.py`.

## Release Gate

Before tagging a release, start the `Nightly` workflow on the release commit and wait until it passes. It runs the integration and E2E tests, including the slow ones, on every distribution with the program as published.
