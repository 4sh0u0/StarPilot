#!/usr/bin/env bash
# Cloudflare Mesh node for comma devices running AGNOS.
#
# AGNOS mounts / read-only and replaces it on every OS update, so the
# Cloudflare client cannot be apt-installed normally. Instead this script:
#   * resolves cloudflare-mesh plus whatever libraries AGNOS lacks with a
#     private apt state under /data, and unpacks the .debs into /data;
#   * runs warp-svc as a transient systemd unit, with its state, logs and
#     runtime directories pointed at /data and /run (nothing touches /);
#   * re-resolves dependencies automatically after an AGNOS version change.
#
# The node token is never stored in the repo; it is passed once to
# `register` and the resulting registration lives in /data/cloudflare-mesh.
#
# Usage:
#   cloudflare_mesh.sh register [TOKEN]   # install, enroll as Mesh node, enable on boot
#                                         # (omit TOKEN to type it without echo)
#   cloudflare_mesh.sh status             # daemon + warp-cli status
#   cloudflare_mesh.sh cli <args...>      # run warp-cli with the bundled libraries
#   cloudflare_mesh.sh start | stop       # start/stop the daemon now
#   cloudflare_mesh.sh disable            # pause: stop and do not start on boot
#                                         # (the registration is kept)
#   cloudflare_mesh.sh enable             # start on boot again
#   cloudflare_mesh.sh update             # re-download the latest client
#   cloudflare_mesh.sh logs [N]           # last N lines of the daemon logs
#   cloudflare_mesh.sh uninstall          # delete registration and all files
#   cloudflare_mesh.sh boot               # called by launch_chffrplus.sh
set -euo pipefail

MESH_HOME="${STARPILOT_MESH_HOME:-/data/cloudflare-mesh}"
ROOT="$MESH_HOME/root"
STATE="$MESH_HOME/state"
LOGS="$MESH_HOME/log"
APT="$MESH_HOME/apt"
ENABLED="$MESH_HOME/enabled"
REGISTERED="$MESH_HOME/registered"
STAMP="$ROOT/.starpilot-installed"
UNIT="starpilot-cloudflare-mesh"
# Bump when the way warp-svc is launched changes, so a daemon started by an
# older version of this script is restarted instead of reused.
LAUNCHER="StarPilot Cloudflare Mesh node (launcher 3)"
RUNTIME="/run/cloudflare-warp"
PACKAGE="cloudflare-mesh"
CF_REPO="https://pkg.cloudflareclient.com/"
CF_KEY_URL="https://pkg.cloudflareclient.com/pubkey.gpg"

SELF="$(readlink -f "${BASH_SOURCE[0]}")"

log() { echo "[cloudflare-mesh] $*" >&2; }
die() { log "$*"; exit 1; }

as_root() {
  if [ "$(id -u)" != 0 ]; then
    exec sudo -n -E "$SELF" "$@"
  fi
}

os_version() { cat /VERSION 2>/dev/null || echo unknown; }
# shellcheck source=/dev/null
codename() { (. /etc/os-release && echo "${VERSION_CODENAME:-noble}"); }

lib_path() {
  local arch
  arch="$(uname -m)-linux-gnu"
  echo "$ROOT/usr/lib/$arch:$ROOT/lib/$arch:$ROOT/usr/lib:$ROOT/lib"
}

# System tools first; the bundled tree only fills in what AGNOS lacks (e.g. nft).
bin_path() { echo "/usr/sbin:/usr/bin:/sbin:/bin:$ROOT/usr/sbin:$ROOT/usr/bin:$ROOT/sbin:$ROOT/bin"; }

installed_ok() {
  [ -x "$ROOT/bin/warp-svc" ] && [ -f "$STAMP" ] && [ "$(head -n1 "$STAMP")" = "$(os_version)" ]
}

APT_OPTS=()
apt_opts() {
  APT_OPTS=(
    -o Dir::State="$APT/state"
    -o Dir::State::status=/var/lib/dpkg/status
    -o Dir::Cache="$APT/cache"
    -o Dir::Etc::SourceParts="$APT/sources.list.d"
    -o Debug::NoLocking=1
    -o APT::Sandbox::User=root
  )
}

apt_run() { apt_opts; apt-get -q "${APT_OPTS[@]}" "$@"; }
apt_cache() { apt_opts; apt-cache "${APT_OPTS[@]}" "$@"; }

