"""Outcome log of the remote listeners (remote-requests.log): policy, privacy and real sockets."""

import hashlib
import http.client
from contextlib import closing
import os
from pathlib import Path
import socket
import stat
import struct
import threading
import time
from unittest import mock

import pytest

from openpilot.starpilot.galaxy.capped_log import CappedLog
from openpilot.starpilot.galaxy.http_server import _LocalHTTPHandler, _LocalHTTPServer
from openpilot.starpilot.galaxy.remote import RemotePairing, make_gateway_auth_server
from openpilot.starpilot.galaxy.request_log import LEVEL_FILE, LOG_NAME, RequestLog, parse_request_line, route_name, ua_class

SLUG = 'AbCdEfGh12345678'
WEBVIEW = 'Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/AP2A; wv) AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/131.0 Mobile Safari/537.36'


class Clock:
  def __init__(self):
    self.now = 1000.0

  def __call__(self) -> float:
    return self.now


def text(path: Path) -> str:
  try:
    return path.read_text()
  except FileNotFoundError:
    return ''


def wait_until(predicate, timeout=3.0) -> bool:
  deadline = time.monotonic() + timeout
  while not predicate():
    if time.monotonic() >= deadline:
      return False
    time.sleep(.01)
  return True


# ---- names ----------------------------------------------------------------------------------------------
@pytest.mark.parametrize('target,route', [
  (f'/{SLUG}/api/device/state?token=abc', '/api/device/state'),
  ('/api/device/state', '/api/device/state'),
  (f'/{SLUG}/_assets/0123abcd/js/app.js', '/_assets/~/js/app.js'),
  ('/api/navigation/tiles/12/3456/1789.png', '/api/navigation/tiles/:/:/:'),
  ('/api/recordings/route/2026-12-17--10-00-00/qcamera.ts', '/api/recordings/route/:/:'),
  ('/api/replay/media?sessionId=1&clientId=2', '/api/replay/media'),
  ('/api/Settings/%2e%2e/x', '/api/:/:/x'),
  (f'/js/{SLUG}/boot.js', '/js/:/boot.js'),
  ('/data/runtime.json', '/data/runtime.json'),
  ('http://evil.example/api/auth/session', '/api/auth/session'),
  ('/' + '/'.join(['a'] * 12), '/' + '/'.join(['a'] * 8)),
  ('/' + 'x' * 64 + '/' + 'y' * 64, ('/' + 'x' * 64 + '/' + 'y' * 64)[:96]),
  ('/glxyverify', '/glxyverify'),
])
def test_route_names_drop_slug_query_ids_and_coordinates(target, route):
  assert route_name(target) == route
  assert len(route_name(target)) <= 96


def test_user_agent_is_only_a_coarse_kind():
  iphone = 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)'
  assert ua_class(WEBVIEW) == 'android-wv'
  assert ua_class(WEBVIEW.replace('; wv)', ')')) == 'android'
  assert ua_class(iphone + ' Mobile/15E148') == 'ios-wv'
  assert ua_class(iphone + ' Version/18.1 Mobile/15E148 Safari/604.1') == 'ios'
  assert ua_class('Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36') == 'desktop'
  assert ua_class('Go-http-client/1.1') == 'other'
  assert ua_class(None) == 'other'


def test_request_line_needs_its_whole_target():
  assert parse_request_line(b'POST /api/settings/confirm HTTP/1.1\r\nHost: x\r\n') == ('POST', '/api/settings/confirm')
  # A target cut off by a partial read may end inside the slug.
  assert parse_request_line(f'GET /{SLUG[:9]}'.encode()) == ('-', '?')
  assert parse_request_line(b'') == ('-', '?')
  assert parse_request_line(b'G\x00T /x HTTP/1.1\r\n') == ('?', '/x')


# ---- policy ---------------------------------------------------------------------------------------------
def finished(log: RequestLog, clock: Clock, *, ms: float = 5, status: int | None = 200, n: int = 1, idle: float = 0.0, **fields):
  record = log.begin('galaxy', 7, n, idle, 50123)
  record.method, record.route, record.status = 'GET', '/api/device/state', status
  for name, value in fields.items():
    setattr(record, name, value)
  clock.now += ms / 1000
  log.finish(record)
  return record


