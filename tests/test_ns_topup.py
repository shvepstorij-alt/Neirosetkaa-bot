"""Stars и Premium через NS Gifts: одна оплата на заказ, проверка закупки, промокод."""
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID, uuid4

import aiohttp

import runtime_state

from tests.test_giftapi import common, config, gift_orders, gift_shop, mock_pool  # с заглушками asyncpg/anthropic

ns_topup, GiftError = gift_shop.ns_topup, gift_orders.GiftError

OID = "gft_ns_test"
CATEGORIES = [{"category_name": "Telegram Premium",
               "fields": [{"key": "account_number", "type": "string", "required": True}],
               "services": [{"service_id": 2246, "service_name": "Telegram Premium: 3 Month Subscription",
                             "price": 12.5942, "currency": "USD", "in_stock": 999},
                            {"service_id": 2248, "service_name": "Telegram Premium: 12 Month Subscription",
                             "price": 30.4479, "currency": "USD", "in_stock": 0}]}]


class FakeNS:
    """Состояние заказов как у поставщика: повторная оплата номера даёт 409."""
    def __init__(self, orders=None, pay="completed", total="12.5942"):
        self.orders, self.pay, self.total = orders or {}, pay, total
        self.created, self.paid = [], []

    async def order_info(self, custom_id):
        if custom_id not in self.orders:
            raise aiohttp.ClientResponseError(Mock(), (), status=404)
        return {"status": self.orders[custom_id], "total_price": float(self.total) if self.orders[custom_id] else None}

    async def create_order(self, service_id, *, fields, custom_id):
        self.created.append((service_id, fields, custom_id))
        self.orders[custom_id] = 0
        return {"custom_id": custom_id, "total_to_pay": self.total, "status": "created"}

    async def pay_order(self, custom_id):
        if self.orders[custom_id] != 0:
            raise aiohttp.ClientResponseError(Mock(), (), status=409)
        self.paid.append(custom_id)
        if isinstance(self.pay, Exception):
            raise self.pay
        self.orders[custom_id] = {"completed": 2, "refunded": 7, "in_progress": 10}.get(self.pay, 0)
        return {"status": self.pay, "note": "top-up confirmed"}


