import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from openpilot.starpilot.galaxy.cloudflared_tunnel import CloudflaredTunnel, TunnelBusy, TunnelRejected, _read_ready, validate

TOKEN = 'eyJhIjoiMTIzNDU2Nzg5MCIsInQiOiJhYmNkZWYiLCJzIjoieHl6In0='

FAKE_SCRIPT = """#!/usr/bin/env bash
echo "args: $*" >> "$(dirname "$0")/calls"
if [ "$1" = setup ]; then
  read -r token
  echo "token: $token" >> "$(dirname "$0")/calls"
  echo "using $token"
  touch "$(dirname "$0")/home/enabled" "$(dirname "$0")/home/token"
  echo "$2" > "$(dirname "$0")/home/protocol"
fi
[ "$1" = update ] && { echo "download failed"; exit 1; }
[ "$1" = enable ] && sleep 1
exit 0
"""


def wait_for(tunnel, timeout=5):
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    job = tunnel.snapshot()['job']
    if job and job['state'] != 'running':
      return job
    time.sleep(0.02)
  raise AssertionError('job did not finish')


class CloudflaredTunnelTest(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.addCleanup(self.temp.cleanup)
    self.root = Path(self.temp.name)
    (self.root / 'home').mkdir()
    self.script = self.root / 'cloudflared_tunnel.sh'
    self.script.write_text(FAKE_SCRIPT)
    self.script.chmod(0o755)
    self.tunnel = CloudflaredTunnel(script=self.script, home=self.root / 'home', ready=lambda: 4)

  def test_validation(self):
    self.assertEqual(validate({'action': 'setup', 'token': f'  {TOKEN} '}), ('setup', 'auto', TOKEN))
    self.assertEqual(validate({'action': 'setup', 'token': f'sudo cloudflared service install {TOKEN}', 'protocol': 'http2'}),
                     ('setup', 'http2', TOKEN))
    self.assertEqual(validate({'action': 'protocol', 'protocol': 'quic'}), ('protocol', 'quic', None))
    self.assertEqual(validate({'action': 'disable'}), ('disable', None, None))
    for payload in (None, [], {}, {'action': 'rm'}, {'action': 'setup'}, {'action': 'setup', 'token': 'short'},
                    {'action': 'setup', 'token': TOKEN + ';reboot'}, {'action': 'setup', 'token': TOKEN, 'protocol': 'udp'},
                    {'action': 'setup', 'token': TOKEN, 'extra': 1}, {'action': 'disable', 'token': TOKEN},
                    {'action': 'protocol'}, {'action': 'protocol', 'protocol': '--help'}, {'action': 'setup', 'token': '   '}):
      with self.subTest(payload=payload), self.assertRaises(TunnelRejected):
        validate(payload)

  def test_setup_passes_token_on_stdin_and_scrubs_output(self):
    snapshot = self.tunnel.snapshot()
    self.assertFalse(snapshot['configured'])
    self.assertEqual(snapshot['protocol'], 'auto')
    self.tunnel.start({'action': 'setup', 'token': TOKEN, 'protocol': 'http2'})
    job = wait_for(self.tunnel)
    self.assertEqual(job['state'], 'succeeded')
    calls = (self.root / 'calls').read_text()
    self.assertIn('args: setup http2\n', calls, 'Token is never on the command line')
    self.assertIn(f'token: {TOKEN}', calls)
    snapshot = self.tunnel.snapshot()
    self.assertNotIn(TOKEN, json.dumps(snapshot))
    self.assertEqual(job['log'], ['using [token]'])
    self.assertTrue(snapshot['configured'])
    self.assertTrue(snapshot['enabled'])
    self.assertEqual(snapshot['protocol'], 'http2')
    self.tunnel.start({'action': 'protocol', 'protocol': 'quic'})
    wait_for(self.tunnel)
    self.assertIn('args: protocol quic\n', (self.root / 'calls').read_text())

  def test_failure_and_single_job(self):
    self.tunnel.start({'action': 'enable'})
    with self.assertRaises(TunnelBusy):
      self.tunnel.start({'action': 'disable'})
    self.assertEqual(wait_for(self.tunnel)['state'], 'succeeded')
    self.tunnel.start({'action': 'update'})
    job = wait_for(self.tunnel)
    self.assertEqual(job['state'], 'failed')
    self.assertEqual(job['log'], ['download failed'])

  def test_version_running_and_missing_script(self):
    (self.root / 'home' / 'bin').mkdir()
    binary = self.root / 'home' / 'bin' / 'cloudflared'
    binary.write_text('#!/bin/sh\necho "cloudflared version 2026.12.0 (built 2026-12-01)"\n')
    binary.chmod(0o755)
    self.assertEqual(self.tunnel.snapshot()['installedVersion'], '2026.12.0')
    (self.root / 'home' / 'protocol').write_text('bogus\n')
    self.assertEqual(self.tunnel.snapshot()['protocol'], 'auto')

    def run(args, **kwargs):
      if args[0] == 'systemctl':
        return Mock(returncode=0, stdout='active\n')
      return Mock(returncode=0, stdout='cloudflared version 2026.12.0\n')
    running = CloudflaredTunnel(script=self.script, home=self.root / 'home', run=run, ready=lambda: 4)
    snapshot = running.snapshot()
    self.assertTrue(snapshot['running'])
    self.assertEqual(snapshot['connections'], 4)
    self.assertIsNone(self.tunnel.snapshot()['connections'], 'No metrics read while the unit is not active')

    missing = CloudflaredTunnel(script=self.root / 'missing.sh', home=self.root / 'home')
    self.assertFalse(missing.snapshot()['available'])
    with self.assertRaises(TunnelRejected):
      missing.start({'action': 'enable'})

  def test_read_ready_parses_metrics_and_503(self):
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
      status = 200
      body = b'{"status":200,"readyConnections":4,"connectorId":"x"}'

      def do_GET(self):
        self.send_response(Handler.status)
        self.end_headers()
        self.wfile.write(Handler.body)

      def log_message(self, format, *args):  # noqa: A002 - Match BaseHTTPRequestHandler.
        pass

    server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    worker.start()
    try:
      url = f'http://127.0.0.1:{server.server_port}/ready'
      self.assertEqual(_read_ready(url), 4)
      Handler.status, Handler.body = 503, b'{"status":503,"readyConnections":0}'
      self.assertEqual(_read_ready(url), 0)
      Handler.status, Handler.body = 200, b'not json'
      self.assertIsNone(_read_ready(url))
    finally:
      server.shutdown()
      server.server_close()
    self.assertIsNone(_read_ready('http://127.0.0.1:1/ready'))


class CloudflaredTunnelHttpTest(unittest.TestCase):
  def setUp(self):
    from openpilot.starpilot.galaxy.access import GalaxyAccessOwner
    from openpilot.starpilot.galaxy.server import make_server
    self.temp = tempfile.TemporaryDirectory()
    self.addCleanup(self.temp.cleanup)
    root = Path(self.temp.name)
    self.access = GalaxyAccessOwner(root / 'access')
    self.access.configure('password123', lambda: True)
    self.tunnel = Mock()
    self.tunnel.snapshot.return_value = {'available': True, 'enabled': False}
    self.tunnel.start.return_value = {'available': True, 'job': {'state': 'running'}}
    self.parked = True
    aa = Mock()
    aa.enabled.return_value = False
    self.server = make_server(port=0, owner=self.access, cloudflared_tunnel=self.tunnel, parked=lambda: self.parked, starport_setup=aa)
    self.worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    self.worker.start()
    self.addCleanup(self.stop)

  def stop(self):
    self.server.shutdown()
    self.worker.join(timeout=2)
    self.server.server_close()

  def request(self, path='/api/galaxy/cloudflared', payload=None, cookie='', origin=None):
    connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
    headers = {'Cookie': cookie}
    if payload is not None:
      headers.update({'Content-Type': 'application/json', 'Origin': origin or f'http://127.0.0.1:{self.server.server_port}'})
    try:
      connection.request('POST' if payload is not None else 'GET', path,
                         body=json.dumps(payload) if payload is not None else None, headers=headers)
      response = connection.getresponse()
      return response.status, json.loads(response.read())
    finally:
      connection.close()

  def login(self):
    connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
    try:
      connection.request('POST', '/api/auth/login', body=json.dumps({'password': 'password123'}),
                         headers={'Content-Type': 'application/json', 'Origin': f'http://127.0.0.1:{self.server.server_port}'})
      response = connection.getresponse()
      response.read()
      self.assertEqual(response.status, 200)
      return response.getheader('Set-Cookie', '').split(';', 1)[0]
    finally:
      connection.close()

  def test_session_parked_and_errors(self):
    self.assertEqual(self.request()[0], 401)
    self.assertEqual(self.request(payload={'action': 'disable'})[0], 401)
    self.tunnel.start.assert_not_called()
    cookie = self.login()
    self.assertEqual(self.request(cookie=cookie), (200, {'available': True, 'enabled': False}))
    self.assertEqual(self.request(payload={'action': 'disable'}, cookie=cookie, origin='https://evil.example')[0], 403)
    self.parked = False
    self.assertEqual(self.request(payload={'action': 'disable'}, cookie=cookie)[0], 409)
    self.tunnel.start.assert_not_called()
    self.parked = True
    self.assertEqual(self.request(payload={'action': 'disable'}, cookie=cookie)[0], 202)
    self.tunnel.start.assert_called_once_with({'action': 'disable'})
    self.tunnel.start.side_effect = TunnelRejected('bad token')
    self.assertEqual(self.request(payload={'action': 'register', 'token': 'x'}, cookie=cookie), (400, {'error': 'bad token'}))
    self.tunnel.start.side_effect = TunnelBusy('busy')
    self.assertEqual(self.request(payload={'action': 'enable'}, cookie=cookie)[0], 409)


if __name__ == '__main__':
  unittest.main()
