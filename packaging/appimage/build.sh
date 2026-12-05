#!/bin/sh
# Build the x86_64 AppImage in dist/, without host development packages.
set -eu

root=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
image=carnet-appimage-builder:ubuntu-26.04
version=$(sed -n "s/^ *version: '\([^']*\)'.*/\1/p" "$root/meson.build" | head -n 1)

if [ "$(uname -m)" != x86_64 ]; then
    echo 'This recipe currently builds x86_64 AppImages only.' >&2
    exit 1
fi
if ! command -v docker >/dev/null 2>&1; then
    echo 'Docker is required to build the AppImage.' >&2
    exit 1
fi
if [ -z "$version" ]; then
    echo 'Could not read the project version from meson.build.' >&2
    exit 1
fi

mkdir -p "$root/dist/appimage"
docker build --tag "$image" "$root/packaging/appimage"
docker run --rm \
    --user "$(id -u):$(id -g)" \
    --env HOME=/tmp \
    --env APP_VERSION="$version" \
    --volume "$root:/work" \
    --workdir /work/dist/appimage \
    "$image" \
    appimage-builder --recipe /work/packaging/appimage/AppImageBuilder.yml --skip-test

artifact="Carnet-$version-x86_64.AppImage"
mv "$root/dist/appimage/$artifact" "$root/dist/$artifact"
chmod 755 "$root/dist/$artifact"
if [ -f "$root/dist/appimage/$artifact.zsync" ]; then
    mv "$root/dist/appimage/$artifact.zsync" "$root/dist/$artifact.zsync"
fi
printf '\nBuilt %s\n' "$root/dist/$artifact"
