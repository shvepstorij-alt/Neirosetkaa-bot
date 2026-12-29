"""Часть 39: новые модели, запросы к ним, цены в админке, видимость новых функций."""
import copy
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

os.environ.setdefault("BOT_TOKEN", "123:test")
with patch.dict("sys.modules", asyncpg=Mock(), anthropic=Mock()):
    import common
    import config
    import db
    import gen_tools
    import generation_api as api
    import handlers_generation
    import keyboards
    import section_cover

NEW_VIDEO = ("muse_vid", "seedance_26f", "magi_2", "happywan", "kling_45", "mischief_2")
PRICE_DICTS = ("IMAGE_MODELS", "VIDEO_MODELS", "EDIT_MODELS", "ANIM_MODELS", "GEN_TOOLS", "SERVICE_PRICES",
               "MOTION_PRICES")


class Restore(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Цены и выключатели меняются на месте — возвращаем, чтобы не задеть другие тесты.
        saved = {n: copy.deepcopy(getattr(config, n)) for n in PRICE_DICTS}
        disabled = set(config.DISABLED_MODELS)

        def back():
            for n, value in saved.items():
                d = getattr(config, n)
                d.clear()
                d.update(value)
            config.DISABLED_MODELS.clear()
            config.DISABLED_MODELS.update(disabled)
        self.addCleanup(back)


class Catalog(Restore):
    def test_brands_and_alternatives_point_to_real_models(self):
        for brands, models in ((config.IMAGE_BRAND_MODELS, config.IMAGE_MODELS),
                               (config.VIDEO_BRAND_MODELS, config.VIDEO_MODELS),
                               (config.ANIM_BRAND_MODELS, config.ANIM_MODELS)):
            listed = [k for keys in brands.values() for k in keys]
            self.assertEqual(len(listed), len(set(listed)))
            self.assertEqual([k for k in listed if k not in models], [])
        self.assertTrue(set(NEW_VIDEO) <= {k for v in config.VIDEO_BRAND_MODELS.values() for k in v})
        where = {"img": config.IMAGE_MODELS, "vid": config.VIDEO_MODELS}
        for menu, alts in config.ALTERNATIVE_MODELS.items():
            for key, (alt_menu, alt_key, _) in alts.items():
                if alt_menu in where:
                    self.assertIn(alt_key, where[alt_menu], (menu, key))

    def test_new_brands_have_buttons(self):
        # Бренд с одной моделью открывает сразу модель, без лишнего шага.
        for kb, models in ((keyboards.kb_image_brands(), ("muse_img", "seedream_55")),
                           (keyboards.kb_video_brands(), ("muse_vid", "magi_2", "mischief_2"))):
            data = {b.callback_data.split(":")[-1] for row in kb.inline_keyboard for b in row}
            self.assertTrue(set(models) <= data or {"muse", "magi", "mischief"} <= data, data)

    def test_every_new_video_builds_payload(self):
        for key in NEW_VIDEO:
            m = config.VIDEO_MODELS[key]
            for sec in m["durations"]:
                payload = api._fal_video_payload(m["model_id"], "кот", "16:9", int(sec), m.get("res", ""))
                self.assertEqual(payload["prompt"], "кот", key)
                self.assertIn(str(sec), str(payload), (key, payload))


class Prices(Restore):
    def test_video_price_scales_all_durations(self):
        config.set_model_credits("muse_vid", 218)
        got = {int(s): v[0] for s, v in config.VIDEO_MODELS["muse_vid"]["durations"].items()}
        self.assertEqual(got[5], 218)
        self.assertEqual(got[10], 438)

    def test_tool_and_service_prices_are_editable(self):
        config.set_model_credits("tool_talk", 20)
        config.set_model_credits("motion_5", 150)
        config.set_model_credits("upscale_4x", 45)
        self.assertEqual(config.GEN_TOOLS["tool_talk"]["credits"], 20)
        self.assertEqual(config.MOTION_PRICES[5], 150)
        self.assertEqual(config.upscale_cost(), 45)

    async def test_new_tools_start_disabled_and_keep_admin_choice(self):
        rows = [dict(model_key="tool_nobg", section="tool", credits=5, enabled=True),
                dict(model_key="nb_3", section="image", credits=12, enabled=False)]
        class _Tx:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
        conn = NS(transaction=_Tx, execute=AsyncMock(), fetchval=AsyncMock(return_value=0), fetchrow=AsyncMock(return_value=None),
                  fetch=AsyncMock(side_effect=lambda q, *a: rows if "bot_gen_prices" in q else []))
        pool = Mock()

        class _Acq:
            async def __aenter__(self): return conn
            async def __aexit__(self, *a): return False
        pool.acquire = _Acq
        with patch.object(db, "get_pool", AsyncMock(return_value=pool)):
            await db.load_prices_from_db()
        self.assertNotIn("tool_nobg", config.DISABLED_MODELS)
        self.assertEqual(config.GEN_TOOLS["tool_nobg"]["credits"], 5)
        self.assertIn("nb_3", config.DISABLED_MODELS)
        self.assertEqual(config.IMAGE_MODELS["nb_3"]["credits"], 12)
        self.assertIn("tool_talk", config.DISABLED_MODELS)
        inserted = {c.args[1]: c.args[4] for c in conn.execute.await_args_list
                    if "INSERT INTO bot_gen_prices" in c.args[0]}
        self.assertIs(inserted["tool_talk"], False)
        self.assertIs(inserted["muse_img"], True)
        self.assertIs(inserted["motion_5"], True)


class Menu(Restore):
    @staticmethod
    def _data(uid):
        return [b.callback_data for row in keyboards.kb_generations(uid).inline_keyboard for b in row]

    def test_tools_row_hidden_until_enabled(self):
        config.DISABLED_MODELS.update(config.GEN_TOOLS)
        self.assertNotIn("menu_trends", self._data(1))
        self.assertNotIn("menu_tools", self._data(1))
        with patch.object(keyboards, "is_admin", return_value=True):
            self.assertIn("menu_tools", self._data(1))
        config.DISABLED_MODELS.discard("tool_nobg")
        self.assertIn("menu_tools", self._data(1))
        self.assertNotIn("menu_trends", self._data(1))


class ReviewFixes(Restore):
    """Замечания ревью 30.12.2026."""

    def test_heavy_photo_is_shrunk(self):
        noise = Image.frombytes("RGB", (3000, 2000), os.urandom(3000 * 2000 * 3))
        out = io.BytesIO()
        noise.save(out, "PNG")
        small = gen_tools._shrink(out.getvalue())
        self.assertLess(len(small), 6 * 1024**2)
        with Image.open(io.BytesIO(small)) as image:
            self.assertEqual(max(image.size), 2560)
        self.assertEqual(gen_tools._shrink(b"light"), b"light")

    @unittest.skipUnless(shutil.which("ffmpeg"), "нужен ffmpeg")
    async def test_video_seconds_measured_from_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "a.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=64x64:d=6", path], check=True)
            with open(path, "rb") as f:
                self.assertAlmostEqual(await gen_tools.video_seconds(f.read()), 6, delta=0.2)
        with self.assertRaises(Exception):
            await gen_tools.video_seconds(b"not a video")

    def test_result_with_again_button_is_not_replaced(self):
        kb = NS(inline_keyboard=[[NS(callback_data="tl:again:card", url=None)]])
        self.assertTrue(section_cover._is_result(NS(reply_markup=kb)))
        kb = NS(inline_keyboard=[[NS(callback_data="tl:pick:card", url=None)]])
        self.assertFalse(section_cover._is_result(NS(reply_markup=kb)))

    def test_seedance_animation_offers_only_photo_format(self):
        for key in ("anim_seedance", "anim_kling45"):
            data = [b.callback_data for row in handlers_generation._anim_aspect_kb(key).inline_keyboard
                    for b in row if "aspect" in b.callback_data]
            self.assertEqual(data, ["anim_aspect:auto"])
        data = [b.callback_data for row in handlers_generation._anim_aspect_kb("anim_muse").inline_keyboard for b in row]
        self.assertNotIn("anim_aspect:auto", data)

    def test_mischief_gets_link_and_others_inline(self):
        jpeg = b"\xff\xd8\xff" + b"0" * 20
        with patch.dict("sys.modules", common=common), \
                patch.object(common, "WEBAPP_BASE_URL", "https://bot.test/"):
            ref = api._fal_image_ref(jpeg, "tbc/mischief/mischief-2/image-to-video")
        self.assertTrue(ref.startswith("https://bot.test/genimg?t="))
        self.assertEqual(common._GENIMG_CACHE[ref.split("t=")[1]][:2], (jpeg, "image/jpeg"))
        self.assertTrue(api._fal_image_ref(jpeg, "meta/muse-video-2/image-to-video").startswith("data:"))

    async def test_upscale_asks_again_when_price_changed(self):
        config.set_model_credits("upscale_4x", 60)
        msg = NS(from_user=NS(id=5), answer=AsyncMock())
        state = NS(get_data=AsyncMock(return_value={"up_cost": 39}), update_data=AsyncMock())
        with patch.object(handlers_generation, "deduct", AsyncMock()) as deduct:
            await handlers_generation.do_upscale(msg, state)
        deduct.assert_not_awaited()
        state.update_data.assert_awaited_once_with(up_cost=60)
        self.assertIn("60", msg.answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
