"""Persistent read connections must never reuse an unread body or partial response."""

import http.client
from contextlib import closing
import os
import socket
import threading
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import pytest
from unittest.mock import patch

from openpilot.starpilot.galaxy import mdns
from openpilot.starpilot.galaxy.http_server import _LocalHTTPHandler, _LocalHTTPServer, allowed_authority
from openpilot.starpilot.galaxy.remote import RemotePairing, make_gateway_auth_server
from openpilot.starpilot.galaxy.replay_http import ReplayHTTP
from openpilot.starpilot.galaxy.recording_http import send_recording


@pytest.fixture
def server(tmp_path, monkeypatch):
  session, client = '1' * 32, '2' * 32
  def ram_session(session_id):
    return tmp_path / 'ram' / ('msgq_replay-' + session_id[:24]) / session_id
  monkeypatch.setattr('openpilot.starpilot.replay.media.web_media_dir', ram_session)
  directory = ram_session(session) / 'media' / '1'
  directory.mkdir(parents=True)
  media = directory / 'init.mp4'
  media.write_bytes(b'x' * (65536 + 5))
  state: dict[str, Any] = {'requests': [], 'chunks': 0, 'revoke_after': None, 'expire_session': False, 'expired': False,
                           'recording_checks': 0, 'change_recording': False}

  def owner(payload):
    if payload['op'] == 'media':
      result = {'available': True, 'epoch': 1, 'sequence': 0, 'length': media.stat().st_size, 'mediaPath': str(media)}
    else:
      state['chunks'] += 1
      result = {'owned': state['revoke_after'] is None or state['chunks'] <= state['revoke_after'],
                'offroad': True, 'mediaReady': True, 'state': 'playing', 'sessionId': session, 'epoch': 1}
      state['expired'] = state['expire_session'] and not result['owned']
    return {'ok': True, 'result': result}

  api = ReplayHTTP(owner, tmp_path)

  class Handler(_LocalHTTPHandler):
    def settings_session(self):
      return None if state['expired'] else ('test', b'generation')

    def require_session(self):
      return True

    def authenticated(self):
      return True

    def do_GET(self):
      state['requests'].append(self.path)
      path = urlsplit(self.path).path
      if path == '/api/replay/media':
        api.get(self, path)
      elif path == '/recording':
        def current():
          state['recording_checks'] += 1
          return not state['change_recording'] or state['recording_checks'] <= 2
        fd = os.open(media, os.O_RDONLY)
        send_recording(self, SimpleNamespace(size=media.stat().st_size, video_fd=fd,
                                            source=SimpleNamespace(current=current), close=lambda: os.close(fd)))
      else:
        self.respond(304 if path == '/unchanged' else 200, b'' if path == '/unchanged' else b'ok')

    do_HEAD = do_GET

    def do_POST(self):
      state['requests'].append(self.path)
      self.json(413, {'error': 'Rejected before reading the body'})

  with _LocalHTTPServer(('127.0.0.1', 0), Handler) as http:
    services: set[int] = set()
    monkeypatch.setattr(http, 'loopback', lambda request: request.getpeername()[1] in services)
    http.services = services
    thread = threading.Thread(target=http.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    thread.start()
    try:
      yield http, state, f'/api/replay/media?sessionId={session}&clientId={client}&epoch=1&sequence=0'
    finally:
      http.shutdown()
      thread.join(2)


def test_get_head_and_media_reuse_one_connection(server):
  running, _, media = server
  with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)) as connection:
    connection.request('GET', media)
    response = connection.getresponse()
    assert response.version == 11 and response.read() == b'x' * (65536 + 5)
    opened = connection.sock
    assert opened is not None
    for method, path in [('HEAD', media), ('GET', '/recording'), ('GET', '/unchanged'), ('GET', '/next')]:
      connection.request(method, path)
      response = connection.getresponse()
      assert response.read() == (b'x' * (65536 + 5) if path == '/recording' else b'ok' if path == '/next' else b'')
      if path == '/unchanged':
        assert response.getheader('Content-Length') is None
      assert connection.sock is opened


