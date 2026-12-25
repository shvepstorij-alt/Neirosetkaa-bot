"""Любой промокод действует на одну оплату клиента, даже без общего лимита."""
import unittest
from unittest.mock import AsyncMock, patch

from tests.test_giftapi import db, mock_pool


class PromoOnceTests(unittest.IsolatedAsyncioTestCase):
    async def check(self, used, max_uses=0):
        pool, conn = mock_pool()
        conn.fetchval.side_effect = lambda sql, *a: used if "promo_uses" in sql else 0
        promo = dict(code="NEWYEAR", kind="percent", value=10, max_uses=max_uses, used_count=3, expires_at=None)
        with patch.object(db, "get_promo", AsyncMock(return_value=promo)), \
                patch.object(db, "get_pool", AsyncMock(return_value=pool)):
            return await db.check_promo_for_user("newyear", 1)

    async def test_second_payment_is_refused(self):
        for limit in (0, 50):
            ok, msg, promo = await self.check(1, limit)
            self.assertEqual((ok, promo), (False, None))
            self.assertIn("уже применял", msg)

    async def test_first_payment_is_allowed(self):
        for limit in (0, 50):
            self.assertTrue((await self.check(None, limit))[0])


if __name__ == "__main__":
    unittest.main()
