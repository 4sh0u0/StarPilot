"""Supervise the original Galaxy FRPC route only while a private pairing exists.

frpc's console output and the supervisor's own events (starts, exits, network
moves) go to a size-capped, owner-only log beside the pairing, frpc.log and
then frpc.log.1. Both identifiers that grant access are redacted from it: the
pairing slug, and frp's run ID, with which anyone could register work
connections for this device on the shared server and receive its visitors'
requests. A run ID becomes a short tag that is stable only within this Galaxy
process, so a reconnect on the same registration can still be told apart from
a new one. After each login the log also says which interface and addresses
the server connection uses (read from /proc; frp's info lines never say),
and what netwatchd did on each network change. The same lines drive a small
status for /api/galaxy/status. Each tick also samples frpc's socket queues
(uplink backlog to the server, unread bytes from Galaxy) into the per-minute
summary of remote-requests.log (request_log.py).

Keepalive. frpc keeps one process alive for as long as it can: its server
registration (run ID) lives only in that process, and a new process cannot
take over the old registration on the shared server until the server notices
that the old connection is dead, then waits up to half a minute more before
retrying its proxies. So frpc retries its own login instead of exiting
(loginFailExit = false), reconnects by itself after a network move (netwatchd
closes its stale connection), and is restarted only when it exits, with
backoff, or after a long stall while the device is online. Transient pairing
read errors never restart it, an frpc left behind by an earlier Galaxy
process is stopped first, and a supervisor error is logged instead of taking
Galaxy down.

Window scaling. Some carriers strip TCP window scaling from SYN-ACKs, which
makes uploads crawl. A guard thread (window_scaling.py) probes for that and
turns scaling off while it happens; frpc is then restarted at once, because
its open server connection keeps the window it was opened with.
"""

from collections import deque
from collections.abc import Callable
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

from openpilot.starpilot.galaxy.capped_log import LOG_LINE_MAX, CappedLog, _timestamp, _wall
from openpilot.starpilot.galaxy.remote import RemotePairing
from openpilot.starpilot.galaxy.request_log import RequestLog
from openpilot.starpilot.galaxy.frpc_asset import FRPC_VERSION, bundled_frpc_path
from openpilot.starpilot.galaxy.window_scaling import WindowScaling


LOG_NAME = 'frpc.log'
LOG_LEVEL_FILE = 'frpc-log-level'  # optional: "debug" or "trace", read when frpc starts
LOG_LEVELS = ('info', 'debug', 'trace')
TAIL_LINES = 20
CONFIG_PREFIX = '.frpc-'
READ_GRACE = 30.0       # seconds a present but unreadable pairing keeps the running frpc
STABLE_RUN = 60.0       # a run at least this long restarts at once and resets the backoff
BACKOFF_MAX = 60.0
STALL_RESTART = 600.0   # online, yet no working route through frpc for this long
STOP_TIMEOUT = 3.0      # frpc exits at once on SIGTERM over TCP
ROUTE_PROBE = ('1.1.1.1', 7000)  # a UDP connect only chooses a route; nothing is sent
SERVER_PORT = 7000      # serverPort in remote.py's frpc_config
LINK_NAMES = {'wlan0': 'Wi-Fi', 'ppp0': 'cellular'}
PROXY_ENV = ('http_proxy', 'HTTP_PROXY', 'https_proxy', 'HTTPS_PROXY', 'all_proxy', 'ALL_PROXY')
PROXIES = ('galaxy', 'auth')

# frp 0.67 console lines: "2026-01-02 03:04:05.678 [I] [client/service.go:327] [<run id>] message".
ANSI = re.compile(r'\x1b\[[0-9;]*m')
RUN_ID = re.compile(r'(?<![0-9a-f])[0-9a-f]{16}(?![0-9a-f])')  # frp's util.RandID(): 8 random bytes in hex
TRYING = re.compile(r'try to connect to server\.\.\.')
LOGIN_OK = re.compile(r'login to server success, get run id \[')
CONNECT_ERROR = re.compile(r'connect to server error: (.*)')
PROXY_OK = re.compile(r'\[([^\]\s]+)\] start proxy success')
PROXY_ERROR = re.compile(r'\[([^\]\s]+)\] start error: (.*)')
LOCAL_ERROR = re.compile(r'connect to local service \[[^\]]*\] error: (.*)')


