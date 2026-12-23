import asyncio
import inspect
import json
from uuid import uuid4
import os
import time
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from pathlib import Path

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common
    import config
    import giftapi
    import gift_orders
    import gift_shop
    import handlers_shop
    import handlers_user
    import handlers_giftapi as chat
    import background
    import platega
    import db


def mock_pool():
    pool, conn = AsyncMock(), AsyncMock()
    pool.acquire = Mock(return_value=Mock(__aenter__=AsyncMock(return_value=conn),
                                          __aexit__=AsyncMock(return_value=False)))
    conn.transaction = Mock(return_value=Mock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False)))
    pool.fetchrow.return_value = None
    return pool, conn


def problem(status):
    return dict(id=1, fk_order_id="gft_test", user_id=123, product="stars", quantity=500, price_rub=800,
                fields_json='{"username":"alice"}', status=status, error_msg=None,
                refund_json='{"status":"full","amount":7}' if status == "supplier_refunded" else None)


class GiftTests(unittest.IsolatedAsyncioTestCase):
    def test_ruble_price_rounds_up_without_float_drift(self):
        for usd, expected in [(3.75, 420), (3.76, 430), (0.75, 90), (10, 1150), (50, 5600)]:
            with self.subTest(usd=usd):
                self.assertEqual(gift_shop.calc_price_rub(usd, 100, 12), expected)

    def test_documented_message(self):
        self.assertEqual(giftapi.signature("example", 1768478058,
                         "019bc0dd-8562-7173-afd9-a5cc534fafb7", "ORD-12345"),
                         "32434365ded90c965a9d242281382e5889c2350c2bd2c6757eaa8453e5f9b892")

    def test_validation(self):
        for name in ("x"*32, "name_2", "12345"):
            self.assertEqual(giftapi.username("@"+name), name)
        for bad in ("abcd", "a"*33, "@@hello", "имя123", "a b c", None, "user.name"):
            with self.assertRaises(ValueError):
                giftapi.username(bad)
        for n in [50, 51, 10000, *giftapi.PRESETS["stars"]]:
            self.assertEqual(giftapi.quantity("stars", n), n)
        for n in (49, 10001, True, 55.5, "50.0", -50):
            with self.assertRaises(ValueError):
                giftapi.quantity("stars", n)
        with self.assertRaises(ValueError):
            giftapi.quantity("premium", 4)
        for v in ("-1", "100.01", "NaN", "inf", ""):
            with self.assertRaises(ValueError):
                gift_shop.validate("markup", v)
        self.assertEqual(gift_shop.validate("stars", ""), "")
        self.assertEqual(gift_shop.validate("premium", 0), "0")
        self.assertEqual(gift_shop.validate("markup", 100), "100")

    async def test_prices_and_override(self):
        products = [{"name": "Telegram Stars", "denomination_type": "custom",
                     "fields": [{"code": "tg_login", "name": "Telegram Username"}, {"code": "amount"}],
                     "skus": [{"id": "s"}]}]
        prices = [{"sku_id": "s", "stock": 5, "currency": "STARS", "rate": 0.015}]
        cfg = {k: v[1] for k, v in gift_shop.SETTINGS.items()}
        with patch.object(gift_shop, "enabled", AsyncMock(return_value=True)), \
                patch.object(gift_shop, "settings", AsyncMock(return_value=cfg)), \
                patch.object(gift_shop.client, "products", AsyncMock(return_value=products)), \
                patch.object(gift_shop.client, "pricelist", AsyncMock(return_value=prices)):
            offers = await gift_shop.offers("stars", "abcde")
            self.assertEqual(offers[50][:3], (90, "s", {"tg_login": "abcde", "amount": 50}))
            self.assertEqual(offers[1000][0], 1700)
            cfg["stars"] = "0"
            self.assertEqual((await gift_shop.offers("stars", "abcde"))[1000][0], 1500)
            self.assertEqual((await gift_shop.offers("stars", "abcde", 9999))[9999][0], 15000)

    async def test_stale_price_cannot_debit_coins(self):
        body = dict(product="premium", username="@alice", quantity=3, expPrice=1200, method="coins",
                    checkout_id=str(uuid4()), expCoins=1200)
        with patch.dict("sys.modules", common=common, config=config), \
                patch.object(gift_shop, "get_pool", AsyncMock(return_value=mock_pool()[0])), \
                patch.object(gift_shop, "offers", AsyncMock(return_value={3: (1400, "sku", {}, 12)})), \
                patch.object(gift_shop, "deduct_coins", AsyncMock()) as debit:
            self.assertEqual((await gift_shop.checkout(1, body))["error"], "stale")
            debit.assert_not_called()

    async def test_premium_sku(self):
        products = [{"name": "Telegram Premium", "denomination_type": "fixed",
                     "fields": [{"code": "telegram_username", "required": True}],
                     "skus": [{"id": str(n), "name": f"{n} months"} for n in (3, 6, 12)]}]
        prices = {"6": {"stock": 100, "currency": "USD", "price": 16.48}}
        self.assertEqual(giftapi.resolve_offer(products, prices, "premium", 6, "alice"),
                         ("6", {"telegram_username": "alice"}, Decimal("16.48")))

    async def test_catalog_pagination_and_stale_cache(self):
        api = giftapi.GiftAPI()
        api._request = AsyncMock(side_effect=[
            {"data": [1], "meta": {"next_cursor": "next"}}, {"data": [2]}, giftapi.GiftError(503)])
        with patch.object(giftapi, "time", Mock(monotonic=Mock(side_effect=[0, 599, 601]))):
            for _ in range(3):
                self.assertEqual(await api.products(), [1, 2])
        # Устаревший прайс отдаём сразу: свежий тянет фоновый цикл, клиент не ждёт.
        self.assertEqual(api._request.await_count, 2)

    async def test_warm_snapshot_restore(self):
        star = {"name": "Telegram Stars", "skus": [{"id": "s"}]}
        api = giftapi.GiftAPI()
        api._pages = AsyncMock(side_effect=[[star, {"name": "Xbox", "skus": [{"id": "x"}]}],
                                            [{"sku_id": "s"}, {"sku_id": "x"}]])
        snap = json.loads(json.dumps(await api.warm()))
        self.assertEqual((snap["products"], snap["prices"]), ([star], [{"sku_id": "s"}]))
        fresh = giftapi.GiftAPI()
        fresh._pages = AsyncMock(side_effect=AssertionError("клиент не должен ждать поставщика"))
        self.assertTrue(fresh.restore(snap))
        self.assertEqual(await fresh.products(), [star])
        self.assertEqual(await fresh.pricelist(), [{"sku_id": "s"}])
        self.assertFalse(giftapi.GiftAPI().restore({**snap, "ts": snap["ts"] - 4000}))

    async def test_refund_from_authoritative_get(self):
        pool, conn = mock_pool()
        conn.fetchrow.return_value = problem("supplier_refunded")
        order = dict(id="uuid", external_id="gft_test", status="completed", refund=dict(status="full", amount=7))
        with patch.object(gift_orders, "get_pool", AsyncMock(return_value=pool)), \
                patch.object(gift_orders.client, "get_order", AsyncMock(return_value=order)), \
                patch.object(gift_orders, "notify", AsyncMock()) as notice:
            await gift_orders.process_event("key", "order.refunded", "uuid")
            self.assertEqual(conn.fetchrow.call_args.args[3], "supplier_refunded")
            self.assertEqual(json.loads(conn.fetchrow.call_args.args[5]), order["refund"])
            self.assertIn("fulfilled_at=NULL", conn.execute.call_args.args[0])
            self.assertEqual(notice.await_count, 1)
            self.assertEqual(notice.call_args.args[0], gift_orders.ADMIN_ID)
            buttons = notice.call_args.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([r[0].text for r in buttons], ["Вернуть монетами", "Закрыть вручную"])

    async def test_disabled_manual(self):
        svc = {"name": "Telegram Premium", "emoji": "💎", "plans": [{"name": "3 месяца", "price": 1090}]}
        with patch.object(handlers_shop, "gift_shop", gift_shop), \
                patch.object(gift_shop, "get_setting", AsyncMock(side_effect=lambda key, default: default)), \
                patch.dict(handlers_shop.SHOP_CATALOG, telegram=svc, clear=True):
            text, kb = await handlers_shop.build_service_screen("telegram")
            self.assertIn("3 месяца", text)
            self.assertEqual(kb.inline_keyboard[0][0].callback_data, "shop_confirm:telegram:0")
            self.assertNotIn("gft:", str((await handlers_shop._build_shop_menu())[1]))

    def test_labels_and_stages(self):
        self.assertEqual(common._pack_label("gft:stars:500", "alice"), "⭐ 500 Telegram Stars для @alice")
        self.assertIn("@alice", common._fin_pack("gft:premium:6", 0, "alice")[4])
        for status, expected in (("completed", "done"), ("processing", "delivering"),
                                 ("refunded", "refunded"), ("failed", "delivering"),
                                 ("supplier_refunded", "delivering")):
            stage, label, level = gift_orders.stage(status)
            self.assertEqual(common._client_order_stage(
                {"key": "gft_"+stage, "label": label, "level": level})["stage"], expected)

    async def test_webhook(self):
        ts = str(int(time.time()))
        event, key = "order.status_changed", "770e8400-e29b-41d4-a716-446655440002"
        order_id = "32161770-8560-4377-9795-e8a70aaceb09"
        req = Mock(headers={"X-Timestamp": ts, "X-Signature": "bad"})
        req.json = AsyncMock(return_value={"event": event, "idempotency_key": key,
                                           "data": {"order": {"id": order_id}}})
        pool = AsyncMock()
        pool.fetchval.side_effect = [1, None]
        with patch.object(gift_orders.client, "secret", "test"), \
                patch.object(gift_orders, "get_pool", AsyncMock(return_value=pool)), \
                patch.object(gift_orders, "process_event", AsyncMock()) as process:
            self.assertEqual((await gift_orders.webhook(req)).status, 401)
            req.headers["X-Signature"] = giftapi.signature("test", ts, event, key)
            for _ in range(2):
                self.assertEqual((await gift_orders.webhook(req)).status, 204)
            await asyncio.sleep(0)
            process.assert_awaited_once_with(key, event, order_id)


class FulfillmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.row = dict(updated_at=1, paid=100, price_rub=100, price_usd=Decimal("1"), sku_id="sku",
                        giftapi_uuid=None, fields_json=json.dumps({"fields": {"username": "alice"}}))
        self.pool, self.conn = mock_pool()
        self.pool.fetchrow.side_effect = [self.row, None]
        self.api = AsyncMock()
        self.api.quote.return_value = {"currency": "USD", "total_amount": 1.05, "quote_id": "q"}
        self.api.create_order.return_value = {"id": "uuid", "external_id": "gft_test"}
        self.apply = AsyncMock()
        self.fail_order = AsyncMock()
        self.paid_notice = AsyncMock()
        self.enterContext(patch.multiple(gift_orders, get_pool=AsyncMock(return_value=self.pool),
                                         client=self.api, apply_result=self.apply, fail=self.fail_order,
                                         paid_card=self.paid_notice))

    async def test_double_call(self):
        await asyncio.gather(*(gift_orders.giftapi_fulfill_after_payment("gft_test") for _ in range(2)))
        self.assertIn("g.status='paid'", self.pool.fetchrow.call_args.args[0])
        self.api.create_order.assert_awaited_once_with("gft_test", "sku", {"username": "alice"}, "q")
        self.apply.assert_awaited_once()

    async def test_cost_from_delivery_quote_and_report_fallback(self):
        await gift_orders.giftapi_fulfill_after_payment("gft_test")
        sql, oid, cost, version = self.conn.fetchval.call_args.args
        self.assertIn("cost_usd", sql)
        self.assertEqual(version, self.row["updated_at"])
        self.assertEqual((oid, cost), ("gft_test", Decimal("1.05")))
        for fn, count in ((common._fin_collect, 1), (common.api_admin_profit_handler, 2)):
            self.assertEqual(inspect.getsource(fn).count("GIFT_NET_COST_SQL"), count)
        self.assertIn("COALESCE(g.cost_usd,g.price_usd)", common.GIFT_NET_COST_SQL)

    async def test_delayed_worker_loses_claim_before_post(self):
        self.conn.fetchval.return_value = None
        await gift_orders.giftapi_fulfill_after_payment("gft_test")
        sql = self.conn.fetchval.call_args.args[0]
        self.assertIn("status='processing'", sql)
        self.assertIn("updated_at=$3 RETURNING", sql)
        self.api.create_order.assert_not_called()
        self.fail_order.assert_not_called()

    async def test_conflict(self):
        self.api.create_order.side_effect = giftapi.GiftError(409)
        self.api.list_orders.return_value = [self.api.create_order.return_value]
        self.api.get_order.return_value = self.api.create_order.return_value
        await gift_orders.giftapi_fulfill_after_payment("gft_test")
        self.api.list_orders.assert_awaited_once_with("gft_test")
        self.api.get_order.assert_awaited_once_with("uuid")
        self.api.create_order.assert_awaited_once()
        self.apply.assert_awaited_once()

    async def test_timeout_after_submission_is_not_a_failure_or_retry(self):
        self.api.create_order.side_effect = asyncio.TimeoutError()
        with patch.object(gift_orders, "notify", AsyncMock()):
            await gift_orders.giftapi_fulfill_after_payment("gft_test")
        self.api.create_order.assert_awaited_once()
        self.fail_order.assert_not_called()

    async def test_expensive_quote(self):
        self.api.quote.return_value["total_amount"] = 1.051
        await gift_orders.giftapi_fulfill_after_payment("gft_test")
        self.api.create_order.assert_not_called()
        self.fail_order.assert_awaited_once()

    async def test_underpaid(self):
        self.row["paid"] = 99
        await gift_orders.giftapi_fulfill_after_payment("gft_test")
        self.api.quote.assert_not_called()
        self.fail_order.assert_awaited_once()


class CheckoutTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.body = dict(product="stars", username="alice", quantity=50, method="coins",
                         expPrice=90, expCoins=90, checkout_id=str(uuid4()))
        self.pool, self.conn = mock_pool()
        self.debit, self.deliver = AsyncMock(return_value=True), AsyncMock(return_value=True)
        self.offers = AsyncMock(return_value={50: (90, "sku", {}, Decimal("0.8"))})
        self.enterContext(patch.dict("sys.modules", common=common, config=config))
        self.enterContext(patch.object(common, "deliver_coin_order", self.deliver))
        self.enterContext(patch.multiple(gift_shop, get_pool=AsyncMock(return_value=self.pool),
                                         offers=self.offers, deduct_coins=self.debit))

    async def test_card_is_stored_outside_supplier_fields_before_coin_delivery(self):
        card = dict(chat=123, msg=42, photo=True)
        self.conn.fetchval.side_effect = [1, 120]
        await gift_shop.checkout(123, self.body, card=card)
        saved = json.loads(self.conn.fetchval.await_args_list[0].args[5])
        self.assertEqual(saved, dict(username="alice", fields={}, card=card))
        self.deliver.assert_awaited_once()

    async def test_checkout_replay_and_concurrent_conflict(self):
        self.conn.fetchval.side_effect = [1, 120, None]
        result = await gift_shop.checkout(123, self.body)
        row = dict(fk_order_id=result["orderId"], price_rub=90, checkout_url=None, amount_rub=0, status="paid")
        self.conn.fetchrow.return_value = row
        # Lost the INSERT race after the first SELECT saw no matching order.
        raced = await gift_shop.checkout(123, self.body)
        self.pool.fetchrow.return_value = row
        replay = await gift_shop.checkout(123, self.body)
        for r in (raced, replay):
            self.assertEqual(r["orderId"], result["orderId"])
            self.assertEqual(r["coinsUsed"], 90)
        self.debit.assert_awaited_once()
        self.deliver.assert_awaited_once()
        self.assertEqual(self.offers.await_count, 2)
        self.assertIn("ON CONFLICT", self.conn.fetchval.call_args.args[0])

    async def test_repeat_returns_original_payment_link(self):
        self.pool.fetchrow.return_value = dict(fk_order_id="gft_old", price_rub=90, checkout_url="https://pay",
                                               amount_rub=40, status="pending")
        result = await gift_shop.checkout(123, dict(self.body, method="sbp", useCoins=True, expCoins=50))
        self.assertEqual((result["url"], result["coinsUsed"], result["rest"]), ("https://pay", 50, 40))
        self.offers.assert_not_called()
        self.debit.assert_not_called()

    async def test_changed_coin_split_is_rejected_before_debit(self):
        for balance, expected in ((55, 45), (35, 45), (40, 90), (100, 45), (45, None)):
            self.conn.fetchval.side_effect = [1, balance]
            body = dict(self.body, useCoins=True, method="coins" if expected == 90 else "sbp", expCoins=expected)
            result = await gift_shop.checkout(123, body)
            self.assertEqual(result["error"], "price_changed")
            self.assertIn("FOR UPDATE", self.conn.fetchval.call_args.args[0])
        self.debit.assert_not_called()
        self.conn.execute.assert_not_called()

    async def test_checkout_requires_uuid(self):
        with self.assertRaises(ValueError):
            await gift_shop.checkout(123, dict(self.body, checkout_id="invalid"))
        self.debit.assert_not_called()


class ChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = AsyncMock()
        self.state.key = "user"
        self.message = AsyncMock(message_id=42)
        self.message.chat.id = 123
        self.data = dict(product="stars", username="alice", token="selection",
                         card=dict(chat=123, msg=42, photo=True))
        self.state.get_data.side_effect = lambda: self.data.copy()
        self.state.set_data.side_effect = lambda data: setattr(self, "data", data)
        self.enterContext(patch.multiple(chat, get_coins=AsyncMock(return_value=30),
                                         is_blocked=AsyncMock(return_value=False)))
        self.offers = AsyncMock(return_value={50: (90,)})
        self.enterContext(patch.multiple(chat.gift_shop, offers=self.offers, enabled=AsyncMock(return_value=True)))

    async def test_choose_during_quote_rejects_old_recipient(self):
        async def quote(product, name, *args, **kwargs):
            if name == "alice":
                await chat.choose(self.message, self.state, product, "bobby")
            return {50: (90,)}
        self.offers.side_effect = quote
        with self.assertRaisesRegex(ValueError, "устарел"):
            await chat.confirm(self.message, 123, self.state, self.data.copy(), 50)
        self.assertEqual(self.data["username"], "bobby")
        self.assertNotIn("checkout_id", self.data)

    async def test_changed_confirmation_cannot_reuse_token(self):
        await chat.confirm(self.message, 123, self.state, self.data.copy(), 50)
        cb = AsyncMock(message=self.message, data=f"gft:pay:stars:{self.data['token']}:mixed")
        cb.from_user.id = 123
        original = self.data.copy()
        with patch.object(chat.gift_shop, "checkout", AsyncMock()) as checkout:
            for key, value in (("username", "bobby"), ("quantity", 60), ("expPrice", 100), ("expCoins", 50)):
                self.data = dict(original, **{key: value})
                await chat.gift_callback(cb, self.state)
                self.assertIn("устарел", cb.answer.await_args.args[0])
                self.assertTrue(cb.answer.await_args.kwargs["show_alert"])
            checkout.assert_not_awaited()

    async def test_chat_one_use_and_fresh_confirmation_on_coin_change(self):
        await chat.confirm(self.message, 123, self.state, self.data.copy(), 50)
        token = self.data["token"]
        cb = AsyncMock(message=self.message, data=f"gft:pay:stars:{token}:mixed")
        cb.from_user.id = 123
        chat.get_coins.return_value = 40
        checkout = AsyncMock(return_value=dict(ok=False, error="price_changed", msg="Баланс изменился"))
        with patch.object(chat.gift_shop, "checkout", checkout):
            await chat.gift_callback(cb, self.state)
            await chat.gift_callback(cb, self.state)
        checkout.assert_awaited_once()
        body = checkout.call_args.args[1]
        self.assertEqual((body["username"], body["quantity"], body["expPrice"], body["expCoins"],
                          body["checkout_id"]), ("alice", 50, 90, 30, token))
        self.assertNotEqual(token, self.data["token"])
        self.assertEqual(self.data["expCoins"], 40)
        self.assertIn("устарел", cb.answer.await_args.args[0])


class GiftCardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=1, chat_id=123, user_id=123))
        self.client = AsyncMock()
        self.msg = AsyncMock(bot=self.client, message_id=42, photo=[Mock()])
        self.msg.chat.id = 123
        self.msg.answer_photo.return_value = Mock(message_id=42, photo=[Mock(file_id="cover-id")])
        self.cb = AsyncMock(message=self.msg, bot=self.client)
        self.cb.from_user.id = 123
        self.cb.from_user.username = "alice"
        self.pool = AsyncMock()
        self.enterContext(patch.dict("sys.modules", common=common))
        self.enterContext(patch.object(common, "_order_ref_line", AsyncMock(return_value="Заказ #1")))
        self.enterContext(patch.multiple(chat, is_blocked=AsyncMock(return_value=False),
                                         get_coins=AsyncMock(return_value=0), get_pool=AsyncMock(return_value=self.pool),
                                         _file_ids={}, _COVERS={p: Path(__file__) for p in chat._TITLES}))
        self.enterContext(patch.multiple(gift_orders, bot=self.client, get_pool=AsyncMock(return_value=self.pool)))
        self.enterContext(patch.multiple(gift_shop, enabled=AsyncMock(return_value=True),
                                         offers=AsyncMock(return_value={50: (90,)})))

    async def click(self, data):
        self.cb.data = data
        await chat.gift_callback(self.cb, self.state)

    def check_screen(self, kwargs):
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertLessEqual(len(kwargs["caption"]), 1024)
        rows = kwargs["reply_markup"].inline_keyboard
        buttons = {b.text: b.callback_data for row in rows for b in row}
        self.assertTrue(all(len(label) <= 24 for label in buttons))
        self.assertIn("‹ Назад", buttons)
        self.assertIn("Отмена", buttons)
        return buttons

    async def test_stars_input_back_invoice_and_delivery_edit_one_card(self):
        await self.click("gft:start:stars")
        self.check_screen(self.msg.answer_photo.await_args.kwargs)
        await self.click("gft:other:stars")
        text = AsyncMock(bot=self.client, text="@alice")
        text.chat.id = text.from_user.id = 123
        await chat.gift_input(text, self.state)
        token = (await self.state.get_data())["token"]
        await self.click(f"gft:custom:stars:{token}")
        text.text = "50"
        text.delete.side_effect = RuntimeError("deletion denied")
        await chat.gift_input(text, self.state)
        edit = self.client.edit_message_caption
        buttons = self.check_screen(edit.await_args.kwargs)
        self.assertIn("Получатель: <code>@alice</code>", edit.await_args.kwargs["caption"])
        await self.click(buttons["‹ Назад"])
        self.assertEqual(await self.state.get_state(), chat.GiftInput.number.state)
        await chat.gift_input(text, self.state)
        self.assertEqual(text.delete.await_count, 3)
        text.answer.assert_not_awaited()
        text.answer_photo.assert_not_awaited()
        token = (await self.state.get_data())["token"]
        result = dict(ok=True, paidByCoins=False, orderId="gft_test", rest=90, url="https://example.org")
        with patch.object(gift_shop, "checkout", AsyncMock(return_value=result)) as checkout:
            await self.click(f"gft:pay:stars:{token}:sbp")
            card = checkout.await_args.kwargs["card"]
            self.assertEqual(card, dict(chat=123, msg=42, photo=True))
        self.assertIn("⏳ Ждём оплату", edit.await_args.kwargs["caption"])
        self.assertEqual(edit.await_count, 7)
        for call in edit.await_args_list:
            self.check_screen(call.kwargs)
            self.assertEqual(call.kwargs["message_id"], 42)
        row = problem("processing")
        row["fields_json"] = json.dumps(dict(username="alice", card=card))
        await gift_orders.paid_card(row)
        self.assertIn("Оплата получена", edit.await_args.kwargs["caption"])
        row["status"] = "completed"
        await gift_orders.complete(row)
        self.assertIn("✅ Готово", edit.await_args.kwargs["caption"])
        buttons = edit.await_args.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([(b.text, b.callback_data) for b in buttons],
                         [("🧾 Покупки", "profile_history:receipt"), ("‹ Главное меню", "new_main")])
        self.assertEqual(edit.await_args.kwargs["message_id"], 42)
        self.msg.answer_photo.assert_awaited_once()
        self.msg.answer.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    async def test_cancel_mixed_after_provider_check_and_detach_card(self):
        order = dict(user_id=123, status="pending", amount_rub=700, coins_spent=100, pack="gft:stars:500")
        view = dict(product="stars", rest=700, expPrice=800)
        for review in (False, True):
            caption, markup = chat._invoice(view, "gft_test", "https://example.org", review=review)
            self.assertNotIn("останется в покупках", caption)
            cancel = markup.inline_keyboard[-1][-1].callback_data
            self.assertEqual(cancel, "gft:cancel:stars:gft_test")
        with patch.object(chat, "fk_get_order", AsyncMock(side_effect=[order, dict(order, status="cancelled")])), \
                patch.multiple(common, fk_check_order_status=AsyncMock(return_value={"status": "new"}),
                               _web_pay_rollback=AsyncMock(), fk_credit_paid_order=AsyncMock()):
            await self.click(cancel)
            common.fk_check_order_status.assert_awaited_once_with("gft_test", for_cancel=True)
            common._web_pay_rollback.assert_awaited_once_with("gft_test", 123, 100)
            common.fk_credit_paid_order.assert_not_awaited()
        sql, oid, uid = self.pool.execute.await_args.args
        self.assertEqual((oid, uid), ("gft_test", 123))
        self.assertIn("client_msg_id=NULL", sql)
        self.assertIn("fields_json-'card'", sql)
        self.assertIn("Счёт отменён", self.client.edit_message_caption.await_args.kwargs["caption"])

    async def test_cancel_checks_owner_uncertainty_payment_and_racing_webhook(self):
        order = dict(user_id=123, status="pending", amount_rub=700, coins_spent=100, pack="gft:stars:500")
        paid = dict(status="paid", amount=700)
        cancel = "gft:cancel:stars:gft_test"
        with patch.object(chat, "fk_get_order", AsyncMock(side_effect=[
                dict(order, user_id=456), order, order, order, dict(order, status="paid")])), \
                patch.multiple(common, fk_check_order_status=AsyncMock(side_effect=[None, paid, {"status": "new"}]),
                               _web_pay_rollback=AsyncMock(), fk_credit_paid_order=AsyncMock()):
            await self.click(cancel)
            common.fk_check_order_status.assert_not_awaited()
            await self.click(cancel)
            self.assertIn("остаётся открыт", self.cb.answer.await_args.args[0])
            await self.click(cancel)
            common.fk_credit_paid_order.assert_awaited_once_with(
                "gft_test", dict(user_id=123, credits=0, amount=700), source="manual_check", checked=paid)
            common._web_pay_rollback.assert_not_awaited()
            await self.click(cancel)
            self.assertIn("не подтверждена", self.cb.answer.await_args.args[0])
        self.client.edit_message_caption.assert_not_awaited()
        self.pool.execute.assert_not_awaited()

    async def test_back_during_checkout_preserves_selection_and_separate_invoice(self):
        await self.click("gft:self:stars")
        await self.click(f"gft:pick:stars:{(await self.state.get_data())['token']}:50")
        token = (await self.state.get_data())["token"]
        edit = self.client.edit_message_caption
        back = self.check_screen(edit.await_args.kwargs)["‹ Назад"]
        self.msg.answer_photo.return_value.message_id = 91
        async def checkout(*args, **kwargs):
            cb = AsyncMock(message=self.msg, bot=self.client, data=back)
            cb.from_user.id = 123
            await chat.gift_callback(cb, self.state)
            return dict(ok=True, paidByCoins=False, orderId="gft_test", rest=90, url="https://example.org")
        with patch.object(gift_shop, "checkout", checkout):
            await self.click(f"gft:pay:stars:{token}:sbp")
        self.assertIn("Сколько звёзд", edit.await_args.kwargs["caption"])
        self.assertEqual((await self.state.get_data())["card"]["msg"], 42)
        invoice = self.msg.answer_photo.await_args.kwargs["reply_markup"]
        self.assertEqual(invoice.inline_keyboard[0][0].url, "https://example.org")
        binding, cleanup = self.pool.execute.await_args_list
        self.assertEqual(json.loads(binding.args[-1])["msg"], 91)
        self.assertEqual(cleanup.args[1:], ("gft_test", 91))

    async def test_menu_during_checkout_does_not_reuse_delivery_target(self):
        await self.state.set_data(dict(checkout_method="coins", card=dict(chat=123, msg=42)))
        with patch.multiple(handlers_user, get_credits=AsyncMock(return_value=1), show_section=AsyncMock()):
            await handlers_user.back_main(self.cb, self.state)
            self.assertFalse(handlers_user.show_section.await_args.kwargs.get("edit"))
        row = problem("processing")
        row["fields_json"] = json.dumps(dict(username="alice", card=dict(chat=123, msg=42)))
        await gift_orders.paid_card(row)
        self.assertEqual(self.client.edit_message_caption.await_args.kwargs["message_id"], 42)

    async def test_cancelled_provider_hides_link_and_offers_restart(self):
        self.pool.fetchrow.return_value = dict(problem("pending"), checkout_url="https://example.org",
                                              payment_review_at=None)
        self.pool.fetchval.return_value = "pending"
        order = dict(user_id=123, status="pending", amount_rub=700, pack="gft:stars:500")
        with patch.object(common, "fk_check_order_status", AsyncMock(return_value={"status": "cancelled"})):
            await chat.payment_status(self.cb, order, "gft_test")
        screen = self.client.edit_message_caption.await_args.kwargs
        self.assertIn("Счёт отменён", screen["caption"])
        buttons = [b for row in screen["reply_markup"].inline_keyboard for b in row]
        self.assertFalse(any(b.url for b in buttons))
        self.assertEqual((buttons[0].text, buttons[0].callback_data), ("Новый заказ", "gft:start:stars"))

    async def test_invalid_input_then_navigation_clears_gift_state(self):
        await self.click("gft:other:stars")
        text = AsyncMock(bot=self.client, text="!")
        text.chat.id = text.from_user.id = 123
        await chat.gift_input(text, self.state)
        error = self.client.edit_message_caption.await_args.kwargs
        history = self.check_screen(error)["🧾 Покупки"]
        self.assertEqual(await self.state.get_state(), chat.GiftInput.recipient.state)
        for destination in (history, "menu_shop", "menu_profile", "back_main"):
            self.cb.data = destination
            await chat._leave_gift_input(AsyncMock(), self.cb, {"state": self.state})
            self.assertIsNone(await self.state.get_state())
            self.assertEqual(await self.state.get_data(), {})
            await self.state.set_state(chat.GiftInput.number)

    async def test_escaped_name_and_back(self):
        await chat.choose(self.msg, self.state, "premium", 'a<&"b', card=dict(chat=123, msg=42, photo=True))
        kwargs = self.client.edit_message_caption.await_args.kwargs
        self.assertIn("<code>@a&lt;&amp;&quot;b</code>", kwargs["caption"])
        self.assertEqual(self.check_screen(kwargs)["‹ Назад"], "gft:home:premium")

    async def test_pending_check_and_back_keep_original_invoice(self):
        row = problem("pending")
        card = dict(chat=123, msg=42, photo=True)
        row.update(fields_json=json.dumps(dict(username="alice", card=card)),
                   checkout_url="https://example.org", payment_review_at=None)
        order = dict(user_id=123, status="pending", amount_rub=700, pack="gft:stars:500")
        self.pool.fetchrow.return_value = row
        self.pool.fetchval.return_value = "pending"
        edit = self.client.edit_message_caption
        with patch.object(common, "fk_check_order_status", AsyncMock(return_value={"status": "new"})), \
                patch.object(chat, "fk_get_order", AsyncMock(return_value=order)), \
                patch.object(gift_shop, "checkout", AsyncMock()) as checkout:
            await chat.payment_status(self.cb, order, "gft_test")
            kwargs = edit.await_args.kwargs
            self.assertIn("Платёж пока не виден", kwargs["caption"])
            self.assertIn("Монетками: <b>100</b>", kwargs["caption"])
            await self.click(self.check_screen(kwargs)["‹ Назад"])
            await self.click(self.check_screen(edit.await_args.kwargs)["К счёту"])
            self.assertEqual(edit.await_args.kwargs["reply_markup"].inline_keyboard[0][0].url, row["checkout_url"])
            self.assertEqual(edit.await_count, 3)
            checkout.assert_not_awaited()

    async def test_missing_cover_and_input_error(self):
        chat._COVERS["premium"] = Path(__file__).with_name("missing.png")
        self.msg.photo = []
        self.msg.answer.return_value.message_id = 42
        await self.click("gft:start:premium")
        self.msg.answer_photo.assert_not_awaited()
        await self.click("gft:other:premium")
        text = AsyncMock(bot=self.client, text="@alice")
        text.chat.id = text.from_user.id = 123
        gift_shop.offers.side_effect = ValueError("provider details")
        await chat.gift_input(text, self.state)
        kwargs = self.client.edit_message_text.await_args.kwargs
        self.assertEqual(kwargs["message_id"], 42)
        self.assertIn(chat._RETRY, kwargs["text"])
        self.assertNotIn("provider details", kwargs["text"])
        self.msg.answer.assert_awaited_once()

    async def test_entry_from_shop_and_deleted_card_reuse_file_id(self):
        caption, markup = chat.start_screen("premium", "alice")
        self.client.send_photo.return_value = Mock(photo=[Mock(file_id="cached")])
        request = SendMessage(chat_id=123, text=caption, reply_markup=markup)
        await chat._shop_entry(AsyncMock(), self.client, request)
        self.client.send_photo.assert_awaited_once()
        self.client.edit_message_caption.side_effect = RuntimeError("message to edit not found")
        self.msg.answer_photo.return_value.message_id = 77
        await self.click("gft:other:premium")
        self.assertEqual(self.msg.answer_photo.await_args.kwargs["photo"], "cached")
        self.assertEqual((await self.state.get_data())["card"]["msg"], 77)


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool, self.conn = mock_pool()
        self.notice = AsyncMock(return_value=True)
        self.enterContext(patch.dict("sys.modules", gift_orders=gift_orders))
        self.enterContext(patch.multiple(gift_orders, get_pool=AsyncMock(return_value=self.pool), notify=self.notice))
        self.pool.fetchrow.return_value = problem("failed")
        self.supplier = Mock(list_orders=AsyncMock(return_value=[]), get_order=AsyncMock())
        self.enterContext(patch.object(gift_orders, "client", self.supplier))

    async def test_compensation_once_in_same_transaction(self):
        self.conn.fetchrow.side_effect = [problem("refunded"), None]
        with patch.object(gift_orders, "add_coins", AsyncMock()) as credit:
            await gift_orders.owner_action("gft_test", "refund")
            await gift_orders.owner_action("gft_test", "refund")
        _, oid, target, allowed = self.conn.fetchrow.call_args.args
        self.assertEqual(target, "refunded")
        self.assertIn("supplier_refunded", allowed)
        credit.assert_awaited_once_with(123, 800, reason=f"Возврат {oid}", conn=self.conn)
        self.notice.assert_awaited_once()

    async def test_manual_close_without_compensation(self):
        self.conn.fetchrow.return_value = problem("completed")
        with patch.object(gift_orders, "add_coins", AsyncMock()) as credit:
            await gift_orders.owner_action("gft_test", "close")
        self.assertEqual(self.conn.fetchrow.call_args.args[2], "completed")
        self.assertIn("supplier_refunded", self.conn.fetchrow.call_args.args[3])
        credit.assert_not_called()

    async def test_retry_only_undelivered_admin_card(self):
        row = problem("partially_completed")
        self.notice.side_effect = [False, True, True]
        await gift_orders.manual_card(row)
        self.pool.execute.assert_not_called()
        self.pool.fetch.side_effect = [[], [row], []]
        await background._giftapi_sync(self.pool)
        self.assertIn("admin_notified_at IS NULL", self.pool.fetch.await_args_list[1].args[0])
        self.assertIn("admin_notified_at=NOW()", self.pool.execute.call_args.args[0])
        self.assertEqual([call.args[0] for call in self.notice.await_args_list],
                         [gift_orders.ADMIN_ID, 123, gift_orders.ADMIN_ID])

    async def test_problem_menu_offers_same_actions(self):
        cb = AsyncMock(data="adm_gft:problems")
        cb.from_user.id = chat.ADMIN_ID
        self.pool.fetch.return_value = [problem(s) for s in gift_orders.PROBLEM_STATUSES]
        with patch.object(chat, "get_pool", AsyncMock(return_value=self.pool)):
            await chat.gift_admin(cb, AsyncMock())
        self.assertEqual(self.notice.await_count, len(gift_orders.PROBLEM_STATUSES))
        for call in self.notice.await_args_list:
            buttons = call.kwargs["reply_markup"].inline_keyboard
            self.assertIn("adm_gft:refund:gft_test", [r[0].callback_data for r in buttons])

    async def test_background_miss_only_fails_reconciled_version(self):
        row = dict(fk_order_id="gft_test", status="processing", giftapi_uuid=None, updated_at=123)
        self.pool.fetch.side_effect = [[], [], [row]]
        self.pool.fetchrow.return_value = None
        await background._giftapi_sync(self.pool)
        self.supplier.list_orders.assert_awaited_once_with("gft_test")
        sql, oid, _, version = self.pool.fetchrow.call_args.args
        self.assertIn("updated_at=$3 AND giftapi_uuid IS NULL", sql)
        self.assertEqual((oid, version), ("gft_test", 123))
        self.notice.assert_not_called()

    async def test_backoff_on_failed_events_and_orders(self):
        event = dict(idempotency_key="key", event="order.refunded", order_uuid="uuid")
        rows = [dict(fk_order_id=oid, status="processing", giftapi_uuid=oid) for oid in ("gft_a", "gft_b")]
        self.pool.fetch.side_effect = [[event], [], rows]
        with patch.object(gift_orders.client, "get_order", AsyncMock(side_effect=TimeoutError)), \
                patch.object(gift_orders, "reconcile", AsyncMock(side_effect=[TimeoutError, True])) as sync:
            await background._giftapi_sync(self.pool)
        self.assertEqual(sync.await_count, 2)
        for call in self.pool.fetch.await_args_list[:3]:
            self.assertIn("next_retry_at<=NOW()", call.args[0])
        self.assertEqual(self.pool.fetchval.await_count, 3)
        for call in self.pool.fetchval.await_args_list:
            self.assertIn("attempts=attempts+1", call.args[0])
            self.assertIn("next_retry_at=NOW()+", call.args[0])
        self.pool.execute.assert_awaited_once()
        self.assertEqual(self.pool.execute.call_args.args[1], "gft_b")