def test_only_failures_slow_and_big_requests_get_a_line(tmp_path):
  clock = Clock()
  path = tmp_path / LOG_NAME
  log = RequestLog(path, clock=clock)
  finished(log, clock)
  assert text(path) == ''
  finished(log, clock, ms=1500)
  finished(log, clock, ms=5, wait_ms=300.0)
  finished(log, clock, out=300 * 1024, head=0)
  finished(log, clock, status=503)
  finished(log, clock, status=None, outcome='busy_active', wait_ms=4000.0)
  finished(log, clock, status=None, timeout=True)
  finished(log, clock, status=200, timeout=True)
  lines = text(path).splitlines()
  outcomes = [line.split()[line.split().index('/api/device/state') + 2] for line in lines]
  assert outcomes == ['slow', 'slow', 'big', 'http_5xx', 'busy_active', 'read_timeout', 'write_timeout']
  first = lines[0].split()
  assert first[2:5] == ['[R]', 'galaxy', 'c7#1'] and first[5] == 'p=50123'
  assert 'out=307200/-' in lines[2]
  assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_burst_and_refill_limit_lines_but_not_the_summary(tmp_path):
  clock = Clock()
  path = tmp_path / LOG_NAME
  log = RequestLog(path, clock=clock, burst=3, per_minute=1)
  for _ in range(5):
    finished(log, clock, status=500)
  assert len(text(path).splitlines()) == 3
  clock.now += 61
  finished(log, clock, status=500)  # one more line a minute later, after the last minute's summary
  lines = text(path).splitlines()
  assert ['[SUM]' in line for line in lines] == [False, False, False, True, False]
  assert 'suppressed=2' in lines[3].split() and 'http5=5' in lines[3].split() and 'req=5' in lines[3].split()


def test_minute_summary_counts_percentiles_and_connection_reuse(tmp_path):
  clock = Clock()
  path = tmp_path / LOG_NAME
  log = RequestLog(path, clock=clock)
  log.tick()
  clock.now += 61
  log.tick()  # no traffic, no summary
  assert text(path) == ''
  log.count('galaxy', 'conns', 2)
  for index in range(1, 21):
    finished(log, clock, ms=index, n=index, idle=3500.0 if index == 20 else 10.0, ua='android-wv', act=index % 9, conns=3, q=0)
  log.count('galaxy', 'idle_to')
  log.count('galaxy', 'evicted')
  log.sample_tunnel(70000, 8192, 3)
  log.sample_tunnel(100, 0, 1)
  clock.now += 60
  log.tick()
  lines = text(path).splitlines()
  galaxy = next(line for line in lines if '[SUM] galaxy' in line)
  for field in ('req=20', 'ok=20', 'p50=10', 'p95=19', 'max=20', 'conns=2', 'reuse_max=20', 'late_reuse=1', 'idle_to=1', 'evicted=1',
                'max_act=8', 'max_conn=3', 'ua=android-wv:20', 'slowest=/api/device/state'):
    assert field in galaxy.split(), field
  frpc = next(line for line in lines if '[SUM] frpc' in line)
  for field in ('samples=2', 'tunnel_txq_max=70000', 'tunnel_txq_busy=1s', 'local_rxq_max=8192', 'local_conns_max=3'):
    assert field in frpc.split(), field
  # A quiet minute with an idle tunnel writes nothing more.
  log.sample_tunnel(0, 0, 1)
  clock.now += 60
  log.tick()
  assert text(path).splitlines() == lines


def test_frpc_backlog_alone_still_makes_a_summary(tmp_path):
  clock = Clock()
  path = tmp_path / LOG_NAME
  log = RequestLog(path, clock=clock)
  log.sample_tunnel(1_500_000, 0, 0)
  log.close()
  assert '[SUM] frpc' in text(path) and 'tunnel_txq_max=1500000' in text(path)