@pytest.mark.parametrize('method,headers,body', [
  ('POST', 'Content-Length: 4', b'junk'),
  ('GET', 'Content-Length: 4', b'junk'),
  ('GET', 'Transfer-Encoding: chunked', b'0\r\n\r\n'),
])
def test_unread_request_body_closes_connection(server, method, headers, body):
  running, state, _ = server
  with socket.create_connection(('127.0.0.1', running.server_port), timeout=2) as connection:
    connection.sendall(f'{method} /first HTTP/1.1\r\nHost: localhost\r\n{headers}\r\n\r\n'.encode() + body +
                       b'GET /second HTTP/1.1\r\nHost: localhost\r\n\r\n')
    response = http.client.HTTPResponse(connection)
    response.begin()
    response.read()
    assert response.getheader('Connection') == 'close'
    assert state['requests'] == ['/first']


@pytest.mark.parametrize('allowed_chunks', [0, 1])
@pytest.mark.parametrize('expire_session', [False, True])
def test_revoked_media_closes_partial_response(server, allowed_chunks, expire_session):
  running, state, media = server
  state['revoke_after'] = allowed_chunks
  state['expire_session'] = expire_session
  with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)) as connection:
    connection.request('GET', media)
    response = connection.getresponse()
    assert response.status == 200
    with pytest.raises(http.client.IncompleteRead) as receipt:
      response.read()
    assert receipt.value.partial == b'x' * (65536 * allowed_chunks)


def test_changed_recording_closes_partial_response(server):
  running, state, _ = server
  state['change_recording'] = True
  with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)) as connection:
    connection.request('GET', '/recording')
    response = connection.getresponse()
    with pytest.raises(http.client.IncompleteRead) as receipt:
      response.read()
    assert receipt.value.partial == b'x' * 65536


def test_idle_persistent_connections_release_capacity(server):
  running, _, _ = server
  running.REQUEST_TIMEOUT = .15
  held = []
  try:
    for _ in range(running.MAX_CONNECTIONS):
      connection = http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)
      held.append(connection)
      connection.request('GET', '/')
      assert connection.getresponse().read() == b'ok'
    with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)) as waiting:
      waiting.request('GET', '/after-idle')
      assert waiting.getresponse().read() == b'ok'
  finally:
    for connection in held:
      connection.close()


def wait_until(predicate, timeout=2.0):
  deadline = time.monotonic() + timeout
  while not predicate():
    if time.monotonic() >= deadline:
      return False
    time.sleep(.005)
  return True


def test_remote_keepalive_outlasts_request_timeout_while_reads_stay_bounded(server, monkeypatch):
  """frps reuses an idle connection for 60 s; one closed under it turns a POST into a 404."""
  running, _, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  monkeypatch.setattr(running, 'REQUEST_TIMEOUT', .15)
  running.idle_timeout = .8
  with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=3)) as connection:
    connection.request('GET', '/first')
    assert connection.getresponse().read() == b'ok'
    opened = connection.sock
    time.sleep(.4)  # idle past REQUEST_TIMEOUT, still within the keep-alive wait
    connection.request('GET', '/after-idle')
    assert connection.getresponse().read() == b'ok'
    assert connection.sock is opened
    # Past the keep-alive wait the listener closes the connection itself.
    started = time.monotonic()
    assert opened.recv(1) == b''
    assert .5 < time.monotonic() - started < 2.5
  # Within a request each read stays bounded by REQUEST_TIMEOUT.
  with closing(socket.create_connection(('127.0.0.1', running.server_port), timeout=3)) as stalled:
    stalled.sendall(b'GET /stalled HTTP/1.1\r\nHost: 127.0.0.1\r\n')
    started = time.monotonic()
    try:
      assert stalled.recv(64) == b''
    except ConnectionResetError:
      pass
    assert time.monotonic() - started < .7


def hold_idle(running, held, index):
  connection = http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=3)
  held.append(connection)
  connection.request('GET', f'/held-{index}')
  assert connection.getresponse().read() == b'ok'
  assert wait_until(lambda: len(running._idle) == len(held))
  return time.monotonic()


