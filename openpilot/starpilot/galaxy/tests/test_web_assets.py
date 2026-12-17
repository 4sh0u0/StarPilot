from contextlib import closing
import gzip
import hashlib
import http.client
import re
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import urljoin, urlsplit

from openpilot.starpilot.galaxy.http_server import _LocalHTTPHandler, _LocalHTTPServer
from openpilot.starpilot.galaxy.web_assets import IMMUTABLE, WebAssets
from openpilot.starpilot.galaxy.web_manifest import web_manifest

REVALIDATE = 'private, max-age=0, must-revalidate'

class Capture:
  """A handler stand-in that records what WebAssets.serve answered."""
  headers: dict = {}

  def __init__(self, tunnel=None):
    if tunnel is not None:
      self.via_tunnel = lambda: tunnel

  def respond(self, status, body, *_args, cache_control=None, **_kwargs):
    self.status, self.body, self.cache_control = status, body, cache_control

  def json(self, status, _value):
    self.status, self.body, self.cache_control = status, b'', 'no-store'


class TestWebAssets(unittest.TestCase):
  def setUp(self):
    self.temporary = tempfile.TemporaryDirectory()
    self.addCleanup(self.temporary.cleanup)
    self.root = Path(self.temporary.name) / 'web'
    (self.root / 'js').mkdir(parents=True)
    (self.root / 'css').mkdir()
    (self.root / 'js/boot.js').write_text('import "./app.js";\n' + '// shell\n' * 300)
    (self.root / 'js/app.js').write_text('export const build = "old";\n')
    (self.root / 'css/galaxy.css').write_text('body { color: purple }')
    (self.root / 'manifest.webmanifest').write_text('{"id":"./","start_url":"./","scope":"./"}')
    (self.root / 'index.html').write_text('<link rel="manifest" href="./manifest.webmanifest">\n' +
                                        '<link rel="stylesheet" href="./css/galaxy.css">\n' +
                                        '<script type="module" src="./js/boot.js"></script>')
    self.assets = WebAssets(self.root)
    test = self

    class Handler(_LocalHTTPHandler):
      def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith('/ExistingGalaxy01/'):
          path = path[len('/ExistingGalaxy01'):]
        test.assets.serve(self, path)

      do_HEAD = do_GET

    self.server = _LocalHTTPServer(('127.0.0.1', 0), Handler)
    self.worker = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
    self.worker.start()
    self.addCleanup(self.close)

  def close(self):
    self.server.shutdown()
    self.worker.join(2)
    self.server.server_close()

  def request(self, path, headers=None, method='GET'):
    with closing(http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=2)) as connection:
      connection.request(method, path, headers=headers or {})
      response = connection.getresponse()
      return response.status, dict(response.getheaders()), response.read()

  def test_html_refreshes_graph_without_touching_pairing_or_manifest_identity(self):
    for cookie in ('galaxy_session=ExistingGalaxy01%3A' + 'a' * 64, 'galaxy_session=multi-device-placeholder'):
      status, headers, body = self.request('/ExistingGalaxy01/', {'Cookie': cookie, 'If-None-Match': '"old"'})
      self.assertEqual(status, 200)
      self.assertEqual(headers['Cache-Control'], 'no-store')
      self.assertNotIn('Set-Cookie', headers)
      self.assertNotIn('Clear-Site-Data', headers)
      self.assertIn(b'href="./manifest.webmanifest"', body)
      self.assertIn(('src=".' + self.assets.prefix + 'js/boot.js"').encode(), body)
      self.assertIn(('href=".' + self.assets.prefix + 'css/galaxy.css"').encode(), body)
      boot = urljoin('https://galaxy.example/ExistingGalaxy01/', '.' + self.assets.prefix + 'js/boot.js')
      app = urljoin(boot, './app.js')
      self.assertEqual(self.request(urlsplit(app).path)[2], b'export const build = "old";\n')

  def test_changed_transitive_module_changes_all_asset_urls(self):
    first = self.assets.prefix
    (self.root / 'js/app.js').write_text('export const build = "new";\n')
    fresh = WebAssets(self.root)
    self.assertNotEqual(first, fresh.prefix)
    self.assets.prefix = fresh.prefix
    self.assertEqual(self.request(first + 'js/app.js')[0], 404)
    self.assertEqual(self.request(fresh.prefix + 'js/app.js')[2], b'export const build = "new";\n')
    self.assertEqual(WebAssets(self.root).prefix, fresh.prefix)

  def test_etag_gzip_head_and_unversioned_compatibility(self):
    path = self.assets.prefix + 'js/boot.js'
    status, headers, packed = self.request(path, {'Accept-Encoding': 'gzip'})
    self.assertEqual(status, 200)
    self.assertEqual(gzip.decompress(packed), (self.root / 'js/boot.js').read_bytes())
    self.assertEqual(headers['Cache-Control'], 'private, max-age=0, must-revalidate')
    self.assertEqual(headers['Vary'], 'Accept-Encoding')
    status, _, body = self.request(path, {'Accept-Encoding': 'gzip', 'If-None-Match': headers['ETag']})
    self.assertEqual((status, body), (304, b''))
    self.assertEqual(self.request(path, method='HEAD')[2], b'')
    self.assertEqual(self.request('/js/app.js')[0], 200)
    self.assertEqual(self.request('/index.html')[2], (self.root / 'index.html').read_bytes())
    self.assertEqual(self.request('/ExistingGalaxy01/index.html')[2], (self.root / 'index.html').read_bytes())
    self.assertEqual(self.request('/manifest.webmanifest')[2], (self.root / 'manifest.webmanifest').read_bytes())

  def test_shipped_module_graph_resolves_under_one_version(self):
    assets = WebAssets(Path(__file__).resolve().parents[1] / 'web')
    handler = Capture()
    assets.serve(handler, '/')
    document = handler.body.decode()
    entries = re.findall(r'(?:src|href)="(\./_assets/[^" ]+)"', document)
    self.assertGreater(len(entries), 4)
    pending = [urljoin('http://localhost/', path) for path in entries]
    visited = set()
    while pending:
      url = pending.pop()
      if url in visited:
        continue
      visited.add(url)
      path = urlsplit(url).path
      self.assertTrue(path.startswith(assets.prefix))
      assets.serve(handler, path)
      self.assertEqual(handler.status, 200, url)
      if path.endswith('.js'):
        imports = re.findall(r"(?:from\s+|import\s*\(\s*|import\s+)[\"'](\.{1,2}/[^\"']+)[\"']", handler.body.decode())
        pending.extend(urljoin(url, value) for value in imports)
    self.assertGreater(len(visited), 80)
    # Native companion apps verify every unversioned download against this manifest.
    for entry in web_manifest(assets.root)['files']:
      assets.serve(handler, '/' + entry['path'])
      self.assertEqual(handler.status, 200, entry['path'])
      self.assertEqual(len(handler.body), entry['size'], entry['path'])
      self.assertEqual(hashlib.sha256(handler.body).hexdigest(), entry['sha256'], entry['path'])

  def test_tunnel_clients_keep_versioned_files_while_direct_clients_revalidate(self):
    (self.root / 'sentry-push-worker.js').write_text('self.addEventListener("push", () => {})')
    path = self.assets.prefix + 'js/boot.js'
    self.assertEqual(self.request(path)[1]['Cache-Control'], REVALIDATE)
    for transport in ('remote_transport', 'tunnel_transport'):
      with self.subTest(transport=transport):
        setattr(self.server, transport, True)
        try:
          status, headers, _ = self.request(path, {'Accept-Encoding': 'gzip'})
          self.assertEqual((status, headers['Cache-Control']), (200, IMMUTABLE))
          # A browser holding a copy from before this change upgrades it from the 304.
          status, headers, _ = self.request(path, {'Accept-Encoding': 'gzip', 'If-None-Match': headers['ETag']})
          self.assertEqual((status, headers['Cache-Control']), (304, IMMUTABLE))
          self.assertEqual(self.request('/ExistingGalaxy01/')[1]['Cache-Control'], 'no-store')
          # Stable URLs (companion downloads, the install manifest, the push worker and its scope) keep revalidating.
          for unversioned in ('/js/boot.js', '/index.html', '/manifest.webmanifest', '/sentry-push-worker.js'):
            status, headers, _ = self.request(unversioned)
            self.assertEqual((status, headers['Cache-Control']), (200, REVALIDATE), unversioned)
          status, headers, body = self.request('/_assets/' + '0' * 24 + '/js/boot.js')
          self.assertEqual((status, headers['Cache-Control']), (404, 'no-store'))
          self.assertIn(b'Galaxy was updated', body)
        finally:
          delattr(self.server, transport)

  def test_cloudflare_requests_on_the_main_listener_count_as_tunnel(self):
    for handler, expected in ((Capture(tunnel=True), IMMUTABLE), (Capture(tunnel=False), None), (Capture(), None)):
      self.assets.serve(handler, self.assets.prefix + 'js/boot.js')
      self.assertEqual((handler.status, handler.cache_control), (200, expected))

  def test_tunnel_never_keeps_bytes_its_revision_did_not_hash(self):
    self.server.remote_transport = True
    path = self.assets.prefix + 'js/app.js'
    self.assertEqual(self.request(path)[1]['Cache-Control'], IMMUTABLE)
    # A file edited under a running server (./dev galaxy --live) is served, but never kept under the old revision.
    (self.root / 'js/app.js').write_text('export const build = "edited in place";\n')
    status, headers, body = self.request(path)
    self.assertEqual((status, body), (200, b'export const build = "edited in place";\n'))
    self.assertEqual(headers['Cache-Control'], REVALIDATE)
    self.assets = WebAssets(self.root)
    self.assertNotEqual(self.assets.prefix + 'js/app.js', path)
    self.assertEqual(self.request(self.assets.prefix + 'js/app.js')[1]['Cache-Control'], IMMUTABLE)

  def test_version_prefix_never_grants_api_or_filesystem_access(self):
    (self.root.parent / 'private').write_text('not public')
    for relative in ('api/auth/session', 'index.html', 'js/../../private', 'js/%2e%2e/%2e%2e/private'):
      self.assertEqual(self.request(self.assets.prefix + relative)[0], 404)
    self.assertEqual(self.request('/../private')[0], 404)
    self.assertEqual(self.request('/js/missing.js')[0], 404)