def test_level_file_records_every_request(tmp_path):
  clock = Clock()
  path = tmp_path / LOG_NAME
  (tmp_path / LEVEL_FILE).write_text('all\n')
  log = RequestLog(path, clock=clock)
  for _ in range(60):
    finished(log, clock)
  assert len(text(path).splitlines()) == 60
  (tmp_path / LEVEL_FILE).unlink()
  clock.now += 11  # read again at most every ten seconds
  finished(log, clock)
  assert len(text(path).splitlines()) == 60


def test_current_slug_is_redacted_before_writing(tmp_path):
  clock = Clock()
  path = tmp_path / LOG_NAME
  log = RequestLog(path, clock=clock)
  log.set_secrets([SLUG, ''])
  finished(log, clock, status=500, error=f'Odd@{SLUG}')
  assert SLUG not in text(path) and 'Odd@<slug>' in text(path)


def test_log_rotates_and_never_follows_a_link(tmp_path):
  clock = Clock()
  path = tmp_path / LOG_NAME
  log = RequestLog(path, clock=clock, writer=CappedLog(path, max_bytes=1000), burst=1000)
  for _ in range(30):
    finished(log, clock, status=500)
  log.close()
  assert path.stat().st_size <= 1000 and path.with_name(LOG_NAME + '.1').stat().st_size <= 1000
  assert stat.S_IMODE(path.with_name(LOG_NAME + '.1').stat().st_mode) == 0o600
  elsewhere = tmp_path / 'elsewhere'
  elsewhere.write_text('')
  linked = tmp_path / 'linked' / LOG_NAME
  linked.parent.mkdir()
  linked.symlink_to(elsewhere)
  log = RequestLog(linked, clock=clock)
  finished(log, clock, status=500)
  log.close()
  assert elsewhere.read_text() == ''


# ---- real sockets ---------------------------------------------------------------------------------------
class Handler(_LocalHTTPHandler):
  hold = threading.Event()

  def do_GET(self):
    if self.path.startswith('/big'):
      self.respond(200, b'x' * (16 << 20), 'application/octet-stream')
    elif self.path.startswith('/boom'):
      raise ValueError('secret-token-in-message')
    elif self.path.startswith('/missing') or '/tiles/' in self.path:
      self.json(404, {'error': 'Not found'})
    else:
      self.json(200, {'ok': True})

  def do_POST(self):
    self.rfile.read(int(self.headers.get('Content-Length', '0')))
    self.json(200, {'ok': True})


