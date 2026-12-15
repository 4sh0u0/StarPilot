#!/usr/bin/env bash
# Cloudflare Tunnel (cloudflared) connector for comma devices running AGNOS.
#
# cloudflared is a single static binary: no apt, no TUN interface and no
# firewall rules. It only opens outbound connections to Cloudflare, which then
# routes the public hostnames configured for the tunnel in the Cloudflare
# dashboard (for example Galaxy on http://localhost:8085 or SSH on
# ssh://localhost:22) to this device.
#
# Everything lives in /data/cloudflared, since / is read-only on AGNOS. The
# tunnel token is never stored in the repo or on a command line; it is read
# from stdin by `setup` and kept in a root-only file passed via --token-file.
#
# Usage:
#   cloudflared_tunnel.sh setup [PROTOCOL]    # read the token on stdin, install, run, enable on boot
#   cloudflared_tunnel.sh protocol PROTOCOL   # auto | http2 | quic (restarts the tunnel)
#   cloudflared_tunnel.sh status              # service + connection status
#   cloudflared_tunnel.sh start | stop        # start/stop the connector now
#   cloudflared_tunnel.sh disable             # pause: stop and do not start on boot (token kept)
#   cloudflared_tunnel.sh enable              # start on boot again, and start now
#   cloudflared_tunnel.sh update              # download the latest cloudflared
#   cloudflared_tunnel.sh logs [N]            # last N lines of the connector journal
#   cloudflared_tunnel.sh uninstall           # stop and delete the token and binary
#   cloudflared_tunnel.sh boot                # called by launch_chffrplus.sh
set -euo pipefail

CFD_HOME="${STARPILOT_CLOUDFLARED_HOME:-/data/cloudflared}"
BIN="$CFD_HOME/bin/cloudflared"
TOKEN_FILE="$CFD_HOME/token"
PROTOCOL_FILE="$CFD_HOME/protocol"
ENABLED="$CFD_HOME/enabled"
LOGS="$CFD_HOME/log"
UNIT="starpilot-cloudflared"
METRICS="127.0.0.1:20241"
# Bump when the way cloudflared is launched changes, so a connector started by
# an older version of this script is restarted instead of reused.
LAUNCHER="StarPilot Cloudflare Tunnel (launcher 1)"
RELEASES="https://github.com/cloudflare/cloudflared/releases"
RELEASE_API="https://api.github.com/repos/cloudflare/cloudflared/releases/latest"

SELF="$(readlink -f "${BASH_SOURCE[0]}")"

log() { echo "[cloudflared] $*" >&2; }
die() { log "$*"; exit 1; }

as_root() {
  if [ "$(id -u)" != 0 ]; then
    exec sudo -n -E "$SELF" "$@"
  fi
}

asset_name() {
  case "$(uname -m)" in
    aarch64|arm64) echo cloudflared-linux-arm64 ;;
    x86_64|amd64) echo cloudflared-linux-amd64 ;;
    armv7l|armv6l) echo cloudflared-linux-arm ;;
    *) die "unsupported architecture $(uname -m)" ;;
  esac
}

valid_protocol() { case "$1" in auto|http2|quic) return 0 ;; *) return 1 ;; esac; }

protocol() {
  local value
  value="$(cat "$PROTOCOL_FILE" 2>/dev/null || true)"
  valid_protocol "$value" && echo "$value" || echo auto
}

installed_version() {
  [ -x "$BIN" ] || return 1
  "$BIN" --version 2>/dev/null | sed -n 's/^cloudflared version \([^ ]*\).*/\1/p' | head -n1
}

# The latest release tag and the SHA256 its release notes list for this asset
# ("cloudflared-linux-arm64: <hex>"), as "TAG SUM"; empty when GitHub's API is
# unreachable or rate limited.
latest_release() {
  local asset="$1"
  curl -fsSL --max-time 30 -H "Accept: application/vnd.github+json" "$RELEASE_API" 2>/dev/null |
    python3 -I -c '
import json, re, sys
asset = sys.argv[1]
release = json.load(sys.stdin)
tag = release.get("tag_name") or ""
match = re.search(r"^\s*" + re.escape(asset) + r"\s*:\s*([0-9a-fA-F]{64})\s*$", release.get("body") or "", re.M)
if re.fullmatch(r"[0-9A-Za-z._-]+", tag) and match:
  print(tag, match.group(1).lower())
' "$asset" 2>/dev/null || true
}

do_install() {
  local asset staging sum tag="" expected="" url
  asset="$(asset_name)"
  mkdir -p "$CFD_HOME/bin"
  staging="$BIN.new"
  rm -f "$staging"
  read -r tag expected < <(latest_release "$asset"; echo) || true
  url="$RELEASES/latest/download/$asset"
  [ -n "$tag" ] && url="$RELEASES/download/$tag/$asset"
  log "downloading $asset ${tag:-latest}"
  curl -fsSL --retry 3 --max-time 600 -o "$staging" "$url" ||
    die "download failed; check the comma's internet connection"
  sum="$(sha256sum "$staging" | cut -d' ' -f1)"
  if [ -n "$expected" ]; then
    [ "$sum" = "$expected" ] || { rm -f "$staging"; die "checksum mismatch for $asset (got $sum, expected $expected)"; }
    log "checksum verified"
  else
    log "could not read the published checksum; continuing with $sum"
  fi
  chmod 0755 "$staging"
  "$staging" --version >/dev/null 2>&1 || { rm -f "$staging"; die "downloaded cloudflared does not run on this device"; }
  local was_running=false
  if systemctl is-active -q "$UNIT"; then
    was_running=true
    systemctl stop "$UNIT"
  fi
  mv -f "$staging" "$BIN"
  log "installed cloudflared $(installed_version)"
  if "$was_running"; then do_start; fi
}

