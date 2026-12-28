# Contributing to agent-kwin

Thank you for your interest in contributing to agent-kwin, an MCP server and CLI for Linux desktop GUI automation on KDE Plasma 6 Wayland.

The product is `agent-kwin`, a Rust program in `crates/agent-kwin`. The PyPI packages `agent-kwin` and `kwin-mcp` (the former name, with the commands `kwin-mcp` and `kwin-mcp-cli`) ship its binary. Python is only used for the tests and the repository's scripts.

## Development Setup

### Prerequisites

- [Rust](https://rustup.rs/) 1.89 or later, and a C linker such as the one in `gcc`
- [uv](https://docs.astral.sh/uv/) package manager, for the Python tests and scripts (Python 3.13+)
- KDE Plasma 6 on Wayland, for running the program

### System Dependencies

Install the runtime packages from the README's [Installing System Dependencies](README.md#installing-system-dependencies) section. That section is the single maintained source; this guide does not duplicate its package lists.

`uv sync` also installs the test dependencies, and builds PyGObject and dbus-python from source for them. On Debian 13 (Trixie) that needs:

```bash
sudo apt install build-essential pkg-config python3-dev libcairo2-dev libgirepository-2.0-dev libdbus-1-dev
```

Only the tests need these packages, not the program.

### Clone and Install

```bash
git clone https://github.com/isac322/agent-kwin.git
cd agent-kwin
uv sync
```

`uv sync` compiles the program and puts `agent-kwin`, `kwin-mcp` and `kwin-mcp-cli` into `.venv/bin`, where `uv run` finds them. For work on the Rust code alone, `cargo build` in `crates/agent-kwin` is enough. After changing its dependencies, run `python3 scripts/third_party_licenses.py`; CI checks that `THIRD-PARTY-LICENSES.txt` matches `Cargo.lock`.

### Building the Package

```bash
uv build                       # sdist and wheel in dist/
uvx maturin build --release    # wheel in crates/agent-kwin/target/wheels/
```

### Documentation Consistency Check

The project includes two consistency checkers that run in CI on pull requests:

1. **`scripts/check_docs_seo.py`** — validates SEO keywords, canonical tool counts (29), and plugin manifest keyword alignment across `README.md`, `CLAUDE.md`, `ROADMAP.md`, `CONTRIBUTING.md`, `pyproject.toml`, and `integrations/*`, and verifies that the Claude Code source `SKILL.md` and the OpenCode plugin's bundled `SKILL.md` remain byte-identical.
2. **`scripts/sync_plugin_version.py --check`** — verifies that `pyproject.toml [project].version` matches the version recorded in every plugin manifest, and that the OpenCode plugin's bundled `SKILL.md` mirrors the Claude Code source. Without `--check`, the script *writes* the synced state.

Invoke locally:

```bash
python3 scripts/check_docs_seo.py
python3 scripts/sync_plugin_version.py --check
```

## Code Style

Rust, from `crates/agent-kwin`:

```bash
cargo fmt --check
cargo clippy --locked --all-targets --all-features -- -D warnings
```

Python tests and scripts, from the repository root, with [ruff](https://docs.astral.sh/ruff/) and [ty](https://docs.astral.sh/ty/):

```bash
uv run ruff check .
uv run ruff format --check .
uv run ty check tests
```

Key style rules:

- Line length: 100 characters
- Python: 3.13+ syntax (use `type` aliases, `|` unions, etc.), double quotes, type hints on all function signatures
- All code comments and documentation in English

## Testing Changes

### Choosing the Level

Check a behavior at the lowest level that can show it. Ask in this order:

1. **Is it the program's own logic?** Parsing, validation, rendering, matching, held state, timeouts, a protocol against a scripted peer: write a Rust test next to the code.
2. **Is it a property of the installed package that needs no desktop?** The tool listing, flags, package contents, documentation: `tests/unit`.
3. **Does the program have to run against KWin or another process, with the same result on every distribution?** `tests/integration`. Pull requests run it once, on Debian.
4. **Can the result differ between distributions**, because KWin, Qt, GTK, AT-SPI2, libxkbcommon, Mesa, PipeWire, a portal, a D-Bus service file or Xwayland gives it? `tests/e2e`. Pull requests run it seven times, so it has one case per dependency and feature: no option matrices, no error texts.

Mark a test that has to wait more than 10 seconds for a real timeout with `@pytest.mark.slow`. It then runs only at night, together with all other tests on all distributions. Prefer a Rust test of the decision behind the timeout.

Most of the time of a test goes into starting a session and an application. Put tests that can share them into a class with class-scoped fixtures.

### Unit Tests (No KWin)

```bash
(cd crates/agent-kwin && cargo test --locked)
uv run pytest tests/unit
```

Some Rust tests start a private `dbus-daemon`. `tests/unit` runs the binary named by `AGENT_KWIN_BINARY`, or else `agent-kwin` on `PATH`. After a change to the Rust code, point it at a fresh build:

```bash
(cd crates/agent-kwin && cargo build --release)
AGENT_KWIN_BINARY="$PWD/crates/agent-kwin/target/release/agent-kwin" uv run pytest tests/unit
```

`tests/qa_trace.toml` maps the QA items to the tests that check them. Mark a Python test that covers an item with `@pytest.mark.qa("QA-...")`.

### Manual Checks

Build the binary and call it from the shell. This starts an isolated virtual session that does not touch your desktop:

```bash
cd crates/agent-kwin
cargo build --release
target/release/agent-kwin session start
target/release/agent-kwin app launch kcalc
target/release/agent-kwin element query --locator app=kcalc --wait timeout_ms=15000
target/release/agent-kwin session stop
```

To attach to your running KDE Plasma desktop instead (the `session_connect` tool), when a change needs a real session or an application that is already open:

```bash
target/release/agent-kwin session connect
target/release/agent-kwin window list
target/release/agent-kwin session stop
```

`session connect` uses `$DBUS_SESSION_BUS_ADDRESS` and `$WAYLAND_DISPLAY`; `--dbus-address` and `--wayland-display` override them. `target/release/agent-kwin repl` offers the same tools at a prompt.

> **Note**: A session daemon or MCP server that started before your change still runs the old code. Stop it and start a new one.

### Integration and End-to-End Tests

Before opening a pull request with runtime changes, run both levels from the repository root. They need Docker:

```bash
scripts/run_docker_tests.py tests/integration -m "not slow"
scripts/run_docker_tests.py
```

The second command runs `tests/e2e` on Debian. Add `--distro fedora`, `--distro opensuse` or `--distro archlinux` when a change touches what a distribution provides. Any other argument goes to pytest. While you work on tests, `--no-build --live` runs the ones of the working tree in the image built last.

A failure prints the log of its container. All logs, `junit.xml`, `environment.json` and the screenshots of the visual tests are in the directory that the last line names.

The expected values come from oracles in `tests/support` that do not use the program: `kwin_oracle.py` reads KWin through its own scripts, `atspi_oracle.py` reads AT-SPI2, and the probe applications record the events they receive.

See [docker/README.md](docker/README.md) for the images, the devices they need, and the CI workflows.

## Project Structure

```
crates/agent-kwin/               # The program: MCP server, one-shot commands, REPL
  +-- Cargo.toml, Cargo.lock
  +-- README.md                  # Requirements, configuration, CLI usage
  +-- src/
        +-- main.rs              # Entry point: dispatches to the CLI, the MCP server and the internal helper processes
        +-- bin/kwin-mcp.rs      # The kwin-mcp and kwin-mcp-cli commands of the PyPI package
        +-- tools.json           # The 29 tool definitions: source of the MCP listing, the CLI flags and the help texts
        +-- schema.rs            # Argument validation and the typed calls
        +-- models.rs            # Shared argument types and result models, with their text rendering
        +-- engine.rs            # The automation engine: one method per tool, independent of MCP and the CLI
        +-- mcp.rs               # MCP server over stdio: flags, consent, resources, exit cleanup
        +-- cli.rs               # One-shot commands (agent-kwin <group> <verb>) and argument shorthands
        +-- daemon.rs            # Background process that keeps a session between one-shot commands
        +-- repl.rs              # Interactive prompt and pipe mode
        +-- session.rs           # Virtual and live KWin sessions
        +-- supervisor.rs        # Leader of a virtual session: private D-Bus daemon, AT-SPI bus, sound and KWin
        +-- sound.rs             # Its PipeWire, WirePlumber and pipewire-pulse with a null sink
        +-- mounts.rs            # Unmounts what a session's portal and gvfs left
        +-- service_file.rs      # D-Bus service-file parser and exec helper for the direct AT-SPI start
        +-- process.rs           # Process groups, temp paths and accessibility switches the process owns
        +-- remove.rs            # Removal of temporary trees, never through a mount
        +-- deps.rs              # External programs and the packages that provide them
        +-- a11y.rs              # AT-SPI2 client: queries, waits, refs and actions
        +-- spoken_name.rs       # Unicode normalization and spoken accessible-name matching
        +-- input.rs             # Pointer, keyboard and touch gestures, and the held-input state (over eis.rs, keymap.rs, layout.rs)
        +-- clipboard.rs         # Native Wayland clipboard, paste helper and virtual keyboard
        +-- kwin.rs              # Windows, virtual desktops and outputs via KWin scripting
        +-- screenshot.rs        # ScreenShot2, Spectacle and X11 capture (over topology.rs, x11.rs)
        +-- xdisplay.rs          # X display of a virtual session: number, sockets and key
        +-- dbus_call.rs         # The dbus_call tool (over dbus_args.rs)
        # Smaller modules omitted here: D-Bus client, Wayland globals, progress, text formatting
docker/
  +-- e2e.Dockerfile             # Test images of all distributions, and the wheels
  +-- e2e-environment.py         # Prints what an image contains, for environment.json
  +-- kwin-mcp-smoke.py          # A live-desktop stand-in for scripts/client_smoke.sh
  +-- README.md                  # Image stages, devices and CI workflows
scripts/
  +-- run_docker_tests.py        # Builds a test image and shares the tests among containers
  +-- check_docs_seo.py          # Documentation/SEO consistency checker (tool count, keywords, SKILL mirror)
  +-- check_wheel.py             # Built-wheel gate: file list, version, platform, and description
  +-- check_uvx_listing.py       # Runs a built wheel through uvx and checks its tool listing
  +-- render_tool_surface.py     # Generates before/after MCP tool-surface grid (HTML, Markdown, JSON)
  +-- sync_plugin_version.py     # Syncs project version and SKILL.md into integrations
tests/
  +-- conftest.py                # Session fixtures, strict skips, sharing tests among containers
  +-- qa_trace.toml              # QA items and the tests that check them
  +-- unit/                      # The published schemas of all 29 tools, repository tooling, docs
  +-- integration/               # The program against scripted peers and the KWin of one distribution
  +-- e2e/                       # What depends on the distribution
  +-- support/                   # Oracles, probe applications, fakes, and
        +-- driver/              # the tests' client: the tools as Python methods over MCP stdio
integrations/
  +-- claude-code/
  |     +-- .claude-plugin/plugin.json                   # Claude Code plugin manifest
  |     +-- .mcp.json                                    # MCP server config (uvx kwin-mcp)
  |     +-- skills/kwin-desktop-automation/SKILL.md      # source-of-truth skill
  +-- opencode/
        +-- opencode.json.example                        # OpenCode plugin config example
        +-- plugin/                                      # @isac322/agent-kwin-opencode npm package
              +-- package.json                           # npm manifest
              +-- src/index.ts                           # V2 Plugin.define/setup implementation
              +-- skill/kwin-desktop-automation/SKILL.md # generated skill mirror
.claude-plugin/
  +-- marketplace.json                                   # Claude Code marketplace catalog
```

There is no MCP tool that discovers sessions: each virtual KWin runs on a private D-Bus bus with no central registry, while a live KWin registers `org.kde.KWin` on `$DBUS_SESSION_BUS_ADDRESS`. That is why `session_start` and `session_connect` are separate tools. `agent-kwin session list` only knows the daemons of the one-shot commands, by their sockets.

Read the exit path before changing session teardown. When the server exits, `mcp.rs` runs `session_stop` on the engine thread. If a running tool still holds that thread after 2 seconds, the `Registry` in `process.rs` terminates the owned process groups and removes the temporary directories directly. Either way the registry then retries what could not be removed. `remove.rs` deletes these trees: it must never cross a mount or follow a symlink, because the files behind them are the user's. The registry signals a group only while its leader is still an unreaped child of the process, so a live session's KWin and pre-existing apps are never reached. The REPL and the session daemon use the same path.

## Pull Request Process

1. Fork the repository and create a feature branch
2. Make your changes following the code style guidelines above
3. Run the static checks and unit tests of [Code Style](#code-style) and [Unit Tests](#unit-tests-no-kwin)
4. For runtime changes, run the [integration and end-to-end tests](#integration-and-end-to-end-tests)
5. Update `CHANGELOG.md` if your change is user-facing (new tools, bug fixes, behavior changes)
6. Update `README.md` if you add new tools or change existing tool behavior
7. **If you bumped `pyproject.toml [project].version`**: set the same version in `crates/agent-kwin/Cargo.toml`, and run `python3 scripts/sync_plugin_version.py` to update `.claude-plugin/marketplace.json`, `integrations/claude-code/.claude-plugin/plugin.json`, and `integrations/opencode/plugin/package.json`. Verify with `python3 scripts/sync_plugin_version.py --check` (CI runs the same check).
8. **If you added/renamed/removed an MCP tool** (`crates/agent-kwin/src/tools.json`): also update `integrations/claude-code/skills/kwin-desktop-automation/SKILL.md` (the source of truth) and run `python3 scripts/sync_plugin_version.py` to copy it into the OpenCode plugin.
9. **If you changed `pyproject.toml [project].keywords` or a plugin manifest's `keywords`**: run `python3 scripts/check_docs_seo.py` to verify keyword alignment across manifests.
10. Open a pull request with a clear description of the changes

### Dependency Updates

Dependabot opens one pull request per ecosystem every week. Two of them need a manual step on their branch:

- **Rust crates**: run `python3 scripts/third_party_licenses.py` and commit `THIRD-PARTY-LICENSES.txt`. The `build` check fails until then.
- **Docker images**: copy a new `rust` image to `.github/workflows/ci.yml`.

Dependabot does not update the distribution images or the `maturin` version in `docker/`. A new distribution image changes the KWin version under test, so update it in a pull request of its own.

A pull request that changes the crates, the Python packages or the image runs longer, because CI has to build the affected stages of the test image again.

## Reporting Issues

- **Bug reports**: Use the [bug report template](https://github.com/isac322/agent-kwin/issues/new?template=bug_report.md) and include your agent-kwin version, OS, KDE Plasma version, and steps to reproduce
- **Feature requests**: Use the [feature request template](https://github.com/isac322/agent-kwin/issues/new?template=feature_request.md) with a clear use case description

## License

By contributing to agent-kwin, you agree that your contributions will be licensed under the [MIT License](LICENSE).