@pytest.fixture
def remote(tmp_path):
  log = RequestLog(tmp_path / LOG_NAME, window=3600)
  listener = _LocalHTTPServer(('127.0.0.1', 0), Handler)
  listener.remote_transport = True  # as make_remote_server
  listener.REQUEST_TIMEOUT = .3
  listener.idle_timeout = .8
  listener.request_log = log
  worker = threading.Thread(target=listener.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  worker.start()
  try:
    yield listener, log, tmp_path / LOG_NAME
  finally:
    listener.shutdown()
    worker.join(2)
    listener.server_close()
    log.close()


def raw(port: int, data: bytes, *, timeout: float = 3.0) -> bytes:
  with closing(socket.create_connection(('127.0.0.1', port), timeout=timeout)) as connection:
    connection.sendall(data)
    try:
      return connection.recv(256)
    except ConnectionResetError:
      return b''


def lines_with(path: Path, word: str) -> list[str]:
  return [line for line in text(path).splitlines() if word in line.split()]


def test_turned_away_requests_are_logged_by_outcome(remote):
  listener, log, path = remote
  for _ in range(listener.MAX_ACTIVE_REQUESTS):
    assert listener._active.acquire(blocking=False)
  try:
    assert raw(listener.server_port, b'POST /api/settings/confirm HTTP/1.1\r\nHost: h\r\nContent-Length: 2\r\n\r\n{}') == b''
  finally:
    for _ in range(listener.MAX_ACTIVE_REQUESTS):
      listener._active.release()
  assert wait_until(lambda: lines_with(path, 'busy_active'))
  line = lines_with(path, 'busy_active')[0]
  assert 'POST /api/settings/confirm - busy_active' in line and 'in=-' in line and 'act=0/8' in line
  assert int(line.split('wait=')[1].split()[0]) >= 250
  # The line is written just before the turned-away connection gives its slot back.
  for _ in range(listener.MAX_CONNECTIONS):
    assert listener._slots.acquire(timeout=3)
  try:
    assert raw(listener.server_port, b'GET /api/system/monitor HTTP/1.1\r\nHost: h\r\n\r\n') == b''
  finally:
    for _ in range(listener.MAX_CONNECTIONS):
      listener._slots.release()
  assert wait_until(lambda: lines_with(path, 'busy_conn'))
  assert 'GET /api/system/monitor - busy_conn' in lines_with(path, 'busy_conn')[0]
  listener.drain_requests(.01)
  assert raw(listener.server_port, b'GET /api/device/state HTTP/1.1\r\nHost: h\r\n\r\n') == b''
  assert wait_until(lambda: lines_with(path, 'draining'))


def test_wait_for_a_connection_slot_counts_toward_wait_and_total(remote):
  listener, log, path = remote
  listener.REQUEST_TIMEOUT = 2.0
  for _ in range(listener.MAX_CONNECTIONS):
    assert listener._slots.acquire(blocking=False)
  held = listener.MAX_CONNECTIONS
  try:
    took: dict[str, float] = {}

    def fetch():
      with closing(http.client.HTTPConnection('127.0.0.1', listener.server_port, timeout=3)) as connection:
        started = time.monotonic()
        connection.request('GET', '/api/device/state')
        connection.getresponse().read()
        took['seconds'] = time.monotonic() - started
        connection.request('GET', '/api/device/state')  # the same connection's next request had no slot to wait for
        connection.getresponse().read()

    worker = threading.Thread(target=fetch)
    worker.start()
    time.sleep(.5)
    listener._slots.release()
    held -= 1
    worker.join(3)
  finally:
    for _ in range(held):
      listener._slots.release()
  assert took['seconds'] >= .45
  assert wait_until(lambda: lines_with(path, 'slow'))
  line = lines_with(path, 'slow')[0]
  assert 'GET /api/device/state 200 slow' in line and '#1 ' in line
  assert int(line.split('wait=')[1].split()[0]) >= 450 and int(line.split(' t=')[1].split()[0]) >= 450
  assert len(lines_with(path, 'slow')) == 1
  # The handler counts the second request after its response is sent; let it land before summing up.
  assert wait_until(lambda: sum(window.requests for window in log._windows.values()) == 2)
  log.close()
  summary = lines_with(path, '[SUM]')[0].split()
  assert 'req=2' in summary and 'slow=1' in summary


def test_timeouts_before_and_after_the_response_starts(remote):
  listener, log, path = remote
  # The body never arrives in full.
  assert raw(listener.server_port, b'POST /api/settings/confirm HTTP/1.1\r\nHost: h\r\nContent-Length: 100\r\n\r\n{"a":') == b''
  assert wait_until(lambda: lines_with(path, 'read_timeout'))
  assert 'POST /api/settings/confirm - read_timeout in=100' in lines_with(path, 'read_timeout')[0]
  # The reader stops reading a large response.
  with closing(socket.socket()) as slow:
    slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    slow.connect(('127.0.0.1', listener.server_port))
    slow.sendall(b'GET /big HTTP/1.1\r\nHost: h\r\n\r\n')
    assert wait_until(lambda: lines_with(path, 'write_timeout'))
  line = lines_with(path, 'write_timeout')[0]
  sent, declared = line.split('out=')[1].split()[0].split('/')
  assert declared == str(16 << 20) and int(sent) < int(declared)
  assert int(line.split(' q=')[1].split()[0]) > 0


def test_client_gone_and_exceptions_keep_their_messages_out(remote, capsys):
  listener, log, path = remote
  with closing(socket.socket()) as leaving:
    leaving.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    leaving.connect(('127.0.0.1', listener.server_port))
    leaving.sendall(b'GET /big HTTP/1.1\r\nHost: h\r\n\r\n')
    time.sleep(.1)
    leaving.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack('ii', 1, 0))
  assert wait_until(lambda: lines_with(path, 'client_gone'))
  assert 'GET /big 200 client_gone' in lines_with(path, 'client_gone')[0]
  assert raw(listener.server_port, b'GET /boom HTTP/1.1\r\nHost: h\r\n\r\n') == b''
  assert wait_until(lambda: lines_with(path, 'exception'))
  line = lines_with(path, 'exception')[0]
  assert 'err=ValueError@test_remote_request_log.py:do_GET:' in line
  assert len(lines_with(path, 'exception')) == 1
  assert 'secret-token' not in text(path)
  # The traceback still reaches stderr, as before.
  errors: list[str] = []
  assert wait_until(lambda: errors.append(capsys.readouterr().err) or 'ValueError: secret-token-in-message' in ''.join(errors))
  assert 'Exception occurred during processing of request' in ''.join(errors)


