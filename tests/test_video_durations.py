"""Длина ролика 5/10/15 секунд во всех разделах видео и в оживлении фото (30.12.2026)."""
import copy
import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import config
    import generation_api as api
    import handlers_generation as h
    from gen_errors import GenError

ROOT = Path(__file__).resolve().parents[1]
# У поставщика предел 12 секунд
NO_15 = {"seedance_15"}


class Table(unittest.TestCase):
    def test_every_model_offers_5_10_15(self):
        for models in (config.VIDEO_MODELS, config.ANIM_MODELS):
            for key, m in models.items():
                want = {5, 10} if key in NO_15 else {5, 10, 15}
                self.assertLessEqual(want, set(m["durations"]), key)
                self.assertEqual(m["durations"][5][0], m["credits"], key)  # цена в админке = за 5 секунд
                self.assertEqual(6 in m["durations"], key in config.VIDEO_MAX_SECONDS, key)

    def test_longer_is_never_cheaper_per_second_than_supplier_ratio(self):
        for models in (config.VIDEO_MODELS, config.ANIM_MODELS):
            for key, m in models.items():
                base = m["durations"][5][0]
                for sec, (credits, _) in m["durations"].items():
                    self.assertGreaterEqual(credits, base * sec / 5 * 0.87, (key, sec))
                    self.assertLessEqual(credits, base * sec / 5 * 1.05, (key, sec))

    def test_request_carries_exactly_the_paid_seconds(self):
        for key, m in config.VIDEO_MODELS.items():
            for sec in m["durations"]:
                p = api._fal_video_payload(m["model_id"], "кот", "16:9", sec, m.get("resolution", ""))
                self.assertEqual(int(p["duration"]), sec, key)
        for key, m in config.ANIM_MODELS.items():
            for sec in m["durations"]:
                p = api._fal_anim_payload(m["model_id"], "https://x/a.jpg", "кот", sec, "16:9", "", m.get("resolution", ""))
                self.assertEqual(int(p["duration"]), sec, key)

    def test_two_frames_never_sell_what_the_model_cuts(self):
        for key, m in config.ANIM_MODELS.items():
            if not m.get("two_frames"):
                continue
            for sec in h._anim_durations(m, "two"):
                p = api._fal_anim_payload(m["model_id"], "https://x/a", "кот", sec, "16:9", "https://x/b", m.get("resolution", ""))
                self.assertEqual(int(p["duration"]), sec, key)
        self.assertEqual(list(h._anim_durations(config.ANIM_MODELS["anim_veo"], "two")), [5, 6, 7, 8, 9, 10])

    def test_admin_price_scales_animation_too(self):
        saved = copy.deepcopy(config.ANIM_MODELS["anim_magi"])
        self.addCleanup(lambda: config.ANIM_MODELS["anim_magi"].update(saved))
        config.set_model_credits("anim_magi", 278)
        self.assertEqual([config.ANIM_MODELS["anim_magi"]["durations"][s][0] for s in (5, 10, 15, 30)], [278, 538, 798, 1598])
        self.assertEqual(config.VIDEO_MODELS["magi_2"]["durations"][5][0], 139)


class Fallback(unittest.IsolatedAsyncioTestCase):
    async def calls(self, sec):
        seen = []

        async def run(model_id, payload, **kw):
            seen.append(model_id)
            raise GenError("params", "нет")
        with patch.object(api, "_fal_queue_run", run), patch.object(api, "_note_fallback", AsyncMock()):
            with self.assertRaises(GenError):
                await api.api_generate_fal_video("кот", config.VIDEO_MODELS["wan_22"]["model_id"], "16:9", sec)
            with self.assertRaises(GenError):
                await api.api_fal_animate_image(b"x", "кот", config.ANIM_MODELS["anim_kling"]["model_id"], sec)
        return len(seen)

    async def test_ten_second_reserve_is_not_used_for_fifteen(self):
        self.assertEqual(await self.calls(10), 4)
        self.assertEqual(await self.calls(15), 2)


class Chat(unittest.IsolatedAsyncioTestCase):
    def state(self, **data):
        st = NS(data=data, set_state=AsyncMock(), clear=AsyncMock())
        st.get_data = AsyncMock(side_effect=lambda: dict(st.data))
        st.update_data = AsyncMock(side_effect=lambda **k: st.data.update(k))
        return st

    async def test_photo_then_length_then_confirm_with_the_same_price(self):
        st = self.state(anim_model_key="anim_magi", anim_mode="one", first_photo_id="f")
        text, kb = h._anim_next_step(st.data)
        self.assertIn("длину", text)
        self.assertEqual([r[0].callback_data for r in kb.inline_keyboard[:3]],
                         ["anim_dur:anim_magi:5", "anim_dur:anim_magi:10", "anim_dur:anim_magi:15"])
        cb = NS(data="anim_dur:anim_magi:15", from_user=NS(id=1), answer=AsyncMock(),
                message=NS(edit_text=AsyncMock(), answer=AsyncMock()))
        with patch.object(h, "get_credits", AsyncMock(return_value=100)):
            await h.anim_duration(cb, st)
        self.assertNotEqual(st.data.get("anim_seconds"), 15)  # не хватает кредитов
        with patch.object(h, "get_credits", AsyncMock(return_value=1000)):
            await h.anim_duration(cb, st)
        self.assertEqual(st.data["anim_seconds"], 15)
        msg = NS(text="кот идёт", answer=AsyncMock())
        with patch.object(h, "_extract_prompt", AsyncMock(return_value="кот идёт по снегу")):
            await h.anim_prompt(msg, st)
        self.assertIn("399 кр", msg.answer.await_args.args[0])
        self.assertEqual(msg.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "go_anim:anim_magi:15")

    async def test_stale_length_button(self):
        st = self.state(anim_model_key="anim_muse", anim_mode="one")
        cb = NS(data="anim_dur:anim_magi:15", from_user=NS(id=1), answer=AsyncMock(), message=NS())
        await h.anim_duration(cb, st)
        self.assertIn("устарел", cb.answer.await_args.args[0])

    def test_old_confirm_button_still_works(self):
        m = config.ANIM_MODELS["anim_magi"]
        self.assertEqual(h._anim_cost_and_duration(m, None), (139, 5))
        self.assertEqual(h._anim_cost_and_duration(m, 15), (399, 15))