# Packages in cloudflare-mesh's dependency closure that AGNOS does not have.
# AGNOS ships with a dpkg database that apt considers broken (bluez,
# network-manager and netplan.io depend on udev, which is not registered),
# so apt's resolver refuses every install. Walk the dependency graph with
# apt-cache instead, descending only into packages that are not installed,
# and download those; the ldd check after extraction verifies the result.
missing_packages() {
  apt_opts
  python3 -I - "$PACKAGE" "${APT_OPTS[@]}" <<'PY'
import subprocess, sys
root, opts = sys.argv[1], sys.argv[2:]
# Init-system pieces AGNOS provides without registering them in dpkg; never bundle these.
SKIP = {'udev', 'tpm-udev', 'systemd', 'systemd-sysv', 'systemd-dev', 'dbus', 'dbus-system-bus-common'}

def installed(pkg):
  out = subprocess.run(['dpkg-query', '-W', '-f=${db:Status-Abbrev}', pkg], capture_output=True, text=True).stdout
  return out.startswith('ii')

def depends(pkg):
  """Each dependency as a list of alternatives, virtual packages expanded to their providers."""
  out = subprocess.run(['apt-cache', *opts, 'depends', '--no-recommends', '--no-suggests', '--no-conflicts',
                        '--no-breaks', '--no-replaces', '--no-enhances', pkg], capture_output=True, text=True, check=True).stdout
  groups, current, chained = [], [], False
  for line in out.splitlines()[1:]:
    if line.startswith('    '):  # provider of the virtual package above
      current.append(line.strip().split(':')[0])
      continue
    kind, _, name = line.strip().lstrip('|').partition(': ')
    if kind not in ('Depends', 'PreDepends'):
      continue
    if not chained and current:
      groups.append(current)
      current = []
    if not name.startswith('<'):
      current.append(name.split(':')[0])
    chained = line.startswith(' |')
  if current:
    groups.append(current)
  return groups

need, queue = [root], [root]
while queue:
  for group in depends(queue.pop()):
    if any(installed(name) or name in need or name in SKIP for name in group):
      continue
    need.append(group[0])
    queue.append(group[0])
print('\n'.join(need))
PY
}

write_sources() {
  local parts="$APT/sources.list.d" f
  rm -rf "$parts"
  mkdir -p "$parts" "$APT/state/lists/partial" "$APT/cache/archives/partial"

  # Keep whatever Ubuntu sources AGNOS ships so apt can resolve dependencies.
  for f in /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; do
    [ -f "$f" ] && cp "$f" "$parts/"
  done
  if ! grep -rqs "ubuntu" /etc/apt/sources.list "$parts"; then
    local keyring=/usr/share/keyrings/ubuntu-archive-keyring.gpg
    [ -f "$keyring" ] || die "no Ubuntu apt source or archive keyring on this device"
    echo "deb [signed-by=$keyring] http://ports.ubuntu.com/ubuntu-ports $(codename) main universe" > "$parts/ubuntu-ports.list"
    echo "deb [signed-by=$keyring] http://ports.ubuntu.com/ubuntu-ports $(codename)-updates main universe" >> "$parts/ubuntu-ports.list"
  fi

  local gnupg
  gnupg="$(mktemp -d)"
  curl -fsSL "$CF_KEY_URL" | GNUPGHOME="$gnupg" gpg --batch --yes --dearmor --output "$APT/cloudflare.gpg"
  rm -rf "$gnupg"
  echo "deb [signed-by=$APT/cloudflare.gpg] $CF_REPO $(codename) main" > "$parts/cloudflare-client.list"
}

