"""Своя длина ролика до 30 секунд и сообщения о невыполненном подарке."""
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import config
import generation_api as api
import gift_orders
import handlers_generation as chat


class Lengths(unittest.TestCase):
    def test_every_second_up_to_the_model_limit(self):
        for key, top in config.VIDEO_MAX_SECONDS.items():
            m = config.VIDEO_MODELS.get(key) or config.ANIM_MODELS[key]
            durs = config.VIDEO_DURATIONS_DEFAULT[key]
            self.assertEqual(sorted(durs), list(range(5, top + 1)), key)
            prices = [durs[s][0] for s in sorted(durs)]
            self.assertEqual(prices, sorted(set(prices)), key)
            base = durs[5][0] / 5
            for s, (c, _) in durs.items():     # длинный ролик не дешевле нашей обычной наценки
                self.assertGreaterEqual(c / s, base * 0.85, (key, s))
            self.assertNotIn("5–15 сек", m["desc"] if top != 15 else "")

    def test_known_prices_did_not_move(self):
        d = config.VIDEO_DURATIONS_DEFAULT
        self.assertEqual([d["wan_22"][s][0] for s in (5, 10, 15, 30)], [139, 269, 399, 799])
        self.assertEqual([d[k][30][0] for k in ("muse_vid", "anim_muse", "kling_4", "kling_pro", "kling_45", "seedance_26f", "seedance_25", "magi_2", "happywan")],
                         [639, 639, 1259, 1879, 1969, 1619, 3719, 799, 799])
        self.assertEqual(sorted(d["mischief_2"]), [5, 10, 15])
        self.assertEqual(sorted(d["seedance_15"])[-1], 12)

    def test_exact_seconds_reach_the_provider(self):
        for key, top in config.VIDEO_MAX_SECONDS.items():
            for s in (7, top):
                if key in config.VIDEO_MODELS:
                    p = api._fal_video_payload(config.VIDEO_MODELS[key]["model_id"], "x", "16:9", s)
                else:
                    m = config.ANIM_MODELS[key]
                    p = api._fal_anim_payload(m.get("model_id") or m.get("fal_id"), "u", "x", s, "16:9")
                self.assertEqual(int(p["duration"]), s, key)

    def test_fallback_only_for_the_paid_length(self):
        self.assertFalse(api._fallback_fits("fal-ai/kling-video/v2.5-turbo/pro/text-to-video", 7))
        self.assertTrue(api._fallback_fits("fal-ai/kling-video/v2.5-turbo/pro/text-to-video", 10))
        self.assertTrue(api._fallback_fits("google/gemini-omni-flash/v1.1/text-to-video", 7))
        self.assertFalse(api._fallback_fits("google/gemini-omni-flash/v1.1/text-to-video", 12))
        self.assertFalse(api._fallback_fits("bytedance/seedance-2.0/text-to-video", 30))

    def test_admin_price_scales_every_second(self):
        was = dict(config.VIDEO_MODELS["wan_22"])
        try:
            config.set_model_credits("wan_22", 278)
            self.assertEqual(config.VIDEO_MODELS["wan_22"]["durations"][30][0], 1598)
        finally:
            config.VIDEO_MODELS["wan_22"].update(was)

    def test_buttons_and_typed_number(self):
        d = config.VIDEO_DURATIONS_DEFAULT
        self.assertEqual(config.duration_presets(d["wan_22"]), [5, 10, 15, 20, 30])
        self.assertEqual(config.duration_presets(d["seedance_15"]), [5, 10, 12])
        self.assertEqual([config.typed_seconds(t, d["wan_22"]) for t in ("12", " 12 сек ", "30с", "31", "4", "кот 12", "", None)],
                         [12, 12, 30, 0, 0, 0, 0, 0])
        self.assertIn("любую длину от 5 до 30", config.duration_prices({"durations": d["wan_22"]}))


class ChatLength(unittest.IsolatedAsyncioTestCase):
    async def type(self, text, credits=5000, **data):
        state, msg = AsyncMock(), AsyncMock(text=text)
        state.get_data.return_value = data
        msg.from_user = NS(id=5)
        with patch.object(chat, "get_credits", AsyncMock(return_value=credits)):
            await (chat.typed_anim_duration if "anim_model_key" in data else chat.typed_vid_duration)(msg, state)
        return state, msg.answer.await_args.args[0]

    async def test_video(self):
        state, text = await self.type("12", model_key="wan_22")
        self.assertEqual(state.update_data.await_args.kwargs["duration_sec"], 12)
        self.assertIn("12 сек", text)
        for bad, credits in (("40", 5000), ("12", 10)):
            state, text = await self.type(bad, credits, model_key="wan_22")
            state.update_data.assert_not_awaited()

    async def test_animation_with_last_frame_is_shorter(self):
        state, _ = await self.type("12", anim_model_key="anim_veo", anim_mode="one")
        self.assertEqual(state.update_data.await_args.kwargs["anim_seconds"], 12)
        state, text = await self.type("12", anim_model_key="anim_veo", anim_mode="two")
        state.update_data.assert_not_awaited()
        self.assertIn("от 5 до 10", text)


class FailedGift(unittest.IsolatedAsyncioTestCase):
    def row(self, product="premium", status="supplier_refunded"):
        return dict(product=product, status=status, user_id=7, fk_order_id="gft_ns_1", quantity=12, price_rub=3150,
                    fields_json=json.dumps({"username": "friend"}))

    async def send(self, row):
        notify = AsyncMock(return_value=True)
        with patch.object(gift_orders, "notify", notify), patch.object(gift_orders, "admin_card", AsyncMock()), \
                patch("common._order_ref_line", AsyncMock(return_value="🧾 Заказ #16205")):
            await gift_orders.manual_card(row)
        return notify

    async def test_client_sees_reasons_and_where_to_write(self):
        call = (await self.send(self.row())).await_args
        self.assertEqual(call.args[0], 7)
        for part in ("#16205", "действует прежняя подписка", "скриншот", "номер заказа", "@" + gift_orders.PERSONAL_USERNAME):
            self.assertIn(part, call.args[1])
        button = call.kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertTrue(button.url.startswith("https://t.me/" + gift_orders.PERSONAL_USERNAME))
        self.assertIn("16205", button.url)

    async def test_chat_order_gets_a_new_message_besides_the_card(self):
        import handlers_giftapi as shop
        row = self.row()
        row["fields_json"] = json.dumps({"username": "friend", "card": {"chat": 7, "msg": 1}})
        with patch.object(shop, "_render_order", AsyncMock(side_effect=RuntimeError)) as card:
            notify = await self.send(row)
        card.assert_awaited_once()
        notify.assert_awaited_once()

    async def test_other_products_keep_their_own_messages(self):
        for product in ("esim", "vps", gift_orders.cards.PRODUCT):
            self.assertEqual(gift_orders.problem_text(product), "")
