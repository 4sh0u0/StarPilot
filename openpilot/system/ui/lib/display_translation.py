"""Translate already formatted display text without changing interpolated values."""

import re
from string import Formatter


class DisplayText(str):
  """A translated or literal display value; never translate it a second time."""
  def format(self, *args, **kwargs):
    return DisplayText(super().format(*args, **kwargs))

  def lower(self):
    return DisplayText(super().lower())

  def upper(self):
    return DisplayText(super().upper())

  def replace(self, old, new, count=-1):
    return DisplayText(super().replace(old, new, count))

  def __getitem__(self, key):
    return DisplayText(super().__getitem__(key))

  def split(self, sep=None, maxsplit=-1):
    return [DisplayText(value) for value in super().split(sep, maxsplit)]


def parts(text):
  result, auto = [], 0
  for literal, field, _, _ in Formatter().parse(text):
    key = str(auto) if field == '' else field
    result.append((literal, key))
    if field == '':
      auto += 1
  return result


STOP_WORDS = frozenset(('to', 'of', 'in', 'on', 'at', 'by', 'for', 'or', 'and', 'a', 'the'))
# A number with an optional short unit ("-20", "0.3 mi", "50%"): the leading values of a stop-word-only template.
NUMERIC = re.compile(r'[-+\u2212]?(?:\d[\d.,:]*|[.,]\d+)(?:\s?[^\s\d]{1,6})?')
SENTENCE_BREAK = re.compile(r'[.!?\u2026]\s+\S')
SENTENCE_END = re.compile(r'[.!?](\s+)(?=\S)')
CJK_EDGE = '[\u3000-\u303f\u3040-\u30ff\u3400-\u9fff\uff00-\uffef]'
# A full-width stop already spaces the next sentence, even when that one stays in English.
CJK_STOP = '[\u3002\uff01\uff1f\uff1b\uff1a]$'
MAX_SENTENCES = 16


def display_templates(messages):
  grouped = {}
  for source, translated in sorted(messages.items(), key=lambda item: (-len(re.sub(r"\{[^{}]*\}", "", item[0])), len(re.findall(r"\{[^{}]*\}", item[0])))):
    if not translated or '{' not in source:
      continue
    try:
      source_parts, target_parts = parts(source), parts(translated)
    except ValueError:
      continue
    keys = [key for _, key in source_parts if key is not None]
    if not keys or sorted(keys) != sorted(key for _, key in target_parts if key is not None):
      continue
    prefix = source_parts[0][0]
    pattern = ''.join(re.escape(literal) + (r'([^\n]*?)' if key is not None else '') for literal, key in source_parts)
    words = re.findall(r"[a-z]+", ''.join(literal for literal, _ in source_parts).lower())
    generic = not any(word not in STOP_WORDS for word in words)
    # A field glued to a word ("day{}") only takes a plural or punctuation suffix.
    glued = tuple(bool(literal) and literal[-1].isalpha() for literal, key in source_parts if key is not None)
    grouped.setdefault(prefix[:1], []).append((prefix, re.compile('^' + pattern + '$'), keys, target_parts, generic, glued))
  # Mici and Umbra lower-case labels and Galaxy composes title-case ones: whole strings also match case-insensitively.
  grouped[None] = folded = {}
  for source, translated in messages.items():
    # A name the catalog keeps as written ("galaxy" -> "galaxy") must not re-case another spelling of it.
    if translated and '{' not in source and translated.lower() != source.lower():
      folded.setdefault(source.lower(), translated)
  return grouped


def _fits(matched, generic, glued):
  """Keep a template from swallowing prose: values are short dynamic parts, never further sentences."""
  values = matched.groups()
  if generic and (not any(re.search(r"\d", value) for value in values) or
                  not all(NUMERIC.fullmatch(value.strip()) for value in values[:-1])):
    return False
  for index, (value, joined) in enumerate(zip(values, glued, strict=True), start=1):
    if joined and re.fullmatch(r'\S{0,3}', value) is None:
      return False
    # No sentence may end inside a value, even where the template's own text starts the next one.
    if (found := SENTENCE_BREAK.search(matched.string, matched.start(index))) and found.start() < matched.end(index):
      return False
  return True


def _whole(text, messages, templates):
  if messages.get(text):
    return DisplayText(messages[text])
  folded = templates.get(None) or {}
  if folded.get(text.lower()):
    return DisplayText(folded[text.lower()])
  if len(text) <= 1024:
    for prefix, pattern, keys, target, generic, glued in (*templates.get(text[:1], ()), *templates.get('', ())):
      if text.startswith(prefix) and (matched := pattern.fullmatch(text)) and _fits(matched, generic, glued):
        values = dict(zip(keys, matched.groups(), strict=True))
        if "label" in values:
          values["label"] = messages.get(values["label"]) or folded.get(values["label"].lower()) or values["label"]
        return DisplayText(''.join(literal + (values[key] if key is not None else '') for literal, key in target))
  return None


def _by_sentence(text, messages, templates):
  """Composed descriptions join catalog sentences: translate the fewest whole runs that cover every sentence."""
  spans, start = [], 0
  for match in SENTENCE_END.finditer(text):
    spans.append((start, match.start() + 1))
    start = match.end()
  spans.append((start, len(text)))
  count = len(spans)
  if count < 2 or count > MAX_SENTENCES:
    return None
  memo = {}

  def solve(first):
    if first == count:
      return []
    if first not in memo:
      memo[first] = None
      for last in range(count, first, -1):
        if first == 0 and last == count:
          continue
        translated = _whole(text[spans[first][0]:spans[last - 1][1]], messages, templates)
        rest = solve(last) if translated is not None else None
        if rest is not None:
          memo[first] = [(translated, last), *rest]
          break
    return memo[first]

  pieces = solve(0)
  if pieces is None:
    return None
  result = ''
  for index, (translated, _) in enumerate(pieces):
    if index:
      separator = text[spans[pieces[index - 1][1] - 1][1]:spans[pieces[index - 1][1]][0]]
      joined = re.search(CJK_STOP, result) or (re.search(CJK_EDGE + '$', result) and re.match(CJK_EDGE, translated))
      result += '' if joined else separator
    result += translated
  return DisplayText(result)


def translate_display(text, messages, templates):
  if isinstance(text, DisplayText):
    return text
  if (whole := _whole(text, messages, templates)) is not None:
    return whole
  segments = re.split(r'(\n|\s+·\s+)', text)
  if len(segments) > 1:
    translated = [translate_display(part, messages, templates) if index % 2 == 0 else part for index, part in enumerate(segments)]
    if translated != segments:
      return DisplayText(''.join(translated))
  return _by_sentence(text, messages, templates) or text


def native_text(text):
  # The web drag-grip icon is absent from the bundled text fonts.
  return DisplayText(text.replace("⠿", "::"))