def test_keepalive_requests_and_idle_ends_are_counted(remote):
  listener, log, path = remote
  (path.parent / LEVEL_FILE).write_text('all')
  with closing(http.client.HTTPConnection('127.0.0.1', listener.server_port, timeout=3)) as connection:
    connection.request('GET', '/api/device/state')
    connection.getresponse().read()
    time.sleep(.4)  # longer than REQUEST_TIMEOUT, within the keep-alive wait
    connection.request('GET', '/api/device/state')
    connection.getresponse().read()
    assert wait_until(lambda: len(lines_with(path, 'ok')) == 2)
    first, second = lines_with(path, 'ok')
    connection_id = first.split()[4].split('#')[0]
    assert first.split()[4] == connection_id + '#1' and ' p=' in first
    assert second.split()[4] == connection_id + '#2' and ' p=' not in second
    assert 350 <= int(second.split('idle=')[1].split()[0]) < 1500
    sock = connection.sock
    assert sock is not None
    assert sock.recv(1) == b''  # the keep-alive wait ran out
  log.close()
  summary = lines_with(path, '[SUM]')[0]
  assert 'idle_to=1' in summary.split() and 'reuse_max=2' in summary.split() and 'conns=1' in summary.split()
  assert len(lines_with(path, '[R]')) == 2  # idle ends are counted, not written


def test_nothing_identifying_reaches_the_log(remote):
  listener, log, path = remote
  cookie = f'galaxy_session={SLUG}%3A' + 'd' * 64
  with closing(http.client.HTTPConnection('127.0.0.1', listener.server_port, timeout=3)) as connection:
    connection.request('GET', f'/{SLUG}/api/navigation/tiles/12/3456/1789.png?token=abcdef0123',
                       headers={'Cookie': cookie, 'Host': f'{SLUG}.devices.local', 'User-Agent': WEBVIEW,
                                'Authorization': 'Bearer topsecret', 'X-Forwarded-For': '198.51.100.23'})
    assert connection.getresponse().status == 404
  assert wait_until(lambda: lines_with(path, 'http_4xx'))
  assert '/api/navigation/tiles/:/:/: 404 http_4xx' in lines_with(path, 'http_4xx')[0]
  log.close()
  logged = text(path)
  for secret in (SLUG, 'abcdef0123', 'd' * 16, 'devices.local', '3456', '1789', 'topsecret', '198.51.100.23', 'Pixel'):
    assert secret not in logged, secret
  assert 'ua=android-wv:1' in logged


