#!/usr/bin/env python3
"""Print as JSON what a test image contains, so that an old result can be explained later."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess

# How each package manager prints lines of `name version`.
QUERIES = {
    "dpkg-query": ["--show", "--showformat=${Package} ${Version}\n"],
    "pacman": ["--query"],
    "rpm": ["--query", "--queryformat=%{NAME} %{VERSION}-%{RELEASE}\n"],
}


def output(command: list[str]) -> str:
    environ = {**os.environ, "LC_ALL": "C.UTF-8"}
    return subprocess.run(command, capture_output=True, text=True, check=True, env=environ).stdout


def package_versions(packages: list[str]) -> dict[str, str]:
    program = next(name for name in QUERIES if shutil.which(name))
    lines = output([program, *QUERIES[program], *packages]).splitlines()
    return dict(line.split(" ", 1) for line in lines)


def main() -> None:
    record = {
        "architecture": platform.machine(),
        "distribution": platform.freedesktop_os_release()["PRETTY_NAME"],
        "package_source": os.environ["PACKAGE_SOURCE"],
        "kwin": output(["kwin_wayland", "--version"]).strip(),
        "packages": package_versions(os.environ["SYSTEM_PACKAGES"].split()),
        "python": platform.python_version(),
    }
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
