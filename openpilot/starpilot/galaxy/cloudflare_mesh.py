"""Galaxy controls for the opt-in Cloudflare Mesh node.

All system work happens in scripts/cloudflare_mesh.sh (which elevates itself
with sudo); this module only reads state and runs that script as a background
job so a slow download never holds an HTTP request open.
"""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import threading

MESH_HOME = Path('/data/cloudflare-mesh')
UNIT = 'starpilot-cloudflare-mesh'
INTERFACE = 'CloudflareWARP'
ACTIONS = ('register', 'enable', 'disable', 'update', 'uninstall')
TOKEN_RE = re.compile(r'[A-Za-z0-9._~+/=-]{16,4096}')
JOB_TIMEOUT_S = 30 * 60
LOG_LINES = 12


class MeshRejected(ValueError):
  pass


class MeshBusy(RuntimeError):
  pass


def default_script():
  from openpilot.common.basedir import BASEDIR
  return Path(BASEDIR) / 'scripts' / 'cloudflare_mesh.sh'


def validate(payload):
  if type(payload) is not dict or type(payload.get('action')) is not str or payload['action'] not in ACTIONS:
    raise MeshRejected('Unknown Cloudflare Mesh action.')
  action = payload['action']
  if action == 'register':
    if set(payload) != {'action', 'token'} or type(payload['token']) is not str:
      raise MeshRejected('Paste the Mesh node token.')
    token = payload['token'].strip()
    if not TOKEN_RE.fullmatch(token):
      raise MeshRejected('That does not look like a Mesh node token.')
    return action, token
  if set(payload) != {'action'}:
    raise MeshRejected('Invalid Cloudflare Mesh request.')
  return action, None


class CloudflareMesh:
  def __init__(self, script=None, home=MESH_HOME, run=subprocess.run, popen=subprocess.Popen):
    self.script = Path(script) if script is not None else None
    self.home = Path(home)
    self._run = run
    self._popen = popen
    self._lock = threading.Lock()
    self._job = None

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
    try:
      lines = (self.home / 'root' / '.starpilot-installed').read_text().split()
    except (OSError, UnicodeError):
      return None
    return lines[-1] if len(lines) >= 2 else None

  def _mesh_ip(self):
    out = self._quiet(['ip', '-4', '-o', 'addr', 'show', 'dev', INTERFACE], timeout=3) or ''
    match = re.search(r'\binet (\d+\.\d+\.\d+\.\d+)/', out)
    return match.group(1) if match else None

  def _connection(self):
    out = self._quiet([str(self._script()), 'cli', 'status'])
    if out is None:
      return None
    match = re.search(r'Status update:\s*(.+)', out)
    return (match.group(1) if match else out.strip().splitlines()[0] if out.strip() else '')[:80] or None

  def snapshot(self):
    available = self._script().is_file()
    active = (self._quiet(['systemctl', 'is-active', UNIT], timeout=3) or '').strip() == 'active'
    with self._lock:
      job = dict(self._job) if self._job else None
    return {
      'available': available,
      'registered': (self.home / 'registered').is_file(),
      'enabled': (self.home / 'enabled').is_file(),
      'installedVersion': self._installed_version(),
      'running': active,
      'connection': self._connection() if active and available else None,
      'meshIp': self._mesh_ip() if active else None,
      'job': job,
    }

  def start(self, payload):
    action, token = validate(payload)
    script = self._script()
    if not script.is_file():
      raise MeshRejected('Cloudflare Mesh is not available in this build.')
    with self._lock:
      if self._job and self._job['state'] == 'running':
        raise MeshBusy('Another Cloudflare Mesh task is still running.')
      self._job = {'action': action, 'state': 'running', 'log': []}
    threading.Thread(target=self._work, args=(script, action, token), daemon=True,
                     name='cloudflare-mesh-' + action).start()
    return self.snapshot()

  def _work(self, script, action, token):
    state, output = 'failed', ''
    try:
      process = self._popen([str(script), action], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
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
      output = f'Could not run the Cloudflare Mesh script: {error}'
    if token:
      output = (output or '').replace(token, '[token]')
    lines = [line for line in (output or '').splitlines() if line.strip()][-LOG_LINES:]
    with self._lock:
      self._job = {**(self._job or {'action': action}), 'state': state, 'log': lines}
