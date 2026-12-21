"""Pairing installer scripts served at ``/install.sh`` and ``/install.ps1``.

Step 6 enabler: a single command pairs any machine (desktop host or headless
box) against this server. The scripts auto-detect OS/arch, verify Node, and
invoke ``@openoctopus/agent-cli`` (packaged ``ovo-agent`` when present, else
``npx``), accepting ``--code <PAIRING_CODE>`` (bash) / ``-Code <PAIRING_CODE>``
(PowerShell) and running ``pair --server <origin> --code <code>``.

The server origin baked into each script is resolved per-request:
``X-Forwarded-Proto`` / ``X-Forwarded-Host`` when strictly valid (scheme in
{http, https}, host matching ``[A-Za-z0-9.-]+(:port)?`` — no CR/LF, quotes or
shell metacharacters), else ``settings.public_base_url``, else the request
base URL. Both responses carry ``Cache-Control: no-store``.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from ovo_server.core.config import Settings

router = APIRouter(tags=["install"])

# Strict host shape: alphanumerics, dots, dashes, optional :port. Rejects CR/LF,
# spaces, quotes, backticks, $, ;, | and every other shell metacharacter.
_HOST_RE = re.compile(r"[A-Za-z0-9.\-]+(?::[0-9]{1,5})?\Z")

_INSTALL_SH_TEMPLATE = r"""#!/usr/bin/env bash
# =============================================================================
# OpenOctopus — client installer & pairing script.
#
# Usage:
#   curl -fsSL "__SERVER_ORIGIN__/install.sh" -o install.sh
#   bash install.sh --code <PAIRING_CODE> [--server <origin>]
#
# or in one line:
#   curl -fsSL "__SERVER_ORIGIN__/install.sh" | bash -s -- --code <PAIRING_CODE>
#
# Auto-detects OS/arch, checks Node >= 20, then runs the @openoctopus/agent-cli
# and pairs this machine against the OpenOctopus server.
# =============================================================================
set -euo pipefail

SERVER_URL="__SERVER_ORIGIN__"
PAIRING_CODE=""

usage() {
  echo "usage: install.sh [--server <origin>] [--code <PAIRING_CODE>]" >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --server)   SERVER_URL="${2:?--server requires a value}"; shift 2 ;;
    --server=*) SERVER_URL="${1#--server=}"; shift ;;
    --code)     PAIRING_CODE="${2:?--code requires a value}"; shift 2 ;;
    --code=*)   PAIRING_CODE="${1#--code=}"; shift ;;
    -h|--help)  usage; exit 0 ;;
    *)          echo "unknown option: $1" >&2; usage; exit 2 ;;
  esac
done

# -- OS / arch detection --------------------------------------------------------
OS="$(uname -s 2>/dev/null | tr '[:upper:]' '[:lower:]')"
ARCH="$(uname -m 2>/dev/null)"
case "$ARCH" in
  x86_64|amd64)  ARCH="x64" ;;
  aarch64|arm64) ARCH="arm64" ;;
esac
echo "==> OpenOctopus installer: os=${OS:-unknown} arch=${ARCH:-unknown} server=${SERVER_URL}"

# -- Node >= 20 check -------------------------------------------------------------
if ! command -v node >/dev/null 2>&1; then
  echo "error: Node.js >= 20 is required but 'node' was not found." >&2
  echo "       install it from https://nodejs.org and re-run this script." >&2
  exit 1
fi
NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]' 2>/dev/null || echo 0)"
if [ "$NODE_MAJOR" -lt 20 ]; then
  echo "error: Node.js >= 20 required (found $(node -v))." >&2
  exit 1
fi
echo "==> node $(node -v) OK"

# -- Pairing code --------------------------------------------------------------------
if [ -z "$PAIRING_CODE" ]; then
  echo "error: --code <PAIRING_CODE> is required." >&2
  echo "       generate one in the OpenOctopus web UI (Devices -> Pair device)." >&2
  exit 2
fi

# -- Agent CLI: prefer the packaged binary, fall back to npx ------------------------
if command -v ovo-agent >/dev/null 2>&1; then
  CLI=(ovo-agent)
else
  CLI=(npx --yes @openoctopus/agent-cli)
fi

echo "==> pairing against ${SERVER_URL}"
"${CLI[@]}" pair --server "$SERVER_URL" --code "$PAIRING_CODE"