class GalaxyListenersTest(unittest.TestCase):
  """The real listeners: only the Firestar and Cloudflare tunnels keep versioned files."""

  def setUp(self):
    from openpilot.starpilot.galaxy.access import GalaxyAccessOwner
    from openpilot.starpilot.galaxy.remote import RemotePairing
    from openpilot.starpilot.galaxy.server import make_remote_server, make_server, make_tunnel_server
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    claim_path = mock.patch('openpilot.starpilot.galaxy_bluetooth.bridge.claim.CLAIM_PATH', Path(temporary.name) / 'claim.json')
    claim_path.start()
    self.addCleanup(claim_path.stop)
    root = Path(temporary.name)
    pairing = RemotePairing(root / 'pairing')
    self.slug = pairing.pair(hashlib.sha256(b'password123').hexdigest())
    self.local = make_server(port=0, owner=GalaxyAccessOwner(root / 'credentials'), remote_pairing=pairing, parked=lambda: True)
    self.remote = make_remote_server(self.local, port=0)
    self.tunnel = make_tunnel_server(self.local, port=0)
    for server in (self.local, self.remote, self.tunnel):
      worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
      worker.start()
      self.addCleanup(self.close, server, worker)

  @staticmethod
  def close(server, worker):
    server.shutdown()
    worker.join(2)
    server.server_close()

  def get(self, server, path, headers):
    with closing(http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)) as connection:
      connection.request('GET', path, headers=headers)
      response = connection.getresponse()
      return response.status, dict(response.getheaders()), response.read()

  def test_only_tunnels_keep_versioned_files(self):
    lan = {'Host': f'127.0.0.1:{self.local.server_port}'}
    public = {'Host': 'galaxy.example.com'}
    listeners = (
      ('LAN', self.local, '', lan, REVALIDATE),
      ('Firestar', self.remote, f'/{self.slug}', {'Host': 'galaxy.firestar.link'}, IMMUTABLE),
      ('Cloudflare', self.tunnel, '', public, IMMUTABLE),
      ('Cloudflare on the main port', self.local, '', {**public, 'Cf-Connecting-Ip': '203.0.113.8'}, IMMUTABLE),
    )
    for name, server, prefix, headers, cache_control in listeners:
      with self.subTest(listener=name):
        status, response, body = self.get(server, prefix + '/', headers)
        self.assertEqual((status, response['Cache-Control']), (200, 'no-store'))
        [version] = re.findall(r'<script type="module" src="(\./_assets/[0-9a-f]+/)js/boot\.js"', body.decode())
        app = version + 'js/app.js'
        status, response, _ = self.get(server, prefix + app.removeprefix('.'), headers)
        self.assertEqual((status, response['Cache-Control']), (200, cache_control))
        status, response, _ = self.get(server, prefix + '/js/app.js', headers)
        self.assertEqual((status, response['Cache-Control']), (200, REVALIDATE))


if __name__ == '__main__':
  unittest.main()