def test_long_keepalive_waits_give_way_to_new_connections(server, monkeypatch):
  """While a new connection waits for a slot, connections idle for REQUEST_TIMEOUT end, as on the local listener."""
  running, state, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  monkeypatch.setattr(running, 'REQUEST_TIMEOUT', 1.0)
  running.idle_timeout = 30.0
  held: list[http.client.HTTPConnection] = []
  try:
    hold_idle(running, held, 0)
    time.sleep(running.REQUEST_TIMEOUT)  # idle as long as the local listener's keep-alive wait
    filled = time.monotonic()
    for index in range(1, running.MAX_CONNECTIONS):
      hold_idle(running, held, index)
    started = time.monotonic()
    assert started - filled < .6  # the others are still younger than REQUEST_TIMEOUT
    with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)) as opening:
      opening.request('GET', '/new')
      assert opening.getresponse().read() == b'ok'
    assert time.monotonic() - started < .5
    first = held[0].sock
    assert first is not None
    first.settimeout(2)
    assert first.recv(1) == b''
    # With nobody waiting, the others outlast REQUEST_TIMEOUT.
    time.sleep(running.REQUEST_TIMEOUT)
    for connection in held[1:]:
      opened = connection.sock
      connection.request('GET', '/still-open')
      assert connection.getresponse().read() == b'ok'
      assert connection.sock is opened
    assert state['requests'].count('/still-open') == running.MAX_CONNECTIONS - 1
  finally:
    for connection in held:
      connection.close()


def test_recently_idle_connections_do_not_give_way(server, monkeypatch):
  """A proxy reuses its newest idle connection first; ending one whose next request is still in the tunnel loses it."""
  running, state, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  monkeypatch.setattr(running, 'REQUEST_TIMEOUT', 1.5)
  running.idle_timeout = 30.0
  held: list[http.client.HTTPConnection] = []
  try:
    hold_idle(running, held, 0)
    oldest = hold_idle(running, held, 1)
    time.sleep(.4)  # the rest reach REQUEST_TIMEOUT well after these two
    for index in range(2, running.MAX_CONNECTIONS):
      hold_idle(running, held, index)
    assert time.monotonic() - oldest < 1.0
    done: dict[str, Any] = {}

    def open_new():
      with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=3)) as opening:
        opening.request('GET', '/new')
        done['body'] = opening.getresponse().read()
        done['at'] = time.monotonic()

    worker = threading.Thread(target=open_new)
    worker.start()
    time.sleep(.2)
    # The new connection waits instead of ending the oldest idle one, which a request reaches now.
    assert 'at' not in done and len(running._idle) == running.MAX_CONNECTIONS
    first = held[0].sock
    held[0].request('GET', '/in-flight')
    assert held[0].getresponse().read() == b'ok'
    assert held[0].sock is first
    worker.join(3)
    assert done['body'] == b'ok'
    # It got the slot of the oldest connection still idle, the moment that one had been idle for REQUEST_TIMEOUT.
    assert running.REQUEST_TIMEOUT - .1 <= done['at'] - oldest < running.REQUEST_TIMEOUT + .5
    second = held[1].sock
    assert second is not None
    second.settimeout(2)
    assert second.recv(1) == b''
    time.sleep(.6)  # past the others' REQUEST_TIMEOUT, with nobody waiting any more
    for connection in held[:1] + held[2:]:
      opened = connection.sock
      connection.request('GET', '/still-open')
      assert connection.getresponse().read() == b'ok'
      assert connection.sock is opened
    assert state['requests'].count('/still-open') == running.MAX_CONNECTIONS - 1
  finally:
    for connection in held:
      connection.close()


def test_buffered_keepalive_request_is_served_at_once(server, monkeypatch):
  """The long keep-alive wait polls the socket, so a request already read ahead must not wait for more bytes."""
  running, state, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  running.idle_timeout = 30.0
  with closing(socket.create_connection(('127.0.0.1', running.server_port), timeout=3)) as connection:
    started = time.monotonic()
    connection.sendall(b'GET /first HTTP/1.1\r\nHost: localhost\r\n\r\nGET /second HTTP/1.1\r\nHost: localhost\r\n\r\n')
    received = b''
    while received.count(b'\r\n\r\nok') < 2:
      chunk = connection.recv(4096)
      assert chunk
      received += chunk
    assert time.monotonic() - started < 1
  assert state['requests'] == ['/first', '/second']


