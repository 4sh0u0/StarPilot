"""Per-request outcome log for Galaxy's remote listeners.

The frpc route (8084 for Galaxy, 8083 for the gateway's auth calls) and the
optional cloudflared listener (8085) write one owner-only, size-capped file
beside the pairing: remote-requests.log, then remote-requests.log.1, next to
frpc.log and with its timestamps, so the three can be read side by side.

Each request ends in one outcome: ok, http_4xx or http_5xx (Galaxy answered),
busy_conn or busy_active (no connection or request slot in time), draining,
read_timeout or write_timeout (before or after the response started),
client_gone (the proxy closed the connection; status "-" means before the
response started), exception, or no_response. Only failures, slow requests
(t >= 1 s or wait >= 250 ms) and big responses (>= 256 KiB) get a line of
their own, at most 40 at once and 10 a minute after that; everything else is
counted into one [SUM] line per listener and minute. A file named
remote-requests-level containing "all" beside the log records every request.

  2026-12-17 10:00:01.234 [R] galaxy c41#3 p=51234 idle=3950 POST /api/settings/confirm - busy_active in=212 out=0/- wait=4001 h=0 w=0
    t=4002 q=0 act=8/8 conn=19/32

c<connection>#<request on it>, idle: ms the connection waited for this request,
p: frpc's local port (on the connection's first line, to match frpc's debug
log), in: request body bytes, out: body bytes written / declared, wait: ms for
a request slot and, on a connection's first request, its connection slot, h:
handler ms, w: socket write ms, t: total ms from the first byte, plus that wait
for a connection slot, q: bytes the proxy (frpc or cloudflared) has not read
yet, act/conn: request and connection slots in use.

The gateway auth listener ("auth", one request per connection) says why it
refused a call (reason=mismatch, len, nopair, chunked, read, path, no_dongle)
and never what it was sent. Each minute also gets an frpc [SUM] line from the
tunnel supervisor's per-second /proc readings when there was traffic or a
backlog: tunnel_txq_max, the most bytes frpc's server connection held unsent
or unacknowledged (an uplink backlog delays every stream and the keepalive
pings behind it), tunnel_txq_busy, the seconds with at least 64 KiB of it, and
local_rxq_max, the most bytes frpc had not yet read from a local listener.

Privacy: no cookie, Host (it carries the slug), Authorization, query string,
body, address or exception message is ever written. A route keeps only
lowercase words under /api and plain file names elsewhere: the slug prefix,
asset revisions, ids, map tile coordinates and file names under /api become
":" or "~". The current slug is also replaced as a last resort before a line
reaches the disk. The user agent is only counted as a coarse kind per minute.
"""

from collections import Counter
from collections.abc import Callable
import fcntl
import io
import math
import os
from pathlib import Path
import re
import select
import socket
import struct
import termios
import threading
import time
import traceback
from urllib.parse import urlsplit

from openpilot.starpilot.galaxy.capped_log import CappedLog, _timestamp

LOG_NAME = 'remote-requests.log'
LEVEL_FILE = 'remote-requests-level'  # optional: "all" logs every request; read at most every LEVEL_REFRESH seconds
LEVEL_REFRESH = 10.0
LINE_MAX = 300
SUMMARY_MAX = 600
SLOW_MS = 1000
SLOW_WAIT_MS = 250
BIG_BYTES = 256 * 1024
LATE_REUSE_MS = 3000  # reuses this long after the previous request raced the old 4 s keep-alive close
TUNNEL_BUSY_BYTES = 64 * 1024  # a server-connection backlog at least this big makes a congested second
QUEUE_NOTE_BYTES = 4096  # smaller frpc queue peaks alone do not make an frpc summary line
DURATION_SAMPLES = 4096

SLUG = re.compile(r'[A-Za-z0-9]{16}\Z')
API_SEGMENT = re.compile(r'[a-z][a-z_-]{0,39}\Z')
STATIC_SEGMENT = re.compile(r'[A-Za-z0-9_.-]{1,64}\Z')
METHOD = re.compile(r'[A-Z]{1,8}\Z')
AUTH_REJECTS = ('mismatch', 'len', 'nopair', 'chunked', 'read', 'path')


