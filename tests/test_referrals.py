"""Закрепление приглашённых (24.12.2026).

Денежные тесты идут на настоящем PostgreSQL: TEST_PG_DSN=postgresql://… (пустая
тестовая база!). Без переменной они пропускаются, сценарии /start идут всегда.
"""
import os
import unittest
from datetime import datetime, timedelta
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")
DSN = os.environ.get("TEST_PG_DSN")

if DSN:
    import sys
    import asyncpg
    sys.modules.setdefault("anthropic", mock.Mock())
    import common
    import handlers_user
    import referrals
else:
    with mock.patch.dict("sys.modules", asyncpg=mock.Mock(), anthropic=mock.Mock()):
        import common
        import handlers_user
        import referrals


class StartTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, text, users, result="same", pending=None):
        """Прогоняет /start от человека 2; возвращает записи журнала и сообщения."""
        async def get_user(uid):
            return users.get(uid)

        async def ensure(uid, *_a, referred_by=None, source=None):
            users.setdefault(uid, dict(user_id=uid, referred_by=referred_by, partner_id=None, started_at=None))

        message = mock.MagicMock()
        message.text = text
        message.from_user.id = 2
        message.answer = mock.AsyncMock()
        send, touch = mock.AsyncMock(return_value=True), mock.AsyncMock()
        attach, partner = mock.AsyncMock(return_value=(result, 50)), mock.AsyncMock(return_value=True)

        class Stop(Exception):
            pass
        with mock.patch.multiple(handlers_user, get_user=get_user, ensure_user=ensure,
                                 is_blocked=mock.AsyncMock(return_value=False),
                                 get_setting=mock.AsyncMock(return_value=""), set_setting=mock.AsyncMock(),
                                 attach_partner_client=partner, mark_started=mock.AsyncMock(),
                                 get_credits=mock.AsyncMock(side_effect=Stop), bot=mock.AsyncMock()), \
                mock.patch.multiple(referrals, touch=touch, _send=send, attach_by_link=attach,
                                    pending_referrer=mock.AsyncMock(return_value=pending)):
            with self.assertRaises(Stop):
                await handlers_user.cmd_start(message, mock.AsyncMock())
        return touch, send, attach, partner

    def old(self, **kw):
        return {2: dict(user_id=2, referred_by=None, partner_id=None, started_at=1, **kw)}

    async def test_new_user_attached(self):
        touch, _, attach, _ = await self.start("/start ref_1", {})
        touch.assert_awaited_once_with(1, 2, "attached")
        attach.assert_not_awaited()

    async def test_plain_start_then_link(self):
        touch, send, attach, _ = await self.start("/start ref_1", self.old(), "attached")
        attach.assert_awaited_once_with(2, 1)
        self.assertEqual([c.args[0] for c in send.await_args_list], [1, 2])

    async def test_second_tap_is_silent(self):
        _, send, _, _ = await self.start("/start ref_1", self.old(), "same")
        send.assert_not_awaited()

    async def test_refusal_names_reason(self):
        _, send, _, _ = await self.start("/start ref_1", self.old(), "bought")
        self.assertIn("уже покупал", send.await_args.args[1])

    async def test_maintenance_link_used_later(self):
        _, _, attach, _ = await self.start("/start", self.old(), "attached", pending=1)
        attach.assert_awaited_once_with(2, 1)

    async def test_partner_link_never_makes_ordinary_referral(self):
        for users in ({}, self.old()):
            new = not users
            users[1] = dict(user_id=1, partner=True)
            _, _, attach, partner = await self.start("/start ref_1", users)
            attach.assert_not_awaited()
            self.assertEqual(partner.await_count, int(new))


