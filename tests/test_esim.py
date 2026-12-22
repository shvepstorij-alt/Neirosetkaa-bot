import asyncio
import json
import os
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common
    import config
    import gift_esim as esim
    import gift_shop as shop
    import giftapi
    import gift_orders as orders


def fixture():
    return json.loads(Path(__file__).with_name("fixtures").joinpath("esim_catalog.json").read_text("utf8"))


SIM = dict(iccid="1234567890123456789", qr_code_text="LPA:1$example.invalid$test",
           smdp_address="example.invalid", matching_id="test", can_renew=True)
ROW = dict(id=3, uid=7, dest="TR", order_id="gft_1", sku_name="1GB", status="active",
           rem_gb=1, total_gb=10, expires_at=None, details="{}", notified_flags="{}",
           smdp=SIM["smdp_address"], universal_link=None, android_universal_link=None,
           last_checked_at=datetime.now(timezone.utc), **SIM)


def add_voice(catalog):
    product = deepcopy(next(p for p in catalog["products"] if p["attributes"].get("country") == "TR"))
    product["id"] = "calls"
    product["attributes"]["esim_package_type"] = "DATA-VOICE-SMS"
    sku = next(s for s in product["skus"] if s["name"] == "1GB, 7 Day")
    product["skus"] = []
    for key, minutes, sms in [("voice", "15", "50"), ("negative", "-1", "50"), ("bad", "10", "x")]:
        attrs = dict(sku["attributes"], esim_voice_minutes=minutes, esim_sms_quantity=sms,
                     esim_extra_info="+33 without KYC", esim_can_renew=False)
        product["skus"].append(dict(sku, id=key, attributes=attrs))
        catalog["prices"].append(dict(sku_id=key, stock=1, currency="USD", price=.1 if key == "voice" else .01))
    catalog["products"].append(product)


class CatalogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.f = fixture()
        self.data = esim.parse_catalog(**self.f)

    def test_data_only_scopes_and_stock(self):
        self.assertEqual(set(self.data), {"TR", "TH", "EU", "GLOBAL"})
        self.assertEqual(self.data["GLOBAL"][0]["scope"], "global")
        self.assertEqual(self.data["EU"][0]["scope"], "continent")
        self.assertGreater(self.data["EU"][0]["country_count"], 20)
        self.assertTrue(self.data["TR"][0]["networks"])
        self.assertIn("5G", self.data["TR"][0]["connectivity"])
        for p in self.f["products"]:
            if p["attributes"].get("country") == "TR":
                p["type"] = "other"
            else:
                p["attributes"]["esim_package_type"] = "VOICE"
        self.assertEqual(esim.parse_catalog(**self.f), {})
        ids = {r["sku_id"] for r in self.f["prices"] if not r["stock"]}
        self.assertTrue(ids)
        self.assertFalse(any(t["sku"] in ids for plans in self.data.values() for t in plans))

    def test_cheapest_in_stock(self):
        tr = next(p for p in self.f["products"] if p["attributes"].get("country") == "TR")
        a, b = [s["id"] for s in tr["skus"] if s["name"] == "1GB, 7 Day"]
        prices = {p["sku_id"]: p for p in self.f["prices"]}
        prices[a].update(stock=1, price=5)
        prices[b].update(stock=1, price=2)

        def selected():
            return [t["sku"] for t in esim.parse_catalog(**self.f)["TR"] if t["gb"] == 1 and t["days"] == 7]
        self.assertEqual(selected(), [b])
        prices[b]["stock"] = 0
        self.assertEqual(selected(), [a])

    def test_voice_preserves_data_and_skips_unknown_allowances(self):
        add_voice(self.f)
        plans = esim.parse_catalog(**self.f)["TR"]
        self.assertEqual([p for p in plans if p["kind"] == "data"], self.data["TR"])
        voice, = [p for p in plans if p["kind"] == "voice"]
        self.assertEqual((voice["sku"], voice["minutes"], voice["sms"]), ("voice", 15, 50))
        self.assertTrue(any(p["gb"] == voice["gb"] and p["days"] == voice["days"] for p in self.data["TR"]))

    def test_malformed_skus_do_not_break_catalog(self):
        add_voice(self.f)
        del self.f["products"][-1]["skus"][0]["attributes"]["esim_validity_days"]
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(esim.parse_catalog(**self.f), self.data)
        self.assertIn("voice", logs.output[0])
        sku = self.data["TR"][0]["sku"]
        next(r for r in self.f["prices"] if r["sku_id"] == sku)["price"] = "broken"
        with self.assertLogs(level="WARNING"):
            data = esim.parse_catalog(**self.f)
        self.assertEqual(data["TR"], self.data["TR"][1:])

    def test_voice_country_names_and_search(self):
        add_voice(self.f)
        self.f["products"][-1]["attributes"]["country"] = "AO"
        data = esim.parse_catalog(**self.f)
        self.assertEqual(esim.directions(data, "Ангола")[0]["dest"], "AO")
        self.assertEqual(esim.summary(dict(ROW, dest="AO"))["dest_name"], "Ангола")
        codes = "AO AS BI CK DJ FK GQ LB LY MP NU PM SB SH ST SY SZ TL TM WF YE ZW".split()
        for code in codes:
            self.assertRegex(esim.NAMES[code], "[А-Я]")

    def test_search(self):
        for q in ("ТуРцИя", "turkiye", "Turkey"):
            self.assertEqual(esim.directions(self.data, q)[0]["dest"], "TR")
        other = {"AE": [dict(self.data["TR"][0], dest_name="ОАЭ", en="United Arab Emirates")]}
        for q in ("оаэ", "объединенные", "объединённые"):
            self.assertEqual(esim.directions(other, q)[0]["dest"], "AE")

    def test_days_and_best(self):
        plans = self.data["TR"]
        for term, days in (("1-7", [1, 7]), ("8-15", [8, 15]), ("16-30", [16, 30]), ("30+", [31, 365])):
            all_days = [dict(days=d) for d in [1, 7, 8, 15, 16, 30, 31, 365]]
            self.assertEqual([p["days"] for p in esim.filter_days(all_days, term)], days)
        chosen = esim.best(plans)
        self.assertEqual(len(chosen), 6)
        self.assertEqual(len({t["gb"] for t in chosen}), 6)
        self.assertTrue(chosen[-1]["throttled"] and chosen[-1]["unlimited"])
        self.assertEqual(chosen[:-1], sorted(chosen[:-1], key=lambda t: t["cost"]))

    def test_price_settings_label(self):
        self.assertEqual(esim.price("0.68", 100), 117)
        self.assertEqual(esim.price("10.01", 100), 1102)
        self.assertEqual(esim.price("0.681", 100, 0, 100), 169)
        self.assertEqual(shop.validate("esimPopular", "tr, eu,global"), "TR,EU,GLOBAL")
        for key, value in (("esimPopular", "TR,TR"), ("esimPopular", "QQ"), ("esimMinMargin", "-1")):
            with self.assertRaises(ValueError):
                shop.validate(key, value)
        data = json.dumps(dict(dest_name="Турция", gb=5, days=15, unlimited=False))
        self.assertEqual(common._pack_label("gft:esim:1", data), "🌍 eSIM · Турция · 5 ГБ / 15 дней")

    def test_units_in_gigabytes(self):
        for unit, quantity in (("B", 1024**3), ("KB", 1024**2), ("MB", 1024), ("GB", 1)):
            self.assertEqual(esim._gb(quantity, unit), 1)

    async def test_hourly_cache_and_failure(self):
        api = AsyncMock(side_effect=[(self.f["products"], self.f["prices"]), giftapi.GiftError()])
        with patch.multiple(esim, _cache={}, _updated=None, _retry_at=0), patch.object(esim.client, "esim_catalog", api):
            first = await esim.catalog()
            self.assertIs(await esim.catalog(), first)
            self.assertEqual(api.await_count, 1)
            esim._retry_at = 0
            self.assertIs(await esim.catalog(), first)
            self.assertEqual(api.await_count, 2)


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def test_local_qr_encoder(self):
        encoder = Mock()
        with patch.dict("sys.modules", segno=encoder):
            esim.qr_png(SIM["qr_code_text"])
        encoder.make_qr.assert_called_once_with(SIM["qr_code_text"])
        self.assertEqual(encoder.make_qr.return_value.save.call_args.kwargs["kind"], "png")

    async def test_topup_signed_with_iccid(self):
        api = giftapi.GiftAPI()
        api.token, api.secret = "example", "example"
        response = AsyncMock(status=201)
        response.json.return_value = {"success": True, "data": {"id": "o"}}
        request = Mock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=response)))
        session = AsyncMock(__aenter__=AsyncMock(return_value=Mock(request=request)))
        with patch.object(giftapi.aiohttp, "ClientSession", return_value=session):
            await api.esim_topup(SIM["iccid"], "sku", "order")
        headers = request.call_args.kwargs["headers"]
        self.assertEqual(headers["X-Signature"], giftapi.signature("example", headers["X-Timestamp"],
                                                                  SIM["iccid"], "order"))
        self.assertEqual(request.call_args.kwargs["json"], dict(sku_uuid="sku", external_id="order"))
        self.assertTrue(request.call_args.args[1].endswith("/esim/" + SIM["iccid"] + "/topup"))

    async def test_quotes_orders_and_topups_share_limit_including_retries(self):
        api = giftapi.GiftAPI()
        api.token = api.secret = "example"
        clock = Mock()
        now = 100
        clock.monotonic.side_effect = lambda: now
        clock.time.return_value = now
        async def advance(delay):
            nonlocal now
            now += delay
        starts = []
        def request(*args, **kwargs):
            starts.append(now)
            response = AsyncMock(status=429 if len(starts) == 1 else 200, headers={"Retry-After": "0"})
            response.json.return_value = {"success": True, "data": {}}
            return AsyncMock(__aenter__=AsyncMock(return_value=response))
        session = AsyncMock(__aenter__=AsyncMock(return_value=Mock(request=request)))
        with patch.object(giftapi.aiohttp, "ClientSession", return_value=session), \
                patch.object(giftapi, "time", clock), patch.object(asyncio, "sleep", advance):
            await api.quote("s", {})
            await api.create_order("o", "s", {}, "q")
            await api.esim_topup(SIM["iccid"], "s", "o2")
            await api.list_orders("o")
        self.assertEqual(starts, [100, 100.5, 101, 101.5, 101.5])

    async def test_status_single_request(self):
        api = giftapi.GiftAPI()
        api._request = AsyncMock(return_value={"data": {"sim": SIM}})
        await asyncio.gather(*(api.esim_status(SIM["iccid"]) for _ in range(3)))
        api._request.assert_awaited_once()
        path = api._request.call_args.args[0]
        api.cache[path] = (api.cache[path][0] - 61, {})
        await api.esim_status(SIM["iccid"])
        self.assertEqual(api._request.await_count, 2)
        await api.invalidate_esim_status(SIM["iccid"])
        await api.esim_status(SIM["iccid"])
        self.assertEqual(api._request.await_count, 3)

    def test_status_negative_and_packages(self):
        p = dict(initial_data_quantity=10, rem_data_quantity=512, rem_data_unit="MB", sim=SIM,
                 date_expiry="2026-12-22 12:00:00")
        status = dict(sim=SIM, in_use_packages=[p], overall_usage=dict(rem_data_quantity=-5))
        state = esim.parse_status(status)
        self.assertEqual(state["rem_gb"], .5)
        self.assertIsNotNone(state["expires_at"])
        self.assertNotIn("sim", state["details"]["in_use_packages"][0])
        status["in_use_packages"].append(dict(p, rem_data_quantity=-1))
        state = esim.parse_status(status)
        self.assertTrue(state["details"]["unlimited"])
        self.assertIsNone(state["rem_gb"])
        status.update(in_use_packages=[], completed_packages=[p])
        self.assertEqual(esim.parse_status(status)["status"], "ended")

    async def test_once_per_package(self):
        pool = AsyncMock()
        row = dict(ROW, details=json.dumps({"in_use_packages": [{"id": "a"}]}),
                   expires_at=datetime.now(timezone.utc) + timedelta(hours=23))
        seen = set()

        async def reserve(sql, sim_id, key):
            self.assertIn("notified_flags", sql)
            if key not in seen:
                seen.add(key)
                return sim_id

        pool.fetchval.side_effect = reserve
        with patch.dict("sys.modules", gift_orders=orders, config=config), patch.object(
                orders, "notify", AsyncMock(return_value=True)) as notify:
            for rem in (1, 1, 0, 0):
                await esim.send_events(pool, dict(row, rem_gb=rem))
            self.assertEqual(notify.await_count, 3)
            self.assertEqual(seen, {"a:low", "a:day", "a:empty"})


class OrdersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict("sys.modules", common=common, gift_orders=orders, config=config))
        self.pool, self.conn = AsyncMock(), AsyncMock()
        self.pool.fetchrow.return_value = None
        self.conn.fetchrow.return_value = None
        self.pool.acquire = Mock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=self.conn)))
        self.conn.transaction = Mock(return_value=AsyncMock())
        self.cfg = {k: pair[1] for k, pair in shop.SETTINGS.items()}
        self.cfg["esimOn"] = "1"
        self.api = AsyncMock()
        self.enterContext(patch.multiple(shop, settings=AsyncMock(return_value=self.cfg), client=self.api,
                                         get_pool=AsyncMock(return_value=self.pool), _payment_link=AsyncMock(return_value="url")))
        self.enterContext(patch.multiple(orders, get_pool=AsyncMock(return_value=self.pool), client=self.api,
                                         complete=AsyncMock(), paid_card=AsyncMock()))
        self.data = esim.parse_catalog(**fixture())
        self.enterContext(patch.multiple(esim, catalog=AsyncMock(return_value=self.data), client=self.api))
        self.sku = self.data["TR"][0]["sku"]
        self.api.fresh_product.return_value = dict(type="esim", attributes=dict(
            esim_package_type="DATA-ONLY", country="TR", geo_scope="country"), skus=[dict(id=self.sku, stock=1)])
        self.api.quote.return_value = dict(currency="USD", total_amount=.68, quote_id="q")
        self.body = dict(product="esim", dest="TR", sku=self.sku, checkout_id=str(uuid4()), expPrice=117, method="sbp")

    def mixed_catalog(self):
        catalog = fixture()
        add_voice(catalog)
        self.data.update(esim.parse_catalog(**catalog))
        self.pool.fetch.return_value = self.conn.fetch.return_value = [
            dict(key="giftapi:enabled:esim", value="1")]  # voice defaults to enabled

    async def test_voice_switch_and_data_price(self):
        self.mixed_catalog()
        self.assertEqual(self.cfg["esimVoiceOn"], "1")
        result = await shop.esim_api(7, "directions", dict(q="Turkey", voice=True))
        self.assertEqual(result["directions"][0]["price"], esim.retail(self.data["TR"][0], self.cfg))
        result = await shop.esim_api(7, "plans", dict(dest="TR", voice=True))
        self.assertEqual(result["kinds"], ["data", "voice"])
        self.assertTrue(all(p["kind"] == "data" for p in result["plans"]))
        result = await shop.esim_api(7, "plans", dict(dest="TR", kind="voice", voice=True))
        self.assertIn("+33", result["plans"][0]["notice"])
        self.cfg["esimVoiceOn"] = "0"
        self.assertEqual((await shop.esim_api(7, "plans", dict(dest="TR", kind="voice", voice=True)))["plans"], [])
        with self.assertRaisesRegex(ValueError, "недоступен"):
            await shop.checkout(7, dict(self.body, sku="voice", voice=True))
        self.api.fresh_product.assert_not_awaited()
        self.conn.fetchval.assert_not_awaited()
        self.cfg["esimVoiceOn"] = "1"
        self.api.fresh_product.return_value["attributes"]["esim_package_type"] = "DATA-VOICE-SMS"
        self.api.fresh_product.return_value["skus"][0]["id"] = "voice"
        await shop.checkout(7, dict(self.body, sku="voice", voice=True))
        fields = json.loads(self.conn.fetchval.call_args.args[5])
        self.assertEqual((fields["kind"], fields["minutes"], fields["sms"]), ("voice", 15, 50))

    async def test_voice_requires_explicit_client_support(self):
        self.mixed_catalog()
        self.data["AO"] = [dict(self.data["TR"][-1], dest="AO", dest_name="Ангола")]
        self.cfg["esimPopular"] = "AO,TR"
        for body in ({}, {"voice": "true"}, {"voice": False}, {"voice": True}):
            supported = body.get("voice") is True
            result = await shop.esim_api(7, "directions", body)
            for key in ("directions", "popular"):
                self.assertEqual(any(d["dest"] == "AO" for d in result[key]), supported)
            result = await shop.esim_api(7, "plans", dict(body, dest="TR", kind="voice"))
            self.assertEqual(bool(result["plans"]), supported)
            self.assertEqual("voice" in result["kinds"], supported)
            if not supported:
                for action in ("check", "pay"):
                    with self.assertRaisesRegex(ValueError, "Обнови каталог"):
                        await shop.esim_api(7, action, dict(self.body, sku="voice", **body))
        self.api.fresh_product.assert_not_awaited()
        self.conn.fetchval.assert_not_awaited()

    async def test_voice_disabled_during_quote_blocks_reservation(self):
        self.mixed_catalog()
        self.api.fresh_product.return_value["attributes"]["esim_package_type"] = "DATA-VOICE-SMS"
        self.api.fresh_product.return_value["skus"][0]["id"] = "voice"
        self.conn.fetch.return_value.append(dict(key="giftapi:enabled:esim_voice", value="0"))
        with self.assertRaisesRegex(ValueError, "недоступен"):
            await shop.checkout(7, dict(self.body, sku="voice", voice=True))
        self.api.quote.assert_awaited_once()
        self.conn.fetchval.assert_not_awaited()
        shop._payment_link.assert_not_awaited()

    async def test_voice_disabled_while_generating_link_rolls_back_reservation(self):
        self.mixed_catalog()
        self.api.fresh_product.return_value["attributes"]["esim_package_type"] = "DATA-VOICE-SMS"
        self.api.fresh_product.return_value["skus"][0]["id"] = "voice"
        self.pool.fetch.return_value = [dict(key="giftapi:enabled:esim", value="1"),
                                        dict(key="giftapi:enabled:esim_voice", value="0")]
        with patch.object(common, "_web_pay_rollback") as rollback, self.assertRaises(ValueError):
            await shop.checkout(7, dict(self.body, sku="voice", voice=True))
        shop._payment_link.assert_awaited_once()
        rollback.assert_awaited_once_with(shop._payment_link.call_args.args[0], 7, 0)

    async def test_pending_voice_replay_checks_stored_kind_and_current_settings(self):
        self.mixed_catalog()
        row = dict(product="esim", kind="voice", fk_order_id="gft_1", status="pending",
                   price_rub=117, amount_rub=117, payment_method="sbp", checkout_url="url")
        self.pool.fetchrow.return_value = row
        with self.assertRaisesRegex(ValueError, "Обнови каталог"):
            await shop.checkout(7, self.body)
        body = dict(self.body, voice=True)
        self.assertEqual((await shop.checkout(7, body))["url"], "url")
        self.pool.fetch.return_value.append(dict(key="giftapi:enabled:esim_voice", value="0"))
        for url in ("url", None):
            row["checkout_url"] = url
            with self.assertRaisesRegex(ValueError, "недоступен"):
                await shop.checkout(7, body)
        row["status"] = "paid"
        self.assertTrue((await shop.checkout(7, body))["paid"])
        shop._payment_link.assert_not_awaited()

    async def test_owned_esim_access_without_sales(self):
        self.cfg["esimOn"] = "0"
        self.pool.fetch.return_value = [ROW]
        self.pool.fetchrow.return_value = ROW
        self.assertEqual((await shop.esim_api(7, "my", {}))["esims"][0]["id"], 3)
        with patch.object(esim, "refresh", return_value=ROW), patch.object(esim, "qr_png", return_value=b"png"):
            for action in ("card", "status"):
                result = await shop.esim_api(7, action, {"esim_id": 3})
                self.assertIn("qr", result["esim"])
                self.assertEqual(result["esim"]["matching_id"], SIM["matching_id"])
        for action in ("directions", "topup/plans"):
            with self.assertRaisesRegex(ValueError, "выключена"):
                await shop.esim_api(7, action, {"esim_id": 3})

    async def test_topup_kind_is_bound_to_owned_sim(self):
        self.mixed_catalog()
        with patch.object(esim, "renewable", AsyncMock(return_value=ROW)) as renew:
            for kind, wrong_sku in [("data", "voice"), ("voice", self.sku)]:
                if kind == "voice":
                    renew.return_value = dict(ROW, details='{"kind":"voice"}')
                body = dict(self.body, esim_id=3, sku=wrong_sku, kind="voice", voice=True)
                result = await shop.esim_api(7, "topup/plans", body)
                self.assertEqual({p["kind"] for p in result["plans"]}, {kind})
                with self.assertRaisesRegex(ValueError, "недоступен"):
                    await shop.esim_api(7, "topup/pay", body)

    async def test_number_from_issue_and_status_survives_refresh(self):
        fields = dict(dest="TR", gb=1, unlimited=False, kind="voice")
        order = dict(fields_json=json.dumps(fields), user_id=7, fk_order_id="id", sku_id="voice")
        await esim.issue(self.conn, order, dict(SIM, number="+331"))
        row = dict(ROW, details=self.conn.fetchrow.call_args.args[-1])
        self.assertEqual(esim.summary(row)["number"], "+331")
        for number in ("+332", None):
            self.api.esim_status.return_value = dict(sim=dict(SIM, number=number))
            self.pool.fetchrow.return_value = row
            await esim.refresh(self.pool, row)
            row["details"] = self.pool.fetchrow.call_args.args[7]
            self.assertEqual(esim.summary(row)["kind"], "voice")
            self.assertEqual(esim.summary(row)["number"], "+332")

    async def test_precheck_and_replay(self):
        response = await shop.esim_api(7, "check", self.body)
        self.assertEqual(response["price"], 117)
        self.assertNotIn("cost", response["plan"])
        result = await shop.checkout(7, dict(self.body, expPrice=116))
        self.assertEqual(result["error"], "stale")
        self.api.fresh_product.return_value["skus"][0]["stock"] = 0
        with self.assertRaisesRegex(ValueError, "закончился"):
            await shop.checkout(7, self.body)
        self.pool.acquire.assert_not_called()
        self.api.fresh_product.return_value["skus"][0]["stock"] = 1
        result = await shop.checkout(7, self.body, card={"chat": 7, "msg": 123})
        args = self.conn.fetchval.call_args.args
        self.assertEqual(args[3:5], ("esim", self.sku))
        self.assertEqual(args[6:9], (1, Decimal(".68"), 117))
        self.assertEqual(json.loads(args[5])["card"], {"chat": 7, "msg": 123})
        self.pool.fetchrow.return_value = dict(fk_order_id=result["orderId"], amount_rub=117, price_rub=117,
                                              status="pending", checkout_url="url")
        self.cfg["esimOn"] = "0"
        self.assertEqual((await shop.checkout(7, self.body))["orderId"], result["orderId"])
        self.conn.fetchval.assert_awaited_once()

    async def test_storefront_and_diagnostics(self):
        self.cfg["esimPopular"] = "EU,TR,AE,TH"
        result = await shop.esim_api(7, "directions", dict(q="Turkiye"))
        self.assertEqual([p["dest"] for p in result["popular"]], ["EU", "TR", "TH"])
        self.assertEqual([p["dest"] for p in result["directions"]], ["TR"])
        result = await shop.esim_api(7, "plans", dict(dest="TR", term="8-15", all=True))
        self.assertTrue(result["plans"])
        self.assertTrue(all(8 <= t["days"] <= 15 for t in result["plans"]))
        with patch.object(esim, "_updated", datetime.now(timezone.utc)):
            diag = await shop.diagnostics("esim", "TR")
        self.assertEqual(diag.count(" $ → "), 3)
        self.cfg["esimOn"] = "0"
        with self.assertRaisesRegex(ValueError, "выключена"):
            await shop.checkout(7, self.body)

    async def test_paid_new_sim_sends_only_quantity(self):
        self.pool.fetchrow.return_value = dict(product="esim", sku_id=self.sku, updated_at=1, paid=117, price_rub=117,
            user_id=7, giftapi_uuid=None, price_usd=Decimal(".68"), fields_json='{"dest":"TR"}')
        self.api.create_order.return_value = dict(id="uuid", status="completed")
        with patch.object(orders, "apply_result", AsyncMock()):
            await orders.giftapi_fulfill_after_payment("gft_1")
        self.api.create_order.assert_awaited_once_with("gft_1", self.sku, {"quantity": 1}, "q")

    async def test_topup_checkout(self):
        with patch.object(esim, "renewable", AsyncMock(return_value=ROW)) as renew:
            await shop.esim_api(7, "topup/pay", dict(self.body, esim_id=3, dest="TH", iccid="other"))
        renew.assert_awaited_once_with(self.pool, 7, 3)
        args = self.conn.fetchval.call_args.args
        self.assertEqual(args[3], "esim_topup")
        snapshot = json.loads(args[5])
        self.assertEqual((snapshot["dest"], snapshot["esim_id"]), ("TR", 3))
        self.assertNotIn("iccid", snapshot)

    async def test_different_checkout_ids_reuse_unfinished_topup_under_lock(self):
        pending = dict(checkout_id=uuid4(), stale=False)
        old = dict(fk_order_id="gft_first", checkout_url="original", status="pending", price_rub=117, amount_rub=117)
        self.conn.fetchrow.side_effect = [pending, old]
        with patch.object(esim, "renewable", AsyncMock(return_value=ROW)), patch.object(shop, "deduct_coins") as debit:
            result = await shop.esim_api(7, "topup/pay", dict(self.body, esim_id=3, method="coins", expCoins=117))
        self.assertTrue(result["existing"])
        self.assertEqual((result["orderId"], result["url"]), ("gft_first", "original"))
        self.assertIn("FOR UPDATE", self.conn.fetchval.call_args.args[0])
        self.conn.fetchval.assert_awaited_once()
        debit.assert_not_called()
        self.conn.execute.assert_not_called()
        sql, uid, sim_id = self.conn.fetchrow.call_args_list[0].args
        self.assertIn("g.product='esim_topup'", sql)
        self.assertEqual((uid, sim_id), (7, 3))
        self.pool.fetchrow.side_effect = [pending, old]
        self.assertEqual((await shop.esim_api(7, "topup/plans", dict(esim_id=3)))["checkout"], result)

    async def test_api_auth_and_ownership(self):
        req = Mock(path="/api/tg/esim/card", json=AsyncMock(return_value=dict(initData="tg", uid=7, esim_id=3)))
        with patch.multiple(common, _verify_tg_init_data=Mock(side_effect=[None, 8, 7]),
                            _web_access_denied=AsyncMock(return_value=(False, ""))), patch.object(
                                esim, "qr_png", return_value=b"png") as png:
            self.assertEqual((await shop.tg_api(req)).status, 403)
            self.pool.fetchrow.return_value = ROW
            self.assertFalse(json.loads((await shop.tg_api(req)).body)["ok"])
            self.assertEqual(self.pool.fetchrow.call_args.args[1:], (8, 3))
            png.assert_not_called()
            result = json.loads((await shop.tg_api(req)).body)
            self.assertTrue(result["esim"]["qr"].startswith("data:image/png;base64,"))
            png.assert_called_once_with(SIM["qr_code_text"])
            self.assertNotIn("matching_id", esim.summary(ROW))

    async def test_topup_renewal_and_destination(self):
        self.pool.fetchrow.side_effect = [None, ROW, None, ROW]
        with patch.object(esim, "refresh", AsyncMock(return_value=dict(ROW, can_renew=False))) as refresh:
            with self.assertRaisesRegex(ValueError, "нельзя пополнить"):
                await shop.esim_api(7, "topup/plans", dict(esim_id=3))
            refresh.return_value = ROW
            result = await shop.esim_api(7, "topup/plans", dict(esim_id=3, dest="TH"))
            self.assertEqual(result["dest"], "TR")

    async def test_paid_topup(self):
        self.pool.fetchrow.return_value = dict(product="esim_topup", sku_id=self.sku, updated_at=1, paid=117, price_rub=117,
            user_id=7, giftapi_uuid=None, price_usd=Decimal(".68"), fields_json='{"esim_id":3,"dest":"TR"}')
        self.api.esim_topup.return_value = dict(id="uuid", status="completed")
        with patch.object(esim, "renewable", AsyncMock(return_value=ROW)), patch.object(orders, "apply_result", AsyncMock()):
            await orders.giftapi_fulfill_after_payment("gft_1")
        self.api.esim_topup.assert_awaited_once_with(SIM["iccid"], self.sku, "gft_1")
        self.api.create_order.assert_not_called()
        self.conn.fetchval.return_value = None
        with patch.object(esim, "renewable", AsyncMock(return_value=ROW)):
            await orders.giftapi_fulfill_after_payment("gft_1")
        self.api.esim_topup.assert_awaited_once()

    async def test_missing_delivery_enters_review_with_actions(self):
        plan = esim.public_plan(self.data["TR"][0], self.cfg)
        row = dict(product="esim", sku_id=self.sku, user_id=7, fk_order_id="gft_1", fields_json=json.dumps(plan),
                   quantity=1, price_rub=117, status="completed")
        review = dict(row, status="needs_review", error_msg="Incomplete", giftapi_uuid="uuid")
        item = dict(sku_id=self.sku, status="completed", delivery_data=[dict(SIM, matching_id="")])
        order = dict(items=[item], external_id="gft_1", id="uuid", status="completed")
        self.conn.fetchrow.side_effect = [row, review]
        self.pool.fetch.return_value = []
        with patch.multiple(orders, notify=AsyncMock(return_value=True), client_card=AsyncMock()):
            self.assertEqual(await orders.apply_result("gft_1", order), "needs_review")
            self.assertIn("status='needs_review'", self.conn.fetchrow.call_args.args[0])
            self.assertIn("needs_review", orders.PROBLEM_STATUSES)
            self.conn.execute.assert_not_called()
            orders.complete.assert_not_called()
            buttons = orders.notify.call_args.kwargs["reply_markup"].inline_keyboard
            for action in ("retry", "refund"):
                self.assertIn("adm_gft:"+action+":gft_1", [b[0].callback_data for b in buttons])
            self.api.get_order.return_value = order
            self.pool.fetchrow.return_value = review
            self.conn.fetchrow.side_effect = [None, dict(row, status="refunded")]
            with patch.object(orders, "add_coins", AsyncMock()) as credit:
                await orders.owner_action("gft_1", "refund")
                credit.assert_awaited_once()
            self.api.create_order.assert_not_called()

    async def test_full_refund_revokes_only_issued_sim(self):
        self.conn.fetchrow.return_value = dict(product="esim", status="supplier_refunded")
        with patch.multiple(orders, manual_card=AsyncMock(), client_card=AsyncMock()):
            for kind in ("partial", "full"):
                self.conn.execute.reset_mock()
                await orders.apply_result("gft_1", dict(external_id="gft_1", id="uuid", status="completed",
                                                        refund=dict(status=kind)))
                updates = [c.args for c in self.conn.execute.await_args_list if "status='revoked'" in c.args[0]]
                self.assertEqual(bool(updates), kind == "full")
            orders.client_card.assert_awaited_once()
        self.assertIn("e.order_id=g.fk_order_id", updates[0][0])
        revoked = dict(ROW, status="revoked", can_renew=False)
        self.pool.fetchrow.return_value = revoked
        for method in (esim.owned, esim.renewable):
            with self.assertRaises(ValueError):
                await method(self.pool, 7, 3)
        with self.assertRaises(ValueError):
            esim.card(revoked)
        self.api.esim_status.return_value = dict(sim=SIM)
        self.pool.fetchrow.side_effect = [None, revoked]
        with self.assertRaises(ValueError):
            await esim.refresh(self.pool, ROW)
        self.assertIn("status<>'revoked'", self.pool.fetchrow.call_args_list[-2].args[0])
        self.pool.fetch.return_value = [revoked]
        summary = (await shop.esim_api(7, "my", {}))["esims"][0]
        self.assertEqual(summary["status"], "revoked")
        self.assertFalse({"iccid","matching_id","qr_code_text","smdp","universal_link"} & summary.keys())

    async def test_topup_resets_cache_and_background_rechecks_ended(self):
        row = dict(product="esim_topup", sku_id=self.sku, user_id=7, fields_json='{"esim_id":3}')
        self.conn.fetchrow.side_effect = [row, dict(ROW, status="updating")]
        item = dict(sku_id=self.sku, status="completed", delivery_data=[dict(SIM, status="recharged")])
        await orders.apply_result("gft_2", dict(external_id="gft_2", id="uuid", items=[item], status="completed"))
        self.assertIn("status='updating'", self.conn.fetchrow.call_args.args[0])
        self.api.invalidate_esim_status.assert_awaited_once_with(SIM["iccid"])
        ended = dict(ROW, status="ended", topped_up=True)
        self.pool.fetch.return_value = [ended, dict(ended, topped_up=False)]
        with patch.object(esim, "refresh", AsyncMock()) as refresh:
            await esim.check_esims(self.pool, False)
            refresh.assert_awaited_once_with(self.pool, ended)

    async def test_completed_delivery_and_link_fallback(self):
        plan = esim.public_plan(self.data["TR"][0], self.cfg)
        row = dict(product="esim", sku_id=self.sku, user_id=7, fk_order_id="gft_1", fields_json=json.dumps(plan))
        self.conn.fetchrow.side_effect = [row, ROW, None]
        item = dict(sku_id=self.sku, status="completed", delivery_data=[SIM])
        self.assertIsNone(esim.delivery([dict(item, refunded_amount=1)], self.sku))
        self.api.esim_status.return_value = dict(sim=dict(SIM, universal_link="https://example.invalid"))
        order = dict(items=[item], external_id="gft_1", id="uuid", status="completed")
        for _ in range(2):
            await orders.apply_result("gft_1", order)
        self.api.esim_status.assert_awaited_once_with(SIM["iccid"])
        self.assertIn("INSERT INTO giftapi_esims", self.conn.fetchrow.call_args_list[1].args[0])
        orders.complete.assert_awaited_once_with(row)


class BestPlansDominance(unittest.TestCase):
    def test_dearer_smaller_plan_is_hidden(self):
        import gift_esim as e
        plans = [dict(gb=3, days=7, cost=4.7), dict(gb=5, days=7, cost=3.1), dict(gb=1, days=3, cost=1.6),
                 dict(gb=None, days=1, cost=2.1)]
        chosen = e.best(plans)
        self.assertNotIn(3, [p["gb"] for p in chosen])
        self.assertEqual([p["gb"] for p in chosen], [1, 5, None])