def route_name(target: str) -> str:
  """A request target reduced to its route: no slug, query, ids, coordinates or file names under /api."""
  try:
    path = urlsplit(target or '').path
  except ValueError:
    return '?'
  parts = [part for part in path.split('/') if part]
  if parts and SLUG.fullmatch(parts[0]):
    parts = parts[1:]
  api = parts[:1] == ['api']
  named = []
  for index, part in enumerate(parts[:8]):
    if index == 1 and parts[0] == '_assets':
      named.append('~')
    elif not SLUG.fullmatch(part) and (API_SEGMENT if api else STATIC_SEGMENT).fullmatch(part):
      named.append(part)
    else:
      named.append(':')
  return ('/' + '/'.join(named))[:96]


def ua_class(agent: str | None) -> str:
  """Only whether the visitor used an app's web view or a browser, and on what."""
  if not agent:
    return 'other'
  if 'Android' in agent:
    return 'android-wv' if '; wv)' in agent else 'android'
  if any(device in agent for device in ('iPhone', 'iPad', 'iPod')):
    # WKWebView leaves out the Safari token that Safari and the other iOS browsers send.
    return 'ios' if 'Safari/' in agent else 'ios-wv'
  if any(system in agent for system in ('Windows', 'Macintosh', 'X11', 'CrOS', 'Linux')):
    return 'desktop'
  return 'other'


def parse_request_line(data: bytes) -> tuple[str, str]:
  """Method and route from the start of a request, if its whole target is there."""
  words = data.split(b'\n', 1)[0].rstrip(b'\r').split(b' ')
  # Without the version after it, the target may be cut short, slug and all.
  if len(words) < 3:
    return '-', '?'
  method = words[0].decode('ascii', 'replace')
  return (method if METHOD.fullmatch(method) else '?'), route_name(words[1].decode('ascii', 'replace'))


def peek_request(sock) -> tuple[str, str]:
  """Method and route of a request still waiting in a socket, without reading it or blocking."""
  try:
    poller = select.poll()
    poller.register(sock, select.POLLIN)
    if not poller.poll(0):
      return '-', '?'
    data = sock.recv(512, socket.MSG_PEEK | socket.MSG_DONTWAIT)
  except (OSError, ValueError):
    return '-', '?'
  return parse_request_line(data)


def content_length(headers) -> int | None:
  try:
    return int(headers.get('Content-Length', ''))
  except (TypeError, ValueError):
    return None


def peer_port(address) -> int | None:
  try:
    port = address[1]
  except (IndexError, KeyError, TypeError):
    return None
  return port if isinstance(port, int) else None


def outq(sock) -> int | None:
  """Bytes a socket still holds for its peer (frpc) to read."""
  try:
    return struct.unpack('i', fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b'\0\0\0\0'))[0]
  except (OSError, ValueError, AttributeError):
    return None


def error_location(error: BaseException) -> str:
  """An exception's type and where it was raised; never its message, which may hold a path or token."""
  frames = traceback.extract_tb(error.__traceback__)
  if not frames:
    return type(error).__name__
  frame = frames[-1]
  return f'{type(error).__name__}@{os.path.basename(frame.filename)}:{frame.name}:{frame.lineno}'


def _size(count: int) -> str:
  if count >= 1 << 20:
    return f'{count / (1 << 20):.1f}MB'
  if count >= 1 << 10:
    return f'{count / (1 << 10):.0f}KB'
  return f'{count}B'


def _percentile(ordered: list[float], fraction: float) -> float:
  return ordered[max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))] if ordered else 0.0


def _fields(head: str, **values) -> str:
  return ' '.join([head, *(f'{key}={value}' for key, value in values.items())])


class Record:
  """One request on a remote listener, from its first byte to its outcome."""

  __slots__ = ('listener', 'conn', 'n', 'idle_ms', 'peer_port', 'started', 'admitted', 'method', 'route', 'length', 'ua',
               'status', 'expect', 'out', 'head', 'wait_ms', 'w_ms', 'q', 'act', 'conns', 'max_act', 'max_conns', 'outcome',
               'error', 'timeout', 'reason', 'logged')

  def __init__(self, listener: str, conn: int, n: int, idle_ms: float | None, peer_port: int | None, started: float):
    self.listener, self.conn, self.n, self.idle_ms, self.peer_port, self.started = listener, conn, n, idle_ms, peer_port, started
    self.admitted: float | None = None
    self.method, self.route = '-', '?'
    self.length: int | None = None
    self.ua: str | None = None
    self.status: int | None = None
    self.expect: str | None = None
    self.out = 0
    self.head: int | None = None
    self.wait_ms = 0.0
    self.w_ms = 0.0
    self.q: int | None = None
    self.act: int | None = None
    self.conns: int | None = None
    self.max_act: int | None = None
    self.max_conns: int | None = None
    self.outcome: str | None = None
    self.error: str | None = None
    self.timeout = False
    self.reason: str | None = None
    self.logged = False

  @property
  def body(self) -> int:
    return self.out - self.head if self.head is not None else 0