def frpc_binary() -> str | None:
  override = os.environ.get('STARPILOT_FRPC_BIN')
  if override:
    return override if Path(override).is_file() and os.access(override, os.X_OK) else None
  return bundled_frpc_path() or shutil.which('frpc')


def route_source(probe: tuple[str, int] = ROUTE_PROBE) -> str | None:
  """The local address the kernel would use toward the internet now, or None while offline."""
  try:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
      sock.connect(probe)
      address = sock.getsockname()[0]
  except OSError:
    return None
  return address if address and address != '0.0.0.0' else None


def network_snapshot() -> tuple[str, str | None, float, dict]:
  """(netwatch link, local route address, netwatch change time, netwatch's latest change) for the tunnel log."""
  try:
    from openpilot.starpilot.system.netwatch import read_status
    status = read_status()
  except Exception:
    status = {}
  link = status.get('link')
  if not isinstance(link, str):
    link = ''
  changed = status.get('changedAt')
  if isinstance(changed, bool) or not isinstance(changed, (int, float)):
    changed = 0.0
  last = status.get('last')
  return link, route_source(), float(changed), last if isinstance(last, dict) else {}


def _link_name(interface: str) -> str:
  return f'{LINK_NAMES[interface]} ({interface})' if interface in LINK_NAMES else interface


def netwatch_message(last: dict) -> str:
  """What netwatchd's latest accepted change was, in the words of the tunnel log."""
  interface, closed = last.get('link'), last.get('closed')
  if not isinstance(interface, str) or isinstance(closed, bool) or not isinstance(closed, int):
    return 'netwatchd accepted a network change'
  name = _link_name(interface)
  up, was_up = last.get('up') is True, last.get('wasUp') is True
  if up and not was_up:
    return f'netwatchd: {name} came up'  # nothing to close: no connection was open on it
  if was_up and not up:
    return f'netwatchd: {name} went down; closed {closed} connection(s) that were open on it'
  return f'netwatchd: {name} moved to another network; closed {closed} connection(s) left on the old one'


def _proc_address(text: str) -> tuple[str, int] | None:
  """An address:port from /proc/net/tcp{,6}: each 32-bit word is printed in host byte order."""
  host, _, port = text.partition(':')
  try:
    words = [int(host[i:i + 8], 16) for i in range(0, len(host), 8)]
    packed = b''.join(struct.pack('=I', word) for word in words)
    address = ipaddress.ip_address(packed)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
      address = address.ipv4_mapped
    return str(address), int(port, 16)
  except (ValueError, struct.error):
    return None


def _ipv4_interfaces() -> dict[str, str]:
  from openpilot.starpilot.system.netwatch import address
  found = {}
  for interface in sorted(os.listdir('/sys/class/net')):
    local = address(interface)
    if local:
      found.setdefault(local, interface)
  return found


def _ipv6_interfaces(proc: Path) -> dict[str, str]:
  found = {}
  try:
    lines = (proc / 'net' / 'if_inet6').read_text().splitlines()
  except OSError:
    return found
  for line in lines:
    fields = line.split()
    try:
      found.setdefault(str(ipaddress.IPv6Address(bytes.fromhex(fields[0]))), fields[5])
    except (IndexError, ValueError):
      continue
  return found


