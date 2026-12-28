#!/usr/bin/env python3
"""Build the test image of a distribution and run tests in containers of it.

    scripts/run_docker_tests.py                                  # tests/e2e on Debian
    scripts/run_docker_tests.py --distro fedora                  # tests/e2e on Fedora
    scripts/run_docker_tests.py tests/integration                # the integration tests
    scripts/run_docker_tests.py tests/integration/test_x.py -k y # any pytest arguments

Several containers share the tests: each one takes the next test that none has taken yet. A
container of its own keeps the processes, sockets and temporary files that a test looks for apart
from those of the tests that run at the same time.

Run it from anywhere; it needs Docker and Python only.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DOCKERFILE = "docker/e2e.Dockerfile"
DISTROS = ("debian", "fedora", "opensuse", "archlinux")
PYTHON = "/opt/kwin-mcp-venv/bin/python"
# The container's KWin needs this device from version 6.8 on to render without a GPU.
UDMABUF = "/dev/udmabuf"
FUSE = "/dev/fuse"


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False)


def build(args: argparse.Namespace, image: str) -> None:
    command = ["docker", "build", "--file", DOCKERFILE, "--build-arg", f"DISTRO={args.distro}"]
    command += [f"--cache-from={cache}" for cache in args.cache_from]
    subprocess.run([*command, "--tag", image, "."], cwd=REPO, check=True)


def device_args(image: str) -> tuple[list[str], list[str]]:
    """The ``docker run`` arguments for the devices of the Docker host, and what they allow.

    The host can be another machine, so a container looks for them.
    """
    listing = docker(
        "run", "--rm", "--volume=/dev:/host-dev:ro", "--entrypoint=stat", image,
        "--format=%n %g", "/host-dev/udmabuf", "/host-dev/fuse",
    )  # fmt: skip
    groups = dict(line.split() for line in listing.stdout.splitlines())
    run_args, capabilities = [], ["layer-shell"]
    if group := groups.get("/host-dev/udmabuf"):
        run_args += [f"--device={UDMABUF}", f"--group-add={group}"]
        capabilities.append("udmabuf")
    if "/host-dev/fuse" in groups:
        # What the setuid fusermount3 needs to mount: Docker's AppArmor profile denies mount(2).
        # The tests themselves run unprivileged.
        run_args += [
            f"--device={FUSE}",
            "--cap-add=SYS_ADMIN",
            "--security-opt=apparmor=unconfined",
        ]
        capabilities += ["fuse", "mount-namespace"]
    return run_args, capabilities


def parse_args() -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").partition("\n\n")[0],
        epilog="Any other argument goes to pytest. Without a path among them, tests/e2e runs.",
        allow_abbrev=False,
    )
    parser.add_argument("--distro", choices=DISTROS, default="debian")
    parser.add_argument(
        "--workers", type=int, metavar="N", help="containers (default: twice the CPUs of Docker)"
    )
    parser.add_argument("--artifacts", type=Path, metavar="DIR", help="default: artifacts/<time>")
    parser.add_argument(
        "--cache-from", action="append", default=[], metavar="SOURCE", help="as in docker build"
    )
    parser.add_argument("--no-build", action="store_true", help="run the image built last")
    parser.add_argument(
        "--live", action="store_true", help="use the tests of the working tree, not of the image"
    )
    parser.add_argument("--timeout", type=float, default=1800, metavar="SECONDS")
    args, pytest_args = parser.parse_known_args()
    if not any((REPO / arg.partition("::")[0]).exists() for arg in pytest_args if arg[:1] != "-"):
        pytest_args.insert(0, "tests/e2e")
    return args, pytest_args


def main() -> int:
    args, pytest_args = parse_args()
    image = f"kwin-mcp-e2e-{args.distro}"
    if not args.no_build:
        build(args, image)
    workers = args.workers or 2 * int(docker("info", "--format={{.NCPU}}").stdout or 1)
    devices, capabilities = device_args(image)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    artifacts = (args.artifacts or REPO / "artifacts" / f"{stamp}-{args.distro}").resolve()
    # The image runs as UID 1000, which may not be the user of the host.
    artifacts.mkdir(parents=True, exist_ok=True)
    claims = Path(tempfile.mkdtemp(prefix="agent-kwin-claims-"))
    claims.chmod(0o777)
    command = [
        "docker", "run", "--init", *devices,
        f"--env=KWIN_MCP_E2E_STRICT_SKIPS={os.environ.get('KWIN_MCP_E2E_STRICT_SKIPS', '1')}",
        f"--env=KWIN_MCP_E2E_REQUIRE={','.join(capabilities)}",
        f"--volume={claims}:/claims",
    ]  # fmt: skip
    if args.live:
        command.append(f"--volume={REPO / 'tests'}:/app/tests:ro")
    names = [f"agent-kwin-tests-{os.getpid()}-{number}" for number in range(1, workers + 1)]
    started = time.monotonic()
    running: dict[str, subprocess.Popen[bytes]] = {}
    failed: list[str] = []
    try:
        for name in names:
            directory = artifacts / name.rpartition("-")[2]
            directory.mkdir(exist_ok=True)
            directory.chmod(0o777)
            with (directory / "pytest.log").open("wb") as log:
                running[name] = subprocess.Popen(
                    [
                        *command, f"--name={name}", f"--volume={directory}:/artifacts", image,
                        PYTHON, "-m", "pytest", "-p", "no:cacheprovider", "--claims=/claims",
                        "--junitxml=/artifacts/junit.xml", *pytest_args,
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )  # fmt: skip
        while running and time.monotonic() < started + args.timeout:
            time.sleep(0.2)
            for name, process in list(running.items()):
                if process.poll() is None:
                    continue
                del running[name]
                log_path = artifacts / name.rpartition("-")[2] / "pytest.log"
                lines = log_path.read_text(errors="replace").splitlines()
                if process.returncode == 0:
                    print(f"{name}: {lines[-1]}", flush=True)
                else:
                    failed.append(name)
                    print(f"{name}: exit status {process.returncode}", *lines, sep="\n", flush=True)
        for name in running:
            failed.append(name)
            print(f"{name}: still running after {args.timeout:.0f} s", flush=True)
            print(docker("top", name, "-eo", "pid,ppid,stat,etime,args").stdout)
            print((artifacts / name.rpartition("-")[2] / "pytest.log").read_text(errors="replace"))
    finally:
        docker("rm", "--force", *names)
        shutil.rmtree(claims, ignore_errors=True)
    print(f"{workers - len(failed)} of {workers} containers passed in", end=" ")
    print(f"{time.monotonic() - started:.0f} s; artifacts: {artifacts}")
    return 1 if failed else 0


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main())
    sys.exit(130)