def test_unwritable_log_never_fails_a_request(tmp_path):
  log = RequestLog(tmp_path / 'missing' / LOG_NAME)
  listener = _LocalHTTPServer(('127.0.0.1', 0), Handler)
  listener.remote_transport = True
  listener.request_log = log
  worker = threading.Thread(target=listener.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  worker.start()
  try:
    for path in ('/missing', '/api/device/state'):
      with closing(http.client.HTTPConnection('127.0.0.1', listener.server_port, timeout=3)) as connection:
        connection.request('GET', path)
        assert connection.getresponse().status in (200, 404)
  finally:
    listener.shutdown()
    worker.join(2)
    listener.server_close()
    log.close()
  assert not (tmp_path / 'missing').exists()


def test_local_listener_never_builds_a_record(tmp_path):
  listener = _LocalHTTPServer(('127.0.0.1', 0), Handler)
  worker = threading.Thread(target=listener.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  worker.start()
  try:
    with mock.patch('openpilot.starpilot.galaxy.request_log.RequestLog.finish') as finish, \
         closing(http.client.HTTPConnection('127.0.0.1', listener.server_port, timeout=3)) as connection:
      connection.request('GET', '/missing')
      assert connection.getresponse().status == 404
      finish.assert_not_called()
  finally:
    listener.shutdown()
    worker.join(2)
    listener.server_close()


# ---- gateway auth (8083) --------------------------------------------------------------------------------
@pytest.fixture
def gateway(tmp_path):
  pairing = RemotePairing(tmp_path / 'pairing')
  slug = pairing.pair(hashlib.sha256(b'disposable-password').hexdigest())
  record = pairing.read()
  assert slug is not None and record is not None
  log = RequestLog(tmp_path / LOG_NAME, window=3600)
  server = make_gateway_auth_server(pairing, 'dongle', port=0, request_log=log)
  get_request = server.get_request

  def quick_timeout():
    request, address = get_request()
    request.settimeout(.3)
    return request, address

  worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  with mock.patch.object(server, 'get_request', side_effect=quick_timeout):
    worker.start()
    try:
      yield server, log, tmp_path / LOG_NAME, record
    finally:
      server.shutdown()
      worker.join(2)
      server.server_close()
      log.close()


def post(port: int, path: str, body: bytes) -> int:
  with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=3)) as connection:
    connection.request('POST', path, body=body)
    response = connection.getresponse()
    response.read()
    return response.status


def test_gateway_outcomes_are_reason_codes_only(gateway):
  server, log, path, record = gateway
  assert post(server.server_port, '/glxyverify', record['session'].encode()) == 200
  assert post(server.server_port, '/glxyverify', b'f' * 64) == 403
  assert post(server.server_port, '/glxylogin', b'a' * 200) == 403
  assert post(server.server_port, '/other', b'x') == 404
  # The body never arrives, then the request itself never does.
  assert raw(server.server_port, b'POST /glxylogin HTTP/1.1\r\nHost: h\r\nContent-Length: 64\r\n\r\nabc').startswith(b'HTTP/1.0 403')
  assert raw(server.server_port, b'POST /glxylogin HTTP/1.1\r\nHost: h\r\n') == b''
  assert wait_until(lambda: len(lines_with(path, '[R]')) == 5)
  reasons = {line.split('reason=')[1].split()[0] for line in lines_with(path, '[R]') if 'reason=' in line}
  assert reasons == {'mismatch', 'len', 'path', 'read'}
  assert 'POST /glxylogin - read_timeout' in text(path)
  # A handler thread gives its slot back after its log line is written, so wait
  # for every in-flight slot to return before holding all of them.
  for _ in range(8):
    assert server.slots.acquire(timeout=5)
  assert raw(server.server_port, b'POST /glxyverify HTTP/1.1\r\nHost: h\r\nContent-Length: 64\r\n\r\n' + b'f' * 64) == b''
  assert wait_until(lambda: lines_with(path, 'busy'))
  log.close()
  summary = lines_with(path, '[SUM]')[0].split()
  for field in ('verify_ok=1', 'reject(mismatch=1,len=1,nopair=0,chunked=0,read=1,path=1)', 'busy=1', 'read_to=1'):
    assert field in summary, field
  for secret in (record['session'], record['authHash'], 'f' * 64):
    assert secret not in text(path)


def test_gateway_without_a_log_answers_as_before(tmp_path):
  pairing = RemotePairing(tmp_path / 'pairing')
  assert pairing.pair(hashlib.sha256(b'disposable-password').hexdigest())
  server = make_gateway_auth_server(pairing, 'dongle', port=0)
  worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  worker.start()
  try:
    assert post(server.server_port, '/glxyverify', b'f' * 64) == 403
  finally:
    server.shutdown()
    worker.join(2)
    server.server_close()
  assert os.listdir(tmp_path) == ['pairing'] and not (tmp_path / 'pairing' / LOG_NAME).exists()