def _frpc_sockets(pid: int, proc: Path = Path('/proc')) -> list[tuple[tuple[str, int], tuple[str, int], int, int]]:
  """A process's established TCP connections from /proc: (local, remote, tx_queue, rx_queue) each."""
  inodes = set()
  try:
    for fd in os.listdir(proc / str(pid) / 'fd'):
      try:
        target = os.readlink(proc / str(pid) / 'fd' / fd)
      except OSError:
        continue
      if target.startswith('socket:['):
        inodes.add(target[8:-1])
  except OSError:
    return []
  found = []
  for table in ('tcp', 'tcp6'):
    try:
      lines = (proc / str(pid) / 'net' / table).read_text().splitlines()[1:]
    except OSError:
      continue
    for line in lines:
      fields = line.split()
      if len(fields) < 10 or fields[3] != '01' or fields[9] not in inodes:  # 01: established
        continue
      local, remote = _proc_address(fields[1]), _proc_address(fields[2])
      if local is None or remote is None:
        continue
      tx_queue, _, rx_queue = fields[4].partition(':')
      try:
        queues = int(tx_queue, 16), int(rx_queue, 16)
      except ValueError:
        queues = 0, 0
      found.append((local, remote, *queues))
  return found


def tunnel_paths(pid: int, port: int = SERVER_PORT, proc: Path = Path('/proc'),
                 ipv4_interfaces: Callable[[], dict[str, str]] = _ipv4_interfaces) -> list[str]:
  """Which interface and addresses frpc's established connections to the server use, read from /proc.

  The car's own address is shown only when it is not a public one; an IPv6 address is never shown.
  """
  paths = []
  interfaces: dict[str, str] | None = None
  for local, remote, _, _ in _frpc_sockets(pid, proc):
    if remote[1] != port:
      continue
    if interfaces is None:
      try:
        interfaces = {**ipv4_interfaces(), **_ipv6_interfaces(proc)}
      except OSError:
        interfaces = {}
    address = ipaddress.ip_address(local[0])
    shown = 'IPv6' if address.version == 6 else 'public IPv4' if address.is_global else local[0]
    server = f'[{remote[0]}]' if ':' in remote[0] else remote[0]
    interface = interfaces.get(local[0])
    paths.append(f'{_link_name(interface) if interface else "unknown interface"} {shown} -> {server}:{remote[1]}')
  return paths


def tunnel_queues(pid: int, local_ports: tuple[int, ...] = (8084, 8083), port: int = SERVER_PORT,
                  proc: Path = Path('/proc')) -> tuple[int, int, int] | None:
  """What frpc's sockets hold now: the most unsent or unacknowledged bytes on a server connection (uplink
  backlog), the most bytes it has not yet read from a local listener (frpc itself stalled), and how many local
  connections it has open. None when frpc has neither kind of connection."""
  server, local = [], []
  for _, remote, tx_queue, rx_queue in _frpc_sockets(pid, proc):
    if remote[1] == port:
      server.append(tx_queue)
    elif remote[1] in local_ports and ipaddress.ip_address(remote[0]).is_loopback:
      local.append(rx_queue)
  if not server and not local:
    return None
  return max(server, default=0), max(local, default=0), len(local)


