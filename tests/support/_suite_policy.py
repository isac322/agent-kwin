"""Suite policy shared by ``tests/conftest.py`` and ``tests/unit/test_suite_policy.py``.

Everything here except ``require_or_skip`` is a pure function of its arguments, so the unit
tests can pin the rules without running pytest hooks. ``require_or_skip`` lives here too because
tests import it by module name, which a ``conftest.py`` must not be used for.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, NoReturn

import pytest

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

STRICT_SKIPS_ENV: Final = "KWIN_MCP_E2E_STRICT_SKIPS"
REQUIRE_ENV: Final = "KWIN_MCP_E2E_REQUIRE"

# A container without /dev/fuse and SYS_ADMIN; CI requires the "fuse" capability.
HOST_FUSE_SKIP_PREFIX: Final = "the container cannot mount FUSE filesystems"
# KWin renders a virtual session without a GPU from 6.8 on, and then needs /dev/udmabuf.
CAPTURE_SKIP_PREFIX: Final = "known KWin limit: no screen capture of a virtual session"
# From 6.8 on, KWin has X11 windows as outputs only on an X server with DRI3, which Xvfb lacks.
NESTED_X11_SKIP_PREFIX: Final = "known KWin limit: no X11 windowed outputs without DRI3"
SCREENCAST_SKIP_PREFIX: Final = "known KWin limit: no screencast without OpenGL"

# The only skip reasons allowed when KWIN_MCP_E2E_STRICT_SKIPS=1. A skip reason
# must start with one of these verbatim; any other skip (including
# ``pytest.importorskip``) fails the run as ``unregistered skip: <reason>``.
KNOWN_LIMIT_PREFIXES: Final[tuple[str, ...]] = (
    CAPTURE_SKIP_PREFIX,
    HOST_FUSE_SKIP_PREFIX,
    NESTED_X11_SKIP_PREFIX,
    SCREENCAST_SKIP_PREFIX,
    # Directory-permission cases cannot fail as root.
    "root ignores directory permissions",
    # window_zoo could not create a layer-shell surface (GtkLayerShell missing or
    # unsupported). CI sets KWIN_MCP_E2E_REQUIRE=layer-shell, so it fails there.
    "known KWin limit: layer-shell surface unavailable",
    "KWin never activates layer-shell",
    # QA-INP-030: only when kwin_oracle shows the button still down afterwards.
    "known KWin limit: release from a second EIS device does not clear another device's press",
    # QA-INP-047: KWin keeps emulated input held after the EIS client vanishes.
    "KWin limit: emulated state survives client disconnect",
    # QA-INP-047: KWin 6.7.5 (Fedora 44, Tumbleweed, Arch) crashes (SIGSEGV) when an
    # EIS client holding a button and a key is SIGKILLed; KWin 6.3.6 (Debian) survives.
    "KWin limit: KWin crashes when a killed EIS client held input",
    # A mount in the isolated home needs a container with SYS_ADMIN.
    "container limit: no mount namespace",
)


def parse_part(text: str) -> tuple[int, int]:
    """Parse ``--part`` ``I/N`` into ``(I, N)``; ``1 <= I <= N`` is required.

    Raises ``ValueError`` with a message naming the expected form.
    """
    index_text, sep, count_text = text.partition("/")
    if not (sep and index_text.isdecimal() and count_text.isdecimal()):
        raise ValueError(f"--part expects I/N with positive integers, got {text!r}")
    index, count = int(index_text), int(count_text)
    if not 1 <= index <= count:
        raise ValueError(f"--part expects 1 <= I <= N, got {text!r}")
    return index, count


def take_part[T](units: Sequence[T], index: int, count: int) -> list[T]:
    """Every ``count``-th unit from the ``index``-th (1-based) on.

    The parts are disjoint and cover ``units``. Neighbours, which often take about as long as
    each other, go to different parts.
    """
    return list(units[index - 1 :: count])


def is_known_limit(reason: str) -> bool:
    """Whether a skip reason starts with a registered known-limit prefix."""
    return reason.startswith(KNOWN_LIMIT_PREFIXES)


def strict_skips_enabled(environ: Mapping[str, str]) -> bool:
    """Whether unregistered skips fail the run (``KWIN_MCP_E2E_STRICT_SKIPS=1``)."""
    return environ.get(STRICT_SKIPS_ENV, "") == "1"


def required_capabilities(environ: Mapping[str, str]) -> frozenset[str]:
    """Capabilities whose absence fails instead of skipping (``KWIN_MCP_E2E_REQUIRE``)."""
    raw = environ.get(REQUIRE_ENV, "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def require_or_skip(capability: str, reason: str, environ: Mapping[str, str]) -> NoReturn:
    """Skip a test whose capability is missing, or fail when the run requires it.

    ``reason`` must be a registered known limit; anything else is a bug in the
    calling test and raises ``ValueError``. Pass ``os.environ`` as ``environ``.
    """
    if not is_known_limit(reason):
        raise ValueError(f"require_or_skip reason is not a registered known limit: {reason!r}")
    if capability in required_capabilities(environ):
        pytest.fail(f"required capability {capability!r} is unavailable: {reason}")
    pytest.skip(reason)
