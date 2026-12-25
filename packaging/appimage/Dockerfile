FROM ubuntu:24.04 AS apt-key
FROM ubuntu:26.04

COPY --from=apt-key /usr/bin/apt-key /usr/local/bin/apt-key

ARG APPIMAGE_BUILDER_VERSION=1.1.0
ENV DEBIAN_FRONTEND=noninteractive \
    APPIMAGE_EXTRACT_AND_RUN=1 \
    PATH=/opt/appimage-builder/bin:$PATH

RUN apt-get update && apt-get install -y --no-install-recommends \
        appstream \
        binutils \
        ca-certificates \
        desktop-file-utils \
        fakeroot \
        file \
        gettext \
        gnupg \
        gtk-update-icon-cache \
        libglib2.0-bin \
        libglib2.0-dev-bin \
        libxml2-utils \
        meson \
        ninja-build \
        patchelf \
        pkg-config \
        python3 \
        python3-venv \
        squashfs-tools \
        xvfb \
        xauth \
        zsync \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/appimage-builder \
    && /opt/appimage-builder/bin/pip install --no-cache-dir \
        "appimage-builder==${APPIMAGE_BUILDER_VERSION}" \
        "packaging==21.3"

WORKDIR /work
