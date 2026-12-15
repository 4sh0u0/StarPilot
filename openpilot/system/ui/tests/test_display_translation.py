from openpilot.system.ui.lib.display_translation import DisplayText, display_templates, translate_display


def test_translated_text_is_not_translated_twice_after_formatting_or_elision():
  messages = {'Network': 'Red', 'Red': 'Rojo'}
  result = translate_display('Network', messages, {})
  assert isinstance(result, DisplayText) and result == 'Red'
  assert translate_display(result, messages, {}) == 'Red'
  assert translate_display(result.format(), messages, {}) == 'Red'
  assert isinstance(result[:], DisplayText)
  assert isinstance(result.lower(), DisplayText)
  assert all(isinstance(part, DisplayText) for part in result.split())


def test_formatted_display_templates_preserve_values_and_named_reordering():
  messages = {'{} drives': '{} trayectos', 'Saved {count} items for {name}': 'Para {name}: {count} elementos guardados',
              'Preparing {} ({}%)': 'Preparando {} ({}%)'}
  templates = display_templates(messages)
  assert translate_display('3 drives', messages, templates) == '3 trayectos'
  assert translate_display('Saved 12 items for Dom', messages, templates) == 'Para Dom: 12 elementos guardados'
  assert translate_display('Preparing Alpha (23%)', messages, templates) == 'Preparando Alpha (23%)'
  assert translate_display('SpeedLimitController', messages, templates) == 'SpeedLimitController'
  assert translate_display('unknown', messages, templates) == 'unknown'


def test_optional_plural_suffix_and_specific_template_take_priority():
  messages = {'{} day': '{}일', 'Expires in {} day{}': '{}일{} 후 만료', '{} minute{} Left': '{}분{} 남음',
              'Expires in {} day': '{}일 후 만료', 'Expires in {} days': '{}일 후 만료'}
  templates = display_templates(messages)
  assert translate_display('Expires in 1 day', messages, templates) == '1일 후 만료'
  assert translate_display('Expires in 3 days', messages, templates) == '3일 후 만료'
  assert translate_display('1 minute Left', messages, templates) == '1분 남음'


def test_common_label_boundary_preserves_translated_or_literal_marker(monkeypatch):
  from openpilot.system.ui.widgets.label import UnifiedLabel
  from openpilot.system.ui.lib.multilang import multilang
  monkeypatch.setattr(multilang, '_translations', {'Default': 'Standard', 'Standard': 'Standardmodus'})
  translated = DisplayText('Standard')
  label = object.__new__(UnifiedLabel)
  label._text = lambda: translated
  assert label.text == 'Standard' and isinstance(label.text, DisplayText)
  label._text = DisplayText('Default')  # A literal SSID named Default must not be localized.
  assert label.text == 'Default'


def test_retained_lazy_label_follows_language_changes(monkeypatch):
  from openpilot.system.ui.widgets.label import UnifiedLabel
  from openpilot.system.ui.lib.multilang import multilang
  label = object.__new__(UnifiedLabel)
  label._text = lambda: multilang.tr('Advanced')
  monkeypatch.setattr(multilang, '_translations', {'Advanced': 'Erweitert'})
  assert label.text == 'Erweitert'
  monkeypatch.setattr(multilang, '_translations', {'Advanced': '고급'})
  assert label.text == '고급'


def test_ui_label_placeholders_localize_but_user_names_stay_literal():
  messages = {'Language': 'Sprache', 'Home': 'Startseite', 'Reset {label} to default': '{label} zurücksetzen',
              'Saved for {name}': 'Gespeichert für {name}'}
  templates = display_templates(messages)
  assert translate_display('Reset Language to default', messages, templates) == 'Sprache zurücksetzen'
  assert translate_display('Saved for Home', messages, templates) == 'Gespeichert für Home'


def test_case_variants_match_but_names_kept_as_written_are_not_recased():
  messages = {'Aggressive personality': 'Agresivo', 'lane changes': 'Cambios de carril', 'galaxy': 'galaxy'}
  templates = display_templates(messages)
  assert translate_display('Aggressive Personality', messages, templates) == 'Agresivo'
  assert translate_display('Lane Changes', messages, templates) == 'Cambios de carril'
  assert translate_display('Galaxy', messages, templates) == 'Galaxy'


def test_composed_descriptions_translate_sentence_runs():
  messages = {'Pauses steering below this speed.': 'Pausa la dirección.', 'Zero disables it.': 'Cero lo desactiva.',
              'Changes apply on the next drive.': 'Se aplica en el próximo trayecto.',
              'Pauses steering below this speed. Zero disables it.': 'Pausa la dirección por debajo; cero la desactiva.'}
  templates = display_templates(messages)
  # The longest catalog run wins, then the remaining sentences are translated one by one.
  assert translate_display('Pauses steering below this speed. Zero disables it. Changes apply on the next drive.',
                           messages, templates) == 'Pausa la dirección por debajo; cero la desactiva. Se aplica en el próximo trayecto.'
  # One sentence without a translation leaves the whole description as written.
  assert translate_display('Pauses steering below this speed. Unknown sentence.', messages, templates) == \
    'Pauses steering below this speed. Unknown sentence.'
  chinese = {'Zero disables it.': '设为零即可关闭。', 'Changes apply on the next drive.': '下次行程生效。'}
  assert translate_display('Zero disables it. Changes apply on the next drive.', chinese, display_templates(chinese)) == \
    '设为零即可关闭。下次行程生效。'


def test_short_templates_do_not_swallow_prose():
  messages = {'{} to {} {}': '{} 至 {} {}', '{} to {}': '{} 至 {}', 'Step: {}': '步长：{}', '{} minute{}': '{} min{}',
              'Requests {} {} this speed {}.': '请求 {}：车速{}此速度且{}。'}
  templates = display_templates(messages)
  assert translate_display('-20 to 20 ft', messages, templates) == '-20 至 20 ft'
  assert translate_display('1 to 10', messages, templates) == '1 至 10'
  assert translate_display('Step: 0.5', messages, templates) == '步长：0.5'
  assert translate_display('5 minutes', messages, templates) == '5 mins'
  # Stop-word templates need numbers before their last value; glued suffixes stay short; values never hold sentences.
  for text in ('Turn left to 3rd street', 'Speed 0 to 10', 'Turns off the screen after this many minutes without a touch.',
               'Requests End. Next {} {} this speed now.'):
    assert translate_display(text, messages, templates) == text


def test_tr_display_cache_follows_the_loaded_catalog(monkeypatch):
  from openpilot.system.ui.lib.multilang import multilang
  monkeypatch.setattr(multilang, '_display_templates', {})
  monkeypatch.setattr(multilang, '_translations', {'Advanced': 'Erweitert'})
  assert multilang.tr_display('Advanced') == 'Erweitert'
  assert multilang.tr_display('Advanced') is multilang.tr_display('Advanced')
  monkeypatch.setattr(multilang, '_translations', {'Advanced': '고급'})
  assert multilang.tr_display('Advanced') == '고급'
