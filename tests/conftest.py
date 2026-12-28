"""Suite-wide pytest hooks and the session fixtures of the tests that need KWin.

``--part`` and ``--claims`` divide the tests into units: a test class, whose tests may share a
session, or one test outside of a class. ``scripts/run_docker_tests.py`` uses them.

Constants:
    ``SCREEN_WIDTH``, ``SCREEN_HEIGHT``: the size of every session the fixtures start.
    ``APP_WAIT_TIMEOUT_MS``: how long ``wait_for_app`` waits for an app's elements.

Fixtures:
    ``screen_size() -> tuple[int, int]``: ``(SCREEN_WIDTH, SCREEN_HEIGHT)``.
    ``engine() -> AutomationEngine``: a fresh engine; ``session_stop()`` on teardown.
    ``start_session(*, enable_clipboard=False, home="host", retention=NO_RETENTION)
    -> SessionInfo``: ``engine.session_start`` at the fixed test resolution.
    ``launch(command, env=None) -> AppLaunchResult``: ``engine.app_launch``.
    ``wait_for_app(app_name) -> ElementList``: waits (``element_query`` with
    ``Locator(app=app_name)`` and ``Wait(timeout_ms=APP_WAIT_TIMEOUT_MS)``) until the
    app has AT-SPI2 elements; asserts the wait was satisfied and the list is non-empty.
    ``kcalc_session() -> AutomationEngine``: a virtual session whose input backend is
    EIS, with kcalc launched and queryable.
"""

from __future__ import annotations

import hashlib
import itertools
import os
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

import pytest
from _suite_policy import is_known_limit, parse_part, strict_skips_enabled, take_part

from driver.core import AutomationEngine
from driver.models import Locator, Wait

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator
    from typing import Unpack

    from driver.models import AppLaunchResult, ElementList, HomeMode, Retention, SessionInfo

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


SCREEN_WIDTH = 1280
SCREEN_HEIGHT = 800
APP_WAIT_TIMEOUT_MS = 15000


class _SessionStartKwargs(TypedDict, total=False):
    """Optional ``AutomationEngine.session_start`` keywords forwarded by ``start_session``."""

    enable_clipboard: bool
    home: HomeMode
    retention: Retention


@pytest.fixture
def screen_size() -> tuple[int, int]:
    """Resolution of the virtual sessions started by the session fixtures."""
    return SCREEN_WIDTH, SCREEN_HEIGHT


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

    def _start(**kwargs: Unpack[_SessionStartKwargs]) -> SessionInfo:
        return engine.session_start(
            screen_width=SCREEN_WIDTH, screen_height=SCREEN_HEIGHT, **kwargs
        )

    return _start


@pytest.fixture
def launch(engine: AutomationEngine) -> Callable[..., AppLaunchResult]:
    """Launch a program in the running session."""

    def _launch(command: str, env: dict[str, str] | None = None) -> AppLaunchResult:
        return engine.app_launch(command, env=env)

    return _launch


@pytest.fixture
def wait_for_app(engine: AutomationEngine) -> Callable[[str], ElementList]:
    """Block until an app is queryable over AT-SPI2, then return its elements."""

    def _wait(app_name: str) -> ElementList:
        found = engine.element_query(
            locator=Locator(app=app_name), wait=Wait(timeout_ms=APP_WAIT_TIMEOUT_MS)
        )
        assert found.wait is not None, found.render()[:500]
        assert found.wait.satisfied, found.render()[:500]
        assert found.elements, found.render()[:500]
        return found

    return _wait


@pytest.fixture
def kcalc_session(
    engine: AutomationEngine,
    start_session: Callable[..., SessionInfo],
    launch: Callable[..., AppLaunchResult],
    wait_for_app: Callable[[str], ElementList],
) -> AutomationEngine:
    """Virtual session running kcalc, ready for observation."""
    info = start_session()
    assert info.kind == "virtual", info
    # The image ships kwin-common, so KWin must expose its EIS interface.
    assert info.input_backend == "eis", info
    launched = launch("kcalc")
    assert launched.command == "kcalc", launched
    assert launched.pid > 0, launched

    # Observe a fully started app instead of racing its window creation.
    wait_for_app("kcalc")
    return engine
