"""Keep each browser module graph on one Galaxy build without touching authentication."""

from functools import lru_cache
import hashlib
from pathlib import Path
import posixpath
import re
import stat
from urllib.parse import unquote

from openpilot.starpilot.galaxy.http_server import _LocalHTTPServer, static_asset

# A versioned URL names exact bytes (serve checks them against the scanned revision), so a browser reuses it without a
# round trip to the comma.
IMMUTABLE = 'private, max-age=31536000, immutable'


def _identity(info):
  return info.st_ino, info.st_mtime_ns, info.st_size


@lru_cache(maxsize=4)
def _revision(files):
  digest = hashlib.sha256()
  for relative, path, _identity in files:
    digest.update(relative.encode() + b'\0')
    digest.update(hashlib.sha256(Path(path).read_bytes()).digest())
  return digest.hexdigest()[:24]


# Just enough JavaScript lexing to find module imports outside comments, strings, templates and regular expressions.
_KEYWORD = r'(?<![\w$.])(?:import|export)(?![\w$])'
_CODE = re.compile(r'//|/\*|["\'`/]|' + _KEYWORD)
_SUBSTITUTION = re.compile(r'//|/\*|["\'`/{}]|' + _KEYWORD)  # code inside a template's ${...}
_STRING = {quote: re.compile(quote + r'(?:[^' + quote + r'\\\r\n]|\\[\s\S])*' + quote) for quote in '"\''}
_TEMPLATE = re.compile(r'(?:[^`\\$]|\\[\s\S]|\$(?!\{))*(`|\$\{)')  # template text up to its end or next ${
_REGEX = re.compile(r'/(?:[^/\\\[\r\n]|\\.|\[(?:[^\]\\\r\n]|\\.)*\])+/[A-Za-z]*')
_REGEX_AFTER = frozenset(('await', 'case', 'delete', 'do', 'else', 'in', 'instanceof', 'new', 'of', 'return', 'throw', 'typeof', 'void', 'yield'))
_SPECIFIER = r'\s*(["\'])([^"\'\\\r\n]*)\1'
_STATIC = re.compile(r'(?:import(?:\s*(?:[\w$]+\s*,\s*)?(?:\*\s*as\s+[\w$]+|\{[^}]*\})\s*from|\s+[\w$]+\s+from)?|' +
                     r'export\s*(?:\*(?:\s*as\s+[\w$]+)?|\{[^}]*\})\s*from)' + _SPECIFIER)
_DYNAMIC = re.compile(r'import\s*\(' + _SPECIFIER + r'\s*\)')
_MODULE_SCRIPT = re.compile(r'<script\b(?=[^>]*\stype="module")[^>]*\ssrc="\./([^"]+)"')
_MODULE_PATH = re.compile(r'(?:js|css|vendor|assets)(?:/[\w.-]+)+\.m?js')
_PAGE_PRELOAD = re.compile(r'<link rel="modulepreload" href="\./([^"]+)"')
_PAGE_FETCH = re.compile(r'\s(?:src|href)="\./([^"]+)"')  # files the page itself fetches in its first round
# What else can hold a listener connection during the page's first round: files its stylesheets pull in (the icon
# font, images) and a spare.
_FIRST_ROUND_SPARE = 4


def _regex_allowed(source, slash):
  """Whether this slash opens a regular expression rather than dividing, judged by the token before it."""
  end = slash
  while end and source[end - 1] in ' \t\r\n':
    end -= 1
  if not end:
    return True
  last = source[end - 1]
  if last in ')]"\'`':
    return False
  if last.isalnum() or last in '_$':
    start = end - 1
    while start and (source[start - 1].isalnum() or source[start - 1] in '_$'):
      start -= 1
    return source[start:end] in _REGEX_AFTER
  return True