def test_new_connection_without_an_old_enough_idle_one_waits_as_before(server, monkeypatch):
  running, _, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  monkeypatch.setattr(running, 'REQUEST_TIMEOUT', .4)
  running.idle_timeout = 30.0
  for _ in range(running.MAX_CONNECTIONS):
    assert running._slots.acquire(blocking=False)
  try:
    started = time.monotonic()
    with closing(socket.create_connection(('127.0.0.1', running.server_port), timeout=3)) as refused:
      refused.sendall(b'GET /refused HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n')
      try:
        assert refused.recv(64) == b''
      except ConnectionResetError:
        pass
    assert .35 <= time.monotonic() - started < 1.5
  finally:
    for _ in range(running.MAX_CONNECTIONS):
      running._slots.release()


def test_drain_and_close_end_long_keepalive_waits(server, monkeypatch):
  running, _, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  running.idle_timeout = 30.0
  held = []
  try:
    for _ in range(4):
      connection = http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)
      held.append(connection)
      connection.request('GET', '/held')
      assert connection.getresponse().read() == b'ok'
    assert wait_until(lambda: len(running._idle) == 4)
    started = time.monotonic()
    assert running.drain_requests(2)
    assert time.monotonic() - started < 1
    for connection in held:
      sock = connection.sock
      assert sock is not None
      sock.settimeout(2)
      assert sock.recv(1) == b''
  finally:
    for connection in held:
      connection.close()


def test_closing_a_remote_listener_does_not_wait_out_idle_connections():
  class Handler(_LocalHTTPHandler):
    def do_GET(self):
      self.respond(200, b'ok')

  listener = _LocalHTTPServer(('127.0.0.1', 0), Handler)
  listener.idle_timeout = 30.0
  listener.remote_transport = True  # as make_remote_server: never a loopback service
  worker = threading.Thread(target=listener.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
  worker.start()
  with closing(http.client.HTTPConnection('127.0.0.1', listener.server_port, timeout=2)) as connection:
    try:
      connection.request('GET', '/')
      assert connection.getresponse().read() == b'ok'
      assert wait_until(lambda: len(listener._idle) == 1)
    finally:
      listener.shutdown()
      worker.join(2)
      started = time.monotonic()
      listener.server_close()  # joins handler threads
    assert time.monotonic() - started < 1
    sock = connection.sock
    assert sock is not None
    sock.settimeout(2)
    assert sock.recv(1) == b''


@pytest.mark.parametrize('kind', ['galaxy', 'gateway'])
def test_listeners_queue_connection_bursts(tmp_path, kind):
  """Before anything is accepted, a burst of frpc's loopback connects must complete instead of losing SYNs."""
  listener = _LocalHTTPServer(('127.0.0.1', 0), _LocalHTTPHandler) if kind == 'galaxy' else \
    make_gateway_auth_server(RemotePairing(tmp_path), 'dongle', port=0)
  held = []
  try:
    for _ in range(40):
      held.append(socket.create_connection(('127.0.0.1', listener.server_port), timeout=.5))
  finally:
    for connection in held:
      connection.close()
    listener.server_close()


def test_busy_keepalive_tabs_do_not_hold_request_slots(server, monkeypatch):
  """Two polling tabs' worth of keep-alive sockets must not starve a third tab's first load."""
  running, _, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  held = []
  try:
    for _ in range(running.MAX_ACTIVE_REQUESTS + 4):
      connection = http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)
      held.append(connection)
      connection.request('GET', '/poll')
      assert connection.getresponse().read() == b'ok'
    started = time.monotonic()
    with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)) as opening:
      opening.request('GET', '/css/galaxy.css')
      assert opening.getresponse().read() == b'ok'
    assert time.monotonic() - started < 1
    # The held sockets are still usable keep-alive connections.
    for connection in held:
      connection.request('GET', '/poll')
      assert connection.getresponse().read() == b'ok'
  finally:
    for connection in held:
      connection.close()


def test_requests_in_flight_are_bounded(server, monkeypatch):
  running, _, _ = server
  monkeypatch.setattr(running, 'loopback', lambda request: False)
  for _ in range(running.MAX_ACTIVE_REQUESTS):
    assert running._active.acquire(blocking=False)
  monkeypatch.setattr(running, 'REQUEST_TIMEOUT', .2)
  try:
    with closing(socket.create_connection(('127.0.0.1', running.server_port), timeout=2)) as waiting:
      waiting.sendall(b'GET /blocked HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n')
      try:
        assert waiting.recv(64) == b''
      except ConnectionResetError:
        pass
  finally:
    for _ in range(running.MAX_ACTIVE_REQUESTS):
      running._active.release()
  with closing(http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)) as later:
    later.request('GET', '/after')
    assert later.getresponse().read() == b'ok'


