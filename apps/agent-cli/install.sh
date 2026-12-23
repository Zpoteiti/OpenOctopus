#!/usr/bin/env bash
# =============================================================================
# OpenOctopus v2 — headless Linux device agent installer.
#
# ZERO Electron / X11 / Wayland. Installs the shared @ovo/device-agent engine
# as a systemd --user service so the headless box stays online across
# reboots. Usage:
#
#   ./install.sh [--service-name NAME] [--no-start]
# =============================================================================
set -euo pipefail

SERVICE_NAME="ovo-agent"
NO_START=0

# Parse flags (simple, dependency-free).
while [[ $# -gt 0 ]]; do
  case "$1" in
    --service-name)
      SERVICE_NAME="$2"
      shift 2
      ;;
    --no-start)
      NO_START=1
      shift
      ;;
    *)
      echo "unknown option: $1" >&2
      exit 2
      ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
CLI_DIR="$REPO_ROOT/apps/agent-cli"

echo "==> OpenOctopus headless device agent installer"
echo "    repo root: $REPO_ROOT"

# 1) Node >= 24 is the only runtime requirement.
if ! command -v node >/dev/null 2>&1; then
  echo "error: node not found (install Node >= 24)" >&2
  exit 1
fi
NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]')"
if [[ "$NODE_MAJOR" -lt 24 ]]; then
  echo "error: node >= 24 required (found $(node -v))" >&2
  exit 1
fi
echo "==> node $(node -v) OK"

# 2) Install workspace dependencies (single lockfile at the repo root).
if [[ ! -d "$REPO_ROOT/node_modules" ]]; then
  echo "==> npm ci (workspace root)"
  (cd "$REPO_ROOT" && ELECTRON_SKIP_BINARY_DOWNLOAD=1 npm ci --no-audit --no-fund)
fi

# 3) Build the headless CLI bundle (dist/cli.cjs — pure Node, no Electron).
echo "==> building ovo-agent CLI"
(cd "$CLI_DIR" && npm run build)

# 4) Pair / start via the systemd --user service template.
echo "==> installing systemd --user service '$SERVICE_NAME'"
mkdir -p "$HOME/.config/systemd/user" "$HOME/.config/ovo-agent"
node "$CLI_DIR/dist/cli.cjs" install-service \
  --service-name "$SERVICE_NAME" \
  --install

if [[ "$NO_START" -eq 0 ]]; then
  echo "==> service enabled; pair the device with:"
  echo "    ovo-agent pair --server <url> --code <code> --name <name> --token <jwt-or-pat>"
  echo "    ovo-agent status"
fi

echo "==> done"