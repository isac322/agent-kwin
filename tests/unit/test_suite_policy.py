"""Suite policy: parts and claims, the strict-skip guard and the test-tree layout."""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from _suite_policy import (
    KNOWN_LIMIT_PREFIXES,
    is_known_limit,
    parse_part,
    require_or_skip,
    required_capabilities,
    strict_skips_enabled,
    take_part,
)
from tool_surface import REMOVED_TOOL_NAMES, TOOL_NAMES

REPO_ROOT = Path(__file__).resolve().parents[2]
TESTS = REPO_ROOT / "tests"
SUPPORT = TESTS / "support"
RUNNER = REPO_ROOT / "scripts" / "run_docker_tests.py"
# Modules that serve as independent oracles must not share code with the product.
ORACLE_MODULES = ("kwin_oracle.py", "atspi_oracle.py", "window_zoo.py")


# -- parts and claims -----------------------------------------------------------


@pytest.mark.parametrize("count", [1, 2, 3, 7, 20])
@pytest.mark.qa("QA-PKG-015")
def test_parts_are_disjoint_and_cover_the_units(count: int) -> None:
    units = [f"unit {number}" for number in range(11)]
    parts = [take_part(units, index, count) for index in range(1, count + 1)]
    assert sorted(unit for part in parts for unit in part) == sorted(units)
    assert max(map(len, parts)) - min(map(len, parts)) <= 1


@pytest.mark.parametrize(
    ("text", "expected"), [("1/1", (1, 1)), ("1/2", (1, 2)), ("2/2", (2, 2)), ("3/3", (3, 3))]
)
def test_parse_part_accepts_valid_values(text: str, expected: tuple[int, int]) -> None:
    assert parse_part(text) == expected


@pytest.mark.parametrize("text", ["", "1", "0/2", "3/2", "1/0", "-1/2", "a/b", "1/2/3", " 1/2"])
def test_parse_part_rejects_invalid_values(text: str) -> None:
    with pytest.raises(ValueError, match="--part"):
        parse_part(text)


def _scratch_suite(tmp_path: Path, files: dict[str, str]) -> Path:
    """A throwaway repository holding the real suite hooks and the given test files."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    (root / "pytest.ini").write_text(
        f"[pytest]\naddopts = -p no:cacheprovider\npythonpath = {SUPPORT}\n", encoding="utf-8"
    )
    shutil.copy(TESTS / "conftest.py", root / "tests" / "conftest.py")
    for name, source in files.items():
        (root / "tests" / name).write_text(source, encoding="utf-8")
    return root


def _pytest(root: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    environ = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "KWIN_MCP_E2E"))}
    return subprocess.Popen(
        [sys.executable, "-m", "pytest", "tests", *args],
        cwd=root,
        env=environ | (env or {}),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _run_pytest(root: Path, *args: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    process = _pytest(root, *args, env=env)
    output, _ = process.communicate(timeout=60)
    return process.returncode, output


# The tests of the class share its fixture. Each test and each fixture leaves a line in $RECORD.
_RECORDING_TESTS = """\
import os
import time
import pytest

def record(what):
    with open(os.environ["RECORD"], "a") as file:
        file.write(f"{os.getpid()} {what}\\n")

@pytest.fixture(scope="class")
def shared():
    record("start")
    yield
    record("stop")

class TestShared:
    @pytest.mark.parametrize("number", range(3))
    def test_in_class(self, shared, number):
        time.sleep(0.05)
        record(f"class {number}")

@pytest.mark.parametrize("number", range(12))
def test_alone(number):
    time.sleep(0.05)
    record(f"alone {number}")
