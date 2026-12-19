#!/usr/bin/env bash
set -euo pipefail

DEFAULT_SERVER="__OPENOCTOPUS_DEFAULT_SERVER__"
DEFAULT_VERSION="__OPENOCTOPUS_DEFAULT_VERSION__"
DEFAULT_REPO="__OPENOCTOPUS_DEFAULT_REPO__"

SERVER="$DEFAULT_SERVER"
PAIR_CODE="${OPENOCTOPUS_PAIR_CODE:-}"
MODE="auto"
VERSION="auto"
NO_START="false"
REPO="${OPENOCTOPUS_RELEASE_REPO:-$DEFAULT_REPO}"
DOWNLOAD_BASE="${OPENOCTOPUS_DOWNLOAD_BASE_URL:-}"

log() {
  printf '[openoctopus] %s\n' "$*" >&2
}

fail() {
  printf '[openoctopus] error: %s\n' "$*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: install.sh --server <url> --pair-code <code> [options]

Options:
  --server <url>       OpenOctopus Server origin (default from hosted server)
  --pair-code <code>   10-minute one-time pairing code
  --mode <mode>        auto | tray | headless (Linux only, default: auto)
  --version <tag>      Release tag such as v0.1.0, or auto (default: auto)
  --no-start           Install and pair without starting the background service
  -h, --help           Show this help
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --server)
      [ "$#" -ge 2 ] || fail "--server requires a value"
      SERVER="$2"
      shift 2
      ;;
    --pair-code)
      [ "$#" -ge 2 ] || fail "--pair-code requires a value"
      PAIR_CODE="$2"
      shift 2
      ;;
    --mode)
      [ "$#" -ge 2 ] || fail "--mode requires a value"
      MODE="$2"
      shift 2
      ;;
    --version)
      [ "$#" -ge 2 ] || fail "--version requires a value"
      VERSION="$2"
      shift 2
      ;;
    --no-start)
      NO_START="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      fail "unknown argument: $1"
      ;;
  esac
done

case "$MODE" in
  auto|tray|headless) ;;
  *) fail "invalid --mode '$MODE' (expected auto, tray, or headless)" ;;
esac

SERVER="${SERVER%/}"
[ -n "$SERVER" ] || fail "--server is required"
[ -n "$PAIR_CODE" ] || fail "--pair-code is required"

require_cmd() {
  command -v "$1" >/dev/null 2>&1 || fail "required command '$1' is not installed"
}

require_cmd curl

TMP_DIR="$(mktemp -d)"
DMG_MOUNT=""
cleanup() {
  if [ -n "$DMG_MOUNT" ] && command -v hdiutil >/dev/null 2>&1; then
    hdiutil detach "$DMG_MOUNT" -quiet >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

detect_os() {
  case "$(uname -s)" in
    Linux) printf 'linux' ;;
    Darwin) printf 'macos' ;;
    *) fail "unsupported operating system: $(uname -s)" ;;
  esac
}

detect_arch() {
  case "$(uname -m)" in
    x86_64|amd64) printf 'x64' ;;
    arm64|aarch64) printf 'arm64' ;;
    *) fail "unsupported CPU architecture: $(uname -m)" ;;
  esac
}

OS="$(detect_os)"
ARCH="$(detect_arch)"

if [ "$OS" = "linux" ] && [ "$ARCH" != "x64" ]; then
  fail "Linux packages currently support x64 (x86_64); detected $(uname -m)"
fi

fetch_releases_json() {
  curl -fsSL \
    -H "Accept: application/vnd.github+json" \
    -H "User-Agent: openoctopus-installer" \
    "https://api.github.com/repos/$REPO/releases?per_page=20"
}

resolve_release_tag() {
  local asset_pattern="$1"
  if [ "$VERSION" != "auto" ]; then
    case "$VERSION" in
      v*) printf '%s' "$VERSION" ;;
      *) printf 'v%s' "$VERSION" ;;
    esac
    return 0
  fi
  if [ -n "$DOWNLOAD_BASE" ]; then
    printf 'v%s' "$DEFAULT_VERSION"
    return 0
  fi

  local json_file="$TMP_DIR/releases.json"
  fetch_releases_json >"$json_file" || fail "failed to query GitHub releases for $REPO"

  if command -v python3 >/dev/null 2>&1; then
    python3 - "$json_file" "$DEFAULT_VERSION" "$asset_pattern" <<'PY'
