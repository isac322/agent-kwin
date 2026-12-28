"""The installed kwin-mcp wheel: its files, metadata, version and launchers."""

from __future__ import annotations

import importlib.metadata
import os
import subprocess
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest
from tool_surface import TOOL_NAMES

from driver.server import published_tools

from ._server import Server

REPO_ROOT = Path(__file__).resolve().parents[2]
EXECUTABLES = {"agent-kwin", "kwin-mcp", "kwin-mcp-cli"}


def _project() -> dict[str, Any]:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]


@pytest.fixture(scope="module")
def programs() -> dict[str, Path]:
    """The files of the wheel outside of its metadata, by name."""
    distribution = importlib.metadata.distribution("kwin-mcp")
    assert distribution.files is not None
    return {
        file.name: Path(os.path.normpath(str(distribution.locate_file(file))))
        for file in distribution.files
        if ".dist-info/" not in file.as_posix()
    }


@pytest.mark.qa("QA-PKG-001")
def test_wheel_contents(programs: dict[str, Path]) -> None:
    """The wheel is the three native programs, nothing else."""
    assert set(programs) == EXECUTABLES
    for program in programs.values():
        assert os.access(program, os.X_OK), program
        assert program.read_bytes()[:4] == b"\x7fELF", program
    metadata = importlib.metadata.metadata("kwin-mcp")
    assert metadata["Requires-Python"] == ">=3.12"
    assert metadata.get_all("Requires-Dist") is None
    summary = metadata["Summary"]
    assert len(summary) <= 120
    for term in ("MCP server", "Linux", "GUI automation", "KDE Plasma", "Wayland"):
        assert term in summary, term


@pytest.mark.qa("QA-PKG-005")
def test_classifier_production_stable() -> None:
    classifiers = importlib.metadata.metadata("kwin-mcp").get_all("Classifier") or []
    assert classifiers == _project()["classifiers"]
    assert [c for c in classifiers if c.startswith("Development Status")] == [
        "Development Status :: 5 - Production/Stable"
    ]


@pytest.mark.qa("QA-PKG-002")
def test_the_version_is_the_same_everywhere(programs: dict[str, Path]) -> None:
    version = importlib.metadata.version("kwin-mcp")
    assert version == _project()["version"]
    cargo = tomllib.loads((REPO_ROOT / "crates/agent-kwin/Cargo.toml").read_text(encoding="utf-8"))
    assert version == cargo["package"]["version"]
    command = [programs["agent-kwin"], "--version"]
    printed = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
    assert printed.stdout == f"agent-kwin {version}\n"
    with Server() as server:
        assert server.initialized["serverInfo"]["version"] == version


@pytest.mark.qa("QA-PKG-002")
def test_the_launchers_find_agent_kwin_beside_them(
    programs: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``uv tool`` and ``pipx`` put links to them on the PATH, where agent-kwin is not."""
    monkeypatch.setenv("PATH", "/usr/bin")
    links = {name: tmp_path / name for name in ("kwin-mcp", "kwin-mcp-cli")}
    for name, link in links.items():
        link.symlink_to(programs[name])
    tools = published_tools(command=[str(links["kwin-mcp"])])
    assert [tool["name"] for tool in tools] == list(TOOL_NAMES)
    for arguments, stdin, expected in (
        ([], "session_info\n", "No session running.\n"),
        (["--help"], "", "--default-live-session"),
    ):
        done = subprocess.run(
            [links["kwin-mcp-cli"], *arguments],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        assert expected in done.stdout, done


@pytest.mark.parametrize(
    ("former", "current", "expected"),
    [("1", None, "1"), ("1", "0", "0"), ("1", "", ""), (None, None, None)],
    ids=["former", "current-wins", "empty-current-wins", "neither"],
)
def test_former_environment_names_reach_agent_kwin(
    programs: dict[str, Path], former: str | None, current: str | None, expected: str | None
) -> None:
    names = ("ATSPI_DIRECT_START", "X11_SCREENSHOT")
    environment = dict(os.environ)
    for name in names:
        for variable, value in ((f"KWIN_MCP_{name}", former), (f"AGENT_KWIN_{name}", current)):
            environment.pop(variable, None)
            if value is not None:
                environment[variable] = value
    process = subprocess.Popen(
        [programs["kwin-mcp"]],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # The launcher replaces itself, so the process keeps its pid.
        proc = Path("/proc") / str(process.pid)
        deadline = time.monotonic() + 10
        entries: list[str] = []
        # For a moment during the exec, the new program is there and its environment is not.
        while (proc / "exe").resolve() != programs["agent-kwin"].resolve() or not any(entries):
            assert time.monotonic() < deadline, "kwin-mcp did not start agent-kwin"
            time.sleep(0.01)
            entries = (proc / "environ").read_bytes().decode().split("\0")
    finally:
        process.communicate(timeout=10)
    received = dict(entry.split("=", 1) for entry in entries if entry)
    assert [received.get(f"AGENT_KWIN_{name}") for name in names] == [expected] * 2
