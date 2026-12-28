# The test environment of agent-kwin on Debian, Fedora, openSUSE and Arch Linux, and its wheels.
#
# scripts/run_docker_tests.py builds and runs it. By hand, from the repository root:
#   docker build -f docker/e2e.Dockerfile --build-arg DISTRO=fedora -t kwin-mcp-e2e-fedora .
#   docker run --rm --init kwin-mcp-e2e-fedora
#
# The slow stages, `dependencies` and `environment`, do not depend on the sources of the program or
# the tests. CI takes them from a registry cache (.github/workflows/nightly.yml fills it), so that
# a pull request only has to compile the program.

ARG DISTRO=debian
# The profile of the program: `release`, as published, or `dev`, which compiles much faster.
ARG PROFILE=release

FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

# ── The program ─────────────────────────────────────────────────────────────────────────────────
# Debian trixie has the oldest glibc of the distributions, so that one build runs on all of them.
# Keep the Rust image in sync with .github/workflows/ci.yml.
FROM rust:1.100.1-slim-trixie@sha256:ad7ede69a91f2774ba938f9beeb7971568f056854f269b7be7b27cfb4d72062e AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
RUN uv tool install --managed-python maturin@1.17.1
# Optimized dependencies cost a `dev` build nothing, because they are compiled only once.
RUN printf '%s\n' '[profile.dev]' 'debug = false' '[profile.dev.package."*"]' 'opt-level = 3' \
    > "$CARGO_HOME/config.toml"
WORKDIR /build/crates/agent-kwin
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

FROM dependencies AS program
COPY crates/agent-kwin/ ./
RUN cargo build --profile "$PROFILE" --locked --all-features \
    && install -D -t /program target/*/agent-kwin target/*/kwin-mcp target/*/kwin-mcp-cli

FROM dependencies AS wheel-builder
WORKDIR /build
COPY pyproject.toml README.md LICENSE THIRD-PARTY-LICENSES.txt ./
COPY crates/agent-kwin/ ./crates/agent-kwin/
COPY packaging/ ./packaging/
RUN for package in . packaging/agent-kwin; do \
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
        fonts-noto-cjk \
        fonts-noto-color-emoji \
        fonts-noto-core \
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
        libei1 \
        libgirepository-2.0-0 \
        libgl1-mesa-dri \
        libglx-mesa0 \
        libkscreen-bin \
        mesa-utils \
        pipewire \
        pipewire-alsa \
        pipewire-bin \
        pipewire-pulse \
        pulseaudio-utils \
        python3 \
        python3-dbus \
        python3-gi \
        python3-numpy \
        python3-pil \
        python3-venv \
        qt6-wayland \
        scrot \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        wtype \
        x11-utils \
        xauth \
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
        google-noto-color-emoji-fonts \
        google-noto-sans-cjk-vf-fonts \
        google-noto-sans-fonts \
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
        libei \
        libkscreen \
        mesa-demos \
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
        python3-numpy \
        python3-pillow \
        qt6-qtwayland \
        scrot \
        shadow-utils \
        spectacle \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        wtype \
        xdg-desktop-portal \
        xdotool \
        xdpyinfo \
        xorg-x11-server-Xvfb \
        xorg-x11-server-Xwayland \
        xorg-x11-xauth \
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
        diffutils \
        fuse3 \
        google-noto-coloremoji-fonts \
        google-noto-sans-cjk-fonts \
        gsettings-backend-dconf \
        gstreamer-plugin-pipewire \
        gstreamer-plugins-base \
        gstreamer-utils \
        imlib2-loaders \
        kate \
        kcalc \
        konsole \
        kwin6 \
        kwrite \
        libcap-progs \
        libei1 \
        libkscreen6-plugin \
        Mesa-demo-x \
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
        python313-numpy \
        python313-Pillow \
        qt6-wayland \
        scrot \
        shadow \
        spectacle \
        typelib-1_0-Atspi-2_0 \
        typelib-1_0-Gtk-3_0 \
        typelib-1_0-GtkLayerShell-0_1 \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        wtype \
        xauth \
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
FROM archlinux:base-20260920.0.596911@sha256:f3691b4dde62ba4c4b6f0ae2c1fbf28e8c0c8c4b9a35c7e06dc1f70e21aa29f6 AS packages-archlinux
ARG ARCH_ARCHIVE_DATE=2026/09/26
# `-Syyuu` moves the base packages to exactly that day. pacman's download sandbox restricts
# syscalls with seccomp, which fails under qemu-user emulation.
RUN printf 'Server = https://archive.archlinux.org/repos/%s/$repo/os/$arch\n' \
        "${ARCH_ARCHIVE_DATE}" > /etc/pacman.d/mirrorlist \
    && sed -i \
        -e 's/^#DisableSandboxSyscalls/DisableSandboxSyscalls/' \
        -e 's/^ParallelDownloads.*/ParallelDownloads = 2/' \
        -e '/^\[options\]/a DisableDownloadTimeout' \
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
        libei \
        libkscreen \
        libpulse \
        mesa \
        mesa-utils \
        noto-fonts \
        noto-fonts-cjk \
        noto-fonts-emoji \
        pipewire \
        pipewire-alsa \
        pipewire-audio \
        pipewire-pulse \
        python \
        python-dbus \
        python-gobject \
        python-numpy \
        python-pillow \
        qt6-declarative \
        qt6-wayland \
        scrot \
        spectacle \
        ttf-dejavu \
        wayland-utils \
        wireplumber \
        wl-clipboard \
        wtype \
        xdg-desktop-portal \
        xdotool \
        xorg-server-xvfb \
        xorg-xauth \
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
    && install -d -m 0755 -o tester -g tester /app /artifacts \
    && install -d -m 0700 -o tester -g tester /tmp/xdg-runtime
# PyGObject, dbus-python, Pillow and NumPy are the distribution's.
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
    KWIN_MCP_ARTIFACT_DIR=/artifacts \
    PYTHONUNBUFFERED=1 \
    LIBGL_ALWAYS_SOFTWARE=1
WORKDIR /app
USER tester
CMD ["/opt/kwin-mcp-venv/bin/python", "-m", "pytest", "tests/e2e"]

FROM environment AS runtime
COPY docker/e2e-environment.py docker/kwin-mcp-smoke.py ./docker/
COPY pyproject.toml ./
COPY tests/ ./tests/
# The last step, so that the environment is fetched while the program compiles.
COPY --from=program /program/ /opt/kwin-mcp-venv/bin/
