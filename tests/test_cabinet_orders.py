"""Кабинет: стадии заказа для клиента, страница заказа, срок подписки (16.12.2026)."""
import datetime
import os
import unittest
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")

with mock.patch.dict('sys.modules', asyncpg=mock.Mock(), anthropic=mock.Mock()):
    import common

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase


class StageTest(unittest.TestCase):
    def test_done(self):
        self.assertEqual(common._client_order_stage({"key": "done", "level": "done"})["stage"], "done")

    def test_not_started_is_paid(self):
        for k in ("work", "no_trace", "undelivered", "held"):
            self.assertEqual(common._client_order_stage({"key": k, "level": "act"})["stage"], "paid", k)

    def test_manual_order_in_work_is_delivering(self):
        st = common._client_order_stage({"key": "work", "level": "act", "lp": True})
        self.assertEqual(st["stage"], "delivering")

    def test_waiting_for_client(self):
        st = common._client_order_stage({"key": "work_client", "level": "wait", "lp": True})
        self.assertEqual((st["stage"], st["stageLabel"]), ("delivering", "Ждём вас"))

    def test_checking_is_delivering(self):
        self.assertEqual(common._client_order_stage({"key": "checking", "level": "wait"})["stage"], "delivering")

    def test_off_states(self):
        self.assertEqual(common._client_order_stage({"key": "refunded", "level": "off"})["stage"], "refunded")
        self.assertEqual(common._client_order_stage({"key": "cancelled", "level": "off"})["stage"], "cancelled")

    def test_owner_wording_never_leaks(self):
        for s in ({"key": "late_paid", "level": "act", "label": "деньги пришли — разберись"},
                  {"key": "stuck", "level": "act", "label": "проверь"}):
            st = common._client_order_stage(s)
            text = " ".join(str(v) for v in st.values()).lower()
            self.assertNotIn("разберись", text)
            self.assertNotIn("проверь", text)


class SubscriptionDaysTest(unittest.TestCase):
    def test_terms(self):
        d = common._subscription_days
        self.assertEqual(d("Plus"), 30)
        self.assertEqual(d("Pro на год"), 365)
        self.assertEqual(d("Pro 12 мес"), 365)
        self.assertEqual(d("Plus 3 месяца"), 91)
        self.assertEqual(d("Pro на полгода"), 182)
        self.assertEqual(d("Pro 6 месяцев"), 182)
        self.assertEqual(d("SuperGrok на неделю"), 7)


class _Acq:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *a):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acq(self.conn)


class _Conn:
    def __init__(self, row):
        self.row = row
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if "FROM fk_orders" in sql:
            return self.row
        return None


class OrderEndpointTest(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        app.router.add_post("/api/cabinet/order", common.api_cabinet_order_handler)
        return app

    async def test_requires_auth(self):
        with mock.patch.object(common, "_verify_tg_init_data", return_value=None):
            r = await self.client.post("/api/cabinet/order", json={"id": "x"})
        self.assertEqual(r.status, 403)

    async def test_foreign_order_is_not_found(self):
        conn = _Conn(None)       # SQL фильтрует по user_id — чужой заказ не найдётся
        with mock.patch.object(common, "_verify_tg_init_data", return_value="111"), \
             mock.patch.object(common, "get_pool", mock.AsyncMock(return_value=_Pool(conn))):
            r = await self.client.post("/api/cabinet/order", json={"initData": "x", "id": "ord-of-222"})
        self.assertEqual(r.status, 404)
        sql, args = conn.calls[0]
        self.assertIn("f.user_id=$1", sql)
        self.assertEqual(args, (111, "ord-of-222"))

    async def test_own_order_without_secrets(self):
        paid = datetime.datetime(2026, 12, 15, 10, 0)
        row = {"order_id": "o1", "num": 77, "user_id": 111, "amount_rub": 2000, "pack": "shop:chatgpt:1:Plus",
               "credits": 0, "status": "paid", "pm": "card", "coins": 0, "paid_at": paid,
               "fulfilled_at": paid, "promo_code": "", "nst": None, "ndel": None, "fk_intid": "1",
               "payment_method": "card", "pins_json": "SECRET-PIN", "code": "SECRET-CODE"}
        conn = _Conn(row)
        with mock.patch.object(common, "_verify_tg_init_data", return_value="111"), \
             mock.patch.object(common, "get_pool", mock.AsyncMock(return_value=_Pool(conn))), \
             mock.patch.object(common, "_cab_order_states",
                               mock.AsyncMock(return_value=({"o1": {"key": "done", "level": "done"}}, None))), \
             mock.patch.object(common, "_get_bot_uname", mock.AsyncMock(return_value="neirosetkaa_bot")):
            r = await self.client.post("/api/cabinet/order", json={"initData": "x", "id": "o1"})
            body = await r.text()
        self.assertEqual(r.status, 200, body)
        self.assertIn('"stage": "done"', body)
        self.assertNotIn("SECRET", body)


if __name__ == "__main__":
    unittest.main()
