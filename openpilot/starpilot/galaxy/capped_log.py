"""Size-capped, owner-only append logs beside the Galaxy pairing (frpc.log, remote-requests.log)."""

import os
from pathlib import Path
import stat
import threading
import time

LOG_MAX_BYTES = 256 * 1024  # per file, so a log and its .1 stay within 512 KiB
LOG_LINE_MAX = 2048


def _wall() -> float:
  return time.time()  # noqa: TID251 shown to the user as a wall-clock time


def _timestamp() -> str:
  now = _wall()
  return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now)) + f'.{int(now % 1 * 1000):03d}'


class CappedLog:
  """Owner-only append log that keeps one previous file once it reaches its cap."""

  def __init__(self, path: Path, max_bytes: int = LOG_MAX_BYTES):
    self.path = path
    self.max_bytes = max_bytes
    self._lock = threading.Lock()
    self._fd: int | None = None
    self._size = 0

  def _open(self) -> None:
    fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
      info = os.fstat(fd)
      if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError(f'{self.path.name} is not a private regular file')
      if info.st_mode & 0o077:
        os.fchmod(fd, 0o600)
    except BaseException:
      os.close(fd)
      raise
    self._fd, self._size = fd, info.st_size

  def _close(self) -> None:
    if self._fd is not None:
      try:
        os.close(self._fd)
      except OSError:
        pass
      self._fd = None

  def write(self, line: str) -> None:
    data = line.rstrip('\r\n').encode('utf-8', 'replace')[:LOG_LINE_MAX] + b'\n'
    with self._lock:
      try:
        if self._fd is None:
          self._open()
        if self._size and self._size + len(data) > self.max_bytes:
          self._close()
          os.replace(self.path, self.path.with_name(self.path.name + '.1'))
          self._open()
        assert self._fd is not None
        os.write(self._fd, data)
        self._size += len(data)
      except OSError:
        # A full or read-only /data must never stop the route itself.
        self._close()

  def close(self) -> None:
    with self._lock:
      self._close()
