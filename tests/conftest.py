"""Suite-wide pytest hooks and the session fixtures of the tests that need KWin.

``--part`` and ``--claims`` divide the tests into units: a test class, whose tests may share a
session, or one test outside of a class. ``scripts/run_docker_tests.py`` uses them.

Fixtures: ``engine``, a fresh one whose session ends with the test, and ``start_session``, which
starts its virtual session with 1280x800 pixels.
"""

from __future__ import annotations

import hashlib
import itertools
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _suite_policy import is_known_limit, parse_part, strict_skips_enabled, take_part

from driver.core import AutomationEngine

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from driver.models import SessionInfo

_SKIP_PREFIX = "Skipped: "


# ── hooks ─────────────────────────────────────────────────────────────────


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("distribution over containers and machines")
    group.addoption(
        "--part", default="1/1", metavar="I/N", help="run only the I-th of N parts of the tests"
    )
    group.addoption(
        "--claims",
        type=Path,
        metavar="DIR",
        help="run only tests that no other pytest process with the same DIR has taken; "
        "DIR must be empty at first",
    )


def _part(config: pytest.Config) -> tuple[int, int]:
    try:
        return parse_part(config.getoption("--part"))
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc


def pytest_configure(config: pytest.Config) -> None:
    # A bad value is a usage error even with --collect-only.
    _part(config)


def _units(items: list[pytest.Item]) -> list[list[pytest.Item]]:
    def key(item: pytest.Item) -> str:
        return (item.getparent(pytest.Class) or item).nodeid

    return [list(unit) for _, unit in itertools.groupby(items, key)]


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    kept = list(itertools.chain(*take_part(_units(items), *_part(config))))
    if len(kept) < len(items):
        chosen = set(kept)
        config.hook.pytest_deselected(items=[item for item in items if item not in chosen])
        items[:] = kept


def _claim(directory: Path, unit: list[pytest.Item]) -> bool:
    """Whether this process is the first to ask for ``unit``."""
    name = hashlib.sha256(unit[0].nodeid.encode()).hexdigest()
    try:
        with (directory / name).open("x"):
            return True
    except FileExistsError:
        return False


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> bool | None:
    claims: Path | None = session.config.getoption("--claims")
    if claims is None or session.config.option.collectonly or session.testsfailed:
        return None
    for unit in _units(session.items):
        if not _claim(claims, unit):
            continue
        # The last test of a unit has no next one: the fixtures it shares end with it.
        for item, nextitem in itertools.zip_longest(unit, unit[1:]):
            item.config.hook.pytest_runtest_protocol(item=item, nextitem=nextitem)
            if session.shouldfail:
                raise session.Failed(session.shouldfail)
            if session.shouldstop:
                raise session.Interrupted(session.shouldstop)
    return True


def _skip_reason(longrepr: object) -> str:
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        message = str(longrepr[2])
    else:
        message = str(longrepr)
    return message.removeprefix(_SKIP_PREFIX)


def _fail_unregistered(report: pytest.TestReport | pytest.CollectReport) -> None:
    if not report.skipped or hasattr(report, "wasxfail"):
        return
    if not strict_skips_enabled(os.environ):
        return
    reason = _skip_reason(report.longrepr)
    if is_known_limit(reason):
        return
    report.outcome = "failed"
    report.longrepr = f"unregistered skip: {reason}"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    _fail_unregistered(report)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    # A module-level pytest.skip()/importorskip() skips at collection time.
    report = yield
    _fail_unregistered(report)
    return report


# ── sessions ──────────────────────────────────────────────────────────────


@pytest.fixture(scope="module", autouse=True)
def _no_server_outlives_its_module() -> Iterator[None]:
    """Some tests look for the only server process among the children of pytest."""
    yield
    for automation in list(AutomationEngine.instances):
        automation.close()


@pytest.fixture
def engine() -> Iterator[AutomationEngine]:
    """Provide an AutomationEngine and guarantee session teardown."""
    automation = AutomationEngine()
    try:
        yield automation
    finally:
        automation.session_stop()


@pytest.fixture
def start_session(engine: AutomationEngine) -> Callable[..., SessionInfo]:
    """Start a virtual session at the fixed test resolution."""

    def _start(**options: Any) -> SessionInfo:
        return engine.session_start(screen_width=1280, screen_height=800, **options)

    return _start
