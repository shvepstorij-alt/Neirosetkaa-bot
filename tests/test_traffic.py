import json
import os
import sqlite3
import unittest
from datetime import timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import urlencode

import traffic

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import db
    import common
    import sbc_api


class Parameters(unittest.TestCase):
    def test_start(self):
        for tag in ("a", "z9_--", "0" * 40):
            self.assertEqual(traffic.parse_start("src_" + tag), (None, tag))
        self.assertEqual(traffic.parse_start("ref_123"), (123, None))
        for value in ("", "ref_", "ref_no", "src_", "src_A", "src_я", "src_a.b",
                      "src_a ", "src_a\n", "spam", "src_" + "x" * 41):
            self.assertEqual(traffic.parse_start(value), (None, None), value)

    def test_fields(self):
        self.assertEqual(traffic.source_fields(dict(tag="x", cost_rub="12,05")),
                         ("x", "x", Decimal("12.05"), ""))
        for value in ("-1", "NaN", "1.001", "1e10"):
            with self.assertRaises(ValueError):
                traffic.source_fields(dict(tag="x", cost_rub=value))
        with self.assertRaises(ValueError):
            traffic.source_fields(dict(tag="X"))


class Acquisition(unittest.IsolatedAsyncioTestCase):
    async def test_first_insert_only(self):
        # Исполняем настоящий UPSERT, подменив только системный столбец PostgreSQL.
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.execute("CREATE TABLE users(user_id PRIMARY KEY, credits, username, full_name, "
                     "last_active, source, source_at)")
        conn.create_function("NOW", 0, iter(range(1, 100)).__next__)

        async def upsert(sql, *args):
            existed = conn.execute("SELECT 1 FROM users WHERE user_id=?", args[:1]).fetchone()
            sql = sql.replace("$4::text", "$4").replace("xmax", str(int(bool(existed))))
            return {"is_new": conn.execute(sql.replace("$", "?"), args).fetchone()[0]}

        pool = MagicMock()
        pool.acquire.return_value.__aenter__.return_value = MagicMock(fetchrow=upsert)
        with patch.object(db, "get_pool", AsyncMock(return_value=pool)), \
             patch.object(db, "add_credits_batch", AsyncMock()) as grant, \
             patch.object(db, "log_event", AsyncMock()) as log:
            await db.ensure_user(1, source="unknown")
            await db.ensure_user(1, source="next")
            await db.ensure_user(2)
            await db.ensure_user(2, source="unknown")
        self.assertEqual(conn.execute("SELECT source, source_at FROM users ORDER BY user_id").fetchall(),
                         [("unknown", 1), (None, None)])
        self.assertEqual(grant.await_count, 2)
        self.assertEqual([c.args for c in log.await_args_list],
                         [(1, "src_touch", "next"), (2, "src_touch", "unknown")])

    async def test_catalog_uses_verified_start_only(self):
        data = urlencode(dict(user=json.dumps({"id": 9, "first_name": "A"}), start_param="src_shop"))
        body = dict(initData=data, ev="view", start_param="src_fake")
        request = Mock(json=AsyncMock(return_value=body))
        with patch.object(common, "_verify_tg_init_data", side_effect=[None, 9, 9]), \
             patch.object(common, "ensure_user", AsyncMock()) as ensure, \
             patch.dict("sys.modules", db=Mock(log_event=AsyncMock())):
            self.assertEqual((await common.api_track_handler(request)).status, 403)
            ensure.assert_not_awaited()
            self.assertEqual((await common.api_track_handler(request)).status, 200)
            body["ev"] = "card:gpt"
            await common.api_track_handler(request)
            ensure.assert_awaited_once_with(9, "", "A", source="shop")

    async def test_admin_only(self):
        with patch.object(sbc_api, "_uid", return_value=None), \
             patch.object(sbc_api, "get_pool", AsyncMock()) as pool:
            for api in (sbc_api.traffic_report, sbc_api.traffic_save, sbc_api.traffic_delete):
                self.assertEqual((await api(Mock(json=AsyncMock(return_value={})))).status, 403)
            pool.assert_not_awaited()

    async def test_source_crud(self):
        pool = MagicMock()
        pool.fetchval = AsyncMock(side_effect=["ad", None, "ad"])
        pool.execute = AsyncMock()
        body = dict(tag="ad", title="Test", cost_rub="1.50")
        request = Mock(json=AsyncMock(return_value=body))
        with patch.object(sbc_api, "_uid", return_value=sbc_api.ADMIN_ID), \
             patch.object(sbc_api, "get_pool", AsyncMock(return_value=pool)):
            self.assertTrue(json.loads((await sbc_api.traffic_save(request)).text)["ok"])
            self.assertFalse(json.loads((await sbc_api.traffic_save(request)).text)["ok"])
            body.update(edit=True, cost_rub="2")
            self.assertTrue(json.loads((await sbc_api.traffic_save(request)).text)["ok"])
            self.assertEqual(pool.fetchval.await_args.args[1:], ("ad", "Test", Decimal(2), ""))
            await sbc_api.traffic_delete(request)
            pool.execute.assert_awaited_once_with("DELETE FROM traffic_sources WHERE tag=$1", "ad")


