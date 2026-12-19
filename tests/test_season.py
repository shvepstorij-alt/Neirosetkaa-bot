"""Новогоднее оформление магазина: включается настройкой season_ny. 20.12.2026"""
import os
import unittest
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")
with mock.patch.dict('sys.modules', asyncpg=mock.Mock(), anthropic=mock.Mock()):
    import common

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _shop() -> str:
    with open(os.path.join(BASE, "shop_webapp.html"), encoding="utf-8") as f:
        return f.read()


class SeasonHtmlTest(unittest.TestCase):
    def test_on_adds_class_once(self):
        out = common.season_html(_shop(), True)
        self.assertIn('<html lang="ru" class="ny"', out)
        self.assertEqual(out.count('class="ny"'), 1)

    def test_off_keeps_page(self):
        page = _shop()
        self.assertEqual(common.season_html(page, False), page)

    def test_db_error_turns_season_off(self):
        async def boom(*a, **k):
            raise RuntimeError("db down")
        import asyncio
        with mock.patch.object(common, "get_setting", boom):
            out = asyncio.run(common._apply_season('<html lang="ru" data-theme="dark">'))
        self.assertNotIn("ny", out)

    def test_layer_is_gated_and_respects_reduced_motion(self):
        page = _shop()
        self.assertIn("classList.contains('ny')", page)
        self.assertIn("html.ny #ny-scene", page)
        self.assertIn("prefers-reduced-motion: reduce", page)
        self.assertIn("visibilitychange", page)


if __name__ == "__main__":
    unittest.main()
