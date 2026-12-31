"""В сообщениях о заказе видны номер, FreeKassa, покупатель и оплата."""
import datetime as dt
import json
import unittest
from unittest.mock import AsyncMock, patch

import gift_orders

ORDER = dict(num=16205, fk_intid="358572629", user_id=7, amount_rub=3150, coins_spent=0, payment_method="sbp",
             paid_at=dt.datetime(2026, 12, 30, 17, 22))
ROW = dict(product="premium", status="supplier_refunded", user_id=7, fk_order_id="gft_ns_1", quantity=12, price_rub=3150,
           fields_json=json.dumps({"username": "friend"}), error_msg="provider top-up failed", giftapi_uuid="uuid-1",
           refund_json='{"status":"refunded"}')


class Info(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.notify = AsyncMock(return_value=True)
        self.pool = AsyncMock()
        self.pool.fetchval.return_value = ROW["fields_json"]
        for p in (patch.object(gift_orders, "notify", self.notify), patch.object(gift_orders, "get_pool", AsyncMock(return_value=self.pool)),
                  patch.object(gift_orders, "fk_get_order", AsyncMock(return_value=ORDER)),
                  patch.object(gift_orders, "get_user", AsyncMock(return_value={"username": "buyer"})),
                  patch("common.fk_get_order", AsyncMock(return_value=ORDER))):
            p.start()
            self.addCleanup(p.stop)

    async def test_owner_sees_everything(self):
        await gift_orders.admin_card(ROW)
        text = self.notify.await_args.args[1]
        for part in ("Заказ #16205 · Номер Kassa 358572629", "Покупатель @buyer (7)", "Получатель @friend", "3150 ₽ · СБП · оплачен 30.12.2026 20:22 МСК",
                     "gft_ns_1", "uuid-1", "для @friend", "provider top-up failed", "прежний Premium"):
            self.assertIn(part, text)

    async def test_client_sees_number_and_payment(self):
        await gift_orders.client_card(ROW, "x", "y", contact=True)
        text = self.notify.await_args.args[1]
        for part in ("#16205 · Номер Kassa 358572629", "оплачен 30.12.2026 20:22 МСК", "Покупатель: @buyer", "Получатель: @friend"):
            self.assertIn(part, text)

    async def test_alert_survives_database_failure(self):
        with patch.object(gift_orders, "fk_get_order", AsyncMock(side_effect=RuntimeError)):
            info = await gift_orders.order_info("gft_ns_1", 7)
        self.assertEqual(info, "👤 Покупатель 7\n🆔 gft_ns_1")

    def test_premium_warning_with_instruction(self):
        import handlers_giftapi as chat
        text = chat.start_screen("premium", "alice")[0]
        self.assertIn("дождись", text)
        self.assertIn("«Настройки» → «Telegram Premium»", text)
        self.assertNotIn("дождись", chat.start_screen("stars", "alice")[0])

    def test_coins(self):
        self.assertEqual(gift_orders.paid_line(dict(ORDER, amount_rub=0, coins_spent=1300, paid_at=None)), "1300 монеток")
