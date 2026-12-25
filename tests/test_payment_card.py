"""Офлайн-проверки карты. Все поставщики, платежи и Telegram заменены заглушками."""
import asyncio
import hashlib
import hmac
import time
import json
import os
import re
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote, urlencode
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from cryptography.fernet import Fernet

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common
    import config
    import db
    import gift_cards as cards
    import gift_orders as orders
    import gift_shop as shop
    import handlers_cards as chat
    import handlers_shop
    import keyboards

SKU = "sku"
PRODUCT = dict(name="Rewarble Voucher USD", type="voucher_open_range", denomination_type="custom",
               fields=[dict(code="amount"), dict(code="quantity")], skus=[dict(id=SKU)])
PRICE = dict(sku_id=SKU, currency="USD", stock=9999, denomination_type="custom")
SECRET = "DEMO-XYZ-4321"
OID = "gft_" + "a" * 24


class CardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("sys.modules", common=common, config=config, db=db, gift_shop=shop,
                                     gift_orders=orders, gift_cards=cards, handlers_cards=chat, keyboards=keyboards))
        self.enterContext(patch.dict(os.environ, CARD_VOUCHER_KEY=Fernet.generate_key().decode(), BOT_TOKEN='1:test'))
        self.enterContext(patch.object(config, "ADMIN_ID", 99))
        self.pool, self.conn, self.api = AsyncMock(), AsyncMock(), AsyncMock()
        self.pool.acquire = Mock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=self.conn)))
        self.conn.transaction = Mock(return_value=AsyncMock())
        self.pool.fetchrow.return_value = None
        self.pool.fetchval.return_value = SKU
        self.conn.fetchval.return_value = "1"
        self.api.balance.return_value = dict(currency="USD", available_balance="900")
        self.api.products.return_value = [PRODUCT]
        self.api.pricelist.return_value = [PRICE]
        self.api.quote.side_effect = lambda sku, f: dict(quote_id="q", currency="USD", amount=f["amount"],
                                                        total_amount="12.6", quantity=1)
        self.cfg = {k: v[1] for k, v in shop.SETTINGS.items()}
        self.enterContext(patch.multiple(shop, get_pool=AsyncMock(return_value=self.pool),
                                         settings=AsyncMock(return_value=self.cfg),
                                         get_setting=AsyncMock(return_value="0"),
                                         _claimed_payment_link=AsyncMock(return_value="https://pay.fk.money/pay")))
        self.enterContext(patch.multiple(chat, get_pool=AsyncMock(return_value=self.pool),
                                         is_blocked=AsyncMock(return_value=False)))
        self.enterContext(patch.object(cards, "client", self.api))
        self.enterContext(patch.object(cards, "coins", AsyncMock(return_value=0)))
        self.enterContext(patch.multiple(orders, get_pool=AsyncMock(return_value=self.pool),
                                         client=self.api, notify=AsyncMock(return_value=True)))
        self.body = dict(product=cards.PRODUCT, quantity=10, method="sbp", checkout_id=uuid4().hex, expPrice=1450,
                         consent=True, termsVersion=cards.texts(self.cfg)["termsVersion"], kind="issue", amount=10)
        self.row = dict(product=cards.PRODUCT, fk_order_id=OID, quantity=10, price_rub=1450, user_id=7,
                        price_usd=Decimal("12.6"), paid=1450, sku_id=SKU, status="completed",
                        giftapi_uuid=None, updated_at=datetime.now(), error_msg=None,
                        fields_json=json.dumps(dict(fields=dict(amount=12.0, quantity=1), card=dict(chat=7, msg=13))))
        self.card = dict(id=2**63-1, uid=7, num=42, order_id=OID, step="s3", amount_usd=10, activated_at=None,
                         kind="issue", code_messages=[], created_at=datetime.now(), limited=False, has_code=True,
                         voucher_encrypted=cards.cipher().encrypt(SECRET.encode()),
                         issued_at=datetime(2026, 12, 26), renewal_at=datetime(2027, 1, 26))
        self.item = dict(sku_id=SKU, status="completed", delivery_data=[{"code": SECRET}])
        self.order = dict(external_id=OID, id="uuid", status="completed", items=[self.item])

    def test_face_and_limits(self):
        self.assertEqual([cards.face(x) for x in cards.PRESETS], list(map(Decimal, ("12", "22.5", "33", "54"))))
        self.assertEqual(cards.face("200"), Decimal("211.5"))
        for bad in (9, 201, -1, "10.0", 12.5, True, None):
            with self.assertRaises(ValueError):
                cards.face(bad)

    def test_strict_catalog(self):
        self.assertEqual(cards.sku_id([PRODUCT], [PRICE]), SKU)
        for change in (dict(type="voucher"), dict(name=PRODUCT["name"]+" "), dict(denomination_type="fixed"),
                       dict(fields=PRODUCT["fields"]+[dict(code="email")]), dict(fields=[]),
                       dict(skus=[]), dict(skus=PRODUCT["skus"]*2)):
            with self.assertRaises(ValueError):
                cards.sku_id([dict(PRODUCT, **change)], [PRICE])
        for change in (dict(stock=0), dict(currency="EUR"), dict(sku_id="other"), dict(denomination_type="fixed")):
            with self.assertRaises(ValueError):
                cards.sku_id([PRODUCT], [dict(PRICE, **change)])
        with self.assertRaises(ValueError):
            cards.sku_id([PRODUCT]*2, [PRICE])

    async def test_disabled_chat_callback_and_menu(self):
        self.assertEqual((self.cfg["cardOn"], self.cfg["card"]), ("0", "15"))
        self.enterContext(patch.dict(keyboards._GIFT_BTNS, card=False))
        self.assertNotIn("pc:home", str(keyboards.kb_main(7)))
        self.assertNotIn("pc:home", str(keyboards.kb_main(99)))
        self.assertIn("pc:home", str(keyboards.kb_admin_panel()))
        self.assertNotIn("pc:home", str((await handlers_shop._build_shop_menu(99))[1]))
        with patch.dict(keyboards._GIFT_BTNS, card=True):
            self.assertIn("pc:home", str(keyboards.kb_main(7)))
        msg = AsyncMock()
        msg.chat.id = 7
        self.pool.fetchval.return_value = None
        await chat.start(msg, 7)
        msg.answer.assert_awaited_once_with(cards.UNAVAILABLE)
        cb = AsyncMock(message=msg, data="pc:buy:10")
        cb.from_user.id = 7
        await chat.card_callback(cb, AsyncMock())
        cb.answer.assert_awaited_once_with(cards.UNAVAILABLE, show_alert=True)
        self.api.quote.assert_not_called()
        self.pool.fetchval.return_value = SKU
        with self.assertRaises(ValueError):
            await shop.checkout(7, self.body)
        self.assertIn("Выпуск карты", chat.terms(self.body, cards.texts(self.cfg))[0])
        self.assertTrue((await shop.checkout(99, self.body))["ok"])
        self.assertEqual(self.api.quote.call_args.args, (SKU, {"amount": 12.0, "quantity": 1}))

    async def test_api_visibility_no_cache_and_no_bypass(self):
        self.enterContext(patch.object(common, "_web_access_denied", AsyncMock(return_value=(False, ""))))
        verify = self.enterContext(patch.object(common, "_verify_tg_init_data", return_value=7))
        req = AsyncMock(path="/api/tg/prices")
        req.json.return_value = dict(self.body, catalog=True)
        for uid in (7, 99, 7):
            verify.return_value = uid
            resp = await shop.tg_api(req)
            self.assertEqual(json.loads(resp.text)["visible"], False)
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
        req.json.return_value = self.body
        for path in ("/api/tg/prices", "/api/tg/pay"):
            req.path = path
            self.assertFalse(json.loads((await shop.tg_api(req)).text)["ok"])
        self.pool.fetchrow.return_value = dict(product=cards.PRODUCT)
        with self.assertRaises(ValueError):
            await shop._existing_checkout(self.pool, 7, uuid4())
        shop._claimed_payment_link.assert_not_called()

    async def test_chat_coin_buttons_and_checkout(self):
        shop.get_setting.return_value = "1"
        state = AsyncMock()
        base = dict(self.body, uid=7, mid=13, reviewed=True, consent=False)
        for balance, label, method, used in ((0, None, None, 0), (500, "500 монет + СБП", "sbp", 500),
                                             (9999, "Монетками · 1450", "coins", 1450)):
            cards.coins.return_value = balance
            data = dict(base)
            state.get_data.return_value = dict(pc=data)
            token = data["checkout_id"]
            text, kb = await chat.checkout_step(state, 7, 13, "agree", token)
            found = [b.text for row in kb.inline_keyboard for b in row if (b.callback_data or "").startswith("pc:coins:")]
            self.assertEqual(len(found), int(bool(label)))
            result = dict(ok=True, orderId=OID, rest=1450-used, url="https://pay.fk.money/x" if used < 1450 else None)
            with patch.object(shop, "checkout", AsyncMock(return_value=result)) as pay, patch.object(
                    cards, "order", AsyncMock(return_value=dict(ok=True, state="preparing", title="Готовим код",
                                                                text="", url=None, cardId=None))):
                view = await chat.checkout_step(state, 7, 13, "coins", token)
            if not label:
                pay.assert_not_called()
                continue
            self.assertTrue(found[0].startswith(label))
            self.assertEqual((pay.call_args.args[1]["method"], pay.call_args.args[1]["expCoins"]), (method, used))
            self.assertIn("Списали 500" if used < 1450 else "Готовим код", view[0])

    async def test_key_from_bot_token(self):
        with patch.dict(os.environ, CARD_VOUCHER_KEY="", BOT_TOKEN="1:first"):
            secret = cards.cipher().encrypt(SECRET.encode())
            self.assertEqual(cards.cipher().decrypt(secret).decode(), SECRET)
            self.assertNotIn("first", cards.token_key())
            os.environ["CARD_VOUCHER_KEY"] = Fernet.generate_key().decode()
            self.assertEqual(cards.cipher().decrypt(secret).decode(), SECRET)
            os.environ.update(CARD_VOUCHER_KEY="", BOT_TOKEN="1:second")
            with self.assertRaises(Exception):
                cards.cipher().decrypt(secret)

    async def test_missing_key_prevents_payment_and_enable(self):
        for key, token in (("", ""), ("not-a-key", "1:test")):
            os.environ.update(CARD_VOUCHER_KEY=key, BOT_TOKEN=token)
            with self.assertRaisesRegex(ValueError, "CARD_VOUCHER_KEY"):
                await shop.save_settings({"cardOn": True})
            with self.assertRaises(ValueError):
                await shop.checkout(99, self.body)
        self.api.quote.assert_not_called()
        shop._claimed_payment_link.assert_not_called()

    async def test_promo_changed_price_and_switch(self):
        shop.get_setting.return_value = "1"
        self.assertEqual((await shop.checkout(7, dict(self.body, promo="TEST")))["error"], "promo")
        self.assertEqual((await shop.checkout(7, dict(self.body, expPrice=1)))["price"], 1450)
        self.conn.fetchval.return_value = "0"
        with self.assertRaises(ValueError):
            await shop.checkout(7, self.body)
        shop._claimed_payment_link.assert_not_called()

    async def test_same_private_screen_from_confirmation_to_invoice(self):
        shop.get_setting.return_value = "1"
        state = AsyncMock()
        state.get_data.return_value = {}
        state.update_data.side_effect = lambda **kw: state.get_data.return_value.update(kw)
        state.set_data.side_effect = lambda data: setattr(state.get_data, "return_value", data)
        cb = AsyncMock(data="pc:buy:10")
        cb.from_user.id = cb.message.chat.id = 7
        cb.message.message_id = 13
        await chat.card_callback(cb, state)
        for expected, index in (("Что понадобится", 0), ("Для оплаты отметь", 0), ("К оплате", 1)):
            kwargs = cb.bot.edit_message_caption.call_args.kwargs
            self.assertIn(expected, kwargs["caption"])
            shop._claimed_payment_link.assert_not_called()
            cb.data = kwargs["reply_markup"].inline_keyboard[index][0].callback_data
            await chat.card_callback(cb, state)
        await chat.card_callback(cb, state)
        shop._claimed_payment_link.assert_awaited_once()
        self.assertEqual(cb.bot.edit_message_caption.await_count, 4)
        cb.bot.send_photo.assert_not_called()
        stored = json.loads(self.conn.fetchval.call_args.args[5])
        self.assertEqual(stored["card"], dict(chat=7, msg=13))
        self.assertEqual(stored["fields"], dict(amount=12, quantity=1))
        self.assertEqual(cb.bot.edit_message_caption.call_args.kwargs["message_id"], 13)

    async def test_resume_does_not_change_step_and_help_has_order(self):
        self.pool.fetchrow.return_value = self.card
        caption, _ = await chat.personal(7, "resume", str(self.card["id"]))
        self.assertIn("Шаг 3", caption)
        await chat.personal(7, "help", str(self.card["id"]))
        self.pool.execute.assert_not_awaited()

    async def test_foreign_card_never_shows_or_advances(self):
        self.pool.fetchrow.return_value = dict(self.card, uid=8)
        for action in ("s1", "p2", "show", "resume", "my", "help"):
            view = await chat.personal(7, action, "12")
            self.assertNotIn(SECRET, str(view))
            self.assertIn("c.uid=$1", self.pool.fetchrow.call_args.args[0])
            self.assertEqual(self.pool.fetchrow.call_args.args[1:], (7, 12))
        self.pool.execute.assert_not_called()

    async def test_repeat_payment_timeout_reconcile_only(self):
        self.pool.fetchrow.side_effect = [self.row, None, dict(self.row, cost_usd=Decimal("12.6"))]
        self.api.create_order.side_effect = TimeoutError()
        self.api.list_orders.side_effect = TimeoutError()
        with patch.object(orders, "paid_card", AsyncMock()), patch.object(orders, "fail", AsyncMock()) as fail:
            for _ in range(2):
                await orders.giftapi_fulfill_after_payment(OID)
            fail.assert_not_called()
            self.assertIn("запрещён", await orders.owner_action(OID, "retry"))
        self.api.create_order.assert_awaited_once_with(OID, SKU, dict(amount=12.0, quantity=1), "q")
        self.api.list_orders.assert_awaited_once_with(OID)
        self.assertIn("cost_usd IS NULL", self.conn.fetchval.call_args.args[0])

    async def test_webhook_duplicate_and_secret_storage(self):
        self.item["error_message"] = SECRET
        self.api.get_order.return_value = self.order
        self.conn.fetchrow.side_effect = [self.row, None]
        with patch.object(orders, "complete", AsyncMock()) as done, self.assertNoLogs(level="WARNING"):
            for key in ("one", "two"):
                await orders.process_event(key, "order.status_changed", "uuid")
            done.assert_awaited_once_with(self.row)
        self.assertNotIn(SECRET, str(self.conn.mock_calls))
        self.assertNotIn(SECRET, str(orders.notify.mock_calls))
        self.assertNotIn(SECRET, orders.title(self.row))
        stored = self.conn.execute.call_args_list[0].args
        self.assertIn("INSERT INTO payment_cards", stored[0])
        self.assertEqual(cards.cipher().decrypt(stored[5]).decode(), SECRET)
        self.assertEqual(stored[6], "active")

    async def test_empty_and_unknown_encrypted_review(self):
        for delivery in ([], [{"code": ""}], [{"unknown": SECRET}], [{"code": SECRET}, {"code": "extra"}]):
            self.item.update(delivery_data=delivery, error_message=SECRET)
            self.conn.fetchrow.side_effect = [self.row, dict(self.row, status="needs_review")]
            with patch.object(orders, "client_card", AsyncMock()):
                self.assertEqual(await orders.apply_result(OID, self.order), "needs_review")
            stored = self.conn.execute.call_args.args
            self.assertEqual(json.loads(cards.cipher().decrypt(stored[5])), self.order)
            self.assertEqual(stored[6], "needs_review")
            self.assertNotIn(SECRET, str(self.conn.mock_calls))
            self.assertNotIn(SECRET, str(orders.notify.mock_calls))

    async def test_repeat_display_and_safe_edit_failure(self):
        self.pool.fetchrow.return_value = dict(self.card, step="s1")
        bot = AsyncMock()
        bot.send_message.return_value.message_id = 19
        for _ in range(2):
            view = await chat.personal(7, "show", str(self.card["id"]), bot)
            self.assertNotIn(SECRET, str(view))
            args = bot.send_message.call_args.kwargs
            self.assertTrue(args["protect_content"])
            self.assertEqual(args["chat_id"], 7)
            self.assertIn(SECRET, args["text"])
            self.assertEqual(args["reply_markup"].inline_keyboard[0][0].copy_text.text, SECRET)
        bot.edit_message_caption.side_effect = RuntimeError(SECRET)
        with self.assertLogs(level="INFO") as logs:
            await chat.update(bot, 7, 13, view)
        self.assertNotIn(SECRET, str(logs.output))
        self.assertNotIn(SECRET, str(bot.send_photo.mock_calls))
        from premium_emoji import PremiumEmojiMiddleware
        request = AsyncMock(side_effect=RuntimeError("EMOJI " + SECRET))
        with self.assertNoLogs(level="WARNING"), self.assertRaises(RuntimeError):
            await PremiumEmojiMiddleware()(request, bot, Mock(**args))
        request.assert_awaited_once()
        bot.send_message.side_effect = RuntimeError(SECRET)
        self.assertNotIn(SECRET, str(await cards.reveal(self.pool, 7, 2, bot)))

    async def test_switched_off_section_still_serves_paid_client(self):
        self.pool.fetch.return_value = []
        self.assertTrue((await cards.api(7, "my", {}))["ok"])
        sql = next(c.args[0] for c in self.pool.fetchval.call_args_list if "giftapi_orders" in c.args[0])
        for clause in ("g.user_id=$1", "g.product='payment_card'", "f.status='paid'"):
            self.assertIn(clause, sql)
        with self.assertRaises(ValueError):
            await shop.require_card(7)

    def test_documented_pin_is_the_voucher_code(self):
        item = dict(self.item, delivery_data=[dict(pin=SECRET, serialNumber="S-1", expiration=None)])
        self.assertEqual(cards.delivery([item], SKU), SECRET)
        item["delivery_data"] = [dict(pin=SECRET, code="OTHER-1")]
        self.assertIsNone(cards.delivery([item], SKU))

    def test_payment_page_only_on_freekassa(self):
        for url in ("https://pay.fk.money/x", "https://card.pay.fk.life/x", "https://pay.freekassa.net/x"):
            self.assertEqual(cards.payment_url(url), url)
        for url in ("http://pay.fk.money/x", "https://evilfk.money/x", "https://fk.money.evil.com/x",
                    "https://pay.fk.money@evil.com/x", "https://pay.fk.money:8443/x", "javascript:alert(1)", ""):
            with self.assertRaises(ValueError):
                cards.payment_url(url)

    def test_captions_fit_telegram(self):
        tx = cards.texts(self.cfg)
        data = dict(self.body, quantity=200, expPrice=99999, consent=True)
        views = [chat.need(data, tx, "Подписка $199.99 и запас $0.50, обслуживание за прошлый месяц $2.49. Рекомендую $200.\n\n"),
                 chat.terms(data, tx), *(chat.instruction(self.cfg, i["key"]) for i in cards.services(self.cfg))]
        for text, markup in views:
            plain = re.sub(r"<[^>]+>", "", text)
            self.assertLessEqual(len(plain), 1024, plain[:60])
            self.assertLessEqual(len(markup.inline_keyboard), 8)
            for row in markup.inline_keyboard:
                for b in row:
                    self.assertLessEqual(len((b.callback_data or "").encode()), 64)

    async def test_reminder_claim_once_and_purge(self):
        sub = dict(self.card, price_usd=10, service_key="claude")
        self.pool.fetch.side_effect = [[], [sub], [], []]
        await cards.remind(self.pool)
        await cards.remind(self.pool)
        orders.notify.assert_awaited_once()
        sql = self.pool.fetch.call_args.args[0]
        for clause in ("reminded_at=NOW()", "reminded_at IS NULL", "INTERVAL '3 days'", "RETURNING"):
            self.assertIn(clause, sql)
        for clause in ("activated_at IS NOT NULL", "30 days", "voucher_encrypted=NULL"):
            self.assertIn(clause, self.pool.execute.call_args_list[0].args[0])
        roll = self.pool.execute.call_args_list[1].args[0]
        for clause in ("reminded_at=NULL", "INTERVAL '1 month'", "WHERE remind AND renewal_at<CURRENT_DATE"):
            self.assertIn(clause, roll)
        for part in ("$13", "1450 ₽", "Пополнить", "Не напоминать", "Claude"):
            self.assertIn(part, str(orders.notify.call_args))
        self.assertNotIn("Suno", str(orders.notify.call_args))

    async def test_photo_callback_limits_and_urls(self):
        tx = cards.texts(self.cfg)
        views = [await chat.home(99), chat.terms(self.body, tx), chat.need(self.body, tx),
                 chat.invoice(99999, OID, "https://pay.fk.money/pay"), await chat.prices(),
                 chat.instruction(self.cfg, "suno"), chat.instruction(self.cfg, "other")]
        self.assertIn("$10", views[0][0] + str(views[0][1]))
        for kind, steps in cards.STEPS.items():
            views.extend(chat.guide(dict(self.card, kind=kind), k) for k in steps[:-1])
        views.extend(chat.help_view(self.card, k) for k in ("", *cards.TOPICS))
        views.extend(chat.catalog(self.cfg, page) for page in (0, 1))
        urls = set()
        for caption, markup in views:
            self.assertLessEqual(len(caption), 1024)
            self.assertNotIn("—", caption)
            self.assertLessEqual(len(markup.inline_keyboard), 8)
            self.assertEqual(markup.inline_keyboard[-1][0].text, "Главное меню")
            for row in markup.inline_keyboard:
                for b in row:
                    self.assertLessEqual(len(b.text), 24)
                    self.assertLessEqual(len((b.callback_data or "").encode()), 64)
                    if b.web_app and "open=payment_card" not in b.web_app.url:
                        urls.add(b.web_app.url)
                        self.assertTrue(any(x.url == b.web_app.url for x in row))
                    if b.text == "Написать в поддержку":
                        self.assertIn("Заказ #42, шаг s3", unquote(b.url))
        self.assertEqual(urls, {cards.ROOT, cards.NEW, cards.STORE, "https://suno.com/pricing", "https://suno.com/account"})

    def test_migration_preserves_all_products(self):
        sql = Path(__file__).resolve().parents[1].joinpath("db.py").read_text(encoding="utf8")
        migration = sql.split("CREATE TABLE IF NOT EXISTS giftapi_orders")[1].split(
            "CREATE TABLE IF NOT EXISTS astravps_servers")[0]
        self.assertIn("conname='giftapi_product_v6'", migration)
        self.assertIn("DROP CONSTRAINT IF EXISTS giftapi_product_v5", migration)
        self.assertIn("ADD CONSTRAINT giftapi_product_v6 CHECK", migration)
        for product in ("stars", "premium", "steam", "esim", "esim_topup", "vps", "vps_renew", "vps_addon",
                        cards.PRODUCT):
            self.assertIn(f"'{product}'", migration)
        self.assertNotIn("DROP TABLE", migration)
        self.assertIn("CREATE TABLE IF NOT EXISTS payment_cards", migration)
        self.assertIn("order_id TEXT UNIQUE", migration)



    async def test_prices_and_terms_both_kinds(self):
        text, _ = await chat.prices()
        for phrase in ("Выпуск карты", "Пополнение карты", "$2.49", "4.5 %", "РФ и РБ", "документы",
                       "невозвратный", "Rewarble", "26.12.2026"):
            self.assertIn(phrase, text)
        for n in cards.PRESETS:
            self.assertEqual(text.count(f"${n} →"), 2)
            self.assertEqual(cards.face(n, "topup"), cards.face(n) - Decimal(".5"))
        self.assertNotIn("Suno", text)

    async def test_topup_requires_issued_card_and_uses_snapshot(self):
        shop.get_setting.return_value = "1"
        body = dict(self.body, kind="topup", price=1, fields={"amount": 1})
        self.pool.fetchval.return_value = False
        for action in ("pay", "quote"):
            self.assertEqual((await cards.api(7, action, body))["error"], "invalid")
        self.assertFalse((await shop.checkout(7, body))["ok"])
        self.api.quote.assert_not_called()
        self.pool.fetchval.return_value = True
        result = await cards.api(7, "pay", body)
        self.assertTrue(result["ok"])
        self.assertEqual(set(result), {"ok", "url", "orderId", "rest"})
        self.api.quote.assert_awaited_once_with(SKU, dict(amount=11.5, quantity=1))
        snapshot = json.loads(self.conn.fetchval.call_args.args[5])
        self.assertEqual(snapshot["kind"], "topup")
        self.assertEqual(snapshot["fields"]["amount"], 11.5)
        guides = " ".join(chat.guide(dict(self.card, kind="topup"), k)[0] for k in ("t1", "t2", "t3"))
        for phrase in ("ту же почту", "дороже", "Reward Cards", "Add", "Reload", "весь баланс", "остаток"):
            self.assertIn(phrase, guides)

    async def test_suggest_subscription_amount_and_custom_input(self):
        self.assertEqual(cards.suggested("10", "topup", self.cfg), 13)
        self.assertEqual(cards.suggested("10", "issue", self.cfg), 11)
        shop.get_setting.return_value = "1"
        state, msg = AsyncMock(), AsyncMock()
        msg.text = "10,00"
        msg.chat.id = msg.from_user.id = 7
        state.get_data.return_value = dict(pc_mid=9, action="suggest", arg="topup")
        await chat.custom_amount(msg, state)
        text = msg.bot.edit_message_caption.call_args.kwargs["caption"]
        self.assertIn("$13", text)
        self.assertIn("прошлый месяц", text)

    async def test_account_history_resume_empty_and_privacy(self):
        shop.get_setting.return_value = "1"
        self.pool.fetch.return_value = []
        self.assertIn("пока нет", (await chat.account(self.pool, 7))[0])
        orders_data = [dict(self.row, kind=k, card_id=2, payment_review_at=None, created_at=datetime.now())
                       for k in cards.KINDS]
        self.pool.fetch.side_effect = [[self.card], orders_data, [], [self.card], orders_data, []]
        data = await cards.api(7, "my", {})
        self.assertEqual(len(data["history"]), 2)
        self.assertTrue(data["cards"][0]["codeAvailable"])
        self.assertNotIn(SECRET, json.dumps(data))
        self.assertNotIn("voucher", json.dumps(data))
        view = str(await chat.account(self.pool, 7))
        for part in ("Пополнение", "Продолжить", "Пополнить", "Показать код", "Цены и условия",
                     "Помощь", "Баланс бот не видит", "Заполни анкету"):
            self.assertIn(part, view)
        for call in self.pool.fetch.call_args_list:
            self.assertEqual(call.args[1:], (7,))
            self.assertIn("=$1", call.args[0])

    async def test_order_states_and_stock(self):
        for status, expected in [("pending", "wait_pay"), ("processing", "preparing"), ("processing", "delayed"),
                                 ("needs_review", "review"), ("refunded", "refunded"), ("completed", "done"),
                                 ("cancelled", "closed")]:
            self.pool.fetchrow.return_value = dict(status=status, card_id=1, payment_review_at=None,
                                                  payment="pending", delayed=expected == "delayed",
                                                  checkout_url="https://pay.fk.money/pay")
            result = await cards.order(self.pool, 7, OID)
            self.assertEqual(result["state"], expected)
            self.assertTrue(result["text"] and result["title"])
            self.assertEqual(bool(result["url"]), expected == "wait_pay")
            self.assertEqual(bool(result["cardId"]), expected == "done")
        self.api.pricelist.return_value = []
        text = (await chat.home(99))[0]
        self.assertIn("Попробуй позже", text)

    async def test_nine_help_topics_and_support(self):
        self.pool.fetchrow.return_value = self.card
        data = await cards.api(99, "help", {})
        self.assertEqual(len(data["topics"]), 9)
        self.assertIn("Заказ #42, шаг s3", unquote(data["supportUrl"]))
        for topic in data["topics"]:
            self.assertIn(topic["text"], chat.help_view(self.card, topic["key"])[0])
        for phrase in ("Monthly", "Annual", "налог", "подряд", "баланс"):
            self.assertIn(phrase, cards.TOPICS["declined"][1])
        self.assertIn("Rewarble Support", cards.TOPICS["frozen"][1])

    async def test_service_catalog_pagination_verification_and_other(self):
        services = cards.services(self.cfg)
        self.assertEqual([s["key"] for s in services], list(config.SHOP_CATALOG))
        self.assertEqual([s["key"] for s in services if s["verified"]], ["suno"])
        for i, service in enumerate(services):
            self.assertIn("pc:service:" + service["key"], str(chat.catalog(self.cfg, i//8)))
            text, kb = chat.instruction(self.cfg, service["key"])
            self.assertEqual("проверена" in text, service["verified"])
            self.assertEqual(any(b.url for r in kb.inline_keyboard for b in r), bool(service["url"]))
        other = chat.instruction(self.cfg, "other")[0]
        for phrase in ("сам решает", "Monthly", "адрес", "налогом", "один раз", "Отключи автопродление"):
            self.assertIn(phrase, other)
        self.assertIn("По умолчанию", chat.instruction(self.cfg, "suno")[0])
        self.assertNotIn("проверена", chat.instruction(dict(self.cfg, cardVerified=""), "suno")[0])

    async def test_multiple_subscriptions_edit_owner_only(self):
        for key in ("claude", "other"):
            result = await cards.subscription(self.pool, 7, "sub_add",
                                              dict(service=key, price=10, renewal="2099-12-28"))
            self.assertTrue(result["ok"])
        self.assertEqual(self.pool.execute.await_count, 2)
        self.pool.fetchval.return_value = None
        for action in ("sub_del", "sub_remind"):
            self.assertEqual(await cards.subscription(self.pool, 8, action, dict(id=9, on=False)), cards.MISSING)
            sql, uid, sub, *_ = self.pool.fetchval.call_args.args
            self.assertIn("uid=$1 AND id=$2", sql)
            self.assertEqual((uid, sub), (8, 9))
        self.assertEqual(await cards.subscription(self.pool, 7, "sub_add", dict(service="<x>")), cards.INVALID)

    async def test_consent_version_stale_and_record_before_bill(self):
        shop.get_setting.return_value = "1"
        for invalid in (dict(consent=False), dict(consent=1), dict(termsVersion="old")):
            result = await cards.api(7, "pay", dict(self.body, **invalid))
            self.assertEqual(result["error"], "consent")
        self.assertEqual((await cards.api(7, "pay", dict(self.body, expPrice=1)))["error"], "stale")
        self.conn.execute.assert_not_called()
        shop._claimed_payment_link.assert_not_called()
        self.assertTrue((await shop.checkout(7, self.body))["ok"])
        sql, oid, uid, version = self.conn.execute.call_args_list[-2].args
        self.assertIn("card_consent_at=NOW()", sql)
        self.assertEqual(version, self.body["termsVersion"])
        self.assertIn("INSERT INTO fk_orders", self.conn.execute.call_args.args[0])
        self.assertNotEqual(version, cards.texts(dict(self.cfg, cardMonthly="3"))["termsVersion"])

    async def test_embedded_preview_only_for_admin_even_with_sales_enabled(self):
        for enabled in ("0", "1"):
            shop.get_setting.return_value = enabled
            self.assertIs((await cards.api(99, "info", {}))["embeddedPreview"], True)
            # Пользователь с уже оплаченным заказом сохраняет обычный доступ.
            self.pool.fetchval.return_value = 1
            data = await cards.api(7, "info", {"uid": 99, "embeddedPreview": True})
            self.assertIs(data["embeddedPreview"], False)

    async def test_signed_api_auth_expiry_and_no_store(self):
        self.enterContext(patch.object(common, "_web_access_denied", AsyncMock(return_value=(False, ""))))
        shop.get_setting.return_value = "1"
        req = AsyncMock(path="/api/tg/card/info")
        for age in (31*86400, -600, 0):
            fields = dict(auth_date=str(int(time.time())-age), user=json.dumps({"id": 7}))
            key = hmac.digest(b"WebAppData", config.BOT_TOKEN.encode(), "sha256")
            raw = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
            fields["hash"] = hmac.digest(key, raw.encode(), "sha256").hex()
            req.json.return_value = dict(initData=urlencode(fields), uid=99)
            resp = await shop.tg_api(req)
            self.assertEqual(resp.headers["Cache-Control"], "no-store")
            self.assertEqual(resp.status, 403 if age else 200)
        info = json.loads(resp.text)
        self.assertEqual(self.pool.fetchval.call_args.args[1], 7)
        self.assertTrue(info["ok"])
        self.assertIs(info["embeddedPreview"], False)
        self.assertEqual(info["texts"], cards.texts(self.cfg))
        self.assertEqual(len(info["steps"]["topup"]), 3)
        for item in info["texts"]["need"]:
            self.assertIn(item["note"], chat.need(self.body, info["texts"])[0])
        self.assertIn("Оплатить по ссылке", str(chat.need(self.body, info["texts"])))
        self.assertIn(cards.CHECK_SERVICE, chat.terms(self.body, info["texts"])[0])
        req.json.return_value["initData"] += "a"
        self.assertEqual((await shop.tg_api(req)).status, 403)
        shop.get_setting.return_value = "0"
        self.pool.fetchval.return_value = None
        for action in ("my", "code", "order", "info", "step", "pay", "sub_add", "quote"):
            self.assertEqual(await cards.api(7, action, self.body), cards.OFF)

    async def test_foreign_api_and_private_only(self):
        shop.get_setting.return_value = "1"
        for action in ("code", "order", "step"):
            result = await cards.api(7, action, dict(cardId=22, orderId=OID, step="use", uid=8))
            self.assertEqual(result, cards.MISSING)
            self.assertEqual(self.pool.fetchrow.call_args.args[1], 7)
            self.assertIn("=$1", self.pool.fetchrow.call_args.args[0])
        cb = AsyncMock(data="pc:show:22")
        cb.from_user.id, cb.message.chat.id = 7, -100
        await chat.card_callback(cb, AsyncMock())
        cb.answer.assert_awaited_once()
        cb.bot.send_message.assert_not_called()

    async def test_rotation_decryption_failure_code_limit_and_activation(self):
        shop.get_setting.return_value = "1"
        old = os.environ["CARD_VOUCHER_KEY"]
        new = Fernet.generate_key().decode()
        os.environ["CARD_VOUCHER_KEY"] = new + ", " + old
        self.pool.fetchrow.return_value = dict(self.card, step="s1", code_messages=[19, 20])
        self.assertEqual(await cards.api(7, "code", dict(cardId=2)), dict(ok=True, code=SECRET))
        self.assertEqual(Fernet(new).decrypt(cards.cipher().encrypt(b"ok")), b"ok")
        self.pool.fetchrow.return_value["limited"] = True
        self.assertEqual(await cards.reveal(self.pool, 7, 2), cards.LIMIT)
        self.assertIn("INTERVAL '10 seconds'", self.pool.fetchrow.call_args.args[0])
        self.pool.fetchrow.return_value["limited"] = False
        os.environ["CARD_VOUCHER_KEY"] = new
        failed = await cards.reveal(self.pool, 7, 2)
        self.assertIn("поддержку", failed["msg"])
        self.assertNotIn(SECRET, str(failed))
        bot = self.enterContext(patch.object(config, "bot", AsyncMock()))
        bot.delete_message.side_effect = [None, RuntimeError()]
        self.assertEqual(await cards.api(7, "step", dict(cardId=2, step="t2")), cards.INVALID)
        self.assertTrue((await cards.api(7, "step", dict(cardId=2, step="s2")))["ok"])
        self.assertIn("COALESCE(activated_at,NOW())", self.pool.fetchrow.call_args.args[0])
        self.assertTrue(self.pool.fetchrow.call_args.args[-1])
        self.assertEqual(bot.delete_message.await_count, 2)
        bot.edit_message_text.assert_awaited_once()
        self.pool.fetchrow.return_value = None
        self.assertEqual(await cards.reveal(self.pool, 7, 2), cards.MISSING)
        self.assertIn("c.activated_at IS NULL", self.pool.fetchrow.call_args.args[0])
        self.pool.fetchrow.return_value = dict(self.card, activated_at=datetime.now())
        self.assertEqual(await cards.advance(self.pool, 7, 2, "s1"), cards.INVALID)

    async def test_payment_signature_amount_currency(self):
        req = AsyncMock(remote="127.0.0.1", method="POST", headers={})
        req.text.return_value = ""
        credit = AsyncMock()
        self.enterContext(patch.multiple(common, FK_ALLOWED_IPS={"127.0.0.1"}, FK_SHOP_ID="123", FK_SECRET2="test",
                                         fk_credit_paid_order=credit, get_pool=AsyncMock(return_value=self.pool),
                                         _gift_payment_review=AsyncMock(),
                                         fk_get_order=AsyncMock(return_value=dict(user_id=7, credits=0,
                                                                                amount_rub=1450, status="pending"))))
        for value, currency, expected in (("1450", "RUB", "WRONG SIGN"), ("1450", "USD", "CURRENCY MISMATCH"),
                                          ("1449.99", "RUB", "AMOUNT MISMATCH"), ("1450", "RUB", "YES")):
            sign = hashlib.md5(f"123:{value}:test:{OID}".encode()).hexdigest()
            req.post.return_value = dict(MERCHANT_ID="123", MERCHANT_ORDER_ID=OID, AMOUNT=value,
                                         SIGN="bad" if expected == "WRONG SIGN" else sign, CURRENCY=currency)
            response = await common.fk_webhook_handler(req)
            self.assertEqual(response.text, expected)
            if expected != "YES":
                credit.assert_not_awaited()
        credit.assert_awaited_once()

    async def test_racing_fulfillment_and_webhooks(self):
        self.pool.fetchrow.side_effect = [self.row, None]
        self.api.create_order.return_value = self.order
        self.conn.fetchrow.side_effect = [self.row, None, None]
        self.api.get_order.return_value = self.order
        with patch.object(orders, "paid_card", AsyncMock()), patch.object(orders, "complete", AsyncMock()) as done:
            await asyncio.gather(*(orders.giftapi_fulfill_after_payment(OID) for _ in range(2)))
            await asyncio.gather(*(orders.process_event(k, "order.status_changed", "uuid") for k in ("a", "b")))
            self.api.create_order.assert_awaited_once()
            done.assert_awaited_once()
            self.assertIn("g.status='paid'", self.pool.fetchrow.call_args.args[0])
            self.assertEqual(sum("INSERT INTO payment_cards" in c.args[0] for c in self.conn.execute.call_args_list), 1)

    async def test_retry_rejection_negative_and_unknown(self):
        self.pool.fetchrow.return_value = self.row
        self.api.create_order.side_effect = cards.GiftError(422)
        with patch.object(orders, "paid_card", AsyncMock()), patch.object(orders, "fail", AsyncMock()) as fail:
            await orders.giftapi_fulfill_after_payment(OID)
            self.assertTrue(fail.call_args.kwargs["rejected"])
        old = dict(self.row, status="failed", cost_usd=Decimal("12.6"))
        with patch.object(orders, "giftapi_fulfill_after_payment", AsyncMock()) as run:
            self.pool.fetchrow.return_value = dict(old, card_rejected=True)
            await orders.owner_action(OID, "retry")
            run.assert_awaited_once_with(OID)
            self.api.list_orders.assert_not_called()
            self.pool.fetchrow.return_value = old
            for unknown in ([dict(external_id="wrong")], None, {}, TimeoutError(), cards.GiftError(503)):
                self.api.list_orders.side_effect = [unknown]
                self.assertIn("запрещён", await orders.owner_action(OID, "retry"))
            run.assert_awaited_once()
            self.api.list_orders.side_effect = [[]]
            await orders.owner_action(OID, "retry")
            self.assertEqual(run.await_count, 2)
            sql = self.pool.fetchval.call_args.args[0]
            for part in ("cost_usd=NULL", "updated_at=$2", "giftapi_uuid IS NULL"):
                self.assertIn(part, sql)

    async def test_unpaid_frequency_balance_and_daily_limits(self):
        shop.get_setting.return_value = "1"
        self.conn.fetchval.side_effect = ["1", True]
        self.assertEqual(await shop.checkout(7, self.body), cards.LIMIT)
        sql = self.conn.fetchval.call_args.args[0]
        for part in ("f.status='pending'", ">=3", "1 minute", "user_id=$1"):
            self.assertIn(part, sql)
        self.assertIn("pg_advisory_xact_lock", str(self.conn.execute.call_args))
        self.api.balance.return_value["available_balance"] = "1.00"
        with patch.object(shop, "save_settings", AsyncMock()) as save:
            self.assertEqual(await shop.checkout(7, self.body), cards.OFF)
            save.assert_awaited_once_with({"cardOn": False})
        shop._claimed_payment_link.assert_not_awaited()
        self.pool.fetchrow.return_value = self.row
        self.conn.fetchval.side_effect = [True]
        with patch.object(orders, "paid_card", AsyncMock()), patch.object(orders, "fail", AsyncMock()) as fail:
            await orders.giftapi_fulfill_after_payment(OID)
            self.assertTrue(fail.call_args.kwargs["review"])
            sql, uid, total, per_user = self.conn.fetchval.call_args.args
            self.assertEqual((uid, total, per_user), (7, 50, 3))
            self.assertIn("CURRENT_DATE", sql)
            self.assertIn("FILTER(WHERE user_id=$1)", sql)
            self.cfg["rate"] = "120"
            await orders.giftapi_fulfill_after_payment(OID)
            self.assertTrue(fail.call_args.kwargs["review"])
            self.assertIn("Себестоимость", fail.call_args.args[1])
        self.api.create_order.assert_not_called()

    async def test_injection_and_url_allowlist(self):
        key = "x' OR TRUE--"
        self.assertEqual(await cards.order(self.pool, 7, key), cards.MISSING)
        self.assertNotIn(key, self.pool.fetchrow.call_args.args[0])
        self.assertEqual(key, self.pool.fetchrow.call_args.args[2])
        for url in ("http://pay.fk.money", "https://pay.fk.money.evil", "https://evil@pay.fk.money", "javascript:x"):
            with self.assertRaises(ValueError):
                cards.payment_url(url)
        with patch.dict(config.SHOP_CATALOG, custom=dict(name="<x>&", url="https://evil")):
            text, kb = chat.instruction(self.cfg, "custom")
            self.assertIn("&lt;x&gt;&amp;", text)
            self.assertNotIn("https://evil", str(kb))
        self.assertIn("&lt;", chat.fallback("<script>")[0])

    async def test_luhn_help_middleware_before_forwarding(self):
        msg, forward = AsyncMock(), AsyncMock()
        msg.text = "Моя карта 4111-1111 1111 1111"
        msg.delete.side_effect = RuntimeError()
        event = Mock(message=msg)
        await chat.protect_help(forward, event, {"raw_state": chat.CardInput.help.state})
        forward.assert_not_called()
        msg.delete.assert_awaited_once()
        self.assertNotIn("4111", str(msg.answer.call_args))
        self.assertIn("Не присылай", msg.answer.call_args.args[0])
        self.pool.execute.assert_not_called()
        await chat.protect_help(forward, event, {"raw_state": "another"})
        forward.assert_awaited_once()
        self.assertFalse(chat.has_pan("4111 1111 1111 1112"))
        for size in (13, 16, 19):
            self.assertTrue(chat.has_pan("0"*size))

    async def test_admin_validation_audit_and_redacted_order(self):
        for k in cards.FEES:
            for bad in ("-1", "101", "NaN", "1.555"):
                with self.assertRaises(ValueError):
                    shop.validate(k, bad)
        for k in ("cardDaily", "cardTotal"):
            for bad in (0, -1, 1.5, 100001):
                with self.assertRaises(ValueError):
                    shop.validate(k, bad)
        with patch.object(shop, "sync_menu", AsyncMock()):
            await shop.save_settings(dict(cardOn=False, cardMonthly="3.00", cardDaily=4, key=SECRET))
        sql, admin, changes = self.conn.execute.call_args.args
        self.assertIn("card_settings_log", sql)
        self.assertEqual(admin, 99)
        self.assertEqual(json.loads(changes), dict(cardOn="0", cardMonthly="3.00", cardDaily="4"))
        self.pool.fetchval.return_value = "t1"
        await orders.admin_card(dict(self.row, status="needs_review"))
        notice = str(orders.notify.call_args)
        for part in (OID, "needs_review", "t1"):
            self.assertIn(part, notice)
        self.assertNotIn(SECRET, notice)

    async def test_ux_entry_and_old_message(self):
        with patch.object(chat, "WEBAPP_BASE_URL", "https://bot.example"), \
                patch.object(config, "WEBAPP_BASE_URL", "https://bot.example"):
            view = await chat.home(99)
        self.assertNotIn("Suno", str(view))
        self.assertIn("open=payment_card", str(view))
        self.assertEqual(keyboards.payment_card_button().text, "Выпуск карты")
        cb = AsyncMock(data="pc:prices")
        cb.from_user.id = cb.message.chat.id = 99
        cb.message.date = datetime(2020, 1, 1)
        await chat.card_callback(cb, AsyncMock())
        cb.answer.assert_awaited_once()
        cb.bot.edit_message_caption.assert_not_called()
        cb.bot.send_photo.assert_awaited_once()

    async def test_app_does_not_consume_code_limit_and_chat_protects_delivery(self):
        shop.get_setting.return_value = "1"
        bot = AsyncMock()
        bot.send_message.return_value.message_id = 23
        order = dict(self.row, payment_review_at=None, card_id=2, checkout_url=None)
        self.pool.fetchrow.side_effect = [order, self.card, order, self.card, self.card]
        self.pool.fetch.return_value = []
        app = dict(self.row, fields_json=json.dumps(dict(channel="app", card=dict(chat=7, msg=13))))
        self.assertTrue(await chat.order_card(bot, app, "", ""))
        bot.send_message.assert_not_called()
        self.assertTrue(await chat.order_card(bot, self.row, "", ""))
        bot.send_message.assert_awaited_once()
        self.assertTrue(bot.send_message.call_args.kwargs["protect_content"])
        self.assertNotIn(SECRET, str(bot.edit_message_caption.mock_calls))

    async def test_issue_topup_steps_shared_across_chat_and_api(self):
        shop.get_setting.return_value = "1"
        for kind, steps in cards.STEPS.items():
            self.pool.fetchrow.return_value = dict(self.card, kind=kind, step=steps[1])
            self.assertIn("Шаг 1", (await chat.personal(7, "resume", "2"))[0])
            for index, step in enumerate(steps):
                response = await cards.api(7, "step", {"cardId": 2, "step": step})
                self.assertEqual(response, dict(ok=True, step=step))
                sql, uid, cid, stored, activated = self.pool.fetchrow.call_args.args
                self.assertIn("uid=$1 AND id=$2", sql)
                self.assertEqual((uid, cid, stored, activated), (7, 2, step, index > 1))
            self.assertEqual(await cards.advance(self.pool, 7, 2, "p2"), cards.INVALID)

    async def test_replay_invoice_same_checkout_id_and_kind(self):
        shop.get_setting.return_value = self.pool.fetchval.return_value = "1"
        self.pool.fetchrow.return_value = dict(self.row, status="pending", payment_method="sbp",
                                              checkout_url="https://pay.fk.money/order", amount_rub=1450)
        result = await shop.checkout(7, self.body)
        self.assertEqual(result["orderId"], OID)
        self.assertEqual(await shop.checkout(7, dict(self.body, quantity=20)), cards.INVALID)
        self.api.quote.assert_not_called()
        shop._claimed_payment_link.assert_not_called()
        self.assertIn("g.user_id=$1", self.pool.fetchrow.call_args.args[0])

    async def test_card_schema_and_assets_allowlist(self):
        source = Path(db.__file__).read_text(encoding="utf8")
        for table in ("card_subscriptions", "card_access", "card_settings_log"):
            self.assertIn("CREATE TABLE IF NOT EXISTS " + table, source)
        for column in ("card_terms_version", "card_consent_at", "activated_at", "code_messages", "card_rejected"):
            self.assertIn("ADD COLUMN IF NOT EXISTS " + column, source)
        with patch.object(common.os.path, "isfile", return_value=True):
            for name in ("37cca9fc3f76.webp", "payment_card_c.jpg", "cover_payment_card.png", "../config.py"):
                result = await common.webapp_asset_handler(Mock(match_info=dict(name=name)))
                self.assertEqual(result.status, 200 if name == "37cca9fc3f76.webp" else 404)
