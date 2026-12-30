"""FRPC supervision: bounded private log, keepalive config and restart policy, with a stand-in frpc."""

import hashlib
import ipaddress
import os
from pathlib import Path
import re
import signal
import socket
import stat
import struct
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
from openpilot.starpilot.galaxy.request_log import LOG_NAME as REQUEST_LOG_NAME, RequestLog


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
                              network=lambda: ('wifi', '192.0.2.10', 0.0, {}))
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
    self.network = ('wifi', '192.0.2.10', 0.0, {})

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
      self.network = ('none', None, 0.0, {})
      self.assertTrue(wait_for(lambda: 'via no route' in self.log(), 5))
      started = len(self.pids())
      self.network = ('cellular', '198.51.100.7', 1.0, {})
      self.assertTrue(wait_for(lambda: len(self.pids()) > started, 5), self.log())

  def test_logs_the_tunnel_path_and_what_netwatchd_did(self):
    self.start(paths=lambda pid: ['Wi-Fi (wlan0) 192.0.2.10 -> 203.0.113.5:7000'])
    self.assertTrue(wait_for(self.state.online), self.log())
    self.assertTrue(wait_for(lambda: 'tunnel connection: Wi-Fi (wlan0) 192.0.2.10 -> 203.0.113.5:7000' in self.log(), 5),
                    self.log())
    self.network = ('wifi', '192.0.2.10', 5.0, {'link': 'wlan0', 'up': True, 'wasUp': False, 'closed': 0})
    time.sleep(0.3)  # the first change seen after start may predate Galaxy, so it is not logged
    self.network = ('cellular', '198.51.100.7', 6.0, {'link': 'wlan0', 'up': False, 'wasUp': True, 'closed': 2})
    self.assertTrue(wait_for(lambda: 'netwatchd: Wi-Fi (wlan0) went down; closed 2 connection(s)' in self.log(), 5),
                    self.log())
    self.assertNotIn('came up', self.log())

  def test_ticks_the_request_log_with_frpc_queues_and_the_slug_to_redact(self):
    log = RequestLog(self.root / REQUEST_LOG_NAME, window=0.3)
    asked = []

    def queues(pid, local_ports):
      asked.append((pid, local_ports))
      return 70000, 8192, 2  # a congested uplink: summarized even without requests

    with mock.patch.object(log, 'tick', wraps=log.tick) as tick:
      self.start(request_log=log, queues=queues)
      self.assertTrue(wait_for(self.state.online), self.log())
      self.assertTrue(wait_for(lambda: '[SUM] frpc' in self.requests(), 5), self.requests())
      self.assertGreaterEqual(tick.call_count, 2)
    self.assertEqual(asked[-1], (self.pids()[0], (8084, 8083)))
    summary = next(line for line in self.requests().splitlines() if '[SUM] frpc' in line).split()
    self.assertIn('tunnel_txq_max=70000', summary)
    self.assertIn('local_rxq_max=8192', summary)
    self.assertEqual(log._secrets, (self.slug,))
    self.assertEqual(stat.S_IMODE((self.root / REQUEST_LOG_NAME).stat().st_mode), 0o600)

  def test_request_log_errors_never_reach_the_route(self):
    log = RequestLog(self.root / REQUEST_LOG_NAME)
    with mock.patch.object(log, 'tick', side_effect=RuntimeError('broken')):
      self.start(request_log=log, queues=lambda pid, local_ports: None)
      self.assertTrue(wait_for(self.state.online), self.log())
    self.assertNotIn('supervisor error', self.log())

  def requests(self) -> str:
    try:
      return (self.root / REQUEST_LOG_NAME).read_text()
    except OSError:
      return ''

  def test_frpc_dies_with_a_killed_galaxy(self):
    environment = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, (str(REPO), os.environ.get('PYTHONPATH')))))
    child = subprocess.Popen([sys.executable, '-c', CHILD, str(self.root)], env=environment, cwd=REPO,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    self.addCleanup(lambda: child.poll() is None and child.kill())
    self.assertTrue(wait_for(lambda: self.pids() and alive(self.pids()[0]), 15), self.log())
    pid = self.pids()[0]
    child.send_signal(signal.SIGKILL)
    child.wait(timeout=5)
    self.assertTrue(wait_for(lambda: not alive(pid), 5))


def proc_address(address: str, port: int) -> str:
  packed = ipaddress.ip_address(address).packed
  words = (struct.unpack('=I', packed[i:i + 4])[0] for i in range(0, len(packed), 4))
  return ''.join(f'{word:08X}' for word in words) + f':{port:04X}'


def proc_socket(slot: int, local: tuple[str, int], remote: tuple[str, int], state: str, inode: int, tx: int = 0, rx: int = 0) -> str:
  rest = f'{tx:08X}:{rx:08X} 00:00000000 00000000  1000        0 {inode} 1 0000000000000000 20 4 30 10 -1'
  return f'  {slot}: {proc_address(*local)} {proc_address(*remote)} {state} {rest}'


class TunnelPathTests(unittest.TestCase):
  def test_reads_frpc_server_connections_from_proc(self):
    with tempfile.TemporaryDirectory() as temporary:
      proc = Path(temporary)
      (proc / '123' / 'fd').mkdir(parents=True)
      (proc / '123' / 'net').mkdir()
      for fd, target in (('3', 'socket:[555]'), ('4', 'socket:[556]'), ('5', '/dev/null'), ('6', 'socket:[557]')):
        os.symlink(target, proc / '123' / 'fd' / fd)
      header = '  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode'
      (proc / '123' / 'net' / 'tcp').write_text('\n'.join((
        header,
        proc_socket(0, ('192.168.1.111', 40000), ('107.174.205.10', 7000), '01', 555),
        proc_socket(1, ('10.17.175.26', 40001), ('107.174.205.10', 7000), '06', 556),  # closing, not in use
        proc_socket(2, ('10.17.175.26', 40002), ('107.174.205.10', 7000), '01', 999),  # another process
        proc_socket(3, ('127.0.0.1', 8084), ('127.0.0.1', 50000), '01', 555),
      )) + '\n')
      (proc / '123' / 'net' / 'tcp6').write_text('\n'.join((
        header, proc_socket(0, ('2001:db8::5', 40003), ('64:ff9b::6bae:cd0a', 7000), '01', 557))) + '\n')
      (proc / 'net').mkdir()
      (proc / 'net' / 'if_inet6').write_text('20010db8000000000000000000000005 03 40 00 00 wlan0\n')
      paths = remote_service.tunnel_paths(123, proc=proc, ipv4_interfaces=lambda: {'192.168.1.111': 'wlan0'})
      self.assertEqual(paths, ['Wi-Fi (wlan0) 192.168.1.111 -> 107.174.205.10:7000',
                               'Wi-Fi (wlan0) IPv6 -> [64:ff9b::6bae:cd0a]:7000'])
      self.assertEqual(remote_service.tunnel_paths(124, proc=proc), [])

  def test_finds_a_real_connection_of_this_process(self):
    with socket.create_server(('127.0.0.1', 0)) as server:
      port = server.getsockname()[1]
      with socket.create_connection(('127.0.0.1', port)) as client:
        accepted, _ = server.accept()
        with accepted:
          paths = remote_service.tunnel_paths(os.getpid(), port=port)
    self.assertEqual(paths, [f'lo 127.0.0.1 -> 127.0.0.1:{port}'])
    self.assertEqual(client.fileno(), -1)

  def test_public_addresses_of_the_car_stay_out_of_the_log(self):
    with tempfile.TemporaryDirectory() as temporary:
      proc = Path(temporary)
      (proc / '7' / 'fd').mkdir(parents=True)
      (proc / '7' / 'net').mkdir()
      os.symlink('socket:[42]', proc / '7' / 'fd' / '3')
      (proc / '7' / 'net' / 'tcp').write_text('header\n' + proc_socket(0, ('8.8.4.4', 4000), ('107.174.205.10', 7000),
                                                                         '01', 42) + '\n')
      paths = remote_service.tunnel_paths(7, proc=proc, ipv4_interfaces=lambda: {'8.8.4.4': 'eth0'})
    self.assertEqual(paths, ['eth0 public IPv4 -> 107.174.205.10:7000'])

  def test_reads_frpc_socket_queues_from_proc(self):
    with tempfile.TemporaryDirectory() as temporary:
      proc = Path(temporary)
      (proc / '9' / 'fd').mkdir(parents=True)
      (proc / '9' / 'net').mkdir()
      for fd, inode in enumerate((61, 62, 63, 64, 65, 66, 67), start=3):
        os.symlink(f'socket:[{inode}]', proc / '9' / 'fd' / str(fd))
      (proc / '9' / 'net' / 'tcp').write_text('\n'.join((
        'header',
        proc_socket(0, ('10.0.0.2', 40000), ('107.174.205.10', 7000), '01', 61, tx=70000, rx=3),
        proc_socket(1, ('10.0.0.2', 40001), ('107.174.205.10', 7000), '01', 62, tx=256),
        proc_socket(2, ('127.0.0.1', 50000), ('127.0.0.1', 8084), '01', 63, tx=5, rx=8192),
        proc_socket(3, ('127.0.0.1', 50001), ('127.0.0.1', 8083), '01', 64),
        proc_socket(4, ('127.0.0.1', 50002), ('127.0.0.1', 9999), '01', 65, rx=99999),  # not a Galaxy listener
        proc_socket(5, ('127.0.0.1', 50003), ('127.0.0.1', 8084), '06', 66, rx=99999),  # closing
        proc_socket(6, ('10.0.0.2', 40002), ('107.174.205.10', 7000), '01', 999, tx=99999),  # another process
      )) + '\n')
      self.assertEqual(remote_service.tunnel_queues(9, (8084, 8083), proc=proc), (70000, 8192, 2))
      self.assertIsNone(remote_service.tunnel_queues(10, (8084, 8083), proc=proc))

  def test_reads_a_real_unread_queue_of_this_process(self):
    with socket.create_server(('127.0.0.1', 0)) as server:
      port = server.getsockname()[1]
      with socket.create_connection(('127.0.0.1', port)) as client:
        accepted, _ = server.accept()
        with accepted:
          accepted.sendall(b'x' * 5000)
          self.assertTrue(wait_for(lambda: (remote_service.tunnel_queues(os.getpid(), (port,)) or (0, 0, 0))[1] == 5000, 2))
          self.assertEqual(remote_service.tunnel_queues(os.getpid(), (port,)), (0, 5000, 1))
    self.assertEqual(client.fileno(), -1)

  def test_netwatch_messages(self):
    message = remote_service.netwatch_message
    self.assertEqual(message({'link': 'wlan0', 'up': True, 'wasUp': False, 'closed': 0}), 'netwatchd: Wi-Fi (wlan0) came up')
    self.assertEqual(message({'link': 'ppp0', 'up': False, 'wasUp': True, 'closed': 3}),
                     'netwatchd: cellular (ppp0) went down; closed 3 connection(s) that were open on it')
    self.assertEqual(message({'link': 'wlan0', 'up': True, 'wasUp': True, 'closed': 1}),
                     'netwatchd: Wi-Fi (wlan0) moved to another network; closed 1 connection(s) left on the old one')
    self.assertEqual(message({}), 'netwatchd accepted a network change')
    self.assertEqual(message({'link': 'wlan0', 'closed': True}), 'netwatchd accepted a network change')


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


def test_configs_left_by_a_power_off_are_removed_when_the_supervisor_starts(tmp_path):
  for name in ('.frpc-old1.toml', '.frpc-old2.toml', 'remote-v1.json', 'frpc.toml'):
    (tmp_path / name).write_text('x')
  stop = threading.Event()
  stop.set()  # no loop pass: nothing is started
  remote_service.supervise_tunnel(stop, mock.Mock(root=tmp_path, read=lambda: None))
  assert sorted(p.name for p in tmp_path.iterdir()) == ['frpc.toml', 'remote-v1.json']