def _module_imports(source):
  """Specifiers of static imports and re-exports, and of literal dynamic import() calls, in one module's source."""
  static, dynamic = [], []
  depths = []  # open braces inside each enclosing template ${...}
  index = 0
  end = max(source.rfind('import'), source.rfind('export')) + len('import')  # nothing to find past the last keyword
  while match := (_SUBSTITUTION if depths else _CODE).search(source, index, end):
    token, index = match[0], match.end()
    if token == '//':
      newline = source.find('\n', index)
      index = len(source) if newline < 0 else newline
    elif token == '/*':
      close = source.find('*/', index)
      if close < 0:
        raise ValueError('Unterminated comment')
      index = close + 2
    elif token in ('"', "'"):
      literal = _STRING[token].match(source, match.start())
      if literal is None:
        raise ValueError('Unterminated string')
      index = literal.end()
    elif token == '`' or (token == '}' and depths[-1] == 0):
      if token == '}':
        depths.pop()
      text = _TEMPLATE.match(source, index)
      if text is None:
        raise ValueError('Unterminated template')
      index = text.end()
      if text[1] == '${':
        depths.append(0)
    elif token in ('{', '}'):
      depths[-1] += 1 if token == '{' else -1
    elif token == '/':
      if _regex_allowed(source, match.start()):
        literal = _REGEX.match(source, match.start())
        if literal is None:
          raise ValueError('Unterminated regular expression')
        index = literal.end()
    elif found := _STATIC.match(source, match.start()):
      static.append(found[2])
      index = found.end()
    elif found := _DYNAMIC.match(source, match.start()):
      dynamic.append(found[2])
      index = found.end()
  return static, dynamic


@lru_cache(maxsize=8)
def _boot_preloads(root, _prefix, connections):
  """modulepreload tags that spare the page import round trips, or nothing if the graph is unclear.

  The browser otherwise discovers this graph one import level per round trip: boot.js's static imports, then each
  stage it imports dynamically (app.js) with its static graph. Deeper dynamic imports are lazy pages and don't count.

  Every preload joins the page's first round of requests. Behind an HTTP/2 front (Cloudflare, or a gateway in front of
  frps) each of those is its own connection to the listener, which admits ``connections`` at once; the rest wait for a
  slot up to REQUEST_TIMEOUT and are then dropped. A level spares its round trip only when all of it is preloaded, so
  whole levels are chosen, narrowest first, while the first round fits.

  The entry script leads the list. Its own tag at the end of the page would otherwise queue it behind every preload,
  and listing it costs no extra request. Modules the page already preloads itself are left out.
  """
  web = Path(root)
  modules: dict[str, tuple[list[str], list[str]]] = {}

  def imports(module, kind):
    if module not in modules:
      modules[module] = _module_imports((web / module).read_text(encoding='utf-8'))
    resolved = []
    for specifier in modules[module][kind]:
      if not specifier.startswith(('./', '../')):
        continue  # bare and absolute specifiers aren't part of this build's versioned graph
      target = posixpath.normpath(posixpath.join(posixpath.dirname(module), specifier))
      if not _MODULE_PATH.fullmatch(target) or not (web / target).is_file():
        raise ValueError(f'Unexpected module import {specifier!r}')
      resolved.append(target)
    return resolved

  seen: set[str] = set()

  def levels(tops) -> list[list[str]]:
    """The not yet seen graph below ``tops``, one list per round trip the browser would take to discover it."""
    found, level = [], [module for module in dict.fromkeys(tops) if module not in seen]
    seen.update(level)
    while level:
      found.append(level)
      deeper = []
      for module in level:
        for target in imports(module, 0):
          if target not in seen:
            seen.add(target)
            deeper.append(target)
      level = deeper
    return found

  try:
    page = (web / 'index.html').read_text(encoding='utf-8')
    entries = _MODULE_SCRIPT.findall(page)
    for entry in entries:
      if not _MODULE_PATH.fullmatch(entry):
        raise ValueError(f'Unexpected module script {entry!r}')
    graph = levels(entries)
    for entry in entries:
      for stage in imports(entry, 1):
        graph += levels([stage])
  except (OSError, ValueError):
    return b''
  chosen = set(entries)
  budget = connections - len(set(_PAGE_FETCH.findall(page))) - _FIRST_ROUND_SPARE
  preloaded = set(_PAGE_PRELOAD.findall(page))
  graph = [[module for module in level if module not in preloaded] for level in graph]
  for level in sorted(graph[1:], key=len):
    if len(level) > budget:
      break
    budget -= len(level)
    chosen.update(level)
  return ''.join(f'  <link rel="modulepreload" href="./{module}">\n' for level in graph for module in level if module in chosen).encode()


