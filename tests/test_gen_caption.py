"""Подпись к готовой генерации и распознавание номера Kassa в старом и новом виде."""
import datetime as dt
import io
import unittest

from PIL import Image

import gen_caption as g
from support_agent import hard_routes, order_action, paid_notice, privacy


def png(w=640, h=360):
    buf = io.BytesIO()
    Image.new("RGB", (w, h)).save(buf, "PNG")
    return buf.getvalue()


class Caption(unittest.TestCase):
    now = dt.datetime(2026, 12, 31, 12, 40, tzinfo=g.MSK)

    def test_photo(self):
        text = g.build("Nano Banana", 11, left=200, what="Фото по описанию", prompt="кот <b> & ёлка",
                       aspect="16:9", raw=png(), number=77, now=self.now)
        for part in ("Модель: <b>", "Nano Banana", "16:9 · 640×360", "кот &lt;b&gt; &amp; ёлка",
                     "Списано 11 кр | Остаток: 200 кр", "Генерация №77 · 31.12.2026 12:40 МСК"):
            self.assertIn(part, text)

    def test_video_and_missing_data(self):
        text = g.build("Veo", 109, prompt="", aspect="auto", res="1080p", seconds=10, raw=b"0" * 3145728,
                       video=True, now=self.now)
        self.assertIn("⚙️ 1080p · 10 сек · 3.0 МБ", text)
        for part in ("Остаток", "blockquote", "№", "auto"):
            self.assertNotIn(part, text)
        self.assertNotIn("⚙️", g.build("Veo", 1, raw=[b"x"], now=self.now))

    def test_fits_telegram_limit(self):
        text = g.build("М" * 60, 99999, left=999999, what="Видео по описанию", prompt="<&>" * 2000, aspect="16:9",
                       res="1080p + аудио", seconds=30, raw=b"0" * 50000000, video=True, number=10**9)
        import html, re
        self.assertLessEqual(len(html.unescape(re.sub(r"<[^>]+>", "", text))) + 40, 1024)


class Album(unittest.TestCase):
    def test_album(self):
        at = dt.datetime(2026, 12, 31, 9, 40, tzinfo=dt.timezone.utc)
        key = next(iter(g.config.IMAGE_MODELS))
        text = g.album(dict(prompt="кот <3", created_at=at,
                            repeat='{"mode":"image","model":"%s","text":"x","asp":"16:9","dur":10}' % key))
        for part in ("Модель: <b>", "16:9 · 10 сек", "кот &lt;3", "31.12.2026 12:40 МСК"):
            self.assertIn(part, text)
        self.assertNotIn("Модель", g.album(dict(prompt=None, created_at=None, repeat=None)))


class Kassa(unittest.TestCase):
    def test_both_spellings(self):
        for word in ("Kassa", "FreeKassa"):
            line = f"Номер {word}: 347952003"
            self.assertIn("347952003", paid_notice._FIELD["fk"].search(line)[1])
            self.assertEqual(hard_routes._FREEKASSA.search(line)[1], "347952003", word)
            self.assertEqual(order_action.find_reference(f"{word} 346894753 оплатил"), "346894753", word)


if __name__ == "__main__":
    unittest.main()