class Report(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE users(user_id, created_at, source, referred_by);
            CREATE TABLE fk_orders(user_id, created_at, paid_at, amount_rub, status);
            CREATE TABLE stars_payments(user_id, created_at, payload);
            CREATE TABLE events(user_id, kind, data);
            CREATE TABLE traffic_sources(tag, title, cost_rub);
            INSERT INTO traffic_sources VALUES ('ad','Ad',501), ('empty','Empty',100);
            INSERT INTO users VALUES
              (1,'2026-01-01 00:00:00','ad',NULL),(2,'2026-01-01 01:00:00','ad',NULL),
              (3,'2026-01-01 02:00:00','ad',NULL),(4,'2026-01-01 02:00:00',NULL,8),
              (5,'2026-01-01 02:00:00',NULL,NULL),(6,'2026-01-01 02:00:00','unknown',NULL),
              (7,'2026-01-02 00:00:00','ad',NULL);
            INSERT INTO fk_orders VALUES
              (1,'2026-01-30 23:00:00','2026-01-30 23:59:59',100,'paid'),(1,'2026-01-31 00:00:00',NULL,200,'paid'),
              (1,'2026-03-02 00:00:00','2026-03-02 00:00:00',300,'paid'),
              (1,'2026-01-05 00:00:00',NULL,5000,'refunded'),(1,'2026-01-06 00:00:00',NULL,7000,'pending'),
              (3,'2026-01-07 00:00:00','2026-01-07 00:00:00',0,'paid'),
              (7,'2026-01-03 00:00:00','2026-01-03 00:00:00',800,'paid');
            INSERT INTO stars_payments VALUES (2,NULL,'pack:x'),(6,NULL,'shop:x:0');
            INSERT INTO events VALUES (1,'src_touch','ad'),(1,'src_touch','ad'),(5,'cat','ad');
        """)

    async def fetch(self, sql, *args):
        # SQLite хранит UTC как текст. Оставляем группировки и фильтры из рабочего SQL.
        sql = sql.replace("::timestamptz", "").replace("::timestamp", "")
        for days in (30, 60):
            sql = sql.replace(f"u.created_at + INTERVAL '{days} days'",
                              f"datetime(u.created_at, '+{days} days')")
        bounds = [v.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S") if v else None for v in args]
        return [dict(r) for r in self.conn.execute(sql.replace("$", "?"), bounds)]

    async def test_cohort_and_revenue(self):
        rows = await traffic.report(self, {"from": "2026-01-01T05:00:00+05:00",
                                           "until": "2026-01-02T00:00:00Z"})
        ad, empty, unknown, organic, refs = rows
        self.assertEqual((ad["users"], ad["payers"], ad["conversion"], ad["orders"]), (3, 2, 66.67, 4))
        self.assertEqual((ad["revenue"], ad["revenue30"], ad["revenue60"]), (600, 100, 300))
        self.assertEqual((ad["average"], ad["cac"], ad["touches"]), (200, 250.5, 2))
        self.assertIsNone(empty["cac"])
        self.assertEqual((unknown["registered"], unknown["payers"], unknown["revenue"]), (False, 1, 0))
        self.assertEqual((organic["title"], organic["users"]), ("Без метки", 1))
        self.assertEqual((refs["title"], refs["users"]), ("Реферальные", 1))
        self.assertEqual((await traffic.report(self, {}))[0]["revenue"], 1400)