class TunnelState:
  """Thread-safe summary of the supervised route, fed by frpc's own log lines."""

  def __init__(self):
    self._lock = threading.Lock()
    self._tail: deque[str] = deque(maxlen=TAIL_LINES)
    self._state = 'stopped'
    self._since = _wall()
    self._online_at: float | None = None
    self._proxies: dict[str, str] = {}
    self._error = ''
    self._exit_code: int | None = None
    self._restarts = 0
    self._gateway_busy = 0

  def _set(self, state: str) -> None:
    if state == self._state:
      return
    if state == 'online':
      self._online_at = _wall()
    self._state, self._since = state, _wall()

  def set(self, state: str, error: str | None = None) -> None:
    with self._lock:
      if state in ('stopped', 'starting'):
        self._proxies = {}
      self._set(state)
      if error is not None:
        self._error = error

  def exited(self, code: int | None) -> None:
    with self._lock:
      self._exit_code = code
      self._proxies = {}
      self._set('waiting')

  def restarted(self) -> None:
    with self._lock:
      self._restarts += 1

  def gateway_busy(self) -> None:
    with self._lock:
      self._gateway_busy += 1

  def gateway_busy_count(self) -> int:
    with self._lock:
      return self._gateway_busy

  def online(self) -> bool:
    with self._lock:
      return self._state == 'online'

  def line(self, line: str) -> None:
    """Record one redacted frpc line and follow the route's state."""
    with self._lock:
      self._tail.append(line[:300])
      if TRYING.search(line):
        self._proxies = {}
        self._set('connecting')
      elif LOGIN_OK.search(line):
        self._proxies = dict.fromkeys(PROXIES, 'pending')
        self._set('registering')
      elif match := CONNECT_ERROR.search(line):
        self._error = match.group(1)
        self._set('connecting')
      elif match := PROXY_OK.search(line):
        self._proxies[match.group(1).rsplit('_', 1)[-1]] = 'running'
        if all(self._proxies.get(name) == 'running' for name in PROXIES):
          self._set('online')
      elif match := PROXY_ERROR.search(line):
        name = match.group(1).rsplit('_', 1)[-1]
        # frpc resends NewProxy after 20 s without a reply; the late duplicate's "already exists" then
        # reaches a proxy that is running, which frpc ignores ("status not wait start") and so do we.
        if self._proxies.get(name) != 'running':
          self._proxies[name] = 'error'
          self._error = match.group(2)
          self._set('registering')
      elif match := LOCAL_ERROR.search(line):
        self._error = 'local service: ' + match.group(1)

  def note(self, line: str) -> None:
    with self._lock:
      self._tail.append(line[:300])

  def snapshot(self) -> dict:
    with self._lock:
      return {'state': self._state, 'since': self._since, 'onlineAt': self._online_at, 'proxies': dict(self._proxies),
              'lastError': self._error, 'lastExitCode': self._exit_code, 'restarts': self._restarts,
              'gatewayBusy': self._gateway_busy, 'log': list(self._tail)}


TUNNEL_STATE = TunnelState()


def _stale_frpc(root: Path) -> list[int]:
  """frpc processes, ours by uid, that run a config from this pairing directory."""
  found = []
  try:
    entries = os.listdir('/proc')
  except OSError:
    return found
  for name in entries:
    if not name.isdigit() or int(name) == os.getpid():
      continue
    try:
      if os.stat(f'/proc/{name}').st_uid != os.geteuid():
        continue
      with open(f'/proc/{name}/cmdline', 'rb') as stream:
        argv = stream.read().split(b'\0')
    except OSError:
      continue
    for flag, value in zip(argv, argv[1:], strict=False):
      if flag == b'-c':
        config = Path(os.fsdecode(value))
        if config.parent == root and config.name.startswith(CONFIG_PREFIX) and config.name.endswith('.toml'):
          found.append(int(name))
          break
  return found


def _guarded(binary: str, args: list[str]) -> list[str]:
  """Run frpc so the kernel kills it with the supervising thread (see maps/operation_owner.py)."""
  guard = '; '.join(("import ctypes,os,signal,sys", "rc=ctypes.CDLL(None).prctl(1,signal.SIGKILL,0,0,0)",
                     "rc==0 or sys.exit(125)", "os.getppid()==int(sys.argv[1]) or sys.exit(125)",
                     "os.execv(sys.argv[2],sys.argv[2:])"))
  return [sys.executable, '-c', guard, str(os.getpid()), binary, *args]


class _Run:
  def __init__(self, process: subprocess.Popen, config: str, slug: str, started: float, reader: threading.Thread):
    self.process, self.config, self.slug, self.started, self.reader = process, config, slug, started, reader


