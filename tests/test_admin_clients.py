"""Админка: поиск клиента, карты клиента и действия с заказами поставщика."""
import json
import os
import re
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("BOT_TOKEN", "123:test")
os.environ.setdefault("WEBAPP_BASE_URL", "https://bot.example")
import admin_clients as ac


def row(**kw):
    return {**dict(user_id=7, fk_order_id="gft_a", product="payment_card", status="completed", sku_id="SKU",
                   giftapi_uuid="u1", card_status="active", activated_at=None), **kw}


class AdminClientsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pool = AsyncMock()
        self.enterContext(patch.object(ac, "get_pool", AsyncMock(return_value=self.pool)))
        self.log = self.enterContext(patch.object(ac, "log_event", AsyncMock()))
        self.enterContext(patch.dict(os.environ, BOT_TOKEN="1:test", CARD_VOUCHER_KEY=""))

    def test_actions_by_status(self):
        for want, kw in (
                (["resend", "recode"], {}), (["resend"], dict(activated_at=1)), ([], dict(card_status=None)),
                (["check"], dict(status="processing")), ([], dict(status="processing", giftapi_uuid=None)),
                (["retry", "refund", "close"], dict(status="failed")),
                (["refund", "close"], dict(status="supplier_refunded")),
                (["check"], dict(status="failed", product="vps")), ([], dict(product="stars")),
                ([], dict(status="pending")), ([], dict(status="refunded"))):
            self.assertEqual(ac.actions(row(**kw)), want, kw)

    async def test_forbidden_action_is_not_executed(self):
        self.pool.fetchrow.return_value = row()
        with patch.object(ac.gift_orders, "owner_action", AsyncMock()) as owner:
            for action in ("refund", "close", "retry", "drop", ""):
                self.assertFalse((await ac.act("gft_a", action))[0])
            owner.assert_not_called()
            self.log.assert_not_called()
            self.pool.fetchrow.return_value = row(status="failed")
            owner.return_value = "Возврат зачислен."
            self.assertEqual(await ac.act("gft_a", "refund"), (True, "Возврат зачислен."))
            owner.assert_awaited_once_with("gft_a", "refund")
        self.assertIn("gft_a", self.log.call_args.args[2])

    async def test_recode_never_buys_and_never_returns_code(self):
        self.pool.fetchrow.return_value = row()
        self.pool.fetchval.return_value = 5
        item = dict(sku_id="SKU", status="completed", quantity=1, delivery_data=[dict(pin="SECRET-1")])
        order = dict(external_id="gft_a", status="completed", items=[item])
        with patch.object(ac.gift_orders, "_get_order", AsyncMock(return_value=order)) as get:
            msg = await ac.recode("gft_a")
            self.assertNotIn("SECRET", msg)
            stored = self.pool.fetchval.call_args.args[2]
            self.assertEqual(ac.cards.cipher().decrypt(stored), b"SECRET-1")
            self.pool.fetchval.reset_mock()
            get.return_value = dict(order, external_id="gft_other")
            await ac.recode("gft_a")
            get.side_effect = RuntimeError("SECRET-1")
            self.assertNotIn("SECRET", await ac.recode("gft_a"))
            self.pool.fetchval.assert_not_called()

    async def test_api_requires_owner(self):
        import common
        for handler in (ac.api_search, ac.api_action):
            for uid in (None, 0, ac.ADMIN_ID + 1):
                with patch.object(common, "_admin_uid_from_body", Mock(return_value=uid)):
                    result = await handler(Mock(json=AsyncMock(return_value=dict(q="x", id="gft_a", action="refund"))))
                self.assertEqual(result.status, 403)
        self.pool.fetchrow.assert_not_called()

    async def test_search_escapes_and_limits(self):
        conn = AsyncMock()
        conn.fetch.return_value = []
        for q in ("", " ", "@", "a", None):
            self.assertEqual(await ac.search(conn, q), ([], []))
        conn.fetch.assert_not_called()
        await ac.search(conn, " @a%_b ")
        self.assertEqual(conn.fetch.call_args_list[0].args[1:], ("a%_b", "%a\\%\\_b%", False))

    def test_panel_has_no_code_field(self):
        self.assertNotIn("voucher_encrypted", re.sub(r"c\.voucher_encrypted IS NOT NULL", "", ac.GIFT_SQL))
        page = (Path(ac.__file__).parent / "admin_webapp.html").read_text(encoding="utf8")
        for path in ("client-search", "gift-order-action"):
            self.assertIn("/api/admin/" + path, page)
        for action in ac.ACTIONS:
            self.assertTrue(action == "check" or f"  {action}:[" in page, action)


if __name__ == "__main__":
    unittest.main()