class SupplierTests(unittest.IsolatedAsyncioTestCase):
    def use(self, api):
        p = patch.object(runtime_state.rt, "nsgifts_client", api)  # тот же объект, что заполняет bot.py
        p.start()
        self.addCleanup(p.stop)
        return api

    async def buy(self, api):
        return await ns_topup.create_order(OID, "ns:2246", {"account_number": "alice"}, "12.5942")

    def test_resolve(self):
        self.assertEqual(ns_topup.resolve(CATEGORIES, "premium", 3, "alice"),
                         ("ns:2246", {"account_number": "alice"}, Decimal("12.5942")))
        for product, n in (("premium", 12), ("premium", 6), ("stars", 50)):
            with self.assertRaises(GiftError):
                ns_topup.resolve(CATEGORIES, product, n, "alice")

    def test_unknown_required_field_is_not_guessed(self):
        cat = dict(CATEGORIES[0], fields=CATEGORIES[0]["fields"] + [{"key": "x", "type": "int", "required": True}])
        with self.assertRaises(GiftError):
            ns_topup.resolve([cat], "premium", 3, "alice")

    async def test_purchase_and_repeat_never_buys_twice(self):
        api = self.use(FakeNS())
        order = await self.buy(api)
        self.assertEqual((order["status"], order["external_id"]), ("completed", OID))
        self.assertEqual(UUID(order["id"]).version, 4)
        self.assertIsNone(order["items"][0]["error_message"])
        self.assertEqual(api.created[0][:2], (2246, {"account_number": "alice"}))
        with self.assertRaises(GiftError) as e:
            await self.buy(api)
        self.assertEqual(e.exception.status, 409)
        self.assertEqual(len(api.paid), 1)
        self.assertEqual((await ns_topup.list_orders(OID))[0]["id"], order["id"])
        self.assertEqual((await ns_topup.get_order(OID, order["id"]))["status"], "completed")

    async def test_price_growth_stops_before_payment(self):
        api = self.use(FakeNS(total="13.30"))
        with self.assertRaises(GiftError) as e:
            await self.buy(api)
        self.assertEqual((e.exception.status, api.paid), (412, []))

    async def test_low_balance_can_be_retried_with_same_order(self):
        api = self.use(FakeNS(pay="insufficient"))
        with self.assertRaises(GiftError) as e:
            await self.buy(api)
        self.assertEqual(e.exception.status, 402)
        self.assertEqual(await ns_topup.list_orders(OID), [])
        api.pay = "completed"
        self.assertEqual((await self.buy(api))["status"], "completed")
        self.assertEqual(len(api.created), 1)

    async def test_steam_price_is_per_dollar(self):
        steam = dict(category_name="Steam Top-Up", services=[dict(service_id=1, price=0.98, currency="USD", in_stock=999)],
                     fields=[dict(key="account", required=True), dict(key="amount", required=True, min=0.13, max=500, step=0.01)])
        with patch.object(ns_topup, "catalog", AsyncMock(return_value=[steam])):
            self.assertEqual(await ns_topup.steam(), ("ns:1", Decimal("0.98"), Decimal("0.13"), Decimal(500), Decimal("0.01")))
            fields = {"account": "gaben", "amount": 3.42}
            q = await ns_topup.quote("ns:1", fields)
            self.assertEqual(gift_shop.quote_cost(q, fields, steam=True, catalog_currency="USD"), Decimal("3.3516"))
            with patch.object(gift_shop, "client", AsyncMock()) as gift:
                self.assertEqual((await gift_shop._steam_source("KZT"))[0], "ns:1")
                gift.products.assert_not_called()
                gift.products.return_value = gift.pricelist.return_value = []
                with self.assertRaises(GiftError):  # доллары NS не заявлены: только GiftAPI
                    await gift_shop._steam_source("USD")
            steam["fields"].append(dict(key="region", required=True))
            with self.assertRaises(GiftError):
                await ns_topup.steam()

    async def test_expired_order_gets_new_number(self):
        first = ns_topup._custom_id(OID, 0)
        api = self.use(FakeNS({first: 5}))
        self.assertEqual(await ns_topup.list_orders(OID), [])
        self.assertNotEqual((await self.buy(api))["id"], first)

    async def test_lost_payment_reply_is_found_later(self):
        api = self.use(FakeNS(pay=TimeoutError()))
        with self.assertRaises(TimeoutError):
            await self.buy(api)
        api.orders[api.paid[0]] = 2
        self.assertEqual([o["id"] for o in await ns_topup.list_orders(OID)], api.paid)

    async def test_supplier_statuses(self):
        cid = ns_topup._custom_id(OID, 0)
        for code, status in ((10, "processing"), (2, "completed"), (7, "refunded"), (5, "cancelled")):
            self.use(FakeNS({cid: code}))
            self.assertEqual((await ns_topup.get_order(OID, cid))["status"], status)

    async def test_orders_go_to_their_own_supplier(self):
        with patch.object(ns_topup, "list_orders", AsyncMock(return_value=["ns"])) as ns, \
                patch.object(gift_orders.client, "list_orders", AsyncMock(return_value=["gift"])) as gift:
            self.assertEqual(await gift_orders._list_orders(OID), ["ns"])
            self.assertEqual(await gift_orders._list_orders("gft_0a1b"), ["gift"])
        ns.assert_awaited_once()
        gift.assert_awaited_once()


class FulfilTests(unittest.IsolatedAsyncioTestCase):
    async def run_order(self, api):
        pool, conn = mock_pool()
        pool.fetchrow.return_value = dict(
            fk_order_id=OID, user_id=1, product="premium", quantity=3, price_rub=1290, paid=1290,
            price_usd=Decimal("12.5942"), sku_id="ns:2246", giftapi_uuid=None, updated_at=1,
            fields_json='{"username":"alice","fields":{"account_number":"alice"}}')
        conn.fetchval.return_value = 2
        with patch.object(gift_orders, "get_pool", AsyncMock(return_value=pool)), \
                patch.object(gift_orders, "paid_card", AsyncMock()), \
                patch.object(gift_orders, "notify", AsyncMock()) as notify, \
                patch.object(gift_orders, "fail", AsyncMock()) as fail, \
                patch.object(gift_orders, "apply_result", AsyncMock()) as apply, \
                patch.object(runtime_state.rt, "nsgifts_client", api), \
                patch.object(ns_topup, "catalog", AsyncMock(return_value=CATEGORIES)):
            await gift_orders.giftapi_fulfill_after_payment(OID)
        return apply, fail, notify

    async def test_paid_order_is_delivered(self):
        api = FakeNS()
        apply, fail, _ = await self.run_order(api)
        self.assertEqual(apply.await_args.args[1]["status"], "completed")
        self.assertEqual(len(api.paid), 1)
        fail.assert_not_called()
        self.assertEqual(apply.await_args.args[1]["cost_usd"], "12.5942")

    async def test_low_balance_tells_owner_what_to_do(self):
        _, fail, _ = await self.run_order(FakeNS(pay="insufficient"))
        self.assertIn("баланса NS Gifts", fail.await_args.args[1])

    async def test_timeout_waits_for_reconciliation(self):
        apply, fail, notify = await self.run_order(FakeNS(pay=TimeoutError()))
        apply.assert_not_called()
        fail.assert_not_called()
        self.assertIn("не выдавай повторно", notify.await_args.args[1])


