#!/usr/bin/env bash
# =============================================================================
# OpenOctopus v2 — headless CLI standalone packaging.
#
# Produces dist/ovo-agent-cli-<version>.tar.gz: the bundled CLI (dist/cli.cjs)
# + package.json + a ready-to-run install.sh — deployable on any Linux box
# with Node >= 22, no network, no Electron/X11.
# =============================================================================
set -euo pipefail

CLI_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_ROOT="$(cd "$CLI_DIR/../.." && pwd)"

cd "$CLI_DIR"
npm run build

VERSION="$(node -p "require('./package.json').version")"
STAGE="$(mktemp -d)"
PKG_DIR="$STAGE/ovo-agent-cli-$VERSION"
mkdir -p "$PKG_DIR/bin" "$PKG_DIR/scripts"

cp dist/cli.cjs "$PKG_DIR/bin/ovo-agent"
chmod +x "$PKG_DIR/bin/ovo-agent"
cp package.json "$PKG_DIR/"
cp install.sh "$PKG_DIR/scripts/"

cat > "$PKG_DIR/README.txt" <<EOF
OpenOctopus v2 headless device agent ($VERSION)

Run:
  ./bin/ovo-agent pair --server <url> --code <code> --name <name> --token <jwt-or-pat>
  ./bin/ovo-agent start
  ./bin/ovo-agent status
  ./bin/ovo-agent install-service --install   # systemd --user service

Requirements: Node >= 22 (nothing else — zero Electron/X11/Wayland).
EOF

tar -czf "$CLI_DIR/dist/ovo-agent-cli-$VERSION.tar.gz" -C "$STAGE" "ovo-agent-cli-$VERSION"
rm -rf "$STAGE"
echo "packaged: $CLI_DIR/dist/ovo-agent-cli-$VERSION.tar.gz"