class Repeat(unittest.TestCase):
    def test_only_known_fields_are_kept(self):
        import json
        import common
        good = {"mode": "anim", "model": "anim_magi", "text": "кот", "asp": "9:16", "dur": 15, "photo": "data:..."}
        self.assertEqual(json.loads(common._gen_repeat(good)),
                         {"mode": "anim", "model": "anim_magi", "text": "кот", "asp": "9:16", "dur": 15})
        for bad in (None, "x", {}, dict(good, mode="x"), dict(good, model="<b>"), dict(good, text="я" * 1501), dict(good, text=5)):
            self.assertIsNone(common._gen_repeat(bad))
        self.assertNotIn("asp", json.loads(common._gen_repeat(dict(good, asp="<i>", dur=True))))
        self.assertNotIn("dur", json.loads(common._gen_repeat(dict(good, dur=True))))

    def test_tool_repeat_has_no_photos(self):
        import json
        import gen_webapp_api as web
        got = json.loads(web._repeat({"key": "tool_trend_video", "trend": "snow", "scene": "rink", "seconds": 10,
                                      "aspect": "9:16", "photos": ["data"], "media": b"x"}))
        self.assertEqual(got, {"tool": "tool_trend_video", "trend": "snow", "scene": "rink", "seconds": 10, "aspect": "9:16"})


class LastFrame(unittest.IsolatedAsyncioTestCase):
    async def post(self, **body):
        import base64
        import json
        import common
        img = "data:image/jpeg;base64," + base64.b64encode(b"x" * 200).decode()
        full = {"prompt": "кот идёт", "image": img, "image_last": img, "aspect": "16:9", **body}
        run = AsyncMock()
        with patch.object(common, "_verify_tg_init_data", return_value=5), \
                patch.object(common, "_webgen_dup", AsyncMock(return_value=("j", None))), \
                patch.object(common, "_webgen_guard", AsyncMock(return_value=(True, "", "c"))), \
                patch.object(common, "webgen_job_start", AsyncMock(return_value=True)) as start, \
                patch.object(common, "_run_anim_job", Mock(return_value=None)) as run, \
                patch.object(common.asyncio, "create_task", Mock()), \
                patch("db.get_credits", AsyncMock(return_value=5000)):
            r = await common.api_gen_anim_handler(NS(json=AsyncMock(return_value=full)))
        return json.loads(r.body), start, run

    async def test_last_frame_reaches_the_model_with_the_paid_length(self):
        body, start, run = await self.post(model="anim_magi", duration=15, price=399)
        self.assertTrue(body["ok"], body)
        self.assertEqual(start.await_args.args[4], 399)
        self.assertEqual(run.call_args.args[-2:], (15, b"x" * 200))

    async def test_refused_before_payment(self):
        for args in (dict(model="anim_veo", duration=15), dict(model="anim_muse", duration=5), dict(model="anim_magi", image_last="мусор")):
            body, start, _ = await self.post(**args)
            self.assertFalse(body["ok"], args)
            start.assert_not_awaited()


class Page(unittest.TestCase):
    HTML = (ROOT / "gen_webapp.html").read_text(encoding="utf-8")

    def test_retake_asks_first_and_retry_after_error_does_not(self):
        self.assertIn("if(j.st==='done')return askAgain(j);", self.HTML)
        self.assertIn('data-a="again-yes"', self.HTML)

    def test_dialogs_never_open_with_the_first_button_outlined(self):
        self.assertEqual(self.HTML.count("D.showModal()"), 1)

    def test_previous_model_mark_does_not_reuse_the_before_photo_class(self):
        self.assertNotIn(".mdl.was", self.HTML)
        self.assertIn("mk.prev[mk.mode]?'prv'", self.HTML)

    def test_shop_sends_animation_length(self):
        shop = (ROOT / "shop_webapp.html").read_text(encoding="utf-8")
        self.assertTrue(re.search(r"/api/gen/anim',\{[^}]*duration:window\._animDur", shop))


if __name__ == "__main__":
    unittest.main()
