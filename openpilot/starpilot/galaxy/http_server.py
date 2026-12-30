"""Bounded Galaxy HTTP connections and shared-source shutdown."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from functools import lru_cache
import gzip
import hashlib
from ipaddress import IPv4Address, ip_address, ip_network
import json
import mimetypes
from pathlib import Path
import select
import socket
import sys
import threading
import time
from urllib.parse import urlsplit

from openpilot.starpilot.galaxy.request_log import (CountingWriter, Record, RequestLog, content_length, error_location, outq,
                                                    parse_request_line, peek_request, peer_port, route_name, ua_class)

# Keep-alive waits on the remote listeners outlast their proxy's own idle limit, so that the proxy, not Galaxy, closes
# an idle connection. Otherwise a request it sends on a connection Galaxy is closing at that moment fails: frps answers
# 404 and cloudflared 502, and neither retries a POST. The two clocks do not start together: Galaxy's starts once a
# response is in its socket, the proxy's (Go's http.Transport) only once it has read that response to the end, which
# behind a congested uplink can take many seconds. The margin is a whole minute so that it covers such a response too.
REMOTE_IDLE_TIMEOUT = 120.0  # frps 0.67 keeps an idle connection 60 s (vhost http.Transport, not configurable)
TUNNEL_IDLE_TIMEOUT = 150.0  # cloudflared's originRequest keepAliveTimeout defaults to 90 s
# How a keep-alive wait ended, as counted in remote-requests.log.
IDLE_ENDS = {'closed': 'peer_close', 'timeout': 'idle_to', 'evicted': 'evicted', 'draining': 'idle_drained'}
_logged = threading.local()  # the exception a handler already logged, so handle_error does not log it twice
_admission = threading.local()  # how long this connection's thread waited for its connection slot, for its first request


@dataclass(frozen=True)
class ReverseProxy:
  peer: str
  origin: str

  @classmethod
  def validated(cls, peer, origin):
    try:
      address = ip_address(peer)
      url = urlsplit(origin)
      if (address.is_unspecified or not url.hostname or url.scheme != 'https' or url.username is not None or
          url.password is not None or url.path or url.query or url.fragment or
          origin != f'https://{url.netloc}' or url.port == 0):
        raise ValueError
    except ValueError as error:
      raise ValueError('Enter a literal proxy IP address and an HTTPS origin without a path or trailing slash') from error
    return cls(str(address), origin)

  def matches_peer(self, peer):
    try:
      return ip_address(peer) == ip_address(self.peer)
    except ValueError:
      return False

  def allows(self, peer, host, origin, *, mutation=False):
    return (self.matches_peer(peer) and host == urlsplit(self.origin).netloc and
            (origin == self.origin or origin is None and not mutation))


class _LocalHTTPServer(ThreadingHTTPServer):
  """Bound idle browser connections without blocking other local requests."""

  MAX_CONNECTIONS = 32  # open sockets, one thread each
  MAX_ACTIVE_REQUESTS = 8  # requests being handled; idle keep-alive sockets don't count
  # comma's own services call back over loopback while a browser request waits on them.
  LOOPBACK_CONNECTIONS = 4
  REQUEST_TIMEOUT = 4.0  # each read or write within a request
  # Bursts of page assets, and frpc/cloudflared opening many loopback connections at once: the default backlog of 5
  # drops SYNs (+1-3 s).
  request_queue_size = 128
  # How long a keep-alive connection waits for its next request; None keeps REQUEST_TIMEOUT (local listener).
  # A longer wait holds a connection slot and thread, so it shrinks back to REQUEST_TIMEOUT while a new connection
  # waits for a slot (_acquire_giving_way).
  idle_timeout: float | None = None
  # Remote listeners only: where each request's outcome goes (request_log.py), and their name in it.
  request_log: RequestLog | None = None
  listener_name = 'galaxy'

  def __init__(self, *args, **kwargs):
    self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
    self._loopback_slots = threading.BoundedSemaphore(self.LOOPBACK_CONNECTIONS)
    self._active = threading.BoundedSemaphore(self.MAX_ACTIVE_REQUESTS)
    self._draining = False
    self._idle_lock = threading.Lock()
    self._idle: dict[socket.socket, float] = {}  # connections waiting for their next request: since when, oldest first
    self._idle_closed = False
    self._slot_waiters = 0  # new connections waiting for a connection slot (under _idle_lock)
    self._usage_lock = threading.Lock()
    self._in_use = {'act': 0, 'conn': 0}  # counted here: a semaphore's own count is private
    super().__init__(*args, **kwargs)

  def _use(self, key: str, change: int) -> None:
    with self._usage_lock:
      self._in_use[key] += change

  def usage(self) -> tuple[int, int]:
    """Request slots and connection slots in use now."""
    with self._usage_lock:
      return self._in_use['act'], self._in_use['conn']

  def get_request(self):
    request, address = super().get_request()
    request.settimeout(self.REQUEST_TIMEOUT)
    return request, address

  def loopback(self, request) -> bool:
    if getattr(self, 'remote_transport', False) or getattr(self, 'tunnel_transport', False):
      return False
    try:
      return request.getpeername()[0] == request.getsockname()[0] == '127.0.0.1'
    except (OSError, IndexError, TypeError):
      return False

  def _admit(self, request) -> threading.BoundedSemaphore | None:
    """The pool this request got a slot from; loopback overflows into its reserve instead of waiting."""
    if self._draining:
      return None
    if self.loopback(request):
      if self._slots.acquire(blocking=False):
        return self._slots
      return self._loopback_slots if self._loopback_slots.acquire(timeout=self.REQUEST_TIMEOUT) else None
    if self.idle_timeout is not None:
      return self._slots if self._acquire_giving_way() else None
    return self._slots if self._slots.acquire(timeout=self.REQUEST_TIMEOUT) else None

  def _acquire_giving_way(self) -> bool:
    """A connection slot within REQUEST_TIMEOUT, as on the local listener, whose idle connections would close by then.

    While a new connection waits for one, keep-alive waits shrink back to that REQUEST_TIMEOUT: connections idle that
    long end now, the others when they reach it (_wait_idle). A younger one never ends early: the proxy reuses its
    most recent idle connection first, and in a burst every idle one is recent, while the request still has a trip
    through the tunnel to make; ended under it, the request fails, and a POST is not retried. The single wait below
    keeps the semaphore's first-come order among waiting connections.
    """
    if self._slots.acquire(blocking=False):
      return True
    with self._idle_lock:
      self._slot_waiters += 1  # before looking for idle connections, so none reaches REQUEST_TIMEOUT unseen
    try:
      self._evict_idle(self.REQUEST_TIMEOUT)
      return self._slots.acquire(timeout=self.REQUEST_TIMEOUT)
    finally:
      with self._idle_lock:
        self._slot_waiters -= 1

  def await_request(self, connection, rfile) -> str:
    """Wait for a connection's next request: 'ready', or why it ends ('closed', 'timeout', 'evicted', 'draining')."""
    if self.idle_timeout is None:
      try:
        return 'ready' if rfile.peek(1) else 'closed'
      except TimeoutError:
        return 'timeout'
    with self._idle_lock:
      if self._idle_closed:
        return 'draining'
      self._idle[connection] = time.monotonic()
    ended = 'timeout'
    try:
      ended = self._wait_idle(connection, rfile, self.idle_timeout)
    except TimeoutError:
      pass
    finally:
      with self._idle_lock:
        evicted = self._idle.pop(connection, None) is None
      if not evicted:
        connection.settimeout(self.REQUEST_TIMEOUT)  # reading and answering the request stay bounded
    if evicted:
      return 'draining' if self._idle_closed else 'evicted'
    return ended

  def _wait_idle(self, connection, rfile, idle_timeout: float) -> str:
    """'ready', 'closed' or 'timeout'. Once idle for REQUEST_TIMEOUT, the connection gives way to a new one waiting
    for a slot by leaving the idle registry, which await_request reports as 'evicted'."""
    # A request already buffered or arrived, without waiting (b'' here also means nothing has arrived yet). After a
    # timeout a socket's file refuses to read, so the waits below poll the socket itself.
    connection.settimeout(0.0)
    if rfile.peek(1):
      return 'ready'
    poller = select.poll()
    poller.register(connection, select.POLLIN)
    first = min(self.REQUEST_TIMEOUT, idle_timeout)
    if not poller.poll(first * 1000):
      with self._idle_lock:
        if self._slot_waiters:
          self._idle.pop(connection, None)
          return 'evicted'
      # From here on only a new connection's _evict_idle can end the wait early.
      if not poller.poll((idle_timeout - first) * 1000):
        return 'timeout'
    connection.settimeout(self.REQUEST_TIMEOUT)
    return 'ready' if rfile.peek(1) else 'closed'

  def _evict_idle(self, min_idle: float = 0.0) -> int:
    """End the keep-alive connections idle for ``min_idle`` seconds; their threads then release their slots."""
    with self._idle_lock:
      cutoff = time.monotonic() - min_idle
      victims = [connection for connection, since in self._idle.items() if since <= cutoff]
      for connection in victims:
        del self._idle[connection]
        # Under the lock: the waiting thread cannot close (and the kernel reuse) this socket before the shutdown.
        try:
          connection.shutdown(socket.SHUT_RDWR)
        except OSError:
          pass
    return len(victims)

  def _retire_idle(self) -> None:
    """Stop keep-alive waits: idle connections close now, and busy ones once their request ends."""
    with self._idle_lock:
      self._idle_closed = True
    self._evict_idle()

  def process_request_thread(self, request, client_address):
    # Wait on the request's own thread so a full browser pool never blocks accepting.
    started = self.request_log.clock() if self.request_log is not None else 0.0
    slots = self._admit(request)
    if slots is None:
      self._turned_away(request, client_address, started, 'draining' if self._draining else 'busy_conn')
      self.shutdown_request(request)
      return
    if self.request_log is not None:
      _admission.queued_ms = (self.request_log.clock() - started) * 1000  # the handler runs on this thread
    self._use('conn', 1)
    try:
      if self._draining:
        self._turned_away(request, client_address, started, 'draining')
        self.shutdown_request(request)
      else:
        super().process_request_thread(request, client_address)
    finally:
      self._use('conn', -1)
      slots.release()

  def _turned_away(self, request, client_address, started: float, outcome: str) -> None:
    """Log a connection closed before any handler saw it; its request is peeked, never read."""
    log = self.request_log
    if log is None:
      return
    record = log.begin(self.listener_name, log.next_conn(), 1, None, peer_port(client_address), started=started)
    record.method, record.route = peek_request(request)
    record.outcome = outcome
    record.wait_ms = (log.clock() - started) * 1000
    record.act, record.conns = self.usage()
    record.max_act, record.max_conns = self.MAX_ACTIVE_REQUESTS, self.MAX_CONNECTIONS
    log.finish(record)

  def handle_error(self, request, client_address):
    log = self.request_log
    if log is not None:
      error = sys.exc_info()[1]
      if error is not None and error is not getattr(_logged, 'error', None):
        log.error(self.listener_name, error)
      _logged.error = None
    super().handle_error(request, client_address)  # the traceback still goes to stderr

  @contextmanager
  def request_slot(self, request):
    """Held while one request is handled; loopback skips it because it serves browser requests in flight."""
    if self._draining:
      yield False
      return
    if self.loopback(request):
      yield True
      return
    admitted = self._active.acquire(timeout=self.REQUEST_TIMEOUT)
    if admitted:
      self._use('act', 1)
    try:
      yield admitted
    finally:
      if admitted:
        self._use('act', -1)
        self._active.release()

  def drain_requests(self, timeout: float) -> bool:
    """Wait for accepted requests before closing their shared data sources."""
    self._draining = True
    self._retire_idle()  # a remote listener's long keep-alive wait must not hold the drain
    deadline = time.monotonic() + timeout
    acquired: list[threading.BoundedSemaphore] = []
    try:
      for slots, count in ((self._slots, self.MAX_CONNECTIONS), (self._loopback_slots, self.LOOPBACK_CONNECTIONS)):
        for _ in range(count):
          if not slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
          acquired.append(slots)
      return True
    finally:
      for slots in acquired:
        slots.release()

  def service_actions(self):
    super().service_actions()
    maintain = getattr(self, 'maintain_starport', None)
    if maintain is not None:
      try:
        maintain()
      except Exception:
        pass  # Optional housekeeping must never stop serve_forever.

  def server_close(self, *, close_sources: bool = True):
    # ThreadingMixIn joins its handler threads; idle keep-alive connections must not hold that for a whole wait.
    self._retire_idle()
    if not close_sources:
      # Managed shutdown can abandon a stuck daemon request. Its readers must
      # remain alive until that process exits; only retire the listening socket.
      media = getattr(self, 'recording_media_source', None)
      if media is not None:
        media.stop_child()
      super().server_close()
      return
    # Always close every owned source, even if another cleanup raises. The
    # owned sources must retire before their supporting readers.
    with ExitStack() as cleanup:
      cleanup.callback(super().server_close)
      media = getattr(self, 'recording_media_source', None)
      if media is not None:
        cleanup.callback(media.close)
      for name in ('weather_source', 'map_source', 'settings_source', 'vehicle_selection_source', 'toyota_tools_source', 'model_source', 'plots_source',
                   'bluetooth_authority', 'bluetooth_source', 'model_manager_source', 'model_authority', 'layout_authority', 'favorites_source',
                   'sound_authority', 'sound_source', 'software_operations_source', 'drive_stats_authority', 'drive_stats_source',
                   'pairing_authority', 'evidence_source', 'device_state_source', 'navigation_source', 'drive_physical_source', 'notification_source',
                   'starport_setup_source', 'replay_channel_source', 'live_camera_source', 'bluetooth_pan_source'):
        close = getattr(getattr(self, name, None), 'close', None)
        if callable(close):
          cleanup.callback(close)


