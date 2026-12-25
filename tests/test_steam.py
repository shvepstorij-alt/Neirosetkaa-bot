import json
import os
import time
import unittest
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common
    import gift_orders
    import gift_shop
    import giftapi
    import handlers_giftapi as chat
    import handlers_shop
    import keyboards


CBR = {"Valute": {"USD": {"Nominal": 1, "Value": 100},
                  "KZT": {"Nominal": 100, "Value": 20},
                  "UAH": {"Nominal": 10, "Value": 25}}}


class GiftSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_settings_query_per_quote_and_limit_rejection(self):
        pool, api = AsyncMock(), AsyncMock()
        pool.fetch.return_value = [{"key": "giftapi:enabled:" + p, "value": "1"} for p in ("stars", "premium")]
        pool.fetchrow.return_value = None
        api.products.return_value = api.pricelist.return_value = []
        api.quote.return_value = dict(quote_id="q", currency="USD", total_amount=1)
        with patch.dict("sys.modules", common=common), patch.multiple(
                gift_shop, get_pool=AsyncMock(return_value=pool), get_setting=AsyncMock(), client=api,
                ns_topup=Mock(catalog=AsyncMock(), resolve=Mock(return_value=("sku", {}, Decimal(1))),
                              quote=AsyncMock(return_value=dict(quote_id="q", currency="USD", total_amount=1)))):
            cfg = await gift_shop.settings()
            pool.fetch.assert_awaited_once_with("SELECT key,value FROM settings WHERE key = ANY($1)",
                                                [key for key, _ in gift_shop.SETTINGS.values()])
            self.assertEqual((cfg["steamOn"], cfg["steamMin"], cfg["steamMax"]), ("0", "100", "15000"))
            for product, count in (("stars", 50), ("premium", 3)):
                pool.fetch.reset_mock()
                await gift_shop.offers(product, "alice", count, exact=True)
                pool.fetch.assert_awaited_once()
            pool.fetch.reset_mock()
            pool.fetch.return_value = [{"key": "giftapi:enabled:steam", "value": "1"},
                                       {"key": "steam_min_rub", "value": "500"}]
            result = await gift_shop.checkout(1, dict(product="steam", username="ab", quantity=300,
                                                      currency="RUB", method="sbp", checkout_id=str(uuid4())))
            self.assertEqual((result["error"], result["min"]), ("invalid_amount", 500))
            pool.fetch.assert_awaited_once()
            gift_shop.get_setting.assert_not_awaited()


class SteamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = {k: pair[1] for k, pair in gift_shop.SETTINGS.items()}
        self.cfg.update(steamAdj="10", rate="90")
        self.rules = {"min": 1, "max": 100, "step": 0.05}
        self.product = dict(name="Steam Wallet Top Up | CIS", denomination_type="custom",
                            fields=[dict(code="account", name="Account", required=True),
                                    dict(code="amount", validation=self.rules)], skus=[dict(id="s")])
        self.api = AsyncMock()
        self.api.products.return_value = [dict(self.product, name="Steam Wallet Top Up | EU"), self.product]
        self.api.pricelist.return_value = [dict(sku_id="s", stock=10, denomination_type="custom",
                                                currency="USD", markup_percent=999)]
        self.api.quote.return_value = dict(quote_id="q", currency="USD", amount=5, total_amount=5.8,
                                           denomination_currency="USD")
        self.enterContext(patch.multiple(gift_shop, client=self.api, _cbr_retry_at=0.0,
                                         settings=AsyncMock(return_value=self.cfg),
                                         get_setting=AsyncMock(side_effect=lambda k, default: default)))

    def test_only_affirmative_cis_sku(self):
        prices = {"s": self.api.pricelist.return_value[0]}
        for region in ("Non-CIS", "NON‑CIS", "Global (except CIS)", "Excluding CIS", "outside CIS",
                       "кроме СНГ", "без СНГ", "не для СНГ", "СНГ исключено", "CIS not supported",
                       "all but CIS", "CIS restrictions apply"):
            with self.subTest(region=region):
                excluded = dict(self.product, name="Steam Wallet Top Up | " + region)
                with self.assertRaises(giftapi.GiftError):
                    giftapi.steam_sku([excluded], prices)
                self.assertEqual(giftapi.steam_sku([excluded, self.product], prices)[0], "s")
        for name in ("Steam Wallet Top Up (CIS)", "Steam Wallet Top-Up | СНГ", "Steam Wallet Top Up CIS only"):
            self.assertEqual(giftapi.steam_sku([dict(self.product, name=name)], prices)[0], "s")
        category = dict(self.product, name="Steam Wallet Top Up", category={"name": "СНГ"})
        self.assertEqual(giftapi.steam_sku([category], prices)[0], "s")
        category["skus"] = [dict(id="s", name="Non-CIS")]
        with self.assertRaises(giftapi.GiftError):
            giftapi.steam_sku([category], prices)

    def test_only_foreign_sku_in_stock_is_refused(self):
        price = self.api.pricelist.return_value[0]
        prices = {"cis": dict(price, stock=0), "other": price}
        cis = dict(id="cis", name="Steam Wallet Top Up | CIS")
        for label in ("EU", "US", "Global", "TR", "AR", "Japan", "CIS | EU"):
            with self.subTest(region=label):
                other = dict(id="other", name="Steam Wallet Top Up | " + label)
                product = dict(self.product, skus=[cis, other])
                with self.assertRaises(giftapi.GiftError):
                    giftapi.steam_sku([product], prices)
                both = dict(prices, cis=price)
                self.assertEqual(giftapi.steam_sku([product], both)[0], "cis")
        other = dict(id="other", name="Custom amount", attributes={"region": "EU"})
        with self.assertRaises(giftapi.GiftError):
            giftapi.steam_sku([dict(self.product, skus=[cis, other])], prices)

    def test_cis_must_be_asserted_without_conflicting_regions(self):
        prices = {"s": self.api.pricelist.return_value[0]}
        neutral = dict(self.product, name="Steam Wallet Top Up")
        for product in (neutral,
                        dict(neutral, name="Steam Wallet Top Up | EU", category={"name": "CIS"}),
                        dict(self.product, category={"name": "US"}),
                        dict(self.product, name="Steam Wallet Top Up | CIS | Global"),
                        dict(self.product, attributes={"country": "TR"}),
                        dict(self.product, category={"region": "EU"}),
                        dict(self.product, skus=[dict(id="s", name="CIS", country="US")])):
            with self.subTest(product=product), self.assertRaises(giftapi.GiftError):
                giftapi.steam_sku([product], prices)
        for sku in (dict(id="s", name="CIS"), dict(id="s", attributes={"region": "СНГ"})):
            self.assertEqual(giftapi.steam_sku([dict(neutral, skus=[sku])], prices)[0], "s")

    def test_denomination_filters_candidates_before_uniqueness(self):
        price = self.api.pricelist.return_value[0]
        prices = {"s": price, "other": price}
        self.product["skus"].append(dict(id="other"))
        for other in (dict(price, currency="EUR"), dict(stock=1, currency="USD"),
                      dict(price, denomination_currency="AED")):
            with self.subTest(other=other), self.assertLogs(level="WARNING"):
                offer = giftapi.steam_sku([self.product], dict(prices, other=other))
                self.assertEqual((offer[0], offer[-1]), ("s", "USD"))
        with self.assertRaises(giftapi.GiftError):
            giftapi.steam_sku([self.product], prices)

    def test_amount_limits_intersect_all_sources(self):
        self.product["skus"][0]["custom_denomination"] = dict(min="4", max=80, step="0.25")
        price = dict(self.api.pricelist.return_value[0], custom_denomination=dict(min=2, max="60", step=0.1))
        amount = self.product["fields"][1]
        amount.update(min=3, max=70)
        self.assertEqual(giftapi.steam_sku([self.product], {"s": price})[3:6], (4, 60, Decimal("0.25")))
        self.rules.update(min=5, max=50, step="0.5")
        self.assertEqual(giftapi.steam_sku([self.product], {"s": price})[3:6], (5, 50, Decimal("0.5")))
        amount["min"] = 61
        with self.assertRaises(giftapi.GiftError):
            giftapi.steam_sku([self.product], {"s": price})

    def test_validation(self):
        for name in ("a2", "user_123", "A"*64):
            self.assertEqual(giftapi.steam_login(name), name)
        for name in (None, "a", "a"*65, "@name", "почта", "a b", "a@b.co", "a.b"):
            with self.assertRaises(ValueError):
                giftapi.steam_login(name)
        for n in (100, 15000, *giftapi.PRESETS["steam"]):
            self.assertEqual(giftapi.quantity("steam", str(n)), n)
        for n in (99, 15001, True, 100.5, "100.00"):
            with self.assertRaises(ValueError):
                giftapi.quantity("steam", n)
        for n in ("-20", "0", "20"):
            self.assertEqual(gift_shop.validate("steamAdj", n), n)
        for key, value in (("steamAdj", -21), ("steamAdj", 20.01), ("steamMin", 0), ("steamMax", "12.5")):
            with self.assertRaises(ValueError):
                gift_shop.validate(key, value)

    async def test_disabled_and_menu(self):
        self.assertFalse(await gift_shop.enabled("steam"))
        with self.assertRaisesRegex(ValueError, "выключена"):
            await gift_shop.offers("steam", "user", 550)
        self.api.products.assert_not_called()
        with patch.dict("sys.modules", keyboards=keyboards), patch.dict(keyboards._GIFT_BTNS), \
                patch.object(keyboards, "WEBAPP_BASE_URL", "https://example.org"), \
                patch.object(keyboards, "webapp_url", side_effect=lambda path, svc: "https://example.org/?svc="+svc), \
                patch.object(handlers_shop, "gift_shop", gift_shop):
            await gift_shop.sync_menu()
            self.assertFalse(keyboards._gift_row())
            self.assertNotIn("gft:start:steam", str((await handlers_shop._build_shop_menu())[1]))
            self.assertEqual(await handlers_shop.build_service_screen("steam"), (None, None))
            gift_shop.get_setting.side_effect = lambda k, default: "1" if k.endswith(":steam") else default
            await gift_shop.sync_menu()
            self.assertIn("svc=steam", keyboards._gift_row()[0][0].web_app.url)
            self.assertIn("gft:start:steam", str((await handlers_shop._build_shop_menu())[1]))

    async def test_cache_refresh_and_outage(self):
        cache = {}
        gift_shop.get_setting.side_effect = cache.get
        with patch.object(gift_shop, "set_setting", AsyncMock(side_effect=cache.__setitem__)), \
                patch.object(gift_shop, "_fetch_cbr", AsyncMock(return_value=CBR)) as fetch:
            rates, _ = await gift_shop.cbr_rates()
            self.assertEqual(rates["KZT"], Decimal("0.2"))
            fetch.side_effect = TimeoutError
            self.assertEqual(await gift_shop.steam_rates(), rates)
            fetch.assert_awaited_once()
            cache["steam_cbr_cache"] = json.dumps(dict(CBR, ts=int(time.time()) - 3601))
            self.assertEqual(await gift_shop.steam_rates(), rates)
            self.assertEqual(fetch.await_count, 2)
            cache.clear()
            with self.assertRaisesRegex(ValueError, "Steam временно недоступно"):
                await gift_shop.steam_rates()

    async def test_failed_refresh_cools_down_even_without_cache(self):
        cache = {"steam_cbr_cache": json.dumps(dict(CBR, ts=1))}
        gift_shop.get_setting.side_effect = cache.get
        with patch.object(gift_shop, "time") as clock, \
                patch.object(gift_shop, "set_setting", AsyncMock()), \
                patch.object(gift_shop, "_fetch_cbr", AsyncMock(side_effect=[TimeoutError, CBR])) as fetch:
            clock.time.return_value = 7200
            clock.monotonic.return_value = 100
            self.assertEqual(await gift_shop.cbr_rates(), (gift_shop._rates(CBR), 1))
            clock.monotonic.return_value = 159
            self.assertEqual(await gift_shop.cbr_rates(), (gift_shop._rates(CBR), 1))
            cache.clear()
            with self.assertRaisesRegex(ValueError, "временно недоступно"):
                await gift_shop.cbr_rates()
            fetch.assert_awaited_once()
            clock.monotonic.return_value = 160
            self.assertEqual(await gift_shop.cbr_rates(), (gift_shop._rates(CBR), 7200))
            self.assertEqual(fetch.await_count, 2)

    def enable(self):
        self.enterContext(patch.multiple(gift_shop, enabled=AsyncMock(return_value=True),
                                         steam_rates=AsyncMock(return_value=gift_shop._rates(CBR))))

    async def prices(self, **params):
        request = AsyncMock(path="/api/tg/prices")
        request.json.return_value = dict(product="steam", **params)
        with patch.dict("sys.modules", common=common), patch.multiple(
                common, _verify_tg_init_data=Mock(return_value=1),
                _web_access_denied=AsyncMock(return_value=(False, ""))):
            return json.loads((await gift_shop.tg_api(request)).text)

    def test_currency_hint_in_mini_app(self):
        page = open("shop_webapp.html", encoding="utf-8").read()
        self.assertIn("Валюта цены (₽, ₸, ₴ или $) и есть валюта твоего кошелька", page)
        self.assertIn("Валюта цены (₽, ₸, ₴ или $) и есть валюта твоего кошелька", gift_shop.STEAM_CURRENCY_HINT)

    def test_line_formats_by_account_currency(self):
        line = gift_shop.steam_line
        self.assertEqual(line(300, 340, 3.6, "1 $ ≈ 464 ₸", currency="KZT", estimate="≈ 1 667 ₸"),
                         "Пополнение ≈ 1 667 ₸ на Steam — к оплате 340 ₽ (≈ 3,60 $ · 1 $ ≈ 464 ₸)")
        self.assertEqual(line(300, 340, 3.6, "", currency="USD", estimate="≈ 3,60 $"),
                         "Пополнение ≈ 3,60 $ на Steam — к оплате 340 ₽")
        # Старые заказы со словом «ЦБ» клиенту источник курса не показывают.
        self.assertEqual(line(1000, 1100, 12.0, "курс ЦБ 83,45 ₽/$", currency="RUB", estimate="≈ 1 001 ₽"),
                         "Пополнение ≈ 1 000 ₽ на Steam — к оплате 1 100 ₽ (≈ 12,00 $)")
        self.assertEqual(line(300, 340, 3.6, "x", currency="KZT", estimate="≈ 1 667 ₸", short=True),
                         "Пополнение ≈ 1 667 ₸ — к оплате 340 ₽")
        rates = {"USD": Decimal("100"), "KZT": Decimal("0.2"), "UAH": Decimal("2.5")}
        self.assertEqual([gift_shop._steam_rate_note(rates, c) for c in ("RUB", "KZT", "UAH", "USD")],
                         ["1 $ ≈ 100 ₽", "1 $ ≈ 500 ₸", "1 $ ≈ 40,00 ₴", ""])

    async def test_presets_zero_supplier_markup_without_login(self):
        self.enable()
        self.cfg.update(steamAdj="0")
        self.api.pricelist.return_value[0].update(markup_percent=0, markup_fixed=0)
        result = await self.prices()
        self.assertTrue(result["ok"])
        self.assertEqual(result["rate_note"], "1 $ ≈ 100 ₽")
        self.assertEqual(result["presets"], [
            dict(rub=300, usd=3, pay=310), dict(rub=500, usd=5, pay=510),
            dict(rub=1000, usd=10, pay=1050), dict(rub=2000, usd=20, pay=2050)])
        self.cfg.update(steamMin="400", steamMax="900", steam="0")
        self.assertEqual((await self.prices(currency="KZT"))["presets"],
                         [dict(rub=500, usd=5, pay=450, estimate="≈ 2 500 ₸")])
        self.api.quote.assert_not_awaited()

    async def test_custom_preview_and_exact_price(self):
        self.enable()
        self.api.pricelist.return_value[0].update(markup_percent="10", markup_fixed="0.5")
        preview = await self.prices(quantity=550, currency="UAH")
        self.assertEqual((preview["pay"], preview["usd"], preview["estimate"]), (610, 5, "≈ 220 ₴"))
        self.assertEqual(preview["prices"], {"550": 610})
        self.api.quote.assert_not_awaited()
        exact = await self.prices(quantity=550, username="Player_7", currency="UAH")
        self.assertEqual((exact["prices"], exact["amount"]), ({"550": 590}, 5))
        self.api.quote.assert_awaited_once()

    async def test_preview_unavailable_keeps_unpriced_presets(self):
        self.enable()
        for source in (self.api.products, gift_shop.steam_rates):
            with self.subTest(source=source), self.assertLogs(level="WARNING"):
                source.side_effect = ValueError("unavailable")
                result = await self.prices()
                self.assertTrue(result["ok"])
                self.assertEqual(result["presets"], [dict(rub=n) for n in giftapi.PRESETS["steam"]])
                self.assertEqual(await self.prices(quantity=550), dict(ok=True, rub=550))
                source.side_effect = None
        self.api.quote.assert_not_awaited()

    async def test_steam_line_and_chat_before_login(self):
        self.enable()
        self.cfg.update(steamAdj="0", steam="4")
        gift_shop.steam_rates.return_value["USD"] = Decimal("83.45")
        self.api.pricelist.return_value[0].update(markup_percent=0, markup_fixed=0)
        line = "Пополнение ≈ 300 ₽ на Steam — к оплате 340 ₽ (≈ 3,60 $ · 1 $ ≈ 83,45 ₽)"
        button = "300 ₽ → 340 ₽"
        with patch.dict("sys.modules", handlers_giftapi=chat):
            text, markup = await handlers_shop.build_service_screen("steam")
        self.assertIn(line, text)
        self.assertEqual(markup.inline_keyboard[0][0].text, button)
        state, message = AsyncMock(), AsyncMock()
        state.key = "preview"
        message.chat.id, message.message_id, message.photo = 1, 42, [Mock()]
        state.set_data.side_effect = lambda value: setattr(state.get_data, "return_value", value)
        state.set_state.side_effect = lambda value: setattr(state.get_state, "return_value", value.state if value else None)
        cb = AsyncMock(message=message, data="gft:preview:steam:custom")
        cb.from_user.id = message.from_user.id = 1
        with patch.multiple(chat, is_blocked=AsyncMock(return_value=False), get_coins=AsyncMock(return_value=0)):
            await chat.gift_callback(cb, state)
            message.text = "300"
            await chat.gift_input(message, state)
            caption = message.bot.edit_message_caption.await_args.kwargs["caption"]
            self.assertIn("<b>≈ 300 ₽</b>", caption)
            self.assertIn("К оплате: <b>340 ₽</b>", caption)
            message.text = "Player_7"
            await chat.gift_input(message, state)
            self.api.quote.assert_not_awaited()
            self.api.quote.return_value.update(amount=3.6, total_amount=4)
            cb.data = f"gft:currency:steam:{(await state.get_data())['token']}:RUB"
            await chat.gift_callback(cb, state)
            caption = message.bot.edit_message_caption.await_args.kwargs["caption"]
            self.assertIn("Цена обновилась.", caption)
            self.assertIn("К оплате: <b>380 ₽</b>", caption)
            self.assertIn("≈ 3,60 $ · 1 $ ≈ 83,45 ₽", caption)
            message.answer.assert_not_awaited()
            self.api.quote.assert_awaited_once()

    async def test_currency_adjustment_step_and_quote_only(self):
        self.enable()
        notes = {"RUB": "1 $ ≈ 110 ₽", "KZT": "1 $ ≈ 550 ₸", "UAH": "1 $ ≈ 44,00 ₴", "USD": ""}
        for code, expected in (("RUB", 550), ("KZT", 2750), ("UAH", 220), ("USD", 5)):
            price, sku, data, usd = (await gift_shop.offers("steam", "ab", 550, currency=code))[550]
            self.assertEqual((price, sku, usd), (590, "s", Decimal("5.8")))
            self.assertEqual(data, dict(account="ab", amount=5, currency=code, approx=expected,
                                        denomination_currency="USD", rate_note=notes[code]))
            self.api.quote.assert_awaited_with("s", {"account": "ab", "amount": 5})
        self.cfg.update(steam="0", steamAdj="-10")
        self.api.quote.return_value.update(amount=5.55)
        self.product["fields"][0]["code"] = "login_id"
        offer = (await gift_shop.offers("steam", "ab", 500, currency="USD"))[500]
        self.assertEqual((offer[0], offer[2]["approx"]), (530, 5.55))
        self.api.quote.assert_awaited_with("s", {"login_id": "ab", "amount": 5.55})
        self.api.quote.return_value.update(amount=5.56)
        with self.assertRaises(giftapi.GiftError):
            await gift_shop.offers("steam", "ab", 500)

    async def test_explicit_usd_denomination_required(self):
        self.enable()
        quote = self.api.quote.return_value
        price = self.api.pricelist.return_value[0]
        sku = self.product["skus"][0]
        price.pop("denomination_type")
        quote.pop("denomination_currency")
        for currency in (None, "EUR"):
            quote["denomination_currency"] = currency
            with self.assertLogs(level="WARNING"), self.assertRaisesRegex(ValueError, "Steam.*USD"):
                gift_shop.quote_cost(quote, {"amount": 5}, steam=True)
        quote.pop("denomination_currency")
        with self.assertLogs(level="WARNING"), self.assertRaisesRegex(ValueError, "Steam.*USD"):
            gift_shop.quote_cost(quote, {"amount": 5}, steam=True)
        for source, key, value in ((sku, "attributes", {"denomination_currency": "USD"}),
                                   (self.product, "custom_denomination", {"currency": "USD"}),
                                   (price, "denomination_type", "custom")):
            source[key] = value
            offer = (await gift_shop.offers("steam", "ab", 550))[550]
            self.assertEqual(offer[2]["denomination_currency"], "USD")
            del source[key]
        quote["denomination_currency"] = "USD"
        price.pop("currency")
        self.api.quote.reset_mock()
        for currency in (None, "AED"):
            sku["attributes"] = {"denomination_currency": currency}
            with self.assertLogs(level="WARNING"), self.assertRaises(giftapi.GiftError):
                await gift_shop.offers("steam", "ab", 550)
        self.api.quote.assert_not_awaited()
        sku["attributes"] = {"denomination_currency": "USD"}
        quote["denomination_currency"] = "EUR"
        with self.assertLogs(level="WARNING"), self.assertRaisesRegex(ValueError, "Steam.*USD"):
            await gift_shop.offers("steam", "ab", 550)

    async def test_rub_confirmation_and_receipt_use_rounded_usd(self):
        self.enable()
        self.rules["step"] = 1
        data = dict(product="steam", username="ab", currency="RUB", token="selection",
                    card=dict(chat=1, msg=42, photo=True))
        state, message = AsyncMock(), AsyncMock()
        message.chat.id = 1
        state.key = "rub"
        state.get_data.return_value = data
        with patch.object(chat, "get_coins", AsyncMock(return_value=0)):
            await chat.confirm(message, 1, state, data, 501)
        caption = message.bot.edit_message_caption.await_args.kwargs["caption"]
        self.assertIn("<b>≈ 501 ₽</b>", caption)
        self.assertIn("К оплате: <b>590 ₽</b>", caption)
        self.assertIn("≈ 5,00 $ · 1 $ ≈ 110 ₽", caption)
        details = (await gift_shop.offers("steam", "ab", 501))[501][2]
        self.assertEqual((details["amount"], details["approx"]), (5, 550))
        self.assertIn("≈ 550 ₽", gift_orders.label("gft:steam:501", json.dumps(details)))

    async def test_rub_and_catalog_limits(self):
        self.enable()
        self.cfg.update(steamMin="250", steamMax="2000")
        self.rules.update(min=3, max=10)
        for n in (100, 2001, 300, 1200):
            with self.assertRaisesRegex(ValueError, "от"):
                await gift_shop.offers("steam", "ab", n)
        with self.assertRaisesRegex(ValueError, "валюту"):
            await gift_shop.offers("steam", "ab", 500, currency="EUR")
        self.api.quote.assert_not_called()

    async def test_invalid_checkout_refreshes_limits_before_any_debit(self):
        self.enable()
        pool = AsyncMock()
        pool.fetchrow.return_value = None
        self.cfg.update(steamMin="400", steamMax="900")
        body = dict(product="steam", username="ab", currency="RUB", amount=5, expPrice=590,
                    expEstimate="≈ 550 ₽", method="coins", expCoins=590, checkout_id=str(uuid4()))
        with patch.dict("sys.modules", common=common), patch.object(gift_shop, "get_pool", AsyncMock(return_value=pool)):
            self.rules["max"] = 6
            for n, amount, quoted in ((300, 5, 5), (901, 5, 5), (800, 5, 5), (550, 4, 5), (550, 5, 4)):
                with self.subTest(quantity=n, amount=amount, quoted=quoted):
                    self.api.quote.return_value.update(amount=quoted)
                    result = await gift_shop.checkout(1, dict(body, quantity=n, amount=amount))
                    self.assertFalse(result["ok"])
                    self.assertEqual(result["error"], "invalid_amount")
                    self.assertEqual((result["min"], result["max"], result["presets"]), (400, 900, [500]))
            pool.acquire.assert_not_called()
            pool.fetchrow.return_value = dict(fk_order_id="gft_old", amount_rub=590, price_rub=590,
                                              status="pending", checkout_url="url")
            self.assertEqual((await gift_shop.checkout(1, dict(body, quantity=300)))["orderId"], "gft_old")

    async def test_chat_invalid_amount_allows_fresh_confirmation(self):
        self.enable()
        state, message = AsyncMock(), AsyncMock()
        state.key = "reenter"
        message.chat.id, message.message_id = 1, 42
        state.get_data.return_value = dict(product="steam", username="ab", currency="KZT", token="selection",
                                           card=dict(chat=1, msg=42, photo=True))
        state.set_data.side_effect = lambda value: setattr(state.get_data, "return_value", value)
        message.from_user.id = 1
        result = dict(ok=False, error="invalid_amount", min=500, max=900, msg="Курс обновился.")
        with patch.multiple(chat, is_blocked=AsyncMock(return_value=False), get_coins=AsyncMock(return_value=0)), \
                patch.object(gift_shop, "checkout", AsyncMock(return_value=result)) as checkout:
            await chat.confirm(message, 1, state, await state.get_data(), 550)
            token = (await state.get_data())["token"]
            cb = AsyncMock(message=message, data=f"gft:pay:steam:{token}:sbp")
            cb.from_user.id = 1
            await chat.gift_callback(cb, state)
            state.set_state.assert_awaited_with(chat.GiftInput.number)
            self.assertIn("от 500 до 900", message.bot.edit_message_caption.await_args.kwargs["caption"])
            state.get_state.return_value = chat.GiftInput.number.state
            message.text = "660"
            self.api.quote.return_value.update(amount=6)
            await chat.gift_input(message, state)
            new = (await state.get_data())["confirmation"]
            self.assertEqual((new["username"], new["currency"], new["quantity"]), ("ab", "KZT", 660))
            self.assertNotEqual(new["checkout_id"], token)
            await chat.gift_callback(cb, state)
            checkout.assert_awaited_once()

    async def test_changed_estimate_requires_confirmation_before_debit(self):
        self.enable()
        pool = AsyncMock()
        pool.fetchrow.return_value = None
        body = dict(product="steam", username="ab", quantity=550, currency="KZT", amount=5,
                    expPrice=590, method="coins", expCoins=590, checkout_id=str(uuid4()))
        with patch.dict("sys.modules", common=common), patch.object(gift_shop, "get_pool", AsyncMock(return_value=pool)):
            for old in (None, "≈ 2 700 ₸"):
                result = await gift_shop.checkout(1, dict(body, expEstimate=old))
                self.assertEqual((result["ok"], result["error"], result["price"], result["estimate"], result["amount"]),
                                 (False, "stale", 590, "≈ 2 750 ₸", 5))
            pool.acquire.assert_not_called()

    async def test_checkout_replay_and_fulfillment_keep_usd(self):
        self.enable()
        pool, conn = AsyncMock(), AsyncMock()
        pool.fetchrow.return_value = None
        pool.acquire = Mock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=conn)))
        conn.transaction = Mock(return_value=AsyncMock())
        self.enterContext(patch.dict("sys.modules", common=common))
        self.enterContext(patch.multiple(gift_shop, get_pool=AsyncMock(return_value=pool),
                                         _payment_link=AsyncMock(return_value="url")))
        body = dict(product="steam", username="ab", quantity=550, currency="KZT", amount=5, expPrice=590,
                    method="sbp", checkout_id=str(uuid4()), expEstimate="≈ 2 750 ₸")
        self.assertEqual((await gift_shop.checkout(1, dict(body, amount=4)))["error"], "invalid_amount")
        conn.fetchval.assert_not_called()
        result = await gift_shop.checkout(1, body)
        oid = result["orderId"]
        args = conn.fetchval.call_args.args
        self.assertEqual(args[3:5], ("steam", "s"))
        self.assertEqual(args[6:9], (550, Decimal("5.8"), 590))
        self.assertEqual(json.loads(args[5]), dict(account="ab", amount=5, currency="KZT", approx=2750,
                                                  denomination_currency="USD", rate_note="1 $ ≈ 550 ₸"))
        self.assertIn(body["expEstimate"], gift_orders.label("gft:steam:550", args[5]))
        pool.fetchrow.return_value = dict(fk_order_id=oid, amount_rub=590, price_rub=590,
                                         status="pending", checkout_url="url")
        gift_shop.steam_rates.side_effect = AssertionError("must not recompute")
        self.assertEqual((await gift_shop.checkout(1, body))["orderId"], oid)
        conn.fetchval.assert_awaited_once()
        pool.fetchrow.return_value = dict(product="steam", sku_id="s", updated_at=1, price_usd=args[7], paid=590,
                                         price_rub=590, giftapi_uuid=None, fields_json=args[5])
        self.api.create_order.return_value = {"status": "completed"}
        with patch.multiple(gift_orders, get_pool=AsyncMock(return_value=pool), client=self.api,
                            paid_card=AsyncMock(), apply_result=AsyncMock()):
            await gift_orders.giftapi_fulfill_after_payment(oid)
        self.api.create_order.assert_awaited_once_with(oid, "s", {"account": "ab", "amount": 5}, "q")

    async def test_chat_confirmation_and_mixed_payment(self):
        self.enable()
        state, message = AsyncMock(), AsyncMock()
        state.key = "steam-user"
        message.chat.id, message.message_id = 1, 42
        data = {}

        def replace(new):
            data.clear()
            data.update(new)

        state.get_data.side_effect = data.copy
        state.set_data.side_effect = replace
        checkout = AsyncMock(side_effect=[
            dict(ok=False, error="stale", msg="Расчёт обновился.", price=590, amount=5, estimate="≈ 2 800 ₸"),
            dict(ok=True, paidByCoins=False, url="https://example.org", rest=540, orderId="gft_s")])
        with patch.multiple(chat, is_blocked=AsyncMock(return_value=False), get_pool=AsyncMock(),
                            get_coins=AsyncMock(return_value=50)), patch.object(gift_shop, "checkout", checkout):
            await chat.choose(message, state, "steam", "Player_7", card=dict(chat=1, msg=42, photo=True))
            for action, arg in (("currency", "KZT"), ("pick", 550), ("pay", "mixed")):
                cb = AsyncMock(message=message, data=f"gft:{action}:steam:{data['token']}:{arg}")
                cb.from_user.id = 1
                await chat.gift_callback(cb, state)
            body = checkout.call_args.args[1]
            self.assertEqual(body["expEstimate"], "≈ 2 750 ₸")
            self.assertEqual((body["amount"], body["currency"], body["expPrice"], body["expCoins"]),
                             (5, "KZT", 590, 50))
            checkout.assert_awaited_once()
            self.assertIn("≈ 2 800 ₸", message.bot.edit_message_caption.await_args.kwargs["caption"])
            self.assertNotEqual(data["token"], body["checkout_id"])
            cb.data = f"gft:pay:steam:{data['token']}:mixed"
            await chat.gift_callback(cb, state)
            self.assertEqual(checkout.call_args.args[1]["expEstimate"], "≈ 2 800 ₸")
            caption = message.bot.edit_message_caption.await_args.kwargs["caption"]
            self.assertIn("≈ 2 800 ₸", caption)
            self.assertIn("К оплате: <b>540 ₽</b>", caption)
            message.answer.assert_not_awaited()
            await chat.gift_callback(cb, state)
            self.assertEqual(checkout.await_count, 2)

    async def test_cabinet_list_and_detail_hide_steam_login(self):
        details = dict(account="Player_7", amount=5, currency="KZT", approx=4750,
                       fields={"login_id": "Player_7", "amount": 5})
        row = dict(order_id="gft_1", num=1, pack="gft:steam:500", recipient=json.dumps(details),
                   amount_rub=590, coins=0, pm="sbp", paid_at=None, promo_code=None)
        request, conn = AsyncMock(), AsyncMock()
        request.json.return_value = {"id": row["order_id"]}
        conn.fetchval.return_value = 0
        conn.fetch.return_value = [row]
        conn.fetchrow.return_value = row
        pool = Mock()
        pool.acquire.return_value = AsyncMock(__aenter__=AsyncMock(return_value=conn))
        with patch.multiple(common, get_pool=AsyncMock(return_value=pool), _verify_tg_init_data=Mock(return_value=1),
                            _cab_order_states=AsyncMock(return_value=({}, None)), _get_bot_uname=AsyncMock(return_value=""),
                            get_credits=AsyncMock(return_value=0), get_coins=AsyncMock(return_value=0)):
            listing = await common.api_cabinet_handler(request)
            detail = await common.api_cabinet_order_handler(request)
        for response in (listing, detail):
            self.assertEqual(response.status, 200)
            self.assertNotIn("Player_7", response.text)
        for order in (json.loads(listing.text)["orders"][0], json.loads(detail.text)):
            self.assertEqual(order["label"], "🎮 Steam · пополнение на 500 ₽ (≈ 4 750 ₸)")

    async def test_admin_card_shows_exact_steam_denomination(self):
        details = dict(account="Player_7", amount=5.55, currency="KZT", approx=3052.5)
        row = dict(product="steam", quantity=610, price_rub=650, fields_json=json.dumps(details),
                   fk_order_id="gft_1", user_id=1, status="failed", error_msg=None)
        with patch.object(gift_orders, "notify", AsyncMock(return_value=False)) as notice:
            await gift_orders.admin_card(row)
        text = notice.await_args.args[1]
        for value in ("5.55 USD", "Player_7", "KZT"):
            self.assertIn(value, text)

    async def test_cards_and_history(self):
        data = json.dumps(dict(account="Player_7", amount=5, currency="KZT", approx=4750))
        row = dict(product="steam", quantity=500, price_rub=590, fields_json=data, fk_order_id="gft_1",
                   user_id=1, status="failed", error_msg=None)
        title = "🎮 Steam · пополнение на 500 ₽ (≈ 4 750 ₸) · логин Player_7"
        self.assertEqual(gift_orders.title(row), title)
        self.assertEqual(common._pack_label("gft:steam:500", data), title)
        self.assertEqual(common._fin_pack("gft:steam:500", 0, data)[4], title)
        notice = AsyncMock(return_value=True)
        with patch.dict("sys.modules", common=common), patch.object(common, "_order_ref_line", AsyncMock(return_value="#1")), \
                patch.multiple(gift_orders, notify=notice, get_pool=AsyncMock()):
            await gift_orders.paid_card(row)
            await gift_orders.complete(row)
            await gift_orders.admin_card(row)
        for call in notice.await_args_list[:2]:
            self.assertIn("Пополнение ≈ 4 750 ₸ на Steam — к оплате 590 ₽ (≈ 5,00 $)", call.args[1])
            self.assertIn("Логин Steam · Player_7", call.args[1])
            self.assertNotIn("💳 Сумма", call.args[1])
        self.assertIn(title, notice.call_args.args[1])
        for call in notice.await_args_list:
            self.assertIn("590 ₽", call.args[1])
            self.assertIn("reply_markup", call.kwargs)
        self.assertIn("Пополняем", notice.await_args_list[0].args[1])
        self.assertIn("Доставлено", notice.await_args_list[1].args[1])
        self.assertIn("adm_gft:retry", str(notice.call_args.kwargs))


