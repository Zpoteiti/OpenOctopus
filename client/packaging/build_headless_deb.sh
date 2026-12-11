#!/usr/bin/env bash
# Assemble a zero-Qt/zero-X11 Debian package for the headless CLI client.
#
# Usage: build_headless_deb.sh <path-to-onedir-bundle> <version> [output-dir] [arch]
set -euo pipefail

BUNDLE=${1:?usage: build_headless_deb.sh <onedir-bundle> <version> [output-dir] [arch]}
VERSION=${2:?missing version (for example 0.0.1)}
OUT=${3:-dist-deb}
ARCH=${4:-amd64}
APP=openoctopus-client-headless

if [ ! -x "$BUNDLE/$APP" ]; then
  echo "bundle is missing the executable $BUNDLE/$APP" >&2
  exit 2
fi
if ! printf '%s' "$VERSION" | grep -Eq '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'; then
  echo "version must be MAJOR.MINOR.PATCH without epoch or revision" >&2
  exit 2
fi

STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT

install -d "$STAGE/opt/OpenOctopus" "$STAGE/usr/bin" "$STAGE/DEBIAN"

cp -a "$BUNDLE" "$STAGE/opt/OpenOctopus/$APP"

cat > "$STAGE/usr/bin/$APP" <<'LAUNCHER'
#!/bin/sh
exec /opt/OpenOctopus/openoctopus-client-headless/openoctopus-client-headless "$@"
LAUNCHER
chmod 755 "$STAGE/usr/bin/$APP"

cat > "$STAGE/DEBIAN/control" <<CONTROL
Package: $APP
Version: $VERSION
Section: utils
Priority: optional
Architecture: $ARCH
Maintainer: OpenOctopus Contributors <openoctopus@example.invalid>
Depends: zlib1g
Description: OpenOctopus headless device CLI client
 Headless CLI client that connects a Linux server to OpenOctopus Server
 without requiring X11, Wayland, Qt, or desktop keyring services.
CONTROL

mkdir -p "$OUT"
dpkg-deb --root-owner-group --build "$STAGE" "$OUT/${APP}_${VERSION}_${ARCH}.deb"
dpkg-deb --info "$OUT/${APP}_${VERSION}_${ARCH}.deb" >/dev/null