import json
import re
import sys

with open(sys.argv[1], "r", encoding="utf-8") as fh:
    releases = json.load(fh)
preferred_tag = f"v{sys.argv[2]}"
pattern = re.compile(sys.argv[3])

def has_asset(rel):
    for asset in rel.get("assets", []):
        name = asset.get("name", "")
        if pattern.fullmatch(name):
            return True
    return False

candidates = [r for r in releases if not r.get("draft")]
for rel in candidates:
    if rel.get("tag_name") == preferred_tag and has_asset(rel):
        print(rel["tag_name"])
        sys.exit(0)
for rel in candidates:
    if has_asset(rel):
        print(rel["tag_name"])
        sys.exit(0)
sys.exit(1)
PY
    return $?
  fi

  # Fallback without python3: find the first matching asset browser_download_url and extract tag.
  local url
  url="$(grep -oE 'https://github\.com/[^"]+/releases/download/[^"/]+/[^"]+' "$json_file" \
    | grep -E "/${asset_pattern}" | head -n 1 || true)"
  [ -n "$url" ] || return 1
  printf '%s' "$url" | sed -E 's#^.*/releases/download/([^/]+)/.*#\1#'
}

sha256_file() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
  else
    fail "neither sha256sum nor shasum is available to verify download integrity"
  fi
}

download_and_verify() {
  local tag="$1"
  local asset="$2"
  local dest="$TMP_DIR/$asset"
  local sums="$TMP_DIR/SHA256SUMS"
  local base
  if [ -n "$DOWNLOAD_BASE" ]; then
    base="${DOWNLOAD_BASE%/}"
  else
    base="https://github.com/$REPO/releases/download/$tag"
  fi

  log "Downloading $asset ($tag)..."
  curl -fsSL -o "$dest" "$base/$asset" || fail "failed to download $base/$asset"

  if curl -fsSL -o "$sums" "$base/SHA256SUMS"; then
    local expected actual
    expected="$(awk -v target="$asset" '{
      file=$2; sub(/^\.\//, "", file);
      if (file == target) { print $1; exit }
    }' "$sums")"
    [ -n "$expected" ] || fail "SHA256SUMS does not contain an entry for $asset"
    actual="$(sha256_file "$dest")"
    [ "$actual" = "$expected" ] || fail "checksum mismatch for $asset (expected $expected, got $actual)"
    log "Checksum verified ($asset)"
  else
    log "Warning: SHA256SUMS not published for $tag; skipping checksum verification"
  fi

  printf '%s' "$dest"
}

stop_process_if_running() {
  local proc_name="$1"
  if command -v pkill >/dev/null 2>&1 && pgrep -x "$proc_name" >/dev/null 2>&1; then
    log "Stopping running $proc_name..."
    pkill -TERM -x "$proc_name" >/dev/null 2>&1 || true
    local i=0
    while [ "$i" -lt 15 ] && pgrep -x "$proc_name" >/dev/null 2>&1; do
      sleep 0.2
      i=$((i + 1))
    done
  fi
}

run_sudo() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; then
    sudo "$@"
  else
    return 1
  fi
}

