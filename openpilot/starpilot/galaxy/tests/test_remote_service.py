"""FRPC supervision: bounded private log, keepalive config and restart policy, with a stand-in frpc."""

import hashlib
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock

from openpilot.starpilot.galaxy import remote_service
from openpilot.starpilot.galaxy.remote import RemotePairing, make_gateway_auth_server
from openpilot.starpilot.galaxy.remote_service import CappedLog, TunnelState, TunnelSupervisor


REPO = Path(__file__).resolve().parents[4]
RUN_ID = '0123456789abcdef'
FAKE_FRPC = '''#!{python}
import os, re, sys, time
config = open(sys.argv[sys.argv.index('-c') + 1]).read()
names = re.findall(r'name = "([^"]+)"', config)
def line(level, text):
  print(time.strftime('%Y-%m-%d %H:%M:%S') + '.000 [' + level + '] [client/service.go:1] ' + text, flush=True)
line('I', 'start frpc service for config file [' + sys.argv[-1] + ']')
line('I', 'try to connect to server...')
if os.environ.get('FAKE_FRPC_MODE') == 'exit':
  line('W', 'connect to server error: dial tcp: lookup galaxy.firestar.link on 127.0.0.53:53: no such host')
  sys.exit(1)
line('I', '[{run}] login to server success, get run id [{run}]')
for name in names:
  line('I', '[{run}] [' + name + '] start proxy success')
while True:
  time.sleep(1)
'''.replace('{python}', sys.executable).replace('{run}', RUN_ID)

CHILD = r'''
import sys, threading
from pathlib import Path
from openpilot.starpilot.galaxy.remote import RemotePairing
from openpilot.starpilot.galaxy.remote_service import TunnelState, TunnelSupervisor
supervisor = TunnelSupervisor(RemotePairing(Path(sys.argv[1])), state=TunnelState(), tick=0.05,
                              network=lambda: ('wifi', '192.0.2.10', 0.0))
supervisor.run_forever(threading.Event())
'''


def alive(pid: int) -> bool:
  try:
    with open(f'/proc/{pid}/stat') as stream:
      return stream.read().rsplit(')', 1)[1].split()[0] != 'Z'
  except OSError:
    return False


def wait_for(predicate, timeout=10.0):
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if predicate():
      return True
    time.sleep(0.02)
  return False


class ConfigTests(unittest.TestCase):
  def test_keepalive_and_log_settings_are_valid_toml(self):
    config = tomllib.loads(RemotePairing.frpc_config('abcdefgh12345678', 8084, 8083))
    self.assertEqual(config['serverAddr'], 'galaxy.firestar.link')
    self.assertIs(config['loginFailExit'], False)
    self.assertEqual(config['log'], {'to': 'console', 'level': 'info', 'disablePrintColor': True})
    self.assertEqual(config['transport']['tcpMuxKeepaliveInterval'], 20)
    self.assertEqual(config['transport']['poolCount'], 2)
    # The shared server runs tcpMux, and a clientID would be refused as already online after a restart.
    self.assertNotIn('tcpMux', config['transport'])
    self.assertNotIn('clientID', config)
    self.assertEqual([proxy['localPort'] for proxy in config['proxies']], [8084, 8083])
    self.assertEqual(tomllib.loads(RemotePairing.frpc_config('abcdefgh12345678', 1, 2, log_level='trace'))['log']['level'], 'trace')
    with self.assertRaises(ValueError):
      RemotePairing.frpc_config('abcdefgh12345678', 1, 2, log_level='info"\nserverAddr = "x')


class CappedLogTests(unittest.TestCase):
  def test_rotates_once_and_stays_private(self):
    with tempfile.TemporaryDirectory() as temporary:
      path = Path(temporary) / 'frpc.log'
      log = CappedLog(path, max_bytes=200)
      for index in range(40):
        log.write(f'line {index:02d} ' + 'x' * 20)
      log.close()
      previous = path.with_name('frpc.log.1')
      self.assertLessEqual(path.stat().st_size, 200)
      self.assertLessEqual(previous.stat().st_size, 200)
      self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
      self.assertIn('line 39', path.read_text())
      self.assertNotIn('line 00', path.read_text() + previous.read_text())

  def test_unwritable_log_is_ignored(self):
    with tempfile.TemporaryDirectory() as temporary:
      log = CappedLog(Path(temporary) / 'missing' / 'frpc.log')
      log.write('dropped')  # must not raise
      log.close()


