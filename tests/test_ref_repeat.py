"""Рефералка (09.12.2026): 10% с первой покупки друга, 5% с каждой следующей."""
import asyncio
import os
import unittest
from unittest import mock

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")

with mock.patch.dict('sys.modules', asyncpg=mock.Mock(), anthropic=mock.Mock()):
    import common


class _Conn:
    def __init__(self, row):
        self.row = row

    async def fetchrow(self, sql, *args):
        return self.row


class _Acq:
    def __init__(self, row):
        self.c = _Conn(row)

    async def __aenter__(self):
        return self.c

    async def __aexit__(self, *a):
        return False


class _Pool:
    def __init__(self, row):
        self.row = row

    def acquire(self):
        return _Acq(self.row)


def _run(row, premium=False, blocked=False, logged=None):
    calls = {}

    async def _log(referrer_id, referee_id, order_id, amount, coins):
        calls["log"] = (referrer_id, referee_id, order_id, amount, coins)
        return coins if logged is None else logged

    async def _pool():
        return _Pool(row)

    send = mock.AsyncMock()
    with mock.patch.object(common, "get_pool", _pool), \
            mock.patch.object(common, "get_ref_premium",
                              mock.AsyncMock(return_value={"ref_premium": premium})), \
            mock.patch.object(common, "is_blocked", mock.AsyncMock(return_value=blocked)), \
            mock.patch.object(common, "log_repeat_ref", _log), \
            mock.patch.object(common, "get_coins", mock.AsyncMock(return_value=55.0)), \
            mock.patch.object(common.bot, "send_message", send):
        asyncio.run(common.process_repeat_referral(2, "ord1", 1000))
    return calls, send


class RepeatReferralTests(unittest.TestCase):
    def test_pays_five_percent_after_first_purchase(self):
        calls, send = _run({"referred_by": 1, "ref_bonus_paid": True})
        self.assertEqual(calls["log"], (1, 2, "ord1", 1000.0, 50.0))
        send.assert_awaited_once()
        self.assertIn("+50₽", send.await_args.args[1])

    def test_skips_before_first_purchase(self):
        calls, send = _run({"referred_by": 1, "ref_bonus_paid": False})
        self.assertNotIn("log", calls)
        send.assert_not_awaited()

    def test_skips_without_referrer(self):
        calls, _ = _run({"referred_by": None, "ref_bonus_paid": True})
        self.assertNotIn("log", calls)

    def test_premium_partner_gets_own_percent_only(self):
        calls, _ = _run({"referred_by": 1, "ref_bonus_paid": True}, premium=True)
        self.assertNotIn("log", calls)

    def test_blocked_referrer_skipped(self):
        calls, _ = _run({"referred_by": 1, "ref_bonus_paid": True}, blocked=True)
        self.assertNotIn("log", calls)

    def test_duplicate_order_not_notified(self):
        calls, send = _run({"referred_by": 1, "ref_bonus_paid": True}, logged=0.0)
        self.assertIn("log", calls)
        send.assert_not_awaited()

    def test_rate_is_five_percent(self):
        self.assertEqual(common.COINS_REF_REPEAT_PERCENT, 0.05)
        self.assertEqual(common.COINS_REF_PERCENT, 0.10)


if __name__ == "__main__":
    unittest.main()
