from contextlib import closing
import gzip
import hashlib
import http.client
import posixpath
import re
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.parse import urljoin, urlsplit

from openpilot.starpilot.galaxy.http_server import _LocalHTTPHandler, _LocalHTTPServer
from openpilot.starpilot.galaxy.web_assets import _FIRST_ROUND_SPARE, IMMUTABLE, WebAssets, _module_imports
from openpilot.starpilot.galaxy.web_manifest import web_manifest

REVALIDATE = 'private, max-age=0, must-revalidate'
PRELOAD = re.compile(r'<link rel="modulepreload" href="([^"]+)">')
FIRST_ROUND = re.compile(r'\s(?:src|href)="(\./[^"]+)"')  # everything the page fetches before any script runs
# boot.js imports a stage list; app.js mixes real imports with look-alikes in comments, strings, templates and regexes.
BOOT_GRAPH = {
  'index.html': '<!doctype html>\n<html>\n<head>\n  <link rel="stylesheet" href="./css/galaxy.css">\n</head>\n<body>\n' +
                '  <script type="module" src="./js/boot.js"></script>\n</body>\n</html>\n',
  'js/boot.js': 'import { start } from "./startup.js"\nstart()\nimport("./connection.js").then(() => import("./app.js"))\n',
  'js/startup.js': 'export * from "./shared.js"\nexport function start() {}\n',
  'js/shared.js': 'export const shared = 1\n',
  'js/connection.js': 'export function retire() {}\n',
  'js/app.js': '\n'.join((
    'import {',
    '  named,',
    '  other,',
    "} from './named.js'",
    'import "../vendor/lib.js"',
    'export { shared } from "./shared.js"',
    '// import { fake } from "./fake-line.js"',
    '/* import "./fake-block.js" */',
    "const text = \"import fake from './fake-string.js'\"",
    'const template = `import fake from "./fake-template.js" ${"}"} export * from "./fake-template.js"`',
    "const quotes = /[\"'`]/g",
    'const ratio = 4 / 2 / 1',
    'const Page = () => import("./page.js")',
    '',
  )),
  'js/named.js': 'import { shared } from "./shared.js"\nexport const named = shared, other = 2\n',
  'vendor/lib.js': 'export default 1\n',
  'js/page.js': 'import "./page-only.js"\n',
  'js/page-only.js': 'export const lazy = true\n',
  **{f'js/fake-{kind}.js': 'export const fake = true\n' for kind in ('line', 'block', 'string', 'template')},
}