class WebAssets:
  def __init__(self, root, *, live=False):
    self.root = Path(root).resolve()
    self.live = live
    self._snapshot = self._scan()

  def _scan(self):
    files = []
    for path in sorted(self.root.rglob('*')):
      if path.is_file() and path.resolve().is_relative_to(self.root):
        files.append((path.relative_to(self.root).as_posix(), str(path), _identity(path.stat())))
    return ({relative: identity for relative, _, identity in files}, '/_assets/' + _revision(tuple(files)) + '/')

  @property
  def identities(self):
    return self._snapshot[0]

  @property
  def prefix(self):
    return self._snapshot[1]

  def serve(self, handler, path):
    # Host live mode mirrors edits without restarting for frontend files. Refresh the
    # whole snapshot on navigation, while each individual graph remains versioned.
    if self.live and path == '/':
      try:
        self._snapshot = self._scan()
      except OSError:
        pass  # A concurrent edit can disappear during scanning; retain the last snapshot.
    identities, prefix = self._snapshot
    versioned = path.startswith('/_assets/')
    if versioned:
      if not path.startswith(prefix):
        handler.json(404, {'error': 'Galaxy was updated. Refresh this page.'})
        return
      relative = path[len(prefix):]
      if not relative.startswith(('js/', 'css/', 'vendor/', 'assets/')):
        handler.json(404, {'error': 'Page unavailable'})
        return
      path = '/' + relative
    try:
      target = (self.root / unquote(path).lstrip('/')).resolve()
      if path == '/':
        target = self.root / 'index.html'
      if not target.is_relative_to(self.root):
        raise FileNotFoundError
      info = target.stat()
      if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError
      identity = _identity(info)
      if versioned and identities.get(unquote(relative)) != identity:
        handler.json(404, {'error': 'Galaxy was updated. Refresh this page.'})
        return
      body, packed, content_type, plain_etag, packed_etag = static_asset(str(target), identity)
      if versioned and _identity(target.stat()) != identity:
        handler.json(404, {'error': 'Galaxy was updated. Refresh this page.'})
        return
      if path == '/':
        # Companion manifest downloads /index.html verbatim. Only browser navigation is rewritten.
        # Manifest and worker URLs stay stable so installed apps and push keep their identity.
        head = body.find(b'</head>')
        connections = getattr(getattr(handler, 'server', None), 'MAX_CONNECTIONS', None)
        if not isinstance(connections, int):
          connections = _LocalHTTPServer.MAX_CONNECTIONS
        preloads = _boot_preloads(str(self.root), prefix, connections) if head >= 0 else b''
        if preloads:
          body = body[:head] + preloads + body[head:]
        body = re.sub(rb'((?:src|href)="\./)(?=(?:js|css|vendor|assets)/)',
                      lambda match: match[1] + prefix.lstrip('/').encode(), body)
        handler.respond(200, body, content_type, cache_control='no-store')
        return
    except (OSError, ValueError):
      handler.json(404, {'error': 'Page unavailable'})
      return
    encodings = [entry.strip() for entry in handler.headers.get('Accept-Encoding', '').lower().split(',')]
    compressed = 'gzip' in encodings and packed is not body
    payload = packed if compressed else body
    etag = packed_etag if compressed else plain_etag
    headers = {'ETag': etag, 'Vary': 'Accept-Encoding'}
    if compressed:
      headers['Content-Encoding'] = 'gzip'
    unchanged = handler.headers.get('If-None-Match') == etag
    cache_control = IMMUTABLE if versioned else None
    handler.respond(304 if unchanged else 200, b'' if unchanged else payload, content_type,
                    asset_headers=headers, cache_control=cache_control)
