"""Galaxy controls for the opt-in Cloudflare Tunnel (cloudflared) connector.

All system work happens in scripts/cloudflared_tunnel.sh (which elevates
itself with sudo); this module only reads state and runs that script as a
background job so a slow download never holds an HTTP request open.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import threading
import urllib.error
import urllib.request

TUNNEL_HOME = Path('/data/cloudflared')
UNIT = 'starpilot-cloudflared'
READY_URL = 'http://127.0.0.1:20241/ready'
ACTIONS = ('setup', 'protocol', 'enable', 'disable', 'update', 'uninstall')
PROTOCOLS = ('auto', 'http2', 'quic')
TOKEN_RE = re.compile(r'[A-Za-z0-9._~+/=-]{32,4096}')
JOB_TIMEOUT_S = 15 * 60
LOG_LINES = 12


class TunnelRejected(ValueError):
  pass


class TunnelBusy(RuntimeError):
  pass


def default_script():
  from openpilot.common.basedir import BASEDIR
  return Path(BASEDIR) / 'scripts' / 'cloudflared_tunnel.sh'


def _protocol(payload):
  protocol = payload.get('protocol', 'auto')
  if type(protocol) is not str or protocol not in PROTOCOLS:
    raise TunnelRejected('Choose auto, HTTP/2 or QUIC.')
  return protocol


def validate(payload):
  """Return (action, argument, token) for a request, or raise TunnelRejected."""
  if type(payload) is not dict or type(payload.get('action')) is not str or payload['action'] not in ACTIONS:
    raise TunnelRejected('Unknown Cloudflare Tunnel action.')
  action = payload['action']
  if action == 'setup':
    if not set(payload) <= {'action', 'token', 'protocol'} or type(payload.get('token')) is not str:
      raise TunnelRejected('Paste the tunnel token.')
    words = payload['token'].split()
    # The dashboard shows an install command ("cloudflared service install <token>"); the token is its last word.
    token = words[-1] if words else ''
    if not TOKEN_RE.fullmatch(token):
      raise TunnelRejected('That does not look like a Cloudflare Tunnel token.')
    return action, _protocol(payload), token
  if action == 'protocol':
    if set(payload) != {'action', 'protocol'}:
      raise TunnelRejected('Invalid Cloudflare Tunnel request.')
    return action, _protocol(payload), None
  if set(payload) != {'action'}:
    raise TunnelRejected('Invalid Cloudflare Tunnel request.')
  return action, None, None


def _read_ready(url=READY_URL, timeout=2):
  """Connections cloudflared holds to Cloudflare's edge (its /ready metrics endpoint), or None."""
  try:
    with urllib.request.urlopen(url, timeout=timeout) as response:
      body = response.read(4096)
  except urllib.error.HTTPError as error:  # 503 while no connection is up; the body still has the count
    try:
      body = error.read(4096)
    except OSError:
      return None
  except (OSError, ValueError):
    return None
  try:
    count = json.loads(body).get('readyConnections')
  except (ValueError, AttributeError):
    return None
  return count if type(count) is int and count >= 0 else None


class CloudflaredTunnel:
  def __init__(self, script=None, home=TUNNEL_HOME, run=subprocess.run, popen=subprocess.Popen, ready=_read_ready):
    self.script = Path(script) if script is not None else None
    self.home = Path(home)
    self._run = run
    self._popen = popen
    self._ready = ready
    self._lock = threading.Lock()
    self._job = None
    self._version = None

  def _script(self):
    if self.script is None:
      self.script = default_script()
    return self.script

  def _quiet(self, args, timeout=10):
    try:
      result = self._run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
      return None
    return result.stdout if result.returncode == 0 else None

  def _installed_version(self):
    binary = self.home / 'bin' / 'cloudflared'
    try:
      stamp = binary.stat().st_mtime_ns
    except OSError:
      return None
    if self._version and self._version[0] == stamp:
      return self._version[1]
    match = re.search(r'cloudflared version (\S+)', self._quiet([str(binary), '--version'], timeout=5) or '')
    version = match.group(1)[:40] if match else None
    self._version = (stamp, version)
    return version

  def _protocol(self):
    try:
      value = (self.home / 'protocol').read_text().strip()
    except (OSError, UnicodeError):
      return 'auto'
    return value if value in PROTOCOLS else 'auto'

  def snapshot(self):
    available = self._script().is_file()
    active = (self._quiet(['systemctl', 'is-active', UNIT], timeout=3) or '').strip() == 'active'
    with self._lock:
      job = dict(self._job) if self._job else None
    return {
      'available': available,
      'configured': (self.home / 'token').is_file(),
      'enabled': (self.home / 'enabled').is_file(),
      'installedVersion': self._installed_version(),
      'protocol': self._protocol(),
      'running': active,
      'connections': self._ready() if active else None,
      'job': job,
    }

  def start(self, payload):
    action, argument, token = validate(payload)
    script = self._script()
    if not script.is_file():
      raise TunnelRejected('Cloudflare Tunnel is not available in this build.')
    with self._lock:
      if self._job and self._job['state'] == 'running':
        raise TunnelBusy('Another Cloudflare Tunnel task is still running.')
      self._job = {'action': action, 'state': 'running', 'log': []}
    threading.Thread(target=self._work, args=(script, action, argument, token), daemon=True,
                     name='cloudflared-' + action).start()
    return self.snapshot()

  def _work(self, script, action, argument, token):
    state, output = 'failed', ''
    args = [str(script), action] + ([argument] if argument else [])
    try:
      process = self._popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)
      try:
        output, _ = process.communicate(input=(token + '\n') if token else '', timeout=JOB_TIMEOUT_S)
      except subprocess.TimeoutExpired:
        process.kill()
        output, _ = process.communicate()
        output = (output or '') + '\nTimed out.'
      else:
        state = 'succeeded' if process.returncode == 0 else 'failed'
    except (OSError, subprocess.SubprocessError) as error:
      output = f'Could not run the Cloudflare Tunnel script: {error}'
    if token:
      output = (output or '').replace(token, '[token]')
    lines = [line for line in (output or '').splitlines() if line.strip()][-LOG_LINES:]
    with self._lock:
      self._job = {**(self._job or {'action': action}), 'state': state, 'log': lines}