class RealCatalogTests(unittest.TestCase):
    """Позиция из реального каталога GiftAPI (20.12.2026): step=null в validation."""
    def test_real_cis_top_up_is_selected(self):
        product = {
            "id": "01a12738-ed8b-70f5-b950-510b68670786", "name": "Steam Wallet Top Up | CIS",
            "type": "recharge", "denomination_type": "custom", "category": {"id": 24, "name": "Steam"},
            "attributes": {"brand": "Steam", "continent": "CIS", "geo_scope": "continent"},
            "fields": [
                {"code": "amount", "name": "Amount", "type": "decimal", "required": True,
                 "validation": {"max": 1000, "min": 0.1, "step": None}},
                {"code": "account_number", "name": "Account", "type": "string", "required": True,
                 "validation": {"max": 100, "min": 1, "regex": ".*"}}],
            "skus": [{"id": "sku-cis", "name": "Steam Wallet Top Up | CIS", "attributes": {"direct_order": False}}]}
        prices = {"sku-cis": {"sku_id": "sku-cis", "currency": "USD", "stock": 9999, "max_per_order": 99,
                              "denomination_type": "custom"}}
        sku, account, has_qty, low, high, step, currency = giftapi.steam_sku([product], prices)
        self.assertEqual((sku, account, has_qty, currency), ("sku-cis", "account_number", False, "USD"))
        self.assertEqual((low, high, step), (Decimal("0.1"), Decimal("1000"), Decimal("0.01")))