"""
_RECORDED = sorted(
    ["start", "stop", *(f"class {n}" for n in range(3)), *(f"alone {n}" for n in range(12))]
)


@pytest.mark.qa("QA-PKG-015")
def test_processes_that_share_claims_run_every_test_once(tmp_path: Path) -> None:
    root = _scratch_suite(tmp_path, {"test_recording.py": _RECORDING_TESTS})
    record, claims = tmp_path / "record", tmp_path / "claims"
    claims.mkdir()
    processes = [_pytest(root, f"--claims={claims}", env={"RECORD": str(record)}) for _ in range(3)]
    for process in processes:
        output, _ = process.communicate(timeout=60)
        assert process.returncode == 0, output
    lines = [line.split(" ", 1) for line in record.read_text().splitlines()]
    assert sorted(what for _, what in lines) == _RECORDED
    assert len({pid for pid, what in lines if not what.startswith("alone")}) == 1


@pytest.mark.qa("QA-PKG-015")
def test_parts_keep_a_class_together(tmp_path: Path) -> None:
    root = _scratch_suite(tmp_path, {"test_recording.py": _RECORDING_TESTS})
    record = tmp_path / "record"
    for part in ("1/2", "2/2"):
        status, output = _run_pytest(root, f"--part={part}", env={"RECORD": str(record)})
        assert status == 0, output
    assert sorted(line.split(" ", 1)[1] for line in record.read_text().splitlines()) == _RECORDED


@pytest.mark.qa("QA-PKG-015")
def test_a_failure_among_claimed_tests_fails_the_process(tmp_path: Path) -> None:
    root = _scratch_suite(tmp_path, {"test_failing.py": "def test_fails():\n    assert False\n"})
    (claims := tmp_path / "claims").mkdir()
    assert _run_pytest(root, f"--claims={claims}")[0] == 1
    # The other processes find nothing left to do.
    assert _run_pytest(root, f"--claims={claims}")[0] == 0


def test_a_malformed_part_is_a_usage_error(tmp_path: Path) -> None:
    status, output = _run_pytest(_scratch_suite(tmp_path, {}), "--collect-only", "--part=3/2")
    assert status == 4 and "--part expects 1 <= I <= N" in output, output


# ── strict skips ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("prefix", KNOWN_LIMIT_PREFIXES)
def test_is_known_limit_accepts_each_registered_prefix(prefix: str) -> None:
    assert is_known_limit(prefix)
    assert is_known_limit(f"{prefix}: with details")


@pytest.mark.parametrize("prefix", KNOWN_LIMIT_PREFIXES)
def test_is_known_limit_rejects_near_misses(prefix: str) -> None:
    assert not is_known_limit(f" {prefix}")
    assert not is_known_limit(prefix.upper() if prefix != prefix.upper() else prefix.lower())
    assert not is_known_limit(prefix[:-1] + "#")


@pytest.mark.parametrize(
    "reason",
    [
        "",
        "could not import 'gi': No module named 'gi'",
        "flaky on CI",
        "Skipped: unknown",
        "headless screenshot-error behavior contradicts the explicitly enabled success path",
        (
            "headless screenshot-error behavior contradicts the explicitly enabled success path"
            ": details"
        ),
    ],
)
def test_is_known_limit_rejects_unregistered_reasons(reason: str) -> None:
    assert not is_known_limit(reason)


def test_known_limit_prefixes_are_unique_and_not_nested() -> None:
    assert len(set(KNOWN_LIMIT_PREFIXES)) == len(KNOWN_LIMIT_PREFIXES)
    for a in KNOWN_LIMIT_PREFIXES:
        for b in KNOWN_LIMIT_PREFIXES:
            assert a == b or not b.startswith(a), (a, b)


def test_strict_skips_and_required_capabilities_parse_the_environment() -> None:
    assert strict_skips_enabled({"KWIN_MCP_E2E_STRICT_SKIPS": "1"})
    assert not strict_skips_enabled({"KWIN_MCP_E2E_STRICT_SKIPS": "0"})
    assert not strict_skips_enabled({})
    assert required_capabilities({"KWIN_MCP_E2E_REQUIRE": " layer-shell, ,xwayland "}) == {
        "layer-shell",
        "xwayland",
    }
    assert required_capabilities({}) == frozenset()


def test_require_or_skip_skips_fails_or_rejects() -> None:
    reason = "known KWin limit: layer-shell surface unavailable: typelib missing"
    with pytest.raises(pytest.skip.Exception, match="layer-shell surface unavailable"):
        require_or_skip("layer-shell", reason, {})
    with pytest.raises(pytest.fail.Exception, match="required capability 'layer-shell'"):
        require_or_skip("layer-shell", reason, {"KWIN_MCP_E2E_REQUIRE": "layer-shell"})
    with pytest.raises(ValueError, match="not a registered known limit"):
        require_or_skip("layer-shell", "typelib missing", {})


_SKIPPING_TESTS = """\
import pytest

def test_registered():
    pytest.skip("root ignores directory permissions")

def test_unregistered():
    pytest.skip("flaky on this distro")

@pytest.mark.skipif(True, reason="known KWin limit: no screencast without OpenGL")
def test_registered_mark():
    pass

def test_passes():
    pass
"""

_IMPORTORSKIP_TESTS = """\
import pytest

pytest.importorskip("kwin_mcp_module_that_does_not_exist")

def test_never_collected():
    pass