class PromoTests(unittest.IsolatedAsyncioTestCase):
    """Общий расчёт скидки в checkout. На самих Stars и Premium коды выключены, здесь запрет снят."""
    def setUp(self):
        for p in (patch.dict(gift_shop._PROMO_KEYS, premium="telegram"), patch.object(gift_shop, "_NO_PROMO", {})):
            p.start()
            self.addCleanup(p.stop)

    async def pay(self, promo_reply, **body):
        pool, conn = mock_pool()
        conn.fetchval.return_value = 1
        body = dict(dict(product="premium", username="alice", quantity=3, method="sbp",
                         checkout_id=str(uuid4()), expPrice=1161, promo="newyear"), **body)
        db = Mock(check_promo_for_user=AsyncMock(return_value=promo_reply))
        with patch.dict("sys.modules", common=common, config=config, db=db), \
                patch.object(gift_shop, "get_pool", AsyncMock(return_value=pool)), \
                patch.object(gift_shop, "_payment_link", AsyncMock(return_value="https://pay")) as link, \
                patch.object(gift_shop, "offers", AsyncMock(return_value={3: (1290, "ns:2246", {}, 12)})):
            return await gift_shop.checkout(1, body), conn, link

    async def test_discount_reaches_order_and_invoice(self):
        ok = (True, "OK", dict(kind="percent", value=10, service_key=None))
        result, conn, link = await self.pay(ok)
        self.assertEqual((result["ok"], result["price"], link.await_args.args[2]), (True, 1161, 1161))
        self.assertTrue(result["orderId"].startswith("gft_ns_"))
        sql, *args = conn.execute.await_args.args
        self.assertIn("promo_code", sql)
        self.assertEqual((args[2], args[-1]), (1161, "NEWYEAR"))

    async def test_rejected_code_never_charges_full_price(self):
        for reply in ((False, "Срок действия промокода истёк", None),
                      (True, "OK", dict(kind="credits", value=10, service_key=None)),
                      (True, "OK", dict(kind="percent", value=10, service_key="chatgpt"))):
            result, conn, _ = await self.pay(reply)
            self.assertEqual(result["error"], "promo")
            conn.execute.assert_not_called()

    async def test_stale_reply_carries_full_price(self):
        ok = (True, "OK", dict(kind="percent", value=10, service_key=None))
        result, _, _ = await self.pay(ok, expPrice=1290)
        self.assertEqual((result["error"], result["price"]), ("stale", 1290))

    async def test_premium_checkout_refuses_codes(self):
        ok = (True, "OK", dict(kind="percent", value=10, service_key=None))
        with patch.object(gift_shop, "_NO_PROMO", {"premium": "Telegram Premium"}):
            result, conn, link = await self.pay(ok)
        self.assertEqual(result["error"], "promo")
        conn.execute.assert_not_called()
        link.assert_not_awaited()


class NotifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_notice_is_escaped_html_so_own_emoji_apply(self):
        with patch.object(gift_orders, "bot", Mock(send_message=AsyncMock())) as bot:
            self.assertTrue(await gift_orders.notify(7, "✅ A <b> & \"B\""))
        self.assertEqual(bot.send_message.await_args.args, (7, '✅ A &lt;b&gt; &amp; "B"'))
        self.assertEqual(bot.send_message.await_args.kwargs, {"parse_mode": "HTML"})


if __name__ == "__main__":
    unittest.main()