# -- Linux: GUI-first detection & headless systemd user service -------------------
if [ "$OS" = "linux" ]; then
  if [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
    echo "==> GUI environment detected (DISPLAY/WAYLAND_DISPLAY set) — GUI-first mode."
    echo "==> The agent runs in your desktop session; keep this terminal open,"
    echo "    or start it in the background: ${CLI[*]} start"
  else
    echo "==> Headless Linux detected (no DISPLAY / WAYLAND_DISPLAY)."
    echo "==> GUI-first desktop pairing is unavailable here; run the agent as a"
    echo "    systemd user service instead:"
    echo ""
    echo "    mkdir -p ~/.config/systemd/user"
    echo "    cat > ~/.config/systemd/user/ovo-agent.service <<'UNIT'"
    echo "[Unit]"
    echo "Description=OpenOctopus agent (headless)"
    echo "After=network-online.target"
    echo ""
    echo "[Service]"
    echo "ExecStart=${CLI[*]} start"
    echo "Restart=on-failure"
    echo "RestartSec=5"
    echo ""
    echo "[Install]"
    echo "WantedBy=default.target"
    echo "UNIT"
    echo ""
    echo "    systemctl --user daemon-reload"
    echo "    systemctl --user enable --now ovo-agent.service"
  fi
fi

echo "==> done. Keep the agent online with: ${CLI[*]} start"
"""

_INSTALL_PS1_TEMPLATE = r"""# ======================================================================
# OpenOctopus — client installer & pairing script (PowerShell).
#
# Usage:
#   iwr __SERVER_ORIGIN__/install.ps1 -OutFile install.ps1
#   .\install.ps1 -Code <PAIRING_CODE> [-Server <origin>]
#
# or in one line:
#   & ([scriptblock]::Create((iwr __SERVER_ORIGIN__/install.ps1).Content)) `
#       -Code <PAIRING_CODE>
#
# Auto-detects OS/arch, checks Node >= 20, then runs the @openoctopus/agent-cli
# and pairs this machine against the OpenOctopus server.
# ======================================================================
param(
    [string]$Server = "__SERVER_ORIGIN__",
    [string]$Code = ""
)

$ErrorActionPreference = "Stop"

# -- OS / arch detection ---------------------------------------------------------
$osLabel = "unknown"
if ($null -ne $IsWindows -and $IsWindows) { $osLabel = "windows" }
elseif ($null -ne $IsLinux -and $IsLinux) { $osLabel = "linux" }
elseif ($null -ne $IsMacOS -and $IsMacOS) { $osLabel = "macos" }
$archLabel = $env:PROCESSOR_ARCHITECTURE
if (-not $archLabel) {
    $archLabel = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture
}
Write-Host "==> OpenOctopus installer: os=$osLabel arch=$archLabel server=$Server"

# -- Node >= 20 check --------------------------------------------------------------
if (-not (Get-Command node -ErrorAction SilentlyContinue)) {
    Write-Error ("Node.js >= 20 is required but 'node' was not found. " +
        "Install it from https://nodejs.org and re-run.")
    exit 1
}
$nodeVersion = & node -p 'process.versions.node.split(".")[0]'
if ([int]$nodeVersion -lt 20) {
    Write-Error "Node.js >= 20 required (found $(node -v))."
    exit 1
}
Write-Host "==> node $(node -v) OK"

# -- Pairing code --------------------------------------------------------------------
if (-not $Code) {
    Write-Error ("-Code <PAIRING_CODE> is required. Generate one in the " +
        "OpenOctopus web UI (Devices -> Pair device).")
    exit 2
}

# -- Agent CLI: prefer the packaged binary, fall back to npx ------------------------
if (Get-Command ovo-agent -ErrorAction SilentlyContinue) {
    & ovo-agent pair --server $Server --code $Code
} else {
    & npx --yes "@openoctopus/agent-cli" pair --server $Server --code $Code
}

Write-Host "==> done. Keep the agent online: ovo-agent start"
"""


def _sanitize_host(host: str) -> str | None:
    """Return the forwarded host when shell-safe, else None."""
    cleaned = host.strip()
    if not cleaned or len(cleaned) > 253:
        return None
    if not _HOST_RE.match(cleaned):
        return None
    return cleaned


def _resolve_origin(request: Request) -> str:
    """Resolve the server origin, honouring strictly-validated forwarded headers."""
    app = request.scope.get("app")
    settings: Settings | None = getattr(getattr(app, "state", None), "settings", None)
    if settings is not None:
        fallback = settings.public_base_url.rstrip("/")
    else:
        fallback = str(request.base_url).rstrip("/")

    proto = request.headers.get("x-forwarded-proto", "").strip().lower()
    host = _sanitize_host(request.headers.get("x-forwarded-host", ""))
    if proto in ("http", "https") and host is not None:
        return f"{proto}://{host}"
    return fallback


@router.get("/install.sh", response_class=PlainTextResponse)
async def install_sh(request: Request) -> PlainTextResponse:
    """Bash pairing installer (``bash install.sh --code <PAIRING_CODE>``)."""
    body = _INSTALL_SH_TEMPLATE.replace("__SERVER_ORIGIN__", _resolve_origin(request))
    return PlainTextResponse(
        body,
        media_type="text/x-shellscript; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/install.ps1", response_class=PlainTextResponse)
async def install_ps1(request: Request) -> PlainTextResponse:
    """PowerShell pairing installer (``.\\install.ps1 -Code <PAIRING_CODE>``)."""
    body = _INSTALL_PS1_TEMPLATE.replace("__SERVER_ORIGIN__", _resolve_origin(request))
    return PlainTextResponse(
        body,
        media_type="text/plain; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )
