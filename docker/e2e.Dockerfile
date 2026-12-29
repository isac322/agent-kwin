# The test environment of agent-kwin on Debian, Fedora, openSUSE and Arch Linux, and its wheels.
#
# scripts/run_docker_tests.py builds and runs it. By hand, from the repository root:
#   docker build -f docker/e2e.Dockerfile --build-arg DISTRO=fedora -t kwin-mcp-e2e-fedora .
#   docker run --rm --init kwin-mcp-e2e-fedora
#
# The slow stages, `compiled` and `environment`, do not depend on the sources of the program or
# the tests. A pull request takes them from the registry, where .github/workflows/nightly.yml puts
# them, and compiles only what it changes.

ARG DISTRO=debian
# The profile of the program: `release`, as published, or `dev`, which compiles much faster.
ARG PROFILE=release

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

# ── The program ─────────────────────────────────────────────────────────────────────────────────
# Debian trixie has the oldest glibc of the distributions, so that one build runs on all of them.
# Keep the Rust image in sync with .github/workflows/ci.yml.
FROM rust:1.100.1-slim-trixie@sha256:ad7ede69a91f2774ba938f9beeb7971568f056854f269b7be7b27cfb4d72062e AS toolchain
# Optimized dependencies cost a `dev` build nothing, because they are compiled only once.
RUN printf '%s\n' '[profile.dev]' 'debug = false' '[profile.dev.package."*"]' 'opt-level = 3' \
    > "$CARGO_HOME/config.toml"
WORKDIR /build/crates/agent-kwin

# What cargo has compiled before: here the dependencies. CI replaces this stage with the output of
# `compiled-program` on `main` (`--build-context compiled=...`), and cargo compiles what differs.
FROM toolchain AS compiled
COPY crates/agent-kwin/Cargo.toml crates/agent-kwin/Cargo.lock ./
ARG PROFILE
# An empty program with the same dependencies. `cargo clean -p` removes only the program again:
# cargo compares times and could take it for a build of the real sources.
RUN mkdir -p src/bin \
    && echo 'fn main() {}' | tee src/main.rs > src/bin/kwin-mcp.rs \
    && touch src/lib.rs \
    && cargo build --profile "$PROFILE" --locked --all-features \
    && cargo clean --profile "$PROFILE" --package agent-kwin \
    && rm -r src

# The files directly in target/<profile> are links, which would become copies.
FROM compiled AS compiled-program-build
COPY crates/agent-kwin/ ./
RUN cargo build --profile "$PROFILE" --locked --all-features \
    && find target -mindepth 2 -maxdepth 2 -type f -links +1 -delete

FROM scratch AS compiled-program
COPY --from=compiled-program-build /usr/local/cargo/registry/ /usr/local/cargo/registry/
COPY --from=compiled-program-build /build/crates/agent-kwin/target/ /build/crates/agent-kwin/target/