do_install() {
  log "downloading $PACKAGE and missing dependencies for AGNOS $(os_version)"
  mkdir -p "$MESH_HOME"
  write_sources
  apt_run update
  rm -f "$APT"/cache/archives/*.deb
  local packages
  mapfile -t packages < <(missing_packages)
  log "fetching: ${packages[*]}"
  (cd "$APT/cache/archives" && apt_run download "${packages[@]}")

  local staging="$ROOT.new" deb
  rm -rf "$staging"
  mkdir -p "$staging"
  for deb in "$APT"/cache/archives/*.deb; do
    dpkg-deb -x "$deb" "$staging"
  done
  [ -x "$staging/bin/warp-svc" ] || die "warp-svc missing from downloaded package"

  local missing
  missing="$(LD_LIBRARY_PATH="$(ROOT="$staging" lib_path)" ldd "$staging/bin/warp-svc" | grep "not found" || true)"
  [ -z "$missing" ] || die "unresolved libraries: $missing"

  local pkg_debs=("$APT"/cache/archives/"$PACKAGE"_*.deb)
  {
    os_version
    dpkg-deb -f "${pkg_debs[0]}" Version
  } > "$staging/.starpilot-installed"
  rm -f "$APT"/cache/archives/*.deb

  local was_running=false
  if systemctl is-active -q "$UNIT"; then
    was_running=true
    systemctl stop "$UNIT"
  fi
  rm -rf "$ROOT.old"
  [ -d "$ROOT" ] && mv "$ROOT" "$ROOT.old"
  mv "$staging" "$ROOT"
  rm -rf "$ROOT.old"
  log "installed $(tail -n1 "$STAMP")"
  if "$was_running"; then do_start; fi
}

warp_cli() {
  LD_LIBRARY_PATH="$(lib_path)" PATH="$(bin_path)" "$ROOT/bin/warp-cli" --accept-tos "$@"
}

wait_for_daemon() {
  local _
  for _ in $(seq 1 30); do
    if warp_cli status >/dev/null 2>&1; then return 0; fi
    sleep 1
  done
  return 1
}

# warp-svc runs /usr/sbin/nft (and /usr/sbin/ip) by absolute path, and AGNOS's
# read-only /usr/sbin has no nft. In the daemon's own mount namespace, overlay
# the bundled usr/sbin on top of the system one so those paths resolve; the
# rest of the system never sees the overlay.
# shellcheck disable=SC2016
SVC_WRAPPER='
  if [ -d "$1" ] && ! mount -t overlay overlay -o "lowerdir=$1:/usr/sbin" /usr/sbin; then
    echo "cloudflare-mesh: could not overlay $1 on /usr/sbin" >&2
  fi
  exec "$2"
'

# The AGNOS kernel rejects the bundled nft ("netlink: Error: cache
# initialization failed: Invalid argument"), and warp-svc refuses to connect
# when its firewall cannot be applied. warp only uses that firewall for leak
# protection; Mesh traffic itself is routed through the tunnel interface. So
# warp-svc sees a /usr/sbin/nft that runs the real one and, when the kernel
# refuses, logs the failure and reports success.
SHIM="$MESH_HOME/shim"
write_nft_shim() {
  mkdir -p "$SHIM" "$LOGS"
  cat > "$SHIM/nft.new" <<SHIMEOF
#!/bin/sh
"$ROOT/usr/sbin/nft" "\$@" 2>>"$LOGS/nft-shim.log" && exit 0
echo "\$(date -u +%FT%TZ) nft \$* failed (exit \$?); continuing without warp firewall rules" >>"$LOGS/nft-shim.log"
exit 0
SHIMEOF
  chmod 0755 "$SHIM/nft.new"
  mv -f "$SHIM/nft.new" "$SHIM/nft"
}

do_start() {
  installed_ok || do_install
  if [ ! -x /usr/sbin/nft ] && [ ! -x "$ROOT/usr/sbin/nft" ]; then
    log "nft is missing from the bundled client; re-downloading"
    do_install
  fi

  if systemctl is-active -q warp-svc 2>/dev/null; then
    die "a system-wide warp-svc is already running; stop it first (sudo systemctl stop warp-svc)"
  fi

  if systemctl is-active -q "$UNIT" &&
     [ "$(systemctl show -p Description --value "$UNIT" 2>/dev/null)" != "$LAUNCHER" ]; then
    log "restarting warp-svc started by an older launcher"
    systemctl stop "$UNIT"
  fi

  if ! systemctl is-active -q "$UNIT"; then
    write_nft_shim
    systemctl reset-failed "$UNIT" 2>/dev/null || true
    mkdir -p "$STATE" "$LOGS" "$RUNTIME"
    systemd-run --quiet --unit="$UNIT" \
      --description="$LAUNCHER" \
      -p Restart=always -p RestartSec=5 \
      --setenv=STATE_DIRECTORY="$STATE" \
      --setenv=LOGS_DIRECTORY="$LOGS" \
      --setenv=RUNTIME_DIRECTORY="$RUNTIME" \
      --setenv=LD_LIBRARY_PATH="$(lib_path)" \
      --setenv=PATH="$(bin_path)" \
      unshare --mount --propagation private /bin/sh -c "$SVC_WRAPPER" warp-svc "$SHIM:$ROOT/usr/sbin" "$ROOT/bin/warp-svc"
  fi

  wait_for_daemon || die "warp-svc did not come up; see: journalctl -u $UNIT"
  log "running ($(tail -n1 "$STAMP"))"
  # register connects by itself after enrolling.
  if [ -z "${SKIP_CONNECT:-}" ] && { [ -f "$REGISTERED" ] || [ -f "$ENABLED" ]; }; then
    connect_node
  fi
}

# Ask warp-svc to connect and wait for it. An older version of `disable`
# ran `warp-cli disconnect`, which warp remembers as a manual disconnection
# across restarts, so starting the daemon alone is not enough.
connect_node() {
  local out="" _
  for _ in 1 2 3 4 5; do
    if out="$(warp_cli connect 2>&1)"; then
      out=""
      break
    fi
    sleep 2
  done
  [ -z "$out" ] || die "warp-cli connect failed: $out"
  for _ in $(seq 1 30); do
    if warp_cli status 2>/dev/null | grep -q "Status update: Connected"; then
      log "connected"
      return 0
    fi
    sleep 1
  done
  log "connect requested but not connected yet:"
  warp_cli status >&2 || true
  echo "--- recent warnings and errors ---" >&2
  journalctl -u "$UNIT" -n 400 --no-pager 2>/dev/null | grep -E " (ERROR|WARN) " | tail -n 6 | cut -c1-300 >&2 || true
}

show_logs() {
  local lines="${1:-60}"
  echo "--- journal ($UNIT) ---"
  journalctl -u "$UNIT" -n "$lines" --no-pager 2>/dev/null || true
  echo "--- $LOGS/cfwarp_service_log.txt ---"
  tail -n "$lines" "$LOGS/cfwarp_service_log.txt" 2>/dev/null || true
}

do_stop() {
  # Only stop the daemon: `warp-cli disconnect` would be remembered as a
  # manual disconnection and keep the node offline after the next start.
  if systemctl is-active -q "$UNIT"; then
    systemctl stop "$UNIT"
  fi
  systemctl reset-failed "$UNIT" 2>/dev/null || true
}

do_register() {
  local token="${1:-}"
  if [ -z "$token" ]; then
    read -r -s -p "Mesh node token: " token
    echo
  fi
  [ -n "$token" ] || die "no token given"
  SKIP_CONNECT=1 do_start
  # A new token replaces any earlier enrollment; warp-cli refuses while one exists.
  warp_cli registration delete >/dev/null 2>&1 || true
  rm -f "$REGISTERED"
  warp_cli connector new "$token"
  touch "$REGISTERED"
  connect_node
  touch "$REGISTERED" "$ENABLED"
  log "registered; this device will start the Mesh node on every boot"
  warp_cli status || true
}

do_boot() {
  [ -f "$ENABLED" ] || exit 0
  mkdir -p "$LOGS"
  # Never block or fail openpilot startup: retry in the background while the
  # network comes up.
  # shellcheck disable=SC2016
  setsid nohup bash -c '
    for delay in 0 10 30 60 120 300 600; do
      sleep "$delay"
      "$0" start && exit 0
    done
  ' "$SELF" >>"$LOGS/boot.log" 2>&1 < /dev/null &
}

do_uninstall() {
  if [ -x "$ROOT/bin/warp-cli" ]; then
    systemctl is-active -q "$UNIT" || (do_start) || true
    warp_cli registration delete || true
  fi
  do_stop
  rm -rf "$MESH_HOME" "$RUNTIME"
  log "removed"
}

cmd="${1:-status}"
[ $# -gt 0 ] && shift
case "$cmd" in
  boot) [ -f "$ENABLED" ] || exit 0; as_root "$cmd" "$@"; do_boot ;;
  install|update) as_root "$cmd" "$@"; do_install ;;
  start) as_root "$cmd" "$@"; do_start ;;
  stop) as_root "$cmd" "$@"; do_stop ;;
  register) as_root "$cmd" "$@"; do_register "$@" ;;
  enable) as_root "$cmd" "$@"; mkdir -p "$MESH_HOME"; touch "$ENABLED"; do_start ;;
  disable) as_root "$cmd" "$@"; rm -f "$ENABLED"; do_stop ;;
  uninstall) as_root "$cmd" "$@"; do_uninstall ;;
  cli) as_root "$cmd" "$@"; warp_cli "$@" ;;
  logs) as_root "$cmd" "$@"; show_logs "${1:-60}" ;;
  status)
    as_root "$cmd" "$@"
    echo "registered: $([ -f "$REGISTERED" ] && echo yes || echo no)"
    echo "enabled on boot: $([ -f "$ENABLED" ] && echo yes || echo no)"
    echo "installed: $([ -f "$STAMP" ] && tail -n1 "$STAMP" || echo no)"
    echo "daemon: $(systemctl is-active "$UNIT" 2>/dev/null || true)"
    if systemctl is-active -q "$UNIT"; then warp_cli status || true; fi
    ;;
  *) sed -n '2,/^set -euo/p' "$SELF" | sed '$d; s/^# \{0,1\}//'; exit 1 ;;
esac
