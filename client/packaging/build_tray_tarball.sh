#!/usr/bin/env bash
# Package the Linux tray one-folder PyInstaller bundle into a portable tarball.
#
# Usage: build_tray_tarball.sh <path-to-onedir-bundle> <version> [output-dir] [arch]
set -euo pipefail

BUNDLE=${1:?usage: build_tray_tarball.sh <onedir-bundle> <version> [output-dir] [arch]}
VERSION=${2:?missing version (for example 0.0.1)}
OUT=${3:-dist-tarball}
ARCH=${4:-x64}
APP=openoctopus-client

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

cp -a "$BUNDLE" "$STAGE/$APP"
ASSETS_DIR="$(cd "$(dirname "$0")" && pwd)/../src/openoctopus_client/assets"
if [ -f "$ASSETS_DIR/ovo-mark-512.png" ]; then
  install -m 644 "$ASSETS_DIR/ovo-mark-512.png" "$STAGE/$APP/ovo-mark-512.png"
fi

mkdir -p "$OUT"
ARCHIVE="$OUT/${APP}-${VERSION}-linux-${ARCH}.tar.gz"
tar -C "$STAGE" -czf "$ARCHIVE" "$APP"
tar -tzf "$ARCHIVE" >/dev/null
