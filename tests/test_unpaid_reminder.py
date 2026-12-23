"""Напоминание о неоплаченном заказе: тексты, тихие часы, выключатель, гонка с оплатой."""
import asyncio
import os
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

import aiogram.exceptions  # noqa: F401
import aiohttp  # noqa: F401

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import unpaid_reminder as ur

ROW = dict(order_id="shop_1_2", user_id=7, amount_rub=1990, pack="shop:chatgpt:0:Plus", ns_name=None)


def at(h):
    return datetime(2026, 12, 24, h, 30, tzinfo=ur.MSK)


class Reminder(unittest.TestCase):
    def test_quiet_hours(self):
        self.assertEqual([h for h in range(24) if not ur.quiet(at(h))], list(range(10, 22)))

    def test_describe(self):
        self.assertEqual(ur.describe("shop:chatgpt:0:Plus")[:2], ("ChatGPT Plus", "chatgpt"))
        self.assertEqual(ur.describe("shop:deleted_svc:0:X")[1], "")
        self.assertEqual(ur.describe("gft:esim_voice:4")[1], "esim")
        self.assertEqual(ur.describe("gft:stars:100")[1], "tgstars")
        self.assertEqual(ur.describe("p150")[1], "menu_buy")
        self.assertEqual(ur.describe("nsg:42", "App Store 1000")[0], "App Store 1000")

    def test_build(self):
        for step, stop in ((1, True), (2, False)):
            text, kb = ur.build(ROW, step)
            self.assertIn("ChatGPT Plus", text)
            self.assertIn("1 990 ₽", text)
            data = [b.callback_data or "" for r in kb.inline_keyboard for b in r]
            self.assertEqual(any(d.startswith("unp:stop:") for d in data), stop)
            self.assertTrue(all(len(d.encode()) <= 64 for d in data))
        self.assertIn("&lt;b", ur.build({**ROW, "pack": "nsg:1", "ns_name": "<b>x"}, 1)[0])

    def _run(self, on="1", since="2026-12-24T00:00:00", quiet=False, order=ROW):
        vals = {ur.ON: on, ur.SINCE: since}
        pool = Mock(fetch=AsyncMock(side_effect=[[{"order_id": "shop_1_2"}], []]),
                    fetchrow=AsyncMock(return_value=order), execute=AsyncMock())
        send = AsyncMock()
        with patch.object(ur, "get_setting", AsyncMock(side_effect=lambda k, d="": vals.get(k, d))), \
                patch.object(ur, "quiet", return_value=quiet), patch.object(ur, "bot", Mock(send_message=send)), \
                patch.object(ur.asyncio, "sleep", AsyncMock()):
            n = asyncio.run(ur.run_once(pool))
        return n, send.await_count, pool.fetch.await_count

    def test_run(self):
        self.assertEqual(self._run(), (1, 1, 2))
        self.assertEqual(self._run(on="0"), (0, 0, 0))
        self.assertEqual(self._run(quiet=True), (0, 0, 0))
        self.assertEqual(self._run(since=""), (0, 0, 0))
        self.assertEqual(self._run(order=None)[:2], (0, 0))   # успел оплатить


if __name__ == "__main__":
    unittest.main()
