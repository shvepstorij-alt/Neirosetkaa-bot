"""Ежедневный список оплаченных, но не выданных заказов."""
import datetime as dt
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import unfulfilled_reminder as unf


def row(num=1, pack="shop:chatgpt:3:Go", gift=False, gst=None, rub=990, coins=0, total=2):
    return dict(num=num, user_id=7, amount_rub=rub, coins_spent=coins, pack=pack, gst=gst, gift=gift, total=total, fk_intid="358572629", recipient="friend" if gift else "",
                paid_at=dt.datetime(2026, 12, 30, 18, 1))


ROWS = [row(16211, "gft:premium:12", True, "supplier_refunded", 3150), row(15353)]
AT = lambda h: dt.datetime(2026, 12, 31, h, 5, tzinfo=unf.MSK)


class Reminder(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool = NS(fetchval=AsyncMock(return_value=1), fetch=AsyncMock(return_value=ROWS), execute=AsyncMock())
        self.bot = NS(send_message=AsyncMock())
        for p in (patch.object(unf, "bot", self.bot), patch("common._who_user", AsyncMock(return_value="@client (7)")),
                  patch.object(unf, "get_pool", AsyncMock(return_value=self.pool))):
            p.start()
            self.addCleanup(p.stop)

    async def test_text_and_buttons(self):
        self.assertTrue(await unf.run_once(self.pool, AT(10)))
        call = self.bot.send_message.await_args
        self.assertEqual(call.args[0], unf.ADMIN_ID)
        for part in ("#16211", "Номер Kassa 358572629", "Покупатель @client (7)", "Получатель @friend", "Telegram Premium · 12 мес.", "3150 ₽", "поставщик отказал", "30.12 21:01 МСК", "chatgpt · Go"):
            self.assertIn(part, call.args[1])
        data = [b.callback_data for r in call.kwargs["reply_markup"].inline_keyboard for b in r]
        self.assertEqual(data, ["adm_gft:problems", "unf:ok:15353"])   # подарок одной кнопкой не закрыть

    async def test_once_a_day_in_the_daytime(self):
        self.assertFalse(await unf.run_once(self.pool, AT(9)))
        self.pool.fetchval.assert_not_awaited()
        self.pool.fetchval.return_value = None
        self.assertFalse(await unf.run_once(self.pool, AT(12)))
        self.bot.send_message.assert_not_awaited()

    async def test_silent_when_all_done_and_retry_after_failure(self):
        self.pool.fetch.return_value = []
        self.assertFalse(await unf.run_once(self.pool, AT(10)))
        self.bot.send_message.assert_not_awaited()
        self.pool.fetch.return_value = ROWS
        self.bot.send_message.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            await unf.run_once(self.pool, AT(10))
        self.pool.execute.assert_awaited_once()

    async def test_only_owner_marks(self):
        cb = NS(from_user=NS(id=1), data="unf:ok:15353", answer=AsyncMock(), message=NS(edit_text=AsyncMock()))
        await unf.mark_done(cb)
        self.pool.fetchval.assert_not_awaited()
        cb.from_user.id = unf.ADMIN_ID
        await unf.mark_done(cb)
        self.assertEqual(self.pool.fetchval.await_args.args[1], 15353)
        self.assertIn("NOT EXISTS", self.pool.fetchval.await_args.args[0])
