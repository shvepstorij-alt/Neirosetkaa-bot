"""После оплаты ручного заказа клиент сам пишет Александру чек и номер (24.12.2026)."""
import os
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")
with mock.patch.dict("sys.modules", asyncpg=mock.Mock(), anthropic=mock.Mock()):
    import common
    import section_cover


class AskReceiptTests(unittest.IsolatedAsyncioTestCase):
    async def ask(self, order):
        with mock.patch.dict(common.SHOP_CATALOG, grok=dict(name="Grok", plans=[])), \
                mock.patch.object(common, "fk_get_order", mock.AsyncMock(**order)), \
                mock.patch.object(common.bot, "send_message", mock.AsyncMock()) as send:
            await common._ask_for_receipt(7, "shop_7_1", '<tg-emoji emoji-id="1">⚡</tg-emoji> Grok - Месяц')
        self.markup = send.await_args.kwargs["reply_markup"]
        button = self.markup.inline_keyboard[0][0]
        return send.await_args.args[1], parse_qs(urlparse(button.url).query)["text"][0]

    async def test_paid_by_money(self):
        text, ready = await self.ask(dict(return_value=dict(num=15, fk_intid="357072548", amount_rub=1692, coins_spent=99, pack="shop:grok:0:Супер <1 мес> (20$)")))
        self.assertIn("Отправьте Александру чек об оплате и номер вашего заказа", text)
        self.assertIn("#15", text)
        self.assertNotIn("в течение часа", text)
        self.assertEqual(ready, "Приветствую! Оплатил заказ #15\nНомер FreeKassa: 357072548\n"
                                "Сервис: Grok\nТариф: Супер <1 мес> (20$)\nСумма: 1692 ₽ + 99 монеток")

    async def test_paid_by_coins_has_no_receipt(self):
        text, _ = await self.ask(dict(return_value=dict(num=15, amount_rub=0, coins_spent=500)))
        self.assertNotIn("чек", text)
        self.assertIn("номер вашего заказа", text)

    async def test_order_lookup_failure_still_sends(self):
        text, ready = await self.ask(dict(side_effect=RuntimeError))
        self.assertIn("shop_7_1", text)
        self.assertIn("shop_7_1", ready)

    async def test_buttons_follow_enabled_services(self):
        order = dict(return_value=dict(num=15, amount_rub=500))
        with mock.patch.dict(common._GIFT_BTNS, stars=True, premium=True, steam=False, esim=True):
            text, _ = await self.ask(order)
            rows = [[b.text for b in r] for r in self.markup.inline_keyboard]
        self.assertEqual(rows[1:], [["Генерации", "eSIM"], ["Купить кредиты", "Каталог"], ["Главное меню"]])
        self.assertTrue(all(b.icon_custom_emoji_id for r in self.markup.inline_keyboard[1:] for b in r))
        self.assertIn("⭐ Stars, Premium\n", text)
        with mock.patch.dict(common._GIFT_BTNS, stars=False, premium=False, steam=False, esim=False):
            text, _ = await self.ask(order)
        self.assertNotIn("eSIM", text)
        self.assertEqual([b.text for b in self.markup.inline_keyboard[1]], ["Генерации"])

    async def test_message_stays_when_section_opened(self):
        await self.ask(dict(return_value=dict(num=15, amount_rub=500)))
        message = mock.AsyncMock(reply_markup=self.markup, photo=None)
        await section_cover.show_section(message, "gen", "текст", None, edit=True)
        await section_cover.show_text(message, "текст")
        message.delete.assert_not_awaited()
        message.edit_text.assert_not_awaited()

    async def test_plan_name_is_escaped(self):
        text, _ = await self.ask(dict(return_value=dict(num=15, amount_rub=5, pack="shop:grok:0:Супер <1 мес>")))
        self.assertIn("Grok - Супер &lt;1 мес&gt;</b>", text)

    async def test_plain_message_when_telegram_rejects_markup(self):
        bad = common.TelegramBadRequest(method=mock.Mock(), message="can't parse entities")
        with mock.patch.object(common, "fk_get_order", mock.AsyncMock(return_value=dict(num=15, amount_rub=5))), \
                mock.patch.object(common.bot, "send_message", mock.AsyncMock(side_effect=[bad, None])) as send:
            await common._ask_for_receipt(7, "shop_7_1", "Grok")
        self.assertIn("#15", send.await_args.args[1])
        self.assertIsNone(send.await_args.kwargs["parse_mode"])

    async def test_database_hiccup_is_retried(self):
        _, ready = await self.ask(dict(side_effect=[RuntimeError(), dict(num=15, amount_rub=500)]))
        self.assertIn("Сумма: 500 ₽", ready)
