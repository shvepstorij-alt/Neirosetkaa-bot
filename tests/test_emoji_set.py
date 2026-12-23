"""Свой набор значков: подмена, откат и лимит entities."""
import os
import re
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import aiogram.exceptions  # noqa: F401
import aiohttp  # noqa: F401

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import emoji_set
    import premium_emoji as pe


class EmojiSet(unittest.TestCase):
    def test_all_names_exist(self):
        names = {*emoji_set.UI.values(), *emoji_set.SERVICES.values(), *emoji_set.CHARS, *emoji_set.DIGITS.values()}
        self.assertEqual(names - set(emoji_set.IDS), set())
        self.assertTrue(all(v.isdigit() for v in emoji_set.IDS.values()))

    def test_gta_and_teora_untouched(self):
        self.assertFalse([k for k in emoji_set.SERVICES if "gta" in k.lower() or "teora" in k.lower()])

    def test_text_replaced(self):
        out = pe.premiumize_text("✅ Готово ⚠️")
        self.assertIn(emoji_set.IDS["p_check"], out)
        self.assertIn(emoji_set.IDS["p_warn"], out)

    def test_entity_budget_keeps_formatting(self):
        out = pe.premiumize_text("<b>x</b>" * 20 + "✅ " * 200)
        self.assertEqual(out.count("<tg-emoji"), 75)
        self.assertEqual(out.count("✅"), 200)
        self.assertLessEqual(len(re.findall(r"<(?:b|tg-emoji)\b", out)), 100)

    def test_rollback(self):
        code = "import emoji_set as e; assert e.char_map()=={}; assert e.eid('p_card','1')=='1'; d={'a':'b'}; e.apply(d,d,{}); assert d=={'a':'b'}"
        subprocess.run([sys.executable, "-c", code], check=True, env={**os.environ, "EMOJI_SET": "old"},
                       cwd=os.path.dirname(os.path.abspath(emoji_set.__file__)))


if __name__ == "__main__":
    unittest.main()
