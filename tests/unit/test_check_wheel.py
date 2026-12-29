"""The wheel check of the CI workflow finds missing and unexpected files."""

from __future__ import annotations

import pytest
from check_wheel import LICENSE_FILES, PACKAGES, check_contents


@pytest.mark.qa("QA-PKG-001")
@pytest.mark.parametrize("executables", PACKAGES.values(), ids=PACKAGES)
def test_wheel_contents(executables: tuple[str, ...]) -> None:
    licenses = [f"a-1.dist-info/licenses/{name}" for name in LICENSE_FILES]
    programs = [f"a-1.data/scripts/{name}" for name in executables]
    names = ["a-1.dist-info/METADATA", *licenses, *programs]
    assert check_contents(names, executables) == []

    for missing in (*licenses, *programs):
        [problem] = check_contents([name for name in names if name != missing], executables)
        assert missing.rsplit("/", 1)[-1] in problem
    [problem] = check_contents([*names, "kwin_mcp/__init__.py"], executables)
    assert "kwin_mcp/__init__.py" in problem