class PlategaTests(unittest.IsolatedAsyncioTestCase):
    async def test_poll_manual_and_callback_mismatch_alert_once(self):
        pool, conn = mock_pool()
        row = dict(order_id="gft_test", tx_id="tx", provider="platega", amount=90, status="PENDING")
        conn.fetch.return_value = [row]
        conn.fetchrow.return_value = row
        # Simulate stale reads racing the first conditional UPDATE.
        pool.fetchval.side_effect = [1, None, 90, None]
        api = AsyncMock(return_value=(200, {"status": "CONFIRMED", "paymentDetails": {"amount": 80}}))
        notice = AsyncMock()
        with patch.dict("sys.modules", db=db), \
                patch.multiple(platega, configured=Mock(return_value=True), _pool=AsyncMock(return_value=pool),
                               _api=api, bot=Mock(send_message=notice)), \
                patch.object(platega.asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError])):
            with self.assertRaises(asyncio.CancelledError):
                await platega.poll_loop()
            notice.assert_awaited_once()
            self.assertEqual(await platega.check_order("gft_test"), {"status": "failed"})
            await platega._confirm("gft_test", "tx", 80, "callback")
            row["status"] = "MISMATCH"
            self.assertEqual(await platega.check_order("gft_test"), {"status": "failed"})
        notice.assert_awaited_once()
        self.assertEqual(api.await_count, 2)
        updates = [call.args[0] for call in pool.fetchval.await_args_list if "UPDATE" in call.args[0]]
        self.assertEqual(len(updates), 3)
        self.assertTrue(all("status<>'MISMATCH'" in q for q in updates))