"""


def test_strict_skips_fail_unregistered_reasons_only(tmp_path: Path) -> None:
    files = {"test_skips.py": _SKIPPING_TESTS, "test_importorskip.py": _IMPORTORSKIP_TESTS}
    root = _scratch_suite(tmp_path, files)
    status, output = _run_pytest(
        root, "-rA", "--continue-on-collection-errors", env={"KWIN_MCP_E2E_STRICT_SKIPS": "1"}
    )
    assert status == 1, output
    assert "unregistered skip: flaky on this distro" in output, output
    assert "unregistered skip: could not import" in output, output
    assert re.search(r"\b2 skipped\b", output), output
    assert re.search(r"\b1 passed\b", output), output

    status, output = _run_pytest(root, "-rA")
    assert status == 0, output
    assert "unregistered skip" not in output, output


# -- tree layout ----------------------------------------------------------------


def test_module_basenames_are_unique_across_tests() -> None:
    seen: dict[str, Path] = {}
    for path in sorted(TESTS.rglob("*.py")):
        if path.name in {"conftest.py", "__init__.py"} or "__pycache__" in path.parts:
            continue
        assert path.stem not in seen, f"{path} and {seen[path.stem]} share a module basename"
        seen[path.stem] = path


@pytest.mark.parametrize("module", ORACLE_MODULES)
def test_oracle_modules_share_no_code_with_the_product(module: str) -> None:
    tree = ast.parse((SUPPORT / module).read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.append(node.module)
    # ``driver`` is the suite's client of the program under test.
    assert not [name for name in imported if name.split(".")[0] == "driver"], imported


def test_tool_surface_name_sets() -> None:
    assert len(TOOL_NAMES) == 29
    assert len(set(TOOL_NAMES)) == 29
    assert len(REMOVED_TOOL_NAMES) == 28
    assert len(set(REMOVED_TOOL_NAMES)) == 28
    assert not set(TOOL_NAMES) & set(REMOVED_TOOL_NAMES)


# -- runner ---------------------------------------------------------------------

# Records its arguments. The containers whose number is in $FAILING exit with status 1; "devices"
# stands for the one that looks for the devices of the Docker host.
_DOCKER_STUB = """\
#!/bin/sh
printf '%s\\n' "$*" >> "$DOCKER_LOG"
case "$*" in
    info*) echo 2 ;;
    *:/host-dev:ro*) [ "$FAILING" != devices ] && echo "udmabuf 108" ;;
    *--name=*-"$FAILING"\\ *) echo "one test failed"; exit 1 ;;
    *) echo "all passed" ;;
esac
"""


def _run_docker_tests(
    tmp_path: Path, *args: str, failing: str = "none"
) -> tuple[int, str, list[str]]:
    """Run the runner with a stub docker; return its status, output and docker commands."""
    stub, log = tmp_path / "bin" / "docker", tmp_path / "docker.log"
    stub.parent.mkdir()
    stub.write_text(_DOCKER_STUB, encoding="utf-8")
    stub.chmod(0o755)
    environ = os.environ | {
        "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
        "DOCKER_LOG": str(log),
        "FAILING": failing,
    }
    result = subprocess.run(
        [sys.executable, RUNNER, f"--artifacts={tmp_path / 'artifacts'}", *args],
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result.returncode, result.stdout + result.stderr, log.read_text().splitlines()


def test_the_runner_runs_nothing_if_it_cannot_look_for_devices(tmp_path: Path) -> None:
    """Without them, tests that need one would be skipped."""
    status, output, commands = _run_docker_tests(tmp_path, failing="devices")
    assert status != 0, output
    assert not [command for command in commands if "--claims=/claims" in command]


@pytest.mark.qa("QA-PKG-014")
def test_the_runner_builds_the_distribution_and_shares_the_tests(tmp_path: Path) -> None:
    status, output, commands = _run_docker_tests(tmp_path, "--distro=fedora", "-k", "window")
    assert status == 0, output
    (build,) = [command for command in commands if command.startswith("build ")]
    assert "--build-arg=DISTRO=fedora" in build
    runs = [command for command in commands if "--claims=/claims" in command]
    assert len(runs) == 4, commands  # Twice the CPUs of Docker.
    for run in runs:
        assert run.endswith("tests/e2e -k window"), run
        assert "--device=/dev/udmabuf --group-add=108" in run, run
        assert "KWIN_MCP_E2E_REQUIRE=layer-shell,udmabuf " in run, run
        assert "SYS_ADMIN" not in run, run
    assert commands[-1].startswith("rm --force ")


@pytest.mark.qa("QA-PKG-014")
def test_the_runner_reports_a_failed_container(tmp_path: Path) -> None:
    path = "tests/unit/test_suite_policy.py"
    status, output, commands = _run_docker_tests(
        tmp_path, "--no-build", "--workers=3", path, failing="2"
    )
    assert status == 1 and "one test failed" in output and "2 of 3 containers passed" in output
    assert not any(command.startswith("build ") for command in commands)
    assert "tests/e2e" not in "\n".join(commands)
