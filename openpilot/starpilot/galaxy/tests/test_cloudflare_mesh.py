import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from openpilot.starpilot.galaxy.cloudflare_mesh import CloudflareMesh, MeshBusy, MeshRejected, validate

TOKEN = 'eyJhIjoiMTIzIiwidCI6ImFiYyJ9'

FAKE_SCRIPT = """#!/usr/bin/env bash
echo "args: $*" >> "$(dirname "$0")/calls"
if [ "$1" = register ]; then
  read -r token
  echo "token: $token" >> "$(dirname "$0")/calls"
  echo "connector new $token"
  touch "$(dirname "$0")/home/enabled" "$(dirname "$0")/home/registered"
fi
[ "$1" = update ] && { echo "download failed"; exit 1; }
[ "$1" = enable ] && sleep 1
exit 0
"""


def wait_for(mesh, timeout=5):
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    job = mesh.snapshot()['job']
    if job and job['state'] != 'running':
      return job
    time.sleep(0.02)
  raise AssertionError('job did not finish')


class CloudflareMeshTest(unittest.TestCase):
  def setUp(self):
    self.temp = tempfile.TemporaryDirectory()
    self.addCleanup(self.temp.cleanup)
    self.root = Path(self.temp.name)
    (self.root / 'home').mkdir()
    self.script = self.root / 'cloudflare_mesh.sh'
    self.script.write_text(FAKE_SCRIPT)
    self.script.chmod(0o755)
    self.mesh = CloudflareMesh(script=self.script, home=self.root / 'home')

  def test_validation(self):
    self.assertEqual(validate({'action': 'register', 'token': f'  {TOKEN} '}), ('register', TOKEN))
    self.assertEqual(validate({'action': 'disable'}), ('disable', None))
    for payload in (None, [], {}, {'action': 'rm'}, {'action': 'register'}, {'action': 'register', 'token': 'short'},
                    {'action': 'register', 'token': TOKEN + ' ; reboot'}, {'action': 'disable', 'token': TOKEN},
                    {'action': 'register', 'token': TOKEN, 'extra': 1}):
      with self.subTest(payload=payload), self.assertRaises(MeshRejected):
        validate(payload)

  def test_register_passes_token_on_stdin_and_scrubs_output(self):
    self.assertFalse(self.mesh.snapshot()['enabled'])
    self.mesh.start({'action': 'register', 'token': TOKEN})
    job = wait_for(self.mesh)
    self.assertEqual(job['state'], 'succeeded')
    calls = (self.root / 'calls').read_text()
    self.assertIn('args: register\n', calls, 'Token is never on the command line')
    self.assertIn(f'token: {TOKEN}', calls)
    self.assertNotIn(TOKEN, json.dumps(self.mesh.snapshot()))
    self.assertTrue(self.mesh.snapshot()['enabled'])
    self.assertTrue(self.mesh.snapshot()['registered'])

  def test_failure_and_single_job(self):
    self.mesh.start({'action': 'enable'})
    with self.assertRaises(MeshBusy):
      self.mesh.start({'action': 'disable'})
    self.assertEqual(wait_for(self.mesh)['state'], 'succeeded')
    self.mesh.start({'action': 'update'})
    job = wait_for(self.mesh)
    self.assertEqual(job['state'], 'failed')
    self.assertEqual(job['log'], ['download failed'])

  def test_installed_version_and_missing_script(self):
    (self.root / 'home' / 'root').mkdir()
    (self.root / 'home' / 'root' / '.starpilot-installed').write_text('20.8.3\n2026.9.3927.0\n')
    self.assertEqual(self.mesh.snapshot()['installedVersion'], '2026.9.3927.0')
    missing = CloudflareMesh(script=self.root / 'missing.sh', home=self.root / 'home')
    self.assertFalse(missing.snapshot()['available'])
    with self.assertRaises(MeshRejected):
      missing.start({'action': 'enable'})


class CloudflareMeshHttpTest(unittest.TestCase):
  def setUp(self):
    from openpilot.starpilot.galaxy.access import GalaxyAccessOwner
    from openpilot.starpilot.galaxy.server import make_server
    self.temp = tempfile.TemporaryDirectory()
    self.addCleanup(self.temp.cleanup)
    root = Path(self.temp.name)
    self.access = GalaxyAccessOwner(root / 'access')
    self.access.configure('password123', lambda: True)
    self.mesh = Mock()
    self.mesh.snapshot.return_value = {'available': True, 'enabled': False}
    self.mesh.start.return_value = {'available': True, 'job': {'state': 'running'}}
    self.parked = True
    aa = Mock()
    aa.enabled.return_value = False
    self.server = make_server(port=0, owner=self.access, cloudflare_mesh=self.mesh, parked=lambda: self.parked, starport_setup=aa)
    self.worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    self.worker.start()
    self.addCleanup(self.stop)

  def stop(self):
    self.server.shutdown()
    self.worker.join(timeout=2)
    self.server.server_close()

  def request(self, path='/api/galaxy/cloudflare-mesh', payload=None, cookie='', origin=None):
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
      return response.getheader('Set-Cookie').split(';', 1)[0]
    finally:
      connection.close()

  def test_session_parked_and_errors(self):
    self.assertEqual(self.request()[0], 401)
    self.assertEqual(self.request(payload={'action': 'disable'})[0], 401)
    self.mesh.start.assert_not_called()
    cookie = self.login()
    self.assertEqual(self.request(cookie=cookie), (200, {'available': True, 'enabled': False}))
    self.assertEqual(self.request(payload={'action': 'disable'}, cookie=cookie, origin='https://evil.example')[0], 403)
    self.parked = False
    self.assertEqual(self.request(payload={'action': 'disable'}, cookie=cookie)[0], 409)
    self.mesh.start.assert_not_called()
    self.parked = True
    self.assertEqual(self.request(payload={'action': 'disable'}, cookie=cookie)[0], 202)
    self.mesh.start.assert_called_once_with({'action': 'disable'})
    self.mesh.start.side_effect = MeshRejected('bad token')
    self.assertEqual(self.request(payload={'action': 'register', 'token': 'x'}, cookie=cookie), (400, {'error': 'bad token'}))
    self.mesh.start.side_effect = MeshBusy('busy')
    self.assertEqual(self.request(payload={'action': 'enable'}, cookie=cookie)[0], 409)


if __name__ == '__main__':
  unittest.main()
