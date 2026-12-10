#!/usr/bin/env bash
# Package the headless one-folder PyInstaller bundle into a portable tarball.
#
# Usage: build_headless_tarball.sh <onedir-bundle> <version> [output-dir] [arch]
set -euo pipefail

BUNDLE=${1:?usage: build_headless_tarball.sh <onedir-bundle> <version> [output-dir] [arch]}
VERSION=${2:?missing version (for example 0.0.1)}
OUT=${3:-dist-tarball}
ARCH=${4:-x64}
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

cp -a "$BUNDLE" "$STAGE/$APP"
mkdir -p "$OUT"
ARCHIVE="$OUT/${APP}-${VERSION}-linux-${ARCH}.tar.gz"
tar -C "$STAGE" -czf "$ARCHIVE" "$APP"
tar -tzf "$ARCHIVE" >/dev/null
