"""Keep each browser module graph on one Galaxy build without touching authentication."""

from functools import lru_cache
import hashlib
from pathlib import Path
import posixpath
import re
import stat
from urllib.parse import unquote

from openpilot.starpilot.galaxy.http_server import static_asset

# A versioned URL names exact bytes, so a tunnel browser can reuse it without a round trip to the comma.
IMMUTABLE = 'private, max-age=31536000, immutable'


@lru_cache(maxsize=4)
def _revision(files):
  digest = hashlib.sha256()
  contents = {}
  for relative, path, _identity in files:
    content = hashlib.sha256(Path(path).read_bytes()).digest()
    digest.update(relative.encode() + b'\0')
    digest.update(content)
    contents[relative] = content.hex()
  return digest.hexdigest()[:24], contents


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


@lru_cache(maxsize=4)
def _boot_preloads(root, _prefix):
  """modulepreload tags for every module the page imports before the app mounts, or nothing if the graph is unclear.

  The browser otherwise discovers this graph one import level per round trip. The entry scripts' literal dynamic
  imports are boot stages (app.js), so their static graphs count too; deeper dynamic imports are lazy pages and don't.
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

  order: dict[str, None] = {}

  def walk(module):
    pending = [module]
    while pending:
      current = pending.pop()
      if current not in order:
        order[current] = None
        pending.extend(reversed(imports(current, 0)))

  try:
    entries = _MODULE_SCRIPT.findall((web / 'index.html').read_text(encoding='utf-8'))
    for entry in entries:
      if not _MODULE_PATH.fullmatch(entry):
        raise ValueError(f'Unexpected module script {entry!r}')
      walk(entry)
    for entry in entries:
      for stage in imports(entry, 1):
        walk(stage)
  except (OSError, ValueError):
    return b''
  for entry in entries:
    order.pop(entry, None)  # the page's own script tag already fetches it
  return ''.join(f'  <link rel="modulepreload" href="./{module}">\n' for module in order).encode()


class WebAssets:
  def __init__(self, root):
    self.root = Path(root).resolve()
    files = []
    for path in sorted(self.root.rglob('*')):
      if path.is_file() and path.resolve().is_relative_to(self.root):
        info = path.stat()
        files.append((path.relative_to(self.root).as_posix(), str(path), (info.st_ino, info.st_mtime_ns, info.st_size)))
    revision, contents = _revision(tuple(files))
    self.prefix = '/_assets/' + revision + '/'
    self._contents = (self.prefix, contents)

  def serve(self, handler, path):
    versioned = path.startswith('/_assets/')
    prefix = self.prefix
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
      body, packed, content_type, plain_etag, packed_etag = static_asset(str(target), (info.st_ino, info.st_mtime_ns, info.st_size))
      if target == self.root / 'index.html' and versioned:
        raise FileNotFoundError
      if path == '/':
        # Companion manifest downloads /index.html verbatim. Only browser navigation is rewritten.
        # Manifest and worker URLs stay stable so installed apps and push keep their identity.
        head = body.find(b'</head>')
        preloads = _boot_preloads(str(self.root), prefix) if head >= 0 else b''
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
    handler.respond(304 if unchanged else 200, b'' if unchanged else payload, content_type, asset_headers=headers,
                    cache_control=IMMUTABLE if versioned and self._immutable(handler, prefix, target, plain_etag) else None)

  def _immutable(self, handler, prefix, target, plain_etag):
    """Only tunnel clients keep versioned files, and only the bytes this revision hashed.

    Direct pages keep revalidating: that is cheap on the LAN, and `./dev galaxy --live` edits files under a running
    server's unchanged revision.
    """
    server = getattr(handler, 'server', None)
    via_tunnel = getattr(handler, 'via_tunnel', None)
    if not (getattr(server, 'remote_transport', False) or getattr(server, 'tunnel_transport', False) or
            (callable(via_tunnel) and via_tunnel())):
      return False
    revision, contents = self._contents
    return revision == prefix and plain_etag == '"' + contents.get(target.relative_to(self.root).as_posix(), '') + '"'
