#!/usr/bin/env python3
"""Build the test image of a distribution and run tests in containers of it.

    scripts/run_docker_tests.py                                   # tests/e2e on Debian
    scripts/run_docker_tests.py --distro fedora                   # tests/e2e on Fedora
    scripts/run_docker_tests.py tests/integration                 # the integration tests
    scripts/run_docker_tests.py tests/integration/test_x.py -k y  # any arguments of pytest

Several containers share the tests: each one takes the next test that none has taken yet. A
container of its own keeps the processes, sockets and temporary files that a test looks for apart
from those of the tests that run at the same time.

It needs Docker and Python only.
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
DISTROS = ("debian", "fedora", "opensuse", "archlinux")
PYTHON = "/opt/kwin-mcp-venv/bin/python"


def docker(*args: str, check: bool = True) -> str:
    return subprocess.run(["docker", *args], stdout=subprocess.PIPE, text=True, check=check).stdout


def build(args: argparse.Namespace, image: str) -> None:
    command = ["docker", "build", "--file=docker/e2e.Dockerfile", f"--tag={image}"]
    command += [f"--build-arg=DISTRO={args.distro}", f"--build-arg=PROFILE={args.profile}"]
    command += [f"--cache-from={source}" for source in args.cache_from]
    command += [f"--build-context={source}" for source in args.build_context]
    subprocess.run([*command, "."], cwd=REPO, check=True)


def device_args(image: str) -> tuple[list[str], list[str]]:
    """The ``docker run`` arguments for the devices of the Docker host, and what they allow.

    The host can be another machine, so a container looks for them.
    """
    look = """
        cd /host-dev
        for name in udmabuf fuse; do ! test -c $name || stat --format='%n %g' $name; done
    """
    listing = docker("run", "--rm", "--volume=/dev:/host-dev:ro", image, "sh", "-ec", look)
    groups = dict(line.split() for line in listing.splitlines())
    run_args, capabilities = [], ["layer-shell"]
    if group := groups.get("udmabuf"):
        # What KWin prefers from version 6.8 on to render without a GPU.
        run_args += ["--device=/dev/udmabuf", f"--group-add={group}"]
        capabilities.append("udmabuf")
    if "fuse" in groups:
        # What the setuid fusermount3 needs to mount: Docker's AppArmor profile denies mount(2).
        # The tests themselves run unprivileged.
        run_args += ["--device=/dev/fuse", "--cap-add=SYS_ADMIN"]
        run_args += ["--security-opt=apparmor=unconfined"]
        capabilities += ["fuse", "mount-namespace"]
    return run_args, capabilities


def parse_args() -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").partition("\n\n")[0],
        epilog="Other arguments go to pytest. Without a path among them, tests/e2e runs.",
        allow_abbrev=False,
    )
    add = parser.add_argument
    add("--distro", choices=DISTROS, default="debian")
    add("--profile", choices=("release", "dev"), default="release", help="dev compiles faster")
    add("--workers", type=int, metavar="N", help="containers (default: twice the CPUs of Docker)")
    add("--artifacts", type=Path, metavar="DIR", help="default: artifacts/<time>-<distro>")
    add("--cache-from", action="append", default=[], metavar="SOURCE", help="as in docker build")
    add("--build-context", action="append", default=[], metavar="NAME=SOURCE", help="likewise")
    add("--no-build", action="store_true", help="use the image built last")
    add("--live", action="store_true", help="use the working tree's tests, not the image's")
    add("--timeout", type=float, default=1800, metavar="SECONDS", help="for all tests together")
    args, pytest_args = parser.parse_known_args()
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be at least 1")
    paths = [arg.partition("::")[0] for arg in pytest_args if not arg.startswith("-")]
    if not any((REPO / path).exists() for path in paths):
        pytest_args.insert(0, "tests/e2e")
    return args, pytest_args


def run(command: list[str], artifacts: Path, names: list[str], timeout: float) -> list[str]:
    """Run ``command`` in the containers ``names`` at once; return those that failed."""
    started = time.monotonic()
    running, failed = {}, []
    for number, name in enumerate(names, 1):
        directory = artifacts / str(number)
        directory.mkdir(exist_ok=True)
        # The image's user, UID 1000, may not be the user of the host.
        directory.chmod(0o777)
        options = [f"--name={name}", f"--volume={directory}:/artifacts"]
        with (directory / "pytest.log").open("wb") as log:
            process = subprocess.Popen(
                ["docker", "run", *options, *command], stdout=log, stderr=subprocess.STDOUT
            )
        running[name] = process, directory / "pytest.log"
    while running and time.monotonic() < started + timeout:
        time.sleep(0.1)
        for name, (process, log_path) in list(running.items()):
            if process.poll() is None:
                continue
            del running[name]
            lines = log_path.read_text(errors="replace").splitlines()
            if process.returncode == 0:
                print(f"{name}: {lines[-1].strip('= ')}", flush=True)
            else:
                failed.append(name)
                print(f"{name}: exit status {process.returncode}", *lines, sep="\n", flush=True)
    for name, (_, log_path) in running.items():
        failed.append(name)
        print(f"{name}: still running after {timeout:.0f} s", flush=True)
        print(docker("top", name, "-eo", "pid,ppid,stat,etime,args", check=False))
        print(log_path.read_text(errors="replace"), flush=True)
    return failed


def main() -> int:
    args, pytest_args = parse_args()
    image = f"kwin-mcp-e2e-{args.distro}"
    if not args.no_build:
        build(args, image)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    artifacts = (args.artifacts or REPO / "artifacts" / f"{stamp}-{args.distro}").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    workers = args.workers or 2 * int(docker("info", "--format={{.NCPU}}"))
    names = [f"agent-kwin-tests-{os.getpid()}-{number}" for number in range(1, workers + 1)]
    devices, capabilities = device_args(image)
    claims = Path(tempfile.mkdtemp(prefix="agent-kwin-claims-"))
    claims.chmod(0o777)
    environ = {
        "AGENT_KWIN_TEST_STRICT_SKIPS": "1",
        "AGENT_KWIN_TEST_REQUIRE": ",".join(capabilities),
    }
    command = ["--init", *devices, *(f"--env={name}={value}" for name, value in environ.items())]
    command.append(f"--volume={claims}:/claims")
    if args.live:
        command.append(f"--volume={REPO / 'tests'}:/app/tests:ro")
    command += [image, PYTHON, "-m", "pytest", "-p", "no:cacheprovider", "--claims=/claims"]
    command += ["--junitxml=/artifacts/junit.xml", *pytest_args]
    started = time.monotonic()
    try:
        failed = run(command, artifacts, names, args.timeout)
        environment = docker("run", "--rm", image, PYTHON, "docker/e2e-environment.py")
        (artifacts / "environment.json").write_text(environment)
    finally:
        docker("rm", "--force", *names, check=False)
        shutil.rmtree(claims, ignore_errors=True)
    print(
        f"{workers - len(failed)} of {workers} containers passed in "
        f"{time.monotonic() - started:.0f} s; artifacts: {artifacts}"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main())
    sys.exit(130)
