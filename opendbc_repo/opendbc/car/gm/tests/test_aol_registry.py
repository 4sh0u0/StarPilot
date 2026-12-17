"""Every qualified GM word must reach pandad's native permission publisher."""

import re
import unittest
from pathlib import Path

from opendbc.car.gm.aol import GM_AOL_WORDS
from opendbc.car.gm.values import VOLT_ASCM_CAMERA_BRAKE_BASE


class TestGmAolRegistry(unittest.TestCase):
  def test_pandad_registry_matches_qualified_gm_words(self):
    root = Path(__file__).resolve().parents[5]
    policy = (root / "openpilot/starpilot/car/gm/aol_policy.h").read_text()
    native_words = {int(word, 0) for word in re.findall(r"case (0x[0-9A-Fa-f]+|[0-9]+)U:", policy)}
    # pandad also lists the legacy Volt ASCM brake alias words; Python qualifies them through their base word.
    self.assertLessEqual(set(VOLT_ASCM_CAMERA_BRAKE_BASE.values()), GM_AOL_WORDS)
    self.assertEqual(native_words, GM_AOL_WORDS | frozenset(VOLT_ASCM_CAMERA_BRAKE_BASE))