def test_full_browser_pool_still_serves_comma_services(server):
  running, _, _ = server
  held = []
  try:
    for _ in range(running.MAX_CONNECTIONS + 2):
      held.append(socket.create_connection(('127.0.0.1', running.server_port), timeout=2))
    service = socket.socket()
    service.bind(('127.0.0.1', 0))
    running.services.add(service.getsockname()[1])
    service.settimeout(1)
    service.connect(('127.0.0.1', running.server_port))
    with closing(service):
      service.sendall(b'GET /service HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n')
      assert service.recv(64).startswith(b'HTTP/1.1 200')
  finally:
    for connection in held:
      connection.close()


def test_drain_turns_away_requests_still_waiting_for_capacity(server, monkeypatch):
  running, state, _ = server
  held = []
  try:
    # A completed response proves each keepalive socket owns a pool slot.
    for _ in range(running.MAX_CONNECTIONS):
      connection = http.client.HTTPConnection('127.0.0.1', running.server_port, timeout=2)
      held.append(connection)
      connection.request('GET', '/held')
      assert connection.getresponse().read() == b'ok'
    waiting_for_capacity = threading.Event()
    original_admit = running._admit
    def admit(request):
      waiting_for_capacity.set()
      return original_admit(request)
    monkeypatch.setattr(running, '_admit', admit)
    with closing(socket.create_connection(('127.0.0.1', running.server_port), timeout=2)) as waiting:
      waiting.sendall(b'GET /late HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n')
      assert waiting_for_capacity.wait(1)
      drained: list[bool] = []
      drain = threading.Thread(target=lambda: drained.append(running.drain_requests(2)))
      drain.start()
      # Starting a thread does not guarantee it runs before capacity is released.
      deadline = time.monotonic() + 1
      while not running._draining and time.monotonic() < deadline:
        time.sleep(.001)
      assert running._draining
      for connection in held:
        connection.close()
      held.clear()
      drain.join(3)
      assert drained == [True]
      try:
        assert waiting.recv(64) == b''
      except ConnectionResetError:
        pass
    assert '/late' not in state['requests']
  finally:
    for connection in held:
      connection.close()


def test_authority_admits_only_published_mdns_name_on_own_lan_address():
  names = SimpleNamespace(names=lambda destination: ())
  own = {'wlan0': '192.168.35.249', 'galaxy0': '172.31.254.1'}
  with patch.object(mdns, '_published', ('galaxy-2.local', '192.168.35.249')), \
       patch.object(mdns, 'interface_addresses', return_value=own):
    assert allowed_authority('galaxy-2.local:8082', '192.168.35.249', 8082, local_hostnames=names)
    assert allowed_authority('GALAXY-2.local.:8082', '192.168.35.249', 8082, local_hostnames=names)
    # Port 80 is redirected to Galaxy, so the browser sends no port.
    assert allowed_authority('galaxy-2.local', '192.168.35.249', 8082, local_hostnames=names)
    # Hotspot clients: REDIRECT rewrites the destination to galaxy0's address.
    assert allowed_authority('galaxy-2.local', '172.31.254.1', 8082, local_hostnames=names)
    assert not allowed_authority('galaxy-2.local:9999', '192.168.35.249', 8082, local_hostnames=names)
    assert not allowed_authority('galaxy.local', '192.168.35.249', 8082, local_hostnames=names)
    assert not allowed_authority('galaxy-2.local', '10.228.238.20', 8082, local_hostnames=names)
    assert not allowed_authority('galaxy-2.local', '127.0.0.1', 8082, local_hostnames=names)
    assert not allowed_authority('galaxy-2.local', '100.64.1.5', 8082, local_hostnames=names)
    assert not allowed_authority('galaxy-2.local', '192.168.35.249', 8082, local_hostnames=None)
  assert not allowed_authority('galaxy-2.local', '192.168.35.249', 8082, local_hostnames=names)