class Capture:
  """A handler stand-in that records what WebAssets.serve answered."""
  headers: dict = {}

  def __init__(self, connections=None):
    if connections is not None:
      self.server = SimpleNamespace(MAX_CONNECTIONS=connections)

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
    self.assertEqual(self.request(first + 'js/app.js')[0], 404)
    fresh = WebAssets(self.root)
    self.assertNotEqual(first, fresh.prefix)
    self.assets = fresh
    self.assertEqual(self.request(first + 'js/app.js')[0], 404)
    self.assertEqual(self.request(fresh.prefix + 'js/app.js')[2], b'export const build = "new";\n')
    self.assertEqual(WebAssets(self.root).prefix, fresh.prefix)

  def test_live_navigation_rebuilds_the_versioned_graph_after_frontend_edits(self):
    self.assets = WebAssets(self.root, live=True)
    status, _, body = self.request('/')
    self.assertEqual(status, 200)
    old_prefix = self.assets.prefix
    self.assertIn(('src=".' + old_prefix + 'js/boot.js"').encode(), body)
    (self.root / 'js/app.js').write_text('export const build = "live edit";\n')
    (self.root / 'js/new.js').write_text('export const added = true;\n')
    (self.root / 'css/galaxy.css').write_text('body { color: blue }')
    self.assertEqual(self.request(old_prefix + 'js/app.js')[0], 404)
    status, headers, body = self.request('/')
    self.assertEqual(status, 200)
    self.assertEqual(headers['Cache-Control'], 'no-store')
    fresh_prefix = self.assets.prefix
    self.assertNotEqual(old_prefix, fresh_prefix)
    self.assertIn(('src=".' + fresh_prefix + 'js/boot.js"').encode(), body)
    self.assertEqual(self.request(fresh_prefix + 'js/app.js')[2], b'export const build = "live edit";\n')
    self.assertEqual(self.request(fresh_prefix + 'js/new.js')[2], b'export const added = true;\n')
    self.assertEqual(self.request(fresh_prefix + 'css/galaxy.css')[2], b'body { color: blue }')
    self.assertEqual(self.request(old_prefix + 'js/boot.js')[0], 404)

  def test_etag_gzip_head_and_unversioned_compatibility(self):
    path = self.assets.prefix + 'js/boot.js'
    status, headers, packed = self.request(path, {'Accept-Encoding': 'gzip'})
    self.assertEqual(status, 200)
    self.assertEqual(gzip.decompress(packed), (self.root / 'js/boot.js').read_bytes())
    self.assertEqual(headers['Cache-Control'], 'private, max-age=31536000, immutable')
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
    stylesheets = ['vendor/bootstrap-icons/bootstrap-icons.min.css', 'css/galaxy.css']
    self.assertEqual([path for path in entries if path.endswith('.css')], ['.' + assets.prefix + path for path in stylesheets])
    self.assertEqual(sorted(path.relative_to(assets.root).as_posix() for path in assets.root.rglob('*.css')), sorted(stylesheets))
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
      elif path.endswith('.css'):
        resources = re.findall(r"""url\(["']((?:\.{1,2}/|fonts/)[^"']+)["']\)""", handler.body.decode())
        pending.extend(urljoin(url, value) for value in resources)
    self.assertGreater(len(visited), 80)
    # Native companion apps verify every unversioned download against this manifest.
    for entry in web_manifest(assets.root)['files']:
      assets.serve(handler, '/' + entry['path'])
      self.assertEqual(handler.status, 200, entry['path'])
      self.assertEqual(len(handler.body), entry['size'], entry['path'])
      self.assertEqual(hashlib.sha256(handler.body).hexdigest(), entry['sha256'], entry['path'])

  def test_every_client_keeps_versioned_files_while_stable_urls_revalidate(self):
    (self.root / 'sentry-push-worker.js').write_text('self.addEventListener("push", () => {})')
    path = self.assets.prefix + 'js/boot.js'
    self.assertEqual(self.request(path)[1]['Cache-Control'], IMMUTABLE)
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

  def test_an_edited_file_is_never_served_under_its_old_revision(self):
    self.server.remote_transport = True
    path = self.assets.prefix + 'js/app.js'
    self.assertEqual(self.request(path)[1]['Cache-Control'], IMMUTABLE)
    # Browsers keep versioned files for a year, so bytes the revision did not hash must not reach them.
    (self.root / 'js/app.js').write_text('export const build = "edited in place";\n')
    status, headers, body = self.request(path)
    self.assertEqual((status, headers['Cache-Control']), (404, 'no-store'))
    self.assertIn(b'Galaxy was updated', body)
    self.assets = WebAssets(self.root)
    self.assertNotEqual(self.assets.prefix + 'js/app.js', path)
    self.assertEqual(self.request(self.assets.prefix + 'js/app.js')[1]['Cache-Control'], IMMUTABLE)

  def write_web(self, files):
    for relative, content in files.items():
      target = self.root / relative
      target.parent.mkdir(parents=True, exist_ok=True)
      if isinstance(content, bytes):
        target.write_bytes(content)
      else:
        target.write_text(content)
    self.assets = WebAssets(self.root)

  def page(self):
    status, headers, body = self.request('/ExistingGalaxy01/')
    self.assertEqual((status, headers['Cache-Control']), (200, 'no-store'))
    return body.decode()

  def test_page_preloads_boot_and_app_graph_under_its_revision(self):
    self.write_web(BOOT_GRAPH)
    document = self.page()
    expected = ['js/boot.js', 'js/startup.js', 'js/shared.js', 'js/connection.js', 'js/app.js', 'js/named.js', 'vendor/lib.js']
    preloads = PRELOAD.findall(document)
    # Boot itself and its own imports first, then the stages it imports, each with its static graph; lazy pages stay lazy.
    self.assertEqual(preloads, ['.' + self.assets.prefix + module for module in expected])
    self.assertLess(document.rindex('modulepreload'), document.index('</head>'))
    self.assertIn('<script type="module" src=".' + self.assets.prefix + 'js/boot.js"></script>', document)
    for href in preloads:
      status, headers, _ = self.request(urlsplit(urljoin('https://galaxy.example/ExistingGalaxy01/', href)).path)
      self.assertEqual(status, 200, href)
      self.assertTrue(headers['Content-Type'].endswith('/javascript'), href)
    # A new revision reparses: the added import is preloaded under the new prefix.
    self.write_web({'js/connection.js': 'import "./migration.js"\n', 'js/migration.js': 'export {}\n'})
    self.assertEqual(PRELOAD.findall(self.page())[3:5], ['.' + self.assets.prefix + module for module in ('js/connection.js', 'js/migration.js')])

  def test_preloads_take_the_narrowest_whole_import_levels_the_listener_admits(self):
    # app.js's first level (named.js, vendor/lib.js) is wider than the deep.js level below it.
    self.write_web({**BOOT_GRAPH, 'js/named.js': 'import { shared } from "./shared.js"\nimport "./deep.js"\nexport const named = shared, other = 2\n',
                    'js/deep.js': 'export {}\n'})
    # The page fetches 2 files itself (galaxy.css, boot.js); preloads get what is left of a listener's connections.
    cases = {
      13: ['boot', 'startup', 'shared', 'connection', 'app', 'named', '../vendor/lib', 'deep'],
      # Each level spares one round trip, so the one-module levels win over the wider one above deep.js.
      12: ['boot', 'startup', 'shared', 'connection', 'app', 'deep'],
      # Ties keep page order; only levels that fit whole are taken.
      8: ['boot', 'startup', 'shared'],
      # Without room for any level, boot.js still leads: listing it costs no request.
      6: ['boot'],
      2: ['boot'],
    }
    for connections, expected in cases.items():
      with self.subTest(connections=connections):
        handler = Capture(connections=connections)
        self.assets.serve(handler, '/')
        document = handler.body.decode()
        self.assertEqual(PRELOAD.findall(document), ['.' + self.assets.prefix + posixpath.normpath('js/' + name + '.js') for name in expected])
        if connections >= 2 + _FIRST_ROUND_SPARE:
          self.assertLessEqual(len(set(FIRST_ROUND.findall(document))), connections - _FIRST_ROUND_SPARE)
    # A real listener has room for this whole graph.
    self.assertEqual(len(PRELOAD.findall(self.page())), 8)

  def test_unclear_module_graph_injects_no_preloads(self):
    (self.root.parent / 'outside.js').write_text('export {}\n')
    broken = {
      'unterminated string': 'const text = "never closed\nimport "./named.js"\n',
      'unterminated comment': '/* import "./named.js"\n',
      'missing module': 'import { gone } from "./missing.js"\n',
      'outside the web root': 'import outside from "../../outside.js"\n',
      'unversioned directory': 'import data from "../data/catalog.js"\n',
      'not UTF-8': b'import "./named.js"\n\xff\xfe\n',
    }
    self.write_web({**BOOT_GRAPH, 'data/catalog.js': 'export {}\n'})
    self.assertTrue(PRELOAD.findall(self.page()))
    for reason, source in broken.items():
      with self.subTest(reason=reason):
        self.write_web({'js/app.js': source})
        document = self.page()
        self.assertNotIn('modulepreload', document)
        self.assertIn('src=".' + self.assets.prefix + 'js/boot.js"', document)
    # Without a head to put them in, the page is served as before.
    self.write_web({**BOOT_GRAPH, 'index.html': '<script type="module" src="./js/boot.js"></script>'})
    self.assertEqual(self.page(), '<script type="module" src=".' + self.assets.prefix + 'js/boot.js"></script>')

  def test_import_scanner_skips_comments_strings_templates_and_regular_expressions(self):
    cases = {
      'import{a}from"./min.js";export*from"./all.js";export*as ns from"./ns.js"': (['./min.js', './all.js', './ns.js'], []),
      'import x, * as y from "./both.js"\nimport z, { w } from "./mixed.js"': (['./both.js', './mixed.js'], []),
      'export { local }\nexport const path = "./not-an-import.js"\nconsole.log(import.meta.url)': ([], []),
      'if (x) return /"import a from \'.\\/re.js\'"/.test(y)\nimport "./after-regex.js"': (['./after-regex.js'], []),
      'const half = total / 2 // import "./comment.js"\nimport "./after-division.js"': (['./after-division.js'], []),
      'const t = `${`${"`"}`}import "./nested.js"`\nimport("./stage.js")\nimport(name)': ([], ['./stage.js']),
      'const o = { import: 1, export: 2 }\no.import("./method.js")': ([], []),
    }
    for source, expected in cases.items():
      with self.subTest(source=source):
        self.assertEqual(_module_imports(source), expected)

  def test_shipped_page_preloads_what_boot_needs_before_the_app_mounts_within_a_listener(self):
    web = Path(__file__).resolve().parents[1] / 'web'
    assets = WebAssets(web)

    def page(connections=None):
      handler = Capture(connections=connections)
      assets.serve(handler, '/')
      document = handler.body.decode()
      return [href.removeprefix('.' + assets.prefix) for href in PRELOAD.findall(document)], set(FIRST_ROUND.findall(document))

    # An independent, line-based reading of the same graph: boot.js, the stages it imports, and their static imports.
    static = re.compile(r'^(?:import|(?:import|export)\b[^"\'();=]*?\bfrom)\s*["\'](\.{1,2}/[^"\']+)["\']', re.M)
    dynamic = re.compile(r'\bimport\(\s*["\'](\.{1,2}/[^"\']+)["\']\s*\)')

    def imports(module, pattern):
      return [posixpath.normpath(posixpath.join(posixpath.dirname(module), specifier))
              for specifier in pattern.findall((web / module).read_text())]

    def closure(*modules):
      graph, pending = set(), list(modules)
      while pending:
        module = pending.pop()
        if module not in graph:
          graph.add(module)
          pending.extend(imports(module, static))
      return graph

    stages = imports('js/boot.js', dynamic)
    graph = closure('js/boot.js', *stages)
    lazy = set(imports('js/app.js', dynamic)) - graph
    self.assertTrue({'js/logs.js', 'js/flm.js', 'js/vasm.js'} <= lazy)
    boot = closure('js/boot.js') - {'js/boot.js'}

    def round_trips(preloaded):
      """Module round trips before the app mounts: the first round fetches boot.js and the preloads; any other module
      arrives one round after the module importing it, and each stage boot.js imports starts once the previous one ends."""
      ready: dict[str, int] = {}
      end = 1
      for root in ('js/boot.js', *stages):
        start = end if root in preloaded or root == 'js/boot.js' else end + 1
        pending = [(start, root)]
        while pending:
          pending.sort()
          when, module = pending.pop(0)
          if module in ready:
            continue
          ready[module] = when
          end = max(end, when)
          pending.extend((when if target in preloaded else when + 1, target) for target in imports(module, static) if target not in ready)
      return end

    full, everything = page(10_000)
    self.assertEqual(set(full), graph)
    self.assertEqual(round_trips(set(full)), 1)
    preloads, first_round = page()
    self.assertEqual(len(preloads), len(set(preloads)))
    self.assertTrue(set(preloads) <= graph)
    # Pages app.js opens on demand stay lazy unless the startup graph imports them anyway.
    self.assertFalse(lazy & (set(preloads) | set(full)))
    # After the page's own app.js tag, boot and its imports come first so the boot screen isn't queued behind the app.
    self.assertEqual(preloads[:2], ['js/app.js', 'js/boot.js'])
    self.assertEqual(set(preloads[2:len(boot) + 2]), boot)
    self.assertTrue({'js/connection-migration.js', 'js/app.js'} <= set(preloads))
    # Everything the page fetches up front fits in a listener's connections, and still saves round trips.
    self.assertLess(len(first_round), len(everything))
    self.assertLessEqual(len(first_round), _LocalHTTPServer.MAX_CONNECTIONS - _FIRST_ROUND_SPARE)
    self.assertLess(round_trips(set(preloads)), round_trips({'js/boot.js'}))

  def test_version_prefix_never_grants_api_or_filesystem_access(self):
    (self.root.parent / 'private').write_text('not public')
    for relative in ('api/auth/session', 'index.html', 'js/../../private', 'js/%2e%2e/%2e%2e/private'):
      self.assertEqual(self.request(self.assets.prefix + relative)[0], 404)
    self.assertEqual(self.request('/../private')[0], 404)
    self.assertEqual(self.request('/js/missing.js')[0], 404)


