"""NEWYEAR: действует на номера SMS, кредиты и покупки в чате, но не на Steam, Stars и Premium."""
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tests.test_giftapi import (ChatTests as _Chat, chat, common, config, db, gift_orders,
                                gift_shop, handlers_shop as shop, mock_pool)

# Код импортирует модули внутри функций: им нужны те же экземпляры, что и тестам.
_modules = patch.dict("sys.modules", common=common, config=config, db=db, gift_shop=gift_shop,
                      gift_orders=gift_orders, asyncpg=Mock(), anthropic=Mock())
setUpModule, tearDownModule = _modules.start, _modules.stop
with patch.dict("sys.modules", common=common, config=config, db=db, asyncpg=Mock(), anthropic=Mock()):
    import sms_numbers as sms

PROMO = dict(code="NEWYEAR", kind="percent", value=10, service_key=None, exclude_keys="steam")


def checked(promo=PROMO, ok=True, msg="OK"):
    return patch.object(db, "check_promo_for_user", AsyncMock(return_value=(ok, msg, promo if ok else None)))


class ExcludeTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_code_works_on_topups_and_the_rest_does(self):
        for product, key in (("steam", "steam"), ("stars", "tgstars"), ("premium", "telegram")):
            self.assertNotIn(product, gift_shop._PROMO_KEYS)
            for promo in (PROMO, dict(PROMO, exclude_keys=None), dict(PROMO, service_key=key)):
                with checked(promo), self.assertRaisesRegex(gift_shop.PromoError, "промокоды не действуют"):
                    await gift_shop.promo_percent(1, "ANY", product)
        with checked():
            for product in gift_shop._PROMO_KEYS:
                self.assertEqual(await gift_shop.promo_percent(1, "NEWYEAR", product), 10)

    async def test_excluded_service_is_refused(self):
        with checked(dict(PROMO, exclude_keys="vps,esim")):
            with self.assertRaisesRegex(gift_shop.PromoError, "не действует на эту услугу"):
                await gift_shop.promo_percent(1, "NEWYEAR", "esim")


class SmsTests(unittest.IsolatedAsyncioTestCase):
    async def pay(self, coins=0, **extra):
        pool, conn = mock_pool()
        self.conn, self.used = conn, AsyncMock(return_value=True)
        body = dict(product="telegram", country="usa", method="sbp", expPrice=135, promo="newyear", **extra)
        off = dict(cost=0.5, operator="any")
        with patch.multiple(sms, _uid=AsyncMock(return_value=(body, 7)), enabled=AsyncMock(return_value=True),
                            find_offer=AsyncMock(return_value=off), _rate=AsyncMock(return_value=100),
                            _markup=AsyncMock(return_value=100), _pool=AsyncMock(return_value=pool),
                            _order=AsyncMock(return_value=None), fulfill=AsyncMock()), \
                patch.multiple(common, _web_access_denied=AsyncMock(return_value=(None, "")),
                               get_coins=AsyncMock(return_value=coins), deduct_coins=AsyncMock(return_value=True)), \
                patch.object(db, "mark_promo_used", self.used):
            return json.loads((await sms.api_sms_pay_handler(Mock())).text)

    def order(self):
        return next(c.args for c in self.conn.execute.await_args_list if "INTO fk_orders" in c.args[0])

    async def test_discount_and_code_reach_the_order(self):
        with checked():
            r = await self.pay()
        self.assertEqual((r["ok"], r["price"], r["rest"]), (True, 135, 135))
        self.assertEqual(self.order()[-1], "NEWYEAR")
        self.assertIn("promo_code", self.order()[0])
        self.used.assert_not_awaited()  # отметит вебхук оплаты

    async def test_coins_only_marks_code_in_the_same_transaction(self):
        with checked():
            r = await self.pay(coins=500, useCoins=True)
        self.assertTrue(r["paidByCoins"])
        self.used.assert_awaited_once_with("NEWYEAR", 7, self.conn)

    async def test_refused_code_creates_no_order(self):
        with checked(ok=False, msg="Ты уже применял этот промокод"):
            r = await self.pay()
        self.assertEqual((r["ok"], r["error"]), (False, "promo"))
        self.conn.execute.assert_not_awaited()

    async def test_replacement_budget_ignores_the_discount(self):
        with patch.multiple(sms, _rate=AsyncMock(return_value=100), _markup=AsyncMock(return_value=100)):
            self.assertEqual(await sms._budget_cost(dict(price_rub=135, full_price_rub=150)), 0.5)
            self.assertEqual(await sms._budget_cost(dict(price_rub=150, full_price_rub=None)), 0.5)