install_macos() {
  local tag ver asset dmg_path target_dir app_path bin_path
  tag="$(resolve_release_tag "OpenOctopusClient-[0-9]+\\.[0-9]+\\.[0-9]+-${ARCH}\\.dmg$")" \
    || fail "no macOS ($ARCH) DMG release asset found in $REPO"
  ver="${tag#v}"
  asset="OpenOctopusClient-${ver}-${ARCH}.dmg"
  dmg_path="$(download_and_verify "$tag" "$asset")" || exit 1

  stop_process_if_running "openoctopus-client"
  stop_process_if_running "openoctopus-core"

  DMG_MOUNT="$TMP_DIR/mnt"
  mkdir -p "$DMG_MOUNT"
  hdiutil attach "$dmg_path" -readonly -nobrowse -quiet -mountpoint "$DMG_MOUNT"

  if [ -w "/Applications" ]; then
    target_dir="/Applications"
  else
    target_dir="$HOME/Applications"
    mkdir -p "$target_dir"
  fi
  app_path="$target_dir/OpenOctopus Client.app"
  rm -rf "$app_path"
  cp -R "$DMG_MOUNT/OpenOctopus Client.app" "$app_path"
  hdiutil detach "$DMG_MOUNT" -quiet >/dev/null 2>&1 || true
  DMG_MOUNT=""

  xattr -dr com.apple.quarantine "$app_path" >/dev/null 2>&1 || true
  bin_path="$app_path/Contents/MacOS/openoctopus-client"
  [ -x "$bin_path" ] || fail "installed app bundle is missing $bin_path"

  log "Pairing macOS tray client with $SERVER..."
  printf '%s\n' "$PAIR_CODE" | "$bin_path" pair --server-url "$SERVER" --code-stdin --enable-autostart

  if [ "$NO_START" != "true" ]; then
    log "Launching OpenOctopus Client..."
    open -a "$app_path"
  fi
  log "Done! OpenOctopus Client is installed and paired."
}