class StateTests(unittest.TestCase):
  def test_follows_frp_lines(self):
    state = TunnelState()
    state.set('starting')
    state.line('2026-12-15 08:00:00.000 [I] [client/service.go:335] try to connect to server...')
    state.line('2026-12-15 08:00:01.000 [W] [client/service.go:338] connect to server error: i/o deadline reached')
    self.assertEqual((state.snapshot()['state'], state.snapshot()['lastError']), ('connecting', 'i/o deadline reached'))
    state.line(f'2026-12-15 08:00:02.000 [I] [client/service.go:327] [{RUN_ID}] login to server success, get run id [{RUN_ID}]')
    state.line(f'2026-12-15 08:00:02.100 [I] [client/control.go:172] [{RUN_ID}] [<slug>_galaxy] start proxy success')
    already = 'proxy [<slug>_auth] already exists'
    state.line(f'2026-12-15 08:00:02.100 [W] [client/control.go:170] [{RUN_ID}] [<slug>_auth] start error: {already}')
    snapshot = state.snapshot()
    self.assertEqual(snapshot['state'], 'registering')
    self.assertEqual(snapshot['proxies'], {'galaxy': 'running', 'auth': 'error'})
    self.assertEqual(snapshot['lastError'], 'proxy [<slug>_auth] already exists')
    state.line(f'2026-12-15 08:00:35.000 [I] [client/control.go:172] [{RUN_ID}] [<slug>_auth] start proxy success')
    self.assertTrue(state.online())
    # A late reply to a resent NewProxy reaches a running proxy; frpc ignores it and so must the state.
    state.line(f'2026-12-15 08:00:36.000 [W] [client/control.go:170] [{RUN_ID}] [<slug>_auth] start error: '
               + 'status not wait start, ignore start message')
    self.assertTrue(state.online())
    self.assertEqual(state.snapshot()['lastError'], already)
    state.line(f'2026-12-15 08:10:00.000 [I] [client/service.go:335] [{RUN_ID}] try to connect to server...')
    self.assertEqual(state.snapshot()['state'], 'connecting')
    self.assertEqual(len(state.snapshot()['log']), 8)