LOCAL_NETWORKS = tuple(ip_network(network) for network in ('127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '169.254.0.0/16'))


def direct_local_connection(peer: str, destination: str, headers) -> bool:
  """Passwordless access is limited to direct local sockets, never forwarded requests."""
  proxy_headers = {'forwarded', 'via', 'x-real-ip', 'x-client-ip', 'x-original-forwarded-for', 'cf-connecting-ip', 'true-client-ip'}
  if any(name.lower() in proxy_headers or name.lower().startswith('x-forwarded-') for name in headers):
    return False
  try:
    return all(isinstance(address, IPv4Address) and any(address in network for network in LOCAL_NETWORKS)
               for address in (ip_address(peer), ip_address(destination)))
  except ValueError:
    return False


def install_origin_allowed(peer: str, destination: str, headers, remote_transport: bool = False) -> bool:
  """Large installs are for the tunnel or a real LAN/hotspot client, never the phone Bluetooth bridge (loopback)."""
  if remote_transport:
    return True
  try:
    return not ip_address(peer).is_loopback and direct_local_connection(peer, destination, headers)
  except ValueError:
    return False


def dns_authority_name(host: str, port: int, *, allow_portless=False):
  from openpilot.starpilot.galaxy.local_hostnames import dns_name
  if host.endswith(f':{port}'):
    name = host[:-len(f':{port}')]
  elif allow_portless and ':' not in host:
    name = host
  else:
    return None
  return dns_name(name)


def allowed_authority(host: str, local_address: str, port: int, *, local_hostnames=None, allow_portless=False) -> bool:
  """Match the destination address or its independently discovered LAN identity."""
  if host == f'localhost:{port}' and local_address == '127.0.0.1':
    return True
  if host != f'{local_address}:{port}':
    if local_hostnames is None:
      return False
    canonical = dns_authority_name(host, port, allow_portless=allow_portless)
    from openpilot.starpilot.galaxy.mdns import own_address, published_record
    published = published_record()
    # Our mDNS name, with or without :port, on any of our own LAN addresses (port 80 redirects here).
    if published is not None and dns_authority_name(host, port, allow_portless=True) == published[0] and \
       own_address(local_address):
      return True
    return canonical is not None and canonical in local_hostnames.names(local_address)
  try:
    address = ip_address(local_address)
  except ValueError:
    return False
  return isinstance(address, IPv4Address) and not address.is_unspecified


JSON_GZIP_MIN = 1024


@lru_cache(maxsize=128)
def static_asset(path: str, identity: tuple[int, int, int]):
  body = Path(path).read_bytes()
  content_type = mimetypes.guess_type(path)[0] or 'application/octet-stream'
  compressible = content_type.startswith('text/') or content_type in ('application/javascript', 'application/json', 'image/svg+xml')
  packed = gzip.compress(body, compresslevel=5, mtime=0) if compressible and len(body) > 1024 else body
  if len(packed) >= len(body):
    packed = body
  plain_etag = '"' + hashlib.sha256(body).hexdigest() + '"'
  packed_etag = plain_etag if packed is body else '"' + hashlib.sha256(packed).hexdigest() + '"'
  return body, packed, content_type, plain_etag, packed_etag


class _LocalHTTPHandler(BaseHTTPRequestHandler):
  protocol_version = 'HTTP/1.1'
  disable_nagle_algorithm = True

  # Set on remote listeners with a request log only; the local listener never builds a record.
  request_log: RequestLog | None = None
  request_record: Record | None = None

  def setup(self):
    super().setup()
    log = getattr(self.server, 'request_log', None)
    if log is not None:
      self.request_log, self._listener = log, getattr(self.server, 'listener_name', 'galaxy')
      self._connection_id, self._served = log.next_conn(), 0
      self._first_port = peer_port(self.client_address)  # frpc's side, shown until a line of this connection is written
      self._queued_ms, _admission.queued_ms = getattr(_admission, 'queued_ms', 0.0), 0.0
      self.wfile = CountingWriter(self.wfile, self)
      log.count(self._listener, 'conns')

  def parse_request(self):
    parsed = super().parse_request()
    # Rejected writes can leave unread bodies; only bodyless reads are reusable.
    if parsed and (self.command not in ('GET', 'HEAD') or 'Content-Length' in self.headers or 'Transfer-Encoding' in self.headers):
      self.close_connection = True
    record = self.request_record
    if parsed and record is not None:
      record.method, record.route = self.command[:8], route_name(self.path)
      record.length, record.ua = content_length(self.headers), ua_class(self.headers.get('User-Agent'))
    return parsed

  def send_response_only(self, code, message=None):
    record = self.request_record
    if record is not None and record.status is None and code >= 200:
      record.status = int(code)
    super().send_response_only(code, message)

  def send_header(self, keyword, value):
    record = self.request_record
    if record is not None and keyword.lower() == 'content-length':
      record.expect = str(value)
    super().send_header(keyword, value)

  def end_headers(self):
    if self.close_connection:
      self.send_header('Connection', 'close')
    super().end_headers()
    record = self.request_record
    if record is not None:
      record.head = record.out  # what follows is the body

  def log_message(self, format, *args):  # noqa: A002 - Match BaseHTTPRequestHandler's keyword signature.
    pass

  def log_error(self, format, *args):  # noqa: A002 - Match BaseHTTPRequestHandler's keyword signature.
    record = self.request_record
    if record is not None and format.startswith('Request timed out'):
      record.timeout = True
    super().log_error(format, *args)

  def handle_one_request(self):
    server = self.server
    if not isinstance(server, _LocalHTTPServer):
      return super().handle_one_request()
    log = self.request_log
    waiting_since = log.clock() if log is not None else 0.0
    # Wait for the next keep-alive request without holding a request slot.
    ended = server.await_request(self.connection, self.rfile)
    if ended != 'ready':
      self.close_connection = True
      if log is not None:
        log.count(self._listener, IDLE_ENDS[ended])
      return
    record = None
    if log is not None:
      self._served += 1
      started = log.clock()
      # A connection's first request also waited for its connection slot, which counts toward its wait and total. The
      # gap between that slot and its first byte does not: a proxy can open a connection it only uses later.
      queued, self._queued_ms = self._queued_ms / 1000, 0.0
      record = self.request_record = log.begin(self._listener, self._connection_id, self._served, (started - waiting_since) * 1000,
                                               self._first_port, started=started - queued)
      record.max_act, record.max_conns = server.MAX_ACTIVE_REQUESTS, server.MAX_CONNECTIONS
      record.method, record.route = parse_request_line(self.rfile.peek(512)[:512])  # known even if turned away
    with server.request_slot(self.connection) as admitted:
      if record is not None and log is not None:
        record.admitted = log.clock()
        record.wait_ms = (record.admitted - record.started) * 1000
        record.act, record.conns = server.usage()
      if not admitted:
        self.close_connection = True
        if record is not None:
          record.outcome = 'draining' if server._draining else 'busy_active'
          self._finish_record()
        return
      super().handle_one_request()
    if record is not None:
      record.q = outq(self.connection)
      self._finish_record()

  def _finish_record(self, outcome: str | None = None, error: BaseException | None = None) -> None:
    record, self.request_record = self.request_record, None
    if record is None or self.request_log is None:
      return
    if outcome is not None:
      record.outcome = outcome
    if error is not None:
      record.error = error_location(error) if outcome == 'exception' else type(error).__name__
    self.request_log.finish(record)
    if record.logged:
      self._first_port = None

  def handle(self):
    try:
      super().handle()
    except (BrokenPipeError, ConnectionResetError) as error:
      # The browser can retire an in-flight fetch or speculative connection.
      self.close_connection = True
      if self.request_log is not None:
        if self.request_record is None:
          self.request_log.count(self._listener, 'peer_close')  # reset while waiting for a request
        else:
          self._finish_record('client_gone', error)
    except Exception as error:
      if self.request_record is not None:
        self._finish_record('exception', error)
        _logged.error = error
      raise

  def respond(self, status, body, content_type='application/json', cookie=None, *, asset_headers=None, cache_control=None):
    self.send_response(status)
    self.send_header('Content-Type', content_type)
    if status not in (204, 304):
      self.send_header('Content-Length', str(len(body)))
    self.send_header('Cache-Control', cache_control or ('private, max-age=0, must-revalidate' if asset_headers else 'no-store'))
    for key, value in (asset_headers or {}).items():
      self.send_header(key, value)
    self.send_header('X-Content-Type-Options', 'nosniff')
    self.send_header('Referrer-Policy', 'no-referrer')
    if cookie is not None:
      self.send_header('Set-Cookie', cookie)
    self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self' 'unsafe-inline'; " +
                     "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    self.end_headers()
    if self.command != 'HEAD':
      self.wfile.write(body)

  def json(self, status, value):
    body = json.dumps(value, allow_nan=False).encode()
    headers = None
    if len(body) > JSON_GZIP_MIN:
      encodings = [entry.strip() for entry in self.headers.get('Accept-Encoding', '').lower().split(',')]
      def accepts_gzip(entry):
        parts = [part.strip() for part in entry.split(';')]
        if parts[0] != 'gzip':
          return False
        try:
          quality = next((float(part[2:]) for part in parts[1:] if part.startswith('q=')), 1.0)
          return 0 < quality <= 1
        except ValueError:
          return False
      if any(accepts_gzip(entry) for entry in encodings):
        body = gzip.compress(body, compresslevel=1, mtime=0)
        headers = {'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding'}
    self.respond(status, body, asset_headers=headers, cache_control='no-store')

  def attachment(self, filename, body, content_type):
    """A download the browser saves as ``filename`` rather than displays."""
    self.send_response(200)
    self.send_header('Content-Type', content_type)
    self.send_header('Content-Length', str(len(body)))
    self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
    self.send_header('Cache-Control', 'no-store')
    self.send_header('X-Content-Type-Options', 'nosniff')
    self.send_header('Referrer-Policy', 'no-referrer')
    self.end_headers()
    if self.command != 'HEAD':
      self.wfile.write(body)