ready_connections() {
  curl -fsS --max-time 3 "http://$METRICS/ready" 2>/dev/null |
    python3 -I -c 'import json, sys; print(json.load(sys.stdin).get("readyConnections", 0))' 2>/dev/null || echo 0
}

do_start() {
  [ -s "$TOKEN_FILE" ] || die "no tunnel token yet; run setup first"
  [ -x "$BIN" ] || do_install

  local wanted
  wanted="$LAUNCHER, protocol $(protocol)"
  if systemctl is-active -q "$UNIT" &&
     [ "$(systemctl show -p Description --value "$UNIT" 2>/dev/null)" != "$wanted" ]; then
    log "restarting cloudflared with the new settings"
    systemctl stop "$UNIT"
  fi

  if ! systemctl is-active -q "$UNIT"; then
    systemctl reset-failed "$UNIT" 2>/dev/null || true
    mkdir -p "$LOGS"
    systemd-run --quiet --unit="$UNIT" \
      --description="$wanted" \
      -p Restart=always -p RestartSec=5 \
      --setenv=HOME="$CFD_HOME" \
      "$BIN" tunnel --no-autoupdate --metrics "$METRICS" --protocol "$(protocol)" \
        --loglevel info \
        run --token-file "$TOKEN_FILE"
  fi

  local _
  for _ in $(seq 1 30); do
    if [ "$(ready_connections)" -gt 0 ]; then
      log "connected ($(ready_connections) connections to Cloudflare, protocol $(protocol))"
      return 0
    fi
    sleep 1
  done
  log "started, but no connection to Cloudflare yet. Recent log:"
  journalctl -u "$UNIT" -n 8 --no-pager -o cat 2>/dev/null | cut -c1-300 >&2 || true
  if [ "$(protocol)" != http2 ]; then
    log "if this network blocks QUIC (UDP 7844), set the protocol to http2"
  fi
}

do_stop() {
  if systemctl is-active -q "$UNIT"; then
    systemctl stop "$UNIT"
  fi
  systemctl reset-failed "$UNIT" 2>/dev/null || true
}

do_setup() {
  local proto="${1:-}" token=""
  if [ -n "$proto" ]; then
    valid_protocol "$proto" || die "protocol must be auto, http2 or quic"
  fi
  if [ -t 0 ]; then
    read -r -s -p "Tunnel token: " token
    echo
  else
    read -r token || true
  fi
  # Accept a pasted install command ("cloudflared service install <token>"): keep the last word.
  token="$(printf '%s' "$token" | awk '{ print $NF }')"
  [ -n "$token" ] || die "no token given"
  # The folder stays readable so Galaxy can show the state; the token itself is root-only.
  mkdir -p "$CFD_HOME"
  (umask 077 && printf '%s\n' "$token" > "$TOKEN_FILE.new")
  mv -f "$TOKEN_FILE.new" "$TOKEN_FILE"
  [ -n "$proto" ] && echo "$proto" > "$PROTOCOL_FILE"
  do_stop
  touch "$ENABLED"
  do_start
  log "this device will start the tunnel on every boot"
}

do_protocol() {
  local proto="${1:-}"
  valid_protocol "$proto" || die "protocol must be auto, http2 or quic"
  mkdir -p "$CFD_HOME"
  echo "$proto" > "$PROTOCOL_FILE"
  log "protocol set to $proto"
  if [ -f "$ENABLED" ] && [ -s "$TOKEN_FILE" ]; then do_start; fi
}

do_boot() {
  [ -f "$ENABLED" ] || exit 0
  mkdir -p "$LOGS"
  # Never block or fail openpilot startup: retry in the background while the
  # network comes up. systemd restarts cloudflared itself once it runs.
  # shellcheck disable=SC2016
  setsid nohup bash -c '
    for delay in 0 10 30 60 120 300 600; do
      sleep "$delay"
      "$0" start && exit 0
    done
  ' "$SELF" >>"$LOGS/boot.log" 2>&1 < /dev/null &
}

show_status() {
  echo "token: $([ -s "$TOKEN_FILE" ] && echo yes || echo no)"
  echo "enabled on boot: $([ -f "$ENABLED" ] && echo yes || echo no)"
  echo "installed: $(installed_version || echo no)"
  echo "protocol: $(protocol)"
  echo "service: $(systemctl is-active "$UNIT" 2>/dev/null || true)"
  if systemctl is-active -q "$UNIT"; then echo "connections: $(ready_connections)"; fi
}

cmd="${1:-status}"
[ $# -gt 0 ] && shift
case "$cmd" in
  boot) [ -f "$ENABLED" ] || exit 0; as_root "$cmd" "$@"; do_boot ;;
  install|update) as_root "$cmd" "$@"; do_install ;;
  setup) as_root "$cmd" "$@"; do_setup "$@" ;;
  protocol) as_root "$cmd" "$@"; do_protocol "$@" ;;
  start) as_root "$cmd" "$@"; do_start ;;
  stop) as_root "$cmd" "$@"; do_stop ;;
  enable) as_root "$cmd" "$@"; mkdir -p "$CFD_HOME"; touch "$ENABLED"; do_start ;;
  disable) as_root "$cmd" "$@"; rm -f "$ENABLED"; do_stop ;;
  uninstall) as_root "$cmd" "$@"; rm -f "$ENABLED"; do_stop; rm -rf "$CFD_HOME"; log "removed" ;;
  logs) as_root "$cmd" "$@"; journalctl -u "$UNIT" -n "${1:-60}" --no-pager 2>/dev/null || true ;;
  status) as_root "$cmd" "$@"; show_status ;;
  *) sed -n '2,/^set -euo/p' "$SELF" | sed '$d; s/^# \{0,1\}//'; exit 1 ;;
esac