class SupervisorTests(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.root = Path(self.temporary.name) / 'pairing'
    self.pairing = RemotePairing(self.root)
    self.slug = self.pairing.pair(hashlib.sha256(b'disposable-password').hexdigest())
    self.assertIsNotNone(self.slug)
    self.binary = Path(self.temporary.name) / 'frpc-stand-in'
    self.binary.write_text(FAKE_FRPC)
    self.binary.chmod(0o755)
    environment = mock.patch.dict(os.environ, {'STARPILOT_FRPC_BIN': str(self.binary)})
    environment.start()
    self.addCleanup(environment.stop)
    self.state = TunnelState()
    self.network = ('wifi', '192.0.2.10', 0.0)

  def start(self, **options):
    supervisor = TunnelSupervisor(self.pairing, state=self.state, tick=0.05, network=lambda: self.network, **options)
    stop = threading.Event()
    thread = threading.Thread(target=supervisor.run_forever, args=(stop,), daemon=True)
    thread.start()

    def finish():
      stop.set()
      thread.join(timeout=10)
      self.assertFalse(thread.is_alive())
    self.addCleanup(finish)
    return supervisor, finish

  def log(self) -> str:
    try:
      return (self.root / 'frpc.log').read_text()
    except OSError:
      return ''

  def pids(self) -> list[int]:
    return [int(pid) for pid in re.findall(r'started frpc .*?\(pid (\d+)', self.log())]

  def test_runs_frpc_with_a_redacted_private_log_and_stops_it(self):
    supervisor, finish = self.start()
    self.assertTrue(wait_for(self.state.online), self.log())
    pid = self.pids()[0]
    self.assertTrue(alive(pid))
    configs = list(self.root.glob('.frpc-*.toml'))
    self.assertEqual(len(configs), 1)
    log = self.log()
    self.assertIn('[<slug>_galaxy] start proxy success', log)
    self.assertIn('network: wifi via 192.0.2.10 (was start)', log)
    self.assertNotIn(self.slug, log)
    # The run ID lets anyone register work connections for this device, so it never reaches the log.
    self.assertNotIn(RUN_ID, log)
    tags = set(re.findall(r'run-[0-9a-f]{6}', log))
    self.assertEqual(len(tags), 1)
    self.assertEqual(stat.S_IMODE((self.root / 'frpc.log').stat().st_mode), 0o600)
    self.assertNotIn(self.slug, ''.join(self.state.snapshot()['log']))
    self.assertNotIn(RUN_ID, ''.join(self.state.snapshot()['log']))
    finish()
    self.assertTrue(wait_for(lambda: not alive(pid), 5))
    self.assertEqual(list(self.root.glob('.frpc-*.toml')), [])
    self.assertIn('stopped frpc', self.log())
    self.assertEqual(self.state.snapshot()['state'], 'stopped')

  def test_exits_restart_with_backoff(self):
    with mock.patch.dict(os.environ, {'FAKE_FRPC_MODE': 'exit'}):
      self.start(backoff_base=0.2)
      self.assertTrue(wait_for(lambda: len(self.pids()) >= 3, 10), self.log())
    delays = [float(delay) for delay in re.findall(r'restarting in (\d+)s', self.log())]
    self.assertGreaterEqual(len(delays), 2)
    starts = [time.mktime(time.strptime(stamp, '%Y-%m-%d %H:%M:%S')) for stamp in
              re.findall(r'^(\S+ \S+)\.\d+ \[S\] \[galaxy/remote_service\] started frpc', self.log(), re.M)]
    self.assertEqual(starts, sorted(starts))
    snapshot = self.state.snapshot()
    self.assertEqual(snapshot['lastExitCode'], 1)
    self.assertIn('no such host', snapshot['lastError'])
    self.assertGreaterEqual(snapshot['restarts'], 2)

  def test_unreadable_pairing_keeps_frpc_and_unpairing_stops_it(self):
    self.start()
    self.assertTrue(wait_for(self.state.online), self.log())
    pid = self.pids()[0]
    with mock.patch.object(self.pairing, 'read', return_value=None):
      self.assertTrue(wait_for(lambda: 'present but unreadable' in self.log(), 5))
      time.sleep(0.3)
      self.assertTrue(alive(pid))
      self.assertEqual(self.pids(), [pid])
    self.assertTrue(wait_for(lambda: 'readable again' in self.log(), 5))
    self.assertTrue(self.pairing.unpair())
    self.assertTrue(wait_for(lambda: not alive(pid), 5), self.log())
    self.assertTrue(wait_for(lambda: 'pairing removed' in self.log(), 5), self.log())
    self.assertTrue(wait_for(lambda: self.state.snapshot()['state'] == 'stopped', 5))

  def test_frpc_left_by_an_earlier_galaxy_is_stopped(self):
    stale_config = self.root / '.frpc-earlier.toml'
    assert self.slug is not None
    stale_config.write_text(self.pairing.frpc_config(self.slug, 8084, 8083))
    stale_config.chmod(0o600)
    stale = subprocess.Popen([str(self.binary), '-c', str(stale_config)], stdout=subprocess.DEVNULL, start_new_session=True)
    self.addCleanup(lambda: stale.poll() is None and stale.kill())
    self.assertTrue(wait_for(lambda: stale.pid in remote_service._stale_frpc(self.root), 5))
    self.start()
    self.assertTrue(wait_for(lambda: stale.poll() is not None, 5))
    self.assertTrue(wait_for(self.state.online), self.log())
    self.assertIn(f'left by an earlier Galaxy: [{stale.pid}]', self.log())
    self.assertFalse(stale_config.exists())

  def test_supervisor_errors_are_logged_instead_of_stopping_galaxy(self):
    with mock.patch.object(self.pairing, 'frpc_config', side_effect=OSError(28, 'No space left on device')):
      self.start()
      self.assertTrue(wait_for(lambda: 'supervisor error' in self.log(), 5), self.log())
    self.assertTrue(wait_for(self.state.online, 15), self.log())

  def test_back_online_restarts_a_waiting_frpc_at_once(self):
    with mock.patch.dict(os.environ, {'FAKE_FRPC_MODE': 'exit'}):
      self.start(backoff_base=30.0)
      self.assertTrue(wait_for(lambda: 'restarting in 30s' in self.log(), 10), self.log())
      self.network = ('none', None, 0.0)
      self.assertTrue(wait_for(lambda: 'via no route' in self.log(), 5))
      started = len(self.pids())
      self.network = ('cellular', '198.51.100.7', 1.0)
      self.assertTrue(wait_for(lambda: len(self.pids()) > started, 5), self.log())

  def test_frpc_dies_with_a_killed_galaxy(self):
    environment = dict(os.environ, PYTHONPATH=str(REPO))
    child = subprocess.Popen([sys.executable, '-c', CHILD, str(self.root)], env=environment, cwd=REPO,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    self.addCleanup(lambda: child.poll() is None and child.kill())
    self.assertTrue(wait_for(lambda: self.pids() and alive(self.pids()[0]), 15), self.log())
    pid = self.pids()[0]
    child.send_signal(signal.SIGKILL)
    child.wait(timeout=5)
    self.assertTrue(wait_for(lambda: not alive(pid), 5))


class GatewayBusyTests(unittest.TestCase):
  def test_dropped_request_is_reported(self):
    with tempfile.TemporaryDirectory() as temporary:
      busy = []
      server = make_gateway_auth_server(RemotePairing(Path(temporary)), 'dongle', port=0, on_busy=lambda: busy.append(1))
      try:
        for _ in range(8):
          self.assertTrue(server.slots.acquire(blocking=False))
        ours, theirs = socket.socketpair()
        with ours, theirs:
          server.process_request(ours, ('127.0.0.1', 0))
          self.assertEqual(busy, [1])
          self.assertEqual(theirs.recv(1), b'')
      finally:
        server.server_close()


if __name__ == '__main__':
  unittest.main()