class ChatNoPromoTests(unittest.IsolatedAsyncioTestCase):
    setUp = _Chat.setUp

    async def test_no_button_and_saved_code_gives_full_price(self):
        self.data["promo"] = "NEWYEAR"
        with checked(), patch.object(chat, "kb", wraps=chat.kb) as kb:
            await chat.confirm(self.message, 123, self.state, self.data.copy(), 50)
        self.assertNotIn("promo:", str(kb.call_args_list))
        self.assertEqual(self.data["expPrice"], 90)
        self.assertNotIn("promo", self.data)

    async def test_old_button_does_not_ask_for_a_code(self):
        await chat.confirm(self.message, 123, self.state, self.data.copy(), 50)
        self.state.set_state.reset_mock()
        cb = AsyncMock(message=self.message, data=f"gft:promo:stars:{self.data['token']}")
        cb.from_user.id = 123
        await chat.gift_callback(cb, self.state)
        self.assertNotIn(chat.GiftInput.promo, [c.args[0] for c in self.state.set_state.await_args_list])


class ChatPromoTests(unittest.IsolatedAsyncioTestCase):
    """Ввод кода в чате. Для Stars он выключен, здесь запрет снят."""
    def setUp(self):
        _Chat.setUp(self)
        for p in (patch.dict(gift_shop._PROMO_KEYS, stars="tgstars"), patch.object(gift_shop, "_NO_PROMO", {})):
            p.start()
            self.addCleanup(p.stop)

    async def click(self, action, checkout=None):
        cb = AsyncMock(message=self.message, data=action)
        cb.from_user.id = 123
        with patch.object(chat.gift_shop, "checkout", checkout or AsyncMock()):
            await chat.gift_callback(cb, self.state)
        return cb

    async def apply(self):
        await chat.confirm(self.message, 123, self.state, self.data.copy(), 50)
        await self.click(f"gft:promo:stars:{self.data['token']}")
        self.state.set_state.assert_awaited_with(chat.GiftInput.promo)
        self.state.get_state.return_value = chat.GiftInput.promo.state
        self.message.text, self.message.from_user.id = " newyear ", 123
        await chat.gift_input(self.message, self.state)

    async def test_code_discounts_and_goes_to_checkout(self):
        with checked():
            await self.apply()
            self.assertEqual((self.data["expPrice"], self.data["promo"]), (81, "NEWYEAR"))
            checkout = AsyncMock(return_value=dict(ok=False, error="promo", msg="x"))
            with checked(ok=False, msg="Ты уже применял этот промокод"):
                await self.click(f"gft:pay:stars:{self.data['token']}:sbp", checkout)
        body = checkout.await_args.args[1]
        self.assertEqual((body["expPrice"], body["promo"]), (81, "NEWYEAR"))
        # Код больше не действует: показали полную цену и ничего не продали молча.
        self.assertEqual(self.data["expPrice"], 90)
        self.assertNotIn("promo", self.data)

    async def test_remove_returns_full_price(self):
        with checked():
            await self.apply()
            await self.click(f"gft:unpromo:stars:{self.data['token']}")
        self.assertEqual(self.data["expPrice"], 90)
        self.assertNotIn("promo", self.data)

    async def test_bad_code_keeps_input_open(self):
        with checked(ok=False, msg="Промокод не найден"):
            await self.apply()
        self.assertNotIn("promo", self.data)
        self.assertEqual(self.data["expPrice"], 90)


class PackTests(unittest.IsolatedAsyncioTestCase):
    async def mixed(self, promo):
        pool, conn = mock_pool()
        cb, state = AsyncMock(data="pay_coins:k:1"), AsyncMock()
        cb.from_user.id = 7
        state.get_data.return_value = {"promo_code": "newyear"}
        with patch.dict(shop.CREDIT_PACKS, k=dict(name="P", credits=10, price=200)), \
                patch.multiple(shop, get_coins=AsyncMock(return_value=50), deduct_coins=AsyncMock(return_value=True),
                               get_pool=AsyncMock(return_value=pool),
                               check_promo_for_user=AsyncMock(return_value=(True, "OK", promo))):
            await shop.pay_coins_credits(cb, state)
        return next(c.args for c in conn.execute.await_args_list if "INTO fk_orders" in c.args[0])

    async def test_coins_plus_sbp_records_the_code(self):
        args = await self.mixed(PROMO)
        self.assertEqual((args[4], args[-1]), (130, "NEWYEAR"))

    async def test_code_for_another_service_gives_nothing(self):
        args = await self.mixed(dict(PROMO, service_key="chatgpt"))
        self.assertEqual((args[4], args[-1]), (150, None))


if __name__ == "__main__":
    unittest.main()