@unittest.skipUnless(DSN, "нужен TEST_PG_DSN")
class MoneyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.c = await asyncpg.connect(DSN, statement_cache_size=0)
        await self.c.execute("""
            DROP SCHEMA public CASCADE; CREATE SCHEMA public;
            CREATE TABLE users(user_id BIGINT PRIMARY KEY, credits INT DEFAULT 0, is_blocked INT DEFAULT 0,
              username TEXT, full_name TEXT, last_active TIMESTAMP, created_at TIMESTAMP DEFAULT NOW(),
              started_at TIMESTAMP DEFAULT NOW(), referred_by BIGINT, ref_bonus_paid BOOLEAN DEFAULT FALSE,
              coins NUMERIC DEFAULT 0, ref_premium BOOLEAN DEFAULT FALSE, ref_premium_pct FLOAT8,
              partner BOOLEAN DEFAULT FALSE, partner_id BIGINT);
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE events(id SERIAL, user_id BIGINT, kind TEXT, data TEXT, created_at TIMESTAMP DEFAULT NOW());
            CREATE TABLE credit_batches(id SERIAL, user_id BIGINT, credits_init INT, credits_left INT, source TEXT,
              expires_at TIMESTAMP, created_at TIMESTAMP DEFAULT NOW());
            CREATE TABLE fk_orders(order_id TEXT PRIMARY KEY, user_id BIGINT, amount_rub INT, pack TEXT, status TEXT,
              coins_spent INT, paid_at TIMESTAMP, created_at TIMESTAMP DEFAULT NOW());
            CREATE TABLE nsgifts_orders(fk_order_id TEXT, price_rub INT);
            CREATE TABLE payments(user_id BIGINT); CREATE TABLE payments_fk(user_id BIGINT);
            CREATE TABLE stars_payments(user_id BIGINT);
            CREATE TABLE ref_repeat_log(id SERIAL, referrer_id BIGINT, referee_id BIGINT, order_id TEXT UNIQUE,
              amount_rub NUMERIC, coins NUMERIC, created_at TIMESTAMP DEFAULT NOW());
            CREATE TABLE ref_premium_log(LIKE ref_repeat_log INCLUDING ALL);
            INSERT INTO settings VALUES ('ref_notcounted:1:2','1'),('ref_notcounted:bad','1');
            INSERT INTO users(user_id, username, credits) VALUES (1,'Inviter',0),(2,'friend',100),(3,'third',0);
        """)
        await referrals.init(self.c)
        await referrals.init(self.c)
        outer = self

        class Pool:
            def acquire(self):
                m = mock.MagicMock()
                m.__aenter__ = mock.AsyncMock(return_value=outer.c)
                m.__aexit__ = mock.AsyncMock(return_value=False)
                return m
        for target in ("referrals.get_pool", "db.get_pool"):
            p = mock.patch(target, mock.AsyncMock(return_value=Pool()))
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.c.terminate)

    async def order(self, oid, rub, days=1, status="paid", pack="shop:x:0", coins=0):
        at = datetime(2026, 12, 20) - timedelta(days=days)
        await self.c.execute("INSERT INTO fk_orders VALUES ($1,2,$2,$3,$4,$5,$6,$6)", oid, rub, pack, status, coins, at)

    async def user(self, uid):
        return await self.c.fetchrow("SELECT * FROM users WHERE user_id=$1", uid)

    async def test_link_rules(self):
        self.assertEqual(await referrals.attach_by_link(2, 1), ("attached", 50))
        self.assertEqual(await referrals.attach_by_link(2, 1), ("same", 0))
        self.assertEqual(await referrals.attach_by_link(2, 3), ("other", 0))
        self.assertEqual((await self.user(2))["credits"], 150)
        await self.c.execute("UPDATE users SET referred_by=NULL, created_at=NOW()-INTERVAL '31 days'")
        self.assertEqual((await referrals.attach_by_link(2, 1))[0], "old")
        await self.c.execute("UPDATE users SET created_at=NOW()")
        await self.order("a", 100, status="refunded")
        self.assertEqual((await referrals.attach_by_link(2, 1))[0], "bought")

    async def test_mutual_unknown_and_partner(self):
        import db
        self.assertEqual(await referrals.attach_by_link(2, 777), ("unknown", 0))
        self.assertEqual((await referrals.attach_by_link(2, 1))[0], "attached")
        self.assertEqual(await referrals.attach_by_link(1, 2), ("mutual", 0))
        self.assertFalse(await db.attach_partner_client(2, 3))
        self.assertTrue(await db.attach_partner_client(1, 3))

    async def test_watch_alerts_once(self):
        with mock.patch.object(referrals, "_send", mock.AsyncMock(return_value=True)) as send:
            await referrals.watch_once()
            send.assert_not_awaited()
            await self.c.execute("UPDATE users SET referred_by=1 WHERE user_id=2")
            await self.order("a", 1000)
            await self.c.execute("UPDATE users SET username='friend_two' WHERE user_id=2")
            await self.c.execute("UPDATE users SET username=NULL, full_name='<Аня>' WHERE user_id=3")
            await referrals.touch(1, 3, "old")
            await referrals.watch_once()
            text = send.await_args.args[1]
            self.assertIn("@friend_two (<code>2</code>)", text)
            self.assertIn("&lt;Аня&gt; (<code>3</code>)", text)
            self.assertIn("(<code>1</code>): " + referrals.RESULTS["old"], text)
            self.assertIn("<b>1</b>", text)
            await referrals.watch_once()
            self.assertEqual(send.await_count, 1)

    async def test_journal(self):
        self.assertEqual(await self.c.fetchval("SELECT result FROM ref_touches"), "before")
        await referrals.touch(1, 2, "maintenance")
        self.assertEqual(await referrals.pending_referrer(2), 1)
        await referrals.touch(1, 2, "attached")
        await referrals.touch(1, 2, "same")
        self.assertEqual(await self.c.fetchval("SELECT result FROM ref_touches"), "attached")
        self.assertIsNone(await referrals.pending_referrer(2))

    async def test_preview_changes_nothing(self):
        await self.order("a", 1000)
        p = await referrals.attach_manual(2, 1)
        self.assertEqual((p["friend_credits"], p["ref_credits"], p["ref_coins"]), (50, 200, 100))
        self.assertIsNone((await self.user(2))["referred_by"])
        self.assertEqual((await self.user(1))["credits"], 0)

    async def test_both_sides_paid_once(self):
        await self.order("a", 1000, days=9)
        await self.order("b", 500, days=8)
        await self.order("c", 300, days=15)                      # самая ранняя: 5.12, до запуска 5 %
        await self.order("coins", 0, coins=700)
        await self.order("cancelled", 900, status="cancelled")
        await self.order("nsg", 1000, days=2, pack="nsg:1", coins=1000)
        await self.c.execute("INSERT INTO nsgifts_orders VALUES ('nsg',1000)")
        p = await referrals.attach_manual(2, 1, apply=True)
        self.assertEqual((p["orders"], p["ref_credits"], p["ref_coins"]), (3, 200, 30 + 50 + 25))
        inviter, friend = await self.user(1), await self.user(2)
        self.assertEqual((inviter["credits"], float(inviter["coins"])), (200, 105.0))
        self.assertEqual((friend["credits"], friend["referred_by"], friend["ref_bonus_paid"]), (150, 1, True))
        with self.assertRaises(referrals.RefError):
            await referrals.attach_manual(2, 1, apply=True)
        self.assertEqual(float((await self.user(1))["coins"]), 105.0)

    async def test_late_webhook_does_not_pay_first_order_twice(self):
        await self.order("a", 1000)
        await referrals.attach_manual(2, 1, apply=True)
        with mock.patch("common.get_pool", referrals.get_pool), \
                mock.patch.object(common.bot, "send_message", mock.AsyncMock()):
            self.assertFalse(await common.process_referral_bonus(2, 1000))
            await common.process_repeat_referral(2, "a", 1000)
            self.assertEqual(float((await self.user(1))["coins"]), 100.0)
            await common.process_repeat_referral(2, "next", 1000)
            self.assertEqual(float((await self.user(1))["coins"]), 150.0)

    async def test_no_purchases_bonus_comes_later(self):
        p = await referrals.attach_manual(2, 1, apply=True)
        self.assertEqual((p["friend_credits"], p["ref_credits"], p["ref_coins"]), (50, 0, 0))
        with mock.patch("common.get_pool", referrals.get_pool), \
                mock.patch.object(common.bot, "send_message", mock.AsyncMock()):
            self.assertTrue(await common.process_referral_bonus(2, 1000))
        inviter = await self.user(1)
        self.assertEqual((inviter["credits"], float(inviter["coins"])), (200, 100.0))

    async def test_premium_percent_and_cap(self):
        await self.c.execute("UPDATE users SET ref_premium=TRUE, ref_premium_pct=20 WHERE user_id=1")
        await self.c.execute("INSERT INTO settings VALUES ('ref_premium_cap','250')")
        await self.order("a", 1000, days=3)
        await self.order("b", 1000)
        p = await referrals.attach_manual(2, 1, apply=True)
        self.assertEqual((p["ref_credits"], p["ref_coins"]), (0, 250))

    async def test_refusals(self):
        for sql in ("referred_by=3", "partner_id=3"):
            await self.c.execute(f"UPDATE users SET referred_by=NULL, partner_id=NULL; UPDATE users SET {sql} WHERE user_id=2")
            with self.assertRaises(referrals.RefError):
                await referrals.attach_manual(2, 1, apply=True)
        await self.c.execute("UPDATE users SET referred_by=NULL, partner_id=NULL")
        for sql in ("referred_by=2", "is_blocked=1", "partner=TRUE"):
            await self.c.execute(f"UPDATE users SET referred_by=NULL, is_blocked=0, partner=FALSE; UPDATE users SET {sql} WHERE user_id=1")
            with self.assertRaises(referrals.RefError):
                await referrals.attach_manual(2, 1, apply=True)

    async def test_failure_rolls_everything_back(self):
        await self.order("a", 1000)
        with mock.patch.object(referrals, "add_coins", mock.AsyncMock(side_effect=RuntimeError)):
            with self.assertRaises(RuntimeError):
                await referrals.attach_manual(2, 1, apply=True)
        self.assertIsNone((await self.user(2))["referred_by"])
        self.assertEqual((await self.user(1))["credits"], 0)

    async def test_admin_api(self):
        import json
        from config import ADMIN_ID

        async def call(fn, **body):
            r = await fn(mock.Mock(json=mock.AsyncMock(return_value=body)))
            return r.status, json.loads(r.text)
        with mock.patch.object(common, "_admin_uid_from_body", return_value=5):
            self.assertEqual((await call(referrals.api_attach))[0], 403)
            self.assertEqual((await call(referrals.api_touches))[0], 403)
            with mock.patch("aiohttp.web.Response.__bool__", lambda _s: False, create=True):
                self.assertEqual((await call(referrals.api_attach))[0], 403)
        with mock.patch.object(common, "_admin_uid_from_body", return_value=ADMIN_ID), \
                mock.patch.object(referrals, "_send", mock.AsyncMock(return_value=True)):
            self.assertEqual(len((await call(referrals.api_touches))[1]["rows"]), 1)
            self.assertFalse((await call(referrals.api_attach, friend="@nobody", ref="1"))[1]["ok"])
            self.assertFalse((await call(referrals.api_attach, friend="@FRIEND", ref="inviter"))[1]["applied"])
            d = (await call(referrals.api_attach, friend="2", ref="1", apply=True))[1]
            self.assertTrue(d["ok"] and d["applied"] and d["notified"]["friend"])
            self.assertEqual((await call(referrals.api_touches))[1]["rows"], [])


if __name__ == "__main__":
    unittest.main()