def classify(record: Record) -> str:
  if record.outcome is not None:
    return record.outcome
  if record.timeout:
    return 'write_timeout' if record.status is not None else 'read_timeout'
  if record.status is None:
    return 'no_response'
  return 'http_5xx' if record.status >= 500 else 'http_4xx' if record.status >= 400 else 'ok'


class CountingWriter(io.BufferedIOBase):
  """A handler's wfile that counts what reaches the socket, and how long the socket takes to take it."""

  def __init__(self, inner, handler):
    super().__init__()
    self._inner, self._handler = inner, handler

  def writable(self) -> bool:
    return True

  def write(self, data) -> int:
    record = getattr(self._handler, 'request_record', None)
    if record is None:
      return self._inner.write(data)
    started = time.monotonic()
    try:
      written = self._inner.write(data)
      record.out += memoryview(data).nbytes
      return written
    finally:
      record.w_ms += (time.monotonic() - started) * 1000

  def flush(self) -> None:
    self._inner.flush()

  def fileno(self) -> int:
    return self._inner.fileno()

  def close(self) -> None:
    if self.closed:
      return
    try:
      super().close()  # flushes, through to the socket writer
    finally:
      self._inner.close()


class _Window:
  def __init__(self):
    self.requests = 0
    self.outcomes: Counter[str] = Counter()
    self.counts: Counter[str] = Counter()
    self.reasons: Counter[str] = Counter()
    self.ua: Counter[str] = Counter()
    self.durations: list[float] = []
    self.slowest = (-1.0, '')
    self.out = 0
    self.reuse_max = 0
    self.max_act = 0
    self.max_conn = 0
    self.max_q = 0

  def active(self) -> bool:
    return bool(self.requests or self.counts)