has_graphical_session() {
  if [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
    return 0
  fi
  if command -v loginctl >/dev/null 2>&1; then
    local sid stype sstate
    while read -r sid _rest; do
      [ -n "$sid" ] || continue
      stype="$(loginctl show-session "$sid" -p Type --value 2>/dev/null || true)"
      sstate="$(loginctl show-session "$sid" -p State --value 2>/dev/null || true)"
      if [ "$sstate" = "active" ] && { [ "$stype" = "x11" ] || [ "$stype" = "wayland" ]; }; then
        return 0
      fi
    done < <(loginctl list-sessions --no-legend 2>/dev/null || true)
  fi
  return 1
}

has_secret_service() {
  if command -v busctl >/dev/null 2>&1; then
    if busctl --user list --no-legend 2>/dev/null | grep -q 'org\.freedesktop\.secrets'; then
      return 0
    fi
  fi
  if command -v dbus-send >/dev/null 2>&1; then
    if dbus-send --session --dest=org.freedesktop.DBus --type=method_call --print-reply \
        /org/freedesktop/DBus org.freedesktop.DBus.ListNames 2>/dev/null \
        | grep -q '"org.freedesktop.secrets"'; then
      return 0
    fi
  fi
  if command -v pgrep >/dev/null 2>&1; then
    if pgrep -u "$(id -u)" -f 'gnome-keyring-daemon|kwalletd|keepassxc' >/dev/null 2>&1; then
      return 0
    fi
  fi
  return 1
}

ensure_rhel_tray_libs() {
  if ! command -v dnf >/dev/null 2>&1 && ! command -v yum >/dev/null 2>&1; then
    return 0
  fi
  local missing=()
  if command -v ldconfig >/dev/null 2>&1; then
    local cache
    cache="$(ldconfig -p 2>/dev/null || true)"
    printf '%s' "$cache" | grep -q 'libEGL\.so\.1' || missing+=(mesa-libEGL)
    printf '%s' "$cache" | grep -q 'libGL\.so\.1' || missing+=(mesa-libGL)
    printf '%s' "$cache" | grep -q 'libxkbcommon-x11\.so\.0' || missing+=(libxkbcommon-x11)
    printf '%s' "$cache" | grep -q 'libxkbcommon\.so\.0' || missing+=(libxkbcommon)
    printf '%s' "$cache" | grep -q 'libxcb-cursor\.so\.0' || missing+=(xcb-util-cursor)
  fi
  if [ "${#missing[@]}" -eq 0 ]; then
    return 0
  fi
  local pkg_mgr="dnf"
  command -v dnf >/dev/null 2>&1 || pkg_mgr="yum"
  log "Installing missing Linux desktop runtime libraries via $pkg_mgr: ${missing[*]}"
  if ! run_sudo "$pkg_mgr" install -y "${missing[@]}" >/dev/null 2>&1; then
    log "Warning: could not auto-install libraries (${missing[*]}). If tray fails to start, run:"
    log "  sudo $pkg_mgr install -y ${missing[*]}"
  fi
}

install_linux_tray() {
  local tag ver asset pkg_path tray_bin
  stop_process_if_running "openoctopus-client"
  stop_process_if_running "openoctopus-core"

  if command -v apt-get >/dev/null 2>&1 && command -v dpkg-deb >/dev/null 2>&1 \
      && { [ "$(id -u)" -eq 0 ] || { command -v sudo >/dev/null 2>&1 && sudo -n true >/dev/null 2>&1; }; } \
      && tag="$(resolve_release_tag "openoctopus-client_[0-9]+\\.[0-9]+\\.[0-9]+_amd64\\.deb$" 2>/dev/null)"; then
    ver="${tag#v}"
    asset="openoctopus-client_${ver}_amd64.deb"
    pkg_path="$(download_and_verify "$tag" "$asset")" || exit 1
    log "Installing Debian tray package ($asset)..."
    run_sudo apt-get update -qq || exit 1
    run_sudo apt-get install -y "$pkg_path" || exit 1
    tray_bin="/usr/bin/openoctopus-client"
  else
    tag="$(resolve_release_tag "openoctopus-client-[0-9]+\\.[0-9]+\\.[0-9]+-linux-${ARCH}\\.tar\\.gz$")" \
      || fail "no Linux ($ARCH) tray tarball release asset found in $REPO"
    ver="${tag#v}"
    asset="openoctopus-client-${ver}-linux-${ARCH}.tar.gz"
    pkg_path="$(download_and_verify "$tag" "$asset")" || exit 1

    local install_root="$HOME/.local/opt/openoctopus-client"
    local bin_dir="$HOME/.local/bin"
    local app_dir="$HOME/.local/share/applications"
    local icon_dir="$HOME/.local/share/icons/hicolor"
    rm -rf "$install_root"
    mkdir -p "$HOME/.local/opt" "$bin_dir" "$app_dir" "$icon_dir"
    tar -xzf "$pkg_path" -C "$HOME/.local/opt" || fail "failed to extract $asset"
    [ -x "$install_root/openoctopus-client" ] || fail "extracted bundle missing $install_root/openoctopus-client"
    ln -sf "$install_root/openoctopus-client" "$bin_dir/openoctopus-client" || exit 1
    tray_bin="$bin_dir/openoctopus-client"

    # New releases ship the octopus mark as 256/512 PNGs; older releases only
    # carried the placeholder SVG, so honour either when present.
    if [ -f "$install_root/openoctopus-client.svg" ]; then
      mkdir -p "$icon_dir/scalable/apps"
      cp "$install_root/openoctopus-client.svg" "$icon_dir/scalable/apps/openoctopus-client.svg"
    fi
    local icon_size
    for icon_size in 256 512; do
      if [ -f "$install_root/ovo-mark-${icon_size}.png" ]; then
        mkdir -p "$icon_dir/${icon_size}x${icon_size}/apps"
        cp "$install_root/ovo-mark-${icon_size}.png" \
          "$icon_dir/${icon_size}x${icon_size}/apps/openoctopus-client.png"
      fi
    done
    cat > "$app_dir/openoctopus-client.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Version=1.0
Name=OpenOctopus Client
Comment=OpenOctopus device tray client
Exec=$tray_bin
Icon=openoctopus-client
Terminal=false
Categories=Utility;
StartupNotify=false
DESKTOP
    ensure_rhel_tray_libs
  fi

  log "Pairing Linux tray client with $SERVER..."
  local rc=0
  printf '%s\n' "$PAIR_CODE" | "$tray_bin" pair --server-url "$SERVER" --code-stdin --enable-autostart || rc=$?
  if [ "$rc" -eq 77 ] && [ "$MODE" = "auto" ]; then
    log "Desktop keyring / Secret Service unavailable (exit 77); falling back to headless mode..."
    return 77
  fi
  [ "$rc" -eq 0 ] || fail "tray pairing failed with exit code $rc"

  if [ "$NO_START" != "true" ]; then
    log "Starting OpenOctopus tray client..."
    nohup "$tray_bin" >/dev/null 2>&1 &
  fi
  log "Done! OpenOctopus tray client is installed and paired."
  return 0
}

install_linux_headless() {
  local tag ver asset tar_path install_root bin_dir headless_bin cfg_path svc_mode
  tag="$(resolve_release_tag "openoctopus-client-headless-[0-9]+\\.[0-9]+\\.[0-9]+-linux-${ARCH}\\.tar\\.gz$")" \
    || fail "no Linux ($ARCH) headless release asset found in $REPO"
  ver="${tag#v}"
  asset="openoctopus-client-headless-${ver}-linux-${ARCH}.tar.gz"
  tar_path="$(download_and_verify "$tag" "$asset")" || exit 1

  stop_process_if_running "openoctopus-client-headless"

  if [ "$(id -u)" -eq 0 ]; then
    install_root="/opt/OpenOctopus/openoctopus-client-headless"
    bin_dir="/usr/local/bin"
    cfg_path="/etc/openoctopus-client/config.json"
    svc_mode="system"
  else
    install_root="$HOME/.local/opt/openoctopus-client-headless"
    bin_dir="$HOME/.local/bin"
    cfg_path="${XDG_CONFIG_HOME:-$HOME/.config}/openoctopus-client-headless/config.json"
    svc_mode="user"
  fi

  rm -rf "$install_root"
  mkdir -p "$(dirname "$install_root")" "$bin_dir"
  tar -xzf "$tar_path" -C "$(dirname "$install_root")"
  headless_bin="$bin_dir/openoctopus-client-headless"
  ln -sf "$install_root/openoctopus-client-headless" "$headless_bin"
  [ -x "$headless_bin" ] || fail "headless binary missing at $headless_bin"

  log "Pairing headless client with $SERVER..."
  printf '%s\n' "$PAIR_CODE" | "$headless_bin" pair --server-url "$SERVER" --code-stdin --config "$cfg_path"

  if [ "$NO_START" != "true" ]; then
    if [ "$svc_mode" = "system" ] && command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
      local unit="/etc/systemd/system/openoctopus-client-headless.service"
      "$headless_bin" print-systemd --mode system --exec-start "$headless_bin" --config "$cfg_path" >"$unit"
      systemctl daemon-reload
      systemctl enable --now openoctopus-client-headless.service
      systemctl restart openoctopus-client-headless.service
      log "Systemd service openoctopus-client-headless.service is active."
    elif [ "$svc_mode" = "user" ] && command -v systemctl >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
      local unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
      mkdir -p "$unit_dir"
      "$headless_bin" print-systemd --mode user --exec-start "$headless_bin" --config "$cfg_path" >"$unit_dir/openoctopus-client-headless.service"
      systemctl --user daemon-reload
      systemctl --user enable --now openoctopus-client-headless.service
      systemctl --user restart openoctopus-client-headless.service
      if command -v loginctl >/dev/null 2>&1; then
        loginctl enable-linger "$USER" >/dev/null 2>&1 || true
      fi
      log "User systemd service openoctopus-client-headless.service is active."
    else
      local log_dir log_file
      if [ "$(id -u)" -eq 0 ]; then
        log_dir="/var/log/openoctopus"
      else
        log_dir="${XDG_STATE_HOME:-$HOME/.local/state}/openoctopus"
      fi
      mkdir -p "$log_dir"
      log_file="$log_dir/headless.log"
      nohup "$headless_bin" run --config "$cfg_path" >"$log_file" 2>&1 &
      log "Started headless client in background (PID $!, log: $log_file)."
    fi
  fi
  log "Done! OpenOctopus headless client is installed and paired."
}

if [ "$OS" = "macos" ]; then
  install_macos
else
  require_cmd tar
  effective_mode="$MODE"
  if [ "$MODE" = "auto" ]; then
    if has_graphical_session && has_secret_service; then
      effective_mode="tray"
      log "Detected desktop session with Secret Service; installing tray client..."
    else
      effective_mode="headless"
      log "No desktop session or Secret Service detected; installing headless client (use --mode tray to override)..."
    fi
  fi

  if [ "$effective_mode" = "tray" ]; then
    rc=0
    install_linux_tray || rc=$?
    if [ "$rc" -eq 77 ]; then
      install_linux_headless
    elif [ "$rc" -ne 0 ]; then
      exit "$rc"
    fi
  else
    install_linux_headless
  fi
fi
