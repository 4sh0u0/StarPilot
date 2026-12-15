"""Read the device's shared language and expose its existing openpilot catalog."""

import gzip
import json
from functools import lru_cache

from openpilot.starpilot.galaxy.localization_settings import LANGUAGES
from openpilot.starpilot.saved_source import read_saved
from openpilot.system.ui.lib.multilang import load_catalog


@lru_cache(maxsize=1)
def catalog(code):
  if code == "en":
    return {}
  messages, _ = load_catalog(code)
  return {source: translated for source, translated in messages.items() if translated and source != translated}


@lru_cache(maxsize=1)
def compressed_catalog(code):
  """The full snapshot for code as gzip JSON: CJK catalogs pass 1 MB as plain JSON and Galaxy allows the request 4 seconds."""
  body = json.dumps({"language": code, "messages": catalog(code)}, ensure_ascii=False, allow_nan=False).encode()
  return gzip.compress(body, compresslevel=6, mtime=0)


def language_snapshot(params, previous=""):
  raw, readable = read_saved(params, "LanguageSetting", 32)
  code = (raw or b"en").decode("utf-8", errors="replace").removeprefix("main_")
  code = code if readable and code in LANGUAGES.values() else "en"
  return {"language": code, **({} if previous == code else {"messages": catalog(code)})}
