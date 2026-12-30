"""Подсказка SSH рядом с консолью VPS и описания пакетов кредитов по текущим ценам."""
import re
import unittest

import config
import handlers_vps as chat
from tests.test_vps import SERVER


class Hint(unittest.TestCase):
    def test_ssh_command_next_to_the_console_link(self):
        s = dict(SERVER, login="root", protocol="ssh", port=2222)
        text, markup = chat.server_card(s, url="https://vnc.example/x")
        self.assertIn("Подключись по SSH", text)
        self.assertLess(len(text), 1024)
        copied = [b.copy_text.text for r in markup.inline_keyboard for b in r if b.copy_text]
        self.assertEqual(copied, ["ssh -p 2222 root@192.0.2.1"])
        self.assertNotIn("Подключись по SSH", chat.server_card(s)[0])
        self.assertNotIn("Подключись по SSH", chat.server_card(SERVER, url="https://vnc.example/x")[0])   # Windows


class Packs(unittest.TestCase):
    def test_numbers_match_prices(self):
        photo = min(m["credits"] for m in (config.IMAGE_MODELS[k] for k in config.IMAGE_MODELS) if m["credits"] >= 11)
        video = config.VIDEO_DURATIONS_DEFAULT["grok_vid"][5][0]
        for p in config.CREDIT_PACKS.values():
            photos, videos, sec = map(int, re.fullmatch(r"До (\d+) фото или до (\d+) видео по (\d) сек", p["desc"]).groups())
            self.assertEqual((photos, videos, sec), (p["credits"] // photo, p["credits"] // video, 5))
        self.assertEqual(set(config.PACK_DESC_V41.values()), {p["desc"] for p in config.CREDIT_PACKS.values()})
        self.assertLessEqual(set(config.PACK_DESC_V36.values()), set(config.PACK_DESC_V41))