FROM toolchain AS program
COPY crates/agent-kwin/ ./
ARG PROFILE
RUN --mount=type=bind,from=compiled,source=/usr/local/cargo/registry,target=/usr/local/cargo/registry,rw \
    --mount=type=bind,from=compiled,source=/build/crates/agent-kwin/target,target=/build/crates/agent-kwin/target,rw \
    cargo build --profile "$PROFILE" --locked --all-features \
    && install -D -t /program target/*/agent-kwin target/*/kwin-mcp target/*/kwin-mcp-cli

FROM toolchain AS wheel-builder
COPY --from=uv /uv /usr/local/bin/uv
RUN uv tool install --managed-python maturin@1.17.1
WORKDIR /build
COPY pyproject.toml README.md LICENSE THIRD-PARTY-LICENSES.txt ./
COPY crates/agent-kwin/ ./crates/agent-kwin/
COPY packaging/ ./packaging/
ARG PROFILE
RUN --mount=type=bind,from=compiled,source=/usr/local/cargo/registry,target=/usr/local/cargo/registry,rw \
    --mount=type=bind,from=compiled,source=/build/crates/agent-kwin/target,target=/build/crates/agent-kwin/target,rw \
    for package in . packaging/agent-kwin; do \
        (cd "$package" && /root/.local/bin/maturin build --profile "$PROFILE" --locked \
            --compatibility pypi --out /build/dist) || exit 1; \
    done

FROM scratch AS wheel
COPY --from=wheel-builder /build/dist/ /

# ── The distributions ───────────────────────────────────────────────────────────────────────────
# docker/e2e-environment.py reports the versions of SYSTEM_PACKAGES. Debian and Arch Linux come from
# an archive of one day. Fedora and openSUSE have none: their packages are those of the day on which
# this stage was built, which CI does every night.

FROM debian:trixie-slim@sha256:a99cfc517144bc59b1978475ec53b46ecabec7e43635402ee5b77cc54cd1b20a AS packages-debian
ARG DEBIAN_SNAPSHOT=20260926T000000Z
RUN printf '%s\n' \
        'Types: deb' \
        "URIs: http://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/" \
        'Suites: trixie trixie-updates' \
        'Components: main' \
        'Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg' \
        '' \
        'Types: deb' \
        "URIs: http://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}/" \
        'Suites: trixie-security' \
        'Components: main' \
        'Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg' \
        > /etc/apt/sources.list.d/debian.sources \
    && printf '%s\n' \
        'Acquire::Check-Valid-Until "false";' \
        'Acquire::Retries "5";' \
        'Acquire::http::Timeout "120";' \
        'Acquire::http::Pipeline-Depth "0";' \
        > /etc/apt/apt.conf.d/99debian-snapshot
ENV PACKAGE_SOURCE="debian-snapshot:${DEBIAN_SNAPSHOT}"
ENV SYSTEM_PACKAGES="\
        alsa-utils \
        at-spi2-core \
        breeze-cursor-theme \
        ca-certificates \
        dbus \
        dconf-gsettings-backend \
        fonts-dejavu-core \
        fuse3 \
        gir1.2-atspi-2.0 \
        gir1.2-gtk-3.0 \
        gir1.2-gtklayershell-0.1 \
        gstreamer1.0-pipewire \
        gstreamer1.0-plugins-base \
        gstreamer1.0-tools \
        kate \
        kcalc \
        kde-spectacle \
        konsole \
        kwin-common \
        kwin-wayland \
        kwrite \
        libcap2-bin \
        libegl-mesa0 \
        libgl1-mesa-dri \
        libglx-mesa0 \
        libkscreen-bin \
        pipewire \
        pipewire-alsa \
        pipewire-bin \
        pipewire-pulse \
        pulseaudio-utils \
        python3 \
        python3-dbus \
        python3-gi \
        python3-pil \
        python3-venv \
        qt6-wayland \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        x11-utils \
        xdg-desktop-portal \
        xdotool \
        xvfb \
        xwayland"
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        $SYSTEM_PACKAGES \
    && rm -rf /var/lib/apt/lists/*

FROM fedora:44@sha256:43b29f65a41eb9c35e1cd5323e3bdf3b655c2357a9f4f1ff2f9c2798e5045d80 AS packages-fedora
ENV PACKAGE_SOURCE="fedora and updates repositories at image build time"
ENV SYSTEM_PACKAGES="\
        alsa-utils \
        at-spi2-core \
        breeze-cursor-theme \
        ca-certificates \
        dbus-daemon \
        dbus-tools \
        dconf \
        dejavu-sans-fonts \
        fuse3 \
        gobject-introspection \
        gstreamer1 \
        gstreamer1-plugins-base \
        gtk-layer-shell \
        gtk3 \
        kate \
        kcalc \
        konsole \
        kwin \
        kwrite \
        libcap \
        libglvnd-gles \
        libkscreen \
        mesa-dri-drivers \
        mesa-libEGL \
        mesa-libGL \
        pipewire \
        pipewire-alsa \
        pipewire-gstreamer \
        pipewire-pulseaudio \
        pipewire-utils \
        procps-ng \
        pulseaudio-utils \
        python3 \
        python3-dbus \
        python3-gobject \
        python3-pillow \
        qt6-qtwayland \
        shadow-utils \
        spectacle \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        xdg-desktop-portal \
        xdotool \
        xdpyinfo \
        xorg-x11-server-Xvfb \
        xorg-x11-server-Xwayland \
        xwininfo"
RUN dnf -y install --setopt=install_weak_deps=False $SYSTEM_PACKAGES \
    && dnf clean all

FROM opensuse/tumbleweed:latest@sha256:8f013f32368a73422e03c4d73fff22abaf8b9131ec9b3cbff1d094540ecb7bcd AS packages-opensuse
ENV PACKAGE_SOURCE="Tumbleweed repositories at image build time"
ENV SYSTEM_PACKAGES="\
        alsa-plugins-pulse \
        alsa-utils \
        at-spi2-core \
        breeze6-cursors \
        ca-certificates \
        dbus-1-daemon \
        dbus-1-tools \
        dconf \
        dejavu-fonts \
        fuse3 \
        gsettings-backend-dconf \
        gstreamer-plugin-pipewire \
        gstreamer-plugins-base \
        gstreamer-utils \
        kate \
        kcalc \
        konsole \
        kwin6 \
        kwrite \
        libcap-progs \
        libkscreen6-plugin \
        Mesa-dri \
        Mesa-libEGL1 \
        Mesa-libGL1 \
        pipewire \
        pipewire-pulseaudio \
        pipewire-tools \
        pulseaudio-utils \
        python313 \
        python313-dbus-python \
        python313-gobject \
        python313-gobject-Gdk \
        python313-Pillow \
        qt6-wayland \
        shadow \
        spectacle \
        typelib-1_0-Atspi-2_0 \
        typelib-1_0-Gtk-3_0 \
        typelib-1_0-GtkLayerShell-0_1 \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        xdg-desktop-portal \
        xdotool \
        xdpyinfo \
        xorg-x11-server-Xvfb \
        xwayland \
        xwininfo"
RUN zypper --non-interactive install --no-recommends $SYSTEM_PACKAGES \
    && zypper clean --all

# The official image has no arm64 build, and no maintained Arch-family arm64 image has current
# packages. On an arm64 host, build it with `--platform linux/amd64`.
FROM archlinux:base-20261227.0.654923@sha256:2ae190ae22928877ca9c8c3b6f4843db3462597fea2c376958402e05715f731c AS packages-archlinux
ARG ARCH_ARCHIVE_DATE=2026/12/27
# `-Syyuu` moves the base packages to exactly that day. pacman's download sandbox restricts
# syscalls with seccomp, which fails under qemu-user emulation. No test uses the files that are not
# extracted; WebEngine, a dependency of a dependency of Spectacle, is the largest package.
RUN printf 'Server = https://archive.archlinux.org/repos/%s/$repo/os/$arch\n' \
        "${ARCH_ARCHIVE_DATE}" > /etc/pacman.d/mirrorlist \
    && sed -i \
        -e 's/^#DisableSandboxSyscalls/DisableSandboxSyscalls/' \
        -e 's/^ParallelDownloads.*/ParallelDownloads = 2/' \
        -e '/^\[options\]/a DisableDownloadTimeout' \
        -e '/^\[options\]/a NoExtract = usr/include/* usr/lib/*.a usr/lib/libQt6WebEngine*' \
        /etc/pacman.conf \
    && pacman -Syyuu --noconfirm \
    && pacman -Scc --noconfirm
ENV PACKAGE_SOURCE="archlinux-archive:${ARCH_ARCHIVE_DATE}"
ENV SYSTEM_PACKAGES="\
        alsa-utils \
        at-spi2-core \
        breeze \
        ca-certificates \
        dbus \
        dconf \
        fuse3 \
        gst-plugin-pipewire \
        gst-plugins-base \
        gstreamer \
        gtk3 \
        gtk-layer-shell \
        kate \
        kcalc \
        konsole \
        kwin \
        libcap \
        libkscreen \
        libpulse \
        mesa \
        pipewire \
        pipewire-alsa \
        pipewire-audio \
        pipewire-pulse \
        python \
        python-dbus \
        python-gobject \
        python-pillow \
        qt6-declarative \
        qt6-wayland \
        spectacle \
        ttf-dejavu \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        xdg-desktop-portal \
        xdotool \
        xorg-server-xvfb \
        xorg-xdpyinfo \
        xorg-xwayland \
        xorg-xwininfo"
RUN pacman -S --noconfirm --needed $SYSTEM_PACKAGES \
    && pacman -Scc --noconfirm \
    && rm -rf /var/cache/pacman/pkg/*

# ── The environment ─────────────────────────────────────────────────────────────────────────────
FROM packages-${DISTRO} AS environment
# kwin_wayland can have the cap_sys_nice file capability. The kernel then refuses to run it for
# the unprivileged test user under Docker's NoNewPrivileges, and the virtual backend needs none.
RUN setcap -r /usr/bin/kwin_wayland 2>/dev/null; test -z "$(getcap /usr/bin/kwin_wayland)" \
    && groupadd --gid 1000 tester \
    && useradd --create-home --uid 1000 --gid 1000 --shell /bin/sh tester \
    && install -d -m 1777 -o root -g root /tmp/.X11-unix \
    && install -d -m 0755 -o tester -g tester /app \
    && install -d -m 0700 -o tester -g tester /tmp/xdg-runtime
# PyGObject, dbus-python and Pillow are the distribution's.
COPY pyproject.toml uv.lock /tmp/lock/
RUN --mount=from=uv,source=/uv,target=/usr/local/bin/uv \
    uv venv --system-site-packages --python /usr/bin/python3 /opt/kwin-mcp-venv \
    && UV_PROJECT_ENVIRONMENT=/opt/kwin-mcp-venv \
        uv sync --project /tmp/lock --frozen --no-cache --only-group test

ARG DISTRO
LABEL org.opencontainers.image.title="agent-kwin E2E (${DISTRO})" \
      org.opencontainers.image.description="Virtual KWin environment for the end-to-end tests of agent-kwin" \
      org.opencontainers.image.source="https://github.com/isac322/agent-kwin"
ENV PATH="/opt/kwin-mcp-venv/bin:${PATH}" \
    HOME=/home/tester \
    XDG_RUNTIME_DIR=/tmp/xdg-runtime \
    PYTHONUNBUFFERED=1 \
    LIBGL_ALWAYS_SOFTWARE=1
WORKDIR /app
USER tester
CMD ["/opt/kwin-mcp-venv/bin/python", "-m", "pytest", "tests/e2e"]

FROM environment AS runtime
COPY docker/e2e-environment.py ./docker/
COPY pyproject.toml ./
COPY tests/ ./tests/
# The last step, so that the environment is fetched while the program compiles.
COPY --from=program /program/ /opt/kwin-mcp-venv/bin/