class Round2Tests(unittest.IsolatedAsyncioTestCase):
    def pending(self, rest, url=None, method="coins"):
        return dict(fk_order_id="gft_r", checkout_url=url, price_rub=800, amount_rub=rest,
                    status="pending", payment_method=method)

    async def test_coin_checkout_interrupted_after_debit_is_finished_once(self):
        pool, _ = mock_pool()
        pool.fetchrow.return_value = self.pending(0)
        pool.fetchval.return_value = "paid"
        with patch.object(gift_shop, "recover_coin_order", AsyncMock(return_value=True)) as deliver:
            r = await gift_shop._existing_checkout(pool, 1, uuid4(), recover=True)
        deliver.assert_awaited_once_with("gft_r", 1, 800)
        self.assertTrue(r["paidByCoins"] and r["paid"])

    async def test_unfinished_coin_checkout_is_not_reported_paid(self):
        pool, _ = mock_pool()
        pool.fetchrow.return_value = self.pending(0)
        pool.fetchval.return_value = "pending"
        with patch.object(gift_shop, "recover_coin_order", AsyncMock(return_value=False)):
            r = await gift_shop._existing_checkout(pool, 1, uuid4(), recover=True)
        self.assertFalse(r["paidByCoins"] or r["paid"])
        self.assertIn("Не плати повторно", r["msg"])

    async def test_mixed_checkout_without_link_gets_link_without_new_debit(self):
        pool, _ = mock_pool()
        pool.fetchrow.return_value = self.pending(300, method="sbp")
        with patch.object(gift_shop, "_payment_link", AsyncMock(return_value="https://pay")) as link, \
                patch.object(gift_shop, "deduct_coins", AsyncMock()) as debit:
            r = await gift_shop._existing_checkout(pool, 1, uuid4(), recover=True)
        link.assert_awaited_once_with("gft_r", 1, 300, "sbp")
        debit.assert_not_called()
        self.assertEqual((r["url"], r["paidByCoins"]), ("https://pay", False))

    async def test_background_recovers_stuck_coin_orders(self):
        pool, _ = mock_pool()
        pool.fetch.return_value = [dict(fk_order_id="gft_r", user_id=1, price_rub=800)]
        with patch.object(gift_shop, "recover_coin_order", AsyncMock()) as deliver:
            await gift_shop.recover_stuck_checkouts(pool)
        deliver.assert_awaited_once_with("gft_r", 1, 800)
        self.assertIn("amount_rub=0", pool.fetch.call_args.args[0])


class SupplierLiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool, self.conn = mock_pool()
        self.notice = AsyncMock(return_value=True)
        self.enterContext(patch.multiple(gift_orders, get_pool=AsyncMock(return_value=self.pool), notify=self.notice))

    async def test_live_supplier_order_revives_local_failure(self):
        self.pool.fetchrow.return_value = problem("processing")
        await gift_orders.apply_result("gft_test", {"id": "u1", "external_id": "gft_test", "status": "processing"})
        sql = self.pool.fetchrow.call_args.args[0]
        self.assertIn("status='processing'", sql)
        self.assertIn("status='failed'", sql)
        self.assertIn("ещё выполняется", self.notice.call_args.args[1])

    async def test_no_compensation_while_supplier_still_delivering(self):
        row = dict(problem("failed"), giftapi_uuid="u1")
        self.pool.fetchrow.return_value = row
        live = {"id": "u1", "external_id": "gft_test", "status": "processing"}
        supplier = Mock(get_order=AsyncMock(return_value=live), list_orders=AsyncMock())
        with patch.object(gift_orders, "client", supplier), \
                patch.object(gift_orders, "apply_result", AsyncMock()) as apply, \
                patch.object(gift_orders, "add_coins", AsyncMock()) as credit:
            msg = await gift_orders.owner_action("gft_test", "refund")
        self.assertIn("выполняется", msg)
        apply.assert_awaited_once()
        credit.assert_not_called()
        self.conn.fetchrow.assert_not_called()

    async def test_no_compensation_when_supplier_check_fails(self):
        self.pool.fetchrow.return_value = problem("failed")
        supplier = Mock(list_orders=AsyncMock(side_effect=TimeoutError))
        with patch.object(gift_orders, "client", supplier):
            msg = await gift_orders.owner_action("gft_test", "close")
        self.assertIn("Не удалось сверить", msg)
        self.conn.fetchrow.assert_not_called()


class PaymentGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_closed_gift_order_is_not_payable(self):
        with patch.dict("sys.modules", db=db), \
                patch.object(db, "fk_get_order", AsyncMock(return_value={"status": "refunded"})), \
                patch.object(platega, "_choose_and_redirect", AsyncMock()) as route:
            r = await platega._serve("gft_x", "300")
        self.assertEqual(r.status, 410)
        route.assert_not_called()

    async def test_gift_check_error_never_falls_back_to_freekassa(self):
        with patch.dict("sys.modules", db=db), \
                patch.object(db, "fk_get_order", AsyncMock(side_effect=OSError)):
            r = await platega._serve("gft_x", "300")
        self.assertEqual(r.status, 503)

    async def test_freekassa_mismatch_alerts_once(self):
        pool, _ = mock_pool()
        pool.fetchval.side_effect = [1, None]
        notice = AsyncMock()
        with patch.object(common, "get_pool", AsyncMock(return_value=pool)), \
                patch.object(common, "bot", Mock(send_message=notice)):
            await common._gift_payment_review("gft_x", 300, 250, "FreeKassa")
            await common._gift_payment_review("gft_x", 300, 250, "FreeKassa")
        notice.assert_awaited_once()
        self.assertIn("payment_review_at IS NULL", pool.fetchval.call_args.args[0])

    def test_net_cost_subtracts_partial_supplier_refund(self):
        sql = common.GIFT_NET_COST_SQL
        self.assertIn("refund_json->>'amount'", sql)
        self.assertIn("'supplier_refunded'", sql)
        self.assertIn("GREATEST(", sql)

    def test_recs_without_gift_ui_drop_auto_services(self):
        src = inspect.getsource(common._inject_recs_build)
        self.assertIn("function openTelegramGift", src)
        self.assertIn("_cat.pop(key, None)", src)


class FollowUpTests(unittest.IsolatedAsyncioTestCase):
    async def test_follow_up_stops_once_order_leaves_processing(self):
        pool, _ = mock_pool()
        pool.fetchval.side_effect = ["processing", "processing", "completed"]
        with patch.object(gift_orders, "get_pool", AsyncMock(return_value=pool)), \
                patch.object(gift_orders.asyncio, "sleep", AsyncMock()), \
                patch.object(gift_orders, "reconcile", AsyncMock(side_effect=[TimeoutError, True])) as sync:
            await gift_orders.follow_up("gft_test", "u1")
        self.assertEqual(sync.await_count, 2)
        sync.assert_awaited_with("gft_test", "u1")


class ClientMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_card_has_full_order_details(self):
        notice = AsyncMock(return_value=True)
        row = dict(fk_order_id="gft_m", user_id=7, product="stars", quantity=500, price_rub=800,
                   fields_json='{"username":"alice"}')
        with patch.dict("sys.modules", common=common), patch.object(gift_orders, "notify", notice), \
                patch.object(common, "_order_ref_line", AsyncMock(return_value="🧾 Заказ #42")):
            await gift_orders.client_card(row, "🎉 Звёзды отправлены", "Доставлено ✅", "Готово")
        text = notice.call_args.args[1]
        for part in ("🎉 Звёзды отправлены", "Заказ #42", "500 Telegram Stars", "@alice", "800 ₽", "Доставлено"):
            self.assertIn(part, text)
        self.assertIn("reply_markup", notice.call_args.kwargs)

    async def test_paid_notice_never_blocks_delivery(self):
        with patch.object(gift_orders, "client_card", AsyncMock(side_effect=KeyError("x"))):
            await gift_orders.paid_card({})
