"""Keep each browser module graph on one Galaxy build without touching authentication."""

from functools import lru_cache
import hashlib
from pathlib import Path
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