class TunnelSupervisor:
  def __init__(self, pairing: RemotePairing, *, remote_port: int = 8084, auth_port: int = 8083,
               state: TunnelState = TUNNEL_STATE, tick: float = 1.0, clock: Callable[[], float] = time.monotonic,
               network: Callable[[], tuple[str, str | None, float, dict]] = network_snapshot, backoff_base: float = 1.0,
               paths: Callable[[int], list[str]] = tunnel_paths, request_log: RequestLog | None = None,
               queues: Callable[[int, tuple[int, ...]], tuple[int, int, int] | None] = tunnel_queues,
               scaling: WindowScaling | None = None):
    self.pairing, self.remote_port, self.auth_port = pairing, remote_port, auth_port
    self.state, self.tick, self.clock, self.network, self.backoff_base = state, tick, clock, network, backoff_base
    self.paths, self.request_log, self.queues = paths, request_log, queues
    self.scaling = scaling
    self.reconnect = threading.Event()  # set by the window scaling guard
    self.log = CappedLog(pairing.root / LOG_NAME)
    self.run: _Run | None = None
    self.failures = 0
    self.next_start = 0.0
    self.unreadable_since: float | None = None
    self.stall_since: float | None = None
    self.last_network: tuple[str, str | None] | None = None
    self.last_change = 0.0
    self.busy_seen = state.gateway_busy_count()
    self.busy_logged_at: float | None = None
    self.unavailable_logged = False
    self.redact: tuple[str, ...] = ()
    self.salt = secrets.token_bytes(16)

  # ---- log ------------------------------------------------------------------------------------------
  def _run_tag(self, match: re.Match) -> str:
    return 'run-' + hashlib.sha256(self.salt + match.group(0).encode()).hexdigest()[:6]

  def _clean(self, line: str) -> str:
    line = ANSI.sub('', line).rstrip()
    for secret in self.redact:
      line = line.replace(secret, '<slug>')
    return RUN_ID.sub(self._run_tag, line)

  def event(self, message: str) -> None:
    line = self._clean(f'{_timestamp()} [S] [galaxy/remote_service] {message}')
    self.log.write(line)
    self.state.note(line)

  def _pump(self, stream, pid: int) -> None:
    try:
      for raw in iter(lambda: stream.readline(LOG_LINE_MAX), b''):
        try:
          line = self._clean(raw.decode('utf-8', 'replace'))
          if line:
            self.log.write(line)
            self.state.line(line)
            if LOGIN_OK.search(line):
              self._log_path(pid)
        except Exception:
          pass  # keep draining: a full pipe would block frpc's own logging, reconnects included
    except (OSError, ValueError):
      pass
    finally:
      try:
        stream.close()
      except OSError:
        pass

  def _observe_requests(self) -> None:
    """Once a tick: frpc's socket queues and the request log's per-minute summaries (remote-requests.log)."""
    log = self.request_log
    if log is None:
      return
    try:
      log.set_secrets(self.redact)
      if self.run is not None:
        sample = self.queues(self.run.process.pid, (self.remote_port, self.auth_port))
        if sample is not None:
          log.sample_tunnel(*sample)
      log.tick()
    except Exception:
      pass  # diagnostics only: never delay or restart the route

  def _log_path(self, pid: int) -> None:
    """Say which link the new server connection uses: frp's info lines never do."""
    paths = self.paths(pid)
    self.event('tunnel connection: ' + ('; '.join(paths) if paths else 'not found in /proc'))

  # ---- frpc -----------------------------------------------------------------------------------------
  def _log_level(self) -> str:
    try:
      level = (self.pairing.root / LOG_LEVEL_FILE).read_text(encoding='ascii').strip().lower()
    except (OSError, UnicodeError):
      return 'info'
    return level if level in LOG_LEVELS else 'info'

  def _start(self, slug: str, now: float) -> None:
    binary = frpc_binary()
    if binary is None:
      self.state.set('unavailable')
      if not self.unavailable_logged:
        self.event('no usable frpc binary on this device; remote access stays off')
        self.unavailable_logged = True
      return
    self.unavailable_logged = False
    level = self._log_level()
    config = None
    self.stall_since = None
    self.state.set('starting')
    try:
      fd, config = tempfile.mkstemp(prefix=CONFIG_PREFIX, suffix='.toml', dir=self.pairing.root)
      os.fchmod(fd, 0o600)
      with os.fdopen(fd, 'w', encoding='utf-8') as stream:
        stream.write(self.pairing.frpc_config(slug, self.remote_port, self.auth_port, log_level=level))
      environment = {key: value for key, value in os.environ.items() if key not in PROXY_ENV}
      process = subprocess.Popen(_guarded(binary, ['-c', config]), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, env=environment)
    except BaseException:
      if config is not None:
        Path(config).unlink(missing_ok=True)
      self.state.set('waiting')
      raise
    try:
      reader = threading.Thread(target=self._pump, args=(process.stdout, process.pid), name='galaxy-frpc-log', daemon=True)
      reader.start()
    except BaseException:
      # Never leave an untracked frpc holding the proxies.
      process.kill()
      process.wait(timeout=2)
      Path(config).unlink(missing_ok=True)
      self.state.set('waiting')
      raise
    self.run = _Run(process, config, slug, now, reader)
    version = FRPC_VERSION if binary == bundled_frpc_path() else 'of unknown version'
    self.event(f'started frpc {version} (pid {process.pid}, log level {level})')

  def _stop(self, reason: str) -> None:
    run, self.run = self.run, None
    if run is None:
      return
    process = run.process
    if process.poll() is None:
      process.terminate()
      try:
        process.wait(timeout=STOP_TIMEOUT)
      except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)
    run.reader.join(timeout=1)
    Path(run.config).unlink(missing_ok=True)
    self.event(f'stopped frpc (pid {process.pid}) after {self.clock() - run.started:.0f}s: {reason}')

  def _reap(self, now: float) -> None:
    """frpc exited by itself: say how, and restart it with backoff."""
    run, self.run = self.run, None
    assert run is not None
    uptime = now - run.started
    run.reader.join(timeout=1)
    Path(run.config).unlink(missing_ok=True)
    self.failures = 0 if uptime >= STABLE_RUN else self.failures + 1
    delay = 0.0 if self.failures == 0 else min(BACKOFF_MAX, self.backoff_base * 2 ** min(self.failures - 1, 16))
    self.next_start = now + delay
    self.state.exited(run.process.returncode)
    self.state.restarted()
    self.event(f'frpc exited with code {run.process.returncode} after {uptime:.0f}s; restarting in {delay:.0f}s')

  def _cleanup_stale(self) -> None:
    """Stop any frpc that an earlier Galaxy process left running on this pairing, and its config."""
    stale = _stale_frpc(self.pairing.root)
    if stale:
      self.event(f'stopping {len(stale)} frpc process(es) left by an earlier Galaxy: {stale}')
    for pid in stale:
      try:
        os.kill(pid, signal.SIGTERM)
      except OSError:
        pass
    deadline = time.monotonic() + STOP_TIMEOUT
    while stale and time.monotonic() < deadline:
      time.sleep(0.05)
      stale = [pid for pid in stale if pid in _stale_frpc(self.pairing.root)]
    for pid in stale:
      try:
        os.kill(pid, signal.SIGKILL)
      except OSError:
        pass
    for leftover in self.pairing.root.glob(CONFIG_PREFIX + '*.toml'):
      leftover.unlink(missing_ok=True)

  # ---- loop -----------------------------------------------------------------------------------------
  def _pairing(self, now: float) -> tuple[str | None, str]:
    """The slug to run, or None and why not."""
    record = self.pairing.read()
    if record is not None:
      if self.unreadable_since is not None:
        self.event('pairing is readable again')
      self.unreadable_since = None
      return record['slug'], ''
    if not os.path.lexists(self.pairing.root / RemotePairing.FILE):
      self.unreadable_since = None
      return None, 'pairing removed'
    # Present but unreadable: keep a running frpc for a while rather than lose its server registration.
    if self.unreadable_since is None:
      self.unreadable_since = now
      self.event('pairing is present but unreadable; keeping the current route for now')
    if self.run is not None and now - self.unreadable_since < READ_GRACE:
      return self.run.slug, ''
    return None, 'pairing unreadable'

  def _watch_network(self, now: float) -> bool:
    """Log network moves; True while the device has a route to the internet."""
    link, route, changed, last = self.network()
    current = (link, route)
    if current != self.last_network:
      was = 'start' if self.last_network is None else f'{self.last_network[0] or "unknown"} via {self.last_network[1] or "no route"}'
      self.event(f'network: {link or "unknown"} via {route or "no route"} (was {was})')
      if self.run is None and route is not None and self.last_network is not None and self.last_network[1] is None:
        self.next_start, self.failures = now, 0  # back online: retry at once
      self.last_network = current
    if changed and changed != self.last_change:
      if self.last_change:
        self.event(netwatch_message(last))
        if self.run is None:
          self.next_start, self.failures = now, 0
      self.last_change = changed
    busy = self.state.gateway_busy_count()
    if busy != self.busy_seen and (self.busy_logged_at is None or now - self.busy_logged_at >= 60):
      self.event(f'gateway auth listener was busy and dropped {busy - self.busy_seen} request(s)')
      self.busy_seen, self.busy_logged_at = busy, now
    return route is not None and link != 'none'

  def step(self) -> None:
    now = self.clock()
    slug, reason = self._pairing(now)
    self.redact = tuple({value for value in (slug, self.run.slug if self.run else None) if value})
    self._observe_requests()
    online = self._watch_network(now)
    if self.reconnect.is_set():
      self.reconnect.clear()
      if self.run is not None and self.run.process.poll() is None:
        # The server connection keeps the window it was opened with: only a new one gets the smaller window.
        self._stop('TCP window scaling was turned off; reconnecting')
        self.state.restarted()
        self.next_start, self.failures = now, 0
    if self.run is not None:
      if self.run.process.poll() is not None:
        self._reap(now)
      elif slug != self.run.slug:
        self._stop(reason or 'pairing changed')
        self.state.set('stopped')
        self.next_start, self.failures = now, 0
      elif not online or self.state.online():
        self.stall_since = None
      elif self.stall_since is None:
        self.stall_since = now
      elif now - self.stall_since >= STALL_RESTART:
        # Long enough for the server to have dropped any stale registration, so a new process is safe.
        self._stop(f'online for {STALL_RESTART / 60:.0f} minutes without a working route')
        self.state.restarted()
        self.next_start = now
    if slug is None:
      if self.run is None:
        self.state.set('stopped')
    elif self.run is None and now >= self.next_start:
      self._start(slug, now)

  def _guard_scaling(self, stop: threading.Event) -> None:
    """The probe can take seconds, so it runs beside the supervisor loop."""
    assert self.scaling is not None
    while not stop.wait(self.tick):
      try:
        if self.scaling.update():
          self.event('TCP window scaling is being stripped on this network; turned it off')
          self.reconnect.set()
      except Exception as error:
        self.event(f'window scaling guard error: {error!r}')

  def run_forever(self, stop: threading.Event) -> None:
    guard = None
    if self.scaling is not None:
      guard = threading.Thread(target=self._guard_scaling, args=(stop,), name='galaxy-window-scaling', daemon=True)
      guard.start()
    try:
      try:
        self._cleanup_stale()
      except Exception as error:
        self.event(f'could not clean up stale frpc: {error!r}')
      while not stop.wait(self.tick):
        try:
          self.step()
        except Exception as error:  # never take Galaxy down: it is not restarted, and its absence blocks engagement
          self.event(f'supervisor error: {error!r}')
          self.next_start = max(self.next_start, self.clock() + 5)
    finally:
      try:
        self._stop('Galaxy is stopping')
      finally:
        if guard is not None:
          guard.join(timeout=6)
        self.state.set('stopped')
        self.log.close()


def supervise_tunnel(stop: threading.Event, pairing: RemotePairing, *, remote_port: int = 8084, auth_port: int = 8083,
                     request_log: RequestLog | None = None, scaling: WindowScaling | None = None, interval: float = 1) -> None:
  scaling = scaling if scaling is not None else WindowScaling()
  TunnelSupervisor(pairing, remote_port=remote_port, auth_port=auth_port, request_log=request_log, scaling=scaling,
                   tick=interval).run_forever(stop)
