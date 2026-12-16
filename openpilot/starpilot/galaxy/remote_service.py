"""Supervise the original Galaxy FRPC route only while a private pairing exists.

frpc's console output and the supervisor's own events (starts, exits, network
moves) go to a size-capped, owner-only log beside the pairing, frpc.log and
then frpc.log.1. Both identifiers that grant access are redacted from it: the
pairing slug, and frp's run ID, with which anyone could register work
connections for this device on the shared server and receive its visitors'
requests. A run ID becomes a short tag that is stable only within this Galaxy
process, so a reconnect on the same registration can still be told apart from
a new one. The same lines drive a small status for /api/galaxy/status.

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
"""

from collections import deque
from collections.abc import Callable
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

from openpilot.starpilot.galaxy.remote import RemotePairing
from openpilot.starpilot.galaxy.frpc_asset import FRPC_VERSION, bundled_frpc_path


LOG_NAME = 'frpc.log'
LOG_LEVEL_FILE = 'frpc-log-level'  # optional: "debug" or "trace", read when frpc starts
LOG_LEVELS = ('info', 'debug', 'trace')
LOG_MAX_BYTES = 256 * 1024  # per file, so frpc.log and frpc.log.1 stay within 512 KiB
LOG_LINE_MAX = 2048
TAIL_LINES = 20
CONFIG_PREFIX = '.frpc-'
READ_GRACE = 30.0       # seconds a present but unreadable pairing keeps the running frpc
STABLE_RUN = 60.0       # a run at least this long restarts at once and resets the backoff
BACKOFF_MAX = 60.0
STALL_RESTART = 600.0   # online, yet no working route through frpc for this long
STOP_TIMEOUT = 3.0      # frpc exits at once on SIGTERM over TCP
ROUTE_PROBE = ('1.1.1.1', 7000)  # a UDP connect only chooses a route; nothing is sent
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


def network_snapshot() -> tuple[str, str | None, float]:
  """(netwatch link, local route address, netwatch change time) for the tunnel log."""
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
  return link, route_source(), float(changed)


def _wall() -> float:
  return time.time()  # noqa: TID251 shown to the user as a wall-clock time


def _timestamp() -> str:
  now = _wall()
  return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now)) + f'.{int(now % 1 * 1000):03d}'


class CappedLog:
  """Owner-only append log that keeps one previous file once it reaches its cap."""

  def __init__(self, path: Path, max_bytes: int = LOG_MAX_BYTES):
    self.path = path
    self.max_bytes = max_bytes
    self._lock = threading.Lock()
    self._fd: int | None = None
    self._size = 0

  def _open(self) -> None:
    fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
      info = os.fstat(fd)
      if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError('frpc log is not a private regular file')
      if info.st_mode & 0o077:
        os.fchmod(fd, 0o600)
    except BaseException:
      os.close(fd)
      raise
    self._fd, self._size = fd, info.st_size

  def _close(self) -> None:
    if self._fd is not None:
      try:
        os.close(self._fd)
      except OSError:
        pass
      self._fd = None

  def write(self, line: str) -> None:
    data = line.rstrip('\r\n').encode('utf-8', 'replace')[:LOG_LINE_MAX] + b'\n'
    with self._lock:
      try:
        if self._fd is None:
          self._open()
        if self._size and self._size + len(data) > self.max_bytes:
          self._close()
          os.replace(self.path, self.path.with_name(self.path.name + '.1'))
          self._open()
        assert self._fd is not None
        os.write(self._fd, data)
        self._size += len(data)
      except OSError:
        # A full or read-only /data must never stop the route itself.
        self._close()

  def close(self) -> None:
    with self._lock:
      self._close()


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
               network: Callable[[], tuple[str, str | None, float]] = network_snapshot, backoff_base: float = 1.0):
    self.pairing, self.remote_port, self.auth_port = pairing, remote_port, auth_port
    self.state, self.tick, self.clock, self.network, self.backoff_base = state, tick, clock, network, backoff_base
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

  def _pump(self, stream) -> None:
    try:
      for raw in iter(lambda: stream.readline(LOG_LINE_MAX), b''):
        try:
          line = self._clean(raw.decode('utf-8', 'replace'))
          if line:
            self.log.write(line)
            self.state.line(line)
        except Exception:
          pass  # keep draining: a full pipe would block frpc's own logging, reconnects included
    except (OSError, ValueError):
      pass
    finally:
      try:
        stream.close()
      except OSError:
        pass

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
      reader = threading.Thread(target=self._pump, args=(process.stdout,), name='galaxy-frpc-log', daemon=True)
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
    link, route, changed = self.network()
    current = (link, route)
    if current != self.last_network:
      was = 'start' if self.last_network is None else f'{self.last_network[0] or "unknown"} via {self.last_network[1] or "no route"}'
      self.event(f'network: {link or "unknown"} via {route or "no route"} (was {was})')
      if self.run is None and route is not None and self.last_network is not None and self.last_network[1] is None:
        self.next_start, self.failures = now, 0  # back online: retry at once
      self.last_network = current
    if changed and changed != self.last_change:
      if self.last_change:
        self.event('netwatchd closed connections left on the old network')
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
    online = self._watch_network(now)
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

  def run_forever(self, stop: threading.Event) -> None:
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
        self.state.set('stopped')
        self.log.close()


def supervise_tunnel(stop: threading.Event, pairing: RemotePairing, *, remote_port: int = 8084, auth_port: int = 8083) -> None:
  TunnelSupervisor(pairing, remote_port=remote_port, auth_port=auth_port).run_forever(stop)
