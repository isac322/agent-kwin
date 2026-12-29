# Test images

`e2e.Dockerfile` builds the environment of the tests that need KWin, on Debian, Fedora, openSUSE Tumbleweed or Arch Linux, and the wheels of the project. `scripts/run_docker_tests.py` builds an image and runs tests in it:

```bash
scripts/run_docker_tests.py                                     # tests/e2e on Debian
scripts/run_docker_tests.py --distro fedora                     # debian, fedora, opensuse or archlinux
scripts/run_docker_tests.py tests/integration                   # the integration tests
scripts/run_docker_tests.py tests/integration/test_x.py -k y    # any pytest arguments
scripts/run_docker_tests.py --no-build --live tests/integration # the working tree's tests, without a new image
```

It starts several containers, by default two per CPU, because most tests wait more than they compute. The containers share the tests: each takes the next class, or the next test outside of a class, that no other has taken. So the tests of a class can share a session, and a test can count and kill processes without disturbing the tests that run at the same time.

The logs and `junit.xml` of every container and `environment.json` with the versions of KWin and the packages are in `artifacts/<time>-<distro>/`.

## Stages

| Stage | Content | Changes with |
|---|---|---|
| `toolchain` | The Rust toolchain | `e2e.Dockerfile` |
| `compiled` | What cargo need not compile again: the dependencies of the program | `Cargo.toml`, `Cargo.lock` |
| `program` | The program, in the `release` profile or, with `--profile dev`, compiled much faster | The program |
| `wheel` | The two wheels: `docker build --target wheel --output type=local,dest=dist .` | The program, `packaging/` |
| `packages-<distro>` | The packages of the distribution | `e2e.Dockerfile` |
| `environment` | A `tester` user (UID 1000) and the Python packages of the `test` group in `uv.lock` | `pyproject.toml`, `uv.lock` |
| `runtime` | `environment`, the program and the tests | Everything |

The program is compiled on Debian trixie for all images, as for the published wheels. Base images are pinned by digest. Debian and Arch Linux packages come from an archive of one day (`DEBIAN_SNAPSHOT`, `ARCH_ARCHIVE_DATE`). Fedora and openSUSE have no such archive, so their packages are those of the day of the build.

Arch Linux has no official arm64 image. On an arm64 host, set `DOCKER_DEFAULT_PLATFORM=linux/amd64`; emulation is several times slower.

## Devices

KWin renders with Mesa's llvmpipe; no GPU is needed. The runner passes two devices to the containers if the Docker host has them:

- `/dev/udmabuf`: what KWin 6.8 and later prefer to render with when there is no GPU. Without it, the program gives KWin a substitute ([#240](https://github.com/isac322/agent-kwin/issues/240)), and so do the tests for a KWin of their own. All tests run either way. `tests/e2e/test_distro_renderer.py` hides the device where there is one, so CI checks both cases. Older versions of KWin do not use the device. They cannot capture a virtual session without a GPU, so the visual tests capture a KWin inside Xvfb there.
- `/dev/fuse`, with `SYS_ADMIN` and without an AppArmor profile: for the tests of the portals' FUSE mounts.

A test that needs a missing device is skipped. When the runner finds a device, it requires the tests that need it to run (`AGENT_KWIN_TEST_REQUIRE`), and any skip whose reason is not in `tests/support/_suite_policy.py` fails.

## CI

| Workflow | When | Tests |
|---|---|---|
| `ci.yml` | Pull requests, tags; every night to fill the caches | Rust and integration tests, lint, documents, packages |
| `e2e.yml` | Pull requests | `tests/e2e` on seven combinations of distribution and architecture |
| `nightly.yml` | Every night, by hand, and when `main` changes the image | `tests/integration` and `tests/e2e`, including `slow`, on the same seven, with the `release` profile and the packages of the day |

A pull request starts from what `main` has built (`ghcr.io/isac322/agent-kwin/test-cache`), which `nightly.yml` publishes after its tests pass:

- `environment` of each distribution. An update of Fedora or openSUSE that breaks the program therefore fails the nightly run, not unrelated pull requests. A pull request that changes what this stage is built from builds it itself and takes some minutes longer.
- `compiled-program`, cargo's output for `main`, in place of `compiled`. cargo compiles only what the pull request changes, also when that is a dependency. Releases and the nightly run compile everything.

A pull request is merged only if it is up to date, and it is squashed. `main` then has the files that were tested, so nothing runs again after a merge, except to fill the caches.

`.github/actions/docker` keeps Docker's files in memory: writing an image to the disk of a runner takes longer than downloading it.
