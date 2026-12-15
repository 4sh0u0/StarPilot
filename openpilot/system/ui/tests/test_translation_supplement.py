import re
import string
from pathlib import Path

import pytest

from openpilot.selfdrive.ui.translations.potools import parse_po
from openpilot.system.ui.lib import multilang
from openpilot.system.ui.lib.multilang import SUPPLEMENT_DIR, load_catalog

SUPPLEMENT_FILES = sorted(Path(str(SUPPLEMENT_DIR)).glob('*/*.po'))
STOP_WORDS = {'to', 'of', 'in', 'on', 'at', 'by', 'for', 'or', 'and', 'a', 'the'}


def write_po(path: Path, rows: dict[str, str]) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  body = ['msgid ""', 'msgstr ""', '"Content-Type: text/plain; charset=UTF-8\\n"', '']
  for msgid, msgstr in rows.items():
    body += [f'msgid "{msgid}"', f'msgstr "{msgstr}"', '']
  path.write_text('\n'.join(body), encoding='utf-8')


def test_supplement_only_fills_missing_translations(tmp_path, monkeypatch):
  write_po(tmp_path / 'app_xx.po', {'Save': 'Base save', 'Empty': ''})
  write_po(tmp_path / 'supplement/xx/b.po', {'Save': 'Supplement save', 'Empty': 'Filled', 'New': 'Second file'})
  write_po(tmp_path / 'supplement/xx/a.po', {'New': 'First file'})
  (tmp_path / 'supplement/xx/notes.txt').write_text('msgid "Ignored"\nmsgstr "Ignored"\n')
  monkeypatch.setattr(multilang, 'TRANSLATIONS_DIR', tmp_path)
  monkeypatch.setattr(multilang, 'SUPPLEMENT_DIR', tmp_path / 'supplement')
  translations, _ = load_catalog('xx')
  assert translations == {'Save': 'Base save', 'Empty': 'Filled', 'New': 'First file'}
  # Font atlases read the same files, in the same order, to include every character they may draw.
  assert [path.name for path in multilang.supplement_files('xx')] == ['a.po', 'b.po']
  write_po(tmp_path / 'app_yy.po', {'Save': 'Only base'})
  assert load_catalog('yy')[0] == {'Save': 'Only base'}
  assert multilang.supplement_files('yy') == []


def test_active_language_uses_supplement():
  translations, _ = load_catalog('zh-CHS')
  base, _ = multilang.load_translations(multilang.TRANSLATIONS_DIR.joinpath('app_zh-CHS.po'))
  assert SUPPLEMENT_FILES and len(translations) > len(base)
  assert all(translations[msgid] == msgstr for msgid, msgstr in base.items() if msgstr)


def placeholders(text: str) -> list[str]:
  return [field for _, field, _, _ in string.Formatter().parse(text) if field is not None]


def placeholders_match(source: list[str], target: list[str]) -> bool:
  if target == source:
    return all(source) or not any(source)
  if not any(source):
    # Reordering uses explicit indices, never a mix of automatic and manual fields.
    return sorted(target) == [str(index) for index in range(len(source))]
  if all(source):
    return sorted(target) == sorted(source)
  # Galaxy keys unnamed fields by their position among all fields when a template also has named ones.
  return sorted(target) == sorted(field or str(index) for index, field in enumerate(source))


@pytest.mark.parametrize('path', SUPPLEMENT_FILES, ids=lambda path: f'{path.parent.name}/{path.name}')
def test_supplement_entries_are_safe_display_templates(path):
  # The lint limit for ordinary text files; split the catalog instead of growing one file.
  assert path.stat().st_size <= 120 * 1024
  _, entries = parse_po(path)
  assert entries
  for entry in entries:
    assert not entry.is_plural, entry.msgid
    assert entry.msgid == entry.msgid.strip() and entry.msgstr and entry.msgstr != entry.msgid, entry.msgid
    source, target = placeholders(entry.msgid), placeholders(entry.msgstr)
    assert placeholders_match(source, target), entry.msgid
    if source:
      literal = re.sub(r'\{[^{}]*\}', '', entry.msgid).lower()
      # An all-stop-word template ("{} to {}") only matches when every value before its last one is a number;
      # with a single field ("to {}") nothing but a digit guards it, so it would swallow ordinary prose.
      assert len(source) > 1 or any(word not in STOP_WORDS for word in re.findall(r'[a-z]+', literal)), entry.msgid