class GalaxyListenersTest(unittest.TestCase):
  """The real listeners: every client keeps versioned files, and every page gets the preloads."""

  FIRESTAR = 'galaxy.firestar.link'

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

  def test_every_listener_keeps_versioned_files_and_preloads_the_boot_graph(self):
    lan = {'Host': f'127.0.0.1:{self.local.server_port}'}
    public = {'Host': 'galaxy.example.com'}
    listeners = (
      ('LAN', self.local, '', lan),
      ('Firestar', self.remote, f'/{self.slug}', {'Host': self.FIRESTAR}),
      ('Cloudflare', self.tunnel, '', public),
      ('Cloudflare on the main port', self.local, '', {**public, 'Cf-Connecting-Ip': '203.0.113.8'}),
    )
    for name, server, prefix, headers in listeners:
      with self.subTest(listener=name):
        status, response, body = self.get(server, prefix + '/', headers)
        self.assertEqual((status, response['Cache-Control']), (200, 'no-store'))
        document = body.decode()
        [version] = re.findall(r'<script type="module" src="(\./_assets/[0-9a-f]+/)js/boot\.js"', document)
        preloads = PRELOAD.findall(document)
        self.assertEqual(preloads[:2], [version + 'js/app.js', version + 'js/boot.js'])
        self.assertEqual(len(preloads), len(set(preloads)))
        self.assertTrue(all(href.startswith(version) for href in preloads))
        self.assertLessEqual(len(set(FIRST_ROUND.findall(document))), server.MAX_CONNECTIONS - _FIRST_ROUND_SPARE)
        app = version + 'js/app.js'
        self.assertIn(app, preloads)
        status, response, _ = self.get(server, prefix + app.removeprefix('.'), headers)
        self.assertEqual((status, response['Cache-Control']), (200, IMMUTABLE))
        status, response, _ = self.get(server, prefix + '/js/app.js', headers)
        self.assertEqual((status, response['Cache-Control']), (200, REVALIDATE))

  def first_round_at_once(self, server, prefix, host):
    """Every file the page fetches up front, each on its own connection opened at once and kept idle afterwards."""
    document = self.get(server, prefix + '/', {'Host': host})[2].decode()
    paths = [prefix + href.removeprefix('.') for href in sorted(set(FIRST_ROUND.findall(document)))]
    answers: dict[str, bytes] = {}
    connected = threading.Barrier(len(paths) + 1, timeout=10)
    answered = threading.Barrier(len(paths) + 1, timeout=10)

    def fetch(path):
      with socket.create_connection(('127.0.0.1', server.server_port), timeout=8) as connection:
        connected.wait()
        connection.sendall(f'GET {path} HTTP/1.1\r\nHost: {host}\r\nAccept-Encoding: gzip\r\n\r\n'.encode())
        answer = b''
        while len(answer) < 12 and (chunk := connection.recv(12 - len(answer))):
          answer += chunk
        answers[path] = answer
        answered.wait()  # idle in the proxy's pool until every request has its answer

    workers = [threading.Thread(target=fetch, args=(path,), daemon=True) for path in paths]
    for worker in workers:
      worker.start()
    connected.wait()
    answered.wait()
    for worker in workers:
      worker.join(5)
    return paths, answers

  def test_a_proxy_fetching_the_whole_first_round_at_once_is_never_dropped(self):
    """Over HTTP/2 the browser asks for the page's whole first round at once, and cloudflared or frps opens a connection
    to the listener for each request, then keeps it idle. A connection the listener can't admit in time is dropped."""
    for name, server, prefix, host in (('Firestar', self.remote, f'/{self.slug}', self.FIRESTAR), ('Cloudflare', self.tunnel, '', 'galaxy.example.com')):
      with self.subTest(listener=name):
        paths, answers = self.first_round_at_once(server, prefix, host)
        self.assertEqual(answers, dict.fromkeys(paths, b'HTTP/1.1 200'))


if __name__ == '__main__':
  unittest.main()
