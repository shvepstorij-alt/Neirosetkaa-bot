"""Продажи, без базы, Telegram и настоящих настроек."""
import datetime as dt
import json
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common


DAY = dt.datetime(2026, 12, 24, tzinfo=common._BOT_TZ)
UTC = dt.timedelta()
WHEN = common._fin_to_db(DAY + dt.timedelta(minutes=15), UTC)


def order(oid, pack="shop:sample:0:Тариф", **values):
    return dict(dict(order_id=oid, user_id=1, pack=pack, status="paid", paid_at=WHEN,
                     pm="sbp", credits=0, amount_rub=500, coins=0, nname=None), **values)


def star(payload, cid="1", uid=1):
    return dict(charge_id=cid, payload=payload, amount=100, user_id=uid,
                created_at=WHEN.replace(tzinfo=dt.timezone.utc))


class Connection:
    def __init__(self):
        self.orders, self.stars, self.sms, self.partner = [], [], [], []
        self.settings = {"fk_fee_pct": "3", "fin_stars_rub": "1.5", "cost_usd_rate": "90",
                         "cost_usd:sample:0": "2"}
        self.history_calls = []

    async def fetchval(self, sql):
        if "MIN(created_at)" in sql:
            return self.stars[0]["created_at"] if self.stars else None
        return 0

    async def fetchrow(self, sql, *args):
        assert "traffic_sources" in sql and "ref_repeat_log" in sql and "ref_premium_log" in sql
        return dict(ads=300, coins=12.5)

    async def fetch(self, sql, *args):
        if "WITH purchases" in sql:
            self.history_calls.append(args)
            if "numbered AS" in sql:
                return [dict(order_id=oid, num=1, referred_by=2, source="ad", coins=4.5) for oid in args[1]]
            if "first_buy AS" in sql:
                return [dict(user_id=u, username="user", full_name="", fresh=True) for u in args[0]]
            return [dict(source="ad", buyers=3, fresh=1, refs=1), dict(source="", buyers=5, fresh=2, refs=0)]
        if "FROM settings WHERE key LIKE" in sql:
            return [dict(key=k, value=v) for k, v in self.settings.items()]
        if "FROM fk_orders f" in sql:
            return self.orders
        if "FROM sms_orders" in sql:
            if self.sms is None:
                raise RuntimeError("sms_orders отсутствует")
            return self.sms
        if "FROM partner_earnings" in sql:
            return self.partner
        if "FROM stars_payments" in sql:
            return self.stars
        if any(t in sql for t in ("FROM payments", "FROM fk_orders", "FROM linkpay_orders", "FROM settings")):
            return []
        raise AssertionError(sql)


class SalesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = Connection()

    async def collect(self, days=1):
        items = []
        result = await common._fin_collect(self.conn, DAY, DAY + dt.timedelta(days=days), UTC,
                                           await common._fin_cfg(self.conn), items=items)
        return result, items

    async def api(self, handler, **body):
        pool = MagicMock()
        pool.acquire.return_value.__aenter__.return_value = self.conn
        with patch.object(common, "get_pool", AsyncMock(return_value=pool)), \
                patch.object(common, "_admin_uid_from_body", return_value=common.ADMIN_ID):
            resp = await handler(Mock(json=AsyncMock(return_value=body)))
        self.assertEqual(resp.status, 200)
        return json.loads(resp.text)

    def test_sms_pack(self):
        self.assertEqual(common._fin_pack("sms:tg:kz"), ("sms", "Номера SMS", "📱", 0, "tg · kz"))

    async def test_sms_status_and_rates(self):
        self.conn.settings["sms_usd_rate"] = "100"
        for status in ("active", "done", "offer", "refunded", "pending"):
            self.conn.orders.append(order(status, "sms:tg:kz"))
            self.conn.sms.append(dict(order_id=status, status=status, cost_usd=1.2))
        data, items = await self.collect()
        self.assertEqual([it["cost"] for it in items], [120, 120, 0, 0, 0])
        self.assertFalse(data["totals"]["costEstimated"])
        self.conn.settings.pop("sms_usd_rate")
        self.assertEqual((await self.collect())[0]["totals"]["cost"], 216)
        states = await common._adm_order_states(self.conn, self.conn.orders, {}, UTC)
        self.assertFalse(any(s["level"] == "act" for s in states.values()))
        self.assertEqual(states["done"]["level"], "done")

    async def test_supplier_price_of_each_order(self):
        self.conn.settings["nsgifts_usd_rate"] = "89"
        gift = dict(gst="completed", vps_rub=0)
        self.conn.orders = [order("gft_ns_1", "gft:stars:50", gusd=0.7755, **gift),
                            order("gft_2", "gft:steam:300", gusd=3.42, **gift),
                            order("nsg_3", "nsg:7", nst="fulfilled", nusd=6.7412, nprice=700),
                            order("shop_4"), order("gft_ns_5", "gft:stars:50", gusd=0, gst="processing")]
        _, items = await self.collect()
        got = {i["id"]: i["supplier"] for i in items}
        self.assertEqual(got["gft_ns_1"], dict(name="NS Gifts", usd=0.7755, rate=89, exact=True))
        self.assertEqual((got["gft_2"]["name"], got["nsg_3"]["usd"]), ("GiftAPI", 6.7412))
        self.assertEqual(got["shop_4"], dict(name="", usd=2, rate=90, exact=False))
        self.assertIsNone(got["gft_ns_5"])

    async def test_optional_sms_table(self):
        self.conn.orders = [order("sms", "sms:tg:kz"), order("other")]
        self.conn.sms = None
        with self.assertLogs(level="WARNING"):
            data, _ = await self.collect()
            states = await common._adm_order_states(self.conn, self.conn.orders, {}, UTC)
        self.assertTrue(any("sms_orders" in w for w in data["warnings"]))
        self.assertEqual(data["totals"]["cost"], 180)
        self.assertEqual(states["sms"]["level"], "done")

    async def test_credit_cost_fk_and_stars(self):
        self.conn.orders = [order("credits", "p15", credits=1500)]
        self.conn.stars = [star("pack:p15"), star("stars:p25:1", "2")]
        data, items = await self.collect()
        self.assertEqual([it["cost"] for it in items], [510, 51, 85])
        for x in [*items, data["totals"], *data["services"], *data["services"][0]["plans"]]:
            self.assertTrue(x["costEstimated"])
        self.assertEqual(data["totals"]["creditsNoCost"], 0)
        for rate, expected in [("0", 0), ("0.5", 950), ("", 646)]:
            self.conn.settings["fin_credit_cost_rub"] = rate
            self.assertEqual((await self.collect())[0]["totals"]["cost"], expected)

    async def test_unknown_stars_warns(self):
        self.conn.stars = [star("pack:unknown")]
        data, items = await self.collect()
        self.assertEqual(items[0]["cost"], 0)
        self.assertTrue(items[0]["missing"])
        self.assertEqual(data["totals"]["creditsNoCost"], 1)
        self.assertIn("Stars", " ".join(data["warnings"]))

    async def test_totals_by_hour_and_day(self):
        self.conn.orders = [order("r"), order("st", pm="stars"), order("c", "p15", credits=150),
                            order("sms", "sms:tg:kz")]
        self.conn.sms = [dict(order_id="sms", status="active", cost_usd=2)]
        self.conn.stars = [star("shop:sample:0"), star("pack:p25", "2")]
        self.conn.partner = [dict(order_id="r", ps=35)]
        for days in (1, 7):
            data, items = await self.collect(days)
            t = data["totals"]
            self.assertEqual((t["orders"], t["partner"], t["fee"], t["revenue"]), (5, 35, 45, 1800))
            for key in ("revenue", "cost", "fee", "partner", "profit"):
                for rows in (items, data["services"], data["series"]["points"],
                             [p for s in data["services"] for p in s["plans"]]):
                    self.assertEqual(sum(row[key] for row in rows), t[key], key)

    async def test_coins_and_acquisition(self):
        self.conn.orders = [order("c", coins=500, amount_rub=0)]
        d = await self.api(common.api_admin_fin_sales_handler)
        self.assertEqual(d["totals"]["profit"], -180)
        self.assertEqual(d["services"][0]["coinLoss"], dict(count=1, coins=500, loss=180))
        a = d["acq"]
        self.assertEqual((a["newBuyers"], a["newSrc"], a["newRef"], a["sources"]), (3, 1, 1, {"ad": 1}))
        self.assertEqual((a["adTotal"], a["cacAll"], a["refCoins"]), (300, 100, 12.5))

    async def test_page_enrichment(self):
        self.conn.orders = [order(str(i), user_id=i) for i in range(1, 44)]
        d = await self.api(common.api_admin_fin_items_handler, view="payers", svc="sample", page=1)
        self.assertEqual(len(d["payers"]), 3)
        self.assertTrue(all(p["isNew"] and p["services"] == ["sample"] for p in d["payers"]))
        with patch.object(common, "_adm_items_for_orders", AsyncMock(return_value={
                str(i): dict(promo="code") for i in range(1, 44)})):
            d = await self.api(common.api_admin_fin_items_handler, view="orders", page=1)
        self.assertEqual(len(d["orders"]), 3)
        self.assertEqual([len(c[0]) for c in self.conn.history_calls], [3, 3])
        o = d["orders"][0]
        self.assertEqual((o["buyNo"], o["isNew"], o["origin"], o["refCoins"]), (1, True, "ref", 4.5))

    async def test_credit_setting(self):
        with patch.object(common, "set_setting", AsyncMock()) as save:
            for value in ("-1", "10.01", "abc"):
                self.assertFalse((await self.api(common.api_admin_fin_settings_handler, creditCostRub=value))["ok"])
            save.assert_not_awaited()
            for value, expected in [("0", 0), ("10", 10), ("0,45", 0.45), ("", 0.34)]:
                d = await self.api(common.api_admin_fin_settings_handler, creditCostRub=value)
                self.assertEqual(d["creditCostRub"], expected)
                save.assert_awaited_with("fin_credit_cost_rub", value.replace(",", "."))

    async def test_admin_only(self):
        with patch.object(common, "_admin_uid_from_body", return_value=common.ADMIN_ID + 1), \
                patch.object(common, "get_pool", AsyncMock()) as pool:
            response = await common.api_admin_fin_sales_handler(Mock(json=AsyncMock(return_value={})))
        self.assertEqual(response.status, 403)
        pool.assert_not_awaited()