class RequestLog:
  """Thread-safe outcome counter and line writer shared by the remote listeners and the tunnel supervisor."""

  def __init__(self, path: Path, *, clock: Callable[[], float] = time.monotonic, slow_ms: float = SLOW_MS, big_bytes: int = BIG_BYTES,
               burst: int = 40, per_minute: float = 10, window: float = 60.0, writer: CappedLog | None = None):
    self.path = path
    self.clock, self.slow_ms, self.big_bytes, self.burst, self.per_minute, self.window = clock, slow_ms, big_bytes, burst, per_minute, window
    self._writer = writer if writer is not None else CappedLog(path)
    self._lock = threading.Lock()
    self._connections = 0
    self._windows: dict[str, _Window] = {}
    self._window_start = clock()
    self._tokens = float(burst)
    self._tokens_at = self._window_start
    self._level_all = False
    self._level_read: float | None = None
    self._secrets: tuple[str, ...] = ()
    self._tunnel = self._fresh_tunnel()

  @staticmethod
  def _fresh_tunnel() -> dict[str, int]:
    return {'samples': 0, 'txq_max': 0, 'txq_busy': 0, 'rxq_max': 0, 'conns_max': 0}

  # ---- what the listeners call ----------------------------------------------------------------------
  def next_conn(self) -> int:
    with self._lock:
      self._connections += 1
      return self._connections

  def begin(self, listener: str, conn: int, n: int, idle_ms: float | None, peer_port: int | None = None, *,
            started: float | None = None) -> Record:
    return Record(listener, conn, n, idle_ms, peer_port, self.clock() if started is None else started)

  def count(self, listener: str, key: str, amount: int = 1) -> None:
    with self._lock:
      self._windows.setdefault(listener, _Window()).counts[key] += amount

  def error(self, listener: str, error: BaseException) -> None:
    """An exception outside any request this log followed (a handler's setup or finish)."""
    record = self.begin(listener, 0, 0, None)
    record.outcome, record.error = 'exception', error_location(error)
    self.finish(record)

  def finish(self, record: Record) -> None:
    now = self.clock()
    self._maybe_flush(now)  # a finished minute is summed up before this request counts toward the next
    total = max(0.0, (now - record.started) * 1000)
    handler = max(0.0, (now - record.admitted) * 1000 - record.w_ms) if record.admitted is not None else 0.0
    outcome = classify(record)
    slow = outcome == 'ok' and (total >= self.slow_ms or record.wait_ms >= SLOW_WAIT_MS)
    big = outcome == 'ok' and record.body >= self.big_bytes
    everything = self.level() == 'all'
    with self._lock:
      window = self._windows.setdefault(record.listener, _Window())
      window.requests += 1
      window.outcomes[outcome] += 1
      if slow:
        window.outcomes['slow'] += 1
      if big:
        window.outcomes['big'] += 1
      if record.reason:
        window.reasons[record.reason] += 1
      if record.ua:
        window.ua[record.ua] += 1
      if len(window.durations) < DURATION_SAMPLES:
        window.durations.append(total)
      if total > window.slowest[0]:
        window.slowest = (total, record.route)
      window.out += record.body
      window.reuse_max = max(window.reuse_max, record.n)
      if record.n > 1 and record.idle_ms is not None and record.idle_ms >= LATE_REUSE_MS:
        window.counts['late_reuse'] += 1
      window.max_act = max(window.max_act, record.act or 0)
      window.max_conn = max(window.max_conn, record.conns or 0)
      window.max_q = max(window.max_q, record.q or 0)
      write = everything or outcome != 'ok' or slow or big
      if write and not everything and not self._take_token(now):
        window.counts['suppressed'] += 1
        write = False
    if write:
      record.logged = True
      label = outcome if outcome != 'ok' or not (slow or big) else '+'.join(name for name, on in (('slow', slow), ('big', big)) if on)
      self._write('[R] ' + self._line(record, label, total, handler), LINE_MAX)

  def sample_tunnel(self, txq: int, rxq: int, local_connections: int) -> None:
    """One per-second reading of frpc's sockets: its server connection's unsent or unacknowledged bytes, and
    the most it has not yet read from a local listener."""
    with self._lock:
      tunnel = self._tunnel
      tunnel['samples'] += 1
      tunnel['txq_max'] = max(tunnel['txq_max'], txq)
      tunnel['txq_busy'] += txq >= TUNNEL_BUSY_BYTES
      tunnel['rxq_max'] = max(tunnel['rxq_max'], rxq)
      tunnel['conns_max'] = max(tunnel['conns_max'], local_connections)

  def set_secrets(self, secrets) -> None:
    self._secrets = tuple(secret for secret in secrets if secret)

  def tick(self) -> None:
    self._maybe_flush(self.clock())

  def level(self) -> str:
    now = self.clock()
    if self._level_read is None or now - self._level_read >= LEVEL_REFRESH:
      self._level_read = now
      try:
        fd = os.open(self.path.with_name(LEVEL_FILE), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
          text = os.read(fd, 16).decode('ascii')
        finally:
          os.close(fd)
      except (OSError, UnicodeError):
        text = ''
      self._level_all = text.strip().lower() == 'all'
    return 'all' if self._level_all else 'failures'

  def close(self) -> None:
    self._flush(self.clock())
    self._writer.close()

  # ---- lines ----------------------------------------------------------------------------------------
  def _take_token(self, now: float) -> bool:
    self._tokens = min(float(self.burst), self._tokens + max(0.0, now - self._tokens_at) * self.per_minute / 60.0)
    self._tokens_at = now
    if self._tokens < 1:
      return False
    self._tokens -= 1
    return True

  @staticmethod
  def _line(record: Record, label: str, total: float, handler: float) -> str:
    parts = [record.listener, f'c{record.conn}#{record.n}']
    if record.peer_port is not None:
      parts.append(f'p={record.peer_port}')
    if record.idle_ms is not None:
      parts.append(f'idle={record.idle_ms:.0f}')
    parts += [record.method, record.route, str(record.status) if record.status is not None else '-', label]
    if record.reason:
      parts.append(f'reason={record.reason}')
    parts.append(f'in={record.length if record.length is not None else "-"}')
    if record.listener == 'auth':
      parts.append(f't={total:.0f}')
    else:
      parts += [f'out={record.body}/{record.expect if record.expect is not None else "-"}', f'wait={record.wait_ms:.0f}',
                f'h={handler:.0f}', f'w={record.w_ms:.0f}', f't={total:.0f}', f'q={record.q if record.q is not None else "-"}']
      if record.act is not None:
        parts.append(f'act={record.act}/{record.max_act if record.max_act is not None else "-"}')
      if record.conns is not None:
        parts.append(f'conn={record.conns}/{record.max_conns if record.max_conns is not None else "-"}')
    if record.error:
      parts.append(f'err={record.error}')
    return ' '.join(parts)

  def _write(self, text: str, limit: int) -> None:
    line = f'{_timestamp()} {text}'
    for secret in self._secrets:
      line = line.replace(secret, '<slug>')
    self._writer.write(line[:limit])

  def _maybe_flush(self, now: float) -> None:
    if now - self._window_start >= self.window:
      self._flush(now, force=False)

  def _flush(self, now: float, *, force: bool = True) -> None:
    with self._lock:
      seconds = max(0.0, now - self._window_start)
      if not force and seconds < self.window:
        return  # another thread summed this minute up first
      windows, self._windows = self._windows, {}
      tunnel, self._tunnel = self._tunnel, self._fresh_tunnel()
      self._window_start = now
    lines = [self._summary(listener, window, seconds) for listener, window in sorted(windows.items()) if window.active()]
    queues = tunnel['txq_max'] >= QUEUE_NOTE_BYTES or tunnel['rxq_max'] >= QUEUE_NOTE_BYTES
    if tunnel['samples'] and (lines or queues):
      lines.append(_fields(f'frpc {seconds:.0f}s', samples=tunnel['samples'], tunnel_txq_max=tunnel['txq_max'],
                           tunnel_txq_busy=f'{tunnel["txq_busy"]}s', local_rxq_max=tunnel['rxq_max'], local_conns_max=tunnel['conns_max']))
    for line in lines:
      self._write('[SUM] ' + line, SUMMARY_MAX)

  @staticmethod
  def _summary(listener: str, window: _Window, seconds: float) -> str:
    ordered = sorted(window.durations)
    outcomes, counts, reasons = window.outcomes, window.counts, window.reasons
    timing = {'p50': f'{_percentile(ordered, .5):.0f}', 'p95': f'{_percentile(ordered, .95):.0f}', 'max': f'{ordered[-1] if ordered else 0:.0f}'}
    head = f'{listener} {seconds:.0f}s'
    if listener == 'auth':
      rejects = ','.join(f'{reason}={reasons[reason]}' for reason in AUTH_REJECTS)
      return _fields(f'{head} req={window.requests} login_ok={reasons["login_ok"]} verify_ok={reasons["verify_ok"]} reject({rejects})',
                     no_dongle=reasons['no_dongle'], busy=outcomes['busy'], read_to=outcomes['read_timeout'], gone=outcomes['client_gone'],
                     exc=outcomes['exception'], noresp=outcomes['no_response'], **timing, suppressed=counts['suppressed'])
    agents = ','.join(f'{kind}:{count}' for kind, count in window.ua.most_common()) or '-'
    return _fields(head, req=window.requests, ok=outcomes['ok'], slow=outcomes['slow'], big=outcomes['big'], busy_active=outcomes['busy_active'],
                   busy_conn=outcomes['busy_conn'], draining=outcomes['draining'], read_to=outcomes['read_timeout'],
                   write_to=outcomes['write_timeout'], gone=outcomes['client_gone'], exc=outcomes['exception'], noresp=outcomes['no_response'],
                   http4=outcomes['http_4xx'], http5=outcomes['http_5xx'], **timing, slowest=window.slowest[1] or '-', out=_size(window.out),
                   conns=counts['conns'], reuse_max=window.reuse_max, late_reuse=counts['late_reuse'], idle_to=counts['idle_to'],
                   peer_close=counts['peer_close'], evicted=counts['evicted'], max_act=window.max_act, max_conn=window.max_conn,
                   max_q=window.max_q, ua=agents, suppressed=counts['suppressed'])
